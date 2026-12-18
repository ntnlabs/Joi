"""Mesh stops itself when Signal unlinks the device (Task 10): startup, send path, watchdog, exit 78."""
import atexit
import logging
import os
import queue
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
SP = tempfile.mkdtemp(prefix="joi-test-")  # scratch dir for this run (signal-cli config dir, temp files)
atexit.register(shutil.rmtree, SP, True)
sys.path[:0] = [str(REPO / "execution" / "mesh" / "proxy"), str(REPO / "execution")]
if os.environ.get("JOI_TEST_DEPS_MESH"):  # flask, waitress, httpx, python-json-logger, from pip --target (see run_all.sh)
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_MESH"])

fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


try:
    from outbound import OutboundQueue  # noqa: E402
    import jsonrpc_stdio  # noqa: E402
    import signal_worker as sw  # noqa: E402
except Exception as exc:
    print(f"BAD import: {type(exc).__name__}: {exc}")
    sys.exit(1)

SECRET_TEXT = "very private message text 4711"
ACCOUNT = "+1000000000"  # mesh's own number (SIGNAL_ACCOUNT)
OTHER = "+1999999999"  # another account signal-cli might list
PEER = "+1234567890"
NUMBERS = (ACCOUNT, OTHER, ACCOUNT[1:], OTHER[1:])
CRITICAL_TEXT = "Signal device unlinked; re-link required (sysprep/mesh/stage2.md section 7)"
ACCOUNT_MISSING = {"code": -32602, "message": "Specified account does not exist"}
TRANSIENT_ERROR = {"code": -5, "message": "Rate limit exceeded"}  # not in the failed codes: retried


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.blobs = []
        self.records = []

    def emit(self, record):
        self.blobs.append(record.getMessage() + " " + repr(record.__dict__))
        self.records.append(record)


capture = LogCapture()
for h in logging.getLogger().handlers:
    h.setLevel(logging.CRITICAL + 1)
logging.getLogger().addHandler(capture)
logging.getLogger().setLevel(logging.DEBUG)


def criticals(start):
    return [r for r in capture.records[start:] if r.levelno >= logging.CRITICAL]


def actions(start, action):
    return [r for r in capture.records[start:] if getattr(r, "action", None) == action]


def numbers_logged(start):
    return [b[:200] for b in capture.blobs[start:] if any(n in b for n in NUMBERS)]


def wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


def lock_count():
    """How often the calling thread holds _rpc_lock right now (0: not held by it)."""
    r = repr(sw._rpc_lock)
    owner = int(re.search(r"owner=(\d+)", r).group(1))
    count = int(re.search(r"count=(\d+)", r).group(1))
    return count if owner == threading.get_ident() else 0


def call_route(body):
    """Call the outbound route directly (bypasses the HMAC before_request hook, like test_outbound_queue)."""
    with sw.flask_app.test_request_context("/api/v1/message/outbound", method="POST", json=body):
        rv = sw.send_outbound()
    resp, code = rv if isinstance(rv, tuple) else (rv, rv.status_code)
    return code, resp.get_json()


def out_body(mid):
    return {"message_id": mid, "recipient": {"transport_id": PEER}, "content": {"text": f"{mid} {SECRET_TEXT}"}}


# ---------- fakes ----------

class FakeRpc:
    """Stand-in for signal-cli's JSON-RPC client. health_check is the real one, over this fake transport."""
    health_check = jsonrpc_stdio.JsonRpcStdioClient.health_check

    def __init__(self, accounts=(ACCOUNT,), sync_error=None, send_errors=(), send_error_always=None):
        self.accounts = list(accounts)  # numbers listAccounts answers with; [] = unlinked
        self.list_answers = []  # overrides for the next listAccounts calls: a dict to return or an exception
        self.sync_error = sync_error
        self.send_errors = list(send_errors)  # errors for the next sends, then send_error_always / success
        self.send_error_always = send_error_always
        self.send_gate = None  # an Event a send waits for (so the test can queue several messages first)
        self.calls = []  # (method, thread name, _rpc_lock count held by the caller, shutting_down at call)
        self.close_calls = []
        self.notifications = queue.Queue()
        self.pop_timeouts = []
        self.alive = True
        self._ts = 1700000000000

    def call(self, method, params, timeout=15.0):
        self.calls.append((method, threading.current_thread().name, lock_count(), sw._shutting_down.is_set()))
        if method == "listAccounts":
            if self.list_answers:
                answer = self.list_answers.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                return answer
            return {"jsonrpc": "2.0", "id": 1, "result": [{"number": n} for n in self.accounts]}
        if method == "sendSyncRequest":
            return {"error": self.sync_error} if self.sync_error else {"result": {}}
        if method == "send":
            if self.send_gate is not None:
                self.send_gate.wait(5)
            err = self.send_errors.pop(0) if self.send_errors else self.send_error_always
            if err is not None:
                return {"jsonrpc": "2.0", "id": 2, "error": err}
            self._ts += 1
            return {"result": {"timestamp": self._ts, "results": [{"type": "SUCCESS"}]}}
        return {"result": {}}

    def methods(self, name):
        return [c for c in self.calls if c[0] == name]

    def pop_notification(self, timeout=0.0):
        self.pop_timeouts.append(timeout)
        try:
            return self.notifications.get(timeout=timeout)
        except queue.Empty:
            return None

    def is_alive(self):
        return self.alive

    def get_pid(self):
        return 4242

    def close(self, timeout=3.0):
        self.close_calls.append((timeout, time.monotonic()))
        self.alive = False


class FakeJoi:
    """post_to_joi stand-in: takes every push."""
    def __init__(self):
        self.calls = []  # (path, payload, monotonic)
        self.lock = threading.Lock()

    def __call__(self, path, payload, timeout, conversation_id=None):
        with self.lock:
            self.calls.append((path, payload, time.monotonic()))
        return "ok"

    def lifecycle(self):
        """shutting_down pushes (Task 14: signal-cli's bring-up also pushes "up", checked elsewhere)."""
        return [c[1] for c in self.calls if c[0] == sw.LIFECYCLE_PATH and c[1].get("event") != "up"]

    def status(self, state=None):
        return [c[1] for c in self.calls if c[0] == sw.STATUS_PATH and (state is None or c[1].get("state") == state)]


class FakeClock:
    """Outbound queue clock: a retry delay passes at once."""
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += max(seconds, 0)
        time.sleep(0.002)


class PermissivePolicy:
    def evaluate_inbound(self, payload):
        return types.SimpleNamespace(allowed=True, store_only=False, reason="")

    def update_from_config(self, config):  # Task 14: Joi's config push now happens in every run
        pass

    def knows_conversation(self, payload):
        return True

    def is_owner(self, sender):
        return False

    def get_bot_name(self):
        return ""

    def get_group_names(self, group_id):
        return []


class TestTimeout(BaseException):
    pass


def _ignore(signum, frame):
    pass


def _alarm(signum, frame):
    raise TestTimeout()


ORIG = {name: getattr(sw, name) for name in (
    "_start_signal_cli", "run_http_server", "_watchdog_loop", "post_to_joi", "_joi_alive",
    "forward_to_joi", "MeshPolicy", "_restart_signal_cli", "WATCHDOG_INTERVAL_SECONDS", "BACKLOG_SETTLE_SECONDS")}


def fresh_state(outbound_queue=None):
    sw._outbound_queue = outbound_queue or OutboundQueue()
    sw._shutting_down = threading.Event()
    sw._exit_now = threading.Event()
    sw._shutdown_started = threading.Lock()
    sw._outbound_accept_lock = threading.Lock()
    sw._status_notifier = None
    sw._rpc_healthy = True
    sw._account = ACCOUNT
    sw._shutdown_reason = "stop"
    sw._exit_code = 0
    # Task 14: signal-cli starts on Joi's config push (see push_config_from_joi)
    sw._rpc = None
    sw._cli_lock = threading.Lock()
    sw._cli_state = "stopped"
    sw._cli_worker = None
    sw._cli_want = None
    sw._cli_pauses = 0
    sw._up_pending = True


def push_config_from_joi():
    """Task 14: signal-cli starts only after Joi's config push. Calls the route directly (bypasses
    the HMAC hook, like call_route), once main() is up."""
    wait_for(lambda: sw._status_notifier is not None and sw._outbound_queue._thread is not None, 5)
    with sw.flask_app.test_request_context("/config/sync", method="POST", json={
            "identity": {}, "outage_ms": 0, "backlog_drop_after_ms": 15 * 60 * 1000}):
        sw.config_sync()


def watchdog_threads():
    return [t for t in threading.enumerate() if "_watchdog_loop" in t.name]


def run_main(rpc, joi, driver, alarm_seconds=10, watchdog_interval=None, restarts=None, outbound_queue=None):
    """Run the real main() in the main thread with stubs; `driver` runs in a helper thread after
    Joi's config push (which starts signal-cli, Task 14).

    watchdog_interval: run the real watchdog loop with this interval (else it is stubbed out);
    restarts: a list the stubbed _restart_signal_cli appends to.
    """
    fresh_state(outbound_queue)
    sw.BACKLOG_SETTLE_SECONDS = 0.05
    sw._start_signal_cli = lambda: rpc
    sw.run_http_server = lambda *a, **k: None
    if watchdog_interval is None:
        sw._watchdog_loop = lambda: None
    else:
        sw.WATCHDOG_INTERVAL_SECONDS = watchdog_interval
        sw._config_state.is_hmac_configured = lambda: False  # no Joi staleness flush in these runs
    sw._restart_signal_cli = lambda: (restarts.append(time.monotonic()) if restarts is not None else None) or True
    sw.post_to_joi = joi
    sw._joi_alive = lambda: True
    sw.forward_to_joi = lambda payload: None
    sw.MeshPolicy = PermissivePolicy
    os.environ.update({"SIGNAL_ACCOUNT": ACCOUNT, "SIGNAL_CLI_BIN": sys.executable, "SIGNAL_CLI_CONFIG_DIR": SP})
    os.environ.pop("MESH_SIGNAL_POLL_SECONDS", None)
    signal.signal(signal.SIGTERM, _ignore)  # if main() installs nothing, a SIGTERM must not kill the test
    signal.signal(signal.SIGALRM, _alarm)
    result = {}
    t = threading.Thread(target=lambda: (push_config_from_joi(), driver()), daemon=True)
    signal.alarm(alarm_seconds)
    result["start"] = time.monotonic()
    try:
        t.start()
        sw.main()
        result["returned"] = True
    except TestTimeout:
        result["timeout"] = True
    except BaseException as exc:  # noqa: BLE001
        result["exc"] = type(exc).__name__
        result["exc_obj"] = exc
    finally:
        signal.alarm(0)
    result["end"] = time.monotonic()
    result["code"] = result["exc_obj"].code if isinstance(result.get("exc_obj"), SystemExit) else None
    result["reason"] = getattr(sw, "_shutdown_reason", None)
    t.join(5)
    # a watchdog left running would act on the next test's state: it must end before the next fresh_state()
    sw._shutting_down.set()
    for w in watchdog_threads():
        w.join(3)
    if sw._cli_worker is not None:
        sw._cli_worker.join(5)
    result["watchdog_left"] = len(watchdog_threads())
    signal.signal(signal.SIGTERM, _ignore)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if sw._status_notifier is not None:
        sw._status_notifier.stop()
    sw._outbound_queue.stop()
    sw._config_state.__dict__.pop("is_hmac_configured", None)
    for name, val in ORIG.items():
        setattr(sw, name, val)
    return result


def stop_for_unlink(source):
    fn = getattr(sw, "_stop_for_unlink", None)
    if fn is not None:
        fn(source)


def sigterm_if_still_running(wait_pred, timeout):
    """Wait for `wait_pred`; if mesh did not stop by itself, stop it so the run ends (RED runs)."""
    wait_for(wait_pred, timeout)
    if not sw._shutting_down.is_set():
        os.kill(os.getpid(), signal.SIGTERM)


# ---------- helpers ----------

def test_account_present():
    fn = getattr(sw, "_account_present", None)
    if fn is None:
        check("_account_present exists", False)
        return
    cases = [
        ({"result": [{"number": ACCOUNT}]}, True, "listed"),
        ({"result": [{"number": OTHER}, {"number": ACCOUNT}]}, True, "listed among others"),
        ({"result": []}, False, "empty list (the unlink symptom)"),
        ({"result": [{"number": OTHER}]}, False, "only another account"),
        ({"result": ["x", None, {"uuid": "u"}]}, False, "entries without a number"),
        ({"result": {"number": ACCOUNT}}, True, "not a list: proves nothing"),
        ({}, True, "no result: proves nothing"),
    ]
    for result, want, name in cases:
        got = fn(result, ACCOUNT)
        check(f"_account_present: {name} -> {want}", got is want, got)


def test_send_classification_unit():
    """_send_queued_item's answer for the account error vs other -32602s (no stop: number still listed)."""
    saved = sw._rpc
    fresh_state()
    try:
        item = {"message_id": "u1", "conversation_id": PEER, "recipient_id": PEER,
                "payload": {"account": ACCOUNT, "message": "x", "recipients": [PEER]}}
        for err, want, name in [
            (ACCOUNT_MISSING, ("transient", None, "account_missing"), "account does not exist -> transient"),
            ({"code": -32602, "message": "SPECIFIED ACCOUNT DOES NOT EXIST"}, ("transient", None, "account_missing"),
             "match is case-insensitive"),
            ({"code": -32602, "message": "Invalid group id"}, ("failed", None, "rpc_error_-32602"),
             "other -32602 -> failed (unchanged)"),
            ({"code": -32602}, ("failed", None, "rpc_error_-32602"), "-32602 without a message -> failed"),
            ({"code": -1, "message": "Specified account does not exist"}, ("failed", None, "rpc_error_-1"),
             "same text, other code -> unchanged"),
            (TRANSIENT_ERROR, ("transient", None, "rpc_error_-5"), "other codes unchanged"),
        ]:
            rpc = FakeRpc(send_errors=[err])
            sw._rpc = rpc
            got = sw._send_queued_item(item)
            check(f"classify: {name}", got == want, got)
            confirms = rpc.methods("listAccounts")
            if want[2] == "account_missing":
                check(f"classify: {name}: one confirming listAccounts, after the send released _rpc_lock",
                      len(confirms) == 1 and confirms[0][2] == 1, confirms)
            else:
                check(f"classify: {name}: no listAccounts", confirms == [], confirms)
        check("classify: number still listed -> no stop", not sw._shutting_down.is_set())
    finally:
        sw._rpc = saved


def test_real_health_check():
    """The real JsonRpcStdioClient.health_check against a child process that answers like signal-cli."""
    import inspect
    sig = inspect.signature(jsonrpc_stdio.JsonRpcStdioClient.health_check)
    check("health_check(method, timeout, expected_account=None)",
          "expected_account" in sig.parameters and sig.parameters["expected_account"].default is None, str(sig))
    child = (
        "import json, sys\n"
        "mode = sys.argv[1]\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    sys.stderr.write('req ' + req['method'] + '\\n'); sys.stderr.flush()\n"
        "    if mode == 'silent':\n"
        "        continue\n"
        "    if mode == 'error':\n"
        "        resp = {'jsonrpc': '2.0', 'id': req['id'], 'error': {'code': -1, 'message': 'x'}}\n"
        "    else:\n"
        f"        nums = {{'linked': ['{ACCOUNT}'], 'unlinked': [], 'other': ['{OTHER}']}}[mode]\n"
        "        resp = {'jsonrpc': '2.0', 'id': req['id'], 'result': [{'number': n} for n in nums]}\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n'); sys.stdout.flush()\n"
    )
    clients = []

    def client(mode):
        c = jsonrpc_stdio.JsonRpcStdioClient([sys.executable, "-I", "-c", child, mode])
        clients.append(c)
        return c

    def hc(c, **kw):
        try:
            return c.health_check(**kw)
        except TypeError as exc:
            return f"TypeError: {exc}"

    try:
        c = client("linked")
        check("real health_check: number listed -> 'ok'", hc(c, timeout=5, expected_account=ACCOUNT) == "ok")
        check("real health_check: no expectation -> 'ok'", hc(c, timeout=5) == "ok")
        c = client("unlinked")
        check("real health_check: empty list -> 'unlinked'",
              hc(c, timeout=5, expected_account=ACCOUNT) == "unlinked")
        check("real health_check: empty list, no expectation -> 'ok' (today's meaning)", hc(c, timeout=5) == "ok")
        c = client("other")
        check("real health_check: only another number -> 'unlinked'",
              hc(c, timeout=5, expected_account=ACCOUNT) == "unlinked")
        c = client("error")
        check("real health_check: error answer -> 'unresponsive'",
              hc(c, timeout=5, expected_account=ACCOUNT) == "unresponsive")
        c = client("silent")
        check("real health_check: no answer (timeout) -> 'unresponsive'",
              hc(c, timeout=0.3, expected_account=ACCOUNT) == "unresponsive")
        c = client("linked")
        c.close(timeout=2)
        wait_for(lambda: not c.is_alive(), 2)
        check("real health_check: dead process -> 'unresponsive'",
              hc(c, timeout=5, expected_account=ACCOUNT) == "unresponsive")
        c = client("unlinked")
        for _ in range(3):
            hc(c, timeout=5, expected_account=ACCOUNT)
        wait_for(lambda: c._stderr_summary().count("req ") >= 3, 2)
        time.sleep(0.1)
        check("real health_check: exactly one RPC per call", c._stderr_summary().count("req listAccounts") == 3,
              c._stderr_summary())
    finally:
        for c in clients:
            c.close(timeout=1)


def test_service_file():
    text = open(str(REPO / "execution/mesh/proxy/systemd/mesh-signal-worker.service")).read()
    lines = [ln.strip() for ln in text.splitlines()]
    check("service: RestartPreventExitStatus=78", "RestartPreventExitStatus=78" in lines)
    check("service: Restart=always, KillMode=mixed, TimeoutStopSec=60 kept",
          all(x in lines for x in ("Restart=always", "KillMode=mixed", "TimeoutStopSec=60")))
    check("constant: exit code 78", getattr(sw, "UNLINKED_EXIT_CODE", None) == 78)


# ---------- startup ----------

def test_startup_missing_account_exits_78():
    for accounts, name in (([], "empty list"), ([OTHER], "only another account")):
        rpc = FakeRpc(accounts=accounts)
        n0 = len(capture.records)
        res = run_main(rpc, FakeJoi(), lambda: None, alarm_seconds=5)
        crit = criticals(n0)
        check(f"startup ({name}): SystemExit(78)", res.get("code") == 78, res.get("exc_obj"))
        check(f"startup ({name}): signal-cli closed exactly once, with 15 s",
              [c[0] for c in rpc.close_calls] == [15.0], rpc.close_calls)
        check(f"startup ({name}): one CRITICAL line, exact text, source startup",
              len(crit) == 1 and crit[0].getMessage() == CRITICAL_TEXT
              and getattr(crit[0], "source", None) == "startup" and getattr(crit[0], "action", None) == "signal_unlinked",
              [(r.getMessage(), getattr(r, "source", None)) for r in crit])
        check(f"startup ({name}): stops before the server test, nothing sent",
              rpc.methods("sendSyncRequest") == [] and rpc.methods("send") == [])
        check(f"startup ({name}): accounts counted, numbers never logged", not numbers_logged(n0)
              and any(getattr(r, "accounts_registered", None) == len(accounts) for r in capture.records[n0:]),
              numbers_logged(n0)[:1])


def test_startup_sync_account_missing_exits_78():
    rpc = FakeRpc(sync_error=ACCOUNT_MISSING)
    n0 = len(capture.records)
    res = run_main(rpc, FakeJoi(), lambda: None, alarm_seconds=5)
    crit = criticals(n0)
    check("startup sync: 'account does not exist' -> SystemExit(78)", res.get("code") == 78, res.get("exc_obj"))
    check("startup sync: signal-cli closed exactly once, with 15 s", [c[0] for c in rpc.close_calls] == [15.0],
          rpc.close_calls)
    check("startup sync: one CRITICAL line, source startup",
          len(crit) == 1 and crit[0].getMessage() == CRITICAL_TEXT and getattr(crit[0], "source", None) == "startup",
          [(r.getMessage(), getattr(r, "source", None)) for r in crit])
    check("startup sync: nothing sent", rpc.methods("send") == [])

    # control: a linked device's usual answer, and any other server-test error, do not stop mesh
    for err, name in (({"code": -1, "message": "This is not a primary device"}, "not a primary device"),
                      ({"code": -3, "message": f"network down {ACCOUNT}"}, "other error")):
        rpc = FakeRpc(sync_error=err)
        n0 = len(capture.records)
        res = run_main(rpc, FakeJoi(), lambda: (wait_for(lambda: rpc.pop_timeouts, 3),
                                                 os.kill(os.getpid(), signal.SIGTERM)), alarm_seconds=5)
        check(f"startup sync control ({name}): keeps running, normal stop",
              res.get("returned") is True and criticals(n0) == [], res)
        check(f"startup sync control ({name}): error text not logged", not numbers_logged(n0), numbers_logged(n0)[:1])


# ---------- send path ----------

def test_send_account_missing_confirmed_stops():
    rpc = FakeRpc(send_error_always=ACCOUNT_MISSING)
    rpc.send_gate = threading.Event()
    joi = FakeJoi()
    ev = {}

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        rpc.accounts = []  # Signal unlinked the device: listAccounts no longer lists the number
        ev["codes"] = [call_route(out_body(m))[0] for m in ("m1", "m2")]
        ev["t_send"] = time.monotonic()
        rpc.send_gate.set()
        sigterm_if_still_running(sw._shutting_down.is_set, 3)

    n0 = len(capture.records)
    res = run_main(rpc, joi, driver)
    lc = joi.lifecycle()
    crit = criticals(n0)
    sends, lists = rpc.methods("send"), rpc.methods("listAccounts")
    check("send confirmed: both queued", ev.get("codes") == [202, 202], ev.get("codes"))
    check("test_send_account_missing_confirmed_stops: exit 78", res.get("code") == 78, res.get("exc_obj") or res)
    check("send confirmed: lifecycle reason signal_unlinked, both ids unsent",
          lc == [{"event": "shutting_down", "epoch": sw._outbound_epoch, "unsent": ["m1", "m2"],
                  "reason": "signal_unlinked"}], lc)
    check("send confirmed: no status push for the held messages (never failed)", joi.status() == [], joi.status())
    check("send confirmed: one CRITICAL line, source send",
          len(crit) == 1 and crit[0].getMessage() == CRITICAL_TEXT and getattr(crit[0], "source", None) == "send",
          [(r.getMessage(), getattr(r, "source", None)) for r in crit])
    check("send confirmed: one send only (none after the stop began)", len(sends) == 1, sends)
    check("send confirmed: one confirming listAccounts after the startup one", len(lists) == 2, lists)
    if len(lists) == 2 and sends:
        check("send confirmed: the send held _rpc_lock once", sends[0][2] == 1, sends[0])
        check("send confirmed: confirm by the sender thread, taking _rpc_lock itself (not inside the send's hold)",
              lists[1][1] == "outbound-sender" and lists[1][2] == 1, lists[1])
    check("send confirmed: signal-cli closed exactly once, with 15 s", [c[0] for c in rpc.close_calls] == [15.0],
          rpc.close_calls)
    if "t_send" in ev:
        el = res["end"] - ev["t_send"]
        check("send confirmed: no 20 s flush wait (nothing can be sent), no deadlock", el < 2.5, f"{el:.2f}s")
    check("send confirmed: no number in logs", not numbers_logged(n0), numbers_logged(n0)[:1])


def test_send_account_missing_not_confirmed_keeps_running():
    """Review Focus 6: one odd answer must not stop mesh; only listAccounts missing the number does."""
    cases = [
        ("number still listed", None, "account_missing_unconfirmed"),
        ("check answers an error", {"error": {"code": -1, "message": f"boom {ACCOUNT}"}}, None),
        ("check raises", RuntimeError(f"Timeout waiting for JSON-RPC response: listAccounts. stderr: {ACCOUNT}"), None),
    ]
    for name, check_answer, action in cases:
        rpc = FakeRpc(send_errors=[ACCOUNT_MISSING])  # the second attempt goes through
        joi = FakeJoi()
        fc = FakeClock()
        ev = {}

        def driver():
            wait_for(lambda: rpc.pop_timeouts, 5)
            if check_answer is not None:
                rpc.list_answers = [check_answer]
            ev["code"] = call_route(out_body("m1"))[0]
            ev["sent"] = wait_for(lambda: joi.status("sent"), 3)
            ev["stopping_when_sent"] = sw._shutting_down.is_set()
            os.kill(os.getpid(), signal.SIGTERM)

        n0 = len(capture.records)
        res = run_main(rpc, joi, driver, outbound_queue=OutboundQueue(clock=fc.now, sleep=fc.sleep))
        lists = rpc.methods("listAccounts")
        lc = joi.lifecycle()
        check(f"not confirmed ({name}): one confirming listAccounts by the sender",
              len(lists) == 2 and lists[1][1] == "outbound-sender" and lists[1][2] == 1, lists)
        check(f"not confirmed ({name}): no stop, the retry sent it",
              ev.get("sent") is True and ev.get("stopping_when_sent") is False and len(rpc.methods("send")) == 2,
              (ev, len(rpc.methods("send"))))
        check(f"not confirmed ({name}): never failed", joi.status("failed") == [], joi.status())
        check(f"not confirmed ({name}): no CRITICAL line", criticals(n0) == [],
              [r.getMessage() for r in criticals(n0)])
        check(f"not confirmed ({name}): SIGTERM later -> normal stop, reason stop",
              res.get("returned") is True and lc == [{"event": "shutting_down", "epoch": sw._outbound_epoch,
                                                      "unsent": [], "reason": "stop"}], (res.get("exc"), lc))
        warns = [r for r in capture.records[n0:] if getattr(r, "action", None) in
                 ("account_missing_unconfirmed", "account_check_failed")]
        check(f"not confirmed ({name}): warning names the message id only",
              len(warns) == 1 and warns[0].levelno == logging.WARNING and getattr(warns[0], "message_id", None) == "m1"
              and (action is None or warns[0].action == action), [(r.getMessage(), r.__dict__.get("action"))
                                                                   for r in warns])
        check(f"not confirmed ({name}): no number or signal-cli text in logs", not numbers_logged(n0),
              numbers_logged(n0)[:1])


def test_other_32602_still_failed():
    rpc = FakeRpc(send_errors=[{"code": -32602, "message": "Invalid group id"}])
    joi = FakeJoi()
    ev = {}

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        ev["m1"] = call_route(out_body("m1"))[0]
        wait_for(lambda: joi.status("failed"), 3)
        ev["m2"] = call_route(out_body("m2"))[0]
        wait_for(lambda: joi.status("sent"), 3)
        os.kill(os.getpid(), signal.SIGTERM)

    n0 = len(capture.records)
    res = run_main(rpc, joi, driver)
    failed = joi.status("failed")
    check("test_other_32602_still_failed: failed with rpc_error_-32602",
          [(p["message_id"], p["reason"]) for p in failed] == [("m1", "rpc_error_-32602")], failed)
    check("other -32602: no confirming listAccounts", len(rpc.methods("listAccounts")) == 1, rpc.methods("listAccounts"))
    check("other -32602: mesh keeps running (next message sent)",
          [p["message_id"] for p in joi.status("sent")] == ["m2"], joi.status())
    check("other -32602: no CRITICAL, normal stop", criticals(n0) == [] and res.get("returned") is True, res)


# ---------- watchdog ----------

def test_watchdog_unlinked_stops_without_restart():
    rpc = FakeRpc(send_error_always=TRANSIENT_ERROR)  # messages stay queued (retried), never sent
    joi = FakeJoi()
    restarts = []
    ev = {}

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        ev["codes"] = [call_route(out_body(m))[0] for m in ("m1", "m2")]
        wait_for(lambda: rpc.methods("send"), 3)
        wait_for(lambda: len([c for c in rpc.methods("listAccounts") if "_watchdog_loop" in c[1]]) >= 2, 3)
        ev["t_unlink"] = time.monotonic()
        rpc.accounts = []  # Signal unlinked the device
        sigterm_if_still_running(sw._shutting_down.is_set, 3)

    n0 = len(capture.records)
    res = run_main(rpc, joi, driver, watchdog_interval=0.1, restarts=restarts)
    lc = joi.lifecycle()
    crit = criticals(n0)
    wd_lists = [c for c in rpc.methods("listAccounts") if "_watchdog_loop" in c[1]]
    healthy_cycles = [r for r in capture.records[n0:] if r.getMessage() == "Watchdog: signal-cli healthy"]
    check("watchdog unlinked: both queued", ev.get("codes") == [202, 202], ev.get("codes"))
    check("test_watchdog_unlinked_stops_without_restart: exit 78", res.get("code") == 78, res.get("exc_obj") or res)
    check("watchdog unlinked: signal-cli never restarted", restarts == [], len(restarts))
    check("watchdog unlinked: lifecycle reason signal_unlinked, held messages unsent",
          lc == [{"event": "shutting_down", "epoch": sw._outbound_epoch, "unsent": ["m1", "m2"],
                  "reason": "signal_unlinked"}], lc)
    check("watchdog unlinked: held messages never failed", joi.status("failed") == [], joi.status())
    check("watchdog unlinked: one CRITICAL line, source watchdog",
          len(crit) == 1 and crit[0].getMessage() == CRITICAL_TEXT and getattr(crit[0], "source", None) == "watchdog",
          [(r.getMessage(), getattr(r, "source", None)) for r in crit])
    check("watchdog unlinked: one listAccounts per cycle (healthy cycles + the unlinked one)",
          len(healthy_cycles) >= 2 and len(wd_lists) == len(healthy_cycles) + 1,
          f"listAccounts={len(wd_lists)} healthy={len(healthy_cycles)}")
    check("watchdog unlinked: health check under _rpc_lock", all(c[2] == 1 for c in wd_lists), wd_lists[:2])
    check("watchdog unlinked: no send once the stop began", all(not c[3] for c in rpc.methods("send")),
          rpc.methods("send"))
    check("watchdog unlinked: watchdog loop ended", res.get("watchdog_left") == 0, res.get("watchdog_left"))
    check("watchdog unlinked: signal-cli closed exactly once, with 15 s", [c[0] for c in rpc.close_calls] == [15.0],
          rpc.close_calls)
    if "t_unlink" in ev:
        el = res["end"] - ev["t_unlink"]
        check("watchdog unlinked: stopped promptly (no 20 s flush wait)", el < 2.5, f"{el:.2f}s")
    check("watchdog unlinked: no number in logs", not numbers_logged(n0), numbers_logged(n0)[:1])


def test_watchdog_unresponsive_restarts():
    rpc = FakeRpc()
    joi = FakeJoi()
    restarts = []
    ev = {}

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        rpc.list_answers = [{"error": {"code": -1, "message": "x"}},
                            RuntimeError("Timeout waiting for JSON-RPC response: listAccounts")]
        ev["restarted"] = wait_for(lambda: len(restarts) >= 2, 3)
        ev["stopping_then"] = sw._shutting_down.is_set()
        os.kill(os.getpid(), signal.SIGTERM)

    n0 = len(capture.records)
    res = run_main(rpc, joi, driver, watchdog_interval=0.1, restarts=restarts)
    check("test_watchdog_unresponsive_restarts: error and timeout each restart signal-cli",
          ev.get("restarted") is True and ev.get("stopping_then") is False, (ev, len(restarts)))
    check("watchdog unresponsive: no CRITICAL line, no unlink stop", criticals(n0) == [] and res.get("code") is None,
          [r.getMessage() for r in criticals(n0)])
    check("watchdog unresponsive: SIGTERM -> normal stop, reason stop",
          res.get("returned") is True and joi.lifecycle() == [{"event": "shutting_down", "epoch": sw._outbound_epoch,
                                                               "unsent": [], "reason": "stop"}],
          (res.get("exc"), joi.lifecycle()))


# ---------- once per process ----------

def test_second_detection_one_critical_line():
    rpc = FakeRpc(send_error_always=ACCOUNT_MISSING)
    joi = FakeJoi()
    shutdown_runs = []
    orig_graceful = sw._graceful_shutdown

    def counting(*args):
        shutdown_runs.append(threading.current_thread().name)
        orig_graceful(*args)

    sw._graceful_shutdown = counting

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        rpc.accounts = []
        call_route(out_body("m1"))
        sigterm_if_still_running(sw._shutting_down.is_set, 3)
        # every later detection, and a SIGTERM, does nothing more
        stop_for_unlink("watchdog")
        stop_for_unlink("send")
        stop_for_unlink("startup")
        os.kill(os.getpid(), signal.SIGTERM)

    n0 = len(capture.records)
    try:
        res = run_main(rpc, joi, driver)
    finally:
        sw._graceful_shutdown = orig_graceful
    crit = criticals(n0)
    check("test_second_detection_one_critical_line: one CRITICAL line",
          len(crit) == 1 and getattr(crit[0], "source", None) == "send",
          [(r.getMessage(), getattr(r, "source", None)) for r in crit])
    check("second detection: one shutdown, one lifecycle push", len(shutdown_runs) == 1 and len(joi.lifecycle()) == 1,
          (shutdown_runs, joi.lifecycle()))
    check("second detection: still exit 78, reason signal_unlinked",
          res.get("code") == 78 and joi.lifecycle()[:1] and joi.lifecycle()[0].get("reason") == "signal_unlinked",
          (res.get("exc_obj"), joi.lifecycle()))


def test_sigterm_stop_reason_stop_exit_unchanged():
    rpc = FakeRpc()
    joi = FakeJoi()
    ev = {}

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        ev["m1"] = call_route(out_body("m1"))[0]
        wait_for(lambda: joi.status("sent"), 3)
        os.kill(os.getpid(), signal.SIGTERM)
        wait_for(sw._shutting_down.is_set, 2)
        stop_for_unlink("watchdog")  # a late detection while a SIGTERM stop is under way changes nothing

    n0 = len(capture.records)
    res = run_main(rpc, joi, driver)
    check("test_sigterm_stop_reason_stop_exit_unchanged: main returns (exit unchanged)",
          res.get("returned") is True and res.get("code") is None and getattr(sw, "_exit_code", 0) == 0, res)
    check("sigterm: lifecycle reason stop",
          joi.lifecycle() == [{"event": "shutting_down", "epoch": sw._outbound_epoch, "unsent": [], "reason": "stop"}],
          joi.lifecycle())
    check("sigterm: no CRITICAL line, even with a late detection", criticals(n0) == [],
          [r.getMessage() for r in criticals(n0)])
    check("sigterm: m1 sent before the stop", [p["message_id"] for p in joi.status("sent")] == ["m1"], joi.status())
    check("sigterm: signal-cli closed exactly once, with 15 s", [c[0] for c in rpc.close_calls] == [15.0],
          rpc.close_calls)


TESTS = [
    test_account_present,
    test_send_classification_unit,
    test_real_health_check,
    test_service_file,
    test_startup_missing_account_exits_78,
    test_startup_sync_account_missing_exits_78,
    test_send_account_missing_confirmed_stops,
    test_send_account_missing_not_confirmed_keeps_running,
    test_other_32602_still_failed,
    test_watchdog_unlinked_stops_without_restart,
    test_watchdog_unresponsive_restarts,
    test_second_detection_one_critical_line,
    test_sigterm_stop_reason_stop_exit_unchanged,
]

for t in TESTS:
    try:
        t()
    except BaseException as exc:  # noqa: BLE001
        fails += 1
        print(f"BAD {t.__name__} raised {type(exc).__name__}: {exc}")


def test_no_phone_numbers_in_logs():
    """Over every run above: mesh's own number, the other listed account, never in a log record."""
    leaked = numbers_logged(0)
    check("test_no_phone_numbers_in_logs", not leaked, leaked[:2])
    crit = [r for r in capture.records if r.levelno >= logging.CRITICAL]
    standard = set(logging.LogRecord("x", logging.INFO, "x", 1, "x", (), None).__dict__) | {"message", "asctime"}
    extras = [sorted(set(r.__dict__) - standard) for r in crit]
    check("CRITICAL lines: the fixed text, extra data only source and action",
          crit and all(r.getMessage() == CRITICAL_TEXT for r in crit)
          and all(e == ["action", "source"] for e in extras), extras[:2])
    text = [b for b in capture.blobs if SECRET_TEXT in b]
    check("privacy: message text never logged", not text, text[:1])


test_no_phone_numbers_in_logs()

print(f"\n{fails} failure(s)")
sys.exit(fails)
