"""Joi's "I'm back" (owner) and "I was offline" (others) messages (Task 13).

Real CREATE TABLEs on in-memory SQLite and real MemoryStore methods; from server.py via AST:
the lifecycle and status routes, the resend pass with the real _send_to_mesh against a fake mesh
client, the keep-alive loop, the downtime classification, the code-update check, the real
_build_enriched_prompt / _build_chat_messages / validate_output, and the new back-online code.
The real Scheduler runs the sent-actions drain. Fake LLM (records every prompt), fake message
queue (records priority), fake clock, fake /proc/stat.
"""
import ast
import glob
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
JOI = str(REPO / "execution" / "joi")
if os.environ.get("JOI_TEST_DEPS_JOI"):  # fastapi + httpx, from pip --target (see run_all.sh)
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
sys.path.insert(0, JOI)
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
os.environ.pop("JOI_CURIOSITY_MODEL", None)
import httpx  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import memory.store as store_mod  # noqa: E402
from api.scheduler import Scheduler, _DB_ERRORS  # noqa: E402
from memory.store import MemoryStore  # noqa: E402

SERVER = JOI + "/api/server.py"
SCHED = JOI + "/api/scheduler.py"
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


# ---------- log capture ----------
all_records = []


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)
        all_records.append(record)


cap = Capture()
logging.getLogger().addHandler(cap)
logging.getLogger().setLevel(logging.DEBUG)
for noisy in ("httpx", "httpcore", "asyncio", "anyio"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


def actions(level=None):
    return [getattr(r, "action", None) for r in cap.records if level is None or r.levelno >= level]


# ---------- DB: the real CREATE TABLEs ----------
conn = sqlite3.connect(":memory:", check_same_thread=False)
conn.row_factory = sqlite3.Row
for table in ("messages", "system_state", "outbox", "joi_alerts"):
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\);", store_mod.SCHEMA_SQL, re.S)
    conn.execute(m.group(0))
INDEXES = re.findall(r"CREATE INDEX IF NOT EXISTS idx_outbox_\w+[^;]*;", store_mod.SCHEMA_SQL)
for idx in INDEXES:
    conn.execute(idx)
db_lock = threading.RLock()


def _locked(fn):
    def wrap(self, *a, **k):
        with db_lock:
            return fn(self, *a, **k)
    return wrap


class Mem:
    def _connect(self):
        return conn
    _OUTBOX_ORDER = MemoryStore._OUTBOX_ORDER
    _OUTBOX_TERMINAL = MemoryStore._OUTBOX_TERMINAL
    _outbox_row = staticmethod(MemoryStore._outbox_row)
    fail_add_outbox = None

    def get_conversation_tz(self, cid):
        return None

    def get_conversation_zoneinfo(self, cid):
        return ZoneInfo("UTC")

    # context the reply path reads (no user message: the non-FTS branches)
    def get_facts_as_text(self, min_confidence=0.6, conversation_id=None):
        return f"FACTS[{conversation_id}]"

    def get_summaries_as_text(self, days=10, conversation_id=None, max_chars=None):
        return f"SUMMARIES[{conversation_id}]"

    def get_recently_expired_facts(self, days=7, conversation_id=None):
        return []

    def get_time_awareness(self, cid):
        return False


for _name in ("get_state", "set_state", "add_alert", "get_pending_alerts", "set_alert_message",
              "mark_alerts_delivered", "has_alert_since", "get_outbox", "set_outbox_state",
              "get_outbox_in_states", "drop_stale_in_flight", "claim_sent_actions", "get_unrecorded_sent",
              "get_unrecorded_notices", "get_alert_outbox", "store_message", "update_translated_text",
              "get_recent_messages", "_row_to_message",
              "has_messages_since", "claim_resend",  # final fix wave F7, F3
              "set_states"):  # Task 15: the mesh offline state changes in one transaction
    _fn = getattr(MemoryStore, _name, None)
    if _fn is not None:
        setattr(Mem, _name, _locked(_fn))
_real_add_outbox = _locked(MemoryStore.add_outbox)


def _add_outbox(self, row):
    if Mem.fail_add_outbox is not None:
        raise Mem.fail_add_outbox
    return _real_add_outbox(self, row)


Mem.add_outbox = _add_outbox
mem = Mem()
check("store has get_unrecorded_notices", hasattr(MemoryStore, "get_unrecorded_notices"))


# ---------- fake mesh ----------
class Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._body = body

    def json(self):
        return self._body


def queued(epoch="E2"):
    return lambda p: Resp(202, {"status": "queued", "data": {"message_id": p["message_id"], "epoch": epoch}})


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


class FakeTime:
    """time.time() is fixed while FIXED_MS is set; everything else is the real time module."""
    FIXED_MS = None

    def __getattr__(self, n):
        return getattr(time, n)

    def sleep(self, s):
        if self.FIXED_MS is None:
            time.sleep(s)

    def time(self):
        return time.time() if self.FIXED_MS is None else self.FIXED_MS / 1000


fake_time = FakeTime()
T0 = (int(time.time() * 1000) // 60_000) * 60_000


def clock(ms):
    fake_time.FIXED_MS = ms


def now_ms():
    return int(fake_time.time() * 1000)


PROC_DIR = tempfile.mkdtemp()
PROC_STAT = os.path.join(PROC_DIR, "stat")


def boot_at(ms):
    with open(PROC_STAT, "w") as f:
        f.write(f"cpu  1 2 3 4\nbtime {ms // 1000}\nprocesses 7\n")


# ---------- fakes for generation ----------
TEXTS = set()  # every message text, for the log check


class FakeLLM:
    def __init__(self):
        self.calls = []
        self.answer = None
        self.gate = None

    def chat(self, messages, system=None, model=None):
        call = {"messages": [dict(m) for m in messages], "system": system, "model": model}
        self.calls.append(call)
        if self.gate is not None:
            self.gate.wait(10)
        if self.answer is not None:
            r = self.answer(call)
            if isinstance(r, Exception):
                raise r
            return r
        text = f"gen-{uuid.uuid4().hex[:10]}"
        TEXTS.add(text)
        return SimpleNamespace(text=text, error=None)

    def close(self):
        pass


llm = FakeLLM()


class FakeQueue:
    def __init__(self):
        self.calls = []
        self.fail = None

    def enqueue(self, message_id, handler, is_owner=False, timeout=300.0):
        self.calls.append({"message_id": message_id, "is_owner": is_owner, "timeout": timeout})
        if self.fail is not None:
            raise self.fail
        return handler(SimpleNamespace(cancelled=False, heartbeat=lambda: None))

    def start(self):
        pass

    def stop(self):
        pass


mq = FakeQueue()

OWNER = "+1234567890"
FRIEND = "+1234567891"
FRIEND2 = "+1234567892"
STRANGER = "+1234567899"
GROUP = "R3JvdXBJZEZvclRlc3RzMDAwMDAwMDAwMDAwMDAwMDA="
IDS = (OWNER, FRIEND, FRIEND2, STRANGER, GROUP)


class Policy:
    def __init__(self):
        self.owner = OWNER

    def get_owner_id(self):
        return self.owner

    def get_allowed_senders(self):
        return [OWNER, FRIEND, FRIEND2]

    def get_groups(self):
        return {GROUP: {"participants": [OWNER, FRIEND], "names": ["joi"]}}

    def is_privacy_mode(self):
        return True


policy = Policy()
models = {OWNER: "joi-owner-model"}
translate = {}
translations = []


def fake_translate(text, lang, direction):
    translations.append((text, lang, direction))
    if translate.get("fail"):
        return None
    out = f"[{lang}] {text}"
    TEXTS.add(out)
    return out


exits = []


class Exit78(BaseException):
    pass


def fake_exit(code):
    exits.append(code)
    raise Exit78(code)


fake_os = SimpleNamespace(_exit=fake_exit, getenv=os.getenv, path=os.path, environ=os.environ)
# final fix wave F5: the one DB-error policy lives in memory/store.py and calls the real os._exit
os._exit = fake_exit

# wind state for the quiet-hours/snooze test: Wind would be silent right now
_snooze_until = datetime.now(timezone.utc) + timedelta(hours=5)
wind_state = SimpleNamespace(mood_state="neutral", mood_intensity=0.0, wind_snooze_until=_snooze_until,
                             learned_quiet_start_minutes=0)
wind_cfg = SimpleNamespace(quiet_hours_start=0, quiet_hours_end=1439, allowlist=[])
recorded_outbound = []
wind = SimpleNamespace(state_manager=SimpleNamespace(get_state=lambda cid: wind_state, update_state=lambda *a, **k: None),
                       config=wind_cfg, record_outbound=lambda cid: recorded_outbound.append(cid))

# ---------- server.py pieces via AST ----------
tree = ast.parse(open(SERVER).read())
want_fns = {
    "_send_to_mesh", "_classify_mesh_answer", "_resend_outbox_row", "_start_resend_pass", "_run_resend_pass",
    "_push_payload", "_apply_mesh_lifecycle", "mesh_lifecycle", "_apply_message_status", "mesh_message_status",
    "mesh_is_online", "_set_mesh_offline", "_set_mesh_online", "_mesh_keepalive_loop", "on_mesh_online",
    "_classify_downtime", "current_outage_ms", "_read_git_head", "_check_code_update", "_now_ms", "_state_int",
    "_mark_alive", "_boot_time_ms", "_mesh_offline_state", "_build_chat_messages", "_build_enriched_prompt",
    "validate_output", "_get_config_files",
    # new in Task 13
    "_record_downtime", "_take_pending_back_online", "_back_online_instructions", "_generate_back_online_message",
    "_send_back_online_message", "_send_owner_back_online", "_start_owner_back_online", "_missed_to_notify",
    "_send_offline_notices",  # Task 16: the notice loop, shared with lifecycle "missed"
}  # final fix wave F5: _back_online_db_failure replaced by the store's handle_db_error
skip_vars = {"REPO_ROOT"}


def _assign_names(n):
    if isinstance(n, ast.Assign):
        return {t.id for t in n.targets if isinstance(t, ast.Name)}
    if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
        return {n.target.id}
    return set()


want_vars = {
    "RESEND_MAX_AGE_HOURS", "_resend_pass_lock", "_mesh_up_epoch", "_resend_thread",
    "MESH_KEEPALIVE_SECONDS", "MESH_OFFLINE_AFTER_FAILURES", "_mesh_state_lock", "_alive_lock", "_PROC_STAT",
    "TAMPER_DOWNTIME_MARGIN_MS", "MESH_BACK_WITHOUT_UP_CHECKS", "_DOWNTIME_SEVERITY", "BACKLOG_DROP_AFTER_MS",
    "_MESH_STICKY_REASONS", "_MESH_ANNOUNCED_REASONS", "_MESH_PUSH_STATES", "_status_push_lock", "_STORAGE_PREFIXES",
    "OUTPUT_LEAK_MARKERS",
    # new in Task 13
    "BACK_ONLINE_PROMPT_FILE", "BACK_ONLINE_DEFAULTS", "BACK_ONLINE_FALLBACKS", "BACK_ONLINE_SHORT_MS",
    "JOI_FROZEN_AFTER_MS", "_DOWNTIME_FACTS", "_UPDATED_FACT", "_SIGNAL_DOWN_FACT", "_back_online_lock",
    "_pending_lock", "_offline_notice_lock", "_last_mesh_outage", "MESH_UP_AFTER_RECOVERY_MS", "MESH_PAUSE_AFTER_MS",
    "_owner_told_at",
}
fns = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in want_fns]
vars_ = [n for n in tree.body if (_assign_names(n) & want_vars) and not (_assign_names(n) & skip_vars)]
got_fns = {f.name for f in fns}
got_vars = set().union(*[_assign_names(n) for n in vars_]) if vars_ else set()
check("server.py has the back-online functions", want_fns <= got_fns, f"missing={sorted(want_fns - got_fns)}")
check("server.py has the back-online values", want_vars <= got_vars, f"missing={sorted(want_vars - got_vars)}")

PROMPTS = Path(tempfile.mkdtemp())
(PROMPTS / "users").mkdir()
(PROMPTS / "groups").mkdir()
app = FastAPI()
sched = Scheduler(interval_seconds=60, startup_delay=0)
ns = {
    "json": json, "time": fake_time, "datetime": datetime, "timezone": timezone, "timedelta": timedelta,
    "ZoneInfo": ZoneInfo, "duration_label": store_mod.duration_label, "_when_label": store_mod._when_label,
    "ago_label": store_mod.ago_label, "logging": logging, "httpx": httpx, "uuid": uuid, "threading": threading,
    "os": fake_os, "glob": glob, "Path": Path, "re": re,
    "Optional": Optional, "Tuple": Tuple, "Dict": Dict, "Any": Any, "List": List, "Callable": Callable,
    "InboundConversation": SimpleNamespace,
    "logger": logging.getLogger("joi.api"),
    "outbound_limiter": SimpleNamespace(check_and_record=lambda is_critical=False: (True, "")),
    "RESPONSE_COOLDOWN_GROUP_SECONDS": 0, "RESPONSE_COOLDOWN_DM_SECONDS": 0,
    "_get_send_lock": lambda cid: threading.Lock(), "_send_locks_lock": threading.Lock(), "_last_send_times": {},
    "settings": SimpleNamespace(mesh_url="http://mesh"),
    "_get_current_hmac_secret": lambda: None, "create_request_headers": lambda b, s: {},
    "_get_mesh_client": lambda: client,
    "memory": mem, "wind_orchestrator": wind, "scheduler": sched, "policy_manager": policy,
    "app": app, "Request": Request, "JSONResponse": JSONResponse, "run_in_threadpool": run_in_threadpool,
    "message_queue": mq, "llm": llm,
    "PROMPTS_DIR": PROMPTS, "CONTEXT_MESSAGE_COUNT": 50, "MAX_OUTPUT_LENGTH": 2500,
    "FACTS_FTS_ENABLED": True, "FACTS_FTS_MAX_TOKENS": 800, "SUMMARIES_FTS_ENABLED": True,
    "SUMMARIES_FTS_MAX_TOKENS": 1500, "RAG_ENABLED": True, "RAG_MAX_TOKENS": 800,
    "_pop_note_context": lambda cid: None, "_pop_task_context": lambda cid: None,
    "note_manager": None, "_mood_word": lambda s, i: s, "_get_tz": lambda cid: ZoneInfo("UTC"),
    "get_model_for_conversation": lambda conversation_type, conversation_id, sender_id: models.get(conversation_id),
    "get_prompt_for_conversation": lambda conversation_type, conversation_id, sender_id: f"PERSONA[{conversation_id}]",
    "get_prompt_for_conversation_optional": lambda conversation_type, conversation_id, sender_id: f"PERSONA[{conversation_id}]",
    "get_context_for_conversation": lambda conversation_type, conversation_id, sender_id: 20,
    "get_translate_lang_by_id": lambda cid: translate.get(cid),
    "_translate_text": fake_translate,
    "config_push_client": None,
    "_DB_ERRORS": _DB_ERRORS,
    # final fix wave: the one DB-error policy (F5) and the label shared with the scheduler (F6)
    "handle_db_error": getattr(store_mod, "handle_db_error", None),
    "db_wait_on_lock": store_mod.db_wait_on_lock,  # Task 15: the wait tier
    "_is_locked": store_mod._is_locked, "PROACTIVE_MARKERS": store_mod.PROACTIVE_MARKERS,  # final fix wave 2
    "delay_label": getattr(__import__("api.scheduler", fromlist=["x"]), "delay_label", None),
}
exec(compile(ast.Module(body=vars_ + fns, type_ignores=[]), SERVER, "exec"), ns)
ns["_PROC_STAT"] = PROC_STAT
http = TestClient(app)


def _send(**kw):
    return ns["_send_to_mesh"](**kw)


sched.set_dependencies(
    memory=mem, nonce_store=None, config_push_client=None, hmac_rotator=None, membership_cache=None,
    wind_orchestrator=wind, policy_manager=policy, consolidator=None, check_fingerprints=lambda: [],
    get_wind_config=lambda: None, generate_proactive_message=lambda **k: None,
    generate_reminder_message=lambda **k: None, send_to_mesh=_send, run_auto_ingestion=lambda: None,
    cleanup_send_caches=lambda: None, InboundConversation=lambda type, id: SimpleNamespace(type=type, id=id),
    reminder_manager=None, note_manager=None, message_queue=None, translate_outbound=None,
    generate_alert_message=lambda cid, batch: "alert-text", is_mesh_online=lambda: ns["mesh_is_online"](),
)
DEFAULTS = {
    "owner_short": "You were just switched on again. Say a short hello that you're back.",
    "owner_curious": "You were away for a while and are back now. You might want to ask why, or what changed.",
    "others_offline": "You were offline for a while and could not read or answer messages. "
                      "Tell them briefly that you were offline and are back.",
}
check("built-in defaults are the brief's texts", ns.get("BACK_ONLINE_DEFAULTS") == DEFAULTS, str(ns.get("BACK_ONLINE_DEFAULTS")))
check("fallbacks: owner \"I'm back.\", others the offline line",
      ns.get("BACK_ONLINE_FALLBACKS") == {"back_online": "I'm back.",
                                          "offline_notice": "I was offline for a while and couldn't read messages. I'm back now."})
check("frozen after more than 2 keep-alive intervals (76 s), short under 15 min, mesh pauses from 2 min",
      ns.get("JOI_FROZEN_AFTER_MS") == 76_000 and ns.get("BACK_ONLINE_SHORT_MS") == 15 * 60_000
      and ns.get("MESH_PAUSE_AFTER_MS") == 120_000)
check("[JOI-BACK] and [JOI-NOTICE] are storage prefixes",
      {"[JOI-BACK] ", "[JOI-NOTICE] "} <= set(ns.get("_STORAGE_PREFIXES", ())))


# ---------- helpers ----------
def state(key):
    return mem.get_state(key)


def pending():
    raw = state("pending_back_online")
    return json.loads(raw) if raw else None


def rows(kind=None, cid=None):
    with db_lock:
        all_rows = [mem._outbox_row(r) for r in conn.execute("SELECT * FROM outbox ORDER BY created_at, rowid").fetchall()]
    return [r for r in all_rows if (kind is None or r["kind"] == kind) and (cid is None or r["conversation_id"] == cid)]


def history(cid=None):
    with db_lock:
        q = "SELECT * FROM messages" + (" WHERE conversation_id = ?" if cid else "") + " ORDER BY id"
        return [dict(r) for r in conn.execute(q, (cid,) if cid else ()).fetchall()]


def join_threads():
    for t in list(threading.enumerate()):
        if t.name in ("mesh-resend", "back-online") and t is not threading.current_thread():
            t.join(10)


def up(epoch="E2", missed=None, quiet_since=None):
    body = {"event": "up", "epoch": epoch, "unsent": []}
    if missed is not None:
        body["missed"] = missed
    if quiet_since is not None:
        body["joi_quiet_since"] = quiet_since
    r = http.post("/api/v1/mesh/lifecycle", json=body)
    join_threads()
    return r


def shutting_down(reason="stop", unsent=()):
    return http.post("/api/v1/mesh/lifecycle", json={"event": "shutting_down", "epoch": "E1", "unsent": list(unsent),
                                                     "reason": reason})


def push(mid, st, ts=None):
    return http.post("/api/v1/message/status", json={"message_id": mid, "state": st, "signal_timestamp": ts,
                                                     "reason": None})


def start(gap_ms, reason="clean", updated=False):
    """A Joi start after gap_ms of downtime with the given cause (what startup_event classifies)."""
    now = now_ms()
    last = now - gap_ms
    mem.set_state("joi_last_alive_at", str(last))
    boot_at(T0 - 30 * 86400_000)
    if reason == "clean":
        mem.set_state("joi_clean_stop_at", str(last + 1000))
    elif reason == "reboot":
        boot_at(last + 30_000)
    elif reason == "tamper":
        with db_lock:
            conn.execute("INSERT INTO joi_alerts (kind, detail, created_at, delivered_at) VALUES ('tamper', 'x', ?, ?)",
                         (last + 500, last + 900))
            conn.commit()
    rec = ns["_classify_downtime"](now, updated)
    mem.set_state("joi_last_alive_at", str(now))
    return rec


class FakeStop:
    def __init__(self, n):
        self.n, self.waits = n, []

    def wait(self, t):
        self.waits.append(t)
        return len(self.waits) > self.n

    def is_set(self):
        return len(self.waits) > self.n


class FakePush:
    def __init__(self, results):
        self.results, self.pushes = list(results), []

    def check_mesh_sync(self):
        r = self.results.pop(0) if self.results else (True, "in_sync")
        return r() if callable(r) else r

    def push_config(self, force=False):
        self.pushes.append(force)
        return True, "x" * 20


IN_SYNC = (True, "in_sync")
EMPTY = (False, "mesh_empty")
UNREACHABLE = (False, "mesh_unreachable")


def keepalive(results, step_ms=38_000, before=None):
    """Run the real keep-alive loop once per result; the fake clock moves step_ms before each ping."""
    ns["config_push_client"] = FakePush(results)

    class Stop(FakeStop):
        def wait(self, t):
            r = super().wait(t)
            if not r and fake_time.FIXED_MS is not None:
                fake_time.FIXED_MS += step_ms
            if not r and before and len(self.waits) in before:
                before[len(self.waits)]()
            return r
    ns["_mesh_keepalive_loop"](Stop(len(results)))
    join_threads()


def pinged_until(ms):
    """Joi kept running (keep-alive pings every 38 s) until ms: the fake clock moves without a freeze."""
    clock(ms)
    mem.set_state("joi_last_alive_at", str(ms - 38_000))


def prompts_of(call):
    """The instruction note (last user turn) of an LLM call."""
    return call["messages"][-1]["content"] if call["messages"] else ""


def calls_for(cid):
    return [c for c in llm.calls if c["system"] and f"PERSONA[{cid}]" in c["system"]]


def drain():
    sched._handle_sent_outbox()


def reset():
    with db_lock:
        for t in ("messages", "system_state", "outbox", "joi_alerts"):
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
    join_threads()
    client.posts.clear()
    client.answer = queued()
    llm.calls.clear()
    llm.answer = None
    llm.gate = None
    mq.calls.clear()
    mq.fail = None
    translate.clear()
    translations.clear()
    exits.clear()
    recorded_outbound.clear()
    policy.owner = OWNER
    Mem.fail_add_outbox = None
    cap.records.clear()
    fake_time.FIXED_MS = None
    ns["_last_send_times"].clear()
    ns["_mesh_up_epoch"] = None
    ns["_last_mesh_outage"] = None
    ns["_owner_told_at"] = None
    ns["config_push_client"] = None
    for f in PROMPTS.glob("*.txt"):
        f.unlink()
    while not sched._sent_outbox_ids.empty():
        sched._sent_outbox_ids.get_nowait()
    boot_at(T0 - 30 * 86400_000)


def run(name, fn):
    print(f"--- {name}")
    reset()
    try:
        fn()
    except BaseException as e:  # a missing implementation shows up here
        import traceback
        traceback.print_exc()
        check(name, False, f"{type(e).__name__}: {e}")


def owner_rows():
    return rows("back_online", OWNER)


# ======================= owner: short or curious =======================

def test_owner_short_after_quick_clean_restart():
    clock(T0)
    rec = start(5 * 60_000, "clean")
    check("start classified clean, 5 min", rec and rec["reason"] == "clean" and not rec["updated"])
    up("E2")
    r = owner_rows()
    check("one back_online to the owner, handed to mesh (queued)",
          len(r) == 1 and r[0]["state"] == "queued" and r[0]["conv_type"] == "direct", str([x["state"] for x in r]))
    c = calls_for(OWNER)
    note = prompts_of(c[0]) if c else ""
    check("owner_short instruction", len(c) == 1 and DEFAULTS["owner_short"] in note and DEFAULTS["owner_curious"] not in note,
          note[:200])
    check("fact line: switched off for a while, with span and 5 min",
          "you were switched off for a while" in note and "5 min" in note and "today" in note, note)
    check("no update or Signal line", "you were updated" not in note and "Signal" not in note)
    check("generated through the message queue, normal priority",
          len(mq.calls) == 1 and mq.calls[0]["is_owner"] is False)
    check("pending cleared, outage counts 0", pending() is None and ns["current_outage_ms"]() == 0)
    clock(T0 + 14 * 60_000 + 59_000)
    start(14 * 60_000 + 59_000, "clean")
    llm.calls.clear()
    up("E3")
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("just under 15 min: still short", DEFAULTS["owner_short"] in note, note[:120])


def _curious_case(label, gap, reason, updated, fact):
    reset()
    clock(T0)
    start(gap, reason, updated)
    up("E2")
    c = calls_for(OWNER)
    note = prompts_of(c[0]) if c else ""
    check(f"{label}: one owner message, owner_curious", len(owner_rows()) == 1 and len(c) == 1
          and DEFAULTS["owner_curious"] in note and DEFAULTS["owner_short"] not in note, note[:200])
    check(f"{label}: fact line '{fact}'", fact in note, note)
    return note


def test_owner_curious_after_update():
    note = _curious_case("updated", 2 * 60_000, "clean", True, "you were updated")
    check("updated: the duration is there", "2 min" in note, note)


def test_owner_curious_after_crash():
    _curious_case("crash", 3 * 60_000, "crash", False, "you were switched off unexpectedly")


def test_owner_curious_after_reboot():
    _curious_case("reboot", 3 * 60_000, "reboot", False, "the computer you live on was restarted")


def test_owner_curious_after_15_min():
    note = _curious_case("clean 15 min", 15 * 60_000, "clean", False, "you were switched off for a while")
    check("15 min: the duration is there", "15 min" in note, note)


def test_owner_curious_after_tamper():
    _curious_case("tamper", 4 * 60_000, "tamper", False, "you stopped yourself because your files changed")


# ======================= update alert replaced, tamper alert kept =======================

def _fake_repo(commit, extra=None):
    repo = Path(tempfile.mkdtemp()) / "repo"
    (repo / ".git/refs/heads").mkdir(parents=True)
    (repo / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".git/refs/heads/main").write_text(commit + "\n")
    for name, text in (extra or {}).items():
        (repo / ".git" / name).write_text(text)
    return repo


def test_owner_message_replaces_update_alert():
    clock(T0)
    repo = _fake_repo("c" * 40)
    ns["REPO_ROOT"] = repo
    mem.set_state("code_commit", "d" * 40)
    updated = ns["_check_code_update"]()
    check("code changed: _check_code_update says so", updated is True)
    check("no code_update alert any more", not mem.get_pending_alerts(), str(mem.get_pending_alerts()))
    check("code_updated_at still recorded (reply awareness)", bool(state("code_updated_at")))
    start(90_000, "clean", updated)
    keepalive([IN_SYNC])
    sched._deliver_alerts()
    check("the owner gets one message: back_online with the update line, no alert",
          len(owner_rows()) == 1 and not rows("alert") and "you were updated" in prompts_of(calls_for(OWNER)[0]))
    # the tamper alert is unchanged: separate, critical
    mem.add_alert("tamper", detail="joi-api")
    sched._deliver_alerts()
    a = rows("alert")
    check("tamper alert still delivered on its own", len(a) == 1 and a[0]["conversation_id"] == OWNER
          and client.posts[-1]["message_id"] == a[0]["message_id"])
    src = open(SERVER).read()
    fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_check_code_update"][0]
    check("_check_code_update never adds an alert", "add_alert" not in ast.get_source_segment(src, fn))


def test_owner_context_includes_recent_history():
    clock(T0)
    base = T0 - 3600_000
    for i, (cid, d, text) in enumerate([(OWNER, "inbound", "hist-user-1"), (OWNER, "outbound", "[JOI-WIND] hist-joi-2"),
                                        (FRIEND, "inbound", "other-conv"), (OWNER, "inbound", "hist-user-3")]):
        mem.store_message(message_id=f"h{i}", direction=d, content_type="text", content_text=text,
                          timestamp=base + i * 1000, conversation_id=cid)
    start(30 * 60_000, "crash")
    up("E2", missed={GROUP: 1})
    c = calls_for(OWNER)
    msgs = c[0]["messages"] if c else []
    check("owner: recent history in order, before the instruction",
          [m["content"] for m in msgs[:-1]] == ["hist-user-1", "hist-joi-2", "hist-user-3"]
          and [m["role"] for m in msgs[:-1]] == ["user", "assistant", "user"], str(msgs))
    check("owner: no other conversation's history", not any("other-conv" in m["content"] for m in msgs))
    sysp = c[0]["system"] if c else ""
    check("owner: persona, facts and summaries of that conversation (as a reply gets them)",
          "PERSONA[" + OWNER + "]" in sysp and f"FACTS[{OWNER}]" in sysp and f"SUMMARIES[{OWNER}]" in sysp, sysp)
    check("owner: the conversation's own model", c and c[0]["model"] == "joi-owner-model")
    check("instruction is the last turn (role user)", msgs and msgs[-1]["role"] == "user"
          and DEFAULTS["owner_curious"] in msgs[-1]["content"])
    g = calls_for(GROUP)
    check("group notice: the group's persona, default model, others_offline",
          len(g) == 1 and g[0]["model"] is None and DEFAULTS["others_offline"] in prompts_of(g[0])
          and f"FACTS[{GROUP}]" in g[0]["system"])
    gr = rows("offline_notice", GROUP)
    check("group notice goes to the group", len(gr) == 1 and gr[0]["conv_type"] == "group"
          and client.posts[-1]["delivery"]["group_id"] == GROUP)


# ======================= prompt file =======================

def test_prompt_file_overrides_default():
    name = ns.get("BACK_ONLINE_PROMPT_FILE")
    check("prompt file name: a root *.txt that no conversation id can have",
          name == "_back_online.txt" and Path(name).suffix == ".txt" and name.startswith("_"))
    path = PROMPTS / name
    path.write_text("# Joi's back-online instructions\n"
                    "[owner_curious]\n# a comment inside\nASK-WHAT-CHANGED, in two\nlines.\n\n"
                    "[others_offline]\nCUSTOM-OFFLINE-LINE\n[nonsense]\nignored\n")
    got = ns["_back_online_instructions"]()
    check("sections override, missing one keeps its default, comments dropped",
          got == {"owner_short": DEFAULTS["owner_short"], "owner_curious": "ASK-WHAT-CHANGED, in two\nlines.",
                  "others_offline": "CUSTOM-OFFLINE-LINE"}, str(got))
    clock(T0)
    start(40 * 60_000, "crash")
    up("E2", missed={FRIEND: 1})
    owner_note = prompts_of(calls_for(OWNER)[0])
    friend_note = prompts_of(calls_for(FRIEND)[0])
    check("generation uses the file's owner_curious", "ASK-WHAT-CHANGED, in two\nlines." in owner_note
          and DEFAULTS["owner_curious"] not in owner_note)
    check("generation uses the file's others_offline", "CUSTOM-OFFLINE-LINE" in friend_note)
    path.write_text("[owner_short]\nSHORT-FROM-FILE\n")
    clock(T0 + 3600_000)
    start(60_000, "clean")
    keepalive([IN_SYNC])
    check("read on each use: the edited file counts", "SHORT-FROM-FILE" in prompts_of(calls_for(OWNER)[-1]))
    path.write_text("")
    check("empty file: all defaults", ns["_back_online_instructions"]() == DEFAULTS)
    path.unlink()
    check("missing file: all defaults", ns["_back_online_instructions"]() == DEFAULTS)
    # fingerprinted like the other prompt files, never a conversation's prompt
    path.write_text("[owner_short]\nx\n")
    saved = os.environ.get("JOI_PROMPTS_DIR")
    os.environ["JOI_PROMPTS_DIR"] = str(PROMPTS)
    try:
        files = ns["_get_config_files"]()
    finally:
        if saved is None:
            os.environ.pop("JOI_PROMPTS_DIR", None)
        else:
            os.environ["JOI_PROMPTS_DIR"] = saved
    check("fingerprinted (root *.txt)", str(path) in files, str(files))
    import config.prompts as prompts_mod
    old = prompts_mod.PROMPTS_DIR
    prompts_mod.PROMPTS_DIR = PROMPTS
    try:
        check("conversation prompts never read it (users/ and groups/ only)",
              prompts_mod.get_user_prompt("_back_online") == prompts_mod.DEFAULT_PROMPT
              and prompts_mod.get_group_prompt("_back_online") == prompts_mod.DEFAULT_PROMPT)
    finally:
        prompts_mod.PROMPTS_DIR = old


# ======================= others: "I was offline" =======================

def test_only_missed_conversations_get_notice():
    clock(T0)
    shutting_down("stop")
    clock(T0 + 30 * 60_000)
    up("E2", missed={FRIEND: 2, GROUP: 1, STRANGER: 4})
    got = sorted(r["conversation_id"] for r in rows("offline_notice"))
    check("only known conversations in missed get a notice", got == sorted([FRIEND, GROUP]), str(got))
    check("nobody else: not the stranger, not FRIEND2, not the owner (not in missed)",
          not rows("offline_notice", STRANGER) and not rows("offline_notice", FRIEND2) and not owner_rows())
    check("no LLM call for the stranger", not calls_for(STRANGER))
    note = prompts_of(calls_for(FRIEND)[0])
    check("notice: others_offline, no fact lines, no reasons",
          DEFAULTS["others_offline"] in note and "Signal" not in note and "switched" not in note
          and "updated" not in note and "What happened" not in note, note)
    check("unknown ids skipped and logged (count only)",
          "back_online_unknown_missed" in actions(), str(actions()))


def test_no_missed_no_notice():
    clock(T0)
    shutting_down("stop")
    clock(T0 + 30 * 60_000)
    up("E2", missed={})
    up("E3")
    check("no missed: no notice, no owner message (Joi was running), no LLM call",
          not rows("offline_notice") and not owner_rows() and not llm.calls)


def test_notices_after_resends():
    clock(T0 - 20 * 60_000)
    held = []
    for cid in (FRIEND, OWNER):
        mid = f"reply-{cid[-1]}-{uuid.uuid4().hex[:6]}"
        mem.add_outbox({"message_id": mid, "kind": "reply", "conversation_id": cid, "conv_type": "direct",
                        "recipient_id": cid, "recipient_transport_id": cid, "reply_to": None, "text": "held-reply",
                        "meta": {"base_text": "held-reply"}, "state": "queued", "mesh_epoch": "E1"})
        held.append(mid)
    clock(T0)
    start(20 * 60_000, "crash")
    up("E2", missed={FRIEND: 1, OWNER: 1})
    kinds = []
    for p in client.posts:
        r = mem.get_outbox(p["message_id"])
        kinds.append(r["kind"] if r else None)
    first_new = min((i for i, k in enumerate(kinds) if k in ("back_online", "offline_notice")), default=-1)
    check("held messages resent first, then the owner's back_online and the notice",
          kinds.count("reply") == 2 and first_new > max(i for i, k in enumerate(kinds) if k == "reply")
          and kinds.count("back_online") == 1 and kinds.count("offline_notice") == 1, str(kinds))
    check("owner is in missed: one message only (no notice for the owner)", not rows("offline_notice", OWNER))


def test_ignores_quiet_hours():
    now = datetime.now(timezone.utc)
    check("setup: FRIEND is snoozed and inside quiet hours", wind_state.wind_snooze_until > now
          and sched._in_quiet_hours(FRIEND, now))
    clock(T0)
    shutting_down("stop")
    clock(T0 + 20 * 60_000)
    up("E2", missed={FRIEND: 1})
    check("notice goes out anyway (no quiet hours, no snooze)", len(rows("offline_notice", FRIEND)) == 1
          and rows("offline_notice", FRIEND)[0]["state"] == "queued")


# ======================= stored only once sent =======================

def test_stored_only_after_sent():
    translate[FRIEND] = "sk"
    clock(T0)
    start(30 * 60_000, "crash")
    up("E2", missed={FRIEND: 1})
    b, n = owner_rows()[0], rows("offline_notice", FRIEND)[0]
    drain()
    check("queued: nothing in history", not history())
    push(b["message_id"], "stalled")
    push(n["message_id"], "stalled")
    drain()
    check("stalled: still nothing", not history())
    push(b["message_id"], "sent", ts=T0 + 5000)
    check("sent pushed, not drained yet: nothing stored on the endpoint thread", not history())
    drain()
    h = history(OWNER)
    check("owner: [JOI-BACK] + text stored once sent, at Signal's time",
          len(h) == 1 and h[0]["content_text"] == "[JOI-BACK] " + b["text"] and h[0]["direction"] == "outbound"
          and h[0]["timestamp"] == T0 + 5000, str(h))
    push(b["message_id"], "delivered")
    push(b["message_id"], "read")
    drain()
    check("receipts later: stored once", len(history(OWNER)) == 1)
    # before the reply: a sent notice the drain has not reached is recorded first
    push(n["message_id"], "sent", ts=T0 + 6000)
    while not sched._sent_outbox_ids.empty():
        sched._sent_outbox_ids.get_nowait()  # as if the drain had not run yet
    recorded = sched.record_sent_for_conversation(FRIEND)
    h = history(FRIEND)
    check("record before the reply: the notice is in history",
          recorded == 1 and len(h) == 1 and h[0]["content_text"] == "[JOI-NOTICE] " + n["text"], str(h))
    check("translated: the sent text is the translation, the English original kept for the LLM",
          n["text"].startswith("[sk] ") and h and h[0]["translated_text"] == "[JOI-NOTICE] " + n["meta"]["original_en"])
    chat = ns["_build_chat_messages"](mem.get_recent_messages(conversation_id=FRIEND))
    check("the prefix is stripped for the LLM", chat and chat[-1]["content"] == n["meta"]["original_en"], str(chat))
    # restart: a sent row not recorded yet is picked up at scheduler start
    reset()
    clock(T0)
    shutting_down("stop")
    clock(T0 + 20 * 60_000)
    up("E2", missed={FRIEND: 1})
    n = rows("offline_notice", FRIEND)[0]
    push(n["message_id"], "sent")
    while not sched._sent_outbox_ids.empty():
        sched._sent_outbox_ids.get_nowait()  # the in-memory queue is lost in a restart
    s2 = Scheduler(interval_seconds=60, startup_delay=0)
    s2.set_dependencies(**{k: getattr(sched, "_" + k) for k in (
        "memory", "nonce_store", "config_push_client", "hmac_rotator", "membership_cache", "wind_orchestrator",
        "policy_manager", "consolidator", "check_fingerprints", "get_wind_config", "generate_proactive_message",
        "generate_reminder_message", "send_to_mesh", "run_auto_ingestion", "cleanup_send_caches",
        "reminder_manager", "note_manager", "message_queue", "translate_outbound", "generate_alert_message",
        "is_mesh_online")}, InboundConversation=sched._InboundConversation)
    s2._running = False
    s2._scheduler_loop()
    s2._handle_sent_outbox()
    check("restart: a sent notice not recorded yet is recorded by the next scheduler",
          [x["content_text"] for x in history(FRIEND)] == ["[JOI-NOTICE] " + n["text"]])
    # a legacy mesh answers "ok": sent at once, recorded at the next drain
    reset()
    client.answer = lambda p: Resp(200, {"status": "ok", "data": {}})
    clock(T0)
    start(20 * 60_000, "crash")
    up("E2")
    check("legacy ok: sent", owner_rows() and owner_rows()[0]["state"] == "sent" and not history())
    drain()
    check("legacy ok: recorded at the next drain", len(history(OWNER)) == 1)


def test_dropped_leaves_no_trace_not_resent():
    clock(T0)
    start(30 * 60_000, "crash")
    up("E2", missed={FRIEND: 1})
    ids = [owner_rows()[0]["message_id"], rows("offline_notice", FRIEND)[0]["message_id"]]
    shutting_down("stop", unsent=ids)
    check("mesh lost them: dropped", [mem.get_outbox(i)["state"] for i in ids] == ["dropped", "dropped"])
    posts = len(client.posts)
    clock(T0 + 60_000)
    up("E3")
    sched._retry_unsent_outbox()
    drain()
    check("dropped: not resent by the next up, not re-posted",
          [mem.get_outbox(i)["state"] for i in ids] == ["dropped", "dropped"] and len(client.posts) == posts
          and len(rows("back_online")) == 1 and len(rows("offline_notice")) == 1)
    check("dropped: nothing in history", not history())
    check("dropped: no second owner message either (the start was handled)", pending() is None)


# ======================= guards =======================

def test_one_owner_message_per_start():
    clock(T0)
    start(30 * 60_000, "crash")
    up("E2")
    up("E2")  # mesh retried the push
    keepalive([IN_SYNC, IN_SYNC])
    ns["_set_mesh_offline"]("unreachable")
    keepalive([IN_SYNC])  # keep-alive recovery: dropped-only pass, then the hook
    check("one back_online for the start, whatever triggers come after", len(owner_rows()) == 1, len(owner_rows()))
    # both triggers at once: the up hook and the keep-alive
    reset()
    clock(T0)
    start(30 * 60_000, "crash")
    llm.gate = threading.Event()
    t = threading.Thread(target=lambda: up("E2"), name="test-up")
    t.start()
    deadline = time.monotonic() + 5
    while not llm.calls and time.monotonic() < deadline:
        time.sleep(0.01)
    ns["_start_owner_back_online"]("keepalive")
    time.sleep(0.2)
    llm.gate.set()
    t.join(10)
    join_threads()
    check("up hook and keep-alive at the same time: still one", len(owner_rows()) == 1 and len(calls_for(OWNER)) == 1,
          f"rows={len(owner_rows())} calls={len(calls_for(OWNER))}")
    # a new start is a new message
    clock(T0 + 3600_000)
    start(90_000, "clean")
    keepalive([IN_SYNC])
    check("the next start gets its own message", len(owner_rows()) == 2)
    # review path A: persisted "unreachable" + a long gap; the keep-alive recovery comes before mesh's up
    reset()
    clock(T0)
    ns["_set_mesh_offline"]("unreachable")
    start(30 * 60_000, "crash")
    keepalive([EMPTY])  # mesh paused: reachable, empty -> push -> keep-alive recovery (its hook: epoch None)
    after_recovery = len(owner_rows())
    up("E2", missed={OWNER: 2, FRIEND: 1})
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("path A: the recovery hook leaves a 2 min+ gap to up; up sends the one message",
          after_recovery == 0 and len(owner_rows()) == 1 and "you were switched off unexpectedly" in note,
          f"after_recovery={after_recovery} after_up={len(owner_rows())}")
    # review path B: the 4-ping fallback first, then a late up with the owner in missed
    reset()
    clock(T0)
    start(20 * 60_000, "crash")
    keepalive([IN_SYNC] * 4)
    a = len(owner_rows())
    up("E2", missed={OWNER: 1}, quiet_since=T0 - 20 * 60_000)
    check("path B: fallback sent, the late up adds no Signal-only message", a == 1 and len(owner_rows()) == 1,
          f"fallback={a} after_late_up={len(owner_rows())}")
    check("path B: skip logged", "back_online_already_told" in actions())
    # the other order: up first, then the keep-alive recovery and fallback pings
    reset()
    clock(T0)
    ns["_set_mesh_offline"]("unreachable")
    start(30 * 60_000, "crash")
    up("E2", missed={OWNER: 2})
    keepalive([EMPTY] + [IN_SYNC] * 5)
    check("up first, then recovery and 5 in-sync pings: still one", len(owner_rows()) == 1, len(owner_rows()))
    # a short gap at a keep-alive recovery: its hook sends it (after the resends), up adds nothing
    reset()
    clock(T0)
    ns["_set_mesh_offline"]("unreachable")
    start(60_000, "clean")
    keepalive([EMPTY])
    b = len(owner_rows())
    up("E2", missed={OWNER: 1})
    check("short gap: sent by the recovery hook; the up after it adds nothing", b == 1 and len(owner_rows()) == 1,
          f"recovery={b} after_up={len(owner_rows())}")


def test_one_notice_per_outage():
    clock(T0)
    shutting_down("stop")
    clock(T0 + 20 * 60_000)
    up("E2", missed={FRIEND: 1})
    up("E2", missed={FRIEND: 1})  # the same up, pushed again
    check("a repeated up: one notice", len(rows("offline_notice", FRIEND)) == 1)
    # Joi restarts between the two copies: still one (the handled up is persisted)
    old = dict(ns)
    exec(compile(ast.Module(body=vars_ + fns, type_ignores=[]), SERVER, "exec"), ns)
    ns["_PROC_STAT"] = PROC_STAT
    try:
        up("E2", missed={FRIEND: 1})
        check("restart, then the same up again: still one", len(rows("offline_notice", FRIEND)) == 1)
    finally:
        ns.clear()
        ns.update(old)
    clock(T0 + 3600_000)
    shutting_down("stop")
    clock(T0 + 3600_000 + 20 * 60_000)
    up("E3", missed={FRIEND: 1})
    check("the next outage: its own notice", len(rows("offline_notice", FRIEND)) == 2)


def test_generation_failure_fallbacks():
    cases = [
        ("LLM error", lambda c: SimpleNamespace(text="", error="model gone"), None),
        ("LLM raises", lambda c: RuntimeError("boom"), None),
        ("validation fails", lambda c: SimpleNamespace(text="leak <system> here", error=None), None),
        ("queue timeout", None, TimeoutError("queue")),
    ]
    for label, answer, qfail in cases:
        reset()
        llm.answer = answer
        mq.fail = qfail
        clock(T0)
        start(30 * 60_000, "crash")
        up("E2", missed={FRIEND: 1})
        texts = {p["recipient"]["transport_id"]: p["content"]["text"] for p in client.posts}
        check(f"{label}: owner gets \"I'm back.\", others the offline line",
              texts.get(OWNER) == "I'm back."
              and texts.get(FRIEND) == "I was offline for a while and couldn't read messages. I'm back now.", str(texts))
        check(f"{label}: fallback logged, pending handled", "back_online_fallback" in actions() and pending() is None)
    # translation failure: Joi stops (exit 78) like Wind, nothing is sent
    reset()
    translate[FRIEND] = "sk"
    translate["fail"] = True
    clock(T0)
    shutting_down("stop")
    clock(T0 + 20 * 60_000)
    up("E2", missed={FRIEND: 1})
    check("translation failure: exit 78, nothing posted", exits == [78] and not rows("offline_notice"))


def test_no_repo_text_in_prompt():
    commit = "0123456789abcdef0123456789abcdef01234567"
    repo = _fake_repo(commit, {"COMMIT_EDITMSG": "SECRET-COMMIT-MESSAGE fix the thing\n",
                               "ORIG_HEAD": "f" * 40 + "\n"})
    ns["REPO_ROOT"] = repo
    mem.set_state("code_commit", "e" * 40)
    clock(T0)
    updated = ns["_check_code_update"]()
    start(90_000, "clean", updated)
    keepalive([IN_SYNC])
    blob = json.dumps(llm.calls)
    bad = [w for w in (commit, commit[:12], "e" * 12, "SECRET-COMMIT-MESSAGE", str(repo), ".git", "commit", "git ")
           if w.lower() in blob.lower()]
    check("update reaches the owner as a fact line only", llm.calls and "you were updated" in prompts_of(llm.calls[0]))
    check("no repo or git text in any prompt", not bad, str(bad))


# ======================= controller rulings =======================

def test_hard_gate_pending_cleared_once_handed():
    clock(T0)
    start(2 * 3600_000, "crash")
    check("before: the 2 h downtime counts", ns["current_outage_ms"]() == 2 * 3600_000)
    up("E2")
    b = owner_rows()[0]
    check("handed to the outbox (queued): pending cleared, outage 0", b["state"] == "queued" and pending() is None
          and ns["current_outage_ms"]() == 0)
    shutting_down("stop", unsent=[b["message_id"]])
    check("the copy was lost later: still cleared", mem.get_outbox(b["message_id"])["state"] == "dropped"
          and pending() is None)
    clock(T0 + 3 * 86400_000)
    up("E3")
    shutting_down("stop")
    clock(T0 + 3 * 86400_000 + 3000)
    check("days later, a 3 s mesh restart: outage 3 s (no backlog drop)", ns["current_outage_ms"]() == 3000,
          ns["current_outage_ms"]())
    # the other answers that hand it over: unsent (outbox owns the retry), legacy sent
    for label, answer, want in (("unsent (no answer)", lambda p: httpx.ConnectError("down"), "unsent"),
                                ("mesh 503", lambda p: Resp(503, {"status": "error", "error": "shutting_down"}), "unsent"),
                                ("failed (400)", lambda p: Resp(400, {"status": "error", "error": "bad"}), "failed")):
        reset()
        clock(T0)
        start(2 * 3600_000, "crash")
        client.answer = answer
        keepalive([IN_SYNC] * 4)
        r = owner_rows()
        check(f"{label}: row {want}, pending cleared, outage 0", len(r) == 1 and r[0]["state"] == want
              and pending() is None and ns["current_outage_ms"]() == 0, str([x["state"] for x in r]))
    # no owner configured: the start is handled anyway
    reset()
    policy.owner = None
    clock(T0)
    start(2 * 3600_000, "crash")
    keepalive([IN_SYNC] * 4)
    check("no owner: nothing sent, pending cleared", not rows() and pending() is None and ns["current_outage_ms"]() == 0)
    # a (non-DB) error before the hand-off keeps the record for the next try
    reset()
    clock(T0)
    rec = start(2 * 3600_000, "crash")
    Mem.fail_add_outbox = RuntimeError("outbox write refused")
    keepalive([IN_SYNC] * 4)
    check("non-DB error before the hand-off: pending kept for a retry, Joi keeps running",
          pending() == rec and not rows() and not exits, str(pending()))
    Mem.fail_add_outbox = None
    keepalive([IN_SYNC] * 4)
    check("next in-sync keep-alives: sent, cleared", len(owner_rows()) == 1 and pending() is None)


def test_vm_freeze_counts_as_downtime():
    clock(T0)
    mem.set_state("joi_last_alive_at", str(T0))
    keepalive([IN_SYNC, IN_SYNC])
    check("normal keep-alive gaps (38 s): nothing recorded", pending() is None and not rows())
    keepalive([IN_SYNC], step_ms=76_000)
    check("exactly 2 intervals: not a freeze", pending() is None)
    last = now_ms()
    keepalive([IN_SYNC], step_ms=100_000)
    r = owner_rows()
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("100 s freeze (under mesh's 2 min): owner message on the first in-sync ping (curious, unexpectedly)",
          len(r) == 1 and DEFAULTS["owner_curious"] in note and "you were switched off unexpectedly" in note, note)
    check("freeze handled: pending cleared, last-alive = now", pending() is None and state("joi_last_alive_at") == str(last + 100_000))
    seen4 = {}
    keepalive([IN_SYNC] * 4, before={1: lambda: clock(now_ms() + 10 * 60_000),
                                     4: lambda: seen4.update(rows=len(owner_rows()))})
    note = prompts_of(calls_for(OWNER)[-1]) if len(calls_for(OWNER)) == 2 else ""
    check("10 min freeze, no up (mesh did not pause after all): waits, then sent on the 4th in-sync ping",
          seen4.get("rows") == 1 and len(owner_rows()) == 2 and "you were switched off unexpectedly" in note
          and "10 min" in note, f"{seen4} rows={len(owner_rows())}")
    # long freeze: mesh paused, so the ping finds it empty, pushes, and "up" follows
    reset()
    clock(T0)
    mem.set_state("joi_last_alive_at", str(T0))
    seen = {}

    def ping_after_freeze():
        seen["pending"] = pending()
        seen["outage"] = ns["current_outage_ms"]()
        return EMPTY
    keepalive([ping_after_freeze], step_ms=40 * 60_000)
    p = pending()
    check("40 min freeze: merged as crash, from the previous write to now, before the ping",
          p == {"since": T0, "until": T0 + 40 * 60_000, "reason": "crash", "updated": False}
          and seen.get("outage") == 40 * 60_000, str(p))
    check("mesh_empty: config pushed (carries the outage), no owner message yet", ns["config_push_client"].pushes == [True]
          and not owner_rows())
    up("E2", missed={OWNER: 3, FRIEND: 1}, quiet_since=T0)
    check("then up: one owner message (the freeze), friend notice", len(owner_rows()) == 1
          and len(rows("offline_notice", FRIEND)) == 1 and pending() is None)
    note = prompts_of(calls_for(OWNER)[-1]) if calls_for(OWNER) else ""
    check("her own downtime dropped the messages: only the crash line, no Signal line",
          "you were switched off unexpectedly" in note and "Signal" not in note, note)
    # a freeze while an earlier start is not handled yet: merged
    reset()
    clock(T0)
    start(5 * 60_000, "clean", updated=True)
    ns["_set_mesh_offline"]("stopped")  # mesh away: nothing goes out yet
    keepalive([IN_SYNC], step_ms=5 * 60_000)
    p = pending()
    check("freeze merged into the pending start: earliest since, crash, updated kept",
          p and p["since"] == T0 - 5 * 60_000 and p["reason"] == "crash" and p["updated"] is True and not owner_rows(), str(p))


def test_owner_message_on_keepalive_when_mesh_did_not_pause():
    clock(T0)
    start(90_000, "clean")
    ns["_set_mesh_offline"]("stopped")
    keepalive([IN_SYNC])
    check("mesh offline per Joi's state: an in-sync ping sends nothing (wait for up)", not owner_rows())
    up("E2")
    check("up: sent then", len(owner_rows()) == 1)
    reset()
    clock(T0)
    start(90_000, "clean")
    keepalive([UNREACHABLE])
    check("unreachable ping: nothing", not owner_rows())
    keepalive([EMPTY])
    check("mesh_empty ping: nothing (a push and up follow)", not owner_rows())
    keepalive([IN_SYNC])
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("first in-sync ping while online: the short hello", len(owner_rows()) == 1 and DEFAULTS["owner_short"] in note)
    keepalive([IN_SYNC, IN_SYNC])
    check("later pings: no more", len(owner_rows()) == 1)


def test_mesh_outage_with_joi_running():
    for reason in ("signal_unlinked", "clock_skew", "stop"):
        reset()
        clock(T0)
        shutting_down(reason)
        clock(T0 + 2 * 3600_000)
        up("E2", missed={OWNER: 2, FRIEND: 1})
        note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
        check(f"{reason}: owner in missed -> owner_curious with the Signal line and span",
              len(owner_rows()) == 1 and DEFAULTS["owner_curious"] in note
              and "your Signal app was down; you couldn't send or receive" in note and "2 hours" in note, note)
        check(f"{reason}: no technical reason in the prompt, and not \"switched off\" (Joi was running)",
              not any(w in note.lower() for w in ("unlink", "clock", "skew", "stopped", "mesh", "switched off")), note)
        check(f"{reason}: friend notice", len(rows("offline_notice", FRIEND)) == 1)
    reset()
    clock(T0)
    shutting_down("stop")
    clock(T0 + 3600_000)
    up("E2", missed={FRIEND: 1})
    check("owner not in missed, Joi running: no owner message", not owner_rows())
    # unreachable: the keep-alive recovery comes first, then mesh's up with the missed
    reset()
    clock(T0)
    keepalive([UNREACHABLE, UNREACHABLE])
    since = int(state("mesh_offline_since"))
    pinged_until(since + 3600_000)
    keepalive([EMPTY])
    check("keep-alive recovery (missed {}): no message", not owner_rows() and not rows("offline_notice"))
    up("E2", missed={OWNER: 1})
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("then up with the owner in missed: Signal line with the recovered outage's span",
          len(owner_rows()) == 1 and "your Signal app was down" in note and "1 hour" in note, note)


def test_resend_incomplete_still_sends():
    clock(T0)
    shutting_down("stop")
    mem.add_outbox({"message_id": "held-x", "kind": "reply", "conversation_id": FRIEND, "conv_type": "direct",
                    "recipient_id": FRIEND, "recipient_transport_id": FRIEND, "reply_to": None, "text": "held",
                    "meta": {"base_text": "held"}, "state": "dropped", "mesh_epoch": "E1"})
    real = ns["_resend_outbox_row"]
    ns["_resend_outbox_row"] = lambda row: 1 / 0
    try:
        clock(T0 + 20 * 60_000)
        start(20 * 60_000, "crash")
        up("E2", missed={FRIEND: 1})
    finally:
        ns["_resend_outbox_row"] = real
    check("resend pass failed: owner message and notice still go out",
          len(owner_rows()) == 1 and len(rows("offline_notice", FRIEND)) == 1)
    check("resends incomplete logged", "back_online_resend_incomplete" in actions(logging.WARNING), str(actions()))


def test_keepalive_waits_for_running_resend_pass():
    clock(T0)
    start(90_000, "crash")
    mem.add_outbox({"message_id": "held-y", "kind": "reply", "conversation_id": OWNER, "conv_type": "direct",
                    "recipient_id": OWNER, "recipient_transport_id": OWNER, "reply_to": None, "text": "held",
                    "meta": {"base_text": "held"}, "state": "dropped", "mesh_epoch": "E1"})
    gate, entered = threading.Event(), threading.Event()

    def slow(p):
        entered.set()
        gate.wait(10)
        return queued()(p)
    client.answer = slow
    r = http.post("/api/v1/mesh/lifecycle", json={"event": "up", "epoch": "E2", "unsent": []})
    entered.wait(5)
    ns["config_push_client"] = FakePush([IN_SYNC])

    class Stop(FakeStop):
        def wait(self, t):
            res = super().wait(t)
            if not res:
                fake_time.FIXED_MS += 38_000
            return res
    ns["_mesh_keepalive_loop"](Stop(1))
    time.sleep(0.2)
    check("in-sync ping while the resend pass runs: no owner message yet",
          r.status_code == 200 and not owner_rows() and not any(t.name == "back-online" for t in threading.enumerate()))
    gate.set()
    join_threads()
    kinds = [mem.get_outbox(p["message_id"])["kind"] for p in client.posts]
    check("the pass's hook sends it, after the held message", kinds == ["reply", "back_online"], str(kinds))


def test_notice_lookup_uses_index():
    seen = []

    class Spy:
        def execute(self, sql, params=()):
            seen.append((sql, params))
            return conn.execute(sql, params)

    spy = Mem()
    spy._connect = lambda: Spy()
    MemoryStore.get_unrecorded_notices(spy, FRIEND)
    with db_lock:
        plan = " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + seen[0][0], seen[0][1]).fetchall())
    check("the before-the-reply lookup uses idx_outbox_unrecorded_notice", "idx_outbox_unrecorded_notice" in plan, plan)


def test_keepalive_trigger_short_vs_long_gap():
    # short gap (mesh cannot have paused): the first in-sync ping sends it
    clock(T0)
    start(119_000, "clean")
    keepalive([IN_SYNC])
    check("gap under 2 min: sent on the first in-sync keep-alive", len(owner_rows()) == 1)
    # long gap: mesh paused, its up brings it, after the resends
    reset()
    clock(T0 - 3 * 60_000)
    mem.add_outbox({"message_id": "held-z", "kind": "reply", "conversation_id": FRIEND, "conv_type": "direct",
                    "recipient_id": FRIEND, "recipient_transport_id": FRIEND, "reply_to": None, "text": "held",
                    "meta": {"base_text": "held"}, "state": "queued", "mesh_epoch": "E1"})
    clock(T0)
    start(120_000, "clean")
    keepalive([IN_SYNC, IN_SYNC, IN_SYNC])
    check("gap of 2 min: 3 in-sync keep-alives send nothing (wait for up)", not owner_rows() and pending() is not None)
    clock(now_ms() + 1000)
    up("E2")
    kinds = [mem.get_outbox(p["message_id"])["kind"] for p in client.posts]
    check("then up: sent by the hook, after the resend", kinds == ["reply", "back_online"], str(kinds))
    keepalive([IN_SYNC] * 4)
    check("later in-sync pings: still one", len(owner_rows()) == 1)
    # long gap, up lost: 4 in-sync keep-alives in a row
    reset()
    clock(T0)
    start(20 * 60_000, "crash")
    seen = {}
    keepalive([IN_SYNC] * 4, before={4: lambda: seen.update(before_4th=len(owner_rows()))})
    check("up lost: nothing after 3, sent on the 4th in-sync keep-alive",
          seen.get("before_4th") == 0 and len(owner_rows()) == 1, f"{seen} rows={len(owner_rows())}")
    # the same count and reset rule as Task 12's fallback
    for label, results in (("mesh_empty", [IN_SYNC] * 3 + [EMPTY] + [IN_SYNC] * 3),
                           ("unreachable", [IN_SYNC] * 3 + [UNREACHABLE] + [IN_SYNC] * 3),
                           ("drift", [IN_SYNC] * 3 + [(False, "mesh_drift")] + [IN_SYNC] * 3)):
        reset()
        clock(T0)
        start(20 * 60_000, "crash")
        keepalive(results)
        check(f"3 in sync, {label}, 3 more: not sent (the count starts again)", not owner_rows())
    reset()
    clock(T0)
    start(20 * 60_000, "crash")
    merged = lambda: mem.set_state("pending_back_online", json.dumps({**pending(), "until": pending()["until"] + 1}))  # noqa: E731
    seen6 = {}
    keepalive([IN_SYNC] * 6, before={3: merged, 6: lambda: seen6.update(before_6th=len(owner_rows()))})
    check("a new (merged) downtime record starts the count again: 2 + 4 pings, sent on the 6th only",
          seen6.get("before_6th") == 0 and len(owner_rows()) == 1, f"{seen6} rows={len(owner_rows())}")
    reset()
    clock(T0)
    start(20 * 60_000, "crash")
    keepalive([IN_SYNC] * 2, before={2: lambda: ns["_set_mesh_offline"]("stopped")})
    keepalive([IN_SYNC] * 3)
    check("mesh offline per Joi's state: in-sync pings do not count", not owner_rows())


def test_mining_and_consolidation_skip_back_online():
    from memory.consolidation import MemoryConsolidator
    from memory.store import Message
    from wind.orchestrator import WindOrchestrator

    MINE = "mining-test-conversation"  # Wind's own mining logs name the conversation (not Task 13 code)

    def msg(i, d, text):
        return Message(id=i, message_id=f"m{i}", direction=d, channel="direct", content_type="text",
                       content_text=text, conversation_id=MINE, reply_to_id=None, timestamp=T0 + i * 1000,
                       created_at=T0 + i * 1000)
    convo = [msg(1, "inbound", "user-said-1"), msg(2, "outbound", "[JOI-BACK] back-text-x"),
             msg(3, "inbound", "user-said-2"), msg(4, "outbound", "[JOI-NOTICE] notice-text-x"),
             msg(5, "outbound", "joi-reply-y"), msg(6, "outbound", "[JOI-WIND] wind-text-x"),
             msg(7, "inbound", "user-said-3")]
    prompts = []
    fake_llm = SimpleNamespace(generate=lambda prompt, model=None: (prompts.append(prompt), SimpleNamespace(
        text="They talked about their day and plans for the weekend in some detail.", error=None))[1])
    cons = MemoryConsolidator(memory=SimpleNamespace(get_conversation_zoneinfo=lambda cid: ZoneInfo("UTC")),
                              llm_client=fake_llm, consolidation_model="m")
    cons.summarize_messages(convo, store=False)
    p = prompts[-1] if prompts else ""
    check("consolidation: [JOI-BACK] and [JOI-NOTICE] left out of the summary input (like [JOI-WIND])",
          "user-said-1" in p and "joi-reply-y" in p and "back-text-x" not in p and "notice-text-x" not in p
          and "wind-text-x" not in p, p[-400:])
    # Wind tension mining: they neither count as conversation nor reach the transcript
    mined, updates = [], []
    fake = SimpleNamespace(
        state_manager=SimpleNamespace(update_state=lambda cid, **k: updates.append(k)),
        _get_conversation_tz=lambda cid: ZoneInfo("UTC"), feedback_manager=None, memory=None,
        _outcome_ttl_days=30, _curiosity_model="cur",
        _llm_client=SimpleNamespace(generate=lambda prompt, model=None: (mined.append(prompt),
                                                                          SimpleNamespace(text="SKIP", error=None))[1]))
    four = [msg(i, "inbound", f"user-said-{i}") for i in range(1, 5)]
    WindOrchestrator._mine_tension_from_messages(fake, four + [msg(8, "outbound", "[JOI-BACK] back-text-x"),
                                                               msg(9, "outbound", "[JOI-NOTICE] notice-text-x")],
                                                 MINE, datetime.now(timezone.utc))
    check("mining: 4 user messages + [JOI-BACK]/[JOI-NOTICE] are not enough (they do not count)",
          not mined and updates, str(updates))
    try:
        WindOrchestrator._mine_tension_from_messages(fake, convo + [msg(10, "inbound", "user-said-4")], MINE,
                                                     datetime.now(timezone.utc))
    except Exception as exc:  # anything after the LLM call is out of scope here
        print("    (mining after the LLM call:", type(exc).__name__, ")")
    t = mined[-1] if mined else ""
    check("mining: [JOI-BACK] and [JOI-NOTICE] left out of the transcript (like [JOI-WIND])",
          "user-said-1" in t and "back-text-x" not in t and "notice-text-x" not in t and "wind-text-x" not in t,
          t[-300:])


def test_signal_line_only_for_a_mesh_outage():
    # mesh went down while Joi ran, then Joi went down too: both facts
    clock(T0 - 3600_000)
    shutting_down("signal_unlinked")
    clock(T0)
    start(30 * 60_000, "crash")
    up("E2", missed={OWNER: 1})
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("mesh outage began before Joi went down: crash line and Signal line (one message)",
          len(owner_rows()) == 1 and "you were switched off unexpectedly" in note
          and "your Signal app was down" in note and "1 hour" in note, note)
    # Joi went down first, mesh paused because of her: only her own line
    reset()
    clock(T0)
    start(30 * 60_000, "crash")
    up("E2", missed={OWNER: 1}, quiet_since=T0 - 30 * 60_000)
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("only her own downtime: no Signal line", "Signal" not in note and "unexpectedly" in note, note)
    # no own downtime: the Signal line alone (owner_curious), as before
    reset()
    clock(T0)
    shutting_down("stop")
    clock(T0 + 3600_000)
    up("E2", missed={OWNER: 1})
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("no own downtime: Signal line alone", "your Signal app was down" in note and "switched off" not in note, note)


def test_no_put_back_after_hand_off():
    clock(T0)
    start(90_000, "crash")
    real = sched.on_outbox_state
    client.answer = lambda p: Resp(200, {"status": "ok", "data": {}})  # legacy ok: queued for history at once
    sched.on_outbox_state = lambda row, st: 1 / 0
    try:
        keepalive([IN_SYNC])
    finally:
        sched.on_outbox_state = real
    check("error after the hand-off: the record is not put back (no second message later)",
          len(owner_rows()) == 1 and pending() is None and ns["current_outage_ms"]() == 0, str(pending()))
    check("error after the hand-off: logged, Joi keeps running", "back_online_record_failed" in actions() and not exits)
    keepalive([IN_SYNC] * 4)
    check("later pings: still one", len(owner_rows()) == 1)


def test_db_errors_fail_hard():
    import sqlite3 as _sq
    # owner path, keep-alive trigger: the outbox write fails
    clock(T0)
    start(90_000, "crash")
    Mem.fail_add_outbox = _sq.OperationalError("disk I/O error")
    keepalive([IN_SYNC])
    Mem.fail_add_outbox = None
    check("owner path: DB error -> exit 78 (not logged and retried)", exits == [78] and not rows(), str(exits))
    check("owner path: CRITICAL logged, no put-back",
          {"back_online_db_fail", "outbox_db_fail"} & set(actions(logging.CRITICAL)) and pending() is None,
          str(actions(logging.CRITICAL)))
    # owner path, up hook: the history read inside the queue handler fails
    reset()
    clock(T0)
    start(30 * 60_000, "crash")
    real = Mem.get_recent_messages
    Mem.get_recent_messages = lambda self, *a, **k: (_ for _ in ()).throw(_sq.DatabaseError("malformed"))
    try:
        up("E2")
    finally:
        Mem.get_recent_messages = real
    check("generation in the queue: DB error -> exit 78, no fallback sent", exits == [78] and not rows(), str(exits))
    # notice path
    reset()
    clock(T0)
    shutting_down("stop")
    clock(T0 + 20 * 60_000)
    Mem.fail_add_outbox = _sq.OperationalError("disk I/O error")
    up("E2", missed={FRIEND: 1, FRIEND2: 1})
    Mem.fail_add_outbox = None
    check("notice path: DB error -> exit 78, the next notice not tried", exits == [78] and not rows(), str(exits))


def test_one_failing_notice_does_not_stop_the_others():
    clock(T0)
    shutting_down("stop")
    clock(T0 + 20 * 60_000)
    translate[FRIEND] = "sk"
    real = ns["_translate_text"]
    ns["_translate_text"] = lambda text, lang, d: 1 / 0  # a non-DB failure in FRIEND's notice only
    try:
        up("E2", missed={FRIEND: 1, FRIEND2: 1, GROUP: 1})
    finally:
        ns["_translate_text"] = real
    got = sorted(r["conversation_id"] for r in rows("offline_notice"))
    check("FRIEND's notice failed, FRIEND2 and the group still get theirs", got == sorted([FRIEND2, GROUP]) and not exits,
          str(got))
    rec = [r for r in cap.records if getattr(r, "action", None) == "back_online_notice"]
    check("logged: one failed, two handed", "back_online_notice_failed" in actions()
          and rec and rec[-1].failed == 1 and rec[-1].handed == 2)


def test_notice_skipped_after_traffic_since_online():
    """F7: "I was offline" never arrives after she already answered there: skipped when the
    conversation had any message in or out since mesh came back (checked before generating and
    again before the hand-off). Earlier traffic does not count."""
    def add_msg(cid, direction, at_ms):
        with db_lock:
            conn.execute("INSERT INTO messages (message_id, direction, content_type, content_text, conversation_id, "
                         "timestamp, created_at) VALUES (?, ?, 'text', 'x', ?, ?, ?)",
                         (f"m-{uuid.uuid4().hex[:8]}", direction, cid, at_ms, at_ms))
            conn.commit()
    clock(T0)
    shutting_down("stop")
    clock(T0 + 20 * 60_000)
    online_at = now_ms()  # the up below comes in at this (fixed) time
    add_msg(GROUP, "inbound", online_at - 60_000)  # before she was back: does not count
    add_msg(FRIEND2, "outbound", online_at - 1)
    add_msg(FRIEND, "inbound", online_at + 5_000)  # FRIEND wrote while the notice waited: before generating

    def answer(call):
        if call["system"] and f"PERSONA[{FRIEND2}]" in call["system"]:
            add_msg(FRIEND2, "outbound", online_at + 10_000)  # she answered FRIEND2 while this one was generated
        text = f"gen-{uuid.uuid4().hex[:10]}"
        TEXTS.add(text)
        return SimpleNamespace(text=text, error=None)
    llm.answer = answer
    up("E2", missed={FRIEND: 1, FRIEND2: 1, GROUP: 1})
    check("F7: traffic since online before generating -> no notice, not even generated",
          not rows("offline_notice", FRIEND) and not calls_for(FRIEND), str(rows("offline_notice", FRIEND)))
    check("F7: traffic since online during generation -> no notice handed over",
          not rows("offline_notice", FRIEND2) and len(calls_for(FRIEND2)) == 1, str(rows("offline_notice", FRIEND2)))
    check("F7: no traffic since online -> notice", len(rows("offline_notice", GROUP)) == 1)
    skipped = [r for r in cap.records if getattr(r, "action", None) == "back_online_notice_skipped"]
    check("F7: each skip logged (kind and stage, no ids)", len(skipped) == 2
          and not [r for r in skipped if any(i in str(vars(r)) for i in IDS)], str([vars(r).get("stage") for r in skipped]))


def test_first_start_after_deploy():
    clock(T0)
    repo = _fake_repo("a" * 40)
    ns["REPO_ROOT"] = repo
    mem.set_state("code_commit", "b" * 40)  # an older version ran, without a last-alive time
    updated = ns["_check_code_update"]()
    rec = ns["_classify_downtime"](now_ms(), updated)
    check("no last-alive yet, code updated: a record of no length (clean, updated)",
          rec == {"since": T0, "until": T0, "reason": "clean", "updated": True} and pending() == rec, str(rec))
    mem.set_state("joi_last_alive_at", str(T0))
    keepalive([IN_SYNC])
    note = prompts_of(calls_for(OWNER)[0]) if calls_for(OWNER) else ""
    check("the owner hears of the update (as the old alert told her)", len(owner_rows()) == 1
          and "you were updated" in note and DEFAULTS["owner_curious"] in note, note)
    check("no empty span in the fact line", "you were updated (" not in note, note)
    reset()
    clock(T0)
    ns["REPO_ROOT"] = repo
    first = ns["_check_code_update"]()  # no commit recorded: a genuine first start
    check("genuine first start: no record, no message",
          first is False and ns["_classify_downtime"](now_ms(), first) is None and pending() is None)
    mem.set_state("joi_last_alive_at", str(T0))
    keepalive([IN_SYNC] * 4)
    check("genuine first start: nothing sent", not owner_rows())


def test_kinds_everywhere():
    src = open(SERVER).read() + open(SCHED).read()
    check("outbox kind comment lists the new kinds", "back_online" in store_mod.SCHEMA_SQL
          and "offline_notice" in store_mod.SCHEMA_SQL)
    fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_resend_outbox_row"][0]
    seg = ast.get_source_segment(open(SERVER).read(), fn)
    check("resend rule: like wind (dropped, never resent)", "back_online" in seg and "offline_notice" in seg)
    check("scheduler sent actions know the kinds", "back_online" in open(SCHED).read() and "[JOI-NOTICE] " in src)


def test_logs_have_no_text_or_ids():
    leaked = []
    for r in all_records:
        blob = r.getMessage() + " " + " ".join(f"{k}={v}" for k, v in vars(r).items() if k not in ("args", "msg"))
        hits = [t for t in TEXTS if t in blob] + [i for i in IDS if i in blob]
        hits += [t for t in ("I'm back.", "couldn't read messages", DEFAULTS["owner_curious"][:30], "hist-user")
                 if t in blob]
        if hits:
            leaked.append((r.getMessage(), getattr(r, "action", None), hits[:2]))
    check("no message text, instruction, phone number or group id in any log line", not leaked, str(leaked[:4]))
    seen = {getattr(r, "action", None) for r in all_records}
    check("new log lines seen", {"back_online_owner", "back_online_notice", "joi_frozen"} <= seen,
          str(sorted(a for a in seen if a and "back" in a or a == "joi_frozen")))


tests = [
    test_owner_short_after_quick_clean_restart,
    test_owner_curious_after_update,
    test_owner_curious_after_crash,
    test_owner_curious_after_reboot,
    test_owner_curious_after_15_min,
    test_owner_curious_after_tamper,
    test_owner_message_replaces_update_alert,
    test_owner_context_includes_recent_history,
    test_prompt_file_overrides_default,
    test_only_missed_conversations_get_notice,
    test_no_missed_no_notice,
    test_notices_after_resends,
    test_ignores_quiet_hours,
    test_stored_only_after_sent,
    test_dropped_leaves_no_trace_not_resent,
    test_one_owner_message_per_start,
    test_one_notice_per_outage,
    test_generation_failure_fallbacks,
    test_no_repo_text_in_prompt,
    test_hard_gate_pending_cleared_once_handed,
    test_vm_freeze_counts_as_downtime,
    test_owner_message_on_keepalive_when_mesh_did_not_pause,
    test_mesh_outage_with_joi_running,
    test_resend_incomplete_still_sends,
    test_keepalive_waits_for_running_resend_pass,
    test_keepalive_trigger_short_vs_long_gap,
    test_mining_and_consolidation_skip_back_online,
    test_signal_line_only_for_a_mesh_outage,
    test_no_put_back_after_hand_off,
    test_db_errors_fail_hard,
    test_one_failing_notice_does_not_stop_the_others,
    test_notice_skipped_after_traffic_since_online,  # final fix wave F7
    test_first_start_after_deploy,
    test_notice_lookup_uses_index,
    test_kinds_everywhere,
]
for t in tests:
    run(t.__name__, t)
print("--- logs")
test_logs_have_no_text_or_ids()
print("FAILS:", fails)
raise SystemExit(fails)
