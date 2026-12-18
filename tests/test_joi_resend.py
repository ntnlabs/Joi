"""Joi delivery-state endpoints, resend rules and outbox retries (Task 6).

Real outbox CREATE TABLE on in-memory SQLite, real MemoryStore methods, the real
_send_to_mesh against a fake mesh client, handlers + routes extracted from server.py
via AST and mounted on a small FastAPI app, and the real Scheduler class.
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
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from typing import Callable, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
JOI = str(REPO / "execution" / "joi")
if os.environ.get("JOI_TEST_DEPS_JOI"):  # fastapi + httpx, from pip --target (see run_all.sh)
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
sys.path.insert(0, JOI)
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
import httpx  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import memory.store as store_mod  # noqa: E402
from memory.store import MemoryStore  # noqa: E402
import api.scheduler as sched_mod  # noqa: E402
from api.scheduler import Scheduler  # noqa: E402

SERVER = JOI + "/api/server.py"
SCHED = JOI + "/api/scheduler.py"
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


# ---------- log capture: no message text may ever reach a log record ----------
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

# ---------- store on the real CREATE TABLE ----------
conn = sqlite3.connect(":memory:", check_same_thread=False)
conn.row_factory = sqlite3.Row
create = re.search(r"CREATE TABLE IF NOT EXISTS outbox \(.*?\);", store_mod.SCHEMA_SQL, re.S)
create_idx = re.search(r"CREATE INDEX IF NOT EXISTS idx_outbox_state[^;]*;", store_mod.SCHEMA_SQL)
conn.execute(create.group(0))
conn.execute(create_idx.group(0))
db_lock = threading.RLock()  # the test shares one connection between threads


class Mem:
    def _connect(self):
        return conn
    _OUTBOX_ORDER = MemoryStore._OUTBOX_ORDER
    _OUTBOX_TERMINAL = MemoryStore._OUTBOX_TERMINAL
    _outbox_row = staticmethod(MemoryStore._outbox_row)
    stored = []

    def _locked(fn):
        def wrap(self, *a, **k):
            with db_lock:
                return fn(self, *a, **k)
        return wrap
    add_outbox = _locked(MemoryStore.add_outbox)
    get_outbox = _locked(MemoryStore.get_outbox)
    set_outbox_state = _locked(MemoryStore.set_outbox_state)
    get_outbox_in_states = _locked(MemoryStore.get_outbox_in_states)
    has_wind_in_flight = _locked(MemoryStore.has_wind_in_flight)
    drop_stale_in_flight = _locked(MemoryStore.drop_stale_in_flight)
    purge_outbox = _locked(MemoryStore.purge_outbox)
    if hasattr(MemoryStore, "claim_resend"):  # final fix wave F3: claim + insert in one transaction
        claim_resend = _locked(MemoryStore.claim_resend)

    def get_conversation_zoneinfo(self, conversation_id):
        return ZoneInfo("Europe/Bratislava")

    def store_message(self, **kw):  # resends must never call this
        self.stored.append(kw)


mem = Mem()


# ---------- fake mesh ----------
class Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._body = body

    def json(self):
        return self._body


def queued(epoch):
    return lambda p: Resp(202, {"status": "queued", "data": {"message_id": p["message_id"], "epoch": epoch}})


class Client:
    def __init__(self):
        self.posts = []
        self.answer = queued("E2")
        self.gate = None          # threading.Event: a post waits for it
        self.entered = threading.Event()

    def post(self, url, content=None, headers=None):
        p = json.loads(content)
        self.posts.append(p)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10)
        a = self.answer(p)
        if isinstance(a, Exception):
            raise a
        return a


client = Client()


class FakeTime:
    """time.time() is fixed while FIXED_MS is set; everything else is the real time module."""
    FIXED_MS = None

    def __getattr__(self, n):
        return getattr(time, n)

    def sleep(self, s):  # a fixed clock must never turn the send cooldown into a long wait
        if self.FIXED_MS is None:
            time.sleep(s)

    def time(self):
        return time.time() if self.FIXED_MS is None else self.FIXED_MS / 1000


fake_time = FakeTime()


class Limiter:
    def __init__(self):
        self.calls = []
        self.allow = True

    def check_and_record(self, is_critical=False):
        self.calls.append(is_critical)
        return (True, "") if (self.allow or is_critical) else (False, "rate_limited")


limiter = Limiter()
status_calls = []
fake_scheduler = SimpleNamespace(on_outbox_state=lambda row, state: status_calls.append((row["message_id"], row["state"], state)))

# ---------- server.py pieces via AST ----------
tree = ast.parse(open(SERVER).read())
want_fns = {"_send_to_mesh", "_classify_mesh_answer", "_resend_outbox_row", "_start_resend_pass",
            "_run_resend_pass", "_push_payload", "_apply_message_status", "_apply_mesh_lifecycle",
            "mesh_message_status", "mesh_lifecycle"}
want_vars = {"_MESH_STICKY_REASONS", "RESEND_MAX_AGE_HOURS", "_MESH_PUSH_STATES", "_status_push_lock", "_resend_pass_lock",
             "_mesh_up_epoch", "_resend_thread"}


def _assign_names(n):
    if isinstance(n, ast.Assign):
        return {t.id for t in n.targets if isinstance(t, ast.Name)}
    if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
        return {n.target.id}
    return set()


fns = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in want_fns]
vars_ = [n for n in tree.body if _assign_names(n) & want_vars]
got_fns = {f.name for f in fns}
got_vars = set().union(*[_assign_names(n) for n in vars_]) if vars_ else set()
check("server.py has the new functions", got_fns == want_fns, f"missing={sorted(want_fns - got_fns)}")
check("server.py has the new module values", got_vars >= want_vars, f"missing={sorted(want_vars - got_vars)}")

app = FastAPI()
ns = {
    "json": json, "time": fake_time, "datetime": datetime, "ZoneInfo": ZoneInfo, "duration_label": store_mod.duration_label, "logging": logging, "httpx": httpx, "uuid": uuid, "threading": threading,
    "Optional": Optional, "Tuple": Tuple, "Dict": dict, "Any": object, "List": list,
    "InboundConversation": SimpleNamespace,
    "logger": logging.getLogger("joi.api"),
    "outbound_limiter": limiter,
    "RESPONSE_COOLDOWN_GROUP_SECONDS": 0, "RESPONSE_COOLDOWN_DM_SECONDS": 0,
    "_get_send_lock": lambda cid: threading.Lock(),
    "_send_locks_lock": threading.Lock(),
    "_last_send_times": {},
    "settings": SimpleNamespace(mesh_url="http://mesh"),
    "_get_current_hmac_secret": lambda: None,
    "create_request_headers": lambda b, s: {},
    "_get_mesh_client": lambda: client,
    "memory": mem,
    "wind_orchestrator": SimpleNamespace(record_outbound=lambda cid: None),
    "scheduler": fake_scheduler,
    "app": app, "Request": Request, "JSONResponse": JSONResponse, "run_in_threadpool": run_in_threadpool,
    # Task 12: the lifecycle handler and the resend pass also keep the mesh online state (tested in
    # test_mesh_offline.py); stubbed here
    "Callable": Callable,
    "_now_ms": lambda: int(fake_time.time() * 1000),
    "_set_mesh_offline": lambda reason: None,
    "_set_mesh_online": lambda source, now_ms=None, in_sync_stop=None: None,
    "on_mesh_online": lambda info: None,
    # final fix wave: the label shared with the scheduler (F6) and the one DB-error policy (F3/F5)
    "delay_label": getattr(sched_mod, "delay_label", None),
    "handle_db_error": getattr(store_mod, "handle_db_error", None),
    "db_wait_on_lock": store_mod.db_wait_on_lock,  # Task 15: the wait tier
    "_DB_ERRORS": getattr(store_mod, "DB_ERRORS", (sqlite3.DatabaseError,)),
}
exec(compile(ast.Module(body=vars_ + fns, type_ignores=[]), SERVER, "exec"), ns)
real_send = ns.get("_send_to_mesh")
send_calls = []


def recording_send(*a, **kw):
    send_calls.append(kw)
    return real_send(*a, **kw)


ns["_send_to_mesh"] = recording_send
http = TestClient(app)

# ---------- scheduler (real class) ----------
sched = Scheduler(interval_seconds=60, startup_delay=0)
sched._memory = mem
sched._send_to_mesh = recording_send
sched._InboundConversation = lambda type, id: SimpleNamespace(type=type, id=id)

DM = "+1234567890"
TEXTS = set()


def now_ms():
    return int(fake_time.time() * 1000)


def mk(kind="reply", state="queued", epoch="E1", text=None, meta=None, age_min=1, upd_min=None, reply_to=None, mid=None):
    mid = mid or f"{kind}-{uuid.uuid4().hex[:8]}"
    text = text or f"txt-{uuid.uuid4().hex[:10]}"
    TEXTS.add(text)
    m = {"base_text": text}
    m.update(meta or {})
    created = now_ms() - int(age_min * 60_000)
    updated = now_ms() - int((upd_min if upd_min is not None else age_min) * 60_000)
    mem.add_outbox({"message_id": mid, "kind": kind, "conversation_id": DM, "conv_type": "direct",
                    "recipient_id": "owner", "recipient_transport_id": DM, "reply_to": reply_to, "text": text,
                    "meta": m, "state": state, "mesh_epoch": epoch, "created_at": created, "updated_at": updated})
    return mid


def st(mid):
    r = mem.get_outbox(mid)
    return r["state"] if r else None


def resends_of(mid):
    rows = conn.execute("SELECT message_id FROM outbox").fetchall()
    return [mem.get_outbox(r[0]) for r in rows if mem.get_outbox(r[0])["meta"].get("resend_of") == mid]


def clear_outbox():
    with db_lock:
        conn.execute("DELETE FROM outbox")
        conn.commit()
    client.posts.clear()
    send_calls.clear()
    client.answer = queued("E2")
    client.gate = None
    limiter.allow = True
    fake_time.FIXED_MS = None


def up(epoch="E2"):
    """Lifecycle up over HTTP, then wait for the background pass."""
    r = http.post("/api/v1/mesh/lifecycle", json={"event": "up", "epoch": epoch, "unsent": []})
    t = ns.get("_resend_thread")
    if t is not None:
        t.join(10)
    return r


def run(name, fn):
    clear_outbox()
    try:
        fn()
    except Exception as e:  # a missing implementation shows up here
        import traceback
        traceback.print_exc()
        check(name, False, f"{type(e).__name__}: {e}")


# ======================= brief tests =======================

def test_status_push_updates_row():
    mid = mk(state="queued", epoch="E2")
    status_calls.clear()
    r = http.post("/api/v1/message/status", json={"message_id": mid, "state": "sent", "signal_timestamp": 1700000000123, "reason": None})
    row = mem.get_outbox(mid)
    check("status push: 200, row sent, timestamp stored", r.status_code == 200 and row["state"] == "sent"
          and row["signal_timestamp"] == 1700000000123, f"{r.status_code} {row['state']}")
    check("status push: on_outbox_state called once with the row after the change",
          status_calls == [(mid, "sent", "sent")], str(status_calls))
    r = http.post("/api/v1/message/status", json={"message_id": mid, "state": "sent", "signal_timestamp": 1700000000123, "reason": None})
    # Task 7: the hook runs for every push while the row is sent/delivered/read (the claim dedupes)
    check("duplicate push: 200, on_outbox_state called again (row still sent)",
          r.status_code == 200 and status_calls[1:] == [(mid, "sent", "sent")], str(status_calls))
    r = http.post("/api/v1/message/status", json={"message_id": mid, "state": "stalled", "signal_timestamp": None, "reason": None})
    check("refused (backward) change: 200, row unchanged, hook told the row is still sent",
          r.status_code == 200 and st(mid) == "sent" and status_calls[2:] == [(mid, "sent", "stalled")], str(status_calls))
    r = http.post("/api/v1/message/status", json={"message_id": mid, "state": "delivered", "signal_timestamp": 1700000000123, "reason": None})
    check("sent -> delivered reported", r.status_code == 200 and st(mid) == "delivered" and status_calls[-1] == (mid, "delivered", "delivered"))
    d = mk(state="dropped", epoch="E1")
    http.post("/api/v1/message/status", json={"message_id": d, "state": "sent", "signal_timestamp": 5, "reason": None})
    check("late sent on a dropped row is applied and reported", st(d) == "sent" and status_calls[-1] == (d, "sent", "sent"))
    f = mk(state="stalled", epoch="E2")
    r = http.post("/api/v1/message/status", json={"message_id": f, "state": "failed", "signal_timestamp": None, "reason": "expired"})
    check("failed push applied", r.status_code == 200 and st(f) == "failed")


def test_shutting_down_marks_dropped():
    a = mk(state="queued", epoch="E1")
    b = mk(state="stalled", epoch="E1")
    c = mk(state="sent", epoch="E1")
    keep = mk(state="queued", epoch="E1")
    r = http.post("/api/v1/mesh/lifecycle", json={"event": "shutting_down", "epoch": "E1", "unsent": [a, b, c, "no-such-id"]})
    check("shutting_down: 200, listed rows dropped", r.status_code == 200 and st(a) == "dropped" and st(b) == "dropped",
          f"{r.status_code} {st(a)} {st(b)}")
    check("shutting_down: a sent row stays sent, unlisted row untouched", st(c) == "sent" and st(keep) == "queued")
    check("shutting_down: nothing resent yet", not client.posts)


def test_up_resends_reply_with_label():
    old = mk(kind="reply", state="dropped", epoch="E1", text="txt-reply-original-1", reply_to="in-msg-7", age_min=185)
    r = up("E2")
    new = resends_of(old)
    check("up: 200", r.status_code == 200)
    check("up: old reply marked resent, one new row", st(old) == "resent" and len(new) == 1, f"{st(old)} {len(new)}")
    if new:
        n = new[0]
        want = "[Delayed 3 hours: this was on its way when Joi went offline]\ntxt-reply-original-1"
        check("resend text = label + original text", n["text"] == want, repr(n["text"]))
        check("resend posted to mesh with the new id and the same text",
              client.posts and client.posts[-1]["message_id"] == n["message_id"] and client.posts[-1]["content"]["text"] == want)
        check("resend keeps kind, recipient, reply_to; meta has resend_of and original base_text",
              n["kind"] == "reply" and n["recipient_transport_id"] == DM and n["reply_to"] == "in-msg-7"
              and n["meta"]["resend_of"] == old and n["meta"]["base_text"] == "txt-reply-original-1", str(n))
        check("resend queued in the up epoch", n["state"] == "queued" and n["mesh_epoch"] == "E2")
        check("reply resend not critical", send_calls[-1].get("is_critical") is False, str(send_calls[-1]))
    for kind in ("reaction", "command"):
        o = mk(kind=kind, state="queued", epoch="E1", text=f"txt-{kind}-orig", age_min=185)
        up("E2")
        nn = resends_of(o)
        check(f"{kind} resent with the reply label", len(nn) == 1 and nn[0]["text"] == f"[Delayed 3 hours: this was on its way when Joi went offline]\ntxt-{kind}-orig")


def test_up_resends_reminder_with_due_time():
    old = mk(kind="reminder", state="stalled", epoch="E1", text="txt-take-the-pills", meta={"due_local": "09:30"}, age_min=125)
    up("E2")
    new = resends_of(old)
    want = "[Delayed 2 hours: Joi's reminder for 09:30, held up while she was offline] txt-take-the-pills"
    check("reminder resent with due time label", len(new) == 1 and new[0]["text"] == want, repr(new[0]["text"] if new else None))
    check("reminder resend keeps due_local", bool(new) and new[0]["meta"].get("due_local") == "09:30")
    old2 = mk(kind="note_reminder", state="dropped", epoch="E1", text="txt-note-flag", meta={"due_local": "18:05"}, age_min=45)
    up("E2")
    new2 = resends_of(old2)
    check("note_reminder resent with due time label", len(new2) == 1
          and new2[0]["text"] == "[Delayed 45 min: Joi's reminder for 18:05, held up while she was offline] txt-note-flag")
    o = mk(kind="alert", state="dropped", epoch="E1", text="txt-alert-plain")
    up("E2")
    nn = resends_of(o)
    check("alert resent unchanged and critical", len(nn) == 1 and nn[0]["text"] == "txt-alert-plain"
          and send_calls[-1].get("is_critical") is True, str(send_calls[-1]) if send_calls else "")
    # final fix wave F1b: a tamper row's text was written at the stop ("I'm shutting myself down"):
    # never resent verbatim; failed, so the pending alert goes out in past tense instead
    n_posts = len(client.posts)
    for state in ("dropped", "queued", "stalled"):
        o = mk(kind="tamper", state=state, epoch="E1", text=f"txt-tamper-{state}")
        up("E2")
        check(f"F1b: tamper row {state} from another epoch -> failed, never resent", st(o) == "failed" and not resends_of(o),
              st(o))
    check("F1b: no tamper text posted again", len(client.posts) == n_posts, str(len(client.posts) - n_posts))


def test_up_drops_wind_without_resend():
    w = mk(kind="wind", state="queued", epoch="E1")
    k = mk(kind="wakeup", state="stalled", epoch="E1")
    d = mk(kind="wind", state="dropped", epoch="E1")
    before = conn.execute("SELECT updated_at FROM outbox WHERE message_id=?", (d,)).fetchone()[0]
    up("E2")
    check("wind/wakeup from an old epoch become dropped, never resent",
          st(w) == "dropped" and st(k) == "dropped" and st(d) == "dropped" and not client.posts
          and not resends_of(w) and not resends_of(k) and not resends_of(d))
    after = conn.execute("SELECT updated_at FROM outbox WHERE message_id=?", (d,)).fetchone()[0]
    check("an already dropped wind row is left as is", before == after)


def test_resend_of_resend_has_single_label():
    a = mk(kind="reply", state="dropped", epoch="E1", text="txt-once-only", age_min=185)
    up("E2")
    b = resends_of(a)
    check("first resend", len(b) == 1 and st(b[0]["message_id"]) == "queued")
    up("E3")  # mesh restarted again: B (queued in E2) is lost too
    c = resends_of(b[0]["message_id"]) if b else []
    check("resend of a resend: one new row, old one resent", len(c) == 1 and st(b[0]["message_id"]) == "resent")
    if c:
        check("resend of a resend carries a single label", c[0]["text"].count("[Delayed") == 1
              and c[0]["text"] == "[Delayed 3 hours: this was on its way when Joi went offline]\ntxt-once-only", repr(c[0]["text"]))
        check("resend of a resend keeps the original base_text", c[0]["meta"]["base_text"] == "txt-once-only")


def test_failed_is_not_resent():
    f = mk(kind="reply", state="failed", epoch="E1")
    up("E2")
    check("failed row: never resent, stays failed", st(f) == "failed" and not client.posts and not resends_of(f))


def test_unsent_retried_with_same_id():
    u = mk(kind="reply", state="unsent", epoch=None, age_min=5, text="txt-unsent-retry")
    limiter.calls.clear()
    sched._retry_unsent_outbox()
    check("unsent row re-posted with the same id and text", len(client.posts) == 1 and client.posts[0]["message_id"] == u
          and client.posts[0]["content"]["text"] == "txt-unsent-retry", str([p["message_id"] for p in client.posts]))
    check("unsent row now queued, no new row", st(u) == "queued" and conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1)
    check("re-post not counted again by the outbound rate limit", limiter.calls == [], str(limiter.calls))
    w = mk(kind="wind", state="unsent", epoch=None, age_min=5)
    n = len(client.posts)
    sched._retry_unsent_outbox()
    check("wind row never re-posted", len(client.posts) == n and st(w) == "unsent")
    # final fix wave F1b: a tamper row left unsent by the process that stopped is never re-posted
    t = mk(kind="tamper", state="unsent", epoch=None, age_min=2, text="txt-tamper-unsent")
    sched._retry_unsent_outbox()
    check("F1b: unsent tamper row -> failed, not re-posted", st(t) == "failed" and len(client.posts) == n, st(t))


def test_resend_not_stored_in_history():
    mem.stored.clear()
    a = mk(kind="reply", state="dropped", epoch="E1")
    r = mk(kind="reminder", state="dropped", epoch="E1", meta={"due_local": "07:00"})
    up("E2")
    sched._retry_unsent_outbox()
    check("resends are never stored in messages", len(resends_of(a)) == 1 and len(resends_of(r)) == 1 and mem.stored == [])


def test_up_skips_rows_from_current_epoch():
    cur = mk(kind="reply", state="queued", epoch="E2")
    cur_s = mk(kind="reminder", state="stalled", epoch="E2", meta={"due_local": "10:00"})
    old = mk(kind="reply", state="queued", epoch="E1")
    none_epoch = mk(kind="reply", state="queued", epoch=None)
    up("E2")
    check("rows queued/stalled in the up epoch are left alone",
          st(cur) == "queued" and st(cur_s) == "stalled" and not resends_of(cur) and not resends_of(cur_s))
    check("rows from another (or no) epoch are resent", st(old) == "resent" and st(none_epoch) == "resent"
          and len(resends_of(old)) == 1 and len(resends_of(none_epoch)) == 1)


def test_older_than_72h_failed():
    o = mk(kind="reply", state="dropped", epoch="E1", age_min=72 * 60 + 5)
    q = mk(kind="reminder", state="queued", epoch="E1", age_min=73 * 60, meta={"due_local": "08:00"})
    y = mk(kind="reply", state="dropped", epoch="E1", age_min=71 * 60)
    up("E2")
    check("never-sent rows older than 72 h: failed, not resent",
          st(o) == "failed" and st(q) == "failed" and not resends_of(o) and not resends_of(q))
    check("71 h old row still resent", st(y) == "resent" and len(resends_of(y)) == 1)


def test_resend_age_counts_from_first_copy():
    # a resend row only minutes old, but the first copy was handed to mesh 25 h ago
    first = now_ms() - 73 * 3600 * 1000
    r = mk(kind="reply", state="queued", epoch="E1", age_min=3,
           meta={"resend_of": "orig-1", "first_created_at": first})
    up("E2")
    check("resend whose first copy is > 72 h old: failed, not resent", st(r) == "failed" and not resends_of(r), st(r))
    # a fresh row (no first_created_at) uses its own created_at, and the chain keeps it
    a = mk(kind="reply", state="dropped", epoch="E1", age_min=60)
    a_created = mem.get_outbox(a)["created_at"]
    up("E2")
    b = resends_of(a)
    check("first resend records the original created_at", len(b) == 1 and b[0]["meta"].get("first_created_at") == a_created,
          str(b[0]["meta"] if b else None))
    up("E3")
    c = resends_of(b[0]["message_id"]) if b else []
    check("resend of a resend keeps the very first first_created_at",
          len(c) == 1 and c[0]["meta"].get("first_created_at") == a_created and c[0]["created_at"] > a_created,
          str(c[0]["meta"] if c else None))
    # the 30 min unsent window still uses the copy's own created_at
    u = mk(kind="reply", state="unsent", epoch=None, age_min=5, meta={"resend_of": "orig-2", "first_created_at": first})
    sched._retry_unsent_outbox()
    check("unsent window uses the copy's own created_at (re-posted, not dropped)",
          st(u) == "queued" and any(p["message_id"] == u for p in client.posts), st(u))


def test_unsent_older_than_30min_becomes_dropped():
    old = mk(kind="reply", state="unsent", epoch=None, age_min=31)
    young = mk(kind="reply", state="unsent", epoch=None, age_min=29)
    sched._retry_unsent_outbox()
    check("unsent > 30 min: dropped, not re-posted", st(old) == "dropped" and all(p["message_id"] != old for p in client.posts))
    check("unsent < 30 min: re-posted", st(young) == "queued" and any(p["message_id"] == young for p in client.posts))
    up("E2")
    check("the dropped one is resent by the next up", st(old) == "resent" and len(resends_of(old)) == 1)


def test_queued_row_silent_20min_becomes_dropped():
    stale = mk(kind="reply", state="queued", epoch="E2", age_min=25, upd_min=21)
    stale_s = mk(kind="wind", state="stalled", epoch="E2", age_min=25, upd_min=21)
    fresh = mk(kind="reply", state="queued", epoch="E2", age_min=25, upd_min=10)
    sched._retry_unsent_outbox()
    check("queued/stalled silent > 20 min: dropped", st(stale) == "dropped" and st(stale_s) == "dropped")
    check("queued updated 10 min ago: untouched", st(fresh) == "queued")
    http.post("/api/v1/message/status", json={"message_id": stale, "state": "sent", "signal_timestamp": 9, "reason": None})
    check("late sent still accepted after the 20 min drop", st(stale) == "sent")


# ======================= controller rulings =======================

def test_overlapping_up_resends_each_row_once():
    rows = [mk(kind="reply", state="dropped", epoch="E1") for _ in range(3)]
    client.gate = threading.Event()
    client.entered.clear()
    t0 = time.monotonic()
    code1, _ = ns["_apply_mesh_lifecycle"]({"event": "up", "epoch": "E2", "unsent": []})
    t1 = ns["_resend_thread"]
    client.entered.wait(5)
    code2, _ = ns["_apply_mesh_lifecycle"]({"event": "up", "epoch": "E2", "unsent": []})
    t2 = ns["_resend_thread"]
    elapsed = time.monotonic() - t0
    check("both ups answered at once while the first pass is blocked", code1 == 200 and code2 == 200 and elapsed < 1.0
          and t1 is not t2 and t1.is_alive(), f"{elapsed:.2f}s")
    client.gate.set()
    t1.join(10)
    t2.join(10)
    counts = [len(resends_of(r)) for r in rows]
    check("two overlapping ups: each row resent exactly once", counts == [1, 1, 1] and len(client.posts) == 3,
          f"counts={counts} posts={len(client.posts)}")


def test_up_answers_before_resends_finish():
    old = mk(kind="reply", state="dropped", epoch="E1")
    client.gate = threading.Event()
    client.entered.clear()
    t0 = time.monotonic()
    r = http.post("/api/v1/mesh/lifecycle", json={"event": "up", "epoch": "E2", "unsent": []})
    elapsed = time.monotonic() - t0
    t = ns["_resend_thread"]
    client.entered.wait(5)
    check("up answers 200 while the resend post is still in progress",
          r.status_code == 200 and elapsed < 1.0 and t.is_alive() and client.posts and not client.gate.is_set(), f"{elapsed:.2f}s")
    check("resend thread is a daemon", t.daemon)
    client.gate.set()
    t.join(10)
    check("then the resend completes", len(resends_of(old)) == 1 and resends_of(old)[0]["state"] == "queued")


def test_unknown_id_is_200():
    status_calls.clear()
    r = http.post("/api/v1/message/status", json={"message_id": "never-seen", "state": "sent", "signal_timestamp": 1, "reason": None})
    check("unknown message_id: 200, nothing reported", r.status_code == 200 and not status_calls, str(r.status_code))
    logged = [x for x in cap.records if getattr(x, "message_id", None) == "never-seen"]
    check("unknown id logged at info", any(x.levelno == logging.INFO for x in logged))


def test_malformed_body_is_400():
    bad_status = [
        b"not json",
        b"[1, 2]",
        b"[" * 200000,  # nested too deep for json: RecursionError
        b"\xff\xfe",
        json.dumps({"state": "sent"}).encode(),
        json.dumps({"message_id": "m"}).encode(),
        json.dumps({"message_id": "m", "state": "queued"}).encode(),
        json.dumps({"message_id": "m", "state": "bogus"}).encode(),
        json.dumps({"message_id": 5, "state": "sent"}).encode(),
    ]
    codes = [http.post("/api/v1/message/status", content=b, headers={"Content-Type": "application/json"}).status_code for b in bad_status]
    check("malformed status bodies: 400", codes == [400] * len(bad_status), str(codes))
    bad_life = [
        b"{",
        json.dumps({"epoch": "E"}).encode(),
        json.dumps({"event": "restart", "epoch": "E"}).encode(),
        json.dumps({"event": "up"}).encode(),
        json.dumps({"event": "shutting_down", "epoch": "E", "unsent": "abc"}).encode(),
    ]
    codes = [http.post("/api/v1/mesh/lifecycle", content=b, headers={"Content-Type": "application/json"}).status_code for b in bad_life]
    check("malformed lifecycle bodies: 400", codes == [400] * len(bad_life), str(codes))
    r = http.post("/api/v1/mesh/lifecycle", json={"event": "shutting_down", "epoch": "E", "unsent": []})
    check("shutting_down with an empty list: 200", r.status_code == 200)


def test_late_push_beats_claim():
    old = mk(kind="reply", state="dropped", epoch="E1")
    snapshot = mem.get_outbox(old)
    mem.set_outbox_state(old, "sent")  # the late ack lands after the pass read the row
    ns["_resend_outbox_row"](snapshot)
    check("claim refused: a row that reached sent meanwhile is not resent",
          st(old) == "sent" and not resends_of(old) and not client.posts)
    # claimer vs claimer is excluded by the pass lock: _resend_outbox_row is called only
    # inside _run_resend_pass's `with _resend_pass_lock:` block, and resent is set nowhere else
    callers, inside_lock = [], []
    for fn in [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_resend_outbox_row":
                callers.append(fn.name)
        if fn.name == "_run_resend_pass":
            for w in [n for n in ast.walk(fn) if isinstance(n, ast.With)]:
                if any(getattr(i.context_expr, "id", None) == "_resend_pass_lock" for i in w.items):
                    inside_lock += [n for n in ast.walk(w) if isinstance(n, ast.Call)
                                    and getattr(n.func, "id", None) == "_resend_outbox_row"]
    resent_setters = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call)
                      and getattr(n.func, "attr", None) == "set_outbox_state"
                      and len(n.args) > 1 and isinstance(n.args[1], ast.Constant) and n.args[1].value == "resent"]
    claims = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "claim_resend"]
    check("_resend_outbox_row called only under the pass lock; resent set in one place (the atomic claim, F3)",
          callers == ["_run_resend_pass"] and len(inside_lock) == 1 and not resent_setters and len(claims) == 1,
          f"callers={callers} inside_lock={len(inside_lock)} setters={resent_setters} claims={claims}")
    o2 = mk(kind="reply", state="dropped", epoch="E1")
    up("E2")
    up("E2")  # a duplicate up after the first pass finished
    check("a duplicate up after the pass resends nothing more", len(resends_of(o2)) == 1)


def test_rate_limit_never_loses_a_resend():
    limiter.allow = False
    old = mk(kind="reply", state="dropped", epoch="E1")
    up("E2")
    new = resends_of(old)
    check("rate limit full: resend still written and posted (original was counted once)",
          st(old) == "resent" and len(new) == 1 and new[0]["state"] == "queued", str([n["state"] for n in new]))


def test_resend_unsent_is_retried_by_tick():
    old = mk(kind="reply", state="dropped", epoch="E1")
    client.answer = lambda p: httpx.ConnectError("mesh gone again")
    up("E2")
    new = resends_of(old)
    check("resend that mesh did not take stays unsent", len(new) == 1 and new[0]["state"] == "unsent")
    client.answer = queued("E2")
    sched._retry_unsent_outbox()
    check("tick re-posts it with the same id", bool(new) and st(new[0]["message_id"]) == "queued"
          and client.posts[-1]["message_id"] == new[0]["message_id"] and len(resends_of(old)) == 1)


def test_retry_stops_while_mesh_unreachable():
    ids = [mk(kind="reply", state="unsent", epoch=None, age_min=2 + i) for i in range(3)]
    client.answer = lambda p: httpx.ConnectTimeout("no route")
    sched._retry_unsent_outbox()
    check("unreachable mesh: one attempt per tick, rows stay unsent",
          len(client.posts) == 1 and all(st(i) == "unsent" for i in ids), str(len(client.posts)))


def test_scheduler_hooks():
    check("Scheduler.on_outbox_state exists and ignores a row that is not wind/wakeup",
          hasattr(Scheduler, "on_outbox_state") and sched.on_outbox_state({"message_id": "x", "state": "sent"}, "sent") is None
          and sched._sent_outbox_ids.empty())
    # purge in the global daily tasks: 7 days
    seen = []
    s2 = Scheduler(interval_seconds=60, startup_delay=0)
    s2._memory = SimpleNamespace(set_state=lambda k, v: None, purge_old_quiet_samples=lambda keep_days: 0,
                                 purge_outbox=lambda before: seen.append(before) or 0)
    s2._check_hmac_rotation = lambda: None
    s2._purge_old_reminders = lambda: None
    s2._purge_old_messages = lambda: None
    s2._wind_orchestrator = SimpleNamespace(decision_logger=SimpleNamespace(cleanup_old_logs=lambda days: 0))
    now = datetime.now(timezone.utc)
    s2._run_global_daily_tasks(now)
    want = int(now.timestamp() * 1000) - 7 * 86400 * 1000
    check("global daily tasks purge outbox rows older than 7 days", len(seen) == 1 and abs(seen[0] - want) < 5000, str(seen))
    # tick order: alerts first, then the outbox retry
    order = []
    s3 = Scheduler(interval_seconds=60, startup_delay=0)
    for name in ("_check_ingestion", "_check_config_sync", "_check_tamper", "_deliver_alerts", "_retry_unsent_outbox",
                 "_cleanup_nonces", "_cleanup_send_cache", "_check_fts_integrity", "_refresh_membership",
                 "_check_wind_impulse", "_check_reminders", "_check_note_reminders"):
        setattr(s3, name, (lambda n: (lambda *a, **k: order.append(n)))(name))
    s3._should_run_global_tasks = lambda now: False
    s3._tick()
    check("tick: _retry_unsent_outbox runs right after _deliver_alerts",
          "_retry_unsent_outbox" in order and order.index("_retry_unsent_outbox") == order.index("_deliver_alerts") + 1, str(order))


FIXED = int(datetime(2026, 11, 27, 12, 0, tzinfo=ZoneInfo("Europe/Bratislava")).timestamp() * 1000)  # a Friday


def test_short_delay_no_label():
    fake_time.FIXED_MS = FIXED
    a = mk(kind="reply", state="dropped", epoch="E1", text="txt-short-reply", age_min=14)
    b = mk(kind="reminder", state="dropped", epoch="E1", text="txt-short-rem", age_min=10, meta={"due_local": "11:50"})
    up("E2")
    ra, rb = resends_of(a), resends_of(b)
    check("under 15 min: reply resent with the exact original text", len(ra) == 1 and ra[0]["text"] == "txt-short-reply", repr(ra and ra[0]["text"]))
    check("under 15 min: reminder resent with the exact original text", len(rb) == 1 and rb[0]["text"] == "txt-short-rem")
    c = mk(kind="reply", state="dropped", epoch="E1", text="txt-edge", age_min=15)
    up("E3")
    rc = resends_of(c)
    check("exactly 15 min: labelled", len(rc) == 1 and rc[0]["text"] == "[Delayed 15 min: this was on its way when Joi went offline]\ntxt-edge",
          repr(rc and rc[0]["text"]))
    # a short-delay resend of a resend stays unlabelled
    up("E4")
    r2 = resends_of(ra[0]["message_id"]) if ra else []
    check("short resend of a resend still unlabelled", len(r2) == 1 and r2[0]["text"] == "txt-short-reply")


def test_reply_label_3_hours():
    fake_time.FIXED_MS = FIXED
    a = mk(kind="reply", state="dropped", epoch="E1", text="txt-3h", age_min=3 * 60 + 20)
    up("E2")
    r = resends_of(a)
    check("reply label 3 hours", len(r) == 1 and r[0]["text"] == "[Delayed 3 hours: this was on its way when Joi went offline]\ntxt-3h", repr(r and r[0]["text"]))
    b = mk(kind="reply", state="dropped", epoch="E1", text="txt-1h", age_min=61)
    up("E3")
    rb = resends_of(b)
    check("reply label 1 hour (singular)", len(rb) == 1 and rb[0]["text"].startswith("[Delayed 1 hour: "), repr(rb and rb[0]["text"]))


def test_reply_label_2_days():
    fake_time.FIXED_MS = FIXED
    a = mk(kind="reply", state="dropped", epoch="E1", text="txt-2d", age_min=2 * 24 * 60 + 300)
    up("E2")
    r = resends_of(a)
    check("reply label 2 days", len(r) == 1 and r[0]["text"] == "[Delayed 2 days: this was on its way when Joi went offline]\ntxt-2d", repr(r and r[0]["text"]))


def test_reminder_label_same_day():
    fake_time.FIXED_MS = FIXED
    a = mk(kind="reminder", state="dropped", epoch="E1", text="txt-rem-same", age_min=3 * 60, meta={"due_local": "09:30"})
    up("E2")
    r = resends_of(a)
    want = "[Delayed 3 hours: Joi's reminder for 09:30, held up while she was offline] txt-rem-same"
    check("reminder under 24 h: due time only, no weekday", len(r) == 1 and r[0]["text"] == want, repr(r and r[0]["text"]))
    # across midnight but still under 24 h: created Thu 23:00 (local), now Fri 12:00 -> 13 h, still no weekday
    b = mk(kind="reminder", state="dropped", epoch="E1", text="txt-rem-mid", age_min=13 * 60, meta={"due_local": "23:30"})
    up("E3")
    rb = resends_of(b)
    check("reminder across midnight but under 24 h: no weekday", len(rb) == 1 and rb[0]["text"] == "[Delayed 13 hours: Joi's reminder for 23:30, held up while she was offline] txt-rem-mid",
          repr(rb and rb[0]["text"]))


def test_reminder_label_names_day_after_24h():
    fake_time.FIXED_MS = FIXED  # Fri 2026-11-27 12:00 Bratislava
    # created Wed 22:30 local (37.5 h earlier): weekday of the first copy is Wed
    a = mk(kind="reminder", state="dropped", epoch="E1", text="txt-rem-day", age_min=37 * 60 + 30, meta={"due_local": "22:30"})
    up("E2")
    r = resends_of(a)
    want = "[Delayed 1 day: Joi's reminder for Wed 22:30, held up while she was offline] txt-rem-day"
    check("reminder 24 h+: weekday of the first copy in the conversation time zone", len(r) == 1 and r[0]["text"] == want, repr(r and r[0]["text"]))
    # created Thu 00:30 local = 11.5 h before FIXED... use 47 h earlier => Wed 13:00; weekday must follow local date, not UTC
    # created Wed 23:30 local (= 22:30 UTC, same date) and Thu 00:30 local (= Wed 23:30 UTC): local date must win
    b = mk(kind="note_reminder", state="dropped", epoch="E1", text="txt-rem-utc", age_min=35 * 60 + 30, meta={"due_local": "00:30"})  # Thu 00:30 local
    up("E3")
    rb = resends_of(b)
    want_b = "[Delayed 1 day: Joi's reminder for Thu 00:30, held up while she was offline] txt-rem-utc"
    check("weekday uses the local date, not UTC", len(rb) == 1 and rb[0]["text"] == want_b, repr(rb and rb[0]["text"]))
    # resend of a resend keeps the weekday of the very first copy
    up("E4")
    rr = resends_of(r[0]["message_id"]) if r else []
    check("resend of a reminder resend: one label, same weekday", len(rr) == 1 and rr[0]["text"] == want, repr(rr and rr[0]["text"]))


def test_resend_of_resend_label_counts_from_first_copy():
    fake_time.FIXED_MS = FIXED
    first = FIXED - 5 * 3600 * 1000
    # the resend row itself is 2 min old; the first copy is 5 h old
    r = mk(kind="reply", state="dropped", epoch="E1", text="txt-chain", age_min=2,
           meta={"resend_of": "orig-x", "first_created_at": first})
    up("E2")
    n = resends_of(r)
    check("delay counts from the first copy, one label, base text", len(n) == 1
          and n[0]["text"] == "[Delayed 5 hours: this was on its way when Joi went offline]\ntxt-chain", repr(n and n[0]["text"]))
    check("first_created_at carried", bool(n) and n[0]["meta"]["first_created_at"] == first)
    # a resend row whose first copy is 10 min old stays unlabelled even though stored text may be labelled
    s = mk(kind="reply", state="dropped", epoch="E1", text="txt-chain-short", age_min=1,
           meta={"resend_of": "orig-y", "first_created_at": FIXED - 10 * 60_000})
    up("E3")
    ns_ = resends_of(s)
    check("short chain: unlabelled", len(ns_) == 1 and ns_[0]["text"] == "txt-chain-short")


def test_duration_label_units():
    d = store_mod.duration_label
    M, H, D = 60_000, 3_600_000, 86_400_000
    cases = [(0, "1 min"), (30_000, "1 min"), (M, "1 min"), (15 * M, "15 min"), (59 * M + 59_000, "59 min"),
             (60 * M, "1 hour"), (119 * M, "1 hour"), (2 * H, "2 hours"), (23 * H + 59 * M, "23 hours"),
             (24 * H, "1 day"), (47 * H, "1 day"), (48 * H, "2 days"), (71 * H, "2 days"), (72 * H, "3 days")]
    bad = [(ms, want, d(ms)) for ms, want in cases if d(ms) != want]
    check("duration_label units", not bad, str(bad))


# ======================= final fix wave =======================

def test_sent_after_staleness_flush_not_resent():
    """F1a (Joi side): mesh keeps a "sent" across its staleness flush and delivers it after Joi's
    config push, ahead of the new "up" (test_status_notifier.py): the row is sent, never resent."""
    mid = mk(kind="reply", state="queued", epoch="E1", text="txt-went-out-while-stale")
    r = http.post("/api/v1/message/status", json={"message_id": mid, "state": "sent", "signal_timestamp": 1700000000999,
                                                  "reason": None})
    up("E2")
    check("F1a: sent push then up (new epoch): row sent, not resent, nothing posted",
          r.status_code == 200 and st(mid) == "sent" and not resends_of(mid) and not client.posts, st(mid))


def test_claim_and_insert_atomic():
    """F3: a DB error between the claim (resent) and the replacement row loses nothing: both are one
    transaction, and the error takes the fail-hard path (exit 78) instead of being swallowed."""
    old = mk(kind="reply", state="dropped", epoch="E1", text="txt-atomic", age_min=30)
    with db_lock:
        conn.execute("CREATE TRIGGER fail_resend_insert BEFORE INSERT ON outbox WHEN NEW.meta LIKE '%resend_of%' "
                     "BEGIN SELECT RAISE(ABORT, 'disk I/O error'); END")
    exits = []
    real_exit, real_sleep = os._exit, time.sleep
    os._exit = lambda code: exits.append(code)
    time.sleep = lambda secs: None
    n0 = len(cap.records)
    try:
        up("E2")
    finally:
        os._exit, time.sleep = real_exit, real_sleep
        with db_lock:
            conn.execute("DROP TRIGGER IF EXISTS fail_resend_insert")
    check("F3: the replacement insert fails -> the old row is not claimed (still dropped), no new row, nothing posted",
          st(old) == "dropped" and not resends_of(old) and not client.posts, st(old))
    crit = [r for r in cap.records[n0:] if r.levelno >= logging.CRITICAL]
    check("F3: the DB error is fatal (exit 78, one CRITICAL, error type only)",
          exits == [78] and len(crit) == 1 and "disk I/O" not in " ".join(str(v) for v in crit[0].__dict__.values()),
          f"exits={exits} crit={len(crit)}")
    up("E3")
    check("F3: after the restart the next up resends it once", st(old) == "resent" and len(resends_of(old)) == 1)


class _Reminders:
    def __init__(self, due):
        self.due, self.fired = list(due), []

    def get_due(self):
        return [r for r in self.due if r.id not in self.fired]

    def mark_fired(self, rid):
        self.fired.append(rid)

    def reschedule(self, rid, new_due):
        pass


class _Notes:
    def __init__(self, due):
        self.due, self.cleared = list(due), []

    def get_due_reminders(self):
        return [n for n in self.due if n.id not in self.cleared]

    def clear_remind_at(self, nid):
        self.cleared.append(nid)


def _fire(reminders=(), notes=(), gen_minutes=0):
    """One reminder pass of the real scheduler on the fake clock; each generation takes gen_minutes."""
    def gen(title, conversation_id, is_recurring, snooze_count):
        fake_time.FIXED_MS += gen_minutes * 60_000
        TEXTS.add(f"txt-rem-{title}")
        return f"txt-rem-{title}"
    saved = (sched_mod.time, sched._reminder_manager, sched._note_manager, sched._generate_reminder_message,
             sched._message_queue, sched._translate_outbound, sched._wind_orchestrator, sched._policy_manager,
             sched._get_conversation_tz)
    sched_mod.time = fake_time
    sched._reminder_manager = _Reminders(reminders)
    sched._note_manager = _Notes(notes)
    sched._generate_reminder_message = gen
    sched._message_queue = None
    sched._translate_outbound = None
    sched._wind_orchestrator = None
    sched._policy_manager = SimpleNamespace(is_privacy_mode=lambda: True)
    sched._get_conversation_tz = lambda cid: ZoneInfo("Europe/Bratislava")
    mem.stored.clear()
    try:
        sched._check_reminders()
        sched._check_note_reminders()
    finally:
        (sched_mod.time, sched._reminder_manager, sched._note_manager, sched._generate_reminder_message,
         sched._message_queue, sched._translate_outbound, sched._wind_orchestrator, sched._policy_manager,
         sched._get_conversation_tz) = saved


def _reminder(rid, title, due_local_dt):
    return SimpleNamespace(id=rid, conversation_id=DM, title=title, due_at=due_local_dt.astimezone(timezone.utc),
                           recurrence=None, snooze_count=0)


def _posted(title):
    return [p["content"]["text"] for p in client.posts if p["content"]["text"].endswith(f"txt-rem-{title}")]


def test_late_reminder_labelled():
    """F6: a reminder held by the offline gate (or Joi's own downtime) that fires 15 min or more after
    its due time carries the resend's label; under 15 min none. The label counts from the due time,
    is the same for reminders due together, and a later resend keeps one label."""
    BA = ZoneInfo("Europe/Bratislava")
    fake_time.FIXED_MS = FIXED  # Fri 2026-11-27 12:00 Bratislava
    noon = datetime(2026, 11, 27, 12, 0, tzinfo=BA)
    _fire(reminders=[_reminder(1, "pills", noon - timedelta(hours=3)), _reminder(2, "call", noon - timedelta(minutes=5))])
    want = "[Delayed 3 hours: Joi's reminder for 09:00, held up while she was offline] txt-rem-pills"
    check("F6: held 3 hours -> labelled", _posted("pills") == [want], str(_posted("pills")))
    check("F6: fired 5 min late -> no label", _posted("call") == ["txt-rem-call"], str(_posted("call")))
    rows = {r["meta"].get("base_text"): r for r in mem.get_outbox_in_states(["queued"])}
    pills = rows.get("txt-rem-pills")
    check("F6: the row keeps the unlabelled base text and the due time",
          pills is not None and pills["text"] == want
          and pills["meta"].get("due_at_ms") == int((noon - timedelta(hours=3)).timestamp() * 1000), str(pills and pills["meta"]))
    # two reminders due at the same moment, the first generation crossing the 1 hour mark: same label
    clear_outbox()
    fake_time.FIXED_MS = FIXED
    due = noon - timedelta(minutes=59, seconds=30)
    _fire(reminders=[_reminder(3, "a", due), _reminder(4, "b", due)], gen_minutes=2)
    la, lb = _posted("a"), _posted("b")
    check("F6: two reminders due together are labelled alike (the tick's time, not each send's)",
          la and lb and la[0][:la[0].index("]")] == lb[0][:lb[0].index("]")]
          and la[0].startswith("[Delayed 59 min: Joi's reminder for 11:00, "), f"{la} {lb}")
    # a note reminder held a day: the due weekday, like the resend
    clear_outbox()
    fake_time.FIXED_MS = FIXED
    note_due = (noon - timedelta(days=1, hours=2)).astimezone(timezone.utc).isoformat()
    TEXTS.add("A note you flagged: dentist")
    _fire(notes=[SimpleNamespace(id=9, conversation_id=DM, title="dentist", content="", remind_at=note_due)])
    texts = [p["content"]["text"] for p in client.posts]
    check("F6: note reminder held a day -> labelled with the due weekday",
          texts == ["[Delayed 1 day: Joi's reminder for Thu 10:00, held up while she was offline] A note you flagged: dentist"],
          str(texts))
    # the late reminder is lost by a mesh restart and resent 2 min later: one label, counted from the due time
    clear_outbox()
    fake_time.FIXED_MS = FIXED
    _fire(reminders=[_reminder(5, "late", noon - timedelta(hours=3))])
    first = [r for r in mem.get_outbox_in_states(["queued"]) if r["meta"].get("base_text") == "txt-rem-late"]
    fake_time.FIXED_MS = FIXED + 2 * 60_000
    up("E9")
    again = resends_of(first[0]["message_id"]) if first else []
    check("F6: resend of a late-fired reminder: one label, counted from the due time",
          len(again) == 1 and again[0]["text"] ==
          "[Delayed 3 hours: Joi's reminder for 09:00, held up while she was offline] txt-rem-late",
          repr(again and again[0]["text"]))


def test_no_text_in_logs():
    leaked = []
    for rec in cap.records:
        blob = " ".join(str(v) for v in rec.__dict__.values()) + " " + rec.getMessage()
        for t in TEXTS:
            if t in blob:
                leaked.append((rec.name, rec.getMessage(), t))
    check("no message text in any log record", not leaked, str(leaked[:3]))


for nm, f in [
    ("status_push_updates_row", test_status_push_updates_row),
    ("shutting_down_marks_dropped", test_shutting_down_marks_dropped),
    ("up_resends_reply_with_label", test_up_resends_reply_with_label),
    ("up_resends_reminder_with_due_time", test_up_resends_reminder_with_due_time),
    ("up_drops_wind_without_resend", test_up_drops_wind_without_resend),
    ("resend_of_resend_has_single_label", test_resend_of_resend_has_single_label),
    ("failed_is_not_resent", test_failed_is_not_resent),
    ("unsent_retried_with_same_id", test_unsent_retried_with_same_id),
    ("resend_not_stored_in_history", test_resend_not_stored_in_history),
    ("up_skips_rows_from_current_epoch", test_up_skips_rows_from_current_epoch),
    ("older_than_72h_failed", test_older_than_72h_failed),
    ("resend_age_counts_from_first_copy", test_resend_age_counts_from_first_copy),
    ("unsent_older_than_30min_becomes_dropped", test_unsent_older_than_30min_becomes_dropped),
    ("queued_row_silent_20min_becomes_dropped", test_queued_row_silent_20min_becomes_dropped),
    ("overlapping_up_resends_each_row_once", test_overlapping_up_resends_each_row_once),
    ("up_answers_before_resends_finish", test_up_answers_before_resends_finish),
    ("unknown_id_is_200", test_unknown_id_is_200),
    ("malformed_body_is_400", test_malformed_body_is_400),
    ("late_push_beats_claim", test_late_push_beats_claim),
    ("rate_limit_never_loses_a_resend", test_rate_limit_never_loses_a_resend),
    ("resend_unsent_is_retried_by_tick", test_resend_unsent_is_retried_by_tick),
    ("retry_stops_while_mesh_unreachable", test_retry_stops_while_mesh_unreachable),
    ("scheduler_hooks", test_scheduler_hooks),
    ("short_delay_no_label", test_short_delay_no_label),
    ("reply_label_3_hours", test_reply_label_3_hours),
    ("reply_label_2_days", test_reply_label_2_days),
    ("reminder_label_same_day", test_reminder_label_same_day),
    ("reminder_label_names_day_after_24h", test_reminder_label_names_day_after_24h),
    ("resend_of_resend_label_counts_from_first_copy", test_resend_of_resend_label_counts_from_first_copy),
    ("duration_label_units", test_duration_label_units),
    ("sent_after_staleness_flush_not_resent", test_sent_after_staleness_flush_not_resent),  # fix wave F1a
    ("claim_and_insert_atomic", test_claim_and_insert_atomic),  # fix wave F3
    ("late_reminder_labelled", test_late_reminder_labelled),  # fix wave F6
    ("no_text_in_logs", test_no_text_in_logs),
]:
    run(nm, f)

print("FAILS:", fails)
sys.exit(1 if fails else 0)
