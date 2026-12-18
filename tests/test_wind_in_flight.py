"""Wind and wake-up record only at "sent" (Task 7).

Real outbox/wind CREATE TABLEs on in-memory SQLite, real MemoryStore methods, a real
WindOrchestrator (impulse calculation stubbed to "above threshold" every tick), the real
Scheduler (_tick, _check_wind_impulse, _send_wakeup_proactive), and the real _send_to_mesh
and status handler extracted from server.py via AST against a fake mesh client.
"""
import ast
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, Tuple

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
JOI = str(REPO / "execution" / "joi")
if os.environ.get("JOI_TEST_DEPS_JOI"):  # fastapi + httpx, from pip --target (see run_all.sh)
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
sys.path.insert(0, JOI)
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
os.environ.pop("JOI_CURIOSITY_MODEL", None)
import httpx  # noqa: E402

import memory.store as store_mod  # noqa: E402
from memory.store import MemoryStore  # noqa: E402
from api.scheduler import Scheduler  # noqa: E402
from wind.config import WindConfig  # noqa: E402
from wind.impulse import GateResult, ImpulseResult  # noqa: E402
from wind.orchestrator import WindOrchestrator  # noqa: E402

SERVER = JOI + "/api/server.py"
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


# ---------- log capture: no message text may reach a log record ----------
class Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


cap = Capture()
logging.getLogger().addHandler(cap)
logging.getLogger().setLevel(logging.DEBUG)
for noisy in ("httpx", "httpcore", "asyncio", "anyio"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

# ---------- DB: the real CREATE TABLEs ----------
conn = sqlite3.connect(":memory:", check_same_thread=False)
conn.row_factory = sqlite3.Row
for table in ("messages", "system_state", "wind_state", "pending_topics", "topic_feedback",
              "wind_decision_log", "outbox"):
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\);", store_mod.SCHEMA_SQL, re.S)
    conn.execute(m.group(0))
conn.execute(re.search(r"CREATE INDEX IF NOT EXISTS idx_outbox_state[^;]*;", store_mod.SCHEMA_SQL).group(0))
_unrec_idx = re.search(r"CREATE INDEX IF NOT EXISTS idx_outbox_unrecorded[^;]*;", store_mod.SCHEMA_SQL)
if _unrec_idx:
    conn.execute(_unrec_idx.group(0))
db_lock = threading.RLock()  # one connection shared by the test's threads
calls_by_thread = []         # (thread ident, what) for every DB access


def note(what):
    calls_by_thread.append((threading.get_ident(), what))


class LockedConn:
    """The shared connection behind a lock; records which thread used it."""
    def execute(self, *a, **k):
        note("conn")
        with db_lock:
            return conn.execute(*a, **k)

    def commit(self):
        with db_lock:
            conn.commit()


locked_conn = LockedConn()


def _locked(name, fn):
    def wrap(self, *a, **k):
        note(name)
        with db_lock:
            return fn(self, *a, **k)
    return wrap


class Mem:
    def _connect(self):
        return conn
    _OUTBOX_ORDER = MemoryStore._OUTBOX_ORDER
    _OUTBOX_TERMINAL = MemoryStore._OUTBOX_TERMINAL
    _outbox_row = staticmethod(MemoryStore._outbox_row)
    get_conversation_tz = lambda self, cid: None  # noqa: E731
    get_message_count_for_conversation = lambda self, cid: 0  # noqa: E731
    set_state = lambda self, k, v: None  # noqa: E731


for _name in ("add_outbox", "get_outbox", "set_outbox_state", "get_outbox_in_states", "has_wind_in_flight",
              "drop_stale_in_flight", "purge_outbox", "claim_sent_actions", "get_unrecorded_sent", "get_alert_outbox",
              "get_unrecorded_notices",  # Task 13: the inbound lookup also records "I'm back" / "I was offline"
              "store_message", "update_translated_text"):
    _fn = getattr(MemoryStore, _name, None)
    if _fn is not None:
        setattr(Mem, _name, _locked(_name, _fn))

mem = Mem()

# ---------- fake mesh ----------
class Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._body = body

    def json(self):
        return self._body


def queued(epoch="E1"):
    return lambda p: Resp(202, {"status": "queued", "data": {"message_id": p["message_id"], "epoch": epoch}})


def legacy_ok(p):
    return Resp(200, {"status": "ok", "data": {}})


class Client:
    def __init__(self):
        self.posts = []
        self.answer = queued()

    def post(self, url, content=None, headers=None):
        p = json.loads(content)
        self.posts.append(p)
        a = self.answer(p)
        if isinstance(a, Exception):
            raise a
        return a


client = Client()

# ---------- real Wind orchestrator, impulse stubbed ----------
CID = "+1234567890"
cfg = WindConfig(enabled=True, shadow_mode=False, allowlist=[CID])
orch = WindOrchestrator(db_connection_factory=lambda: (note("wind"), locked_conn)[1], config=cfg, memory=mem)
for _stub in ("_generate_ghost_probes", "_generate_undertaker_pokes", "_generate_spontaneous_topics"):
    setattr(orch, _stub, lambda *a, **k: None)
SCORE, THRESH, OFFSET, ACCUM = 0.81, 0.62, 0.05, 1.25
def _impulse(cid, now, tz=None):
    if not orch.impulse_engine._check_cooldown(orch.state_manager.get_state(cid), now):
        return ImpulseResult(eligible=False, gate_result=GateResult(passed=False, failed_gate="cooldown"), threshold=THRESH)
    return ImpulseResult(
        eligible=True, gate_result=GateResult(passed=True), score=SCORE, threshold=THRESH, above_threshold=True,
        factors={"silence": 0.3}, threshold_offset=OFFSET, accumulated_impulse=0.0, trigger_accumulated_impulse=ACCUM)


orch.impulse_engine.calculate_impulse = _impulse

# ---------- server.py pieces via AST ----------
tree = ast.parse(open(SERVER).read())
want_fns = {"_send_to_mesh", "_classify_mesh_answer", "_apply_message_status"}
want_vars = {"_MESH_PUSH_STATES", "_status_push_lock"}


def _assign_names(n):
    if isinstance(n, ast.Assign):
        return {t.id for t in n.targets if isinstance(t, ast.Name)}
    if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
        return {n.target.id}
    return set()


fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in want_fns]
vars_ = [n for n in tree.body if _assign_names(n) & want_vars]
check("server.py has _send_to_mesh, _classify_mesh_answer, _apply_message_status",
      {f.name for f in fns} == want_fns)
ns = {
    "json": json, "time": time, "logging": logging, "httpx": httpx, "uuid": uuid, "threading": threading,
    "Optional": Optional, "Tuple": Tuple, "Dict": dict, "Any": object, "List": list,
    "InboundConversation": SimpleNamespace,
    "logger": logging.getLogger("joi.api"),
    "outbound_limiter": SimpleNamespace(check_and_record=lambda is_critical=False: (True, "")),
    "RESPONSE_COOLDOWN_GROUP_SECONDS": 0, "RESPONSE_COOLDOWN_DM_SECONDS": 0,
    "_get_send_lock": lambda cid: threading.Lock(),
    "_send_locks_lock": threading.Lock(),
    "_last_send_times": {},
    "settings": SimpleNamespace(mesh_url="http://mesh"),
    "_get_current_hmac_secret": lambda: None,
    "create_request_headers": lambda b, s: {},
    "_get_mesh_client": lambda: client,
    "memory": mem,
    "wind_orchestrator": orch,
    "db_wait_on_lock": store_mod.db_wait_on_lock,  # Task 15: the wait tier
}
exec(compile(ast.Module(body=vars_ + fns, type_ignores=[]), SERVER, "exec"), ns)
real_send = ns["_send_to_mesh"]
apply_status = ns["_apply_message_status"]
send_calls = []


def recording_send(*a, **kw):
    send_calls.append(kw)
    return real_send(*a, **kw)


# ---------- real Scheduler ----------
TEXTS = set()
generated = []


def fake_generate(topic_title, topic_content, conversation_id, topic_type, emotional_context=None):
    text = f"wind-text-{uuid.uuid4().hex[:10]}"
    TEXTS.add(text)
    generated.append((topic_type, text))
    return text


s = Scheduler(interval_seconds=60, startup_delay=0)
s._memory = mem
s._wind_orchestrator = orch
s._get_wind_config = lambda: cfg
s._generate_proactive_message = fake_generate
s._send_to_mesh = recording_send
s._InboundConversation = lambda type, id: SimpleNamespace(type=type, id=id)
s._translate_if_needed = lambda text, cid: "SK:" + text  # a translated conversation
for _stub in ("_check_ingestion", "_check_config_sync", "_check_tamper", "_deliver_alerts", "_cleanup_nonces",
              "_cleanup_send_cache", "_check_fts_integrity", "_refresh_membership", "_check_reminders",
              "_check_note_reminders"):
    setattr(s, _stub, lambda *a, **k: None)
s._should_run_daily_tasks_for = lambda *a, **k: False
s._should_run_wakeup_for = lambda *a, **k: False
s._should_run_global_tasks = lambda *a, **k: False
ns["scheduler"] = s
UTC = timezone.utc


# ---------- helpers ----------
def reset():
    with db_lock:
        for t in ("messages", "wind_state", "pending_topics", "wind_decision_log", "outbox"):
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
    client.posts.clear()
    client.answer = queued()
    send_calls.clear()
    generated.clear()
    calls_by_thread.clear()
    q = getattr(s, "_sent_outbox_ids", None)
    while q is not None and not q.empty():
        q.get_nowait()
    orch.state_manager.update_state(CID, wind_snooze_resume_pending=True)


def add_topic(title="the garden", ttype="followup"):
    with db_lock:
        cur = conn.execute(
            "INSERT INTO pending_topics (conversation_id, topic_type, title, content, priority, status, created_at)"
            " VALUES (?, ?, ?, ?, 60, 'pending', ?)",
            (CID, ttype, title, f"about {title}", datetime.now(UTC).isoformat()))
        conn.commit()
    return cur.lastrowid


def topic_row(tid):
    with db_lock:
        return dict(conn.execute("SELECT * FROM pending_topics WHERE id = ?", (tid,)).fetchone())


def messages():
    with db_lock:
        return [dict(r) for r in conn.execute("SELECT * FROM messages ORDER BY id").fetchall()]


def decisions(decision=None, reason=None):
    with db_lock:
        rows = [dict(r) for r in conn.execute("SELECT * FROM wind_decision_log ORDER BY id").fetchall()]
    return [r for r in rows if (decision is None or r["decision"] == decision)
            and (reason is None or r["skip_reason"] == reason)]


def wstate():
    return orch.state_manager.get_state(CID)


def outbox_rows(kind=None):
    with db_lock:
        rows = conn.execute("SELECT message_id FROM outbox ORDER BY created_at").fetchall()
    out = [mem.get_outbox(r[0]) for r in rows]
    return [r for r in out if kind is None or r["kind"] == kind]


def push(mid, state, ts=None):
    return apply_status({"message_id": mid, "state": state, "signal_timestamp": ts, "reason": None})


def nothing_recorded(tid, unanswered=0):
    st = wstate()
    t = topic_row(tid)
    return (not messages() and not decisions("send") and st.unanswered_proactive_count == unanswered
            and (st.total_proactives_sent or 0) == 0 and not st.morning_message_sent
            and st.wind_snooze_resume_pending and t["status"] == "pending" and t["retry_count"] == 0
            and t["outcome"] is None and t["sent_message_id"] is None)


def run(name, fn):
    reset()
    try:
        fn()
    except Exception as e:  # a missing implementation shows up here
        import traceback
        traceback.print_exc()
        check(name, False, f"{type(e).__name__}: {e}")


# ======================= brief tests =======================

def test_claim_sent_actions():
    with db_lock:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(outbox)").fetchall()]
    check("outbox has sent_handled_at", "sent_handled_at" in cols)
    mem.add_outbox({"message_id": "c1", "kind": "wind", "conversation_id": CID, "conv_type": "direct",
                    "recipient_id": "owner", "recipient_transport_id": CID, "text": "t", "state": "queued"})
    now = int(time.time() * 1000)
    check("claim refused while queued", mem.claim_sent_actions("c1", now) is False)
    mem.set_outbox_state("c1", "sent")
    check("claim taken once sent", mem.claim_sent_actions("c1", now) is True)
    check("second claim refused", mem.claim_sent_actions("c1", now) is False)
    check("claim stamps sent_handled_at", mem.get_outbox("c1")["sent_handled_at"] == now)
    check("unknown id refused", mem.claim_sent_actions("nope", now) is False)


def test_queued_wind_records_nothing():
    tid = add_topic()
    s._check_wind_impulse()
    rows = outbox_rows("wind")
    check("one generation, one post", len(generated) == 1 and len(client.posts) == 1, f"{len(generated)} {len(client.posts)}")
    check("row queued, kind wind, posted id pre-generated (hex)", len(rows) == 1 and rows[0]["state"] == "queued"
          and re.fullmatch(r"[0-9a-f]{32}", rows[0]["message_id"]) is not None
          and client.posts[0]["message_id"] == rows[0]["message_id"], str(rows[0]["message_id"] if rows else None))
    meta = rows[0]["meta"] if rows else {}
    want = {"base_text": "SK:" + generated[0][1], "original_en": generated[0][1], "topic_id": tid,
            "impulse_score": SCORE, "accumulated_impulse": ACCUM, "threshold_offset": OFFSET, "threshold": THRESH}
    check("meta carries everything the sent actions need", meta == want, str(meta))
    check("queued: nothing recorded (no message, no send decision, topic pending, counters, flags)",
          nothing_recorded(tid))


def test_sent_push_records_proactive():
    tid = add_topic()
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    sent_ts = int(time.time() * 1000) + 1500
    code, _ = push(mid, "sent", sent_ts)
    check("sent push: 200 and still nothing recorded before the tick", code == 200 and nothing_recorded(tid))
    s._tick()
    msgs = messages()
    st = wstate()
    t = topic_row(tid)
    text = generated[0][1]
    check("one [JOI-WIND] message stored with the translated text, English kept",
          len(msgs) == 1 and msgs[0]["content_text"] == f"[JOI-WIND] SK:{text}"
          and msgs[0]["translated_text"] == f"[JOI-WIND] {text}" and msgs[0]["direction"] == "outbound"
          and msgs[0]["conversation_id"] == CID, str(msgs))
    check("stored timestamp is Signal's timestamp from the push", bool(msgs) and msgs[0]["timestamp"] == sent_ts)
    d = decisions("send")
    check("record_proactive_sent: one send decision with the send-time scores",
          len(d) == 1 and d[0]["selected_topic_id"] == tid and abs(d[0]["impulse_score"] - SCORE) < 1e-9
          and abs(d[0]["threshold"] - THRESH) < 1e-9 and d[0]["draft_message"] == "SK:" + text, str(d))
    check("topic awaiting response, linked to the stored message",
          t["status"] == "awaiting_response" and bool(msgs) and t["sent_message_id"] == msgs[0]["message_id"], str(t["status"]))
    check("unanswered +1, total +1, last_proactive_sent_at set",
          st.unanswered_proactive_count == 1 and st.total_proactives_sent == 1 and st.last_proactive_sent_at is not None)
    check("snooze resume acked, morning flag set", not st.wind_snooze_resume_pending and st.morning_message_sent)
    check("the tick that recorded it did not fire Wind again (topic marked before Wind ran)",
          len(generated) == 1 and len(client.posts) == 1, f"{len(generated)} {len(client.posts)}")
    check("row marked handled", mem.get_outbox(mid)["sent_handled_at"] is not None)


def test_in_flight_blocks_next_wind():
    """2026-11-24: mesh slow, six ticks -> one generation, one send."""
    tid = add_topic()
    add_topic("second topic")
    for _ in range(6):
        s._tick()
    check("six ticks while mesh is slow: one generation, one send", len(generated) == 1 and len(client.posts) == 1,
          f"generated={len(generated)} posts={len(client.posts)}")
    skips = decisions("skip", "in_flight")
    check("five skip decisions logged with reason in_flight", len(skips) == 5, str(len(skips)))
    res = orch.check_impulse_all()
    check("check_impulse_all result for an in-flight conversation",
          res == [(CID, False, "in_flight", None, 0.0, 0.0, 0.0, cfg.impulse_threshold)], str(res))
    check("still nothing recorded", nothing_recorded(tid))
    # never in flight forever: silent for 21 min -> dropped by the tick, Wind may fire again
    with db_lock:
        conn.execute("UPDATE outbox SET updated_at = ?", (int(time.time() * 1000) - 21 * 60_000,))
        conn.commit()
    s._tick()
    check("row silent 21 min: dropped, gate open again, next Wind generated",
          outbox_rows("wind")[0]["state"] == "dropped" and len(generated) == 2, f"generated={len(generated)}")


def test_dropped_wind_leaves_topic_pending_untouched():
    tid = add_topic()
    orch.state_manager.update_state(CID, unanswered_proactive_count=1)
    client.answer = lambda p: httpx.ReadTimeout("slow")
    s._check_wind_impulse()
    rows = outbox_rows("wind")
    check("mesh unreachable: row dropped", len(rows) == 1 and rows[0]["state"] == "dropped")
    check("dropped at once: no retry_count change, no outcome, unanswered unchanged, nothing stored",
          nothing_recorded(tid, unanswered=1))
    s._tick()
    check("dropped row is not in flight: the next tick tries the same topic again, still nothing recorded",
          len(generated) == 2 and not mem.has_wind_in_flight(CID) and nothing_recorded(tid, unanswered=1),
          f"generated={len(generated)}")
    reset()
    tid = add_topic()
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    mem.set_outbox_state(mid, "dropped")  # mesh shutting_down listed it
    s._tick()
    check("queued then dropped: topic untouched, nothing recorded; next tick sends anew (queued)",
          nothing_recorded(tid) and len(generated) == 2 and outbox_rows("wind")[-1]["state"] == "queued",
          f"generated={len(generated)}")


def test_late_sent_after_drop_records():
    tid = add_topic()
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    mem.set_outbox_state(mid, "dropped")
    s._handle_sent_outbox() if hasattr(s, "_handle_sent_outbox") else None
    check("dropped: nothing recorded", nothing_recorded(tid))
    push(mid, "sent", int(time.time() * 1000))
    s._tick()
    check("late sent after drop: recorded once", len(messages()) == 1 and len(decisions("send")) == 1
          and topic_row(tid)["status"] == "awaiting_response" and wstate().unanswered_proactive_count == 1)


def test_wakeup_kept_scheduled_until_sent():
    now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    due = now - timedelta(minutes=5)
    orch.state_manager.update_state(CID, wakeup_send_at=due, last_user_interaction_at=now - timedelta(days=3))
    check("wake-up due before the send", s._should_send_wakeup_for(CID, now, UTC))
    s._send_wakeup_proactive(CID, now, UTC)
    rows = outbox_rows("wakeup")
    st = wstate()
    check("wake-up queued: row queued with meta", len(rows) == 1 and rows[0]["state"] == "queued"
          and rows[0]["meta"] == {"base_text": "SK:" + generated[0][1], "original_en": generated[0][1]},
          str(rows[0]["meta"] if rows else None))
    check("queued: still scheduled, nothing stored, no proactive time, no flags",
          st.wakeup_send_at is not None and not messages() and st.last_proactive_sent_at is None
          and st.last_outbound_at is not None  # record_outbound in _send_to_mesh: generic, unchanged
          and not st.morning_message_sent and st.wind_snooze_resume_pending)
    check("in flight: wake-up not due again", not s._should_send_wakeup_for(CID, now, UTC))
    sent_ts = int(time.time() * 1000) + 2000
    push(rows[0]["message_id"], "sent", sent_ts)
    s._tick()
    st = wstate()
    msgs = messages()
    sent_dt = datetime.fromtimestamp(sent_ts / 1000, tz=UTC)
    check("sent: [JOI-WAKEUP] stored with Signal's timestamp, English kept",
          len(msgs) == 1 and msgs[0]["content_text"] == f"[JOI-WAKEUP] SK:{generated[0][1]}"
          and msgs[0]["translated_text"] == f"[JOI-WAKEUP] {generated[0][1]}" and msgs[0]["timestamp"] == sent_ts, str(msgs))
    check("sent: wakeup_send_at cleared, last_proactive_sent_at/last_outbound_at = send time",
          st.wakeup_send_at is None and st.last_proactive_sent_at is not None
          and abs((st.last_proactive_sent_at - sent_dt).total_seconds()) < 1
          and abs((st.last_outbound_at - sent_dt).total_seconds()) < 1, f"{st.last_proactive_sent_at} {sent_dt}")
    check("sent: ack + morning flag; fire times and unanswered untouched (wake-up is not a regular Wind)",
          not st.wind_snooze_resume_pending and st.morning_message_sent and not st.proactive_fire_times
          and st.unanswered_proactive_count == 0)
    check("sent: one generation, one post", len(generated) == 1 and len(client.posts) == 1)
    # queued, then lost by a mesh restart: stays scheduled, due again once not in flight
    reset()
    orch.state_manager.update_state(CID, wakeup_send_at=due, last_user_interaction_at=now - timedelta(days=3))
    s._send_wakeup_proactive(CID, now, UTC)
    mem.set_outbox_state(outbox_rows("wakeup")[0]["message_id"], "dropped")
    check("queued then dropped wake-up: still scheduled, due again, nothing recorded",
          wstate().wakeup_send_at is not None and s._should_send_wakeup_for(CID, now, UTC) and not messages())


def test_wakeup_send_false_gives_up():
    """Controller ruling: _send_to_mesh False -> clear wakeup_send_at, record nothing else."""
    now = datetime.now(UTC)
    due = now - timedelta(minutes=5)
    for name, answer in [("dropped", lambda p: httpx.ConnectError("mesh down")),
                         ("failed", lambda p: Resp(503, {"status": "error", "error": "kill_switch_active"}))]:
        reset()
        orch.state_manager.update_state(CID, wakeup_send_at=due, last_user_interaction_at=now - timedelta(days=3))
        client.answer = answer
        s._send_wakeup_proactive(CID, now, UTC)
        st = wstate()
        rows = outbox_rows("wakeup")
        check(f"wake-up {name}: row {name}, wakeup_send_at cleared", len(rows) == 1 and rows[0]["state"] == name
              and st.wakeup_send_at is None, f"{rows[0]['state'] if rows else None} {st.wakeup_send_at}")
        check(f"wake-up {name}: nothing else set (no proactive/outbound time, no flags, no message)",
              st.last_proactive_sent_at is None and st.last_outbound_at is None and not st.morning_message_sent
              and st.wind_snooze_resume_pending and st.unanswered_proactive_count == 0 and not messages())
        client.answer = queued()
        s._tick()
        check(f"wake-up {name}: next tick does not regenerate it", len(generated) == 1 and len(client.posts) == 1,
              f"generated={len(generated)} posts={len(client.posts)}")


def test_delivered_before_sent_records_once():
    tid = add_topic()
    s._check_wind_impulse()
    row = outbox_rows("wind")[0]
    mid = row["message_id"]
    push(mid, "delivered")
    push(mid, "sent", int(time.time() * 1000) + 99_000)  # refused: forward-only
    check("row stays delivered", mem.get_outbox(mid)["state"] == "delivered")
    s._tick()
    msgs = messages()
    check("delivered then sent: one record", len(msgs) == 1 and len(decisions("send")) == 1
          and wstate().unanswered_proactive_count == 1 and topic_row(tid)["status"] == "awaiting_response")
    check("no Signal timestamp known: stored time is the queue time", bool(msgs) and msgs[0]["timestamp"] == row["created_at"])
    push(mid, "read")
    s._tick()
    check("read later: still one record", len(messages()) == 1 and len(decisions("send")) == 1)


def test_sent_actions_claimed_once():
    tid = add_topic()
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    push(mid, "sent", int(time.time() * 1000))
    code, _ = push(mid, "sent", int(time.time() * 1000))  # mesh retry: state unchanged
    check("duplicate sent push: 200", code == 200)
    s._tick()
    s._tick()
    check("two sent pushes: one record", len(messages()) == 1 and len(decisions("send")) == 1
          and wstate().unanswered_proactive_count == 1)
    row = mem.get_outbox(mid)
    s.on_outbox_state(row, "sent")
    s.on_outbox_state(row, "sent")
    s._tick()
    check("direct hook calls after the claim: still one record", len(messages()) == 1 and len(decisions("send")) == 1)
    # legacy mesh (200 ok): recorded right away on the scheduler thread, once
    reset()
    tid = add_topic()
    client.answer = legacy_ok
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    check("legacy ok: row sent and recorded in the same call", mem.get_outbox(mid)["state"] == "sent"
          and len(messages()) == 1 and len(decisions("send")) == 1 and topic_row(tid)["status"] == "awaiting_response")
    check("legacy ok: stored time is the queue time", messages()[0]["timestamp"] == mem.get_outbox(mid)["created_at"])
    push(mid, "delivered")
    s._tick()
    check("legacy ok + later receipt: still one record", len(messages()) == 1 and len(decisions("send")) == 1)


# ======================= controller rulings =======================

def test_thread_rule():
    add_topic()
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    calls_by_thread.clear()
    result = {}
    t = threading.Thread(target=lambda: result.update(r=push(mid, "sent", int(time.time() * 1000))))
    t.start()
    t.join(5)
    tid_ = t.ident
    used = sorted({w for (i, w) in calls_by_thread if i == tid_})
    check("push thread touched only get_outbox/set_outbox_state", used == ["get_outbox", "set_outbox_state"], str(used))
    check("push thread: nothing recorded yet, id queued", result.get("r", (0,))[0] == 200 and not messages()
          and getattr(s, "_sent_outbox_ids", None) is not None and s._sent_outbox_ids.qsize() == 1)
    calls_by_thread.clear()
    s._tick()
    me = threading.get_ident()
    check("the tick (scheduler thread) did the recording", len(messages()) == 1
          and all(i == me for (i, w) in calls_by_thread))
    # filters
    q0 = s._sent_outbox_ids.qsize()
    s.on_outbox_state({"message_id": "r1", "kind": "reply", "state": "sent"}, "sent")
    s.on_outbox_state({"message_id": "w1", "kind": "wind", "state": "stalled"}, "stalled")
    s.on_outbox_state({"message_id": "w2", "kind": "wakeup", "state": "read"}, "read")
    check("hook queues only wind/wakeup rows in sent/delivered/read", s._sent_outbox_ids.qsize() == q0 + 1)


def test_endpoint_hook():
    calls = []
    real = s.on_outbox_state
    try:
        s.on_outbox_state = lambda row, state: calls.append((row["message_id"], row["state"], state))
        mem.add_outbox({"message_id": "e1", "kind": "reply", "conversation_id": CID, "conv_type": "direct",
                        "recipient_id": "owner", "recipient_transport_id": CID, "text": "t", "state": "queued"})
        push("e1", "stalled")
        check("not sent yet: hook not called", calls == [])
        push("e1", "sent", 5)
        push("e1", "sent", 5)
        push("e1", "stalled")
        check("hook called whenever the row is now sent/delivered/read, changed or not",
              calls == [("e1", "sent", "sent"), ("e1", "sent", "sent"), ("e1", "sent", "stalled")], str(calls))

        def boom(row, state):
            raise RuntimeError("hook broke")
        s.on_outbox_state = boom
        before = len(cap.records)
        code, body = push("e1", "delivered")
        errs = [r for r in cap.records[before:] if r.levelno >= logging.ERROR]
        check("hook error: still 200, row updated, error logged", code == 200 and body == {"status": "ok"}
              and mem.get_outbox("e1")["state"] == "delivered" and len(errs) == 1, str([r.getMessage() for r in errs]))
        check("hook error log carries ids only", bool(errs) and getattr(errs[0], "message_id", None) == "e1"
              and "hook broke" not in " ".join(str(v) for v in errs[0].__dict__.values()))
    finally:
        s.on_outbox_state = real


def _push_in_window(mid, ts):
    """A stub between the tick's drain and its gates that delivers mesh's sent push."""
    done = []

    def daily(*a, **k):
        if not done:
            done.append(push(mid, "sent", ts))
        return False
    return daily


def test_unrecorded_sent_counts_in_flight():
    now = int(time.time() * 1000)

    def mk(mid, kind, state, upd_min=1, cid=CID):
        mem.add_outbox({"message_id": mid, "kind": kind, "conversation_id": cid, "conv_type": "direct",
                        "recipient_id": "owner", "recipient_transport_id": cid, "text": "t", "state": state,
                        "created_at": now - upd_min * 60_000, "updated_at": now - upd_min * 60_000})
    mk("u1", "wind", "sent")
    check("sent but not recorded: still in flight", mem.has_wind_in_flight(CID))
    mem.claim_sent_actions("u1", now)
    check("recorded: no longer in flight", not mem.has_wind_in_flight(CID))
    mk("u2", "wakeup", "delivered", upd_min=21)
    check("unrecorded but older than 20 min: not in flight", not mem.has_wind_in_flight(CID))
    mk("u3", "reply", "sent", cid="+1234567899")
    check("other kinds never count", not mem.has_wind_in_flight("+1234567899"))
    mk("u4", "wind", "stalled", cid="+1234567898")
    check("stalled still counts", mem.has_wind_in_flight("+1234567898"))


def test_sent_inside_tick_window_wind():
    """Review: sent lands between the drain and the Wind gate (slow mesh, 2026-11-24)."""
    tid = add_topic()
    add_topic("second topic")
    s._tick()
    mid = outbox_rows("wind")[0]["message_id"]
    real_daily = s._should_run_daily_tasks_for
    s._should_run_daily_tasks_for = _push_in_window(mid, int(time.time() * 1000))
    try:
        s._tick()
    finally:
        s._should_run_daily_tasks_for = real_daily
    check("wind: sent inside the window -> one generation, one post", len(generated) == 1 and len(client.posts) == 1,
          f"generated={len(generated)} posts={len(client.posts)}")
    check("wind: recorded before the gate (topic awaiting, cooldown set), once",
          topic_row(tid)["status"] == "awaiting_response" and len(decisions("send")) == 1 and len(messages()) == 1
          and wstate().last_proactive_sent_at is not None)
    # second layer: even without the pre-gate recording, the gate counts the unrecorded sent row
    reset()
    tid = add_topic()
    add_topic("second topic")
    s._tick()
    mid = outbox_rows("wind")[0]["message_id"]
    real_rec = s.record_sent_for_conversation
    s.record_sent_for_conversation = lambda cid: 0
    s._should_run_daily_tasks_for = _push_in_window(mid, int(time.time() * 1000))
    try:
        s._tick()
    finally:
        s._should_run_daily_tasks_for = real_daily
        s.record_sent_for_conversation = real_rec
    check("wind: without the pre-gate recording the in-flight gate still holds", len(generated) == 1
          and decisions("skip", "in_flight"), f"generated={len(generated)}")
    s._tick()
    check("wind: next tick's drain records it, still one generation", len(generated) == 1 and len(decisions("send")) == 1)


def test_sent_inside_tick_window_wakeup():
    old = (cfg.quiet_hours_start, cfg.quiet_hours_end)
    cfg.quiet_hours_start, cfg.quiet_hours_end = 0, 0  # no quiet hours: the test must not depend on the clock
    real_daily = s._should_run_daily_tasks_for
    try:
        now = datetime.now(UTC)
        orch.state_manager.update_state(CID, wakeup_send_at=now - timedelta(minutes=5),
                                        last_user_interaction_at=now - timedelta(days=3))
        s._tick()
        rows = outbox_rows("wakeup")
        check("wake-up: first tick sends one (queued)", len(rows) == 1 and rows[0]["state"] == "queued" and len(generated) == 1)
        s._should_run_daily_tasks_for = _push_in_window(rows[0]["message_id"], int(time.time() * 1000))
        s._tick()
        st = wstate()
        check("wake-up: sent inside the window -> one generation, one post", len(generated) == 1 and len(client.posts) == 1,
              f"generated={len(generated)} posts={len(client.posts)}")
        check("wake-up: recorded before the gate (scheduled time cleared, message stored once)",
              st.wakeup_send_at is None and len(messages()) == 1 and st.last_proactive_sent_at is not None)
    finally:
        s._should_run_daily_tasks_for = real_daily
        cfg.quiet_hours_start, cfg.quiet_hours_end = old


def test_unrecorded_index_used():
    check("schema has idx_outbox_unrecorded", _unrec_idx is not None)

    def plan(sql, params):
        with db_lock:
            return " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())
    # the store's own SQL, captured from the real methods
    seen = []

    class Spy:
        def execute(self, sql, params=()):
            seen.append((sql, params))
            return conn.execute(sql, params)

        def commit(self):
            conn.commit()

    spy = Mem()
    spy._connect = lambda: Spy()
    MemoryStore.get_unrecorded_sent(spy, CID)
    MemoryStore.has_wind_in_flight(spy, CID)
    MemoryStore.get_unrecorded_sent(spy)
    plans = [plan(q, p) for q, p in seen]
    check("inbound lookup uses idx_outbox_unrecorded", len(plans) == 3 and "idx_outbox_unrecorded" in plans[0], plans[0] if plans else "")
    check("in-flight gate uses idx_outbox_unrecorded", len(plans) == 3 and "idx_outbox_unrecorded" in plans[1], plans[1] if len(plans) > 1 else "")
    seed_sql = seen[2][0] if len(seen) > 2 else ""
    check("restart seed: same filtered query, no conversation key (once at startup)",
          "sent_handled_at IS NULL" in seed_sql and "kind IN ('wind', 'wakeup')" in seed_sql
          and "conversation_id" not in seed_sql, plans[2] if len(plans) > 2 else "")
    print("    plans:", plans)


def test_db_error_fails_hard():
    import sqlite3 as _sq
    exits = []
    real_exit, real_sleep = os._exit, time.sleep
    os._exit = lambda code: exits.append(code)
    time.sleep = lambda secs: None
    real_on = s._on_wind_sent
    try:
        add_topic()
        s._check_wind_impulse()
        m1 = outbox_rows("wind")[0]["message_id"]
        push(m1, "sent", int(time.time() * 1000))

        def db_boom(row):
            raise _sq.OperationalError("disk I/O error")
        s._on_wind_sent = db_boom
        before = len(cap.records)
        s._handle_sent_outbox()
        crit = [r for r in cap.records[before:] if r.levelno >= logging.CRITICAL]
        check("drain: DatabaseError in the actions -> exit 78, critical log with ids only",
              exits == [78] and len(crit) == 1 and getattr(crit[0], "message_id", None) == m1
              and "disk I/O" not in " ".join(str(v) for v in crit[0].__dict__.values()), str(exits))
        # a ValueError is logged, the drain goes on to the next row
        exits.clear()
        reset()
        add_topic()
        s._check_wind_impulse()
        m2 = outbox_rows("wind")[0]["message_id"]
        mem.add_outbox({"message_id": "v2", "kind": "wind", "conversation_id": CID, "conv_type": "direct",
                        "recipient_id": "owner", "recipient_transport_id": CID, "text": "SK:q",
                        "meta": {"base_text": "SK:q", "original_en": "q", "topic_id": 999, "impulse_score": 0.7,
                                 "accumulated_impulse": 1.0, "threshold_offset": 0.0, "threshold": 0.6},
                        "state": "queued"})
        push(m2, "sent", int(time.time() * 1000))
        push("v2", "sent", int(time.time() * 1000))
        calls = []

        def val_boom(row):
            calls.append(row["message_id"])
            if row["message_id"] == m2:
                raise ValueError("bad value")
            return real_on(row)
        s._on_wind_sent = val_boom
        before = len(cap.records)
        s._handle_sent_outbox()
        errs = [r for r in cap.records[before:] if r.levelno == logging.ERROR]
        check("drain: ValueError logged (ids only), no exit, next row recorded",
              not exits and calls == [m2, "v2"] and len(errs) == 1 and getattr(errs[0], "message_id", None) == m2
              and len(messages()) == 1, f"exits={exits} calls={calls} errs={len(errs)}")
        # inbound path: a DatabaseError in the lookup or the actions fails hard too
        exits.clear()
        real_get = mem.get_unrecorded_sent
        mem.get_unrecorded_sent = lambda cid=None: (_ for _ in ()).throw(_sq.DatabaseError("malformed"))
        try:
            s.record_sent_for_conversation(CID)
        finally:
            mem.get_unrecorded_sent = real_get
        check("inbound: DatabaseError in the lookup -> exit 78", exits == [78], str(exits))
        exits.clear()
        reset()
        add_topic()
        s._check_wind_impulse()
        m3 = outbox_rows("wind")[0]["message_id"]
        push(m3, "sent", int(time.time() * 1000))
        s._on_wind_sent = db_boom
        s.record_sent_for_conversation(CID)
        check("inbound: DatabaseError in the actions -> exit 78", exits == [78], str(exits))
    finally:
        os._exit, time.sleep = real_exit, real_sleep
        s._on_wind_sent = real_on


F4_CHILD = r"""
import json, os, sqlite3, sys, time, types
sys.path[:0] = [p for p in sys.argv[1:3] if p]  # deps dir (may be empty), Joi
os.environ["JOI_REQUIRE_ENCRYPTED_DB"] = "0"
os.environ.pop("JOI_CURIOSITY_MODEL", None)
fake = types.ModuleType("sqlcipher3")  # an encrypted install's driver: error classes of its own


class Error(Exception):
    pass


class DatabaseError(Error):
    pass


class OperationalError(DatabaseError):
    pass


class ProgrammingError(DatabaseError):
    pass


for k, v in dict(Error=Error, DatabaseError=DatabaseError, OperationalError=OperationalError,
                 ProgrammingError=ProgrammingError, Row=sqlite3.Row, connect=sqlite3.connect,
                 Connection=sqlite3.Connection).items():
    setattr(fake, k, v)
sys.modules["sqlcipher3"] = fake
import memory.store as store_mod
from wind.config import WindConfig
from wind.orchestrator import WindOrchestrator
exits = []
os._exit = lambda code: exits.append(code)
time.sleep = lambda s: None


class Mem:
    def has_wind_in_flight(self, cid):
        raise DatabaseError("file is not a database")

    def get_conversation_tz(self, cid):
        return None


cfg = WindConfig(enabled=True, shadow_mode=False, allowlist=["+1234567890"])
conn = sqlite3.connect(":memory:")
orch = WindOrchestrator(db_connection_factory=lambda: conn, config=cfg, memory=Mem())
orch.topic_manager.expire_stale_topics = lambda: 0
orch.decision_logger.log_decision = lambda **k: None
res = orch.check_impulse_all(mesh_online=True)
print(json.dumps({"cipher": store_mod.SQLCIPHER_AVAILABLE, "stdlib_subclass": issubclass(DatabaseError, sqlite3.DatabaseError),
                  "exits": exits, "skips": [r[2] for r in res]}))
"""


def test_orchestrator_db_error_class():
    """F4: on an encrypted install (sqlcipher3, whose classes are not stdlib subclasses) a DB error in
    the impulse check, e.g. the in-flight gate, stops Joi (exit 78) like on a plain install."""
    import subprocess
    out = subprocess.run([sys.executable, "-I", "-c", F4_CHILD, os.environ.get("JOI_TEST_DEPS_JOI", ""), JOI], capture_output=True, text=True, timeout=120)
    try:
        data = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        data = {}
    check("F4 setup: the stand-in sqlcipher3 is used, its DatabaseError is no stdlib subclass",
          data.get("cipher") is True and data.get("stdlib_subclass") is False, out.stdout[-300:] + out.stderr[-600:])
    check("F4: a driver DB error in the in-flight gate -> exit 78 (not logged and skipped)",
          data.get("exits") == [78], str(data))
    import wind.orchestrator as orch_mod
    check("F4: the orchestrator uses the store's DB-error tuple and policy",
          getattr(orch_mod, "DB_ERRORS", None) is getattr(store_mod, "DB_ERRORS", 0)
          and getattr(orch_mod, "handle_db_error", None) is getattr(store_mod, "handle_db_error", 0))


def test_drain_survives_failing_row():
    t1 = add_topic("one")
    s._check_wind_impulse()
    m1 = outbox_rows("wind")[0]["message_id"]
    # second conversation's message, built by hand (same kind/meta shape)
    t2 = add_topic("two")
    mem.add_outbox({"message_id": "m2", "kind": "wind", "conversation_id": CID, "conv_type": "direct",
                    "recipient_id": "owner", "recipient_transport_id": CID, "text": "SK:x",
                    "meta": {"base_text": "SK:x", "original_en": "x", "topic_id": t2, "impulse_score": 0.7,
                             "accumulated_impulse": 1.0, "threshold_offset": 0.0, "threshold": 0.6},
                    "state": "queued"})
    with db_lock:
        conn.execute("UPDATE outbox SET meta = ? WHERE message_id = ?", (json.dumps({"base_text": "SK:y"}), m1))
        conn.commit()
    push(m1, "sent", 10)
    push("m2", "sent", int(time.time() * 1000))
    before = len(cap.records)
    s._handle_sent_outbox()
    errs = [r for r in cap.records[before:] if r.levelno >= logging.ERROR]
    check("broken row: error logged (ids only), next row still recorded",
          len(errs) == 1 and getattr(errs[0], "message_id", None) == m1 and len(decisions("send")) == 1
          and topic_row(t2)["status"] == "awaiting_response", str([(r.getMessage(), r.__dict__.get("message_id")) for r in errs]))
    push(m1, "sent", 10)
    s._handle_sent_outbox()
    check("broken row not retried (claim taken)", mem.get_outbox(m1)["sent_handled_at"] is not None
          and len(decisions("send")) == 1 and topic_row(t1)["status"] == "pending")


def test_topic_gone_still_records_state():
    tid = add_topic()
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    with db_lock:
        conn.execute("DELETE FROM pending_topics WHERE id = ?", (tid,))
        conn.commit()
    push(mid, "sent", int(time.time() * 1000))
    s._tick()
    st = wstate()
    check("topic gone while in flight: message stored, proactive counted, flags set",
          len(messages()) == 1 and st.unanswered_proactive_count == 1 and st.last_proactive_sent_at is not None
          and st.morning_message_sent and not st.wind_snooze_resume_pending)


def test_restart_between_push_and_tick():
    tid = add_topic()
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    push(mid, "sent", int(time.time() * 1000))
    # a sent reply row must not be picked up
    mem.add_outbox({"message_id": "rep1", "kind": "reply", "conversation_id": CID, "conv_type": "direct",
                    "recipient_id": "owner", "recipient_transport_id": CID, "text": "t", "state": "sent"})
    # Joi restarts before the tick: a fresh Scheduler, empty queue
    s2 = Scheduler(interval_seconds=60, startup_delay=0)
    for attr in ("_memory", "_wind_orchestrator", "_get_wind_config", "_generate_proactive_message",
                 "_send_to_mesh", "_InboundConversation"):
        setattr(s2, attr, getattr(s, attr))
    s2._startup_config_push = lambda: None
    s2._deliver_alerts = lambda: None
    mem.get_state = lambda key: None
    s2._running = False  # run the startup part only
    s2._scheduler_loop()
    check("restart: the unrecorded sent wind row is queued again (reply row ignored)", s2._sent_outbox_ids.qsize() == 1)
    s2._handle_sent_outbox()
    check("restart: recorded once by the new scheduler", len(messages()) == 1 and len(decisions("send")) == 1
          and topic_row(tid)["status"] == "awaiting_response")
    s3 = Scheduler(interval_seconds=60, startup_delay=0)
    s3._memory = mem
    s3._startup_config_push = lambda: None
    s3._deliver_alerts = lambda: None
    s3._running = False
    s3._scheduler_loop()
    check("second restart: a recorded row is not queued again", s3._sent_outbox_ids.empty())
    del mem.get_state


def test_inbound_reply_before_drain():
    """Controller ruling: the user's reply arrives after the sent push but before any tick."""
    tid = add_topic()
    orch.state_manager.update_state(CID, unanswered_proactive_count=0)
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    sent_ts = int(time.time() * 1000) - 3000
    push(mid, "sent", sent_ts)
    check("before the inbound: nothing recorded yet", nothing_recorded(tid))
    # the inbound path (receive_message), on a request thread
    result = {}

    def inbound():
        result["n"] = s.record_sent_for_conversation(CID)
        result["stored_before_context"] = [m["content_text"] for m in messages()]
        orch.record_user_interaction(CID, message_text="yes, let's do that", reply_to_id=str(sent_ts))
    t = threading.Thread(target=inbound)
    t.start()
    t.join(10)
    check("inbound: recorded one sent message", result.get("n") == 1, str(result.get("n")))
    check("inbound: [JOI-WIND] message stored before the reply is handled",
          result.get("stored_before_context") == [f"[JOI-WIND] SK:{generated[0][1]}"], str(result.get("stored_before_context")))
    t_ = topic_row(tid)
    st = wstate()
    check("inbound: the quoted reply credited engagement (direct reply match on Signal's timestamp)",
          t_["outcome"] == "engaged" and (st.total_engaged or 0) == 1, f"outcome={t_['outcome']} engaged={st.total_engaged}")
    check("inbound: unanswered back to 0", st.unanswered_proactive_count == 0)
    s._tick()
    st = wstate()
    check("next tick: drain records nothing twice, no +1 unanswered",
          len(messages()) == 1 and len(decisions("send")) == 1 and st.unanswered_proactive_count == 0
          and st.total_proactives_sent == 1)
    check("nothing left to record for the conversation", s.record_sent_for_conversation(CID) == 0
          and mem.get_unrecorded_sent(CID) == [])
    # a broken row on the inbound path never raises into the user's message
    t2 = add_topic("two")
    mem.add_outbox({"message_id": "bad1", "kind": "wind", "conversation_id": CID, "conv_type": "direct",
                    "recipient_id": "owner", "recipient_transport_id": CID, "text": "SK:z",
                    "meta": {"base_text": "SK:z"}, "state": "sent"})
    try:
        n = s.record_sent_for_conversation(CID)
        raised = False
    except Exception:
        raised, n = True, None
    check("inbound: a broken row is logged, not raised, not counted", not raised and n == 0, str(n))


def test_inbound_waits_for_running_drain():
    tid = add_topic()
    s._check_wind_impulse()
    mid = outbox_rows("wind")[0]["message_id"]
    push(mid, "sent", int(time.time() * 1000))
    entered, release = threading.Event(), threading.Event()
    real = s._on_wind_sent

    def slow(row):
        entered.set()
        release.wait(5)
        real(row)
    s._on_wind_sent = slow
    try:
        drain = threading.Thread(target=s._handle_sent_outbox)
        drain.start()
        entered.wait(5)
        seen = {}

        def inbound():
            seen["n"] = s.record_sent_for_conversation(CID)
            seen["status"] = topic_row(tid)["status"]
        t = threading.Thread(target=inbound)
        t.start()
        t.join(0.3)
        waiting = t.is_alive()
        release.set()
        drain.join(5)
        t.join(5)
    finally:
        s._on_wind_sent = real
    check("inbound waits while the drain records the same row, then sees it recorded",
          waiting and seen.get("n") == 0 and seen.get("status") == "awaiting_response" and len(messages()) == 1, str(seen))


def test_inbound_call_site():
    """receive_message records sent Wind rows before any record_user_interaction / reply context."""
    fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "receive_message"][0]
    rec_line, try_ok = None, False
    for node in ast.walk(fn):
        if isinstance(node, ast.Try):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and getattr(sub.func, "attr", None) == "record_sent_for_conversation":
                    try_ok = any(isinstance(h.type, ast.Name) and h.type.id == "Exception" for h in node.handlers)
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "record_sent_for_conversation":
            rec_line = node.lineno
    rui = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
           and getattr(n.func, "attr", None) == "record_user_interaction"]
    pwl = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.FunctionDef) and n.name == "process_with_llm"]
    guarded = any(isinstance(n, ast.If) and "scheduler" in ast.unparse(n.test)
                  and any(getattr(c.func, "attr", None) == "record_sent_for_conversation"
                          for c in ast.walk(n) if isinstance(c, ast.Call)) for n in ast.walk(fn))
    check("receive_message calls record_sent_for_conversation before every record_user_interaction and the reply",
          rec_line is not None and rui and pwl and rec_line < min(rui) and rec_line < pwl[0], f"{rec_line} {rui} {pwl}")
    check("call is guarded (scheduler present) and wrapped in try/except Exception", guarded and try_ok)


def test_no_text_in_logs():
    leaked = []
    for rec in cap.records:
        blob = " ".join(str(v) for v in rec.__dict__.values()) + " " + rec.getMessage()
        for t in TEXTS:
            if t in blob:
                leaked.append((rec.name, rec.getMessage()[:80], t))
    check("no message text in any log record", not leaked, str(leaked[:3]))


for nm, f in [
    ("claim_sent_actions", test_claim_sent_actions),
    ("queued_wind_records_nothing", test_queued_wind_records_nothing),
    ("sent_push_records_proactive", test_sent_push_records_proactive),
    ("in_flight_blocks_next_wind", test_in_flight_blocks_next_wind),
    ("dropped_wind_leaves_topic_pending_untouched", test_dropped_wind_leaves_topic_pending_untouched),
    ("late_sent_after_drop_records", test_late_sent_after_drop_records),
    ("wakeup_kept_scheduled_until_sent", test_wakeup_kept_scheduled_until_sent),
    ("delivered_before_sent_records_once", test_delivered_before_sent_records_once),
    ("sent_actions_claimed_once", test_sent_actions_claimed_once),
    ("thread_rule", test_thread_rule),
    ("endpoint_hook", test_endpoint_hook),
    ("drain_survives_failing_row", test_drain_survives_failing_row),
    ("topic_gone_still_records_state", test_topic_gone_still_records_state),
    ("restart_between_push_and_tick", test_restart_between_push_and_tick),
    ("wakeup_send_false_gives_up", test_wakeup_send_false_gives_up),
    ("inbound_reply_before_drain", test_inbound_reply_before_drain),
    ("inbound_waits_for_running_drain", test_inbound_waits_for_running_drain),
    ("inbound_call_site", test_inbound_call_site),
    ("unrecorded_sent_counts_in_flight", test_unrecorded_sent_counts_in_flight),
    ("sent_inside_tick_window_wind", test_sent_inside_tick_window_wind),
    ("sent_inside_tick_window_wakeup", test_sent_inside_tick_window_wakeup),
    ("unrecorded_index_used", test_unrecorded_index_used),
    ("db_error_fails_hard", test_db_error_fails_hard),
    ("orchestrator_db_error_class", test_orchestrator_db_error_class),  # final fix wave F4
    ("no_text_in_logs", test_no_text_in_logs),
]:
    run(nm, f)

print("FAILS:", fails)
sys.exit(1 if fails else 0)
