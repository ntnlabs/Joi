"""Mesh graceful shutdown (Task 3): SIGTERM handler, queue flush, Joi notify, signal-cli close."""
import atexit
import logging
import os
import queue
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
    from outbound import OutboundQueue, StatusNotifier  # noqa: E402
    import jsonrpc_stdio  # noqa: E402
    import forwarder  # noqa: E402
    import signal_worker as sw  # noqa: E402
except Exception as exc:
    print(f"BAD import: {type(exc).__name__}: {exc}")
    sys.exit(1)

SECRET_TEXT = "very private message text 4711"
ACCOUNT = "+1000000000"
PEER = "+1234567890"


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.blobs = []
        self.records = []

    def emit(self, record):
        self.blobs.append(record.getMessage() + " " + repr(record.__dict__))
        self.records.append(record)


def actions(start, action):
    return [r for r in capture.records[start:] if getattr(r, "action", None) == action]


capture = LogCapture()
for h in logging.getLogger().handlers:
    h.setLevel(logging.CRITICAL + 1)
logging.getLogger().addHandler(capture)
logging.getLogger().setLevel(logging.DEBUG)


def wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


def call_route(body):
    """Call the outbound route directly (bypasses the HMAC before_request hook, like test_outbound_queue)."""
    with sw.flask_app.test_request_context("/api/v1/message/outbound", method="POST", json=body):
        rv = sw.send_outbound()
    resp, code = rv if isinstance(rv, tuple) else (rv, rv.status_code)
    return code, resp.get_json()


def out_body(mid):
    return {"message_id": mid, "recipient": {"transport_id": PEER}, "content": {"text": f"{mid} {SECRET_TEXT}"}}


def inbound(guid):
    return {"method": "receive", "params": {"envelope": {
        "sourceNumber": PEER, "timestamp": 1700000000000, "serverGuid": guid,
        "dataMessage": {"message": f"hello {SECRET_TEXT}"}}}}


# ---------- fakes ----------

class FakeRpc:
    """Stand-in for JsonRpcStdioClient: answers startup calls, sends slowly, records close()."""
    def __init__(self, send_delay=0.0, crash_after_pops=None):
        self.send_delay = send_delay
        self.crash_after_pops = crash_after_pops
        self.notifications = queue.Queue()
        self.pop_timeouts = []
        self.close_calls = []  # (timeout, monotonic)
        self.send_started = threading.Event()
        self.sends = []  # (message_id, start, end)
        self.send_starts = []  # message_id, recorded when the send begins
        self.alive = True
        self._ts = 1700000000000

    def call(self, method, params, timeout=15.0):
        if method == "listAccounts":
            return {"result": [{"number": ACCOUNT}]}
        if method == "sendSyncRequest":
            return {"result": {}}
        if method == "send":
            mid = params["message"].split(" ")[0]
            start = time.monotonic()
            self.send_starts.append(mid)
            self.send_started.set()
            time.sleep(self.send_delay)
            self._ts += 1
            self.sends.append((mid, start, time.monotonic()))
            return {"result": {"timestamp": self._ts, "results": [{"type": "SUCCESS"}]}}
        return {"result": {}}

    def pop_notification(self, timeout=0.0):
        self.pop_timeouts.append(timeout)
        if self.crash_after_pops is not None and len(self.pop_timeouts) > self.crash_after_pops:
            raise Crash()
        try:
            return self.notifications.get(timeout=timeout)
        except queue.Empty:
            return None

    def is_alive(self):
        return self.alive

    def health_check(self, method="listAccounts", timeout=5.0, expected_account=None):
        return "ok" if self.alive else "unresponsive"

    def get_pid(self):
        return 4242

    def close(self, timeout=3.0):
        self.close_calls.append((timeout, time.monotonic()))
        self.alive = False


class FakeJoi:
    """post_to_joi stand-in. The notifier worker's first status attempts fail ("retry"); every
    other attempt (the shutdown flush) succeeds, whichever thread reaches the push first."""
    def __init__(self, status_fail_first=1, hang=False):
        self.status_fail_first = status_fail_first
        self.hang = hang
        self.calls = []  # (path, payload, timeout, cid, result, monotonic, thread name)
        self.lock = threading.Lock()
        self.status_attempts = 0  # attempts by the notifier worker thread

    def __call__(self, path, payload, timeout, conversation_id=None):
        thread = threading.current_thread().name
        if self.hang:
            time.sleep(timeout)
            result = "retry"
        else:
            result = "ok"
            if path == sw.STATUS_PATH and thread == "status-notifier":
                with self.lock:
                    self.status_attempts += 1
                    if self.status_attempts <= self.status_fail_first:
                        result = "retry"
        with self.lock:
            self.calls.append((path, payload, timeout, conversation_id, result, time.monotonic(), thread))
        return result

    def ok(self, path=None):
        return [c for c in self.calls if c[4] == "ok" and (path is None or c[0] == path)]

    def lifecycle(self):
        """shutting_down pushes (Task 14: signal-cli's bring-up also pushes "up", checked elsewhere)."""
        return [c for c in self.calls if c[0] == sw.LIFECYCLE_PATH and c[1].get("event") != "up"]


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


class Crash(BaseException):
    """An unexpected failure that escapes the receive loop's `except Exception`."""


def _ignore(signum, frame):
    pass


def _alarm(signum, frame):
    raise TestTimeout()


ORIG = {name: getattr(sw, name) for name in (
    "_start_signal_cli", "run_http_server", "_watchdog_loop", "post_to_joi", "_joi_alive",
    "forward_to_joi", "MeshPolicy", "_restart_signal_cli", "BACKLOG_SETTLE_SECONDS")}


def fresh_state():
    sw._outbound_queue = OutboundQueue()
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


def run_main(rpc, joi, driver, forwarded, alarm_seconds=10, push=True, starts=None):
    """Run the real main() in the main thread with stubs; `driver` runs in a helper thread after
    Joi's config push (which starts signal-cli, Task 14) unless push is False."""
    fresh_state()
    sw.BACKLOG_SETTLE_SECONDS = 0.05
    sw._start_signal_cli = lambda: (starts.append(1) if starts is not None else None) or rpc
    sw.run_http_server = lambda *a, **k: None
    sw._watchdog_loop = lambda: None
    sw.post_to_joi = joi
    sw._joi_alive = lambda: True
    sw.forward_to_joi = lambda payload: forwarded.append((payload.get("message_id"), time.monotonic(),
                                                          sw._exit_now.is_set()))
    sw.MeshPolicy = PermissivePolicy
    os.environ.update({"SIGNAL_ACCOUNT": ACCOUNT, "SIGNAL_CLI_BIN": sys.executable, "SIGNAL_CLI_CONFIG_DIR": SP})
    os.environ.pop("MESH_SIGNAL_POLL_SECONDS", None)  # default 5 s poll
    signal.signal(signal.SIGTERM, _ignore)  # if main() installs nothing, a SIGTERM must not kill the test
    signal.signal(signal.SIGALRM, _alarm)
    result = {}
    t = threading.Thread(target=(lambda: (push_config_from_joi(), driver())) if push else driver, daemon=True)
    signal.alarm(alarm_seconds)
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
    result["queue_stopped"] = sw._outbound_queue._stop.is_set()
    result["notifier_stopped"] = sw._status_notifier is not None and sw._status_notifier._stop.is_set()
    result["shutting_down"] = sw._shutting_down.is_set()
    result["code"] = result["exc_obj"].code if isinstance(result.get("exc_obj"), SystemExit) else None
    t.join(5)
    if sw._cli_worker is not None:
        sw._cli_worker.join(5)
    signal.signal(signal.SIGTERM, _ignore)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if sw._status_notifier is not None:
        sw._status_notifier.stop()
    sw._outbound_queue.stop()
    for name, val in ORIG.items():
        setattr(sw, name, val)
    return result


# ---------- main() driven: SIGTERM while signal-cli is mid-send ----------

def test_sigterm_mid_send():
    rpc = FakeRpc(send_delay=3.0)
    joi = FakeJoi(status_fail_first=1)
    forwarded = []
    ev = {}
    shutdown_starts = []
    orig_graceful = getattr(sw, "_graceful_shutdown", None)
    if orig_graceful is not None:
        def counting(*args):
            shutdown_starts.append(time.monotonic())
            orig_graceful(*args)
        sw._graceful_shutdown = counting

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        ev["handlers"] = (signal.getsignal(signal.SIGTERM) is getattr(sw, "_begin_shutdown", None),
                          signal.getsignal(signal.SIGINT) is getattr(sw, "_begin_shutdown", None))
        ev["m1"] = call_route(out_body("m1"))
        wait_for(rpc.send_started.is_set, 5)
        ev["t_term"] = time.monotonic()
        os.kill(os.getpid(), signal.SIGTERM)
        wait_for(lambda: sw._shutting_down.is_set(), 2)
        ev["m2"] = call_route(out_body("m2"))
        rpc.notifications.put(inbound("inb-1"))
        wait_for(lambda: forwarded, 2)
        os.kill(os.getpid(), signal.SIGTERM)  # a second SIGTERM must not start a second shutdown
        os.kill(os.getpid(), signal.SIGINT)  # nor does SIGINT
        ev["driver_done"] = True

    n0 = len(capture.records)
    try:
        res = run_main(rpc, joi, driver, forwarded)
    finally:
        if orig_graceful is not None:
            sw._graceful_shutdown = orig_graceful
    check("empty forward queues: no inbound_abandoned record", actions(n0, "inbound_abandoned_at_exit") == []
          and forwarder._worker_queues == [])

    check("main returned after SIGTERM (no timeout, no exception)", res.get("returned") is True, res)
    check("SIGTERM and SIGINT handlers are _begin_shutdown", ev.get("handlers") == (True, True), ev.get("handlers"))
    check("m1 queued before SIGTERM", ev.get("m1", (0,))[0] == 202, ev.get("m1"))

    # test_sigterm_rejects_new_outbound_with_503
    check("test_sigterm_rejects_new_outbound_with_503",
          ev.get("m2") == (503, {"status": "error", "error": "shutting_down"}), ev.get("m2"))
    check("rejected m2 never sent", "m2" not in [s[0] for s in rpc.sends], rpc.sends)

    # test_flush_waits_for_in_progress_send
    m1 = [s for s in rpc.sends if s[0] == "m1"]
    lc = joi.lifecycle()
    check("in-progress send finished (not interrupted)", len(m1) == 1 and m1[0][2] - m1[0][1] >= 2.9, m1)
    check("test_flush_waits_for_in_progress_send: lifecycle after the send, m1 not unsent",
          len(lc) == 1 and m1 and lc[0][5] >= m1[0][2] and lc[0][1].get("unsent") == [],
          [(c[1], c[5] - (m1[0][2] if m1 else 0)) for c in lc])

    # test_pending_status_pushes_flushed_before_shutting_down
    ok = joi.ok()
    paths = [(c[0], c[1].get("message_id"), c[1].get("state"), c[1].get("event")) for c in ok]
    sent_idx = [i for i, p in enumerate(paths) if p[0] == sw.STATUS_PATH and p[1] == "m1" and p[2] == "sent"]
    lc_idx = [i for i, p in enumerate(paths) if p[0] == sw.LIFECYCLE_PATH and p[3] == "shutting_down"]
    sent_calls = [c for c in joi.calls if c[0] == sw.STATUS_PATH and c[1].get("message_id") == "m1"]
    check("sent push still queued in the notifier at flush time: delivered by the shutdown flush",
          [c[4] for c in sent_calls if c[6] == "mesh-shutdown"] == ["ok"]
          and all(c[4] == "retry" for c in sent_calls if c[6] == "status-notifier"),
          [(c[6], c[4]) for c in sent_calls])
    check("test_pending_status_pushes_flushed_before_shutting_down",
          len(sent_idx) >= 1 and len(lc_idx) == 1 and sent_idx[0] < lc_idx[0], paths)
    check("lifecycle payload: shutting_down + epoch + unsent",
          len(lc) == 1 and lc[0][1] == {"event": "shutting_down", "epoch": sw._outbound_epoch, "unsent": [],
                                        "reason": "stop"},
          lc[0][1] if lc else None)

    # test_inbound_still_forwarded_during_flush
    check("test_inbound_still_forwarded_during_flush",
          len(forwarded) == 1 and forwarded[0][0] == "inb-1" and forwarded[0][2] is False
          and (not lc or forwarded[0][1] < lc[0][5]), forwarded)

    # test_signal_cli_closed_gracefully_with_15s
    check("test_signal_cli_closed_gracefully_with_15s", [c[0] for c in rpc.close_calls] == [15.0],
          rpc.close_calls)
    if lc and rpc.close_calls:
        lag = rpc.close_calls[0][1] - lc[0][5]
        check("receive loop notices _exit_now within about a second", lag <= 1.5, f"lag={lag:.2f}s")
        check("close after the lifecycle push (signal-cli stops last)", lag >= 0, f"lag={lag:.2f}s")
    else:
        check("receive loop notices _exit_now within about a second", False, "no lifecycle push or close")
    check("receive loop polls at most 1 s at a time", rpc.pop_timeouts and max(rpc.pop_timeouts) <= 1.0,
          max(rpc.pop_timeouts) if rpc.pop_timeouts else None)
    check("second SIGTERM / SIGINT: exactly one shutdown", len(shutdown_starts) == 1 and len(lc) == 1,
          f"starts={len(shutdown_starts)} lifecycle={len(lc)}")
    check("outbound and notifier workers stopped", res.get("queue_stopped") is True
          and res.get("notifier_stopped") is True, res)


# ---------- main() driven: flush budget runs out ----------

def test_unsent_ids_reported_to_joi():
    rpc = FakeRpc(send_delay=2.0)
    joi = FakeJoi(status_fail_first=0)
    forwarded = []
    ev = {}
    saved = getattr(sw, "SHUTDOWN_FLUSH_SECONDS", None)
    sw.SHUTDOWN_FLUSH_SECONDS = 0.5

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        ev["codes"] = [call_route(out_body(m))[0] for m in ("m1", "m2", "m3")]
        wait_for(rpc.send_started.is_set, 5)
        ev["t_term"] = time.monotonic()
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        res = run_main(rpc, joi, driver, forwarded)
    finally:
        if saved is None:
            del sw.SHUTDOWN_FLUSH_SECONDS
        else:
            sw.SHUTDOWN_FLUSH_SECONDS = saved
    lc = joi.lifecycle()
    check("unsent: main returned", res.get("returned") is True, res)
    check("unsent: all three queued", ev.get("codes") == [202, 202, 202], ev.get("codes"))
    check("test_unsent_ids_reported_to_joi",
          len(lc) == 1 and lc[0][1] == {"event": "shutting_down", "epoch": sw._outbound_epoch,
                                        "unsent": ["m1", "m2", "m3"], "reason": "stop"},
          lc[0][1] if lc else None)
    if lc and "t_term" in ev:
        check("unsent: flush gave up after its budget", 0.4 <= lc[0][5] - ev["t_term"] <= 1.5,
              f"{lc[0][5] - ev['t_term']:.2f}s")
    wait_for(lambda: len(rpc.sends) >= 1, 3)
    time.sleep(0.3)  # a send of m2 would have started by now
    check("unsent: queued messages behind it never sent after stop", rpc.send_starts == ["m1"], rpc.send_starts)
    check("unsent: in-progress send ran to completion", rpc.sends and rpc.sends[0][2] - rpc.sends[0][1] >= 1.9,
          rpc.sends)
    check("unsent: signal-cli closed with 15 s", [c[0] for c in rpc.close_calls] == [15.0], rpc.close_calls)


# ---------- main() driven: crash path ----------

def test_crash_path_closes_signal_cli():
    rpc = FakeRpc(crash_after_pops=1)
    joi = FakeJoi()
    saved_q = forwarder._worker_queues
    q = queue.Queue()
    q.put(("u", {"message_id": "stuck"}, None, b"k"))
    forwarder._worker_queues = [q]
    n0 = len(capture.records)
    try:
        res = run_main(rpc, joi, lambda: None, [])
    finally:
        forwarder._worker_queues = saved_q
    check("crash path: no inbound_abandoned record (graceful path only)",
          actions(n0, "inbound_abandoned_at_exit") == [])
    check("crash path: exception escapes main", res.get("exc") == "Crash", res)
    check("crash path: signal-cli closed once, gracefully (15 s)", [c[0] for c in rpc.close_calls] == [15.0],
          rpc.close_calls)
    check("crash path: no lifecycle push", joi.lifecycle() == [])
    check("crash path: outbound refused and sender stopped while closing",
          res.get("shutting_down") is True and res.get("queue_stopped") is True, res)


# ---------- inbound left in the forward workers at exit ----------

def test_pending_inbound_count_real_worker():
    if not hasattr(forwarder, "pending_inbound_count"):
        check("forwarder.pending_inbound_count exists", False)
        return
    saved = (forwarder._worker_queues, forwarder._forward_sync, forwarder._stop_event)
    gate, started = threading.Event(), threading.Event()

    def blocking_forward(url, payload, backend_name, secret):
        started.set()
        gate.wait(5)  # Joi's inbound call blocks for the whole generation

    forwarder._forward_sync = blocking_forward
    forwarder._stop_event = threading.Event()
    forwarder._worker_queues = [queue.Queue(maxsize=20)]
    try:
        check("pending inbound: 0 when idle", forwarder.pending_inbound_count() == 0)
        t = threading.Thread(target=forwarder._worker_loop, args=(0,), daemon=True)
        t.start()
        q = forwarder._worker_queues[0]
        q.put(("u", {"message_id": "a"}, None, b"k"))
        q.put(("u", {"message_id": "b"}, None, b"k"))
        started.wait(2)
        check("pending inbound: one being posted + one queued = 2",
              wait_for(lambda: forwarder.pending_inbound_count() == 2, 2), forwarder.pending_inbound_count())
        gate.set()
        check("pending inbound: 0 once handed to Joi", wait_for(lambda: forwarder.pending_inbound_count() == 0, 3),
              forwarder.pending_inbound_count())
        forwarder._stop_event.set()
        t.join(3)
    finally:
        gate.set()
        forwarder._worker_queues, forwarder._forward_sync, forwarder._stop_event = saved


def test_inbound_abandoned_logged_at_exit():
    saved = forwarder._worker_queues
    item = ("http://joi/api/v1/message/inbound",
            {"message_id": "stuck-1", "sender": {"transport_id": PEER}, "content": {"text": SECRET_TEXT}}, None, b"k")
    q1, q2 = queue.Queue(), queue.Queue()  # no worker: these never drain
    q1.put(item)
    q2.put(item)
    q2.put(item)
    forwarder._worker_queues = [q1, q2]
    rpc = FakeRpc()
    joi = FakeJoi(status_fail_first=0)

    def driver():
        wait_for(lambda: rpc.pop_timeouts, 5)
        os.kill(os.getpid(), signal.SIGTERM)

    n0 = len(capture.records)
    try:
        res = run_main(rpc, joi, driver, [])
    finally:
        forwarder._worker_queues = saved
    recs = actions(n0, "inbound_abandoned_at_exit")
    check("abandoned: main returned after SIGTERM", res.get("returned") is True, res)
    check("abandoned: exactly one error record with the count",
          len(recs) == 1 and recs[0].levelno == logging.ERROR and getattr(recs[0], "inbound_abandoned", None) == 3,
          [(r.levelname, getattr(r, "inbound_abandoned", None)) for r in recs])
    stop = actions(n0, "signal_cli_stop")
    check("abandoned: logged right before signal-cli is closed",
          recs and stop and capture.records.index(recs[0]) < capture.records.index(stop[0]))
    blob = (recs[0].getMessage() + repr(recs[0].__dict__)) if recs else ""
    check("abandoned: count only (no id, number or text)",
          recs and "stuck-1" not in blob and PEER not in blob and SECRET_TEXT not in blob)
    check("abandoned: signal-cli still closed with 15 s", [c[0] for c in rpc.close_calls] == [15.0], rpc.close_calls)


# ---------- rate-limit notices while stopping ----------

def test_no_rate_limit_notice_while_stopping():
    class RecRpc:
        def __init__(self):
            self.calls = []

        def call(self, method, params, timeout=15.0):
            self.calls.append((method, timeout))
            return {"result": {}}

    def payload(sender):
        return {"sender": {"transport_id": sender}, "conversation": {"type": "direct", "id": sender}}

    saved_rpc = sw._rpc
    try:
        fresh_state()
        sw._rate_limit_notice_sent.clear()
        rpc = RecRpc()
        sw._rpc = rpc
        sw._send_rate_limit_notice(payload("+1234567891"))
        check("rate-limit control: notice sent when not stopping", rpc.calls == [("send", 10.0)], rpc.calls)
        sw._shutting_down.set()
        sw._send_rate_limit_notice(payload("+1234567892"))
        check("rate-limit: during shutdown a rate-limited sender gets no notice RPC", len(rpc.calls) == 1, rpc.calls)

        fresh_state()  # shutdown begins while the notice waits for _rpc_lock behind a send
        sw._rpc = rpc
        with sw._rpc_lock:
            t = threading.Thread(target=sw._send_rate_limit_notice, args=(payload("+1234567893"),), daemon=True)
            t.start()
            time.sleep(0.2)
            sw._shutting_down.set()
        t.join(2)
        check("rate-limit: shutdown while waiting for the RPC lock -> no notice RPC",
              len(rpc.calls) == 1 and not t.is_alive(), rpc.calls)
    finally:
        sw._rpc = saved_rpc
        sw._rate_limit_notice_sent.clear()


# ---------- main() driven: startup fails after signal-cli started ----------

def test_startup_failure_closes_signal_cli():
    class ErrorAccounts(FakeRpc):
        def call(self, method, params, timeout=15.0):
            if method == "listAccounts":
                return {"error": {"code": -1, "message": "x"}}
            return super().call(method, params, timeout)

    class RaisingAccounts(FakeRpc):
        def call(self, method, params, timeout=15.0):
            if method == "listAccounts":
                raise RuntimeError("Timeout waiting for JSON-RPC response: listAccounts")
            return super().call(method, params, timeout)

    def notifier_exits(*a, **k):
        raise SystemExit("late startup failure")

    # Task 14: the checks run in the bring-up after Joi's push; a failed start stops mesh, exit 1
    for name, rpc in (("listAccounts error", ErrorAccounts()), ("listAccounts raises", RaisingAccounts())):
        res = run_main(rpc, FakeJoi(), lambda: None, [], alarm_seconds=5)
        check(f"startup failure ({name}): mesh stops with exit 1", res.get("code") == 1, res.get("exc_obj") or res)
        check(f"startup failure ({name}): signal-cli closed exactly once, with 15 s",
              [c[0] for c in rpc.close_calls] == [15.0], rpc.close_calls)
    # a failure in main() itself: signal-cli was never started (it waits for Joi's push)
    rpc, starts = FakeRpc(), []
    saved = sw.StatusNotifier
    sw.StatusNotifier = notifier_exits
    try:
        res = run_main(rpc, FakeJoi(), lambda: None, [], alarm_seconds=5, push=False, starts=starts)
    finally:
        sw.StatusNotifier = saved
    exc = res.get("exc_obj")
    check("startup failure (in main): SystemExit still propagates, message unchanged",
          isinstance(exc, SystemExit) and str(exc.code).startswith("late startup failure"), res.get("exc"))
    check("startup failure (in main): signal-cli never started, nothing to close",
          starts == [] and rpc.close_calls == [], (starts, rpc.close_calls))


# ---------- shutdown sequence without main() ----------

def test_notify_budget_shared_when_joi_hangs():
    fresh_state()
    joi = FakeJoi(hang=True)
    n = StatusNotifier(post_fn=joi, joi_alive=lambda: True)
    for i in range(3):
        n.push(sw.STATUS_PATH, {"message_id": f"x{i}", "state": "sent"}, PEER)
    sw._status_notifier = n
    saved = getattr(sw, "SHUTDOWN_NOTIFY_SECONDS", None)
    sw.SHUTDOWN_NOTIFY_SECONDS = 1.0
    try:
        t0 = time.monotonic()
        sw._graceful_shutdown()
        elapsed = time.monotonic() - t0
    except Exception as exc:  # noqa: BLE001
        check("notify budget: _graceful_shutdown ran", False, f"{type(exc).__name__}: {exc}")
        return
    finally:
        if saved is None:
            sw.__dict__.pop("SHUTDOWN_NOTIFY_SECONDS", None)
        else:
            sw.SHUTDOWN_NOTIFY_SECONDS = saved
    status_calls = [c for c in joi.calls if c[0] == sw.STATUS_PATH]
    lc = joi.lifecycle()
    check("notify budget: whole notify phase within the budget", elapsed <= 1.3, f"{elapsed:.2f}s")
    check("notify budget: flush stops at the first unanswered push", len(status_calls) == 1, len(status_calls))
    check("notify budget: lifecycle push still attempted with the time left",
          len(lc) == 1 and 0.3 <= lc[0][2] <= 0.75, [c[2] for c in lc])
    check("notify budget: _exit_now set", sw._exit_now.is_set())
    check("notify budget: unsent pushes remain counted", len(n._items) == 3, len(n._items))


def test_shutdown_thread_failure_still_exits():
    fresh_state()

    class BadNotifier:
        def stop(self):
            pass

        def flush(self, timeout):
            raise RuntimeError("boom")

        def send_now(self, *a, **k):
            raise RuntimeError("boom")

    sw._status_notifier = BadNotifier()
    try:
        sw._graceful_shutdown()
        raised = None
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    check("shutdown thread error: _exit_now still set", sw._exit_now.is_set(), raised)
    fresh_state()
    sw._status_notifier = None
    try:
        sw._graceful_shutdown()
    except Exception:  # noqa: BLE001
        pass
    check("shutdown without notifier: _exit_now set", sw._exit_now.is_set())


def test_shutdown_waits_for_route_in_progress():
    """A request that passed the shutting_down check before SIGTERM still lands in the flush."""
    fresh_state()
    sent = []
    sw._outbound_queue.start(lambda it: (sent.append(it["message_id"]) or ("sent", 1, "")),
                             lambda *a: None, lambda: True)
    joi = FakeJoi(status_fail_first=0)
    sw._status_notifier = StatusNotifier(post_fn=joi, joi_alive=lambda: True)
    try:
        lock = sw._outbound_accept_lock
    except AttributeError:
        check("route barrier: _outbound_accept_lock exists", False)
        return
    lock.acquire()
    try:
        sw._begin_shutdown(signal.SIGTERM, None)
        time.sleep(0.2)
        started_early = sw._exit_now.is_set()
        sw._outbound_queue.enqueue({"message_id": "late", "conversation_id": PEER, "recipient_id": PEER,
                                    "payload": {}})
    finally:
        lock.release()
    check("route barrier: flush waited for the in-flight accept", not started_early)
    check("route barrier: shutdown finished", wait_for(sw._exit_now.is_set, 5))
    lc = joi.lifecycle()
    check("route barrier: late message sent or reported unsent",
          "late" in sent or (lc and "late" in lc[0][1]["unsent"]), (sent, lc[0][1] if lc else None))
    sw._outbound_queue.stop()


# ---------- watchdog ----------

def test_watchdog_does_not_restart_during_shutdown():
    saved = (sw.WATCHDOG_INTERVAL_SECONDS, sw.RESTART_COOLDOWN_SECONDS, sw._rpc)
    restarts = []
    sw.WATCHDOG_INTERVAL_SECONDS = 0.02
    sw._config_state.is_hmac_configured = lambda: False
    sw._restart_signal_cli = lambda: restarts.append(time.monotonic()) or True
    try:
        # control: not shutting down -> a dead signal-cli is restarted
        fresh_state()
        sw._cli_state = "running"  # Task 14: the watchdog checks signal-cli only while it runs for Joi
        sw._cli_want = (0, 15 * 60 * 1000)
        rpc = FakeRpc()
        rpc.alive = False
        sw._rpc = rpc
        t = threading.Thread(target=sw._watchdog_loop, daemon=True)
        t.start()
        check("watchdog control: dead signal-cli restarted when not shutting down", wait_for(lambda: restarts, 2))
        sw._shutting_down.set()
        t.join(1)
        check("test_watchdog_does_not_restart_during_shutdown: loop returns once shutting down", not t.is_alive())

        # shutdown already begun: no restart, loop ends
        fresh_state()
        restarts.clear()
        sw._shutting_down.set()
        t = threading.Thread(target=sw._watchdog_loop, daemon=True)
        t.start()
        t.join(1)
        check("watchdog: no restart once shutdown has begun", not t.is_alive() and restarts == [],
              f"alive={t.is_alive()} restarts={len(restarts)}")

        # shutdown begins inside the cycle (during the liveness / health check), restart already decided
        for where in ("is_alive", "health_check"):
            fresh_state()
            sw._cli_state = "running"
            sw._cli_want = (0, 15 * 60 * 1000)
            restarts.clear()

            class MidCycleRpc(FakeRpc):
                def is_alive(self):
                    if where == "is_alive":
                        sw._shutting_down.set()
                        return False
                    return True

                def health_check(self, method="listAccounts", timeout=5.0, expected_account=None):
                    sw._shutting_down.set()
                    return "unresponsive"

            sw._rpc = MidCycleRpc()
            t = threading.Thread(target=sw._watchdog_loop, daemon=True)
            t.start()
            t.join(1)
            check(f"watchdog: shutdown during {where} -> no restart", restarts == [] and not t.is_alive(),
                  f"alive={t.is_alive()} restarts={len(restarts)}")
    finally:
        sw._shutting_down.set()  # end any stray watchdog loop
        time.sleep(0.1)
        sw.WATCHDOG_INTERVAL_SECONDS, sw.RESTART_COOLDOWN_SECONDS, sw._rpc = saved
        sw._config_state.__dict__.pop("is_hmac_configured", None)
        sw._restart_signal_cli = ORIG["_restart_signal_cli"]

    # a restart already in its cooldown when shutdown begins does not start a new signal-cli
    saved = (sw.RESTART_COOLDOWN_SECONDS, sw._rpc, sw._rpc_restart_count)
    starts = []
    fresh_state()
    sw.RESTART_COOLDOWN_SECONDS = 0.05
    sw._rpc_restart_count = 0
    old = FakeRpc()
    orig_close = old.close

    def close_then_sigterm(timeout=3.0):
        orig_close(timeout)
        sw._shutting_down.set()  # SIGTERM lands while the restart waits out its cooldown

    old.close = close_then_sigterm
    sw._rpc = old
    sw._start_signal_cli = lambda: starts.append(1) or FakeRpc()
    try:
        ok = sw._restart_signal_cli()
        check("restart in cooldown when shutdown begins: no new signal-cli", starts == [] and ok is False,
              f"starts={len(starts)} ok={ok}")
        # final fix wave F9: the restart closes the old signal-cli with the 15 s graceful wait too
        check("restart closes the old signal-cli with 15 s", [c[0] for c in old.close_calls] == [15],
              old.close_calls)
    finally:
        sw.RESTART_COOLDOWN_SECONDS, sw._rpc, sw._rpc_restart_count = saved
        sw._start_signal_cli = ORIG["_start_signal_cli"]


# ---------- StatusNotifier.flush ----------

def test_notifier_flush():
    class Post:
        def __init__(self, results=None, delay=0.0):
            self.results = list(results or [])
            self.delay = delay
            self.calls = []

        def __call__(self, path, payload, timeout, cid=None):
            self.calls.append((payload["i"], timeout))
            time.sleep(self.delay)
            return self.results.pop(0) if self.results else "ok"

    def mk(post, alive=True, n=4):
        s = StatusNotifier(post_fn=post, joi_alive=lambda: alive)  # worker not started: flush alone
        for i in range(n):
            s.push("/p", {"i": i}, None)
        return s

    if not hasattr(StatusNotifier, "flush"):
        check("StatusNotifier.flush exists", False)
        return
    p = Post()
    s = mk(p)
    check("flush delivers all in order, returns 0", s.flush(5) == 0 and [c[0] for c in p.calls] == [0, 1, 2, 3],
          p.calls)
    check("flush attempt timeout capped at the push timeout", all(c[1] <= 5 for c in p.calls), p.calls)

    p = Post(results=["ok", "retry"])
    s = mk(p)
    left = s.flush(5)
    check("flush stops at the first unanswered push, keeps order", left == 3 and [c[0] for c in p.calls] == [0, 1]
          and [x[1]["i"] for x in s._items] == [1, 2, 3], (left, p.calls))

    p = Post(results=["reject:400", "ok", "ok", "ok"])
    s = mk(p)
    check("flush drops a rejected push and continues", s.flush(5) == 0 and len(p.calls) == 4, p.calls)

    p = Post(delay=0.3)
    s = mk(p, n=10)
    t0 = time.monotonic()
    left = s.flush(1.0)
    el = time.monotonic() - t0
    check("flush honours its timeout", 0 < left < 10 and el <= 1.4, f"left={left} elapsed={el:.2f}")
    check("flush attempt timeout never exceeds the time left", all(c[1] <= 1.0 for c in p.calls), p.calls)

    p = Post()
    s = mk(p, alive=False)
    check("flush attempts nothing while Joi is stale", s.flush(5) == 4 and p.calls == [], p.calls)

    p = Post()
    s = StatusNotifier(post_fn=p, joi_alive=lambda: True)
    check("flush on an empty notifier returns 0 at once", s.flush(5) == 0 and p.calls == [])


# ---------- real JsonRpcStdioClient.close(timeout) ----------

def test_real_client_close_timeout():
    import inspect
    sig = inspect.signature(jsonrpc_stdio.JsonRpcStdioClient.close)
    check("close(timeout=3.0) default", "timeout" in sig.parameters and sig.parameters["timeout"].default == 3.0,
          str(sig))

    def child(on_term):
        code = ("import signal, sys, time\n"
                f"{on_term}\n"
                "sys.stderr.write('ready\\n'); sys.stderr.flush()\n"
                "time.sleep(30)\n")
        c = jsonrpc_stdio.JsonRpcStdioClient([sys.executable, "-I", "-c", code])
        wait_for(lambda: "ready" in c._stderr_summary(), 5)
        return c

    ignore = "signal.signal(signal.SIGTERM, signal.SIG_IGN)"
    slow_exit = "signal.signal(signal.SIGTERM, lambda s, f: (time.sleep(1.2), sys.exit(0)))"

    def timed_close(c, *args, **kw):
        t0 = time.monotonic()
        try:
            c.close(*args, **kw)
        except TypeError as exc:
            c._proc.kill()
            c._proc.wait()
            return None, f"TypeError: {exc}"
        el = time.monotonic() - t0
        return el, c._proc.wait(timeout=2)  # close() does not reap after kill(); the test does

    c = child(ignore)
    el, rc = timed_close(c, timeout=0.5)
    check("real close(timeout=0.5): TERM ignored -> killed after ~0.5 s",
          el is not None and 0.45 <= el <= 1.5 and rc == -signal.SIGKILL, (el, rc))

    c = child(slow_exit)
    el, rc = timed_close(c, timeout=2.5)
    check("real close(timeout=2.5): slow graceful exit is waited for, never killed",
          el is not None and 1.1 <= el <= 2.4 and rc == 0, (el, rc))

    c = child(slow_exit)
    el, rc = timed_close(c, timeout=0.4)
    check("real close(timeout=0.4): slow exit killed once the timeout passes",
          el is not None and el <= 1.2 and rc == -signal.SIGKILL, (el, rc))

    c = child("")
    el, rc = timed_close(c, timeout=15.0)
    check("real close(timeout=15): exits on TERM at once", el is not None and el <= 1.0 and rc == -signal.SIGTERM,
          (el, rc))

    c = child(ignore)
    el, rc = timed_close(c)
    check("real close() default still 3 s", el is not None and 2.9 <= el <= 4.0 and rc == -signal.SIGKILL, (el, rc))


def test_service_file():
    text = open(str(REPO / "execution/mesh/proxy/systemd/mesh-signal-worker.service")).read()
    lines = [ln.strip() for ln in text.splitlines()]
    check("service: KillMode=mixed", "KillMode=mixed" in lines)
    check("service: TimeoutStopSec=60", "TimeoutStopSec=60" in lines)
    total = sum(getattr(sw, n, 0) for n in ("SHUTDOWN_FLUSH_SECONDS", "SHUTDOWN_NOTIFY_SECONDS",
                                             "SIGNAL_CLI_STOP_SECONDS"))
    check("constants: 20 / 10 / 15 s, well under 60",
          (getattr(sw, "SHUTDOWN_FLUSH_SECONDS", None), getattr(sw, "SHUTDOWN_NOTIFY_SECONDS", None),
           getattr(sw, "SIGNAL_CLI_STOP_SECONDS", None)) == (20, 10, 15) and total + 5 < 60, total)


TESTS = [
    test_notifier_flush,
    test_real_client_close_timeout,
    test_service_file,
    test_watchdog_does_not_restart_during_shutdown,
    test_notify_budget_shared_when_joi_hangs,
    test_shutdown_thread_failure_still_exits,
    test_shutdown_waits_for_route_in_progress,
    test_sigterm_mid_send,
    test_unsent_ids_reported_to_joi,
    test_crash_path_closes_signal_cli,
    test_startup_failure_closes_signal_cli,
    test_pending_inbound_count_real_worker,
    test_inbound_abandoned_logged_at_exit,
    test_no_rate_limit_notice_while_stopping,
]

for t in TESTS:
    try:
        t()
    except BaseException as exc:  # noqa: BLE001
        fails += 1
        print(f"BAD {t.__name__} raised {type(exc).__name__}: {exc}")

leaked = [b for b in capture.blobs if SECRET_TEXT in b]
check("privacy: message text never logged", not leaked, leaked[:1])

print(f"\n{fails} failure(s)")
sys.exit(fails)
