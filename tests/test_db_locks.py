"""Database locks: prevent them, then tolerate the rest (Task 15).

A lock means "wait", not "damage". Real MemoryStore methods on a temp WAL database file (the
real _connect, with plain tables standing in for the sqlite-vec ones), a second connection that
holds the write lock, AST checks on server.py / scheduler.py wiring, and the real Scheduler for
recurring reminders after a downtime.
"""
import ast
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
JOI = str(REPO / "execution" / "joi")
if os.environ.get("JOI_TEST_DEPS_JOI"):  # fastapi + httpx, from pip --target (see run_all.sh)
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
sys.path.insert(0, JOI)
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
os.environ.pop("JOI_CURIOSITY_MODEL", None)
import memory.store as store_mod  # noqa: E402
from memory.store import MemoryStore  # noqa: E402

SERVER = JOI + "/api/server.py"
SCHED = JOI + "/api/scheduler.py"
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


def run(name, fn):
    try:
        fn()
    except Exit78 as e:
        check(f"{name}: unexpected exit 78", False, str(e))
    except Exception as e:  # missing implementation shows up here
        check(name, False, f"{type(e).__name__}: {e}")


# ---------- log capture ----------
class Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


cap = Capture()
logging.getLogger().addHandler(cap)
logging.getLogger().setLevel(logging.DEBUG)


def logged(level):
    return [r for r in cap.records if r.levelno == level]


def no_error_text(records, *texts):
    blob = " ".join(str(v) for r in records for v in r.__dict__.values())
    return not any(t in blob for t in texts)


# ---------- exit 78 is recorded, not taken ----------
class Exit78(BaseException):
    pass


exits = []


def fake_exit(code):
    exits.append(code)
    raise Exit78(code)


os._exit = fake_exit
_real_sleep = time.sleep
exit_sleeps, pauses = [], []


def _test_sleep(secs):
    """Only the 1 s "let the log line out" pause before an exit 78 is skipped; every other sleep
    (the wait tier's pause between two tries included) really sleeps, and the pauses are recorded."""
    caller = sys._getframe(1).f_code.co_name
    if caller in ("_lock_failed", "handle_db_error"):
        exit_sleeps.append(secs)
        return
    if caller == "_on_locked":
        pauses.append(secs)
    _real_sleep(secs)


time.sleep = _test_sleep

# ---------- a store on a temp WAL file: the real _connect, no sqlite-vec ----------
store_mod.sqlite_vec = SimpleNamespace(load=lambda conn: None)
TMP = tempfile.mkdtemp()
DB = os.path.join(TMP, "memory.db")
TABLES = ("messages", "system_state", "user_facts", "context_summaries", "notes", "outbox", "wind_state",
          "wind_quiet_samples", "reminders", "wind_decision_log", "knowledge_chunks", "joi_alerts",
          "conversation_settings")
_setup = sqlite3.connect(DB)
_setup.execute("PRAGMA journal_mode = WAL")
for _t in TABLES:
    _m = re.search(rf"CREATE TABLE IF NOT EXISTS {_t} \(.*?\);", store_mod.SCHEMA_SQL, re.S)
    _setup.execute(_m.group(0))
for _v in ("vec_user_facts", "vec_summaries", "vec_notes", "vec_knowledge"):  # stand-ins for vec0
    _setup.execute(f"CREATE TABLE {_v} (rowid INTEGER PRIMARY KEY, embedding BLOB)")
_setup.commit()
_setup.close()

REAL_BUSY = getattr(store_mod, "DB_BUSY_TIMEOUT_SECONDS", None)


def make_store():
    """A MemoryStore on DB without __init__ (no schema run, no sqlite-vec); the real _connect."""
    m = MemoryStore.__new__(MemoryStore)
    m._db_path = DB
    m._local = threading.local()
    m._all_connections = []
    m._all_connections_lock = threading.Lock()
    m._encryption_key = None
    m._encrypted = False
    m._get_embedding = lambda text: b"\0" * 4096
    return m


def short_busy(seconds=0.2):
    """Later connections wait this long for a lock (the tests do not wait 15 s each)."""
    if REAL_BUSY is not None:
        store_mod.DB_BUSY_TIMEOUT_SECONDS = seconds


class Blocker:
    """A second connection that holds the write lock (BEGIN IMMEDIATE) until released."""

    def __init__(self):
        self.conn = sqlite3.connect(DB, isolation_level=None, check_same_thread=False)

    def hold(self, release_after=None):
        self.conn.execute("BEGIN IMMEDIATE")
        if release_after is not None:
            threading.Timer(release_after, self.release).start()
        return self

    def release(self):
        if self.conn.in_transaction:
            self.conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('blocker', ?)",
                              (str(time.time()),))
            self.conn.execute("COMMIT")

    def can_write_now(self):
        """True when the write lock is free right now (no waiting)."""
        c = sqlite3.connect(DB, timeout=0, isolation_level=None)
        try:
            c.execute("BEGIN IMMEDIATE")
            c.execute("ROLLBACK")
            return True
        except sqlite3.OperationalError:
            return False
        finally:
            c.close()


def reset_lock_clock():
    if hasattr(store_mod, "_locked_since"):
        store_mod._locked_since = None


def in_thread(fn):
    """Run fn in a fresh thread (its own thread-local connection); return (result, exception)."""
    out = {}

    def target():
        try:
            out["r"] = fn()
        except BaseException as e:  # noqa: BLE001 - reported to the caller
            out["e"] = e
    t = threading.Thread(target=target)
    t.start()
    t.join(30)
    return out.get("r"), out.get("e")


LOCKED = sqlite3.OperationalError("database is locked")


# =====================================================================================
def test_busy_timeout_15s():
    check("busy wait is 15 s (DB_BUSY_TIMEOUT_SECONDS)", REAL_BUSY == 15.0, str(REAL_BUSY))
    s = make_store()
    busy = s._connect().execute("PRAGMA busy_timeout").fetchone()[0]
    check("a store connection waits 15000 ms for a lock (was the 5 s default)", busy == 15000, str(busy))
    check("store connections roll back on a lock error (the store's connection class)",
          type(s._connect()).__name__ != "Connection", type(s._connect()).__name__)


# =====================================================================================
def test_locked_is_skipped_and_retried():
    reset_lock_clock()
    exits.clear()
    cap.records.clear()
    store_mod.handle_db_error(LOCKED, "outbox_db_fail", message_id="m-1", kind="reply")
    warn = logged(logging.WARNING)
    check("locked: no exit, the step is skipped", exits == [] and not logged(logging.CRITICAL), str(exits))
    check("locked: one warning with ids and the error type only",
          len(warn) == 1 and getattr(warn[0], "message_id", None) == "m-1"
          and getattr(warn[0], "error_type", None) == "OperationalError" and no_error_text(warn, "database is locked"),
          str([vars(w) for w in warn]))

    # A real lock: the failed step leaves no transaction behind, so the retry gets through
    short_busy()
    s = make_store()
    b = Blocker().hold()
    try:
        _, err = in_thread(lambda: s.set_state("k1", "v1"))
    finally:
        b.release()
    check("locked write raises to its caller (skip), after the busy wait", isinstance(err, sqlite3.OperationalError), repr(err))

    def after_lock():
        # the same thread: its connection must hold no transaction after the lock error
        conn = s._connect()
        try:
            conn.execute("INSERT INTO system_state (key, value) VALUES ('k0', 'x')")
        except sqlite3.OperationalError:
            pass
        left_open = conn.in_transaction
        time.sleep(0.8)  # the blocker commits and lets go meanwhile
        s.get_state("k1")  # a read: the old code took its snapshot inside the left-open transaction here
        w = Blocker()
        w.hold()
        w.release()  # another writer commits after that snapshot
        s.set_state("k1", "v2")  # the retry: the old code failed here at once, and on every later try
        return left_open, s.get_state("k1")

    b = Blocker().hold(release_after=0.6)
    res, err = in_thread(after_lock)
    left_open, value = res if res else (None, None)
    check("after a lock error the thread's connection holds no transaction", left_open is False, repr(err))
    check("the retried write gets through (no stale snapshot left behind)", value == "v2", f"{value} {err!r}")

    # The wait tier: a write whose skip would lose data waits until the lock is gone
    wait = getattr(store_mod, "db_wait_on_lock", None)
    check("store has the wait tier (db_wait_on_lock)", callable(wait))
    if callable(wait):
        cap.records.clear()
        pauses.clear()
        b = Blocker().hold(release_after=1.0)

        def waited():
            t0 = time.monotonic()
            with wait():
                s.store_message(message_id="in-1", direction="inbound", content_type="text",
                                content_text="hello", timestamp=1, conversation_id="+1234567890")
            return time.monotonic() - t0
        took, err = in_thread(waited)
        row = s._connect().execute("SELECT 1 FROM messages WHERE message_id = 'in-1'").fetchone()
        check("wait tier: the inbound message is stored once the lock is gone (never dropped)",
              err is None and row is not None and took is not None and took >= 0.8, f"took={took} err={err!r}")
        waits = [r for r in logged(logging.WARNING) if getattr(r, "action", None) == "db_locked_wait"]
        check("wait tier: waiting is logged (ids only)", waits and no_error_text(waits, "database is locked", "hello"),
              str(len(waits)))
        pause = getattr(store_mod, "_LOCK_RETRY_PAUSE_SECONDS", None)
        check("wait tier: it really paused (1 s) between tries, once per logged wait",
              pause == 1.0 and pauses and all(p == pause for p in pauses) and len(pauses) == len(waits),
              f"pause={pause} pauses={pauses} waits={len(waits)}")
        b = Blocker().hold(release_after=1.0)
        _, err = in_thread(lambda: s.store_message(message_id="in-2", direction="inbound", content_type="text",
                                                   content_text="x", timestamp=1, conversation_id="+1234567890"))
        check("outside the wait tier the same lock is a skip (raised to the caller)",
              isinstance(err, sqlite3.OperationalError), repr(err))
        time.sleep(1.1)
    check("no exit for any of these locks", exits == [], str(exits))

    # Every path whose skip would lose data runs in the wait tier
    tree = ast.parse(open(SERVER).read())
    stree = ast.parse(open(SCHED).read())
    ctree = ast.parse(open(JOI + "/memory/consolidation.py").read())

    def uses_wait(t, name):
        fn = [n for n in ast.walk(t) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
        return bool(fn) and "db_wait_on_lock" in ast.unparse(fn[0])
    for t, name in [(tree, "receive_message"), (tree, "_send_to_mesh"), (tree, "_start_resend_pass"),
                    (tree, "_start_owner_back_online"), (stree, "_run_sent_actions"), (stree, "_check_reminders"),
                    (stree, "_check_note_reminders"), (ctree, "_consolidate_conversation")]:
        check(f"wait tier wired: {name}", uses_wait(t, name))

    # The keep-alive's own state writes take the one policy (skip on a lock), never swallowed
    loop = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_mesh_keepalive_loop"]
    tries = [n for n in ast.walk(loop[0]) if isinstance(n, ast.Try)] if loop else []

    def routed(call):
        for tr in tries:
            if call in ast.unparse(ast.Module(body=tr.body, type_ignores=[])):
                names = [ast.unparse(h.type) if h.type else "" for h in tr.handlers]
                first_db = next((i for i, nm in enumerate(names) if "_DB_ERRORS" in nm), None)
                broad = next((i for i, nm in enumerate(names) if nm == "Exception"), len(names))
                return (first_db is not None and first_db < broad
                        and "handle_db_error" in ast.unparse(tr.handlers[first_db]))
        return False
    for call in ("_mark_alive", "_mesh_offline_state", "_set_mesh_offline", "_set_mesh_online"):
        check(f"keep-alive: {call} DB errors go to handle_db_error (not except Exception)", routed(call))

    # ... and behave: a lock in _mark_alive is skipped and the ping still goes out; damage stops Joi
    if loop:
        for err, want_exit in ((LOCKED, []), (sqlite3.DatabaseError("database disk image is malformed"), [78])):
            exits.clear()
            stop = threading.Event()
            pings = []

            def mark(st, _e=err):
                raise _e

            def ping():
                pings.append(1)
                stop.set()
                return True, "in_sync"
            ns = {"Optional": __import__("typing").Optional, "logger": logging.getLogger("t"), "json": __import__("json"),
                  "threading": threading,
                  "MESH_KEEPALIVE_SECONDS": 0, "MESH_OFFLINE_AFTER_FAILURES": 2, "MESH_BACK_WITHOUT_UP_CHECKS": 4,
                  "MESH_PAUSE_AFTER_MS": 0, "_MESH_ANNOUNCED_REASONS": ("stopped",), "_mark_alive": mark,
                  "_mesh_offline_state": lambda: (None, None, None), "_now_ms": lambda: 0,
                  "_set_mesh_offline": lambda r: None, "_set_mesh_online": lambda *a, **k: None,
                  "config_push_client": SimpleNamespace(check_mesh_sync=ping), "_resend_thread": None,
                  "mesh_is_online": lambda: False, "memory": SimpleNamespace(get_state=lambda k: ""),
                  "_start_owner_back_online": lambda s: None, "_start_resend_pass": lambda *a, **k: None,
                  "_DB_ERRORS": store_mod.DB_ERRORS, "handle_db_error": store_mod.handle_db_error}
            exec(compile(ast.Module(body=loop, type_ignores=[]), SERVER, "exec"), ns)
            try:
                ns["_mesh_keepalive_loop"](stop)
            except Exit78:
                pass
            check(f"keep-alive: {type(err).__name__}({err}) in _mark_alive -> exits {want_exit}, ping sent={not want_exit}",
                  exits == want_exit and (bool(pings) == (not want_exit)), f"exits={exits} pings={pings}")
    reset_lock_clock()


# =====================================================================================
def test_locked_10_min_exits_78():
    check("10 minutes (DB_LOCKED_FATAL_AFTER_SECONDS = 600)", getattr(store_mod, "DB_LOCKED_FATAL_AFTER_SECONDS", None) == 600)
    if not hasattr(store_mod, "_locked_since"):
        check("store tracks continuous lock failures (_locked_since)", False)
        return
    exits.clear()
    cap.records.clear()
    store_mod._locked_since = time.monotonic() - 599
    store_mod.handle_db_error(LOCKED, "outbox_db_fail", message_id="m-2")
    check("locked for 9:59: still a skip", exits == [], str(exits))
    store_mod._locked_since = time.monotonic() - 601
    try:
        store_mod.handle_db_error(LOCKED, "outbox_db_fail", message_id="m-2")
    except Exit78:
        pass
    crit = logged(logging.CRITICAL)
    check("locked for 10 minutes: CRITICAL + exit 78", exits == [78] and len(crit) == 1
          and getattr(crit[0], "message_id", None) == "m-2" and no_error_text(crit, "database is locked"),
          f"exits={exits} crit={len(crit)}")

    # Any success resets the clock
    exits.clear()
    short_busy()
    s = make_store()
    store_mod._locked_since = time.monotonic() - 601
    s.set_state("reset", "1")
    check("a committed write resets the clock", store_mod._locked_since is None, str(store_mod._locked_since))
    store_mod.handle_db_error(LOCKED, "outbox_db_fail")
    check("after the reset a lock is a skip again", exits == [], str(exits))

    # The wait tier gives up after 10 minutes too, and so does a lock on a path that is not routed
    wait = getattr(store_mod, "db_wait_on_lock", None)
    for label, wrap in (("wait tier", True), ("a path not routed to handle_db_error", False)):
        exits.clear()
        b = Blocker().hold()

        def stuck(_wrap=wrap):
            store_mod._locked_since = time.monotonic() - 601
            if _wrap and callable(wait):
                with wait():
                    s.set_state("stuck", "1")
            else:
                try:
                    s.set_state("stuck", "1")
                except sqlite3.OperationalError:
                    pass  # a broad except somewhere: the 10-minute rule must still hold
        _, err = in_thread(stuck)
        b.release()
        check(f"{label}: a lock stuck for 10 minutes exits 78", exits == [78], f"exits={exits} err={err!r}")
    reset_lock_clock()
    exits.clear()


# =====================================================================================
def test_corruption_exits_78():
    reset_lock_clock()
    for err in (sqlite3.DatabaseError("database disk image is malformed"), sqlite3.OperationalError("disk I/O error")):
        exits.clear()
        cap.records.clear()
        try:
            store_mod.handle_db_error(err, "outbox_db_fail", message_id="m-3")
        except Exit78:
            pass
        crit = logged(logging.CRITICAL)
        check(f"{err}: exit 78 at once, error type only", exits == [78] and len(crit) == 1
              and no_error_text(crit, str(err)), f"exits={exits}")
    # the wait tier never retries damage
    wait = getattr(store_mod, "db_wait_on_lock", None)
    if callable(wait):
        s = make_store()
        t0 = time.monotonic()

        def broken():
            with wait():
                s._connect().execute("INSERT INTO no_such_table VALUES (1)")
        _, err = in_thread(broken)
        check("wait tier: a non-lock error is raised at once, not retried",
              isinstance(err, sqlite3.OperationalError) and "no such table" in str(err) and time.monotonic() - t0 < 1,
              repr(err))
    exits.clear()


# =====================================================================================
def test_read_then_write_immediate():
    # Why: in WAL, a deferred transaction that read first cannot wait for the write lock
    a = sqlite3.connect(DB, timeout=5, isolation_level=None)
    c = sqlite3.connect(DB, timeout=5, isolation_level=None)
    a.execute("BEGIN")
    a.execute("SELECT count(*) FROM system_state").fetchone()
    c.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('w', '1')")
    t0 = time.monotonic()
    try:
        a.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('w', '2')")
        immediate_busy = False
    except sqlite3.OperationalError:
        immediate_busy = time.monotonic() - t0 < 1
    a.execute("ROLLBACK")
    a.close()
    c.close()
    check("SQLite as assumed: a deferred read-then-write gets BUSY at once (no 5 s wait)", immediate_busy)

    write_txn = getattr(store_mod, "write_txn", None)
    check("store has write_txn (BEGIN IMMEDIATE ... COMMIT, rollback on error)", callable(write_txn))
    store_mod.DB_BUSY_TIMEOUT_SECONDS = 5.0
    s = make_store()
    s.add_outbox({"message_id": "old-1", "kind": "reply", "conversation_id": "+1234567890", "conv_type": "direct",
                  "recipient_id": "owner", "recipient_transport_id": "+1234567890", "text": "t", "state": "dropped"})

    def traced(fn):
        trace = []
        conn = s._connect()
        conn.set_trace_callback(trace.append)
        try:
            fn()
        finally:
            conn.set_trace_callback(None)
        return [t.strip() for t in trace]

    def first_begin(trace):
        return next((t for t in trace if t.upper().startswith("BEGIN")), None)
    new_row = {"message_id": "new-1", "kind": "reply", "conversation_id": "+1234567890", "conv_type": "direct",
               "recipient_id": "owner", "recipient_transport_id": "+1234567890", "text": "t2", "meta": {}}
    cases = [
        ("claim_resend", lambda: s.claim_resend("old-1", new_row)),
        ("store_fact", lambda: s.store_fact("personal", "pet", "cat", conversation_id="+1234567890")),
        ("store_fact (update)", lambda: s.store_fact("personal", "pet", "dog", conversation_id="+1234567890")),
        ("set_states", lambda: s.set_states({"a": "1", "b": "2"})),
        ("add_note", lambda: s.add_note("+1234567890", "list", "milk")),
        ("store_summary", lambda: s.store_summary("conversation", 1, 2, "a summary", conversation_id="+1234567890")),
    ]
    for name, fn in cases:
        def call(_fn=fn):
            b = Blocker().hold(release_after=0.5)
            t0 = time.monotonic()
            tr = traced(_fn)
            return tr, time.monotonic() - t0
        res, err = in_thread(call)
        tr, took = res if res else ([], 0)
        check(f"{name}: starts with BEGIN IMMEDIATE and waits for the lock (no error)",
              err is None and first_begin(tr) == "BEGIN IMMEDIATE" and took >= 0.4, f"{first_begin(tr)} took={took:.2f} {err!r}")
    row = s.get_outbox("old-1")
    check("claim_resend applied once the lock was free", row and row["state"] == "resent", str(row and row["state"]))
    check("set_states wrote both keys", s.get_state("a") == "1" and s.get_state("b") == "2")
    if callable(write_txn):
        conn = s._connect()
        # Fix round 1: write_txn never joins an open transaction; one found on entry is a leak
        cap.records.clear()
        conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('leaked', '1')")  # never committed
        try:
            with write_txn(conn):
                conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('after_leak', '1')")
            err = None
        except Exception as e:  # noqa: BLE001
            err = e
        leak = [r for r in logged(logging.ERROR) if getattr(r, "action", None) == "db_txn_leaked"]
        check("write_txn entered with a leaked transaction: ERROR (no text), the leak rolled back, its own write committed",
              err is None and len(leak) == 1 and no_error_text(leak, "leaked'") and s.get_state("leaked") is None
              and s.get_state("after_leak") == "1" and not conn.in_transaction, f"{err!r} errors={len(leak)}")
        conn.rollback()  # (the old code joined the leak and left it open: free the lock for the next checks)
        try:
            with write_txn(conn):
                conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('rolled', '1')")
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        check("write_txn: an error rolls the whole transaction back", s.get_state("rolled") is None and not conn.in_transaction)


# =====================================================================================
def test_batches_commit():
    batch = getattr(store_mod, "_PURGE_BATCH_ROWS", None)
    check("purges delete in batches (_PURGE_BATCH_ROWS = 500)", batch == 500, str(batch))
    if batch is None:
        return
    store_mod._PURGE_BATCH_ROWS = 10
    store_mod.DB_BUSY_TIMEOUT_SECONDS = 5.0
    s = make_store()
    conn = s._connect()
    old = int(time.time() * 1000) - 30 * 86400 * 1000
    for i in range(25):
        conn.execute("INSERT INTO outbox (message_id, kind, conversation_id, conv_type, recipient_id, "
                     "recipient_transport_id, text, state, created_at, updated_at) "
                     "VALUES (?, 'reply', 'c', 'direct', 'r', 't', 'x', 'sent', ?, ?)", (f"p-{i}", old, old))
        conn.execute("INSERT INTO messages (message_id, direction, content_type, content_text, conversation_id, "
                     "timestamp, archived) VALUES (?, 'inbound', 'text', 'x', 'c', ?, 1)", (f"msg-{i}", old))
        conn.execute("INSERT INTO user_facts (conversation_id, category, key, value, confidence, source, embedding, "
                     "learned_at, expires_at) VALUES ('c', 'event', ?, 'v', 0.8, 'inferred', x'00', ?, ?)",
                     (f"k{i}", old, old))
        conn.execute("INSERT INTO wind_quiet_samples (conversation_id, day_date, last_inbound_minutes, recorded_at) "
                     "VALUES ('c', ?, 60, 'x')", (f"2020-01-{i + 1:02d}",))
        conn.execute("INSERT INTO reminders (conversation_id, title, due_at, status, created_at) "
                     "VALUES ('c', 't', '2020-01-01T00:00:00+00:00', 'fired', '2020-01-01T00:00:00+00:00')")
        conn.execute("INSERT INTO wind_decision_log (conversation_id, timestamp, eligible, decision) "
                     "VALUES ('c', '2020-01-01T00:00:00+00:00', 0, 'skip')")
    conn.execute("INSERT INTO messages (message_id, direction, content_type, content_text, conversation_id, "
                 "timestamp, reply_to_id) VALUES ('keep', 'inbound', 'text', 'x', 'c', ?, 'msg-3')",
                 (int(time.time() * 1000),))
    conn.commit()
    from reminders import ReminderManager
    from wind.logging import WindDecisionLogger

    def commits(fn):
        trace = []
        conn.set_trace_callback(trace.append)
        try:
            n = fn()
        finally:
            conn.set_trace_callback(None)
        return n, sum(1 for t in trace if t.strip().upper() == "COMMIT")
    for name, fn, table in [
        ("purge_outbox", lambda: s.purge_outbox(old + 1), "outbox"),
        ("delete_processed_messages_before", lambda: s.delete_processed_messages_before(old + 1), "messages"),
        ("purge_expired_facts", lambda: s.purge_expired_facts("c"), "user_facts"),
        ("purge_old_quiet_samples", lambda: s.purge_old_quiet_samples(keep_days=60), "wind_quiet_samples"),
        ("reminders.purge_old", lambda: ReminderManager(s._connect).purge_old(30), "reminders"),
        ("wind cleanup_old_logs", lambda: WindDecisionLogger(s._connect).cleanup_old_logs(days=30), "wind_decision_log"),
    ]:
        n, c = commits(fn)
        left = conn.execute(f"SELECT count(*) FROM {table} WHERE conversation_id = 'c'").fetchone()[0]
        want_left = 1 if table == "messages" else 0
        check(f"{name}: 25 rows in 3+ short transactions (batches of 10)",
              (n in (25, None)) and c >= 3 and left == want_left, f"n={n} commits={c} left={left}")
    keep = conn.execute("SELECT reply_to_id FROM messages WHERE message_id = 'keep'").fetchone()[0]
    check("delete_processed_messages_before: references to deleted messages cleared", keep is None, str(keep))
    for i in range(25):
        conn.execute("INSERT INTO messages (message_id, direction, content_type, content_text, conversation_id, "
                     "timestamp) VALUES (?, 'inbound', 'text', 'x', 'c', ?)", (f"arch-{i}", old))
    conn.commit()
    n, c = commits(lambda: s.archive_messages_by_ids([f"arch-{i}" for i in range(25)], "c"))
    check("archive_messages_by_ids (consolidation): 25 rows in 3+ short transactions", n == 25 and c >= 3, f"n={n} commits={c}")
    store_mod._PURGE_BATCH_ROWS = batch


# =====================================================================================
def test_no_write_transaction_across_llm_call():
    """Every flagged path: nothing slow (LLM, HTTP, sleep) runs while the thread's connection holds a write
    transaction, also after an error between the first write and the commit."""
    store_mod.DB_BUSY_TIMEOUT_SECONDS = 5.0
    s = make_store()
    b = Blocker()

    # 1. An error between the first write and the commit (vec mirror failing) rolls back
    real_mirror = MemoryStore._mirror_vec

    def failing_mirror(self, conn, table, row_id, vec):
        raise RuntimeError("vec mirror failed")
    for name, fn in [
        ("store_fact", lambda: s.store_fact("personal", "car", "red", conversation_id="+1234567890")),
        ("add_note", lambda: s.add_note("+1234567890", "todo", "x")),
        ("store_summary", lambda: s.store_summary("conversation", 1, 2, "sum", conversation_id="+1234567890")),
        ("store_knowledge_chunk", lambda: s.store_knowledge_chunk("src", "t", "c")),
    ]:
        def call(_fn=fn):
            MemoryStore._mirror_vec = failing_mirror
            try:
                _fn()
            except RuntimeError:
                pass
            finally:
                MemoryStore._mirror_vec = real_mirror
            out = s._connect().in_transaction, b.can_write_now()  # the "LLM call" that follows
            s._connect().rollback()  # (the old code left it open: free the lock for the next checks)
            return out
        res, err = in_thread(call)
        open_, free = res if res else (None, None)
        check(f"{name}: error before the commit -> no transaction left open for the next LLM call",
              open_ is False and free is True, f"open={open_} free={free} {err!r}")

    # 2. Wind state: a bad column / unknown outcome no longer leaves the ensure-row INSERT open
    from wind.state import WindStateManager
    wsm = WindStateManager(s._connect)

    def bad_update():
        try:
            wsm.update_state("+1234567890", no_such_column=1)
        except ValueError:
            pass
        a = s._connect().in_transaction
        s._connect().rollback()
        wsm.record_engagement("+1234567891", "no_such_outcome")
        out = a, s._connect().in_transaction, b.can_write_now()
        s._connect().rollback()
        return out
    res, err = in_thread(bad_update)
    check("wind update_state (bad column) and record_engagement (unknown outcome): no transaction left open",
          res == (False, False, True), f"{res} {err!r}")

    # 2b. Fix round 1: a failed first write (any DB error, not only a lock) leaves no transaction open
    def failed_first_write():
        conn = s._connect()
        conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('dup', '1')")
        conn.commit()
        out = []
        for label, fn in (
            ("IntegrityError (execute)", lambda: conn.execute("INSERT INTO system_state (key, value) VALUES ('dup', '2')")),
            ("IntegrityError (executemany)", lambda: conn.executemany(
                "INSERT INTO system_state (key, value) VALUES (?, ?)", [("dup", "3")])),
            ("NOT NULL (execute)", lambda: conn.execute("INSERT INTO system_state (key, value) VALUES ('nn', NULL)")),
        ):
            try:
                fn()
                raised = None
            except sqlite3.DatabaseError as e:
                raised = type(e).__name__
            out.append((label, raised, conn.in_transaction, b.can_write_now()))
            conn.rollback()  # (the old code left it open: free the lock for the next case)
        return out
    res, err = in_thread(failed_first_write)
    for label, raised, open_, free in res or []:
        check(f"failed first write, {label}: raised, no transaction left open, write lock free",
              raised == "IntegrityError" and open_ is False and free is True, f"{raised} open={open_} free={free}")
    check("failed first write cases ran", res is not None and len(res) == 3, repr(err))

    # 3. Consolidation: each LLM call finds no open write transaction (facts, then the summary)
    try:
        from memory.consolidation import MemoryConsolidator
    except Exception as e:  # noqa: BLE001
        check("consolidation importable", False, repr(e))
        return
    conn = s._connect()
    for i in range(6):
        conn.execute("INSERT INTO messages (message_id, direction, content_type, content_text, conversation_id, "
                     "timestamp) VALUES (?, 'inbound', 'text', 'I like tea', '+1234567892', ?)", (f"c-{i}", 1000 + i))
    conn.commit()
    seen = []

    class LLM:
        def generate(self, prompt=None, model=None, **kw):
            seen.append((s._connect().in_transaction, b.can_write_now()))
            if len(seen) == 1:
                text = '[{"category": "preference", "key": "drink", "value": "tea", "confidence": 0.9}]'
            else:
                text = "The user said they like tea and talked about drinks."
            return SimpleNamespace(text=text, error=None)
    cons = MemoryConsolidator(s, LLM(), consolidation_model="m")
    res, err = in_thread(lambda: cons._consolidate_conversation("+1234567892", context_messages=0,
                                                                  compact_batch_size=0, compact_all=True))
    check("consolidation: every LLM call runs with no write transaction held (facts, summary)",
          len(seen) >= 2 and all(st == (False, True) for st in seen), f"{seen} {err!r}")
    archived = conn.execute("SELECT count(*) FROM messages WHERE conversation_id = '+1234567892' AND archived = 1").fetchone()[0]
    check("consolidation still archives the compacted messages", archived == 6, str(archived))

    # 4. Static audit: in every function that writes, nothing slow runs between its first write and its commit
    slow = {"generate", "chat", "enqueue", "post", "sleep", "_get_embedding", "_embed_or_fail", "_send_to_mesh",
            "push_config", "check_mesh_sync", "_translate_text", "_generate_reminder_message"}
    dml = re.compile(r"^\s*(INSERT|UPDATE|DELETE|REPLACE)\b", re.I)
    allowed = {"_bulk_reembed_v15"}  # one-time v15 migration at startup, before any other thread (atomic on purpose)
    offenders = []
    for path in sorted(Path(JOI).rglob("*.py")):
        if "ollama" in path.parts:
            continue
        src = path.read_text()
        for fn in ast.walk(ast.parse(src)):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name in allowed:
                continue
            events = []
            for n in ast.walk(fn):
                if isinstance(n, ast.With) and any(isinstance(i.context_expr, ast.Call) and getattr(
                        i.context_expr.func, "attr", getattr(i.context_expr.func, "id", None)) == "write_txn"
                        for i in n.items):
                    events.append((n.end_lineno + 0.5, "commit"))  # write_txn commits when its block ends
                if isinstance(n, ast.Call) and isinstance(n.func, (ast.Attribute, ast.Name)):
                    attr = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id
                    if attr in ("execute", "executemany") and n.args and isinstance(n.args[0], (ast.Constant, ast.JoinedStr)):
                        text = ast.unparse(n.args[0]).strip("f\"' \n")
                        if dml.match(text):
                            events.append((n.lineno, "write"))
                    elif attr == "commit" or attr == "write_txn":
                        events.append((n.lineno, "commit"))
                    elif attr in slow:
                        events.append((n.lineno, "slow:" + attr))
            events.sort()
            open_ = False
            for _, ev in events:
                if ev == "write":
                    open_ = True
                elif ev == "commit":
                    open_ = False
                elif open_:
                    offenders.append(f"{path.name}:{fn.name}:{ev}")
    check("no function runs LLM/HTTP/sleep between its first write and its commit", not offenders, str(offenders))


# =====================================================================================
def test_recurring_reminder_catch_up():
    """After a long downtime a recurring reminder fires once (its latest occurrence, labelled), the older
    missed ones are skipped and counted, and the next due time is the first future occurrence."""
    from api.scheduler import Scheduler
    now = datetime.now(timezone.utc).replace(microsecond=0)
    due = now - timedelta(days=3, hours=2)  # daily: missed 3 days ago, 2 days ago, yesterday, today 2 h ago
    rem = SimpleNamespace(id=7, conversation_id="+1234567890", title="pills", due_at=due, status="pending",
                          recurrence="1d", snooze_count=0)
    once = SimpleNamespace(id=8, conversation_id="+1234567890", title="call", due_at=now - timedelta(minutes=20),
                           status="pending", recurrence="1d", snooze_count=0)

    class Reminders:
        def __init__(self, due_list):
            self.due, self.fired, self.rescheduled = list(due_list), [], {}

        def get_due(self):
            return list(self.due)

        def mark_fired(self, rid):
            self.fired.append(rid)
            self.due = [r for r in self.due if r.id != rid]

        def reschedule(self, rid, new_due):
            self.rescheduled[rid] = new_due
    sent = []

    def send(**kw):
        sent.append(kw)
        return True
    stored = []
    mem = SimpleNamespace(store_message=lambda **kw: stored.append(kw), update_translated_text=lambda *a: None,
                          get_conversation_tz=lambda cid: "UTC")
    r = Reminders([rem, once])
    s = Scheduler(interval_seconds=60, startup_delay=0)
    s.set_dependencies(
        memory=mem, nonce_store=None, config_push_client=None, hmac_rotator=None, membership_cache=None,
        wind_orchestrator=None, policy_manager=SimpleNamespace(is_privacy_mode=lambda: True), consolidator=None,
        check_fingerprints=lambda: [], get_wind_config=lambda: None, generate_proactive_message=lambda **k: None,
        generate_reminder_message=lambda **k: f"time for {k['title']}", send_to_mesh=send,
        run_auto_ingestion=lambda: None, cleanup_send_caches=lambda: None,
        InboundConversation=lambda type, id: SimpleNamespace(type=type, id=id), reminder_manager=r,
        note_manager=None, message_queue=None, translate_outbound=None, generate_alert_message=None,
        is_mesh_online=lambda: True)
    cap.records.clear()
    s._check_reminders()
    texts = {kw["meta"]["base_text"]: kw for kw in sent}
    p = texts.get("time for pills")
    latest = due + timedelta(days=3)  # today, 2 h ago
    check("recurring after downtime: fired once", len([k for k in sent if k["meta"]["base_text"] == "time for pills"]) == 1,
          str(len(sent)))
    check("recurring after downtime: the label names the latest occurrence (2 h late, its HH:MM)",
          p is not None and p["text"].startswith(
              f"[Delayed {store_mod.duration_label(2 * 3600_000)}: Joi's reminder for {latest:%H:%M},")
          and p["meta"]["due_at_ms"] == int(latest.timestamp() * 1000), p and p["text"][:80])
    nxt = r.rescheduled.get(7)
    check("recurring after downtime: next due is the first future occurrence (tomorrow, same time)",
          nxt == latest + timedelta(days=1) and nxt > now, str(nxt))
    skips = [x for x in cap.records if getattr(x, "action", None) == "reminder_catch_up"]
    check("recurring after downtime: skipped occurrences logged as a count only",
          len(skips) == 1 and getattr(skips[0], "skipped", None) == 3 and getattr(skips[0], "reminder_id", None) == 7
          and no_error_text(skips, "pills"), str([vars(x) for x in skips]))
    o = texts.get("time for call")
    check("one missed occurrence (20 min late): fired with its label, nothing skipped, next = due + 1 day",
          o is not None and o["text"].startswith(f"[Delayed {store_mod.duration_label(20 * 60_000)}:")
          and r.rescheduled.get(8) == once.due_at + timedelta(days=1)
          and not [x for x in skips if getattr(x, "reminder_id", None) == 8], o and o["text"][:40])


# =====================================================================================
def test_graceful_shutdown_45s():
    tree = ast.parse(open(SERVER).read())
    consts = {n.targets[0].id: n.value.value for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1
              and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Constant)}
    check("uvicorn graceful shutdown 45 s (more margin in systemd's 90 s stop window)",
          consts.get("GRACEFUL_SHUTDOWN_SECONDS") == 45, str(consts.get("GRACEFUL_SHUTDOWN_SECONDS")))


for nm, f in [("busy", test_busy_timeout_15s), ("skip", test_locked_is_skipped_and_retried),
              ("10min", test_locked_10_min_exits_78), ("corrupt", test_corruption_exits_78),
              ("immediate", test_read_then_write_immediate), ("batches", test_batches_commit),
              ("llm", test_no_write_transaction_across_llm_call), ("catch_up", test_recurring_reminder_catch_up),
              ("graceful", test_graceful_shutdown_45s)]:
    run(nm, f)

print("FAILS:", fails)
sys.exit(1 if fails else 0)
