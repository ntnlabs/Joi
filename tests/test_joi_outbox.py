"""Joi outbox + new _send_to_mesh contract, with stubs."""
import ast
import json
import os
import re
import sqlite3
import sys
import time
from types import SimpleNamespace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
JOI = str(REPO / "execution" / "joi")
if os.environ.get("JOI_TEST_DEPS_JOI"):  # fastapi + httpx, from pip --target (see run_all.sh)
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
sys.path.insert(0, JOI)
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
import memory.store as store_mod  # noqa: E402
from memory.store import MemoryStore  # noqa: E402

SERVER = JOI + "/api/server.py"
SCHED = JOI + "/api/scheduler.py"
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


# ---------- store on the real CREATE TABLE ----------
conn = sqlite3.connect(":memory:", check_same_thread=False)
conn.row_factory = sqlite3.Row
create = re.search(r"CREATE TABLE IF NOT EXISTS outbox \(.*?\);", store_mod.SCHEMA_SQL, re.S)
create_idx = re.search(r"CREATE INDEX IF NOT EXISTS idx_outbox_state[^;]*;", store_mod.SCHEMA_SQL)
check("schema has outbox table + state index", bool(create and create_idx))
if create:
    conn.execute(create.group(0))
    conn.execute(create_idx.group(0))


class Mem:
    def _connect(self):
        return conn
    _OUTBOX_ORDER = MemoryStore._OUTBOX_ORDER
    _OUTBOX_TERMINAL = MemoryStore._OUTBOX_TERMINAL
    _outbox_row = staticmethod(MemoryStore._outbox_row)
    add_outbox = MemoryStore.add_outbox
    get_outbox = MemoryStore.get_outbox
    set_outbox_state = MemoryStore.set_outbox_state
    get_outbox_in_states = MemoryStore.get_outbox_in_states
    has_wind_in_flight = MemoryStore.has_wind_in_flight
    drop_stale_in_flight = MemoryStore.drop_stale_in_flight
    purge_outbox = MemoryStore.purge_outbox


mem = Mem()

# ---------- _send_to_mesh extracted via AST ----------
tree = ast.parse(open(SERVER).read())
wanted = {"_send_to_mesh", "_classify_mesh_answer"}
fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
check("server has _send_to_mesh and _classify_mesh_answer", {f.name for f in fns} == wanted)


class Resp:
    def __init__(self, code, body=None, raw=None):
        self.status_code = code
        self._body = body
        self._raw = raw

    def json(self):
        if self._raw is not None:
            raise ValueError("not json")
        return self._body

    def raise_for_status(self):
        pass


class Client:
    def __init__(self):
        self.next = None
        self.posts = []

    def post(self, url, content=None, headers=None):
        self.posts.append(json.loads(content))
        if isinstance(self.next, Exception):
            raise self.next
        return self.next


client = Client()
recorded = []
import httpx  # noqa: E402
import logging  # noqa: E402

ns = {
    "json": json, "time": time, "logging": logging, "httpx": httpx, "uuid": __import__("uuid"),
    "Optional": __import__("typing").Optional, "Dict": dict, "Any": object, "List": list,
    "InboundConversation": SimpleNamespace,
    "logger": logging.getLogger("t"),
    "outbound_limiter": SimpleNamespace(check_and_record=lambda is_critical=False: (True, "")),
    "RESPONSE_COOLDOWN_GROUP_SECONDS": 0, "RESPONSE_COOLDOWN_DM_SECONDS": 0,
    "_get_send_lock": lambda cid: __import__("threading").Lock(),
    "_send_locks_lock": __import__("threading").Lock(),
    "_last_send_times": {},
    "settings": SimpleNamespace(mesh_url="http://mesh"),
    "_get_current_hmac_secret": lambda: None,
    "create_request_headers": lambda b, s: {},
    "_get_mesh_client": lambda: client,
    "memory": mem,
    "wind_orchestrator": SimpleNamespace(record_outbound=lambda cid: recorded.append(cid)),
    # final fix wave F5: the one DB-error policy
    "handle_db_error": getattr(store_mod, "handle_db_error", None),
    "db_wait_on_lock": store_mod.db_wait_on_lock,  # Task 15: the wait tier
    "_DB_ERRORS": getattr(store_mod, "DB_ERRORS", (sqlite3.DatabaseError,)),
}
if fns:
    exec(compile(ast.Module(body=fns, type_ignores=[]), SERVER, "exec"), ns)
send = ns.get("_send_to_mesh")

DM = SimpleNamespace(type="direct", id="+1234567890")


def do_send(answer, kind="reply", message_id=None, text="hello", meta=None):
    client.next = answer
    return send("owner", "+1234567890", DM, text, kind=kind, meta=meta, message_id=message_id)


def row_state(mid):
    r = mem.get_outbox(mid)
    return r["state"] if r else None


def run(name, fn):
    try:
        fn()
    except Exception as e:  # missing implementation shows up here
        check(name, False, f"{type(e).__name__}: {e}")


def t_queued():
    ok = do_send(Resp(202, {"status": "queued", "data": {"message_id": "m1", "epoch": "E1"}}), message_id="m1")
    r = mem.get_outbox("m1")
    check("queued answer sets row queued + epoch, returns True",
          ok is True and r["state"] == "queued" and r["mesh_epoch"] == "E1" and r["kind"] == "reply"
          and r["text"] == "hello" and r["meta"] == {"base_text": "hello"}, str(r))
    check("payload carries message_id", client.posts[-1].get("message_id") == "m1")


def t_legacy():
    ok = do_send(Resp(200, {"status": "ok", "data": {}}), message_id="m2")
    check("legacy ok sets row sent", ok is True and row_state("m2") == "sent")


def t_conn_error():
    ok = do_send(httpx.ConnectError("boom"), message_id="m3")
    check("connection error keeps row unsent, True (outbox retries)", ok is True and row_state("m3") == "unsent")
    n = len(client.posts)
    ok = do_send(Resp(202, {"status": "queued", "data": {"epoch": "E2"}}), message_id="m3")
    count = conn.execute("SELECT COUNT(*) FROM outbox WHERE message_id='m3'").fetchone()[0]
    check("retry reuses same id and row", ok is True and client.posts[-1]["message_id"] == "m3"
          and client.posts[-2]["message_id"] == "m3" and count == 1 and row_state("m3") == "queued", str(len(client.posts) - n))


def t_wind():
    for kind in ("wind", "wakeup"):
        mid = "w-" + kind
        ok = do_send(httpx.ReadTimeout("slow"), kind=kind, message_id=mid)
        check(f"{kind} unsent becomes dropped", ok is False and row_state(mid) == "dropped")
    ok = do_send(httpx.ReadTimeout("slow"), kind="reminder", message_id="r-unsent")
    check("reminder unsent stays unsent, True", ok is True and row_state("r-unsent") == "unsent")


def t_kill():
    ok = do_send(Resp(503, {"status": "error", "error": "kill_switch_active"}), message_id="k1")
    check("kill switch is failed", ok is False and row_state("k1") == "failed")


def t_shutting():
    ok = do_send(Resp(503, {"status": "error", "error": "shutting_down"}), message_id="s1")
    check("shutting_down 503 is unsent, True", ok is True and row_state("s1") == "unsent")
    ok = do_send(Resp(503, None, raw="<html>"), message_id="s2")
    check("non-JSON 503 is unsent, True", ok is True and row_state("s2") == "unsent")
    ok = do_send(Resp(502, None, raw="bad gateway"), message_id="s3")
    check("other 5xx is unsent, True", ok is True and row_state("s3") == "unsent")


def t_hmac_503():
    body = {"status": "error", "error": {"code": "hmac_not_configured", "message": "x"}}
    ok = do_send(Resp(503, body), message_id="h1")
    check("hmac_not_configured 503 (dict error) is unsent, True", ok is True and row_state("h1") == "unsent")


def t_401():
    body = {"status": "error", "error": {"code": "invalid_signature", "message": "x"}}
    ok = do_send(Resp(401, body), message_id="u1")
    check("401 is unsent, True", ok is True and row_state("u1") == "unsent")


def t_400():
    for i, code in enumerate(["invalid_json", "missing_recipient", "missing_text", "missing_group_id", "invalid_message_id"]):
        mid = f"b{i}"
        ok = do_send(Resp(400, {"status": "error", "error": code}), message_id=mid)
        check(f"400 {code} is failed", ok is False and row_state(mid) == "failed")
    ok = do_send(Resp(413, {"status": "error", "error": "request_too_large"}), message_id="b413")
    check("413 is failed", ok is False and row_state("b413") == "failed")


def t_alert_unsent():
    ok = do_send(httpx.ConnectError("x"), kind="alert", message_id="al1")
    check("alert unsent returns True, row unsent", ok is True and row_state("al1") == "unsent")


def t_race():
    mem.add_outbox({"message_id": "race", "kind": "reply", "conversation_id": "c", "conv_type": "direct",
                    "recipient_id": "owner", "recipient_transport_id": "c", "text": "t", "state": "unsent"})
    real = mem.get_outbox
    # another thread's sent push lands right after the caller looked at the row (unsent)
    seen = real("race")
    conn.execute("UPDATE outbox SET state='sent' WHERE message_id='race'")
    check("stale view said unsent", seen["state"] == "unsent")
    r = mem.set_outbox_state("race", "queued", mesh_epoch="E")
    check("queued update after a concurrent sent leaves sent", r["state"] == "sent" and r["mesh_epoch"] is None)


def t_forward():
    def mk(mid, state):
        mem.add_outbox({"message_id": mid, "kind": "reply", "conversation_id": "c", "conv_type": "direct",
                        "recipient_id": "owner", "recipient_transport_id": "c", "text": "t", "state": state})
    mk("f1", "sent")
    mem.set_outbox_state("f1", "queued")
    check("sent then queued stays sent", row_state("f1") == "sent")
    mem.set_outbox_state("f1", "dropped")
    check("sent then dropped stays sent", row_state("f1") == "sent")
    mem.set_outbox_state("f1", "delivered", signal_timestamp=123)
    r = mem.get_outbox("f1")
    check("sent to delivered moves, keeps timestamp", r["state"] == "delivered" and r["signal_timestamp"] == 123)
    mk("f2", "dropped")
    mem.set_outbox_state("f2", "queued")
    check("dropped then queued refused", row_state("f2") == "dropped")
    mem.set_outbox_state("f2", "sent")
    check("dropped then sent becomes sent", row_state("f2") == "sent")
    mk("f3", "failed")
    for st in ("sent", "queued", "dropped", "resent", "unsent"):
        mem.set_outbox_state("f3", st)
    check("failed never changes", row_state("f3") == "failed")
    mk("f4", "resent")
    for st in ("sent", "failed", "dropped"):
        mem.set_outbox_state("f4", st)
    check("resent never changes", row_state("f4") == "resent")
    mk("f5", "queued")
    mem.set_outbox_state("f5", "stalled")
    mem.set_outbox_state("f5", "queued")
    check("stalled then queued refused", row_state("f5") == "stalled")
    check("unknown id returns None", mem.set_outbox_state("nope", "sent") is None)


def t_helpers():
    now = int(time.time() * 1000)

    def mk(mid, kind, state, upd, cid="cw"):
        mem.add_outbox({"message_id": mid, "kind": kind, "conversation_id": cid, "conv_type": "direct",
                        "recipient_id": "owner", "recipient_transport_id": cid, "text": "t", "state": state,
                        "created_at": upd, "updated_at": upd})
    mk("h-a", "wind", "queued", now - 60_000)
    check("has_wind_in_flight true for fresh queued wind", mem.has_wind_in_flight("cw"))
    mk("h-b", "wakeup", "stalled", now - 30 * 60_000, cid="cx")
    check("has_wind_in_flight false when older than 20 min", not mem.has_wind_in_flight("cx"))
    mk("h-c", "reply", "queued", now - 30 * 60_000, cid="cy")
    check("has_wind_in_flight ignores non-wind kinds", not mem.has_wind_in_flight("cy"))
    n = mem.drop_stale_in_flight(now - 20 * 60_000)
    check("drop_stale_in_flight drops old queued/stalled only",
          n >= 2 and row_state("h-b") == "dropped" and row_state("h-c") == "dropped" and row_state("h-a") == "queued")
    got = {r["message_id"] for r in mem.get_outbox_in_states(["queued"])}
    check("get_outbox_in_states", "h-a" in got and "h-b" not in got)
    mk("p-old", "reply", "failed", now - 10 * 86400_000, cid="cz")
    mk("p-old-q", "reply", "queued", now - 10 * 86400_000, cid="cz")
    mem.purge_outbox(now - 7 * 86400_000)
    check("purge removes old final rows only", mem.get_outbox("p-old") is None and mem.get_outbox("p-old-q") is not None)


def t_call_sites():
    allowed = {"reply", "reaction", "command", "wind", "wakeup", "reminder", "note_reminder", "alert", "tamper",
               "back_online", "offline_notice"}  # Task 13
    # Task 6: the resend and the unsent retry re-post a stored row, so they pass its stored kind
    stored_kind_fns = {"_resend_outbox_row", "_retry_unsent_outbox"}
    # Task 13: one call site for both back-online kinds; its callers must pass an allowed constant
    kind_param_fns = {"_send_back_online_message"}
    total = 0
    bad = []
    calls = []  # (path, innermost enclosing function, call node)

    def visit(node, path, fn_name):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn_name
            if isinstance(child, ast.Call):
                f = child.func
                if (f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)) == "_send_to_mesh":
                    calls.append((path, fn_name, child))
            visit(child, path, inner)

    for path in (SERVER, SCHED):
        visit(ast.parse(open(path).read()), path, None)
    for path, fn_name, node in calls:
        total += 1
        k = {kw.arg: kw.value for kw in node.keywords}.get("kind")
        ok = (isinstance(k, ast.Constant) and k.value in allowed) or (
            fn_name in stored_kind_fns | kind_param_fns and isinstance(k, ast.Name) and k.id == "kind")
        if not ok:
            bad.append((os.path.basename(path), node.lineno))
    check("every _send_to_mesh call has an allowed kind=", total == 18 and not bad, f"total={total} bad={bad}")
    passed = []
    for path in (SERVER, SCHED):
        for node in ast.walk(ast.parse(open(path).read())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in kind_param_fns:
                k = node.args[1] if len(node.args) > 1 else {kw.arg: kw.value for kw in node.keywords}.get("kind")
                passed.append(k.value if isinstance(k, ast.Constant) else None)
    check("_send_back_online_message callers pass back_online / offline_notice",
          sorted(set(passed)) == ["back_online", "offline_notice"], str(passed))


def t_db_errors():
    """F5: a DB error in _send_to_mesh's outbox writes stops Joi (exit 78) instead of raising into the
    scheduler's broad excepts (which would send again with a new id). After shutdown began, a
    closed connection is not fatal. Task 15: "database is locked" is skipped (warning), and fatal only
    once locks have failed for 10 minutes (test_db_locks.py covers the tiers)."""
    import logging as _lg
    exits = []
    real_exit, real_sleep = os._exit, time.sleep
    real_add, real_set = Mem.add_outbox, Mem.set_outbox_state

    def boom(err):
        def f(self, *a, **k):
            raise err
        return f

    def attempt(mid):
        try:
            return do_send(Resp(202, {"status": "queued", "data": {"epoch": "E1"}}), message_id=mid)
        except Exception as exc:  # noqa: BLE001 - the old code lets it out
            return f"raised {type(exc).__name__}"
    os._exit = lambda code: exits.append(code)
    time.sleep = lambda secs: None
    closing = getattr(store_mod, "_db_closing", None)
    cap = []
    h = _lg.Handler()
    h.emit = cap.append
    _lg.getLogger().addHandler(h)
    try:
        n = len(client.posts)
        Mem.add_outbox = boom(sqlite3.OperationalError("disk I/O error"))
        r = attempt("db-1")
        check("F5: outbox write fails before the post -> exit 78, nothing posted, False",
              exits == [78] and r is False and len(client.posts) == n, f"{r} exits={exits}")
        crit = [x for x in cap if x.levelno >= _lg.CRITICAL]
        check("F5: one CRITICAL with ids and the error type only",
              len(crit) == 1 and getattr(crit[0], "message_id", None) == "db-1"
              and getattr(crit[0], "error_type", None) == "OperationalError"
              and "disk I/O" not in " ".join(str(v) for v in crit[0].__dict__.values()), str([vars(x) for x in crit]))
        Mem.add_outbox = real_add
        exits.clear()
        Mem.set_outbox_state = boom(sqlite3.DatabaseError("database disk image is malformed"))
        r = attempt("db-2")
        check("F5: state write after mesh queued it fails -> exit 78; True (mesh has it, no second copy)",
              exits == [78] and r is True and client.posts[-1]["message_id"] == "db-2", f"{r} exits={exits}")
        Mem.set_outbox_state = real_set
        # Task 15: a lock is skipped (nothing posted, False); stuck for 10 minutes it is fatal
        exits.clear()
        store_mod._locked_since = None
        n = len(client.posts)
        Mem.add_outbox = boom(sqlite3.OperationalError("database is locked"))
        r = attempt("db-3")
        check("F5/T15: database is locked -> skipped, not fatal; nothing posted, False",
              exits == [] and r is False and len(client.posts) == n, f"{r} exits={exits}")
        exits.clear()
        store_mod._locked_since = time.monotonic() - store_mod.DB_LOCKED_FATAL_AFTER_SECONDS - 1
        r = attempt("db-4")
        check("F5/T15: locked for 10 minutes -> exit 78", exits == [78] and r is False, f"{r} exits={exits}")
        store_mod._locked_since = None
        # a closed connection: fatal before shutdown, not after
        exits.clear()
        Mem.add_outbox = boom(sqlite3.ProgrammingError("Cannot operate on a closed database."))
        r = attempt("db-5")
        check("F5: ProgrammingError before shutdown began -> exit 78", exits == [78], f"{r} exits={exits}")
        exits.clear()
        store_mod.db_shutdown_begun()
        n = len(client.posts)
        r = attempt("db-6")
        check("F5: ProgrammingError (closed) after shutdown began -> no exit, nothing posted, False",
              exits == [] and r is False and len(client.posts) == n, f"{r} exits={exits}")
        Mem.add_outbox = boom(sqlite3.OperationalError("disk I/O error"))
        r = attempt("db-7")
        check("F5: any other DB error after shutdown began is still fatal", exits == [78], f"{r} exits={exits}")
    finally:
        os._exit, time.sleep = real_exit, real_sleep
        Mem.add_outbox, Mem.set_outbox_state = real_add, real_set
        _lg.getLogger().removeHandler(h)
        closing = getattr(store_mod, "_db_closing", None)
        if closing is not None:
            closing.clear()
        store_mod._locked_since = None


for nm, f in [("queued", t_queued), ("legacy", t_legacy), ("conn", t_conn_error), ("wind", t_wind),
              ("kill", t_kill), ("shutting", t_shutting), ("hmac", t_hmac_503), ("401", t_401),
              ("400", t_400), ("alert_unsent", t_alert_unsent), ("race", t_race), ("forward", t_forward), ("helpers", t_helpers), ("sites", t_call_sites),
              ("db_errors", t_db_errors)]:  # final fix wave F5
    run(nm, f)

print("FAILS:", fails)
sys.exit(1 if fails else 0)
