"""Joi knows when mesh is offline, and why she herself was down (Task 12).

Real CREATE TABLEs on in-memory SQLite and real MemoryStore methods, the mesh-link and
downtime functions plus the lifecycle route extracted from server.py via AST (with the real
_send_to_mesh and resend pass against a fake mesh client), the real Scheduler and a real
WindOrchestrator (impulse stubbed to "above threshold"). Fake clock, fake /proc/stat.
"""
import ast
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

import api.scheduler as sched_mod  # noqa: E402
import memory.store as store_mod  # noqa: E402
from api.scheduler import Scheduler  # noqa: E402
from memory.store import MemoryStore  # noqa: E402
from wind.config import WindConfig  # noqa: E402
from wind.impulse import GateResult, ImpulseResult  # noqa: E402
from wind.orchestrator import WindOrchestrator  # noqa: E402

SERVER = JOI + "/api/server.py"
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


# ---------- log capture ----------
all_records = []  # every record of the run, for the privacy check at the end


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
    return [getattr(r, "action", None) for r in cap.records if level is None or r.levelno == level]


# ---------- DB: the real CREATE TABLEs ----------
conn = sqlite3.connect(":memory:", check_same_thread=False)
conn.row_factory = sqlite3.Row
for table in ("messages", "system_state", "wind_state", "pending_topics", "topic_feedback",
              "wind_decision_log", "outbox", "joi_alerts"):
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\);", store_mod.SCHEMA_SQL, re.S)
    conn.execute(m.group(0))
for idx in ("idx_outbox_state", "idx_outbox_unrecorded"):
    m = re.search(rf"CREATE INDEX IF NOT EXISTS {idx}[^;]*;", store_mod.SCHEMA_SQL)
    if m:
        conn.execute(m.group(0))
db_lock = threading.RLock()  # one connection shared by the test's threads


class LockedConn:
    def execute(self, *a, **k):
        with db_lock:
            return conn.execute(*a, **k)

    def commit(self):
        with db_lock:
            conn.commit()


locked_conn = LockedConn()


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
    closed = 0

    def get_conversation_tz(self, cid):
        return None

    def get_conversation_zoneinfo(self, cid):
        return ZoneInfo("UTC")

    def get_message_count_for_conversation(self, cid):
        return 0

    def close(self):
        Mem.closed += 1


for _name in ("get_state", "set_state", "add_alert", "get_pending_alerts", "set_alert_message",
              "mark_alerts_delivered", "has_alert_since", "add_outbox", "get_outbox", "set_outbox_state",
              "get_outbox_in_states", "has_wind_in_flight", "drop_stale_in_flight", "claim_sent_actions",
              "get_unrecorded_sent", "get_alert_outbox", "store_message", "update_translated_text",
              "get_unrecorded_notices",  # Task 13
              "claim_resend",  # final fix wave F3: claim + replacement row in one transaction
              "set_states"):  # Task 15: the mesh offline state changes in one transaction
    _fn = getattr(MemoryStore, _name, None)
    if _fn is not None:
        setattr(Mem, _name, _locked(_fn))

mem = Mem()
check("store has has_alert_since", hasattr(Mem, "has_alert_since"))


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
        self.gate = None
        self.entered = threading.Event()

    def post(self, url, content=None, headers=None):
        p = json.loads(content)
        self.posts.append(p)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(30)  # outlasts join_pass's 10 s, so a blocked pass stays blocked until the test sets it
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
T0 = (int(time.time() * 1000) // 60_000) * 60_000  # the fake clock starts near real time


def clock(ms):
    fake_time.FIXED_MS = ms


def now_ms():
    return int(fake_time.time() * 1000)


# ---------- fake /proc/stat ----------
PROC_DIR = tempfile.mkdtemp()
PROC_STAT = os.path.join(PROC_DIR, "stat")


def boot_at(ms):
    """Write a /proc/stat whose btime is ms (whole seconds); None removes the file."""
    if ms is None:
        if os.path.exists(PROC_STAT):
            os.remove(PROC_STAT)
        return
    with open(PROC_STAT, "w") as f:
        f.write(f"cpu  1 2 3 4\ncpu0 1 2 3 4\nintr 5\nctxt 6\nbtime {ms // 1000}\nprocesses 7\n")


# ---------- server.py pieces via AST ----------
tree = ast.parse(open(SERVER).read())
want_fns = {
    "_send_to_mesh", "_classify_mesh_answer", "_resend_outbox_row", "_start_resend_pass", "_run_resend_pass",
    "_push_payload", "_apply_mesh_lifecycle", "mesh_lifecycle",
    "mesh_is_online", "_set_mesh_offline", "_set_mesh_online", "_mesh_keepalive_loop", "on_mesh_online",
    "_classify_downtime", "current_outage_ms", "_read_git_head", "_check_code_update",
    "startup_event", "shutdown_event",
}
helper_fns = {"_now_ms", "_state_int", "_mark_alive", "_boot_time_ms", "_mesh_offline_state",
              "_record_downtime"}  # small helpers, taken if present (Task 13: the merge is shared with the freeze check)
skip_vars = {"REPO_ROOT"}


def _assign_names(n):
    if isinstance(n, ast.Assign):
        return {t.id for t in n.targets if isinstance(t, ast.Name)}
    if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
        return {n.target.id}
    return set()


want_vars = {"RESEND_MAX_AGE_HOURS", "_resend_pass_lock", "_mesh_up_epoch",
             "_resend_thread", "MESH_KEEPALIVE_SECONDS", "_keepalive_stop", "_keepalive_thread",
             "MESH_OFFLINE_AFTER_FAILURES", "_mesh_state_lock", "_alive_lock", "_PROC_STAT",
             "TAMPER_DOWNTIME_MARGIN_MS", "CODE_UPDATE_NOTICE_HOURS", "MESH_BACK_WITHOUT_UP_CHECKS",
             "_DOWNTIME_SEVERITY", "BACKLOG_DROP_AFTER_MS", "_MESH_STICKY_REASONS", "_MESH_ANNOUNCED_REASONS",
             "_pending_lock", "JOI_FROZEN_AFTER_MS", "MESH_PAUSE_AFTER_MS",  # Task 13
             "KEEPALIVE_JOIN_SECONDS"}  # final fix wave F5
fns = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in want_fns | helper_fns]
vars_ = [n for n in tree.body if (_assign_names(n) & want_vars) and not (_assign_names(n) & skip_vars)]
got_fns = {f.name for f in fns}
got_vars = set().union(*[_assign_names(n) for n in vars_]) if vars_ else set()
check("server.py has the mesh-link and downtime functions", want_fns <= got_fns, f"missing={sorted(want_fns - got_fns)}")
check("server.py has the module values", want_vars <= got_vars, f"missing={sorted(want_vars - got_vars)}")

app = FastAPI()
queue_calls = []
ns = {
    "json": json, "time": fake_time, "datetime": datetime, "ZoneInfo": ZoneInfo,
    "duration_label": store_mod.duration_label, "logging": logging, "httpx": httpx, "uuid": uuid,
    "threading": threading, "os": os, "Path": Path,
    "Optional": Optional, "Tuple": Tuple, "Dict": Dict, "Any": Any, "List": List, "Callable": Callable,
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
    "wind_orchestrator": SimpleNamespace(record_outbound=lambda cid: None),
    "scheduler": None,
    "app": app, "Request": Request, "JSONResponse": JSONResponse, "run_in_threadpool": run_in_threadpool,
    # startup/shutdown
    "message_queue": SimpleNamespace(start=lambda: queue_calls.append("start"), stop=lambda: queue_calls.append("stop")),
    "SCHEDULER_ENABLED": False, "HMAC_ENABLED": True, "SCHEDULER_INTERVAL": 60,
    "policy_manager": SimpleNamespace(is_privacy_mode=lambda: True),
    "_get_wind_config": lambda: SimpleNamespace(enabled=False, shadow_mode=False),
    "_init_fingerprints": lambda: None,
    "llm": SimpleNamespace(close=lambda: None),
    "config_push_client": None,
    # final fix wave F5: shutdown tells the store a clean stop began (recorded here)
    "db_shutdown_begun": lambda: shutdown_marks.append("db_shutdown_begun"),
    # final fix wave: the one DB-error policy (F5) and the label shared with the scheduler (F6)
    "handle_db_error": store_mod.handle_db_error,
    "db_wait_on_lock": store_mod.db_wait_on_lock,  # Task 15: the wait tier
    "delay_label": sched_mod.delay_label,
}
shutdown_marks = []
exec(compile(ast.Module(body=vars_ + fns, type_ignores=[]), SERVER, "exec"), ns)
if "_PROC_STAT" in ns:
    ns["_PROC_STAT"] = PROC_STAT
check("values: keep-alive 38 s, offline after 2 misses, back without up after 4 in-sync, tamper margin 60 s",
      (ns.get("MESH_KEEPALIVE_SECONDS"), ns.get("MESH_OFFLINE_AFTER_FAILURES"), ns.get("MESH_BACK_WITHOUT_UP_CHECKS"),
       ns.get("TAMPER_DOWNTIME_MARGIN_MS")) == (38, 2, 4, 60_000))
http = TestClient(app)

hook_calls = []  # (info, snapshot of the outbox states at call time)


def recording_hook(info):
    with db_lock:
        states = {r[0]: r[1] for r in conn.execute("SELECT message_id, state FROM outbox").fetchall()}
    hook_calls.append((dict(info), states))


ns["on_mesh_online"] = recording_hook  # the real one sends (Task 13, test_back_online.py); callers look it up by name
back_online_starts = []  # Task 13: the keep-alive's "I'm back" trigger (tested in test_back_online.py)
ns["_start_owner_back_online"] = lambda source: back_online_starts.append(source)
ns["_DB_ERRORS"] = sched_mod._DB_ERRORS  # Task 13 fix round 1: the keep-alive's owner trigger fails hard on these

DM = "+1234567890"
OWNER = DM
TEXTS = set()


def st(mid):
    r = mem.get_outbox(mid)
    return r["state"] if r else None


def mk(kind="reply", state="queued", epoch="E1", age_min=1, upd_min=None, mid=None):
    mid = mid or f"{kind}-{uuid.uuid4().hex[:8]}"
    text = f"txt-{uuid.uuid4().hex[:10]}"
    TEXTS.add(text)
    created = now_ms() - int(age_min * 60_000)
    updated = now_ms() - int((upd_min if upd_min is not None else age_min) * 60_000)
    mem.add_outbox({"message_id": mid, "kind": kind, "conversation_id": DM, "conv_type": "direct",
                    "recipient_id": "owner", "recipient_transport_id": DM, "reply_to": None, "text": text,
                    "meta": {"base_text": text}, "state": state, "mesh_epoch": epoch,
                    "created_at": created, "updated_at": updated})
    return mid


def resends_of(mid):
    with db_lock:
        ids = [r[0] for r in conn.execute("SELECT message_id FROM outbox").fetchall()]
    return [mem.get_outbox(i) for i in ids if (mem.get_outbox(i)["meta"] or {}).get("resend_of") == mid]


def state(key):
    return mem.get_state(key)


def join_pass():
    t = ns.get("_resend_thread")
    if t is not None:
        t.join(10)


def shutting_down(reason="stop", unsent=()):
    body = {"event": "shutting_down", "epoch": "E1", "unsent": list(unsent)}
    if reason is not None:
        body["reason"] = reason
    return http.post("/api/v1/mesh/lifecycle", json=body)


def up(epoch="E2", **extra):
    r = http.post("/api/v1/mesh/lifecycle", json={"event": "up", "epoch": epoch, "unsent": [], **extra})
    join_pass()
    return r


# keep-alive fakes (as in test_keepalive.py)
class FakeStop:
    """Fake Event: wait() returns False n times, then True; is_set() can be forced."""
    def __init__(self, n, set_during_wait=False):
        self.n, self.waits, self.force = n, [], set_during_wait

    def wait(self, t):
        self.waits.append(t)
        return len(self.waits) > self.n

    def is_set(self):
        return self.force or len(self.waits) > self.n


class FakePush:
    def __init__(self, results):
        self.results, self.pushes, self.checks = list(results), [], 0

    def check_mesh_sync(self):
        self.checks += 1
        r = self.results.pop(0) if self.results else (True, "in_sync")
        if callable(r):  # something happens while the ping is under way, then it answers
            r = r()
        if isinstance(r, Exception):
            raise r
        return r

    def push_config(self, force=False):
        self.pushes.append(force)
        return True, "x" * 20


UNREACHABLE = (False, "mesh_unreachable")
IN_SYNC = (True, "in_sync")


def keepalive(results, step_ms=38_000, before=None):
    """Run the real loop once per result; the fake clock moves 38 s before each ping.

    before: {n: fn} runs fn just before ping n (1-based), between two pings.
    """
    fc = FakePush(results)
    ns["config_push_client"] = fc

    class Stop(FakeStop):
        def wait(self, t):
            r = super().wait(t)
            if not r and fake_time.FIXED_MS is not None:
                fake_time.FIXED_MS += step_ms
            if not r and before and len(self.waits) in before:
                before[len(self.waits)]()
            return r
    stop = Stop(len(results))
    ns["_mesh_keepalive_loop"](stop)
    join_pass()
    return fc


def reset():
    with db_lock:
        for t in ("messages", "system_state", "wind_state", "pending_topics", "wind_decision_log", "outbox", "joi_alerts"):
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
    client.posts.clear()
    client.answer = queued()
    client.gate = None
    hook_calls.clear()
    cap.records.clear()
    fake_time.FIXED_MS = None
    ns["_last_send_times"].clear()  # the fake clock may have left future send times (cooldown wait)
    ns["_mesh_up_epoch"] = None
    ns["config_push_client"] = None
    boot_at(T0 - 30 * 86400_000)  # booted a month ago


def run(name, fn):
    reset()
    try:
        fn()
    except Exception as e:  # a missing implementation shows up here
        import traceback
        traceback.print_exc()
        check(name, False, f"{type(e).__name__}: {e}")


# ======================= mesh link =======================

def test_shutting_down_goes_offline_persisted():
    clock(T0)
    check("starts online", ns["mesh_is_online"]() is True)
    a = mk(state="queued", epoch="E1")
    r = shutting_down("stop", [a])
    check("shutting_down: 200, listed row dropped", r.status_code == 200 and st(a) == "dropped")
    check("shutting_down -> offline", ns["mesh_is_online"]() is False)
    check("persisted: since = now, reason stopped",
          state("mesh_offline_since") == str(T0) and state("mesh_offline_reason") == "stopped",
          f"{state('mesh_offline_since')} {state('mesh_offline_reason')}")
    clock(T0 + 60_000)
    shutting_down("stop")
    check("a second shutting_down keeps the earliest since", state("mesh_offline_since") == str(T0))
    check("no resend pass and no hook on shutting_down", not client.posts and not hook_calls)
    ns["_set_mesh_offline"]("unreachable")
    check("a lost keep-alive never replaces mesh's own reason",
          state("mesh_offline_reason") == "stopped" and state("mesh_offline_since") == str(T0))


def test_keepalive_success_during_stop_stays_offline():
    clock(T0)
    d = mk(state="dropped", epoch="E1")
    shutting_down("stop")
    fc = keepalive([IN_SYNC, IN_SYNC, (False, "mesh_empty")])
    check("Review Focus 7: keep-alive answers during mesh's stop do not bring it back",
          ns["mesh_is_online"]() is False and state("mesh_offline_reason") == "stopped", f"checks={fc.checks}")
    check("no resend pass, no hook", st(d) == "dropped" and not client.posts and not hook_calls)
    check("_set_mesh_online('keepalive') refuses while stopped", ns["_set_mesh_online"]("keepalive") is None
          and ns["mesh_is_online"]() is False)
    shutting_down("signal_unlinked")
    keepalive([IN_SYNC])
    check("same after signal_unlinked", ns["mesh_is_online"]() is False
          and state("mesh_offline_reason") == "signal_unlinked" and state("mesh_offline_since") == str(T0))


def test_up_goes_online_with_duration():
    clock(T0)
    shutting_down("stop")
    clock(T0 + 10 * 60_000)
    r = up()
    check("up: 200, online", r.status_code == 200 and ns["mesh_is_online"]() is True)
    check("state cleared", not state("mesh_offline_since") and not state("mesh_offline_reason"))
    rec = [x for x in cap.records if getattr(x, "action", None) == "mesh_online"]
    check("online logged with the duration and the source",
          len(rec) == 1 and rec[0].offline_ms == 600_000 and rec[0].source == "up", str([vars(x).get("offline_ms") for x in rec]))
    check("hook: offline_since and online_at", len(hook_calls) == 1
          and hook_calls[0][0]["offline_since"] == T0 and hook_calls[0][0]["online_at"] == T0 + 600_000)
    check("_set_mesh_online on an online mesh returns None", ns["_set_mesh_online"]("up") is None)
    ns["_set_mesh_offline"]("unreachable")
    clock(T0 + 11 * 60_000)
    check("_set_mesh_online returns the offline duration in ms", ns["_set_mesh_online"]("up") == 60_000)


def test_two_keepalive_failures_offline():
    clock(T0)
    keepalive([UNREACHABLE])
    check("one missed keep-alive: still online", ns["mesh_is_online"]() is True)
    keepalive([UNREACHABLE, IN_SYNC, UNREACHABLE])
    check("a success between failures resets the count", ns["mesh_is_online"]() is True)
    clock(T0)
    keepalive([UNREACHABLE, RuntimeError("boom")])
    check("two in a row (an exception counts) -> offline unreachable",
          ns["mesh_is_online"]() is False and state("mesh_offline_reason") == "unreachable")
    check("since = the second failure (~76 s after the first ping)",
          state("mesh_offline_since") == str(T0 + 2 * 38_000), state("mesh_offline_since"))
    keepalive([UNREACHABLE, UNREACHABLE])
    check("more failures keep the since", state("mesh_offline_since") == str(T0 + 2 * 38_000))
    check("offline logged once at WARNING", actions(logging.WARNING).count("mesh_offline") == 1,
          str(actions(logging.WARNING)))
    shutting_down("stop")
    check("mesh's shutting_down during an unreachable outage: reason stopped, since kept",
          state("mesh_offline_reason") == "stopped" and state("mesh_offline_since") == str(T0 + 2 * 38_000))
    reset()
    fc = keepalive([(False, "mesh_empty"), (False, "mesh_empty")])
    check("mesh reachable but keyless is not a failure (config pushed)",
          ns["mesh_is_online"]() is True and fc.pushes == [True, True])


def test_keepalive_recovery_online_and_resend_pass():
    clock(T0)
    keepalive([UNREACHABLE, UNREACHABLE])
    since = int(state("mesh_offline_since"))
    d = mk(kind="reply", state="dropped", epoch="E1", age_min=5)
    q = mk(kind="reply", state="queued", epoch="E1", age_min=2)
    s = mk(kind="reply", state="stalled", epoch=None, age_min=2)
    check("no epoch known (Joi restarted, no up yet)", ns["_mesh_up_epoch"] is None)
    clock(since + 120_000)
    keepalive([IN_SYNC])
    check("keep-alive success after unreachable -> online", ns["mesh_is_online"]() is True)
    new = resends_of(d)
    check("dropped row resent", st(d) == "resent" and len(new) == 1 and new[0]["state"] == "queued")
    check("queued/stalled rows untouched even with no known epoch",
          st(q) == "queued" and st(s) == "stalled" and not resends_of(q) and not resends_of(s))
    check("one post only (the resend)", len(client.posts) == 1)
    check("the up epoch stays unknown", ns["_mesh_up_epoch"] is None)
    check("hook after keep-alive recovery: missed {}, joi_quiet_since None",
          len(hook_calls) == 1 and hook_calls[0][0]["missed"] == {} and hook_calls[0][0]["joi_quiet_since"] is None
          and hook_calls[0][0]["offline_since"] == since, str(hook_calls))
    keepalive([IN_SYNC, IN_SYNC])
    check("further successes: no new pass, no new hook", len(hook_calls) == 1 and len(client.posts) == 1)
    # an up keeps passing its epoch: queued/stalled of another epoch are resolved then
    up("E2")
    check("up still resolves queued/stalled of another epoch", st(q) == "resent" and st(s) == "resent")
    check("up while online: hook called with offline_since None", len(hook_calls) == 2
          and hook_calls[1][0]["offline_since"] is None)


def test_restart_while_offline_keeps_since():
    clock(T0)
    keepalive([UNREACHABLE, UNREACHABLE])
    since = state("mesh_offline_since")
    # Joi restarts: a fresh namespace (all in-memory values gone), the same DB
    global ns
    old_ns = ns
    ns = dict(old_ns)
    exec(compile(ast.Module(body=vars_ + fns, type_ignores=[]), SERVER, "exec"), ns)
    ns["_PROC_STAT"] = PROC_STAT
    ns["on_mesh_online"] = recording_hook
    try:
        clock(T0 + 3600_000)
        check("restart: still offline", ns["mesh_is_online"]() is False)
        keepalive([UNREACHABLE, UNREACHABLE])
        check("Review Focus 8: failures after the restart keep the first since", state("mesh_offline_since") == since)
        check("current_outage_ms spans the restart", ns["current_outage_ms"]() == T0 + 3600_000 + 2 * 38_000 - int(since))
        clock(T0 + 2 * 3600_000)
        keepalive([IN_SYNC])
        check("unreachable: the first keep-alive success decides (online)", ns["mesh_is_online"]() is True)
        check("hook names the real span", hook_calls and hook_calls[-1][0]["offline_since"] == int(since))
        # same with mesh's own stop: the restart waits for up
        clock(T0)
        shutting_down_direct = ns["_apply_mesh_lifecycle"]({"event": "shutting_down", "epoch": "E1", "unsent": [], "reason": "stop"})
        since2 = state("mesh_offline_since")
        ns2 = dict(ns)
        exec(compile(ast.Module(body=vars_ + fns, type_ignores=[]), SERVER, "exec"), ns2)
        ns2["_PROC_STAT"] = PROC_STAT
        ns2["on_mesh_online"] = recording_hook
        ns2["config_push_client"] = FakePush([IN_SYNC])
        ns2["_mesh_keepalive_loop"](FakeStop(1))
        check("stopped: a keep-alive success after the restart does not decide",
              shutting_down_direct[0] == 200 and ns2["mesh_is_online"]() is False and state("mesh_offline_since") == since2)
        clock(T0 + 5 * 60_000)
        ns2["_apply_mesh_lifecycle"]({"event": "up", "epoch": "E3"})
        t = ns2.get("_resend_thread")
        if t is not None:
            t.join(10)
        check("then up ends it with the full span", ns2["mesh_is_online"]() is True
              and hook_calls[-1][0]["offline_since"] == T0 and hook_calls[-1][0]["online_at"] == T0 + 300_000)
    finally:
        ns = old_ns


def test_signal_unlinked_logs_error():
    clock(T0)
    shutting_down("signal_unlinked")
    errs = [r for r in cap.records if r.levelno == logging.ERROR]
    check("signal_unlinked -> offline with that reason",
          ns["mesh_is_online"]() is False and state("mesh_offline_reason") == "signal_unlinked")
    check("signal_unlinked logs ERROR", len(errs) == 1, str([r.getMessage() for r in errs]))
    reset()
    clock(T0)
    shutting_down("stop")
    check("stop -> stopped, no ERROR", state("mesh_offline_reason") == "stopped"
          and not [r for r in cap.records if r.levelno >= logging.ERROR])
    reset()
    shutting_down(None)
    check("no reason (older mesh) -> stopped", state("mesh_offline_reason") == "stopped")


def test_online_hook_called_after_resend_pass():
    clock(T0)
    shutting_down("stop")
    d = mk(kind="reply", state="dropped", epoch="E1", age_min=3)
    client.gate = threading.Event()
    client.entered.clear()
    clock(T0 + 20 * 60_000)
    t0 = time.monotonic()
    r = http.post("/api/v1/mesh/lifecycle", json={"event": "up", "epoch": "E2", "unsent": [],
                                                   "missed": {DM: 3, "grp": 0, "bad": "x"}, "joi_quiet_since": T0 - 5000})
    elapsed = time.monotonic() - t0
    client.entered.wait(5)
    check("up answers at once while the resend post is blocked", r.status_code == 200 and elapsed < 1.0, f"{elapsed:.2f}s")
    check("hook not called while the resend pass runs", not hook_calls)
    check("mesh counts as online already", ns["mesh_is_online"]() is True)
    client.gate.set()
    join_pass()
    new = resends_of(d)
    check("hook called once, after the pass finished (resend already queued)",
          len(hook_calls) == 1 and new and hook_calls[0][1].get(new[0]["message_id"]) == "queued"
          and hook_calls[0][1].get(d) == "resent", str(hook_calls))
    info = hook_calls[0][0] if hook_calls else {}
    check("hook info: offline_since, online_at, missed, joi_quiet_since",
          info.get("offline_since") == T0 and info.get("online_at") == T0 + 20 * 60_000
          and info.get("missed") == {DM: 3} and info.get("joi_quiet_since") == T0 - 5000, str(info))
    check("hook info: the four fields, the up's epoch (Task 13) and resend_ok (True: the pass completed)",
          set(info) == {"offline_since", "online_at", "missed", "joi_quiet_since", "epoch", "resend_ok"}
          and info.get("epoch") == "E2"
          and info.get("resend_ok") is True)
    reset()
    up("E5")
    check("up without missed/joi_quiet_since: defaults {} and None",
          hook_calls and hook_calls[0][0]["missed"] == {} and hook_calls[0][0]["joi_quiet_since"] is None
          and hook_calls[0][0]["offline_since"] is None)
    # a failing hook is logged and harms nothing
    reset()
    ns["on_mesh_online"] = lambda info: 1 / 0
    try:
        r = up("E6")
        errs = [x for x in cap.records if x.levelno >= logging.ERROR]
        check("hook failure: up still 200, error logged", r.status_code == 200 and errs, str([x.getMessage() for x in errs]))
    finally:
        ns["on_mesh_online"] = recording_hook
    # Task 13: the real on_mesh_online sends the owner's "I'm back" and the notices (test_back_online.py)
    real = [n for n in fns if n.name == "on_mesh_online"][0]
    called = {x.func.id for x in ast.walk(real) if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)}
    check("real on_mesh_online: owner message and notices (Task 13; the notice loop is _send_offline_notices, Task 16)",
          {"_send_owner_back_online", "_missed_to_notify", "_send_offline_notices"} <= called, str(sorted(called)))


# ======================= why Joi was down =======================

def test_classify_downtime_each_reason():
    classify = ns["_classify_downtime"]
    last = T0 - 2 * 3600_000
    now = T0

    def setup(clean=None, boot=T0 - 30 * 86400_000, tamper_at=None):
        reset()
        mem.set_state("joi_last_alive_at", str(last))
        if clean is not None:
            mem.set_state("joi_clean_stop_at", str(clean))
        boot_at(boot)
        if tamper_at is not None:
            with db_lock:
                conn.execute("INSERT INTO joi_alerts (kind, detail, created_at, delivered_at) VALUES ('tamper', 'x', ?, ?)",
                             (tamper_at, tamper_at + 1000))
                conn.commit()

    reset()
    check("first start ever (no last-alive): None", classify(now) is None and not state("pending_back_online"))
    setup(clean=last + 2000)
    r = classify(now)
    check("clean: clean-stop mark at/after last-alive",
          r == {"since": last, "until": now, "reason": "clean", "updated": False}, str(r))
    check("stored as pending_back_online", json.loads(state("pending_back_online")) == r)
    setup(clean=last)
    check("clean-stop equal to last-alive counts as clean", classify(now)["reason"] == "clean")
    setup(clean=last + 2000, boot=last + 60_000)
    check("reboot: boot time after last-alive (beats clean)", classify(now)["reason"] == "reboot")
    setup(clean=None)
    check("crash: no mark, no reboot", classify(now)["reason"] == "crash")
    setup(clean=last - 3600_000)
    check("crash: an old clean-stop mark does not count", classify(now)["reason"] == "crash")
    setup(clean=last + 2000, boot=last + 60_000, tamper_at=last - 30_000)
    check("tamper: alert within 60 s before last-alive (delivered or not; beats reboot)",
          classify(now)["reason"] == "tamper")
    setup(clean=None, tamper_at=last + 10_000)
    check("tamper: alert after last-alive", classify(now)["reason"] == "tamper")
    setup(clean=None, tamper_at=last - 61_000)
    check("an older tamper alert does not count", classify(now)["reason"] == "crash")
    setup(clean=None, boot=None)
    cap.records.clear()
    check("/proc/stat unreadable: reboot skipped, not guessed", classify(now)["reason"] == "crash")
    check("unknown boot time logged", any(getattr(x, "action", None) == "joi_downtime" and x.boot_time_known is False
                                          for x in cap.records))
    setup(clean=None, boot=last + 60_000)
    check("updated flag passes through", classify(now, updated=True) == {"since": last, "until": now, "reason": "reboot", "updated": True})
    # _check_code_update says whether the code changed
    repo = Path(tempfile.mkdtemp()) / "r"
    (repo / ".git/refs/heads").mkdir(parents=True)
    (repo / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".git/refs/heads/main").write_text("a" * 40 + "\n")
    ns["REPO_ROOT"] = repo
    reset()
    first = ns["_check_code_update"]()
    same = ns["_check_code_update"]()
    (repo / ".git/refs/heads/main").write_text("b" * 40 + "\n")
    changed = ns["_check_code_update"]()
    ns["REPO_ROOT"] = repo.parent / "missing"
    missing = ns["_check_code_update"]()
    check("_check_code_update: first start False, same False, changed True, no repo False",
          (first, same, changed, missing) == (False, False, True, False), str((first, same, changed, missing)))


def test_classify_timing_in_startup_and_clean_stop():
    """startup classifies before the keep-alive writes, then writes last-alive = now; shutdown marks clean."""
    last = T0 - 3600_000
    mem.set_state("joi_last_alive_at", str(last))
    clock(T0)
    repo = Path(tempfile.mkdtemp()) / "r"
    (repo / ".git/refs/heads").mkdir(parents=True)
    (repo / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".git/refs/heads/main").write_text("c" * 40 + "\n")
    ns["REPO_ROOT"] = repo
    mem.set_state("code_commit", "d" * 40)
    ns["config_push_client"] = FakePush([])
    ns["_keepalive_stop"].clear()
    try:
        ns["startup_event"]()
        p = json.loads(state("pending_back_online") or "{}")
        check("startup: classified from the old last-alive (crash), code update seen",
              p == {"since": last, "until": T0, "reason": "crash", "updated": True}, str(p))
        check("startup: last-alive = now right after classifying", state("joi_last_alive_at") == str(T0))
        t = ns["_keepalive_thread"]
        check("keep-alive thread started", t is not None and t.is_alive())
    finally:
        clock(T0 + 5000)
        ns["shutdown_event"]()
    t = ns["_keepalive_thread"]
    if t is not None:
        t.join(5)
    check("shutdown: clean-stop mark written (before the store closes)",
          state("joi_clean_stop_at") == str(T0 + 5000) and Mem.closed >= 1)
    check("keep-alive thread stopped", t is None or not t.is_alive())
    clock(T0 + 60_000)
    pending = state("pending_back_online")
    merged = ns["_classify_downtime"](now_ms())
    check("next start, first gap not handled: merged, crash beats this start's clean",
          merged["reason"] == "crash" and merged["since"] == last)
    mem.set_state("pending_back_online", "")  # as if the first gap had been handled
    check("next start, first gap handled: clean", ns["_classify_downtime"](now_ms())["reason"] == "clean")
    # no config push client (HMAC off): nothing written, nothing to classify
    reset()
    ns["config_push_client"] = None
    ns["REPO_ROOT"] = repo
    clock(T0)
    ns["startup_event"]()
    ns["shutdown_event"]()
    check("HMAC off: last-alive never written, classify returns None",
          not state("joi_last_alive_at") and ns["_classify_downtime"](now_ms()) is None)
    # AST: in startup_event the classification comes before the keep-alive thread starts
    se = [n for n in fns if n.name == "startup_event"][0]
    lines = {}
    for node in ast.walk(se):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            lines.setdefault(name, node.lineno)
    check("startup_event: _classify_downtime before the keep-alive thread starts",
          lines.get("_classify_downtime", 10**9) < lines.get("Thread", -1), str(lines))
    sd = [n for n in fns if n.name == "shutdown_event"][0]
    src = ast.get_source_segment(open(SERVER).read(), sd)
    check("shutdown_event writes joi_clean_stop_at", "joi_clean_stop_at" in src)


def test_shutdown_marks_clean_first_and_joins_keepalive():
    """F8: the clean-stop mark is shutdown's first write, before anything slow (a stop that systemd
    cuts short still counts as clean). F5: the keep-alive iteration under way finishes before the
    store closes, so it cannot hit a closed store."""
    order = []
    clock(T0)
    mem.set_state("joi_last_alive_at", str(T0))
    gate, entered = threading.Event(), threading.Event()

    class SlowPing(FakePush):
        def check_mesh_sync(self):
            entered.set()
            gate.wait(5)
            order.append("ping_done")
            return IN_SYNC
    saved = {k: ns[k] for k in ("MESH_KEEPALIVE_SECONDS", "message_queue", "scheduler", "config_push_client")}
    ns["config_push_client"] = SlowPing([])
    ns["MESH_KEEPALIVE_SECONDS"] = 0.01
    ns["message_queue"] = SimpleNamespace(start=lambda: None,
                                          stop=lambda: order.append(("queue_stop", state("joi_clean_stop_at"))))
    ns["scheduler"] = SimpleNamespace(stop=lambda: order.append(("scheduler_stop", state("joi_clean_stop_at"))))
    real_close = Mem.close

    def close(self):
        t = ns["_keepalive_thread"]
        order.append(("close", t is not None and t.is_alive()))
        real_close(self)
    Mem.close = close
    shutdown_marks.clear()
    ns["_keepalive_stop"].clear()
    try:
        ns["startup_event"]()
        check("setup: the keep-alive is in the middle of a ping", entered.wait(5))
        threading.Timer(0.3, gate.set).start()
        clock(T0 + 7_000)
        ns["shutdown_event"]()
    finally:
        gate.set()
        Mem.close = real_close
        ns.update(saved)
    mark = str(T0 + 7_000)
    check("F8: the clean-stop mark is written before the scheduler and the queue stop",
          ("scheduler_stop", mark) in order and ("queue_stop", mark) in order, str(order))
    check("F5: shutdown tells the store first (closed connections after it are not fatal)",
          shutdown_marks == ["db_shutdown_begun"], str(shutdown_marks))
    closes = [o for o in order if isinstance(o, tuple) and o[0] == "close"]
    check("F5: the keep-alive iteration under way ends before the store closes",
          "ping_done" in order and closes and order.index("ping_done") < order.index(closes[0]) and closes[0][1] is False,
          str(order))
    check("F5: keep-alive join bounded (10 s)", ns.get("KEEPALIVE_JOIN_SECONDS") == 10)


def test_uvicorn_graceful_timeout_below_stop_timeout():
    """F8: uvicorn gives an in-flight request at most GRACEFUL_SHUTDOWN_SECONDS, then runs shutdown;
    that plus shutdown's own bounded waits stays under systemd's stop timeout (TimeoutStopSec, 90 s
    when the unit does not set it), so a routine restart under load is a clean stop, not a crash."""
    src = open(SERVER).read()
    t = ast.parse(src)
    consts = {}
    for n in t.body:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) \
                and isinstance(n.value, ast.Constant):
            consts[n.targets[0].id] = n.value.value
    main = [n for n in t.body if isinstance(n, ast.FunctionDef) and n.name == "main"][0]
    runs = [n for n in ast.walk(main) if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "run"
            and getattr(n.func.value, "id", None) == "uvicorn"]
    kw = {k.arg: k.value for k in runs[0].keywords} if runs else {}
    v = kw.get("timeout_graceful_shutdown")
    graceful = v.value if isinstance(v, ast.Constant) else consts.get(getattr(v, "id", None))
    unit = open(str(REPO / "execution/joi/systemd/joi-api.service")).read()
    m = re.search(r"^TimeoutStopSec=(\d+)", unit, re.M)
    stop_timeout = int(m.group(1)) if m else 90
    join = consts.get("KEEPALIVE_JOIN_SECONDS", 0)
    budget = (graceful or 0) + join + 5 + 5  # + scheduler.stop and message_queue.stop joins (5 s each)
    check("F8/T15: uvicorn.run has timeout_graceful_shutdown = 45", graceful == 45, str(graceful))
    check("F8: graceful + keep-alive join + scheduler/queue joins stay under TimeoutStopSec",
          graceful is not None and budget < stop_timeout, f"budget={budget} stop={stop_timeout}")


def test_last_alive_written_by_keepalive():
    clock(T0)
    keepalive([IN_SYNC, UNREACHABLE, IN_SYNC])
    check("keep-alive writes last-alive every ping (also when mesh is unreachable)",
          state("joi_last_alive_at") == str(T0 + 3 * 38_000), state("joi_last_alive_at"))
    clock(T0 + 3600_000)
    ns["config_push_client"] = FakePush([IN_SYNC])
    ns["_mesh_keepalive_loop"](FakeStop(1, set_during_wait=True))
    check("stop set meanwhile (shutdown began): no last-alive write after it",
          state("joi_last_alive_at") == str(T0 + 3 * 38_000))
    loop = [n for n in fns if n.name == "_mesh_keepalive_loop"][0]
    names = {x.id for x in ast.walk(loop) if isinstance(x, ast.Name)}
    check("keep-alive loop has no scheduler dependency", not any("sched" in n.lower() for n in names), str(names))


def test_current_outage_ms():
    clock(T0)
    check("online, nothing pending: 0", ns["current_outage_ms"]() == 0)
    ns["_set_mesh_offline"]("unreachable")
    clock(T0 + 5 * 60_000)
    check("offline: now - since", ns["current_outage_ms"]() == 300_000)
    mem.set_state("pending_back_online", json.dumps({"since": T0 - 2 * 3600_000, "until": T0 - 3600_000,
                                                     "reason": "crash", "updated": False}))
    check("longest gap: Joi's own 1 h beats mesh's 5 min", ns["current_outage_ms"]() == 3600_000)
    clock(T0 + 3 * 3600_000)
    check("longest gap: mesh's 3 h beats Joi's 1 h", ns["current_outage_ms"]() == 3 * 3600_000)
    ns["_set_mesh_online"]("up")
    check("mesh online: Joi's pending gap remains", ns["current_outage_ms"]() == 3600_000)
    mem.set_state("pending_back_online", "")
    check("pending handled (cleared): 0", ns["current_outage_ms"]() == 0)


# Task 14: Joi's config push tells mesh how long the outage was (next to the config, never hashed)
import hashlib  # noqa: E402
import hmac as _hmac_lib  # noqa: E402
import secrets  # noqa: E402
from api.policy_manager import PolicyManager  # noqa: E402

_push_cls = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ConfigPushClient"]
ns.update({"secrets": secrets, "hashlib": hashlib, "_hmac_lib": _hmac_lib, "PolicyManager": PolicyManager})
exec(compile(ast.Module(body=_push_cls, type_ignores=[]), SERVER, "exec"), ns)


class PushMesh:
    """Mesh's /config/sync stand-in: records each body, answers with the hash it is told."""
    def __init__(self, answer_hash):
        self.bodies, self.answer_hash = [], answer_hash

    def post(self, url, content=None, headers=None):
        self.bodies.append(json.loads(content))
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"status": "ok", "data": {"config_hash": self.answer_hash}})


def test_joi_push_carries_outage_ms():
    check("BACKLOG_DROP_AFTER_MS is 15 min", ns.get("BACKLOG_DROP_AFTER_MS") == 15 * 60 * 1000, ns.get("BACKLOG_DROP_AFTER_MS"))
    tmp = tempfile.mkdtemp()
    policy = PolicyManager(os.path.join(tmp, "mesh-policy.json"))
    hash0 = policy.get_config_hash()
    mesh = PushMesh(hash0)
    saved = ns["_get_mesh_client"]
    ns["_get_mesh_client"] = lambda: mesh
    try:
        c = ns["ConfigPushClient"]("http://mesh", policy)
        clock(T0)
        ns["_set_mesh_offline"]("stopped")
        clock(T0 + 20 * 60_000)
        ok, h = c.push_config(force=True)
        body = mesh.bodies[-1] if mesh.bodies else {}
        check("test_joi_push_carries_outage_ms: outage_ms = current_outage_ms(), threshold 15 min",
              ok and body.get("outage_ms") == 20 * 60_000 == ns["current_outage_ms"]()
              and body.get("backlog_drop_after_ms") == 15 * 60 * 1000,
              (body.get("outage_ms"), body.get("backlog_drop_after_ms")))
        extras = {"outage_ms", "backlog_drop_after_ms", "bootstrap_hmac_key", "bootstrap_challenge", "timestamp_ms"}
        check("push: the config itself is the policy config (fields only next to it)",
              {k: v for k, v in body.items() if k not in extras} == policy.get_config(), sorted(body))
        check("push: Joi's own hash does not change with the outage", policy.get_config_hash() == hash0 and h == hash0)
        clock(T0 + 45 * 60_000)  # the outage grew; the config did not
        ok2, _ = c.push_config()
        check("push: a growing outage never makes a push (unchanged hash skips it)", ok2 and len(mesh.bodies) == 1,
              len(mesh.bodies))
        ns["_set_mesh_online"]("up")
        c.push_config(force=True)
        check("push: online, nothing pending -> outage_ms 0", mesh.bodies[-1].get("outage_ms") == 0,
              mesh.bodies[-1].get("outage_ms"))
        mem.set_state("pending_back_online", json.dumps({"since": T0, "until": T0 + 7_200_000, "reason": "crash",
                                                         "updated": False}))
        c.push_config(force=True)
        check("push: Joi's own downtime counts (2 h)", mesh.bodies[-1].get("outage_ms") == 7_200_000,
              mesh.bodies[-1].get("outage_ms"))
    finally:
        ns["_get_mesh_client"] = saved


def test_joi_clock_skew_reason_logged():
    """Fix round 1: mesh stopped for a wrong clock -> offline with reason clock_skew, ERROR line;
    signal_unlinked still wins; a later stop or unreachable keeps clock_skew until online."""
    clock(T0)
    r = shutting_down("clock_skew")
    errors = [x for x in cap.records if getattr(x, "action", None) == "mesh_clock_skew"]
    check("test_joi_clock_skew_reason_logged: offline, reason clock_skew persisted",
          r.status_code == 200 and ns["mesh_is_online"]() is False and state("mesh_offline_reason") == "clock_skew",
          state("mesh_offline_reason"))
    check("clock_skew: one ERROR line", len(errors) == 1 and errors[0].levelno == logging.ERROR, len(errors))
    shutting_down("stop")
    ns["_set_mesh_offline"]("unreachable")
    check("clock_skew: a later stop or unreachable keeps clock_skew", state("mesh_offline_reason") == "clock_skew",
          state("mesh_offline_reason"))
    shutting_down("signal_unlinked")
    shutting_down("clock_skew")
    check("signal_unlinked wins over clock_skew (either order)", state("mesh_offline_reason") == "signal_unlinked",
          state("mesh_offline_reason"))
    up()
    check("up: online again", ns["mesh_is_online"]() is True)
    shutting_down("signal_cli_failed")
    check("other reasons (signal_cli_failed) -> stopped", state("mesh_offline_reason") == "stopped",
          state("mesh_offline_reason"))
    up()
    # a clock_skew stop whose up was lost: 4 in-sync keep-alives bring mesh back, like stopped
    shutting_down("clock_skew")
    keepalive([IN_SYNC] * 4)
    check("clock_skew outage ends after 4 in-sync keep-alives (up lost)", ns["mesh_is_online"]() is True)


# ======================= scheduler gates =======================

CID = DM
cfg = WindConfig(enabled=True, shadow_mode=False, allowlist=[CID])
orch = WindOrchestrator(db_connection_factory=lambda: locked_conn, config=cfg, memory=mem)
wind_internal = []  # Wind's internal tick work (topic mining) that must keep running offline
for _stub in ("_generate_ghost_probes", "_generate_undertaker_pokes", "_generate_spontaneous_topics"):
    setattr(orch, _stub, (lambda n: (lambda *a, **k: wind_internal.append(n)))(_stub))
_real_timeouts = orch.check_timeout_topics


def _recording_timeouts(*a, **k):
    wind_internal.append("check_timeout_topics")
    return _real_timeouts(*a, **k)


orch.check_timeout_topics = _recording_timeouts


def _impulse(cid, now, tz=None):
    return ImpulseResult(eligible=True, gate_result=GateResult(passed=True), score=0.81, threshold=0.62,
                         above_threshold=True, factors={"silence": 0.3}, threshold_offset=0.05,
                         accumulated_impulse=0.0, trigger_accumulated_impulse=1.25)


orch.impulse_engine.calculate_impulse = _impulse
generated = []


def fake_proactive(topic_title, topic_content, conversation_id, topic_type, emotional_context=None):
    text = f"wind-text-{uuid.uuid4().hex[:10]}"
    TEXTS.add(text)
    generated.append(("wind", topic_type))
    return text


def fake_reminder(title, conversation_id, is_recurring, snooze_count):
    text = f"rem-text-{uuid.uuid4().hex[:10]}"
    TEXTS.add(text)
    generated.append(("reminder", title))
    return text


def fake_alert(cid, batch):
    text = f"alert-text-{uuid.uuid4().hex[:10]}"
    TEXTS.add(text)
    generated.append(("alert", [a["kind"] for a in batch]))
    return text


class Reminders:
    def __init__(self):
        self.due, self.fired, self.calls = [], [], 0

    def get_due(self):
        self.calls += 1
        return list(self.due)

    def mark_fired(self, rid):
        self.fired.append(rid)
        self.due = [r for r in self.due if r.id != rid]

    def reschedule(self, rid, new_due):
        pass


class Notes:
    def __init__(self):
        self.due, self.cleared, self.calls = [], [], 0

    def get_due_reminders(self):
        self.calls += 1
        return list(self.due)

    def clear_remind_at(self, nid):
        self.cleared.append(nid)
        self.due = [n for n in self.due if n.id != nid]


def make_sched():
    s = Scheduler(interval_seconds=60, startup_delay=0)
    s.set_dependencies(
        memory=mem, nonce_store=None, config_push_client=None, hmac_rotator=None, membership_cache=None,
        wind_orchestrator=orch, policy_manager=SimpleNamespace(get_owner_id=lambda: OWNER, is_privacy_mode=lambda: True),
        consolidator=None, check_fingerprints=lambda: [], get_wind_config=lambda: cfg,
        generate_proactive_message=fake_proactive, generate_reminder_message=fake_reminder,
        send_to_mesh=ns["_send_to_mesh"], run_auto_ingestion=lambda: None, cleanup_send_caches=lambda: None,
        InboundConversation=lambda type, id: SimpleNamespace(type=type, id=id),
        reminder_manager=Reminders(), note_manager=Notes(), message_queue=None, translate_outbound=None,
        generate_alert_message=fake_alert, is_mesh_online=lambda: ns["mesh_is_online"](),
    )
    return s


def go_offline():
    ns["_set_mesh_offline"]("stopped")


def go_online():
    ns["_set_mesh_online"]("up")
    join_pass()


def add_topic(title="the garden"):
    with db_lock:
        cur = conn.execute(
            "INSERT INTO pending_topics (conversation_id, topic_type, title, content, priority, status, created_at)"
            " VALUES (?, 'followup', ?, ?, 60, 'pending', ?)",
            (CID, title, f"about {title}", datetime.now(timezone.utc).isoformat()))
        conn.commit()
    return cur.lastrowid


def decisions(reason=None):
    with db_lock:
        rows = [dict(r) for r in conn.execute("SELECT * FROM wind_decision_log ORDER BY id").fetchall()]
    return [r for r in rows if reason is None or r["skip_reason"] == reason]


def test_wiring_in_startup():
    se = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "startup_event"][0]
    kws = {k.arg: k.value for node in ast.walk(se) if isinstance(node, ast.Call)
           and getattr(node.func, "attr", None) == "set_dependencies" for k in node.keywords}
    v = kws.get("is_mesh_online")
    check("startup_event wires is_mesh_online=mesh_is_online (like send_to_mesh)",
          isinstance(v, ast.Name) and v.id == "mesh_is_online" and isinstance(kws.get("send_to_mesh"), ast.Name))
    s = Scheduler(interval_seconds=60, startup_delay=0)
    check("a Scheduler without the dependency counts mesh as online (older callers)", s._is_mesh_online is None)


def test_offline_wind_skips_mesh_offline_no_generation():
    orch.state_manager.update_state(CID, accumulated_impulse=0.4)
    tid = add_topic()
    stale = add_topic("an old idea")
    with db_lock:
        conn.execute("UPDATE pending_topics SET expires_at = ? WHERE id = ?",
                     ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), stale))
        conn.commit()
    s = make_sched()
    go_offline()
    generated.clear()
    wind_internal.clear()
    s._check_wind_impulse()
    check("offline: no generation, no post", not generated and not client.posts)
    check("offline: Wind's internal work runs (mining, timeouts)",
          {"_generate_ghost_probes", "_generate_undertaker_pokes", "_generate_spontaneous_topics",
           "check_timeout_topics"} <= set(wind_internal), str(wind_internal))
    with db_lock:
        st_stale = conn.execute("SELECT status FROM pending_topics WHERE id = ?", (stale,)).fetchone()[0]
    check("offline: topic expiry runs", st_stale == "expired", st_stale)
    d = decisions("mesh_offline")
    check("offline: skip logged with reason mesh_offline (like in_flight)",
          len(d) == 1 and d[0]["decision"] == "skip" and d[0]["conversation_id"] == CID and not decisions("in_flight"),
          str([(x["decision"], x["skip_reason"]) for x in decisions()]))
    with db_lock:
        t = dict(conn.execute("SELECT * FROM pending_topics WHERE id = ?", (tid,)).fetchone())
    check("offline: topic untouched, impulse kept", t["status"] == "pending"
          and abs(orch.state_manager.get_state(CID).accumulated_impulse - 0.4) < 1e-9)
    go_online()
    s._check_wind_impulse()
    check("online again: Wind generates and sends", generated == [("wind", "followup")] and len(client.posts) == 1,
          str(generated))


def test_classify_merges_unhandled_gap():
    """Two classified starts before the first gap was handled: one merged record."""
    classify = ns["_classify_downtime"]
    L1, N1 = T0 - 3 * 3600_000, T0 - 2 * 3600_000
    mem.set_state("joi_last_alive_at", str(L1))
    first = classify(N1, updated=True)
    check("first start: crash, updated", first == {"since": L1, "until": N1, "reason": "crash", "updated": True}, str(first))
    # Joi ran 40 s, stopped cleanly, started again before the first gap was handled
    mem.set_state("joi_last_alive_at", str(N1 + 30_000))
    mem.set_state("joi_clean_stop_at", str(N1 + 40_000))
    second = classify(T0, updated=False)
    check("second start: one record, earliest since, until now, crash beats clean, updated kept",
          second == {"since": L1, "until": T0, "reason": "crash", "updated": True}, str(second))
    check("stored merged", json.loads(state("pending_back_online")) == second)
    check("merged gap counts in current_outage_ms", (clock(T0) or ns["current_outage_ms"]()) == T0 - L1)
    rec = [x for x in cap.records if getattr(x, "action", None) == "joi_downtime"]
    check("merge logged (reason, this start's reason)", rec and rec[-1].merged is True and rec[-1].this_reason == "clean"
          and rec[-1].reason == "crash")
    # severity: tamper > crash > reboot > clean, whichever came first
    cases = [("clean", "reboot", "reboot"), ("reboot", "clean", "reboot"), ("reboot", "crash", "crash"),
             ("crash", "reboot", "crash"), ("crash", "tamper", "tamper"), ("tamper", "clean", "tamper"),
             ("clean", "clean", "clean")]
    got = []
    for old_reason, new_reason, want in cases:
        reset()
        last = T0 - 3600_000
        mem.set_state("pending_back_online", json.dumps({"since": T0 - 7200_000, "until": T0 - 3700_000,
                                                         "reason": old_reason, "updated": False}))
        mem.set_state("joi_last_alive_at", str(last))
        if new_reason == "clean":
            mem.set_state("joi_clean_stop_at", str(last + 1000))
        if new_reason == "reboot":
            boot_at(last + 60_000)
        if new_reason == "tamper":
            mem.add_alert("tamper")  # created now (real time) >= last - 60 s
        r = classify(T0)
        got.append((old_reason, new_reason, r["reason"], r["since"]))
    check("severity order tamper > crash > reboot > clean, earliest since kept",
          [g[2] for g in got] == [c[2] for c in cases] and all(g[3] == T0 - 7200_000 for g in got), str(got))
    reset()
    mem.set_state("pending_back_online", "")  # handled
    mem.set_state("joi_last_alive_at", str(T0 - 60_000))
    r = classify(T0)
    check("a handled (cleared) record is not merged", r["since"] == T0 - 60_000 and r["reason"] == "crash")
    # the real flow: two starts in a row through startup_event, the first one ending in a crash
    reset()
    repo = Path(tempfile.mkdtemp()) / "r"
    (repo / ".git/refs/heads").mkdir(parents=True)
    (repo / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".git/refs/heads/main").write_text("e" * 40 + "\n")
    ns["REPO_ROOT"] = repo
    mem.set_state("code_commit", "f" * 40)
    mem.set_state("joi_last_alive_at", str(T0 - 3600_000))
    ns["config_push_client"] = FakePush([])
    clock(T0)
    ns["_keepalive_stop"].clear()
    ns["startup_event"]()
    ns["_keepalive_stop"].set()  # crash: no shutdown_event, no clean-stop mark
    if ns["_keepalive_thread"] is not None:
        ns["_keepalive_thread"].join(5)
    clock(T0 + 60_000)
    ns["_keepalive_stop"].clear()
    ns["startup_event"]()
    p = json.loads(state("pending_back_online"))
    check("startup twice: one merged record (crash, updated from the first start)",
          p == {"since": T0 - 3600_000, "until": T0 + 60_000, "reason": "crash", "updated": True}, str(p))
    ns["shutdown_event"]()
    if ns["_keepalive_thread"] is not None:
        ns["_keepalive_thread"].join(5)


def test_stopped_back_without_up_after_4_in_sync():
    clock(T0)
    shutting_down("stop")
    d = mk(kind="reply", state="dropped", epoch="E1", age_min=3)
    q = mk(kind="reply", state="queued", epoch="E1", age_min=2)
    keepalive([IN_SYNC] * 3)
    check("3 in-sync checks after stopped: still offline", ns["mesh_is_online"]() is False and not hook_calls
          and not client.posts)
    keepalive([IN_SYNC] * 4)
    check("4 in-sync checks in a row: online (up was lost)", ns["mesh_is_online"]() is True)
    check("same recovery as unreachable: dropped row resent, queued untouched",
          st(d) == "resent" and len(resends_of(d)) == 1 and st(q) == "queued" and len(client.posts) == 1)
    check("hook once, after the pass, missed {} and joi_quiet_since None",
          len(hook_calls) == 1 and hook_calls[0][0]["offline_since"] == T0 and hook_calls[0][0]["missed"] == {}
          and hook_calls[0][0]["joi_quiet_since"] is None and hook_calls[0][1].get(d) == "resent", str(hook_calls))
    w = [x for x in cap.records if getattr(x, "action", None) == "mesh_online"]
    check("logged as WARNING (source keepalive, reason stopped)",
          len(w) == 1 and w[0].levelno == logging.WARNING and w[0].source == "keepalive" and w[0].reason == "stopped")
    reset()
    clock(T0)
    shutting_down("signal_unlinked")
    keepalive([IN_SYNC] * 4)
    check("signal_unlinked: same rule", ns["mesh_is_online"]() is True and len(hook_calls) == 1)


def test_stopped_in_sync_count_resets():
    clock(T0)
    shutting_down("stop")
    keepalive([IN_SYNC] * 3 + [(False, "mesh_empty")] + [IN_SYNC] * 3)
    check("3 in sync, mesh_empty, 3 more: still offline", ns["mesh_is_online"]() is False and not hook_calls)
    keepalive([IN_SYNC] * 3 + [(False, "mesh_drift")] + [IN_SYNC] * 3)
    check("3 in sync, mesh_drift, 3 more: still offline", ns["mesh_is_online"]() is False)
    keepalive([IN_SYNC] * 3 + [UNREACHABLE] + [IN_SYNC] * 3)
    check("3 in sync, one missed, 3 more: still offline, reason stopped",
          ns["mesh_is_online"]() is False and state("mesh_offline_reason") == "stopped")
    check("Review Focus 7 holds: no hook, no resend", not hook_calls and not client.posts)
    # a ping already under way when the stop arrives does not count
    reset()
    clock(T0)
    keepalive([IN_SYNC, lambda: (shutting_down("stop"), IN_SYNC)[1], IN_SYNC, IN_SYNC, IN_SYNC])
    check("ping under way when the stop arrived: not counted (3 after it: offline)", ns["mesh_is_online"]() is False)
    # a new outage between two pings starts the count again
    reset()
    clock(T0)
    shutting_down("stop")

    def up_then_stop_again():
        up("E9")
        shutting_down("stop")
    keepalive([IN_SYNC] * 4, before={4: up_then_stop_again})
    since2 = state("mesh_offline_since")
    check("3 in sync in one outage + 1 in the next: still offline (the next outage)",
          ns["mesh_is_online"]() is False and since2 != str(T0) and len(hook_calls) == 1, f"{since2} {len(hook_calls)}")
    # up and a new stop both land while the 4th ping is under way: the 4 belong to the old outage
    reset()
    clock(T0)
    shutting_down("stop")
    keepalive([IN_SYNC] * 3 + [lambda: (up_then_stop_again(), IN_SYNC)[1]])
    check("4th in-sync ping spans an up and a new stop: the new outage is not ended",
          ns["mesh_is_online"]() is False and state("mesh_offline_since") != str(T0) and len(hook_calls) == 1,
          f"{state('mesh_offline_since')} hooks={len(hook_calls)}")


def test_new_stop_restarts_in_sync_count():
    """Reviewer probe: a second shutting_down in the middle of the in-sync count (Review Focus 7)."""
    for second, want in (("signal_unlinked", "signal_unlinked"), ("stop", "stopped")):
        reset()
        clock(T0)
        shutting_down("stop")
        d = mk(kind="reply", state="dropped", epoch="E1", age_min=3)
        # 2 in-sync pings, then mesh announces a new stop; pings 3 and 4 fall inside that new graceful stop
        keepalive([IN_SYNC] * 4, before={3: lambda: shutting_down(second)})
        check(f"second {second} during the count: still offline, reason {want}, since kept, no hook",
              ns["mesh_is_online"]() is False and state("mesh_offline_reason") == want
              and state("mesh_offline_since") == str(T0) and not hook_calls and st(d) == "dropped",
              f"online={ns['mesh_is_online']()} reason={state('mesh_offline_reason')!r} hooks={len(hook_calls)}")
        keepalive([IN_SYNC] * 4)
        check(f"after the {second}: 4 more in-sync pings end it (the count restarted, not disabled)",
              ns["mesh_is_online"]() is True and len(hook_calls) == 1 and hook_calls[0][0]["offline_since"] == T0
              and st(d) == "resent")
    reset()
    clock(T0)
    shutting_down("signal_unlinked")
    shutting_down("stop")
    check("signal_unlinked stays until online (a later stop does not erase it)",
          state("mesh_offline_reason") == "signal_unlinked")
    check("every announced stop gets a newer token", int(state("mesh_offline_stop_at")) > T0)
    ns["_set_mesh_online"]("up")
    check("online clears the stop token", not state("mesh_offline_stop_at"))


def test_hook_info_bound_per_recovery():
    """A second recovery before the first pass finished: each hook gets its own outage."""
    clock(T0)
    mk(kind="reply", state="dropped", epoch="E1", age_min=3)
    client.gate = threading.Event()
    # outage 1 (pings 1-2), recovery 1 (ping 3: its pass blocks on the gate), outage 2 (4-5), recovery 2 (6)
    keepalive([UNREACHABLE, UNREACHABLE, IN_SYNC, UNREACHABLE, UNREACHABLE, IN_SYNC])
    check("both recoveries happened while the first pass was still blocked", not hook_calls)
    client.gate.set()
    for t in [t for t in threading.enumerate() if t.name == "mesh-resend"]:
        t.join(10)
    got = sorted((h[0]["offline_since"], h[0]["online_at"]) for h in hook_calls)
    want = [(T0 + 2 * 38_000, T0 + 3 * 38_000), (T0 + 5 * 38_000, T0 + 6 * 38_000)]
    check("each hook got its own outage (bound when the pass started)", got == want, f"got={got} want={want}")


def test_hook_resend_ok_false_when_pass_failed():
    clock(T0)
    shutting_down("stop")
    mk(kind="reply", state="dropped", epoch="E1", age_min=3)
    real = ns["_resend_outbox_row"]

    def broken(row):
        raise RuntimeError("db gone")
    ns["_resend_outbox_row"] = broken
    try:
        up("E2")
    finally:
        ns["_resend_outbox_row"] = real
    check("pass ended early on an error: hook still runs, resend_ok False",
          len(hook_calls) == 1 and hook_calls[0][0]["resend_ok"] is False, str([h[0] for h in hook_calls]))
    hook_calls.clear()
    up("E3")
    check("next pass completes: resend_ok True", len(hook_calls) == 1 and hook_calls[0][0]["resend_ok"] is True)


def test_up_first_no_double_recovery():
    clock(T0)
    shutting_down("stop")
    d = mk(kind="reply", state="dropped", epoch="E1", age_min=3)
    keepalive([IN_SYNC] * 2)
    clock(T0 + 600_000)
    up("E2")
    check("up first: online, one recovery", ns["mesh_is_online"]() is True and len(hook_calls) == 1
          and hook_calls[0][0]["offline_since"] == T0 and st(d) == "resent")
    posts = len(client.posts)
    keepalive([IN_SYNC] * 6)
    check("later in-sync checks: no second recovery (no hook, no resend)",
          len(hook_calls) == 1 and len(client.posts) == posts and ns["mesh_is_online"]() is True)


def test_offline_wakeup_not_sent():
    s = make_sched()
    noon = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    orch.state_manager.update_state(CID, wakeup_send_at=noon - timedelta(hours=1))
    check("online: the due wake-up would be sent", s._should_send_wakeup_for(CID, noon) is True)
    go_offline()
    check("offline: _should_send_wakeup_for -> False", s._should_send_wakeup_for(CID, noon) is False)
    generated.clear()
    for stub in ("_check_ingestion", "_check_config_sync", "_check_tamper", "_check_fts_integrity", "_cleanup_nonces",
                 "_cleanup_send_cache", "_refresh_membership", "_check_wind_impulse"):
        setattr(s, stub, lambda *a, **k: None)
    s._should_run_wakeup_for = lambda *a, **k: False
    s._should_run_daily_tasks_for = lambda *a, **k: False
    s._should_run_global_tasks = lambda *a, **k: False
    s._in_quiet_hours = lambda *a, **k: False
    orch.state_manager.update_state(CID, wakeup_send_at=datetime.now(timezone.utc) - timedelta(hours=1))
    s._tick()
    check("offline tick: no wake-up generated or sent, still scheduled",
          not generated and not client.posts and orch.state_manager.get_state(CID).wakeup_send_at is not None)
    go_online()
    s._tick()
    check("online tick: the wake-up goes out", generated == [("wind", "wakeup")] and len(client.posts) == 1, str(generated))
    orch.state_manager.update_state(CID, wakeup_send_at=None)


def test_offline_reminder_waits_then_fires():
    s = make_sched()
    rm, nm = s._reminder_manager, s._note_manager
    rm.due = [SimpleNamespace(id=7, title="take the pills", conversation_id=CID, recurrence=None, snooze_count=0,
                              due_at=datetime.now(timezone.utc) - timedelta(minutes=1))]
    nm.due = [SimpleNamespace(id=9, title="passport", content="renew it", conversation_id=CID,
                              remind_at=datetime.now(timezone.utc) - timedelta(minutes=1))]
    go_offline()
    generated.clear()
    s._check_reminders()
    s._check_note_reminders()
    check("offline: reminder not generated, not sent, not fired", not generated and not client.posts and not rm.fired)
    check("offline: note reminder not sent, still flagged", not nm.cleared and len(nm.due) == 1)
    go_online()
    s._check_reminders()
    s._check_note_reminders()
    kinds = [p.get("kind") for p in client.posts]
    check("online: reminder fires", rm.fired == [7] and ("reminder", "take the pills") in generated)
    check("online: note reminder fires", nm.cleared == [9] and len(client.posts) == 2, str(kinds))


def test_offline_alert_waits():
    s = make_sched()
    mem.add_alert("code_update")
    go_offline()
    generated.clear()
    s._deliver_alerts()
    check("offline: alert not generated, not sent, still pending",
          not generated and not client.posts and len(mem.get_pending_alerts()) == 1)
    go_online()
    s._deliver_alerts()
    check("online: alert generated and handed to mesh", generated == [("alert", ["code_update"])] and len(client.posts) == 1)


def test_offline_internal_tasks_run():
    s = make_sched()
    ran = []
    for name in ("_check_ingestion", "_check_config_sync", "_check_tamper", "_cleanup_nonces", "_cleanup_send_cache",
                 "_check_fts_integrity", "_refresh_membership", "_run_global_daily_tasks"):
        setattr(s, name, (lambda n: (lambda *a, **k: ran.append(n)))(name))
    s._should_run_daily_tasks_for = lambda *a, **k: True
    s._run_daily_tasks_for = lambda *a, **k: ran.append("_run_daily_tasks_for")
    s._should_run_wakeup_for = lambda *a, **k: True
    s._run_wakeup_for = lambda *a, **k: ran.append("_run_wakeup_for")
    s._should_run_global_tasks = lambda *a, **k: True
    s._sent_outbox_ids.put("unknown-id")
    stale = mk(kind="reply", state="queued", epoch="E1", age_min=25, upd_min=25)
    old_unsent = mk(kind="reply", state="unsent", epoch=None, age_min=35)
    young_unsent = mk(kind="reply", state="unsent", epoch=None, age_min=2)
    go_offline()
    generated.clear()
    s._tick()
    want = {"_check_ingestion", "_check_config_sync", "_check_tamper", "_cleanup_nonces", "_cleanup_send_cache",
            "_check_fts_integrity", "_refresh_membership", "_run_global_daily_tasks", "_run_daily_tasks_for",
            "_run_wakeup_for"}
    check("offline tick: internal work runs", want <= set(ran), f"missing={sorted(want - set(ran))}")
    check("offline tick: sent-outbox drain runs", s._sent_outbox_ids.empty())
    check("offline: drop_stale_in_flight still runs", st(stale) == "dropped")
    check("offline: unsent past 30 min still becomes dropped", st(old_unsent) == "dropped")
    check("offline: young unsent row not re-posted", st(young_unsent) == "unsent" and not client.posts)
    check("offline tick: nothing generated or posted", not generated and not client.posts)
    go_online()
    client.posts.clear()
    s._retry_unsent_outbox()
    check("online: young unsent row re-posted with the same id",
          st(young_unsent) == "queued" and [p["message_id"] for p in client.posts] == [young_unsent])
    # the tamper alert is not gated
    go_offline()
    client.posts.clear()
    s2 = make_sched()
    s2._check_fingerprints = lambda: ["/etc/default/joi-api"]
    exits = []
    real_exit, real_sleep = os._exit, sched_mod.time.sleep
    os._exit = lambda code: exits.append(code)
    sched_mod.time.sleep = lambda secs: None
    try:
        s2._check_tamper()
    finally:
        os._exit, sched_mod.time.sleep = real_exit, real_sleep
    check("offline: the tamper alert still tries, then exit 78",
          exits == [78] and len(client.posts) == 1 and client.posts[0]["message_id"].startswith("tamper-"),
          str([p["message_id"] for p in client.posts]))


def test_logs_have_no_text_or_numbers():
    new_actions = {"mesh_offline", "mesh_online", "mesh_signal_unlinked", "mesh_clock_skew", "joi_downtime", "wind_mesh_offline",
                   "mesh_online_hook_failed", "mesh_online_ready"}
    leaked = []
    for r in all_records:
        if getattr(r, "action", None) not in new_actions and "offline" not in r.getMessage().lower():
            continue
        blob = r.getMessage() + " " + " ".join(f"{k}={v}" for k, v in vars(r).items())
        if DM in blob or any(t in blob for t in TEXTS):
            leaked.append((r.getMessage(), getattr(r, "action", None)))
    seen = {getattr(r, "action", None) for r in all_records}
    check("new log lines seen", {"mesh_offline", "mesh_online", "joi_downtime"} <= seen, str(sorted(a for a in seen if a)))
    check("no message text, phone number or group id in the new log lines", not leaked, str(leaked[:3]))


tests = [
    ("shutting_down_goes_offline_persisted", test_shutting_down_goes_offline_persisted),
    ("keepalive_success_during_stop_stays_offline", test_keepalive_success_during_stop_stays_offline),
    ("up_goes_online_with_duration", test_up_goes_online_with_duration),
    ("two_keepalive_failures_offline", test_two_keepalive_failures_offline),
    ("keepalive_recovery_online_and_resend_pass", test_keepalive_recovery_online_and_resend_pass),
    ("offline_wind_skips_mesh_offline_no_generation", test_offline_wind_skips_mesh_offline_no_generation),
    ("offline_wakeup_not_sent", test_offline_wakeup_not_sent),
    ("offline_reminder_waits_then_fires", test_offline_reminder_waits_then_fires),
    ("offline_alert_waits", test_offline_alert_waits),
    ("offline_internal_tasks_run", test_offline_internal_tasks_run),
    ("restart_while_offline_keeps_since", test_restart_while_offline_keeps_since),
    ("signal_unlinked_logs_error", test_signal_unlinked_logs_error),
    ("classify_downtime_each_reason", test_classify_downtime_each_reason),
    ("classify_timing_in_startup_and_clean_stop", test_classify_timing_in_startup_and_clean_stop),
    ("shutdown_marks_clean_first_and_joins_keepalive", test_shutdown_marks_clean_first_and_joins_keepalive),  # fix wave
    ("uvicorn_graceful_timeout_below_stop_timeout", test_uvicorn_graceful_timeout_below_stop_timeout),  # fix wave F8
    ("classify_merges_unhandled_gap", test_classify_merges_unhandled_gap),
    ("stopped_back_without_up_after_4_in_sync", test_stopped_back_without_up_after_4_in_sync),
    ("stopped_in_sync_count_resets", test_stopped_in_sync_count_resets),
    ("up_first_no_double_recovery", test_up_first_no_double_recovery),
    ("new_stop_restarts_in_sync_count", test_new_stop_restarts_in_sync_count),
    ("hook_info_bound_per_recovery", test_hook_info_bound_per_recovery),
    ("hook_resend_ok_false_when_pass_failed", test_hook_resend_ok_false_when_pass_failed),
    ("last_alive_written_by_keepalive", test_last_alive_written_by_keepalive),
    ("current_outage_ms", test_current_outage_ms),
    ("online_hook_called_after_resend_pass", test_online_hook_called_after_resend_pass),
    ("wiring_in_startup", test_wiring_in_startup),
    ("joi_push_carries_outage_ms", test_joi_push_carries_outage_ms),
    ("joi_clock_skew_reason_logged", test_joi_clock_skew_reason_logged),
]
for name, fn in tests:
    print(f"--- {name}")
    run(name, fn)
print("--- logs")
test_logs_have_no_text_or_numbers()

print("FAILS:", fails)
raise SystemExit(fails)
