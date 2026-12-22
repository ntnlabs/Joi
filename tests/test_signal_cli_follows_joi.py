"""signal-cli runs only while Joi is alive (Task 14).

The real main(), config_sync route (through the HMAC hook), watchdog loop, receive loop, MeshPolicy
and StatusNotifier; a fake signal-cli (JSON-RPC client stand-in), a fake Joi (post_to_joi) and a
fake wall clock for the backlog rule (sw._now_ms). Joi's real ConfigPushClient (AST from server.py)
and PolicyManager for the config-hash check.
"""
import ast
import atexit
import hashlib
import hmac as _hmac_lib
import importlib.util
import json
import logging
import os
import queue
import secrets
import shutil
import signal
import sys
import tempfile
import threading
import time
import types
from typing import Optional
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
    import hmac_auth  # noqa: E402
    import signal_worker as sw  # noqa: E402
except Exception as exc:
    print(f"BAD import: {type(exc).__name__}: {exc}")
    sys.exit(1)

SECRET_TEXT = "very private message text 4711"
ACCOUNT = "+1000000000"  # mesh's own number
PEER = "+1234567890"  # allowed DM sender, group participant
PEER2 = "+1234567891"  # allowed DM sender
OUTSIDER = "+1234567892"  # writes in the allowed group, not a participant (store_only)
STRANGER = "+1234567899"  # not allowed anywhere
GROUP = "R1JPVVBpZGFiY2RlZmdoaWprbG1ub3A="
IDS = (ACCOUNT, PEER, PEER2, OUTSIDER, STRANGER, GROUP)
KEY = bytes.fromhex("ab" * 32)
DROP_AFTER = 15 * 60 * 1000
CRITICAL_TEXT = "Signal device unlinked; re-link required (sysprep/mesh/stage2.md section 7)"
UP_KEYS = {"event", "epoch", "unsent", "joi_quiet_since", "missed"}
SETTLE = 0.6  # the 4 s settle wait, shortened for the runs that do not measure it
CONFIG = {
    "version": 1,
    "identity": {"bot_name": "Joi", "owner_id": PEER, "allowed_senders": [PEER, PEER2],
                 "groups": {GROUP: {"participants": [PEER], "names": ["Joi"]}}},
    "rate_limits": {"inbound": {"max_per_hour": 120, "max_per_minute": 20}},
    "validation": {"max_text_length": 1500, "max_timestamp_skew_ms": 300000},
    "security": {"privacy_mode": True, "kill_switch": False},
    "routing": {"enabled": False, "default_backend": "joi", "backends": {}, "rules": []},
}


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


capture = LogCapture()
for h in logging.getLogger().handlers:
    h.setLevel(logging.CRITICAL + 1)
logging.getLogger().addHandler(capture)
logging.getLogger().setLevel(logging.DEBUG)


def blob(r):
    return r.getMessage() + " " + repr(r.__dict__)


def criticals(start):
    return [r for r in capture.records[start:] if r.levelno >= logging.CRITICAL]


def wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


def real_ms():
    return int(time.time() * 1000)


# ---------- signal-cli notifications ----------

def _sent(server_ts, sent):
    """The sender's timestamp: given, else just before Signal got it (else now)."""
    if sent is not None:
        return sent
    return server_ts - 300 if server_ts else real_ms()


def _env(source, server_ts, sent=None, delivered=None, **kind):
    """sent: the sender's timestamp (default: consistent with server_ts); delivered: Signal's
    delivery to this device (default: server_ts + 5 ms)."""
    e = {"source": source, "sourceNumber": source, "sourceUuid": f"uuid-{source[-4:]}", "sourceName": "n",
         "sourceDevice": 1, "timestamp": _sent(server_ts, sent)}
    if server_ts is not None:
        e["serverReceivedTimestamp"] = server_ts
        e["serverDeliveredTimestamp"] = server_ts + 5 if delivered is None else delivered
    elif delivered is not None:
        e["serverDeliveredTimestamp"] = delivered
    e.update(kind)
    return {"jsonrpc": "2.0", "method": "receive", "params": {"envelope": e, "account": ACCOUNT}}


def text(source, server_ts, tag, group=None, sent=None, delivered=None):
    dm = {"timestamp": _sent(server_ts, sent), "message": f"{tag} {SECRET_TEXT}"}
    if group:
        dm["groupInfo"] = {"groupId": group, "type": "DELIVER"}
    return _env(source, server_ts, sent=sent, delivered=delivered, dataMessage=dm)


def reaction(source, server_ts):
    return _env(source, server_ts, dataMessage={"timestamp": real_ms(), "reaction": {
        "emoji": "x", "targetAuthorNumber": ACCOUNT, "targetSentTimestamp": 1, "isRemove": False}})


def receipt(source, server_ts, stamps):
    return _env(source, server_ts, receiptMessage={"when": server_ts or 1, "isDelivery": True, "isRead": False,
                                                   "isViewed": False, "timestamps": list(stamps)})


def typing(source, server_ts, delivered=None):
    return _env(source, server_ts, delivered=delivered, typingMessage={"action": "STARTED", "timestamp": real_ms()})


def sync(server_ts):
    return _env(ACCOUNT, server_ts, syncMessage={"sentMessage": {"destination": PEER, "message": SECRET_TEXT}})


def tag_of(payload):
    t = (payload.get("content") or {}).get("text") or ""
    return t.split(" ")[0]


# ---------- fakes ----------

# The key the real JSON-RPC reader stamps on each notification: mesh's clock when it read the line (Task 19)
STAMP = getattr(jsonrpc_stdio, "RECEIVED_AT_KEY", "_mesh_received_at_ms")


class FakeRpc:
    """Stand-in for signal-cli's JSON-RPC client. health_check is the real one, over this transport."""
    health_check = jsonrpc_stdio.JsonRpcStdioClient.health_check

    def __init__(self, accounts=(ACCOUNT,), backlog=(), sync_error=None):
        self.accounts = list(accounts)
        self.list_answers = []  # overrides for the next listAccounts: a dict or an exception
        self.list_gate = None  # an Event listAccounts waits for
        self.sync_error = sync_error
        self.close_gate = None  # an Event close() waits for (a slow graceful exit)
        self.send_error = None  # an error answer for every send (a transient one keeps the message queued)
        self.calls = []  # (method, thread name, monotonic, shutting down at the call)
        self.close_calls = []  # (timeout, thread name, monotonic start, monotonic end)
        self.notifications = queue.Queue()
        for n in backlog:
            self.notifications.put(n)
        self.pops = []  # (monotonic, got something)
        # It has no reader thread: pop stamps a notification not stamped yet with mesh's (fake)
        # clock, as the real reader does on reading the line (these runs handle each one as it comes)
        self.stamp = True
        self.alive = True
        self._ts = 1700000000000

    def call(self, method, params, timeout=15.0):
        self.calls.append((method, threading.current_thread().name, time.monotonic(), sw._shutting_down.is_set()))
        if method == "listAccounts":
            if self.list_gate is not None:
                self.list_gate.wait(5)
            if self.list_answers:
                a = self.list_answers.pop(0)
                if isinstance(a, BaseException):
                    raise a
                return a
            return {"jsonrpc": "2.0", "id": 1, "result": [{"number": n} for n in self.accounts]}
        if method == "sendSyncRequest":
            return {"error": self.sync_error} if self.sync_error else {"result": {}}
        if method == "send":
            if self.send_error is not None:
                return {"jsonrpc": "2.0", "id": 2, "error": self.send_error}
            self._ts += 1
            return {"result": {"timestamp": self._ts, "results": [{"type": "SUCCESS"}]}}
        return {"result": {}}

    def methods(self, name):
        return [c for c in self.calls if c[0] == name]

    def pop_notification(self, timeout=0.0):
        try:
            n = self.notifications.get(timeout=timeout)
        except queue.Empty:
            n = None
        if n is not None and self.stamp:
            n.setdefault(STAMP, sw._now_ms())
        self.pops.append((time.monotonic(), n is not None))
        return n

    def is_alive(self):
        return self.alive

    def get_pid(self):
        return 4242

    def close(self, timeout=3.0):
        start = time.monotonic()
        if self.close_gate is not None:
            self.close_gate.wait(5)
        self.alive = False
        self.close_calls.append((timeout, threading.current_thread().name, start, time.monotonic()))


class Starter:
    """sw._start_signal_cli stand-in: hands out the next FakeRpc (or raises), records each start."""
    def __init__(self, rpcs, gate=None):
        self.rpcs = list(rpcs)
        self.gate = gate  # an Event each start waits for before signal-cli "exists"
        self.starts = []  # (thread name, monotonic, rpc or exception)

    def __call__(self):
        if self.gate is not None:
            self.gate.wait(5)
        nxt = self.rpcs.pop(0) if self.rpcs else FakeRpc()
        self.starts.append((threading.current_thread().name, time.monotonic(), nxt))
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


class FakeJoi:
    """post_to_joi stand-in: takes every push."""
    def __init__(self):
        self.calls = []  # (path, payload, monotonic)
        self.lock = threading.Lock()

    def __call__(self, path, payload, timeout, conversation_id=None):
        with self.lock:
            self.calls.append((path, json.loads(json.dumps(payload)), time.monotonic()))
        return "ok"

    def ups(self):
        return [c for c in self.calls if c[0] == sw.LIFECYCLE_PATH and c[1].get("event") == "up"]

    def downs(self):
        return [c[1] for c in self.calls if c[0] == sw.LIFECYCLE_PATH and c[1].get("event") == "shutting_down"]

    def status(self, state=None):
        return [c[1] for c in self.calls if c[0] == sw.STATUS_PATH and (state is None or c[1].get("state") == state)]


class Clock:
    """sw._now_ms stand-in: mesh's wall clock in ms, moved only by the test."""
    def __init__(self):
        self.ms = real_ms()

    def __call__(self):
        return self.ms


class TestTimeout(BaseException):
    pass


def _ignore(signum, frame):
    pass


def _alarm(signum, frame):
    raise TestTimeout()


ORIG = {name: getattr(sw, name) for name in (
    "_start_signal_cli", "run_http_server", "_watchdog_loop", "post_to_joi", "forward_to_joi",
    "forward_typing", "_restart_signal_cli", "WATCHDOG_INTERVAL_SECONDS")}
ORIG_SETTLE = getattr(sw, "BACKLOG_SETTLE_SECONDS", None)
ORIG_NOW = getattr(sw, "_now_ms", None)


def fresh_state():
    sw._outbound_queue = OutboundQueue()
    sw._shutting_down = threading.Event()
    sw._exit_now = threading.Event()
    sw._shutdown_started = threading.Lock()
    sw._outbound_accept_lock = threading.Lock()
    sw._status_notifier = None
    sw._rpc = None
    sw._rpc_healthy = True
    sw._rpc_restart_count = 0
    sw._account = ACCOUNT
    sw._shutdown_reason = "stop"
    sw._exit_code = 0
    sw._joi_missed_checks = 0
    sw._up_pending = True
    sw._outbound_epoch = "epoch-start"
    # Task 14 state (set whether or not the module has it yet: harmless before the change)
    sw._cli_lock = threading.Lock()
    sw._cli_state = "stopped"
    sw._cli_worker = None
    sw._cli_want = None
    sw._cli_pauses = 0
    sw._joi_quiet_since_ms = None
    sw._backlog_drop = False
    sw._cli_started_at_ms = 0
    sw._clock_check_from_ms = None  # final fix wave F2
    sw._clock_strikes = 0
    sw._missed = {}
    sw._missed_reported = False
    sw._backlog_counts = {}
    sw._config_state.clear_hmac()
    sw._rate_limit_notice_sent.clear()


def watchdog_threads():
    return [t for t in threading.enumerate() if "_watchdog_loop" in t.name]


def run_main(starter, joi, driver, alarm_seconds=15, watchdog_interval=None, restarts=None, settle=SETTLE,
             forwarded=None, typed=None, clock=None, restart=None):
    """Run the real main() in the main thread with stubs; `driver` runs in a helper thread.
    restart: what the watchdog calls to restart signal-cli (default: a stub that records the call)."""
    fresh_state()
    sw._start_signal_cli = starter
    sw.run_http_server = lambda *a, **k: None
    if watchdog_interval is None:
        sw._watchdog_loop = lambda: None
    else:
        sw.WATCHDOG_INTERVAL_SECONDS = watchdog_interval
    sw._restart_signal_cli = restart or (
        lambda: (restarts.append(time.monotonic()) if restarts is not None else None) or True)
    sw.post_to_joi = joi
    sw.forward_to_joi = (lambda p: forwarded.append(p)) if forwarded is not None else (lambda p: None)
    sw.forward_typing = ((lambda sender, conversation_id: typed.append((sender, conversation_id)))
                         if typed is not None else (lambda sender, conversation_id: None))
    sw.BACKLOG_SETTLE_SECONDS = settle
    sw._now_ms = clock or Clock()
    os.environ.update({"SIGNAL_ACCOUNT": ACCOUNT, "SIGNAL_CLI_BIN": sys.executable, "SIGNAL_CLI_CONFIG_DIR": SP})
    os.environ.pop("MESH_SIGNAL_POLL_SECONDS", None)
    signal.signal(signal.SIGTERM, _ignore)
    signal.signal(signal.SIGALRM, _alarm)
    result = {}
    t = threading.Thread(target=driver, name="driver", daemon=True)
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
    result["code"] = result["exc_obj"].code if isinstance(result.get("exc_obj"), SystemExit) else None
    result["reason"] = sw._shutdown_reason
    result["rpc_left"] = sw._rpc
    t.join(8)
    sw._shutting_down.set()
    for w in watchdog_threads():
        w.join(3)
    worker = getattr(sw, "_cli_worker", None)
    if worker is not None:
        worker.join(8)
    result["watchdog_left"] = len(watchdog_threads())
    signal.signal(signal.SIGTERM, _ignore)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if sw._status_notifier is not None:
        sw._status_notifier.stop()
    sw._outbound_queue.stop()
    for name, val in ORIG.items():
        setattr(sw, name, val)
    if ORIG_SETTLE is not None:
        sw.BACKLOG_SETTLE_SECONDS = ORIG_SETTLE
    if ORIG_NOW is not None:
        sw._now_ms = ORIG_NOW
    return result


http = sw.flask_app.test_client()


def push(outage_ms=0, after=DROP_AFTER, fields=True):
    """Joi's config push through the real route and HMAC hook (bootstrap first, then signed)."""
    body = dict(json.loads(json.dumps(CONFIG)))
    body.update({"timestamp_ms": real_ms(), "bootstrap_hmac_key": KEY.hex(), "bootstrap_challenge": "c" * 32})
    if fields:
        body.update({"outage_ms": outage_ms, "backlog_drop_after_ms": after})
    raw = json.dumps(body).encode()
    headers = {"Content-Type": "application/json", **hmac_auth.create_request_headers(raw, KEY)}
    t0 = time.monotonic()
    resp = http.post("/config/sync", data=raw, headers=headers)
    return resp.status_code, time.monotonic() - t0, resp.get_json()


def ping():
    """Joi's keep-alive: GET /config/status (counts as contact)."""
    return http.get("/config/status").get_json()


def ready():
    """main() is up: notifier and outbound sender started (HTTP is stubbed)."""
    return wait_for(lambda: sw._status_notifier is not None and sw._outbound_queue._thread is not None, 5)


def sigterm():
    os.kill(os.getpid(), signal.SIGTERM)


def missed_of(up_call):
    return up_call[1].get("missed")


# ---------- tests ----------

def test_no_signal_cli_before_first_push():
    starter = Starter([FakeRpc()])
    joi = FakeJoi()
    restarts = []
    ev = {}

    def driver():
        ready()
        time.sleep(0.5)  # several watchdog cycles at 0.05 s
        ev["starts_before"] = len(starter.starts)
        ev["outbound"] = http.post("/api/v1/message/outbound", json={
            "message_id": "m0", "recipient": {"transport_id": PEER}, "content": {"text": SECRET_TEXT}}).status_code
        sigterm()

    n0 = len(capture.records)
    res = run_main(starter, joi, driver, watchdog_interval=0.05, restarts=restarts)
    check("test_no_signal_cli_before_first_push: nothing started before Joi's push",
          ev.get("starts_before") == 0 and starter.starts == [], len(starter.starts))
    check("no push: watchdog never restarted or checked signal-cli", restarts == [], len(restarts))
    check("no push: outbound refused (no key yet)", ev.get("outbound") == 503, ev.get("outbound"))
    check("no push: SIGTERM -> clean stop, exit 0, nothing to close",
          res.get("returned") is True and res.get("rpc_left") is None, res)
    check("no push: no up pushed", joi.ups() == [], joi.ups())
    check("no push: no CRITICAL line", criticals(n0) == [])


def test_push_starts_signal_cli_once():
    gate = threading.Event()
    rpc = FakeRpc()
    starter = Starter([rpc, FakeRpc()], gate=gate)
    joi = FakeJoi()
    ev = {}

    def driver():
        ready()
        ev["pushes"] = [push() for _ in range(3)]  # a push storm while signal-cli is starting (start blocked)
        ev["starts_during"] = len(starter.starts)
        gate.set()
        ev["up"] = wait_for(lambda: joi.ups(), 5)
        ev["late"] = push()  # running: no second start
        time.sleep(0.3)
        sigterm()

    res = run_main(starter, joi, driver)
    pushes = ev.get("pushes") or []
    check("push storm: every push answered 200 at once (the handler never waits for signal-cli)",
          len(pushes) == 3 and all(p[0] == 200 and p[1] < 0.5 for p in pushes), [(p[0], round(p[1], 2)) for p in pushes])
    check("test_push_starts_signal_cli_once: one start for the storm and the later push",
          len(starter.starts) == 1, len(starter.starts))
    check("push storm: started in a background thread, not the request thread",
          starter.starts and starter.starts[0][0] not in ("driver", "MainThread"), [s[0] for s in starter.starts])
    check("push storm: one up", len(joi.ups()) == 1, len(joi.ups()))
    check("push storm: startup checks ran once (listAccounts + sendSyncRequest)",
          len(rpc.methods("listAccounts")) == 1 and len(rpc.methods("sendSyncRequest")) == 1, rpc.calls)
    check("push storm: SIGTERM -> closed once with 15 s, exit 0",
          res.get("returned") is True and [c[0] for c in rpc.close_calls] == [15.0], (res, rpc.close_calls))


def _backlog(T, tracked_ts):
    return [
        text(PEER, T - 20 * 60_000, "b-dm1"),
        reaction(PEER, T - 19 * 60_000),
        text(PEER2, T - 60_000, "b-dm2"),
        text(PEER, T - 1_000, "b-grp1", group=GROUP),  # Joi not addressed: never in missed (Task 16)
        text(OUTSIDER, T - 500, "b-grp2", group=GROUP),  # store_only: still reaches Joi, never in missed
        receipt(PEER, T - 30_000, [tracked_ts]),
        typing(PEER, T - 100),
        sync(T - 50),
        text(STRANGER, T - 10, "b-stranger"),  # policy drops it anyway: never counted
    ]


def test_short_outage_delivers_backlog():
    for outage, fields, name in ((DROP_AFTER - 1, True, "14:59"), (None, False, "no outage fields")):
        clock = Clock()
        T = clock.ms
        sw._delivery_tracker.register_sent(T - 600_000, PEER, f"joi-old-{name}")
        rpc = FakeRpc(backlog=_backlog(T, T - 600_000))
        starter = Starter([rpc])
        joi = FakeJoi()
        forwarded, typed = [], []

        def driver():
            ready()
            push(outage_ms=outage or 0, fields=fields)
            wait_for(lambda: joi.ups(), 5)
            wait_for(lambda: len(forwarded) >= 4 and typed, 2)
            sigterm()

        n0 = len(capture.records)
        run_main(starter, joi, driver, forwarded=forwarded, typed=typed, clock=clock)
        tags = sorted(tag_of(p) for p in forwarded)
        check(f"test_short_outage_delivers_backlog ({name}): every waiting message forwarded as today",
              tags == sorted(["b-dm1", "", "b-dm2", "b-grp1", "b-grp2"]), tags)
        check(f"short outage ({name}): receipt handled (delivered pushed), typing forwarded",
              [p["message_id"] for p in joi.status("delivered")] == [f"joi-old-{name}"] and typed == [(PEER, PEER)],
              (joi.status(), typed))
        ups = joi.ups()
        check(f"short outage ({name}): up with missed {{}}",
              len(ups) == 1 and missed_of(ups[0]) == {} and set(ups[0][1]) == UP_KEYS, [u[1] for u in ups])
        if not fields:
            warns = [r for r in capture.records[n0:] if getattr(r, "action", None) == "backlog_rule_missing"]
            check("no outage fields: one warning, backlog delivered", len(warns) == 1, len(warns))


def test_long_outage_drops_all_backlog_counts_missed():
    clock = Clock()
    T = clock.ms
    sw._delivery_tracker.register_sent(T - 700_000, PEER, "joi-old-long")
    sw._delivery_tracker.register_sent(T - 650_000, PEER, "joi-new-long")
    rpc = FakeRpc(backlog=_backlog(T, T - 700_000))
    starter = Starter([rpc])
    joi = FakeJoi()
    forwarded, typed = [], []
    ev = {}

    def driver():
        ready()
        push(outage_ms=DROP_AFTER)  # exactly 15 min: drop
        ev["up"] = wait_for(lambda: joi.ups(), 5)
        ev["forwarded_at_up"] = list(forwarded)
        ev["typed_at_up"] = list(typed)
        ev["status_at_up"] = list(joi.status())
        clock.ms = T + 2_000
        rpc.notifications.put(text(PEER, T + 1_500, "n-dm"))
        rpc.notifications.put(text(PEER, T + 1_600, "n-grp", group=GROUP))
        rpc.notifications.put(receipt(PEER, T + 1_700, [T - 650_000]))
        rpc.notifications.put(typing(PEER2, T + 1_800))
        wait_for(lambda: len(forwarded) >= 2 and typed and joi.status("delivered"), 3)
        sigterm()

    n0 = len(capture.records)
    run_main(starter, joi, driver, forwarded=forwarded, typed=typed, clock=clock)
    ups = joi.ups()
    check("test_long_outage_drops_all_backlog_counts_missed: no backlog message forwarded",
          ev.get("forwarded_at_up") == [], [tag_of(p) for p in ev.get("forwarded_at_up") or []])
    check("long outage: backlog receipt and typing dropped too",
          ev.get("typed_at_up") == [] and ev.get("status_at_up") == [], (ev.get("typed_at_up"), ev.get("status_at_up")))
    check("long outage: missed per conversation, messages only (DM by sender id; the group's messages "
          "did not address Joi: Task 16, tests/test_missed_notices.py)",
          len(ups) == 1 and missed_of(ups[0]) == {PEER: 2, PEER2: 1},
          [missed_of(u) for u in ups])
    check("test_message_after_start_delivered_when_dropping: new messages, receipt and typing delivered",
          sorted(tag_of(p) for p in forwarded) == ["n-dm", "n-grp"] and typed == [(PEER2, PEER2)]
          and [p["message_id"] for p in joi.status("delivered")] == ["joi-new-long"],
          ([tag_of(p) for p in forwarded], typed, joi.status()))
    summary = [r for r in capture.records[n0:] if getattr(r, "action", None) == "backlog_dropped"]
    check("long outage: one summary line with counts only",
          len(summary) == 1 and getattr(summary[0], "messages", None) == 5 and getattr(summary[0], "receipts", None) == 1
          and getattr(summary[0], "typing", None) == 1 and getattr(summary[0], "conversations", None) == 2,
          [(getattr(r, "messages", None), getattr(r, "receipts", None), getattr(r, "typing", None),
            getattr(r, "other", None), getattr(r, "conversations", None)) for r in summary])


def test_no_server_timestamp_uses_4s_window():
    clock = Clock()
    T = clock.ms
    rpc = FakeRpc(backlog=[text(PEER, None, "nots-1"), text(PEER2, 0, "zero-ts"), typing(PEER, None)])
    starter = Starter([rpc])
    joi = FakeJoi()
    forwarded, typed = [], []
    ev = {}

    def driver():
        ready()
        push(outage_ms=3_600_000)
        wait_for(lambda: joi.ups(), 7)
        clock.ms = T + 100
        rpc.notifications.put(text(PEER, T + 50, "ts-after"))  # has a server timestamp after the start: delivered
        clock.ms = T + 3_999
        rpc.notifications.put(text(PEER, None, "nots-late"))  # still inside the window: dropped
        wait_for(lambda: forwarded, 2)
        time.sleep(0.3)
        ev["before_edge"] = sorted(tag_of(p) for p in forwarded)
        clock.ms = T + 4_000
        rpc.notifications.put(text(PEER, None, "nots-edge"))
        rpc.notifications.put(typing(PEER2, None))
        wait_for(lambda: len(forwarded) >= 2 and typed, 3)
        sigterm()

    n0 = len(capture.records)
    # the window is the settle time (fake clock here); the real 4 s wait runs too
    run_main(starter, joi, driver, forwarded=forwarded, typed=typed, clock=clock, settle=4)
    ups = joi.ups()
    check("test_no_server_timestamp_uses_4s_window: no (or 0) server timestamp in the first 4 s -> dropped, counted",
          len(ups) == 1 and missed_of(ups[0]) == {PEER: 1, PEER2: 1}, [missed_of(u) for u in ups])
    check("4 s window: a message with a server timestamp after the start is delivered inside the window; "
          "one without is dropped until 4 s", ev.get("before_edge") == ["ts-after"], ev.get("before_edge"))
    check("4 s window: from 4 s on, messages and typing without a server timestamp are delivered",
          sorted(tag_of(p) for p in forwarded) == ["nots-edge", "ts-after"] and typed == [(PEER2, PEER2)],
          ([tag_of(p) for p in forwarded], typed))
    late = [r for r in capture.records[n0:] if getattr(r, "action", None) == "backlog_dropped_after_up"]
    check("4 s window: a drop after up is logged (not in missed)", len(late) == 1, len(late))


def test_up_after_4s_with_missed_and_quiet_since():
    check("constant: settle wait 4 s", ORIG_SETTLE == 4, ORIG_SETTLE)
    clock = Clock()
    T = clock.ms
    rpc = FakeRpc(backlog=[text(PEER, T - 60_000, "old")])
    starter = Starter([rpc])
    joi = FakeJoi()
    ev = {}

    def driver():
        ready()
        ev["push"] = push(outage_ms=DROP_AFTER + 1)
        ev["t_push"] = time.monotonic()
        wait_for(lambda: joi.ups(), 7)
        sigterm()

    run_main(starter, joi, driver, settle=ORIG_SETTLE if ORIG_SETTLE is not None else 4, clock=clock)
    ups = joi.ups()
    syncs = rpc.methods("sendSyncRequest")
    first_pop = next((p[0] for p in rpc.pops), None)
    if ups and syncs and first_pop is not None:
        after_ready = ups[0][2] - syncs[0][2]
        check("test_up_after_4s_with_missed_and_quiet_since: up 4 s after ready (not at the push)",
              3.9 <= after_ready <= 5.0 and ups[0][2] - ev["t_push"] >= 3.9, f"{after_ready:.2f}s after ready")
        check("up: the receive loop ran during the wait (backlog handled before up)", first_pop < ups[0][2])
    else:
        check("test_up_after_4s_with_missed_and_quiet_since: up 4 s after ready", False, (len(ups), len(syncs), first_pop))
    check("up payload: event, epoch, unsent [], joi_quiet_since None (first start), missed",
          len(ups) == 1 and ups[0][1] == {"event": "up", "epoch": sw._outbound_epoch, "unsent": [],
                                          "joi_quiet_since": None, "missed": {PEER: 1}},
          [u[1] for u in ups])


def test_staleness_stops_signal_cli_gracefully_and_pauses_watchdog():
    clock = Clock()
    T = clock.ms
    rpc1, rpc2 = FakeRpc(), FakeRpc(backlog=[text(PEER2, T - 1_000, "while-away")])
    starter = Starter([rpc1, rpc2])
    joi = FakeJoi()
    restarts = []
    forwarded = []
    ev = {}
    alive = threading.Event()
    alive.set()

    def keepalive():
        while alive.is_set():
            ping()
            time.sleep(0.02)

    def driver():
        ready()
        ka = threading.Thread(target=keepalive, daemon=True)
        ka.start()  # Joi's keep-alive runs from the start (no staleness during the bring-up)
        push()
        wait_for(lambda: joi.ups(), 5)
        wait_for(lambda: len([c for c in rpc1.methods("listAccounts") if "_watchdog_loop" in c[1]]) >= 2, 3)
        ev["epoch1"] = sw._outbound_epoch
        alive.clear()
        ka.join(1)
        ev["last_contact"] = sw._last_joi_contact
        ev["paused"] = wait_for(lambda: rpc1.close_calls, 3)
        ev["hmac_after"] = sw._config_state.is_hmac_configured()
        ev["epoch2"] = sw._outbound_epoch
        n_checks = len(rpc1.calls)
        n_pops = len(rpc1.pops)
        time.sleep(0.6)  # six watchdog cycles while paused
        ev["checks_while_paused"] = len(rpc1.calls) - n_checks
        ev["pops_while_paused"] = len(rpc1.pops) - n_pops
        ev["starts_while_paused"] = len(starter.starts)
        ev["status_paused"] = http.get("/health").get_json()
        alive.set()
        ka = threading.Thread(target=keepalive, daemon=True)
        ka.start()
        ev["push2"] = push(outage_ms=3 * 60_000)
        wait_for(lambda: len(joi.ups()) >= 2, 5)
        wait_for(lambda: forwarded, 2)
        time.sleep(0.2)
        sigterm()
        wait_for(lambda: sw._exit_now.is_set(), 5)
        alive.clear()

    run_main(starter, joi, driver, watchdog_interval=0.1, restarts=restarts, forwarded=forwarded, clock=clock)
    ups = joi.ups()
    check("test_staleness_stops_signal_cli_gracefully_and_pauses_watchdog: signal-cli closed once with 15 s",
          ev.get("paused") and [c[0] for c in rpc1.close_calls] == [15.0], rpc1.close_calls)
    check("staleness: closed in its own thread (not the watchdog, not a request)",
          rpc1.close_calls and "_watchdog_loop" not in rpc1.close_calls[0][1]
          and rpc1.close_calls[0][1] not in ("driver", "MainThread"), [c[1] for c in rpc1.close_calls])
    check("staleness: the existing flush still ran (key cleared, new epoch)",
          ev.get("hmac_after") is False and ev.get("epoch2") != ev.get("epoch1"), ev)
    check("staleness: no health check, restart or start while paused",
          ev.get("checks_while_paused") == 0 and restarts == [] and ev.get("starts_while_paused") == 1,
          (ev.get("checks_while_paused"), len(restarts), ev.get("starts_while_paused")))
    check("staleness: the receive loop waits (at most one poll in flight)", (ev.get("pops_while_paused") or 0) <= 1,
          ev.get("pops_while_paused"))
    st = (ev.get("status_paused") or {}).get("signal_cli", {})
    check("staleness: /health says stopped, no pid", st.get("state") == "stopped" and st.get("pid") is None, st)
    check("staleness: the next push starts signal-cli again", len(starter.starts) == 2 and ev.get("push2", (0,))[0] == 200,
          len(starter.starts))
    check("staleness: second up after the pause carries joi_quiet_since (last contact, ms) and the new epoch",
          len(ups) == 2 and ups[1][1]["joi_quiet_since"] == int(ev["last_contact"] * 1000)
          and ups[1][1]["epoch"] == ev.get("epoch2") and ups[1][1]["missed"] == {},
          [u[1] for u in ups])
    check("staleness: 3 min outage -> message waiting during the pause delivered",
          [tag_of(p) for p in forwarded] == ["while-away"], [tag_of(p) for p in forwarded])
    check("staleness: SIGTERM -> second signal-cli closed once by main, the first never again",
          [c[0] for c in rpc2.close_calls] == [15.0] and len(rpc1.close_calls) == 1, (rpc1.close_calls, rpc2.close_calls))


def test_watchdog_leaves_a_pausing_signal_cli_alone():
    """The cycle that pauses signal-cli runs on before the worker marks it stopping: still no check."""
    restarts = []
    saved = (sw.WATCHDOG_INTERVAL_SECONDS, sw._restart_signal_cli)
    sw.WATCHDOG_INTERVAL_SECONDS = 0.02
    sw._restart_signal_cli = lambda: restarts.append(1) or True
    try:
        for want, name in (((0, DROP_AFTER), "control: Joi wants it running"), (None, "pause requested")):
            fresh_state()
            rpc = FakeRpc()
            rpc.alive = False  # a dead signal-cli: the watchdog would restart it
            sw._rpc, sw._cli_state, sw._cli_want = rpc, "running", want
            restarts.clear()
            t = threading.Thread(target=sw._watchdog_loop, daemon=True)
            t.start()
            time.sleep(0.2)
            sw._shutting_down.set()
            t.join(1)
            if want is None:
                check("watchdog: pause requested (state still running) -> no check, no restart",
                      restarts == [] and rpc.calls == [], (len(restarts), rpc.calls))
            else:
                check("watchdog control: running for Joi -> a dead signal-cli is restarted", len(restarts) >= 1)
    finally:
        sw.WATCHDOG_INTERVAL_SECONDS, sw._restart_signal_cli = saved
        sw._rpc = None


def test_unlink_at_bringup_exits_78():
    for name, rpc in (("listAccounts lists no number", FakeRpc(accounts=[])),
                      ("sendSyncRequest: account does not exist",
                       FakeRpc(sync_error={"code": -32602, "message": "Specified account does not exist"}))):
        starter = Starter([rpc])
        joi = FakeJoi()

        def driver():
            ready()
            push()

        n0 = len(capture.records)
        res = run_main(starter, joi, driver)
        crit = criticals(n0)
        check(f"test_unlink_at_bringup_exits_78 ({name}): SystemExit(78)", res.get("code") == 78, res.get("exc_obj") or res)
        check(f"unlink at bring-up ({name}): one CRITICAL line, source startup",
              len(crit) == 1 and crit[0].getMessage() == CRITICAL_TEXT and getattr(crit[0], "source", None) == "startup",
              [(r.getMessage(), getattr(r, "source", None)) for r in crit])
        check(f"unlink at bring-up ({name}): signal-cli closed exactly once, with 15 s, not by a request",
              [c[0] for c in rpc.close_calls] == [15.0] and rpc.close_calls[0][1] != "driver", rpc.close_calls)
        check(f"unlink at bring-up ({name}): no up, lifecycle reason signal_unlinked",
              joi.ups() == [] and [d.get("reason") for d in joi.downs()] == ["signal_unlinked"], joi.calls)
        if name.startswith("listAccounts"):
            check("unlink at listAccounts: server test skipped", rpc.methods("sendSyncRequest") == [])

    # a SIGTERM stop already under way: the unlink found by the bring-up changes nothing (Task 10 minor)
    rpc = FakeRpc(accounts=[])
    rpc.list_gate = threading.Event()
    starter = Starter([rpc])
    joi = FakeJoi()

    def driver():
        ready()
        push()
        wait_for(lambda: rpc.calls, 3)  # listAccounts is waiting
        sigterm()
        wait_for(sw._shutting_down.is_set, 2)
        rpc.list_gate.set()

    n0 = len(capture.records)
    res = run_main(starter, joi, driver)
    check("unlink found during a SIGTERM stop: exit code is the stored one (0), no CRITICAL line",
          res.get("returned") is True and sw._exit_code == 0 and criticals(n0) == [], (res, criticals(n0)))
    check("unlink found during a SIGTERM stop: closed exactly once, with 15 s", [c[0] for c in rpc.close_calls] == [15.0],
          rpc.close_calls)


def test_failed_bringup_exits_1():
    cases = [
        ("listAccounts answers an error", FakeRpc(), {"error": {"code": -1, "message": f"boom {ACCOUNT}"}}),
        ("listAccounts raises", FakeRpc(), RuntimeError(f"Timeout waiting for JSON-RPC response: listAccounts. stderr: {ACCOUNT}")),
        ("signal-cli does not start", OSError(f"exec failed {ACCOUNT}"), None),
    ]
    for name, rpc, answer in cases:
        if answer is not None:
            rpc.list_answers = [answer]
        starter = Starter([rpc])
        joi = FakeJoi()

        def driver():
            ready()
            push()

        n0 = len(capture.records)
        res = run_main(starter, joi, driver)
        check(f"test_failed_bringup_exits_1 ({name}): SystemExit(1)", res.get("code") == 1, res.get("exc_obj") or res)
        if isinstance(rpc, FakeRpc):
            check(f"failed bring-up ({name}): closed exactly once, with 15 s", [c[0] for c in rpc.close_calls] == [15.0],
                  rpc.close_calls)
            check(f"failed bring-up ({name}): no server test", rpc.methods("sendSyncRequest") == [])
        check(f"failed bring-up ({name}): no up, lifecycle reason signal_cli_failed, no CRITICAL",
              joi.ups() == [] and [d.get("reason") for d in joi.downs()] == ["signal_cli_failed"] and criticals(n0) == [],
              joi.calls)
        leaked = [blob(r)[:160] for r in capture.records[n0:] if ACCOUNT in blob(r)]
        check(f"failed bring-up ({name}): no signal-cli text or number logged", not leaked, leaked[:1])


def test_shutdown_in_every_state():
    # mid-bring-up: signal-cli is starting (the start itself is slow)
    gate = threading.Event()
    rpc = FakeRpc()
    starter = Starter([rpc], gate=gate)
    joi = FakeJoi()

    def driver():
        ready()
        push()
        time.sleep(0.2)
        sigterm()
        wait_for(sw._exit_now.is_set, 3)
        time.sleep(0.2)
        gate.set()

    res = run_main(starter, joi, driver)
    check("shutdown mid-bring-up: clean stop (exit 0), signal-cli closed once with 15 s, never published",
          res.get("returned") is True and [c[0] for c in rpc.close_calls] == [15.0] and rpc.pops == [], (res, rpc.close_calls))
    check("shutdown mid-bring-up: no checks after the stop began, no up", rpc.calls == [] and joi.ups() == [],
          (rpc.calls, joi.ups()))

    # during the settle wait: signal-cli is published, up not yet pushed
    rpc = FakeRpc()
    starter = Starter([rpc])
    joi = FakeJoi()

    def driver():
        ready()
        push()
        wait_for(lambda: rpc.pops, 3)
        sigterm()

    res = run_main(starter, joi, driver, settle=3.0)
    check("shutdown during the 4 s wait: exit 0, no up, closed once with 15 s by main",
          res.get("returned") is True and joi.ups() == [] and [c[0] for c in rpc.close_calls] == [15.0]
          and rpc.close_calls[0][1] == "MainThread", (res, joi.ups(), rpc.close_calls))

    # paused (Joi stale, signal-cli stopped), then SIGTERM
    rpc = FakeRpc()
    starter = Starter([rpc])
    joi = FakeJoi()

    def driver():
        ready()
        push()
        wait_for(lambda: joi.ups(), 5)
        sw._config_state.clear_hmac()
        sw._flush_for_stale_joi()  # what the watchdog does when Joi goes stale
        wait_for(lambda: rpc.close_calls, 3)
        time.sleep(0.2)
        sigterm()

    res = run_main(starter, joi, driver)
    check("shutdown while paused: exit 0, signal-cli closed exactly once (by the pause), nothing restarted",
          res.get("returned") is True and [c[0] for c in rpc.close_calls] == [15.0] and len(starter.starts) == 1
          and res.get("rpc_left") is None, (res, rpc.close_calls))

    # while the pause is closing signal-cli (slow graceful exit): main waits for it, never closes twice
    rpc = FakeRpc()
    rpc.close_gate = threading.Event()
    starter = Starter([rpc])
    joi = FakeJoi()
    ev = {}

    def driver():
        ready()
        push()
        wait_for(lambda: joi.ups(), 5)
        sw._config_state.clear_hmac()
        sw._flush_for_stale_joi()
        time.sleep(0.2)
        sigterm()
        wait_for(sw._exit_now.is_set, 3)
        time.sleep(0.3)
        ev["main_waited"] = not ev.get("main_done")
        rpc.close_gate.set()

    res = run_main(starter, joi, driver)
    ev["main_done"] = True
    check("shutdown during the pause's close: main waits for it, closed exactly once, exit 0",
          res.get("returned") is True and ev.get("main_waited") is True and len(rpc.close_calls) == 1
          and res["end"] >= rpc.close_calls[0][3], (res, rpc.close_calls))


def test_pause_and_push_never_overlap():
    """A push during the pause's close starts signal-cli only after the close; a pause during a
    bring-up ends that bring-up (closed, no up) and the next push starts a fresh one."""
    rpc1, rpc2 = FakeRpc(), FakeRpc()
    rpc1.close_gate = threading.Event()
    starter = Starter([rpc1, rpc2])
    joi = FakeJoi()
    ev = {}

    def driver():
        ready()
        push()
        wait_for(lambda: joi.ups(), 5)
        sw._config_state.clear_hmac()
        sw._flush_for_stale_joi()
        time.sleep(0.2)
        ev["push"] = push()  # Joi is back while signal-cli is still closing
        time.sleep(0.3)
        ev["starts_during_close"] = len(starter.starts)
        rpc1.close_gate.set()
        wait_for(lambda: len(joi.ups()) >= 2, 5)
        sigterm()

    run_main(starter, joi, driver)
    check("push during the pause's close: answered at once, no second signal-cli before the close ends",
          ev.get("push", (0, 9))[0] == 200 and ev["push"][1] < 0.5 and ev.get("starts_during_close") == 1,
          (ev.get("push"), ev.get("starts_during_close")))
    check("push during the pause's close: started after the close finished, then up",
          len(starter.starts) == 2 and rpc1.close_calls and starter.starts[1][1] >= rpc1.close_calls[0][3]
          and len(joi.ups()) == 2, (len(starter.starts), rpc1.close_calls))

    # pause while a bring-up is in its checks
    rpc1, rpc2 = FakeRpc(), FakeRpc()
    rpc1.list_gate = threading.Event()
    starter = Starter([rpc1, rpc2])
    joi = FakeJoi()

    def driver():
        ready()
        push()
        wait_for(lambda: rpc1.calls, 3)
        sw._config_state.clear_hmac()
        sw._flush_for_stale_joi()
        push()  # Joi back again before the first bring-up noticed
        rpc1.list_gate.set()
        wait_for(lambda: joi.ups(), 5)
        time.sleep(0.2)
        sigterm()

    run_main(starter, joi, driver)
    ups = joi.ups()
    check("pause during bring-up: that signal-cli closed once (15 s), never published",
          [c[0] for c in rpc1.close_calls] == [15.0] and rpc1.pops == [], (rpc1.close_calls, len(rpc1.pops)))
    check("pause during bring-up: a fresh start after it closed, one up with the current epoch",
          len(starter.starts) == 2 and starter.starts[1][1] >= rpc1.close_calls[0][3] and len(ups) == 1
          and ups[0][1]["epoch"] == sw._outbound_epoch, (len(starter.starts), [u[1] for u in ups]))


def test_outage_fields_not_in_config_hash():
    # Joi's real ConfigPushClient (server.py, via AST) and PolicyManager, pushing into mesh's real route
    server = str(REPO / "execution/joi/api/server.py")
    tree = ast.parse(open(server).read())
    cls = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ConfigPushClient"]
    spec = importlib.util.spec_from_file_location("joi_policy_manager",
                                                  str(REPO / "execution/joi/api/policy_manager.py"))
    pm_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pm_mod)
    tmp = os.path.join(SP, "out", f"policy-{os.getpid()}.json")
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    with open(tmp, "w") as f:
        json.dump(CONFIG, f)
    policy = pm_mod.PolicyManager(tmp)

    class Resp:
        def __init__(self, r):
            self.r = r

        def raise_for_status(self):
            if self.r.status_code >= 400:
                raise RuntimeError(f"http {self.r.status_code}")

        def json(self):
            return self.r.get_json()

    class MeshViaFlask:
        def __init__(self):
            self.bodies = []

        def post(self, url, content=None, headers=None):
            self.bodies.append(json.loads(content))
            return Resp(http.post(url.replace("http://mesh", ""), data=content, headers=headers))

        def get(self, url, timeout=None):
            return Resp(http.get(url.replace("http://mesh", "")))

    mesh = MeshViaFlask()
    outage = {"ms": 0}
    ns = {"Optional": Optional, "threading": threading, "time": time, "json": json, "secrets": secrets,
          "hashlib": hashlib, "_hmac_lib": _hmac_lib, "logger": logging.getLogger("joi.test"),
          "httpx": types.SimpleNamespace(HTTPStatusError=type("HTTPStatusError", (Exception,), {})),
          "PolicyManager": object, "_get_current_hmac_secret": lambda: KEY,
          "create_request_headers": hmac_auth.create_request_headers, "_get_mesh_client": lambda: mesh,
          "current_outage_ms": lambda: outage["ms"], "BACKLOG_DROP_AFTER_MS": DROP_AFTER}
    exec(compile(ast.Module(body=cls, type_ignores=[]), server, "exec"), ns)
    fresh_state()
    sw._shutting_down.set()  # no bring-up from these pushes: this test is about the hash only
    try:
        client = ns["ConfigPushClient"]("http://mesh", policy)
        outage["ms"] = 5 * 60_000
        ok1, h1 = client.push_config(force=True)
        outage["ms"] = 3 * 3_600_000
        ok2, h2 = client.push_config(force=True)
        sync = client.check_mesh_sync()
        b1, b2 = (mesh.bodies + [{}, {}])[:2]
        check("test_outage_fields_not_in_config_hash: Joi's push carries both fields",
              b1.get("outage_ms") == 5 * 60_000 and b2.get("outage_ms") == 3 * 3_600_000
              and b1.get("backlog_drop_after_ms") == DROP_AFTER, (b1.get("outage_ms"), b2.get("outage_ms")))
        check("outage hash: mesh's hash equals Joi's policy hash on both pushes (outage changed in between)",
              ok1 and ok2 and h1 == h2 == policy.get_config_hash(), (h1[:12], h2[:12], policy.get_config_hash()[:12]))
        check("outage hash: Joi's drift check stays in sync", sync == (True, "in_sync"), sync)
        st1 = http.post("/config/sync", data=json.dumps({**CONFIG, "outage_ms": 1, "backlog_drop_after_ms": 2}),
                        headers={"Content-Type": "application/json",
                                 **hmac_auth.create_request_headers(
                                     json.dumps({**CONFIG, "outage_ms": 1, "backlog_drop_after_ms": 2}).encode(), KEY)})
        raw = json.dumps(CONFIG).encode()
        st2 = http.post("/config/sync", data=raw, headers={"Content-Type": "application/json",
                                                            **hmac_auth.create_request_headers(raw, KEY)})
        check("outage hash: mesh hash with and without the fields is the same",
              st1.status_code == 200 and st2.status_code == 200
              and st1.get_json()["data"]["config_hash"] == st2.get_json()["data"]["config_hash"] == policy.get_config_hash(),
              (st1.status_code, st2.status_code))
        check("outage hash: the fields are not kept in mesh's config",
              "outage_ms" not in sw._config_state._config and "backlog_drop_after_ms" not in sw._config_state._config)
    finally:
        sw._shutting_down.clear()
        os.remove(tmp)


# ---------- fix round 1: clock checks apart from waiting time; the up race ----------

CLOCK_TEXT = "Mesh clock is off by more than 5 minutes; check NTP"


def test_waiting_message_not_rejected_by_age():
    """Waited 10 min on Signal's server (outage under 15 min): delivered, its clock was right."""
    clock = Clock()
    T = clock.ms
    sent = real_ms() - 10 * 60_000
    rpc = FakeRpc(backlog=[text(PEER, sent + 800, "waited-10min", sent=sent, delivered=T - 2_000)])
    starter = Starter([rpc])
    joi = FakeJoi()
    forwarded = []

    def driver():
        ready()
        push(outage_ms=12 * 60_000)
        wait_for(lambda: forwarded, 3)
        sigterm()

    n0 = len(capture.records)
    run_main(starter, joi, driver, forwarded=forwarded, clock=clock)
    check("test_waiting_message_not_rejected_by_age: waited 10 min, outage 12 min -> delivered",
          [tag_of(p) for p in forwarded] == ["waited-10min"], [tag_of(p) for p in forwarded])
    check("waiting message: not dropped as timestamp_out_of_window",
          not [r for r in capture.records[n0:] if getattr(r, "reason", None) == "timestamp_out_of_window"])
    check("waiting message: no mesh clock alarm from the start burst",
          not [r for r in capture.records[n0:] if getattr(r, "action", None) in ("clock_skew", "clock_skew_suspect")])


def test_sender_clock_off_rejected():
    # the policy itself: the sender's clock against Signal's receive time, else against now
    pol = sw.MeshPolicy()
    pol.update_from_config(json.loads(json.dumps(CONFIG)))
    now = real_ms()

    def decide(sent, server_ts, sender=PEER):
        p = {"sender": {"transport_id": sender}, "conversation": {"type": "direct", "id": sender},
             "content": {"type": "text", "text": "x"}, "timestamp": sent,
             "metadata": {"mesh_received_at": now, "server_received_at": server_ts}}
        return pol.evaluate_inbound(p).reason

    check("policy: sent 10 min ago, Signal got it then -> ok (waiting is not a clock fault)",
          decide(now - 600_000, now - 599_000) == "ok", decide(now - 600_000, now - 599_000))
    check("policy: sender clock 6 min behind Signal's receive time -> timestamp_out_of_window",
          decide(now - 360_000 - 1_000, now - 1_000) == "timestamp_out_of_window")
    check("policy: sender clock 6 min ahead of Signal's receive time -> timestamp_out_of_window",
          decide(now + 360_000, now) == "timestamp_out_of_window")
    check("policy: 4 min apart -> ok", decide(now - 240_000, now) == "ok")
    check("policy: no server time -> today's check against now (6 min old: rejected, 1 min: ok)",
          decide(now - 360_000, None) == "timestamp_out_of_window" and decide(now - 60_000, None) == "ok")
    check("policy: the 5-minute value is still max_timestamp_skew_ms (Joi-pushed)",
          pol.max_timestamp_skew_ms == 300_000)

    # end to end: a fresh message whose sender clock is off is rejected; its neighbours are delivered
    clock = Clock()
    T = clock.ms
    rpc = FakeRpc()
    starter = Starter([rpc])
    joi = FakeJoi()
    forwarded = []

    def driver():
        ready()
        push()
        wait_for(lambda: joi.ups(), 5)
        clock.ms = T + 10_000
        srv = real_ms()
        rpc.notifications.put(text(PEER, srv, "clock-off", sent=srv - 7 * 60_000, delivered=clock.ms))
        rpc.notifications.put(text(PEER, srv, "clock-ok", sent=srv - 2_000, delivered=clock.ms))
        rpc.notifications.put(text(PEER2, None, "no-server-old", sent=srv - 7 * 60_000))
        rpc.notifications.put(text(PEER2, None, "no-server-fresh", sent=srv - 1_000))
        wait_for(lambda: len(forwarded) >= 2, 3)
        time.sleep(0.2)
        sigterm()

    n0 = len(capture.records)
    res = run_main(starter, joi, driver, forwarded=forwarded, clock=clock)
    check("test_sender_clock_off_rejected: off by 7 min against Signal's time -> rejected; fallback to now works",
          sorted(tag_of(p) for p in forwarded) == ["clock-ok", "no-server-fresh"], [tag_of(p) for p in forwarded])
    drops = [r for r in capture.records[n0:] if getattr(r, "reason", None) == "timestamp_out_of_window"]
    check("sender clock: two rejections, as timestamp_out_of_window", len(drops) == 2, len(drops))
    check("sender clock: mesh keeps running (normal stop)", res.get("returned") is True and criticals(n0) == [], res)


def attachment(source, server_ts, tag, delivered=None, sent=None):
    """A message with an attachment (signal-cli downloads it before handing the envelope over)."""
    dm = {"timestamp": _sent(server_ts, sent), "message": f"{tag} {SECRET_TEXT}",
          "attachments": [{"contentType": "image/jpeg", "filename": None, "id": f"att-{tag}", "size": 900_000}]}
    return _env(source, server_ts, sent=sent, delivered=delivered, dataMessage=dm)


def _probe(kind, delivered, i):
    """One fresh envelope of `kind` delivered at `delivered` (None: no delivery time)."""
    server_ts = None if delivered is None else delivered - 5
    if kind == "receipt":
        return receipt(PEER, server_ts, [1]) if delivered is None else _env(
            PEER, server_ts, delivered=delivered, receiptMessage={"when": server_ts, "isDelivery": True,
                                                                  "isRead": False, "isViewed": False, "timestamps": [1]})
    if kind == "attachment":
        return attachment(PEER, server_ts, f"att{i}", delivered=delivered)
    return typing(PEER, server_ts, delivered=delivered)


def _clock_run(offsets, name, settle=SETTLE, hold=False, unstamped=()):
    """Fresh envelopes after up whose delivery time is mesh's clock minus each offset (ms; None: no
    delivery time); an item may be (kind, offset) with kind typing (default), receipt or attachment.
    hold: Joi's message "held-1" is queued first and cannot be sent (transient errors). unstamped:
    the indexes of envelopes without the reader's arrival stamp (the others are stamped on time).
    Returns (run result, joi, rpc, records, events); events["strikes"] is the count after each envelope."""
    clock = Clock()
    T = clock.ms
    rpc = FakeRpc()
    rpc.stamp = not unstamped
    if hold:
        rpc.send_error = {"code": -5, "message": "Rate limit exceeded"}  # transient: the message stays queued
    starter = Starter([rpc])
    joi = FakeJoi()
    forwarded = []
    ev = {}

    def driver():
        ready()
        push()
        wait_for(lambda: joi.ups(), 5)
        if hold:
            ev["queued"] = http_out("held-1")
            wait_for(lambda: rpc.methods("send"), 2)
        clock.ms = T + 30_000  # well past the start burst
        ev["strikes"] = []
        for i, item in enumerate(offsets):
            kind, off = item if isinstance(item, tuple) else ("typing", item)
            delivered = None if off is None else clock.ms - off
            n = _probe(kind, delivered, i)
            if unstamped and i not in unstamped:
                n[STAMP] = clock.ms
            rpc.notifications.put(n)
            wait_for(lambda: not rpc.notifications.qsize(), 2)
            time.sleep(0.05)
            ev["strikes"].append(sw._clock_strikes)
        if not wait_for(sw._shutting_down.is_set, 1.5):
            sigterm()

    n0 = len(capture.records)
    res = run_main(starter, joi, driver, forwarded=forwarded, clock=clock, settle=settle)
    return res, joi, rpc, capture.records[n0:], ev


def http_out(mid):
    """Joi's outbound message through the real route (signed with the pushed key)."""
    body = json.dumps({"message_id": mid, "recipient": {"transport_id": PEER}, "content": {"text": f"{mid} {SECRET_TEXT}"}})
    headers = {"Content-Type": "application/json", **hmac_auth.create_request_headers(body.encode(), KEY)}
    return http.post("/api/v1/message/outbound", data=body, headers=headers).status_code


def test_mesh_clock_off_two_in_a_row_stops_78():
    for offsets, name in (([6 * 60_000, 6 * 60_000], "mesh clock 6 min ahead"),
                          ([-7 * 60_000, -7 * 60_000], "mesh clock 7 min behind")):
        res, joi, rpc, recs, ev = _clock_run(offsets, name, hold=True)
        crit = [r for r in recs if r.levelno >= logging.CRITICAL]
        check(f"test_mesh_clock_off_two_in_a_row_stops_78 ({name}): exit 78", res.get("code") == 78,
              res.get("exc_obj") or res)
        standard = set(logging.LogRecord("x", logging.INFO, "x", 1, "x", (), None).__dict__) | {"message", "asctime"}
        extras = [set(r.__dict__) - standard for r in crit]
        check(f"mesh clock ({name}): one CRITICAL line, exact text, action clock_skew, counts/offset only",
              len(crit) == 1 and crit[0].getMessage() == CLOCK_TEXT and getattr(crit[0], "action", None) == "clock_skew"
              and all(isinstance(getattr(crit[0], k), int) for k in extras[0] - {"action"})
              and not any(i in blob(crit[0]) for i in IDS),
              [(r.getMessage(), sorted(e)) for r, e in zip(crit, extras)])
        downs = joi.downs()
        check(f"mesh clock ({name}): lifecycle reason clock_skew, the held message unsent (no send once "
              "stopping, never failed)",
              ev.get("queued") == 202 and [d.get("reason") for d in downs] == ["clock_skew"]
              and downs[0].get("unsent") == ["held-1"] and not [c for c in rpc.methods("send") if c[3]]
              and joi.status("failed") == [],
              (ev.get("queued"), downs, [c[3] for c in rpc.methods("send")]))
        check(f"mesh clock ({name}): signal-cli closed exactly once, with 15 s", [c[0] for c in rpc.close_calls] == [15.0],
              rpc.close_calls)


def test_mesh_clock_off_once_no_stop():
    res, joi, rpc, recs, ev = _clock_run([6 * 60_000, 1_000, 2_000], "once")
    check("test_mesh_clock_off_once_no_stop: one envelope off -> keeps running, normal stop",
          res.get("returned") is True and not [r for r in recs if r.levelno >= logging.CRITICAL]
          and [d.get("reason") for d in joi.downs()] == ["stop"], (res, joi.downs()))
    warn = [r for r in recs if getattr(r, "action", None) == "clock_skew_suspect"]
    check("mesh clock once: one warning with the offset, no ids", len(warn) == 1
          and not any(i in blob(warn[0]) for i in IDS), len(warn))


def test_mesh_clock_reset_by_good_envelope():
    res, joi, rpc, recs, ev = _clock_run([6 * 60_000, 1_000, 6 * 60_000, None, 2_000], "reset")
    check("test_mesh_clock_reset_by_good_envelope: off, good, off -> no stop (an envelope without a "
          "delivery time neither counts nor resets)",
          res.get("returned") is True and not [r for r in recs if r.levelno >= logging.CRITICAL], res)
    res, joi, rpc, recs, ev = _clock_run([6 * 60_000, 1_000, 6 * 60_000, None, 6 * 60_000], "reset then two")
    check("mesh clock reset: off, good, off, (none), off -> the last two count in a row: exit 78",
          res.get("code") == 78 and [d.get("reason") for d in joi.downs()] == ["clock_skew"], (res, joi.downs()))


def test_attachment_slow_handover_no_stop():
    """Attachments are downloaded before signal-cli hands the envelope over (a flaky link can take
    minutes): they neither count toward nor reset the mesh-clock count."""
    res, joi, rpc, recs, ev = _clock_run([("attachment", 10 * 60_000), ("attachment", 10 * 60_000), 1_000], "att")
    check("test_attachment_slow_handover_no_stop: two attachment envelopes 10 min old -> no stop",
          res.get("returned") is True and not [r for r in recs if r.levelno >= logging.CRITICAL]
          and [d.get("reason") for d in joi.downs()] == ["stop"], (res, joi.downs()))
    check("attachment handover: the count is unchanged (0, 0), no warning",
          (ev.get("strikes") or [])[:2] == [0, 0] and not [r for r in recs if getattr(r, "action", None) == "clock_skew_suspect"],
          ev.get("strikes"))
    res, joi, rpc, recs, ev = _clock_run([6 * 60_000, ("attachment", 10 * 60_000), ("attachment", 2_000), 1_000],
                                         "att after one off")
    check("attachment handover: one probe off, then attachments (late or on time) -> count stays 1, "
          "the next good probe resets it, no stop",
          (ev.get("strikes") or []) == [1, 1, 1, 0] and res.get("returned") is True
          and not [r for r in recs if r.levelno >= logging.CRITICAL], (ev.get("strikes"), res))
    # the sender-clock check still applies to messages with attachments
    clock = Clock()
    T = clock.ms
    rpc = FakeRpc()
    starter = Starter([rpc])
    joi = FakeJoi()
    forwarded = []

    def driver():
        ready()
        push()
        wait_for(lambda: joi.ups(), 5)
        clock.ms = T + 30_000
        srv = real_ms()
        rpc.notifications.put(attachment(PEER, srv, "att-badclock", sent=srv - 7 * 60_000, delivered=clock.ms))
        rpc.notifications.put(attachment(PEER, srv, "att-okclock", sent=srv - 1_000, delivered=clock.ms))
        wait_for(lambda: forwarded, 3)
        time.sleep(0.2)
        sigterm()

    run_main(starter, joi, driver, forwarded=forwarded, clock=clock)
    check("attachment: the sender-clock check still applies (7 min off rejected, 1 s delivered)",
          [tag_of(p) for p in forwarded] == ["att-okclock"], [tag_of(p) for p in forwarded])


def test_receipt_probes_count():
    res, joi, rpc, recs, ev = _clock_run([("receipt", 6 * 60_000), ("receipt", 6 * 60_000)], "receipts")
    crit = [r for r in recs if r.levelno >= logging.CRITICAL]
    check("test_receipt_probes_count: two receipts off by 6 min -> exit 78, reason clock_skew",
          res.get("code") == 78 and [d.get("reason") for d in joi.downs()] == ["clock_skew"]
          and len(crit) == 1 and crit[0].getMessage() == CLOCK_TEXT, (res.get("exc_obj") or res, joi.downs()))
    res, joi, rpc, recs, ev = _clock_run([("receipt", 6 * 60_000), ("attachment", 1_000), 6 * 60_000],
                                         "receipt, attachment, typing")
    check("receipt probes: receipt off, an attachment between, typing off -> still two in a row: exit 78",
          res.get("code") == 78 and ev.get("strikes", [])[:2] == [1, 1], (res.get("code"), ev.get("strikes")))


def test_retried_cached_envelopes_not_judged():
    """signal-cli re-emits cached envelopes it retries at start with their old delivery time: the
    start burst is not judged (it would stop mesh for a clock that is right)."""
    clock = Clock()
    T = clock.ms
    old = T - 3 * 3_600_000
    rpc = FakeRpc(backlog=[text(PEER, old, "cached-1", sent=old, delivered=old + 10),
                           text(PEER2, old + 50, "cached-2", sent=old + 50, delivered=old + 60),
                           typing(PEER, old + 70, delivered=old + 80)])
    starter = Starter([rpc])
    joi = FakeJoi()
    forwarded = []

    def driver():
        ready()
        push(outage_ms=60_000)
        wait_for(lambda: joi.ups(), 5)
        sigterm()

    n0 = len(capture.records)
    res = run_main(starter, joi, driver, forwarded=forwarded, clock=clock)
    check("test_retried_cached_envelopes_not_judged: old delivery times in the start burst -> no stop, up pushed",
          res.get("returned") is True and len(joi.ups()) == 1 and criticals(n0) == []
          and not [r for r in capture.records[n0:] if getattr(r, "action", None) == "clock_skew_suspect"],
          (res, len(joi.ups())))


def test_flush_between_check_and_up_pushes_no_stale_up():
    """A staleness flush right after the bring-up's last cancel check, before up: no up with the
    old run's missed, and the next bring-up's own up is not suppressed."""
    clock = Clock()
    T = clock.ms
    rpc1 = FakeRpc(backlog=[text(PEER, T - 60_000, "old-run")])
    rpc2 = FakeRpc()
    starter = Starter([rpc1, rpc2])
    joi = FakeJoi()
    orig = sw._report_up
    fired = []

    def flush_first(*a):
        if not fired:
            fired.append(1)
            sw._config_state.clear_hmac()
            sw._flush_for_stale_joi()  # the watchdog's flush lands in this window
        return orig(*a)

    sw._report_up = flush_first

    def driver():
        ready()
        push(outage_ms=DROP_AFTER + 1)  # run 1 drops its backlog: missed {PEER: 1}
        wait_for(lambda: fired and rpc1.close_calls, 5)
        push(outage_ms=60_000)  # Joi is back: run 2, missed {}
        wait_for(lambda: len(starter.starts) == 2 and joi.ups(), 5)
        time.sleep(0.3)
        sigterm()

    try:
        run_main(starter, joi, driver, clock=clock)
    finally:
        sw._report_up = orig
    ups = joi.ups()
    check("test_flush_between_check_and_up_pushes_no_stale_up: one up, run 2's (missed {}, joi_quiet_since set)",
          len(ups) == 1 and ups[0][1]["missed"] == {} and ups[0][1]["joi_quiet_since"] is not None
          and ups[0][1]["epoch"] == sw._outbound_epoch, [u[1] for u in ups])


# ---------- final fix wave: F2 (clock check after a watchdog restart) and F9 (restart close) ----------

def _restart_once(new_rpc, clock, strikes=0):
    """The real _restart_signal_cli on a running signal-cli (bring-up an hour ago), cooldown 0.
    Returns (result, old rpc, stops recorded instead of a clock-skew shutdown)."""
    fresh_state()
    old_rpc = FakeRpc()
    stops = []
    saved = {n: getattr(sw, n) for n in ("_start_signal_cli", "RESTART_COOLDOWN_SECONDS", "_stop_for_clock_skew",
                                         "_now_ms", "_restart_signal_cli")}
    sw._restart_signal_cli = ORIG["_restart_signal_cli"]
    sw._start_signal_cli = Starter([new_rpc])
    sw.RESTART_COOLDOWN_SECONDS = 0
    sw._stop_for_clock_skew = lambda offset_ms: stops.append(offset_ms)
    sw._now_ms = clock
    sw._rpc = old_rpc
    sw._cli_state = "running"
    sw._cli_want = (0, DROP_AFTER)
    sw._cli_started_at_ms = clock.ms - 3_600_000  # brought up an hour ago
    if hasattr(sw, "_clock_check_from_ms"):
        sw._clock_check_from_ms = clock.ms - 3_600_000 + 4_000
    sw._clock_strikes = strikes  # left from before the restart
    try:
        result = sw._restart_signal_cli()
    except BaseException as exc:  # noqa: BLE001
        result = exc
    return result, old_rpc, stops, saved


def _restore(saved):
    for name, val in saved.items():
        setattr(sw, name, val)
    sw._rpc = None
    sw._cli_state = "stopped"
    sw._cli_want = None


def _params(n):
    """The receive-loop item for a notification (what _extract_messages hands on)."""
    return n["params"]


def test_watchdog_restart_resets_clock_check():
    """F2: signal-cli re-emits its cached envelopes after a watchdog restart too: the start burst of
    every start is not judged, and the strike count starts again."""
    clock = Clock()
    T = clock.ms
    new_rpc = FakeRpc()
    result, old_rpc, stops, saved = _restart_once(new_rpc, clock)
    try:
        check("F2 restart: signal-cli restarted", result is True and sw._rpc is new_rpc, result)
        old = T - 3 * 3_600_000
        for i, n in enumerate((text(PEER, old, "cached-a", sent=old, delivered=old + 10),
                               typing(PEER2, old + 50, delivered=old + 60))):
            clock.ms = T + 100 * (i + 1)
            sw._check_mesh_clock(_params(n), clock.ms)
        check("F2: two old cached envelopes right after a watchdog restart -> no stop, no strike",
              stops == [] and sw._clock_strikes == 0, (stops, sw._clock_strikes))
        # past the burst the check works as before
        clock.ms = T + 5_000
        for i in range(2):
            sw._check_mesh_clock(_params(typing(PEER, clock.ms - 6 * 60_000, delivered=clock.ms - 6 * 60_000)), clock.ms)
        check("F2: after the burst two envelopes 6 min off still stop mesh", len(stops) == 1, stops)
        # a strike left from before the restart does not count after it
        _restore(saved)
        clock.ms = T + 60_000
        result, _, stops2, saved = _restart_once(FakeRpc(), clock, strikes=1)
        clock.ms = T + 60_000 + 5_000
        sw._check_mesh_clock(_params(typing(PEER, clock.ms - 6 * 60_000, delivered=clock.ms - 6 * 60_000)), clock.ms)
        check("F2: the restart reset the strike count (one off envelope after it: no stop)",
              stops2 == [] and sw._clock_strikes == 1, (stops2, sw._clock_strikes))
    finally:
        _restore(saved)


def test_exception_envelopes_are_not_probes():
    """F2: an envelope signal-cli could not decrypt (or from an untrusted identity) carries an
    "exception": it neither counts toward nor resets the mesh-clock strikes."""
    clock = Clock()
    T = clock.ms
    result, _, stops, saved = _restart_once(FakeRpc(), clock)
    try:
        clock.ms = T + 10_000  # well past the start burst
        bad = clock.ms - 10 * 60_000

        def failed(n, exc_type):
            p = dict(_params(n))
            p["exception"] = {"message": f"decrypt failed for {PEER}", "type": exc_type}
            return p
        sw._check_mesh_clock(failed(text(PEER, bad, "undecryptable", sent=bad, delivered=bad), "ProtocolInvalidMessageException"),
                             clock.ms)
        sw._check_mesh_clock(failed(text(PEER2, bad, "untrusted", sent=bad, delivered=bad), "UntrustedIdentityException"),
                             clock.ms)
        check("F2: two exception envelopes 10 min off -> no strike, no stop", stops == [] and sw._clock_strikes == 0,
              (stops, sw._clock_strikes))
        sw._check_mesh_clock(_params(typing(PEER, bad, delivered=bad)), clock.ms)
        sw._check_mesh_clock(failed(text(PEER, clock.ms, "good-but-exc", delivered=clock.ms), "ProtocolInvalidMessageException"),
                             clock.ms)
        check("F2: an exception envelope does not reset the count either", sw._clock_strikes == 1, sw._clock_strikes)
        sw._check_mesh_clock(_params(typing(PEER2, bad, delivered=bad)), clock.ms)
        check("F2: the next real probe off -> stop", len(stops) == 1, stops)
    finally:
        _restore(saved)


def test_restart_closes_old_signal_cli_gracefully():
    """F9: the watchdog restart closes the old signal-cli with the 15 s graceful wait, and logs only
    error types and codes, never signal-cli's text."""
    clock = Clock()
    n0 = len(capture.records)
    result, old_rpc, _, saved = _restart_once(FakeRpc(), clock)
    _restore(saved)
    check("F9: old signal-cli closed with 15 s", [c[0] for c in old_rpc.close_calls] == [15], old_rpc.close_calls)
    secret = f"{PEER} {SECRET_TEXT}"

    class LoudRpc(FakeRpc):
        def close(self, timeout=3.0):
            super().close(timeout)
            raise RuntimeError(f"close failed: {secret}")

    # the old one fails to close, the new one answers listAccounts with an error carrying text
    bad_new = FakeRpc()
    bad_new.list_answers = [{"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": f"oops {secret}"}}]
    fresh_state()
    saved = {n: getattr(sw, n) for n in ("_start_signal_cli", "RESTART_COOLDOWN_SECONDS", "_now_ms", "_restart_signal_cli")}
    try:
        sw._restart_signal_cli = ORIG["_restart_signal_cli"]
        sw._start_signal_cli = Starter([bad_new])
        sw.RESTART_COOLDOWN_SECONDS = 0
        sw._now_ms = clock
        loud = LoudRpc()
        sw._rpc, sw._cli_state, sw._cli_want = loud, "running", (0, DROP_AFTER)
        r1 = sw._restart_signal_cli()
        check("F9: failed health check after restart -> False; the failing close still waited 15 s",
              r1 is False and [c[0] for c in loud.close_calls] == [15], (r1, loud.close_calls))
        # the start itself raises with text
        sw._start_signal_cli = Starter([RuntimeError(f"spawn failed: {secret}")])
        sw._rpc, sw._cli_state, sw._cli_want = FakeRpc(), "running", (0, DROP_AFTER)
        r2 = sw._restart_signal_cli()
        check("F9: a start that raises -> False", r2 is False, r2)
    finally:
        _restore(saved)
    leaks = [blob(r)[:200] for r in capture.records[n0:] if SECRET_TEXT in blob(r) or PEER in blob(r)]
    check("F9: restart logs carry no signal-cli text or number", not leaks, leaks[:2])
    types_ = [getattr(r, "error_type", None) for r in capture.records[n0:] if r.levelno >= logging.WARNING]
    check("F9: restart failures logged with their error type", "RuntimeError" in types_, types_)


# ---------- Task 18: mesh stops itself when signal-cli can no longer be restarted ----------

# What a restarted signal-cli that never works answers to listAccounts: an error or a timeout (with text)
BROKEN_ANSWERS = [{"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": f"boom {ACCOUNT}"}},
                  RuntimeError(f"Timeout waiting for JSON-RPC response: listAccounts. stderr: {ACCOUNT}")]


class BrokenRpc(FakeRpc):
    """A restarted signal-cli that never works: every listAccounts fails (the restart's check and
    every watchdog health check), alternately with an error answer and a timeout."""
    def __init__(self, i):
        super().__init__()
        self.answer = BROKEN_ANSWERS[i % 2]

    def call(self, method, params, timeout=15.0):
        if method == "listAccounts":
            self.list_answers = [self.answer]
        return super().call(method, params, timeout)


class GatedJoi(FakeJoi):
    """FakeJoi whose shutting_down push waits for `gate` (at most 3 s): the shutdown thread stays busy."""
    def __init__(self):
        super().__init__()
        self.gate = threading.Event()

    def __call__(self, path, payload, timeout, conversation_id=None):
        if path == sw.LIFECYCLE_PATH and payload.get("event") == "shutting_down":
            self.gate.wait(3)
        return super().__call__(path, payload, timeout, conversation_id)


def _restart_run(rpcs, joi, tail):
    """The real main(), watchdog loop (0.1 s cycles) and _restart_signal_cli (cooldown 0), with Joi's
    keep-alive pinging throughout (no staleness pause). Once "up" is in, the first signal-cli dies and
    the watchdog restarts it with the next of `rpcs`; tail(ev) runs in the driver after that.
    Returns (result, starter, restart calls, ev); a call is (result, count, shutting down, exit_now)."""
    starter = Starter(rpcs)
    calls = []
    ev = {}
    alive = threading.Event()
    alive.set()

    def restart():
        r = ORIG["_restart_signal_cli"]()
        calls.append((r, sw._rpc_restart_count, sw._shutting_down.is_set(), sw._exit_now.is_set()))
        if sw._rpc_restart_count > sw.MAX_RESTART_ATTEMPTS and isinstance(joi, GatedJoi):
            joi.gate.set()
        return r

    def keepalive():
        while alive.is_set():
            ping()
            time.sleep(0.02)

    def driver():
        ready()
        threading.Thread(target=keepalive, daemon=True).start()
        try:
            push()
            wait_for(joi.ups, 5)
            rpcs[0].alive = False  # signal-cli died
            tail(ev)
        finally:
            wait_for(sw._exit_now.is_set, 5)
            alive.clear()

    saved = sw.RESTART_COOLDOWN_SECONDS
    sw.RESTART_COOLDOWN_SECONDS = 0
    try:
        res = run_main(starter, joi, driver, watchdog_interval=0.1, restart=restart)
    finally:
        sw.RESTART_COOLDOWN_SECONDS = saved
    return res, starter, calls, ev


def _closed_once_15(rpcs, last_by):
    """Each old signal-cli closed once with 15 s by the watchdog's restart; the last once by `last_by`."""
    olds = all([c[0] for c in r.close_calls] == [15] and "_watchdog_loop" in r.close_calls[0][1] for r in rpcs[:-1])
    last = rpcs[-1].close_calls
    return olds and [c[0] for c in last] == [15] and last[0][1] == last_by


def _leaks(recs):
    return [blob(r)[:160] for r in recs if any(i in blob(r) for i in IDS) or "boom" in blob(r) or "stderr" in blob(r)]


def test_restart_limit_stops_mesh_exit_1():
    """5 restarts failed: the next failure stops mesh the graceful way (reason signal_cli_failed, exit 1,
    so systemd starts a fresh mesh with its count at 0) instead of running on without signal-cli while
    keep-alives tell Joi mesh is online."""
    limit = sw.MAX_RESTART_ATTEMPTS
    rpcs = [FakeRpc()] + [BrokenRpc(i) for i in range(limit)]
    joi = GatedJoi()

    def tail(ev):
        ev["stopped"] = wait_for(sw._shutting_down.is_set, 5)
        if not ev["stopped"]:
            sigterm()  # mesh ran on without signal-cli: end the run

    n0 = len(capture.records)
    res, starter, calls, ev = _restart_run(rpcs, joi, tail)
    recs = capture.records[n0:]
    crit = [r for r in recs if r.levelno >= logging.CRITICAL]
    standard = set(logging.LogRecord("x", logging.INFO, "x", 1, "x", (), None).__dict__) | {"message", "asctime"}
    extras = [set(r.__dict__) - standard for r in crit]
    check("test_restart_limit_stops_mesh_exit_1: mesh stopped itself, SystemExit(1), reason signal_cli_failed",
          ev.get("stopped") is True and res.get("code") == 1 and res.get("reason") == "signal_cli_failed",
          (ev, res.get("exc_obj") or res, res.get("reason")))
    check("restart limit: 5 restarts made (6 starts with the bring-up), the 6th failure restarts nothing",
          len(starter.starts) == limit + 1 and [c[1] for c in calls] == list(range(1, limit + 2))
          and not any(c[0] for c in calls), (len(starter.starts), calls))
    check("restart limit: the 6th call only started the stop (returned while the shutdown thread was busy)",
          calls[-1:] and calls[-1][2] is True and calls[-1][3] is False, calls[-1:])
    check("restart limit: Joi told shutting_down, reason signal_cli_failed, nothing unsent",
          [(d.get("reason"), d.get("unsent")) for d in joi.downs()] == [("signal_cli_failed", [])], joi.downs())
    check("restart limit: every signal-cli closed once with 15 s (the last by main() after the stop)",
          _closed_once_15(rpcs, "MainThread"), [r.close_calls for r in rpcs])
    check("restart limit: one CRITICAL line, action restart_failed, counts only (restarts 5, max 5)",
          len(crit) == 1 and getattr(crit[0], "action", None) == "restart_failed"
          and extras[0] == {"action", "restarts", "max_attempts"}
          and getattr(crit[0], "restarts", None) == limit and getattr(crit[0], "max_attempts", None) == limit,
          [(r.getMessage(), sorted(e)) for r, e in zip(crit, extras)])
    check("restart limit: watchdog loop ended", res.get("watchdog_left") == 0, res.get("watchdog_left"))
    check("restart limit: no number or signal-cli text in logs", not _leaks(recs), _leaks(recs)[:2])


def test_restart_limit_during_shutdown_changes_nothing():
    """A shutdown already under way (Signal unlink, wrong clock, SIGTERM) keeps its reason and exit code
    when the restart limit is reached too: no second stop, no CRITICAL line, nothing started or closed."""
    cases = [("signal unlinked", lambda: sw._stop_for_unlink("watchdog"), "signal_unlinked", 78),
             ("clock skew", lambda: sw._stop_for_clock_skew(6 * 60_000), "clock_skew", 78),
             ("SIGTERM", lambda: sw._begin_shutdown(signal.SIGTERM, None), "stop", 0)]
    for name, begin, reason, code in cases:
        fresh_state()
        runs = []
        old = FakeRpc()
        starter = Starter([FakeRpc()])
        saved = {n: getattr(sw, n) for n in ("_graceful_shutdown", "_start_signal_cli", "RESTART_COOLDOWN_SECONDS")}
        try:
            sw._graceful_shutdown = lambda signum=None: runs.append(sw._shutdown_reason)
            sw._start_signal_cli = starter
            sw.RESTART_COOLDOWN_SECONDS = 0
            sw._rpc, sw._cli_state, sw._cli_want = old, "running", (0, DROP_AFTER)
            sw._rpc_restart_count = sw.MAX_RESTART_ATTEMPTS
            begin()
            n0 = len(capture.records)
            result = ORIG["_restart_signal_cli"]()
            wait_for(lambda: runs, 1)
            time.sleep(0.05)  # a second shutdown thread would have run by now
            check(f"test_restart_limit_during_shutdown_changes_nothing ({name}): reason {reason}, exit {code} kept",
                  result is False and sw._shutdown_reason == reason and sw._exit_code == code,
                  (result, sw._shutdown_reason, sw._exit_code))
            check(f"restart limit during shutdown ({name}): one shutdown thread", runs == [reason], runs)
            check(f"restart limit during shutdown ({name}): nothing started, old signal-cli left for main() to close",
                  starter.starts == [] and old.close_calls == [], (starter.starts, old.close_calls))
            check(f"restart limit during shutdown ({name}): no CRITICAL line from the restart", criticals(n0) == [],
                  [r.getMessage() for r in criticals(n0)])
        finally:
            for n, v in saved.items():
                setattr(sw, n, v)
            sw._rpc, sw._cli_state, sw._cli_want = None, "stopped", None


def test_restart_below_limit_keeps_running():
    """The boundary: 4 failed restarts, the 5th is still made and works: mesh runs on and sends."""
    limit = sw.MAX_RESTART_ATTEMPTS
    rpcs = [FakeRpc()] + [BrokenRpc(i) for i in range(limit - 1)] + [FakeRpc()]
    joi = FakeJoi()

    def tail(ev):
        last = rpcs[-1]
        ev["healthy"] = wait_for(lambda: len([c for c in last.methods("listAccounts") if "_watchdog_loop" in c[1]]) >= 3, 5)
        ev["stopping"] = sw._shutting_down.is_set()
        ev["count"] = sw._rpc_restart_count
        ev["queued"] = http_out("after-restarts")
        ev["sent"] = wait_for(lambda: joi.status("sent"), 3)
        sigterm()

    n0 = len(capture.records)
    res, starter, calls, ev = _restart_run(rpcs, joi, tail)
    recs = capture.records[n0:]
    check("test_restart_below_limit_keeps_running: 5th restart made and working, mesh not stopping",
          ev.get("healthy") is True and ev.get("stopping") is False and ev.get("count") == limit
          and len(starter.starts) == limit + 1 and [c[0] for c in calls] == [False] * (limit - 1) + [True],
          (ev, len(starter.starts), calls))
    check("below limit: a message after the restarts sent by the new signal-cli",
          ev.get("queued") == 202 and [p["message_id"] for p in joi.status("sent")] == ["after-restarts"]
          and len(rpcs[-1].methods("send")) == 1, (ev, joi.status()))
    check("below limit: SIGTERM -> normal stop (exit 0), reason stop",
          res.get("returned") is True and [d.get("reason") for d in joi.downs()] == ["stop"], (res, joi.downs()))
    check("below limit: no CRITICAL line", [r for r in recs if r.levelno >= logging.CRITICAL] == [],
          [r.getMessage() for r in recs if r.levelno >= logging.CRITICAL])
    check("below limit: every signal-cli closed once with 15 s (the last by main() on SIGTERM)",
          _closed_once_15(rpcs, "MainThread"), [r.close_calls for r in rpcs])
    check("below limit: no number or signal-cli text in logs", not _leaks(recs), _leaks(recs)[:2])


# ---------- Task 19: the mesh clock check measures arrival, not processing ----------

# A tiny signal-cli stand-in for the real JsonRpcStdioClient: answers every call (listAccounts with
# argv[1]), and first writes the notifications of argv[2][method] (once) or of a testEmit call's "emit"
FAKE_SIGNAL_CLI = """
import json, sys
account, on_call = sys.argv[1], json.loads(sys.argv[2])
for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    emit = (req.get("params") or {}).get("emit", []) if method == "testEmit" else on_call.pop(method, [])
    for n in emit:
        sys.stdout.write(json.dumps(n) + "\\n")
    result = [{"number": account}] if method == "listAccounts" else {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


def real_cli(on_call=None):
    """The real JsonRpcStdioClient (its reader thread stamps each notification) on FAKE_SIGNAL_CLI."""
    return jsonrpc_stdio.JsonRpcStdioClient([sys.executable, "-I", "-c", FAKE_SIGNAL_CLI, ACCOUNT,
                                             json.dumps(on_call or {})])


class LagClock:
    """sw._now_ms stand-in: the real clock (the one the reader stamps with) plus `lag` ms, so the
    receive loop handles what was read `lag` ms after it was read."""
    def __init__(self):
        self.lag = 0

    def __call__(self):
        return real_ms() + self.lag


class HeldForwards(list):
    """The forwarded list whose first append holds the receive loop until `gate` (a full forward
    queue): what signal-cli writes meanwhile waits in the client's queue, already read."""
    def __init__(self):
        super().__init__()
        self.gate = threading.Event()

    def append(self, p):
        super().append(p)
        self.gate.wait(5)


def _no_delivery_time(n):
    n["params"]["envelope"].pop("serverDeliveredTimestamp", None)
    return n


def _lagged_run(offsets, lag_ms=0, burst=False):
    """The real client through the real receive loop. signal-cli writes "blocker" (a message whose
    forward holds the loop), typing probes delivered at the real clock minus each offset (ms) and
    "last" (no delivery time, no probe): the reader reads them on time, the loop gets to the probes
    `lag_ms` late. burst: signal-cli writes them while it starts (with the sendSyncRequest answer),
    so they are read before it is ready and handled after the start window.
    Returns (run result, joi, records, events); events["strikes"]: the count once all were handled."""
    clock = LagClock()
    joi = FakeJoi()
    forwarded = HeldForwards()
    ev = {}

    def batch():
        now = real_ms()
        return ([text(PEER, now, "blocker")] + [_probe("typing", now - off, i) for i, off in enumerate(offsets)]
                + [_no_delivery_time(text(PEER2, now, "last"))])

    client = real_cli({"sendSyncRequest": batch()} if burst else None)

    def driver():
        try:
            ready()
            push()
            wait_for(lambda: joi.ups(), 5)
            if not burst:
                client.call("testEmit", {"emit": batch()}, timeout=5)
            ev["held"] = wait_for(lambda: len(forwarded) == 1
                                  and client._notifications.qsize() == len(offsets) + 1, 3)
            time.sleep(0.2)  # held past the start window too
            clock.lag = lag_ms
            forwarded.gate.set()
            wait_for(lambda: len(forwarded) == 2 or sw._shutting_down.is_set(), 3)
            ev["strikes"] = sw._clock_strikes
            if not wait_for(sw._shutting_down.is_set, 0.5):
                sigterm()
        finally:
            forwarded.gate.set()

    n0 = len(capture.records)
    res = run_main(Starter([client]), joi, driver, forwarded=forwarded, clock=clock)
    return res, joi, capture.records[n0:], ev


def test_processing_lag_is_not_clock_skew():
    """The receive loop falls behind (a full forward queue, a flood, a long backlog): envelopes
    read on time but handled 10 min late are no clock fault (it was a permanent false stop)."""
    client = real_cli()
    try:
        n = text(PEER, real_ms(), "stamped")
        t0 = real_ms()
        resp = client.call("testEmit", {"emit": [n]}, timeout=5)
        t1 = real_ms()
        got = client.pop_notification(timeout=2) or {}
    finally:
        client.close(timeout=2)
    stamp = got.get(STAMP)
    check("test_processing_lag_is_not_clock_skew: the real reader stamps a notification with the wall "
          "clock (ms) when it reads the line; signal-cli's fields and the call's answer unchanged",
          isinstance(stamp, int) and not isinstance(stamp, bool) and t0 <= stamp <= t1
          and {k: v for k, v in got.items() if k != STAMP} == n and STAMP not in resp,
          (stamp, t0, t1, sorted(got), sorted(resp)))

    res, joi, recs, ev = _lagged_run([1_000, 2_000], lag_ms=10 * 60_000)
    check("processing lag: two envelopes on time at arrival, handled 10 min late -> no strike, normal stop",
          ev.get("held") is True and ev.get("strikes") == 0 and res.get("returned") is True
          and [d.get("reason") for d in joi.downs()] == ["stop"]
          and not [r for r in recs if r.levelno >= logging.CRITICAL]
          and not [r for r in recs if getattr(r, "action", None) == "clock_skew_suspect"],
          (ev, res.get("code"), joi.downs()))

    res, joi, recs, ev = _lagged_run([3 * 3_600_000, 3 * 3_600_000], burst=True)
    check("processing lag: the start burst (cached envelopes, delivered 3 h ago) read in the start "
          "window but handled after it -> not judged, normal stop",
          ev.get("held") is True and ev.get("strikes") == 0 and res.get("returned") is True
          and [d.get("reason") for d in joi.downs()] == ["stop"]
          and not [r for r in recs if r.levelno >= logging.CRITICAL],
          (ev, res.get("code"), joi.downs()))


def test_real_skew_at_arrival_still_stops():
    """Off by more than 5 min at arrival, twice: exit 78, however late the loop handles them."""
    for offsets, lag, name in (([6 * 60_000, 6 * 60_000], 0, "mesh 6 min ahead, handled at once"),
                               ([-6 * 60_000, -6 * 60_000], 10 * 60_000,
                                "mesh 6 min behind, handled 10 min late (+4 min at handling)")):
        res, joi, recs, ev = _lagged_run(offsets, lag_ms=lag)
        crit = [r for r in recs if r.levelno >= logging.CRITICAL]
        check(f"test_real_skew_at_arrival_still_stops ({name}): exit 78, reason clock_skew, one CRITICAL line",
              ev.get("held") is True and res.get("code") == 78
              and [d.get("reason") for d in joi.downs()] == ["clock_skew"]
              and len(crit) == 1 and crit[0].getMessage() == CLOCK_TEXT,
              (ev, res.get("code"), joi.downs(), [r.getMessage() for r in crit]))


def test_unstamped_notification_not_a_probe():
    """A notification without the reader's stamp (any other source) is no clock probe: it neither
    counts nor resets."""
    res, joi, rpc, recs, ev = _clock_run([6 * 60_000, 6 * 60_000], "unstamped", unstamped={0, 1})
    check("test_unstamped_notification_not_a_probe: two unstamped envelopes 6 min off -> no strike, normal stop",
          (ev.get("strikes") or []) == [0, 0] and res.get("returned") is True
          and [d.get("reason") for d in joi.downs()] == ["stop"]
          and not [r for r in recs if getattr(r, "action", None) in ("clock_skew", "clock_skew_suspect")],
          (ev.get("strikes"), res.get("code"), joi.downs()))
    res, joi, rpc, recs, ev = _clock_run([6 * 60_000, 1_000, 6 * 60_000], "unstamped good", unstamped={1})
    check("unstamped: off, an unstamped good one, off -> no reset, still two in a row: exit 78",
          (ev.get("strikes") or [])[:2] == [1, 1] and res.get("code") == 78
          and [d.get("reason") for d in joi.downs()] == ["clock_skew"],
          (ev.get("strikes"), res.get("code"), joi.downs()))


TESTS = [
    test_no_signal_cli_before_first_push,
    test_push_starts_signal_cli_once,
    test_short_outage_delivers_backlog,
    test_long_outage_drops_all_backlog_counts_missed,
    test_no_server_timestamp_uses_4s_window,
    test_up_after_4s_with_missed_and_quiet_since,
    test_staleness_stops_signal_cli_gracefully_and_pauses_watchdog,
    test_watchdog_leaves_a_pausing_signal_cli_alone,
    test_unlink_at_bringup_exits_78,
    test_failed_bringup_exits_1,
    test_shutdown_in_every_state,
    test_pause_and_push_never_overlap,
    test_outage_fields_not_in_config_hash,
    test_waiting_message_not_rejected_by_age,
    test_sender_clock_off_rejected,
    test_mesh_clock_off_two_in_a_row_stops_78,
    test_mesh_clock_off_once_no_stop,
    test_mesh_clock_reset_by_good_envelope,
    test_retried_cached_envelopes_not_judged,
    test_flush_between_check_and_up_pushes_no_stale_up,
    test_attachment_slow_handover_no_stop,
    test_receipt_probes_count,
    test_watchdog_restart_resets_clock_check,  # final fix wave F2
    test_exception_envelopes_are_not_probes,  # final fix wave F2
    test_restart_closes_old_signal_cli_gracefully,  # final fix wave F9
    test_restart_limit_stops_mesh_exit_1,  # Task 18
    test_restart_limit_during_shutdown_changes_nothing,  # Task 18
    test_restart_below_limit_keeps_running,  # Task 18
    test_processing_lag_is_not_clock_skew,  # Task 19
    test_real_skew_at_arrival_still_stops,  # Task 19
    test_unstamped_notification_not_a_probe,  # Task 19
]

for t in TESTS:
    print(f"--- {t.__name__}")
    try:
        t()
    except BaseException as exc:  # noqa: BLE001
        fails += 1
        print(f"BAD {t.__name__} raised {type(exc).__name__}: {exc}")


def test_logs():
    text_leaks = [blob(r)[:160] for r in capture.records if SECRET_TEXT in blob(r)]
    check("privacy: message text never logged", not text_leaks, text_leaks[:1])
    new_actions = {"signal_cli_bring_up", "signal_cli_ready", "signal_cli_pause", "signal_cli_paused",
                   "signal_cli_start_failed", "backlog_dropped", "backlog_dropped_after_up", "backlog_rule_missing",
                   "signal_cli_stop", "clock_skew", "clock_skew_suspect"}
    mine = [r for r in capture.records if getattr(r, "action", None) in new_actions]
    seen = {r.action for r in mine}
    check("new log lines seen", {"signal_cli_bring_up", "signal_cli_ready", "signal_cli_paused", "backlog_dropped"} <= seen,
          sorted(seen))
    leaks = [blob(r)[:160] for r in mine if any(i in blob(r) for i in IDS)]
    check("new log lines: counts only, no number or group id", not leaks, leaks[:2])


test_logs()
print(f"\n{fails} failure(s)")
sys.exit(fails)
