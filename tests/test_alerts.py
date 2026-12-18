"""Exercise Joi's alert path with stubs: store SQL, scheduler delivery, tamper, generation."""
import ast
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
JOI = str(REPO / "execution" / "joi")
if os.environ.get("JOI_TEST_DEPS_JOI"):  # fastapi + httpx, from pip --target (see run_all.sh)
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
sys.path.insert(0, JOI)
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
import memory.store as store_mod  # noqa: E402
from memory.store import MemoryStore, ago_label  # noqa: E402
import api.scheduler as sched_mod  # noqa: E402
from api.scheduler import Scheduler  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


# ---------- 1. store methods against the real CREATE TABLE ----------
create = re.search(r"CREATE TABLE IF NOT EXISTS joi_alerts \(.*?\);", store_mod.SCHEMA_SQL, re.S).group(0)
conn = sqlite3.connect(":memory:", check_same_thread=False)
conn.row_factory = sqlite3.Row
conn.execute(create)
oc = re.search(r"CREATE TABLE IF NOT EXISTS outbox \(.*?\);", store_mod.SCHEMA_SQL, re.S).group(0)
conn.execute(oc)
conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, message_id TEXT, content_text TEXT, conversation_id TEXT, direction TEXT)")


class Mem:
    """Real alert methods from MemoryStore on a test connection, plus message stubs."""
    def _connect(self):
        return conn
    add_alert = MemoryStore.add_alert
    get_pending_alerts = MemoryStore.get_pending_alerts
    set_alert_message = MemoryStore.set_alert_message
    mark_alerts_delivered = MemoryStore.mark_alerts_delivered
    _OUTBOX_ORDER = MemoryStore._OUTBOX_ORDER
    _OUTBOX_TERMINAL = MemoryStore._OUTBOX_TERMINAL
    _outbox_row = staticmethod(MemoryStore._outbox_row)
    add_outbox = MemoryStore.add_outbox
    get_outbox = MemoryStore.get_outbox
    set_outbox_state = MemoryStore.set_outbox_state
    claim_sent_actions = MemoryStore.claim_sent_actions
    get_alert_outbox = MemoryStore.get_alert_outbox
    get_outbox_in_states = MemoryStore.get_outbox_in_states  # final fix wave F1b: resend pass + tick retry
    drop_stale_in_flight = MemoryStore.drop_stale_in_flight
    if hasattr(MemoryStore, "claim_resend"):
        claim_resend = MemoryStore.claim_resend
    stored = []

    def store_message(self, **kw):
        self.stored.append(kw)

    def update_translated_text(self, *a):
        pass


mem = Mem()
mem.add_alert("code_update")
pending = mem.get_pending_alerts()
check("store: add + pending", len(pending) == 1 and pending[0]["kind"] == "code_update" and pending[0]["conversation_id"] is None)

# ---------- 2. scheduler delivery ----------
OWNER = "+1234567890"
TZ = ZoneInfo("Europe/Bratislava")
sent, generated, logs = [], [], []
state = SimpleNamespace(wind_snooze_until=None, learned_quiet_start_minutes=None)
send_ok = {"value": True}


def fake_send(**kw):
    """Stands in for a legacy mesh: answers ok, so the row is sent at once."""
    sent.append(kw)
    if send_ok["value"]:
        mem.add_outbox({"message_id": kw["message_id"], "kind": kw["kind"], "conversation_id": kw["conversation"].id,
                        "conv_type": kw["conversation"].type, "recipient_id": kw["recipient_id"],
                        "recipient_transport_id": kw["recipient_transport_id"], "reply_to": None,
                        "text": kw["text"], "meta": kw.get("meta") or {}, "state": "sent"})
    return send_ok["value"]


def fake_generate(cid, batch):
    generated.append((cid, [a["kind"] for a in batch]))
    return "I was updated just now."


s = Scheduler(interval_seconds=60, startup_delay=0)
s._memory = mem
s._generate_alert_message = fake_generate
s._policy_manager = SimpleNamespace(get_owner_id=lambda: OWNER)
s._wind_orchestrator = SimpleNamespace(
    config=SimpleNamespace(quiet_hours_start=1380, quiet_hours_end=420),
    state_manager=SimpleNamespace(get_state=lambda cid: state),
)
s._send_to_mesh = fake_send
s._InboundConversation = lambda type, id: SimpleNamespace(type=type, id=id)
s._translate_outbound = None
s._get_conversation_tz = lambda cid: TZ

day = datetime(2026, 11, 22, 15, 0, tzinfo=TZ).astimezone(timezone.utc)
night = datetime(2026, 11, 22, 23, 30, tzinfo=TZ).astimezone(timezone.utc)

state.wind_snooze_until = day + timedelta(hours=1)
send_ok["value"] = False
s._deliver_alerts()
check("snoozed: still tried (ignores snooze)", len(sent) == 1 and sent[-1]["is_critical"] is True)
state.wind_snooze_until = None
conn.execute("UPDATE joi_alerts SET message_text = NULL")
generated.clear(); sent.clear()

send_ok["value"] = False
s._deliver_alerts()
p = mem.get_pending_alerts()
check("send fails: still pending, text kept", len(p) == 1 and p[0]["message_text"] == "I was updated just now." and len(generated) == 1)

send_ok["value"] = True
s._deliver_alerts()
check("retry: sent without generating again", len(sent) == 2 and len(generated) == 1 and not mem.get_pending_alerts())
check("retry: sent to owner", sent[-1]["recipient_transport_id"] == OWNER and sent[-1]["recipient_id"] == "owner")
check("stored with [JOI-ALERT] prefix", mem.stored and mem.stored[-1]["content_text"].startswith("[JOI-ALERT] "))

mem.add_alert("tamper", detail="joi-api")
mem.add_alert("code_update")
s._deliver_alerts()
check("two alerts: one combined message", len(sent) == 3 and generated[-1][1] == ["tamper", "code_update"] and not mem.get_pending_alerts())

s._policy_manager = SimpleNamespace(get_owner_id=lambda: None)
mem.add_alert("code_update")
s._deliver_alerts()
check("no owner: nothing sent, kept pending", len(sent) == 3 and len(mem.get_pending_alerts()) == 1)
conn.execute("UPDATE joi_alerts SET delivered_at = 1")  # clean up for the next part
s._policy_manager = SimpleNamespace(get_owner_id=lambda: OWNER)

# ---------- 3. tamper: tell the owner before stopping ----------
def run_tamper(send_result):
    exits = []
    real_exit, real_sleep = os._exit, time.sleep
    os._exit = lambda code: exits.append(code)
    time.sleep = lambda secs: None
    send_ok["value"] = send_result
    before = len(sent)
    try:
        s._check_fingerprints = lambda: ["/etc/default/joi-api", "/var/lib/joi/prompts/-1234567890.txt"]
        s._check_tamper()
    finally:
        os._exit, time.sleep = real_exit, real_sleep
        send_ok["value"] = True
    return exits, sent[before:]

exits, new_sends = run_tamper(True)
p = mem.get_pending_alerts()
check("tamper: owner told before exit, alert delivered, exit 78",
      exits == [78] and len(new_sends) == 1 and new_sends[0]["is_critical"] is True
      and "shutting myself down" in new_sends[0]["text"] and "-1234567890.txt, joi-api" in new_sends[0]["text"] and not p,
      new_sends[0]["text"] if new_sends else "no send")
exits, new_sends = run_tamper(False)
p = mem.get_pending_alerts()
check("tamper: send fails -> alert kept for after restart, still exit 78",
      exits == [78] and len(new_sends) == 1 and len(p) == 1 and p[0]["kind"] == "tamper")
conn.execute("UPDATE joi_alerts SET delivered_at = 1")

import threading as _th
slow_release = _th.Event()
def slow_send(**kw):
    sent.append(kw)
    slow_release.wait(5)          # network hangs for 5 s
    return True
s._send_to_mesh = slow_send
t0 = time.monotonic()
exits, _ = run_tamper(True)
elapsed = time.monotonic() - t0
p = mem.get_pending_alerts()
check("tamper: hanging network cannot delay the stop beyond ~2 s",
      exits == [78] and 1.8 <= elapsed < 2.6 and len(p) == 1, f"stopped after {elapsed:.2f} s, pending={len(p)}")
slow_release.set()
s._send_to_mesh = fake_send
conn.execute("UPDATE joi_alerts SET delivered_at = 1")

# ---------- 4. generation: model path and plain-text fallback ----------
SERVER = f"{JOI}/api/server.py"
tree = ast.parse(open(SERVER).read())
fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_generate_alert_message"]
calls = []


def make_ns(llm_result):
    def chat(messages, system, model):
        calls.append((messages, system, model))
        if isinstance(llm_result, Exception):
            raise llm_result
        return llm_result
    return {
        "List": list, "datetime": datetime, "timezone": timezone, "ago_label": ago_label,
        "_get_tz": lambda cid: TZ, "llm": SimpleNamespace(chat=chat),
        "get_model_for_conversation": lambda **kw: "joi-personal",
        "get_prompt_for_conversation_optional": lambda **kw: "PERSONA",
        "get_prompt_for_conversation": lambda **kw: "PERSONA",
        "validate_output": lambda t: (True, t), "logger": SimpleNamespace(warning=lambda *a, **k: None),
    }


now_ms = int(time.time() * 1000)
batch = [{"kind": "tamper", "detail": "joi-api", "created_at": now_ms}, {"kind": "code_update", "detail": None, "created_at": now_ms}]

ns = make_ns(SimpleNamespace(error=None, text="  Heads up: I was updated, and someone touched my config, so I restarted.  "))
exec(compile(ast.Module(body=fn, type_ignores=[]), SERVER, "exec"), ns)
out = ns["_generate_alert_message"](OWNER, batch)
prompt = calls[-1][0][0]["content"]
check("generation: uses the conversation's model and persona", calls[-1][1] == "PERSONA" and calls[-1][2] == "joi-personal")
check("generation: prompt lists both events, no commit text", "I was updated just now." in prompt and "Some of my files changed just now (joi-api)" in prompt)
check("generation: prompt asks for the spider-sense opening", "spider senses tingling" in prompt)
check("generation: returns trimmed model text", out == "Heads up: I was updated, and someone touched my config, so I restarted.")

ns = make_ns(SimpleNamespace(error="timeout", text=None))
exec(compile(ast.Module(body=fn, type_ignores=[]), SERVER, "exec"), ns)
out = ns["_generate_alert_message"](OWNER, batch)
check("generation fails: plain text fallback", out.startswith("My spider senses are tingling. Some of my files changed just now (joi-api)") and "I was updated just now." in out, out)

ns = make_ns(RuntimeError("ollama down"))
exec(compile(ast.Module(body=fn, type_ignores=[]), SERVER, "exec"), ns)
out = ns["_generate_alert_message"](OWNER, batch)
check("generation raises: plain text fallback", "I was updated just now." in out)

# ---------- 5. alerts delivered only once sent (real _send_to_mesh, real sent-actions drain) ----------
import json, logging, threading
import httpx


class Resp:
    def __init__(self, code, body=None):
        self.status_code, self._body = code, body

    def json(self):
        return self._body

    def raise_for_status(self):
        pass


class Client:
    def __init__(self):
        self.next, self.posts = None, []

    def post(self, url, content=None, headers=None):
        self.posts.append(json.loads(content))
        if isinstance(self.next, Exception):
            raise self.next
        return self.next


client = Client()
_tree = ast.parse(open(f"{JOI}/api/server.py").read())
fns = [n for n in _tree.body if isinstance(n, ast.FunctionDef) and n.name in ("_send_to_mesh", "_classify_mesh_answer")]
ns5 = {
    "json": json, "time": time, "logging": logging, "httpx": httpx, "uuid": __import__("uuid"),
    "Optional": __import__("typing").Optional, "Dict": dict, "Any": object, "List": list,
    "InboundConversation": SimpleNamespace, "logger": logging.getLogger("t5"),
    "outbound_limiter": SimpleNamespace(check_and_record=lambda is_critical=False: (True, "")),
    "RESPONSE_COOLDOWN_GROUP_SECONDS": 0, "RESPONSE_COOLDOWN_DM_SECONDS": 0,
    "_get_send_lock": lambda cid: threading.Lock(), "_send_locks_lock": threading.Lock(), "_last_send_times": {},
    "settings": SimpleNamespace(mesh_url="http://mesh"), "_get_current_hmac_secret": lambda: None,
    "create_request_headers": lambda b, s: {}, "_get_mesh_client": lambda: client, "memory": mem,
    "wind_orchestrator": SimpleNamespace(record_outbound=lambda cid: None),
    "db_wait_on_lock": store_mod.db_wait_on_lock,  # Task 15: the wait tier
}
exec(compile(ast.Module(body=fns, type_ignores=[]), f"{JOI}/api/server.py", "exec"), ns5)
s._send_to_mesh = ns5["_send_to_mesh"]
s._policy_manager = SimpleNamespace(get_owner_id=lambda: OWNER)
QUEUED = lambda: Resp(202, {"status": "queued", "data": {"message_id": "x", "epoch": "E1"}})


def reset():
    conn.execute("UPDATE joi_alerts SET delivered_at = 1")
    conn.execute("DELETE FROM outbox")
    mem.stored.clear()
    client.posts.clear()


def rows(kind=None):
    q = "SELECT message_id, kind, state, meta FROM outbox" + (f" WHERE kind = '{kind}'" if kind else "") + " ORDER BY created_at, rowid"
    return [dict(r) for r in conn.execute(q)]


def push_sent(mid):
    """What the status endpoint does: set sent, tell the scheduler; then the tick drains."""
    after = mem.set_outbox_state(mid, "sent", signal_timestamp=1700000000000)
    s.on_outbox_state(after, "sent")
    s._handle_sent_outbox()


def alert_msgs():
    return [m for m in mem.stored if m["content_text"].startswith("[JOI-ALERT] ")]


# queued: still pending, nothing stored yet; a sent push delivers once
reset()
mem.add_alert("code_update")
client.next = QUEUED()
s._deliver_alerts()
r = rows("alert")
check("queued: alert still pending, no history yet", len(mem.get_pending_alerts()) == 1 and not alert_msgs() and r[0]["state"] == "queued")
s._deliver_alerts()
check("queued: next tick does not send again", len(client.posts) == 1)
push_sent(r[0]["message_id"])
push_sent(r[0]["message_id"])
check("sent push + drain: delivered, [JOI-ALERT] stored once", not mem.get_pending_alerts() and len(alert_msgs()) == 1)

# legacy 200 ok: delivered at once
reset()
mem.add_alert("code_update")
client.next = Resp(200, {"status": "ok", "data": {}})
s._deliver_alerts()
check("legacy ok: delivered at once, stored once", not mem.get_pending_alerts() and len(alert_msgs()) == 1)

# unsent (shutting_down / connection error): stays pending, one post, outbox owns the retry
reset()
mem.add_alert("code_update")
client.next = Resp(503, {"status": "error", "error": {"code": "shutting_down"}})
s._deliver_alerts(); s._deliver_alerts()
check("shutting_down: pending, one post, row unsent", len(mem.get_pending_alerts()) == 1 and len(client.posts) == 1 and rows("alert")[0]["state"] == "unsent")
push_sent(rows("alert")[0]["message_id"])  # the outbox retry (same id) finally gets through
check("unsent retried then sent: delivered once", not mem.get_pending_alerts() and len(alert_msgs()) == 1)

# failed answer: pending; a failed row gets a fresh copy next time
reset()
mem.add_alert("code_update")
client.next = Resp(400, {"status": "error", "error": {"code": "bad"}})
s._deliver_alerts()
check("failed: stays pending, row failed", len(mem.get_pending_alerts()) == 1 and rows("alert")[0]["state"] == "failed")
client.next = QUEUED()
s._deliver_alerts()
check("failed row: fresh copy sent", len(client.posts) == 2 and [r["state"] for r in rows("alert")] == ["failed", "queued"])

# delivered-before-sent: receipt overtakes the sent push, still delivered once
reset()
mem.add_alert("code_update")
client.next = QUEUED()
s._deliver_alerts()
mid = rows("alert")[0]["message_id"]
after = mem.set_outbox_state(mid, "delivered"); s.on_outbox_state(after, "delivered"); s._handle_sent_outbox()
push_sent(mid)
check("delivered before sent: delivered once", not mem.get_pending_alerts() and len(alert_msgs()) == 1)

# dropped row, no "up": failed + one fresh copy
reset()
mem.add_alert("code_update")
client.next = QUEUED()
s._deliver_alerts()
mid = rows("alert")[0]["message_id"]
mem.set_outbox_state(mid, "dropped")
s._deliver_alerts(); s._deliver_alerts()
st = [r["state"] for r in rows("alert")]
check("dropped, no up: old row failed, one fresh copy", st == ["failed", "queued"] and len(client.posts) == 2, str(st))

# dropped then claimed by the "up" pass (resent): no extra copy
reset()
mem.add_alert("code_update")
client.next = QUEUED()
s._deliver_alerts()
mid = rows("alert")[0]["message_id"]
mem.set_outbox_state(mid, "dropped")
meta = json.loads(rows("alert")[0]["meta"])
mem.set_outbox_state(mid, "resent")
mem.add_outbox({"message_id": "resend-1", "kind": "alert", "conversation_id": OWNER, "conv_type": "direct",
                "recipient_id": "owner", "recipient_transport_id": OWNER, "reply_to": None, "text": "t",
                "meta": {**meta, "resend_of": mid}, "state": "queued"})
s._deliver_alerts()
check("resent by up: no extra copy while the replacement is queued", len(client.posts) == 1)
push_sent("resend-1")
check("resent by up: replacement sent delivers the alert once", not mem.get_pending_alerts() and len(alert_msgs()) == 1)

# tamper cut by the 2 s deadline, then restart
reset()
release = threading.Event()


class HangClient(Client):
    def post(self, url, content=None, headers=None):
        self.posts.append(json.loads(content))
        release.wait(5)
        raise httpx.ConnectError("killed")


hang = HangClient()
ns5["_get_mesh_client"] = lambda: hang
t0 = time.monotonic()
exits, _ = run_tamper(True)
elapsed = time.monotonic() - t0
tr = rows("tamper")
check("tamper: hanging network stops at ~2 s, row written first, alert pending",
      exits == [78] and 1.8 <= elapsed < 2.6 and len(tr) == 1 and tr[0]["state"] == "unsent"
      and tr[0]["message_id"].startswith("tamper-") and len(mem.get_pending_alerts()) == 1, f"{elapsed:.2f} s {tr}")
ns5["_get_mesh_client"] = lambda: client
client.posts.clear()
s._deliver_alerts()
check("tamper after restart: no second copy", len(client.posts) == 0 and len(mem.get_pending_alerts()) == 1)
push_sent(tr[0]["message_id"])  # the outbox retried the row and mesh sent it
check("tamper: delivered once the row is sent", not mem.get_pending_alerts() and len(alert_msgs()) == 1)
release.set()

# tamper row dropped and never resent: fail closed, fresh copy
reset()
aid = mem.add_alert("tamper", detail="joi-api")
mem.add_outbox({"message_id": f"tamper-{aid}", "kind": "tamper", "conversation_id": OWNER, "conv_type": "direct",
                "recipient_id": "owner", "recipient_transport_id": OWNER, "reply_to": None, "text": "t",
                "meta": {"alert_ids": [aid]}, "state": "dropped"})
client.next = QUEUED()
s._deliver_alerts()
check("tamper dropped, no up: fresh copy, old row failed, still pending until sent",
      len(client.posts) == 1 and len(mem.get_pending_alerts()) == 1 and rows("tamper")[0]["state"] == "failed")
conn.execute("UPDATE joi_alerts SET delivered_at = 1")

# ---------- final fix wave F1b: a tamper restart: no stop-time text, one past-tense alert ----------
# The resend pass and the tick retry, from server.py/scheduler.py, on the same store and fake mesh
_resend_fns = [n for n in _tree.body if isinstance(n, ast.FunctionDef) and n.name in ("_resend_outbox_row", "_run_resend_pass")]
_resend_vars = [n for n in _tree.body if (isinstance(n, ast.Assign) and any(
    isinstance(t, ast.Name) and t.id in ("RESEND_MAX_AGE_HOURS", "_resend_pass_lock") for t in n.targets))
    or (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == "_mesh_up_epoch")]
ns5.update({
    "datetime": datetime, "duration_label": store_mod.duration_label, "threading": threading,
    "delay_label": getattr(sched_mod, "delay_label", None),
    "handle_db_error": getattr(store_mod, "handle_db_error", None),
    "db_wait_on_lock": store_mod.db_wait_on_lock,  # Task 15: the wait tier
    "_DB_ERRORS": getattr(store_mod, "DB_ERRORS", (sqlite3.DatabaseError,)),
})
exec(compile(ast.Module(body=_resend_vars + _resend_fns, type_ignores=[]), f"{JOI}/api/server.py", "exec"), ns5)
s._generate_alert_message = ns["_generate_alert_message"]  # the real one; its LLM fails here: plain text
STOP_TEXT = "shutting myself down"
PAST_TEXT = "so I shut myself down to be safe until I was restarted"


def _after_restart(label):
    """Joi is back: mesh's up (new epoch E2) runs the resend pass; then two ticks' worth of alerts and retries."""
    client.posts.clear()
    client.next = Resp(202, {"status": "queued", "data": {"message_id": "x", "epoch": "E2"}})
    ns5["_mesh_up_epoch"] = "E2"
    ok = ns5["_run_resend_pass"]()
    s._deliver_alerts(); s._retry_unsent_outbox()  # first tick
    s._deliver_alerts(); s._retry_unsent_outbox()  # next tick
    texts = [p["content"]["text"] for p in client.posts]
    check(f"F1b ({label}): no stop-time text after the restart", ok is not False and not [t for t in texts if STOP_TEXT in t],
          str(texts))
    check(f"F1b ({label}): the old tamper row is failed", rows("tamper")[0]["state"] == "failed", str(rows("tamper")))
    past = [p for p in client.posts if PAST_TEXT in p["content"]["text"]]
    check(f"F1b ({label}): exactly one past-tense alert, critical", len(past) == 1 and len(client.posts) == 1, str(texts))
    if past:
        push_sent(past[0]["message_id"])
    s._deliver_alerts()
    check(f"F1b ({label}): delivered once it is sent, nothing more", not mem.get_pending_alerts() and len(alert_msgs()) == 1
          and len(client.posts) == 1)


# the tamper alert was queued by mesh, then mesh restarted (or flushed for a stale Joi) before sending it
reset()
ns5["_get_mesh_client"] = lambda: client
s._send_to_mesh = ns5["_send_to_mesh"]
client.next = QUEUED()
exits, _ = run_tamper(True)
tr = rows("tamper")
check("F1b setup: tamper stop with the stop-time text queued in epoch E1",
      exits == [78] and len(tr) == 1 and tr[0]["state"] == "queued" and STOP_TEXT in client.posts[-1]["content"]["text"],
      str(tr))
_after_restart("queued, mesh restarted")
conn.execute("UPDATE joi_alerts SET delivered_at = 1")

# mesh was unreachable at the stop: the row stayed unsent; the next process must not re-post it
reset()
client.next = httpx.ConnectError("mesh down")
exits, _ = run_tamper(True)
check("F1b setup: tamper stop, row unsent", exits == [78] and rows("tamper")[0]["state"] == "unsent", str(rows("tamper")))
_after_restart("unsent, mesh was down")
conn.execute("UPDATE joi_alerts SET delivered_at = 1")

print("FAILURES:", fails)
raise SystemExit(fails)
