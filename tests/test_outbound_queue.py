"""Mesh outbound queue (Task 1): OutboundQueue worker, _send_queued_item, /api/v1/message/outbound."""
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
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
    import signal_worker as sw  # noqa: E402
except Exception as exc:  # module missing before implementation
    print(f"BAD import: {type(exc).__name__}: {exc}")
    sys.exit(1)


SECRET_TEXT = "very private message text 4711"
STDERR_SECRET = "STDERR_SECRET_4242 +1234567890"  # stands in for signal-cli stderr (may hold phone numbers)


class LogCapture(logging.Handler):
    """Collects every record (message + extras) to prove message text is never logged."""
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.blobs = []

    def emit(self, record):
        self.blobs.append(record.getMessage() + " " + repr(record.__dict__))


capture = LogCapture()
for h in logging.getLogger().handlers:  # keep test output clean; capture still sees every record
    h.setLevel(logging.CRITICAL + 1)
logging.getLogger().addHandler(capture)
logging.getLogger().setLevel(logging.DEBUG)


class FakeTime:
    """Injected clock + sleep: sleeping advances the clock instantly and is recorded."""
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        time.sleep(0)  # yield to other threads


def wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


def item(mid, rid="+1234567890"):
    return {
        "message_id": mid,
        "conversation_id": rid,
        "recipient_id": rid,
        "payload": {"account": "+1000000000", "message": SECRET_TEXT, "recipients": [rid]},
    }


class Recorder:
    """notify_fn that remembers (message_id, state, extra, clock-at-notify)."""
    def __init__(self, ft=None):
        self.events = []
        self.ft = ft
        self.lock = threading.Lock()

    def __call__(self, it, state, extra):
        with self.lock:
            self.events.append((it["message_id"], state, dict(extra), self.ft.now if self.ft else None))

    def states(self, mid):
        with self.lock:
            return [(s, e) for m, s, e, _ in self.events if m == mid]

    def times(self, mid, state):
        with self.lock:
            return [t for m, s, _, t in self.events if m == mid and s == state]


def make_queue(ft):
    return OutboundQueue(clock=ft.clock, sleep=ft.sleep)


# ---------- queue tests ----------

def test_enqueue_returns_queued_and_sends_once():
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    calls = []

    def send_fn(it):
        calls.append(it["message_id"])
        return ("sent", 1700000000123, "")

    q.start(send_fn, rec, lambda: True)
    accepted = q.enqueue(item("m1"))
    ok = wait_for(lambda: rec.states("m1"))
    time.sleep(0.05)  # give a buggy worker time to send twice
    q.stop()
    check("enqueue: accepted", accepted is True)
    check("enqueue: sent exactly once", ok and calls == ["m1"], calls)
    check("enqueue: only 'sent' pushed (no 'queued', no 'stalled')",
          rec.states("m1") == [("sent", {"signal_timestamp": 1700000000123})], rec.states("m1"))
    check("enqueue: nothing pending after send", q.pending_ids() == [], q.pending_ids())


def test_duplicate_id_not_sent_twice():
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    calls = []
    gate = threading.Event()

    def send_fn(it):
        calls.append(it["message_id"])
        gate.wait(5)
        return ("sent", 42, "")

    q.start(send_fn, rec, lambda: True)
    first = q.enqueue(item("dup"))
    wait_for(lambda: calls)
    second = q.enqueue(item("dup"))  # while in flight (ack lost, Joi retries)
    gate.set()
    wait_for(lambda: rec.states("dup"))
    third = q.enqueue(item("dup"))  # after it was sent
    time.sleep(0.05)
    check("dedupe: first accepted", first is True)
    check("dedupe: duplicate while in flight rejected", second is False)
    check("dedupe: duplicate after send rejected", third is False)
    check("dedupe: send_fn called once", calls == ["dup"], calls)
    q.stop()

    # 24 h memory: a sent id older than 24 h is forgotten
    ft2 = FakeTime()
    q2 = make_queue(ft2)
    q2.start(lambda it: ("sent", 1, ""), lambda *a: None, lambda: True)
    q2.enqueue(item("old"))
    sent_ok = q2.drain(5.0) == []
    ft2.now += 24 * 3600 - 1
    still_dup = q2.enqueue(item("old"))
    ft2.now += 2
    after_24h = q2.enqueue(item("old"))
    q2.drain(5.0)
    q2.stop()
    check("dedupe: still a duplicate just under 24 h", sent_ok and still_dup is False)
    check("dedupe: forgotten after 24 h", after_24h is True)

    # an id still waiting to be sent is never queued twice, however old
    ft4 = FakeTime()
    q4 = make_queue(ft4)  # not started: the item stays pending
    q4.enqueue(item("stuck"))
    ft4.now += 24 * 3600 + 1
    check("dedupe: pending id never queued twice", q4.enqueue(item("stuck")) is False and q4.pending_ids() == ["stuck"])

    # bounded memory: at most 10 000 ids, oldest forgotten first
    q3 = make_queue(FakeTime())
    q3.start(lambda it: ("sent", 1, ""), lambda *a: None, lambda: True)
    for i in range(10001):
        q3.enqueue(item(f"id{i}"))
    all_sent = q3.drain(10.0) == []
    check("dedupe: oldest id forgotten beyond 10 000", all_sent and q3.enqueue(item("id0")) is True)
    check("dedupe: recent id still remembered", q3.enqueue(item("id10000")) is False)
    q3.drain(5.0)
    q3.stop()


def test_transient_retries_with_backoff_then_sent():
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    results = [("transient", None, "network_failure"), ("transient", None, "network_failure"), ("sent", 777, "")]
    calls = []

    def send_fn(it):
        calls.append(ft.now)
        return results[len(calls) - 1]

    q.start(send_fn, rec, lambda: True)
    q.enqueue(item("t1"))
    wait_for(lambda: rec.states("t1"))
    q.stop()
    check("transient: three attempts", len(calls) == 3, calls)
    check("transient: delays 5 then 10", ft.sleeps == [5, 10], ft.sleeps)
    check("transient: then sent", rec.states("t1") == [("sent", {"signal_timestamp": 777})], rec.states("t1"))


def test_stalled_pushed_once_after_60s():
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    starts = []

    def send_fn(it):
        starts.append(ft.now)
        if ft.now - starts[0] >= 150:
            return ("sent", 555, "")
        return ("transient", None, "rate_limit_failure")

    q.start(send_fn, rec, lambda: True)
    q.enqueue(item("s1"))
    wait_for(lambda: any(s == "sent" for s, _ in rec.states("s1")))
    q.stop()
    states = [s for s, _ in rec.states("s1")]
    stalled_at = rec.times("s1", "stalled")
    check("stalled: pushed exactly once, before sent", states == ["stalled", "sent"], states)
    check("stalled: at 60 s after the first attempt",
          len(stalled_at) == 1 and 60 <= stalled_at[0] - starts[0] < 61, [t - starts[0] for t in stalled_at])
    check("stalled: extra is empty", rec.states("s1")[0][1] == {})


def test_failed_not_retried():
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    calls = []

    def send_fn(it):
        calls.append(it["message_id"])
        return ("failed", None, "unregistered_failure")

    q.start(send_fn, rec, lambda: True)
    q.enqueue(item("f1"))
    wait_for(lambda: rec.states("f1"))
    time.sleep(0.05)
    q.stop()
    check("failed: one attempt only", calls == ["f1"], calls)
    check("failed: pushed with reason", rec.states("f1") == [("failed", {"reason": "unregistered_failure"})], rec.states("f1"))
    check("failed: no retry sleeps", ft.sleeps == [], ft.sleeps)


def test_gives_up_after_15_min_as_expired():
    """Clocks run from enqueue time: waiting behind a stuck head counts."""
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    enqueued = {}
    calls = []

    def enq(mid):
        enqueued[mid] = ft.now
        q.enqueue(item(mid))

    def send_fn(it):
        mid = it["message_id"]
        calls.append((mid, ft.now))
        if mid == "x1":
            if ft.now - enqueued["x1"] >= 600 and "x3" not in enqueued:
                enq("x3")  # arrives 10 min into x1's trouble
            return ("transient", None, "network_failure")
        return ("sent", 999, "")

    q.start(send_fn, rec, lambda: True)
    enq("x1")
    enq("x2")  # waits behind x1 from the start
    wait_for(lambda: rec.states("x3") and rec.states("x3")[-1][0] == "sent")
    q.stop()
    x1 = rec.states("x1")
    failed_at = rec.times("x1", "failed")
    check("expired: x1 stalled then failed/expired",
          x1 == [("stalled", {}), ("failed", {"reason": "expired"})], x1)
    check("expired: x1 at 15 min after its enqueue",
          len(failed_at) == 1 and 900 <= failed_at[0] - enqueued["x1"] < 901,
          [t - enqueued["x1"] for t in failed_at])
    x1_tries = [t for m, t in calls if m == "x1"]
    check("expired: no attempt of x1 at/after expiry",
          bool(failed_at) and all(t < failed_at[0] for t in x1_tries), len(x1_tries))
    check("expired: retry delays follow 5,10,20,30,30,...",
          ft.sleeps[:6] == [5, 10, 20, 25, 5, 30], ft.sleeps[:6])
    x2_failed = rec.times("x2", "failed")
    check("expired: x2 (waited behind x1) expires 15 min after its own enqueue, never sent",
          rec.states("x2") == [("failed", {"reason": "expired"})] and "x2" not in [m for m, _ in calls]
          and len(x2_failed) == 1 and 900 <= x2_failed[0] - enqueued["x2"] < 901,
          (rec.states("x2"), [t - enqueued["x2"] for t in x2_failed]))
    check("expired: x3 picked up 5 min after enqueue: stalled at once, then sent",
          rec.states("x3") == [("stalled", {}), ("sent", {"signal_timestamp": 999})]
          and [m for m, _ in calls].count("x3") == 1, rec.states("x3"))


def test_drain_returns_unsent_ids_after_timeout():
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    gate = threading.Event()
    started = threading.Event()

    def send_fn(it):
        started.set()
        gate.wait(5)
        return ("sent", 1, "")

    q.start(send_fn, rec, lambda: True)
    q.enqueue(item("d1"))
    q.enqueue(item("d2"))
    started.wait(5)
    check("drain: pending lists in-flight + queued", q.pending_ids() == ["d1", "d2"], q.pending_ids())
    t0 = time.monotonic()
    unsent = q.drain(0.3)
    elapsed = time.monotonic() - t0
    check("drain: returns unsent ids after timeout", unsent == ["d1", "d2"], unsent)
    check("drain: waited about the timeout", 0.28 <= elapsed < 2.0, round(elapsed, 3))
    gate.set()
    t0 = time.monotonic()
    rest = q.drain(5.0)
    elapsed = time.monotonic() - t0
    check("drain: empty once everything is sent", rest == [], rest)
    check("drain: returns as soon as empty", elapsed < 2.0, round(elapsed, 3))
    q.stop()


def test_one_send_at_a_time():
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    lock = threading.Lock()
    state = {"in_flight": 0, "violations": 0, "sent": []}

    def send_fn(it):
        with lock:
            state["in_flight"] += 1
            if state["in_flight"] > 1:
                state["violations"] += 1
        time.sleep(0.001)
        with lock:
            state["in_flight"] -= 1
            state["sent"].append(it["message_id"])
        return ("sent", 1, "")

    q.start(send_fn, rec, lambda: True)
    ids = [f"c{t}-{i}" for t in range(8) for i in range(25)]

    def producer(t):
        for i in range(25):
            q.enqueue(item(f"c{t}-{i}"))

    threads = [threading.Thread(target=producer, args=(t,)) for t in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    left = q.drain(10.0)
    q.stop()
    check("single sender: never re-entered", state["violations"] == 0, state["violations"])
    check("single sender: all sent exactly once",
          left == [] and sorted(state["sent"]) == sorted(ids) and len(state["sent"]) == len(ids),
          len(state["sent"]))
    per_thread_fifo = all(
        [m for m in state["sent"] if m.startswith(f"c{t}-")] == [f"c{t}-{i}" for i in range(25)] for t in range(8)
    )
    check("single sender: FIFO per producer", per_thread_fifo)


def test_waits_while_rpc_not_ready():
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    ready = {"n": 0}
    calls = []

    def is_ready():
        ready["n"] += 1
        return ready["n"] > 3

    def send_fn(it):
        calls.append(ready["n"])
        return ("sent", 5, "")

    q.start(send_fn, rec, is_ready)
    q.enqueue(item("r1"))
    wait_for(lambda: rec.states("r1"))
    q.stop()
    check("not ready: send only once ready", calls == [4], calls)
    check("not ready: worker waited instead of calling", len(ft.sleeps) == 3 and all(s > 0 for s in ft.sleeps), ft.sleeps)


def test_send_fn_exception_is_unknown():
    """An exception escaping send_fn may come after the send: treat it like a timeout."""
    ft = FakeTime()
    q = make_queue(ft)
    rec = Recorder(ft)
    calls = []

    def send_fn(it):
        calls.append(it["message_id"])
        if it["message_id"] == "e3" or len(calls) == 1:
            raise RuntimeError(f"boom. stderr: {STDERR_SECRET}")
        return ("sent", 6, "")

    def bad_notify(it, state, extra):
        rec(it, state, extra)
        raise RuntimeError(f"notify broke {STDERR_SECRET}")

    q.start(send_fn, bad_notify, lambda: True)
    q.enqueue(item("e1"))
    q.enqueue(item("e2"))
    q.enqueue(item("e3"))
    wait_for(lambda: rec.states("e3"))
    q.stop()
    check("robust: exception from send_fn retried once", calls[:3] == ["e1", "e1", "e2"] and ft.sleeps[0] == 5,
          (calls, ft.sleeps))
    check("robust: worker survives notify_fn exception", rec.states("e2") == [("sent", {"signal_timestamp": 6})])
    check("robust: send_fn raising twice -> failed/send_timeout after 2 calls",
          calls.count("e3") == 2 and rec.states("e3") == [("failed", {"reason": "send_timeout"})], rec.states("e3"))


def test_unknown_outcome_retried_at_most_once():
    def run(results):
        ft = FakeTime()
        q = make_queue(ft)
        rec = Recorder(ft)
        calls = []

        def send_fn(it):
            calls.append(ft.now)
            return results[min(len(calls), len(results)) - 1]

        q.start(send_fn, rec, lambda: True)
        q.enqueue(item("u"))
        wait_for(lambda: rec.states("u"))
        time.sleep(0.02)
        q.stop()
        return calls, ft.sleeps, rec.states("u")

    calls, sleeps, states = run([("unknown", None, "timeout"), ("sent", 31, "")])
    check("unknown once: one retry after normal backoff, then sent",
          len(calls) == 2 and sleeps == [5] and states == [("sent", {"signal_timestamp": 31})], (len(calls), sleeps, states))
    calls, sleeps, states = run([("unknown", None, "timeout"), ("unknown", None, "timeout"), ("sent", 1, "")])
    check("unknown twice: failed/send_timeout with exactly 2 sends",
          len(calls) == 2 and states == [("failed", {"reason": "send_timeout"})], (len(calls), states))
    calls, sleeps, states = run([("unknown", None, "closed"), ("transient", None, "write_failed"),
                                 ("transient", None, "network_failure"), ("unknown", None, "timeout"), ("sent", 1, "")])
    check("unknown count not reset by transient: second unknown fails",
          len(calls) == 4 and sleeps == [5, 10, 20] and states == [("failed", {"reason": "send_timeout"})],
          (len(calls), sleeps, states))


# ---------- _send_queued_item ----------

class StubRpc:
    """Fake _rpc. `steps` is a list of responses or exceptions, one per call (last one repeats)."""
    def __init__(self, response=None, exc=None, steps=None):
        self.steps = steps if steps is not None else [exc if exc is not None else response]
        self.calls = []

    def call(self, method, params, timeout=15.0):
        self.calls.append((method, params, timeout))
        step = self.steps[min(len(self.calls), len(self.steps)) - 1]
        if isinstance(step, BaseException):
            raise step
        return step


OK_RESPONSE = {"jsonrpc": "2.0", "id": 1, "result": {
    "timestamp": 1700000000789, "results": [{"recipientAddress": {"number": "+1234567890"}, "type": "SUCCESS"}]}}


def timeout_exc():
    return RuntimeError(f"Timeout waiting for JSON-RPC response: send. stderr: {STDERR_SECRET}")


def pre_send_exc():
    return RuntimeError(f"jsonRpc process exited (1) during call:send (pre-send). stderr: {STDERR_SECRET}")


def test_send_exceptions_classified_with_real_client():
    """Drive the real JsonRpcStdioClient against tiny child processes to get its real exceptions."""
    import types
    import jsonrpc_stdio

    def child(body):
        code = "import os, sys, time\n" + f"sys.stderr.write({STDERR_SECRET!r} + '\\n'); sys.stderr.flush()\n" + body
        return jsonrpc_stdio.JsonRpcStdioClient([sys.executable, "-I", "-c", code])

    def stderr_seen(client):
        return wait_for(lambda: STDERR_SECRET in client._stderr_summary(), 5.0)

    def run(client):
        saved = sw._rpc
        sw._rpc = client
        try:
            return sw._send_queued_item(item("real"))
        finally:
            sw._rpc = saved

    clients = []
    real_time = jsonrpc_stdio.time
    try:
        # post-write: request written, no answer -> timeout (clock sped up 100x so 30 s pass in ~0.5 s)
        c = child("sys.stdin.readline()\ntime.sleep(30)\n")
        clients.append(c)
        stderr_seen(c)
        jsonrpc_stdio.time = types.SimpleNamespace(monotonic=lambda: real_time.monotonic() * 100)
        try:
            st = run(c)
        finally:
            jsonrpc_stdio.time = real_time
        check("real client: timeout after write -> unknown/timeout", st == ("unknown", None, "timeout"), st)

        # post-write: process reads the request and dies
        c = child("sys.stdin.readline()\nsys.exit(3)\n")
        clients.append(c)
        stderr_seen(c)
        st = run(c)
        check("real client: died after write -> unknown", st[0] == "unknown" and st[2] in ("closed", "exited"), st)

        # pre-write: process already gone before the call
        c = child("sys.exit(1)\n")
        clients.append(c)
        stderr_seen(c)
        wait_for(lambda: not c.is_alive())
        st = run(c)
        check("real client: not running before write -> transient/not_running", st == ("transient", None, "not_running"), st)

        # pre-write: process alive but closed its stdin -> BrokenPipeError on write
        c = child("os.close(0)\nsys.stderr.write('stdin closed\\n'); sys.stderr.flush()\ntime.sleep(30)\n")
        clients.append(c)
        wait_for(lambda: "stdin closed" in c._stderr_summary())
        st = run(c)
        check("real client: broken pipe on write -> transient/write_failed", st == ("transient", None, "write_failed"), st)
    finally:
        jsonrpc_stdio.time = real_time
        for c in clients:
            try:
                c._proc.stdin.close()
            except Exception:
                pass
            c.close()

    saved = sw._rpc
    try:
        cases = [
            (RuntimeError(f"jsonRpc process exited (0) during call:send (stdout closed). stderr: {STDERR_SECRET}"), "unknown"),
            (RuntimeError(f"jsonRpc stdout closed while waiting for response: send. stderr: {STDERR_SECRET}"), "unknown"),
            (RuntimeError(f"jsonRpc process exited (1) during call:send (wait). stderr: {STDERR_SECRET}"), "unknown"),
            (RuntimeError(f"something new. stderr: (pre-send) {STDERR_SECRET}"), "unknown"),
            (KeyError("weird"), "unknown"),
            (OSError(5, "Input/output error"), "unknown"),
            (ValueError("I/O operation on closed file."), "transient"),
            (pre_send_exc(), "transient"),
        ]
        for exc, want in cases:
            sw._rpc = StubRpc(exc=exc)
            st = sw._send_queued_item(item("syn"))
            check(f"classify exception: {type(exc).__name__} {str(exc)[:45]!r} -> {want}", st[0] == want, st)
    finally:
        sw._rpc = saved


def test_kill_switch_checked_per_send():
    saved = sw._rpc
    stub = StubRpc(OK_RESPONSE)
    sw._rpc = stub
    with sw._config_state._lock:
        sw._config_state._kill_switch = True
    try:
        st = sw._send_queued_item(item("ks1"))
        check("kill switch at send time -> failed/kill_switch_active, no send",
              st == ("failed", None, "kill_switch_active") and stub.calls == [], (st, stub.calls))

        # accepted before the kill switch turned on, worker reaches it afterwards
        ft = FakeTime()
        q = make_queue(ft)
        rec = Recorder(ft)
        q.enqueue(item("ks2"))
        q.start(sw._send_queued_item, rec, lambda: True)
        wait_for(lambda: rec.states("ks2"))
        q.stop()
        check("kill switch: queued message failed, never sent",
              rec.states("ks2") == [("failed", {"reason": "kill_switch_active"})] and stub.calls == [], rec.states("ks2"))
    finally:
        with sw._config_state._lock:
            sw._config_state._kill_switch = False
        sw._rpc = saved


def test_send_timeout_through_queue():
    """Queue + real _send_queued_item + stub _rpc: no blind resend loop after a timeout."""
    def run(steps):
        saved = sw._rpc
        stub = StubRpc(steps=steps)
        sw._rpc = stub
        try:
            ft = FakeTime()
            q = make_queue(ft)
            rec = Recorder(ft)
            q.start(sw._send_queued_item, rec, lambda: True)
            q.enqueue(item("q"))
            wait_for(lambda: rec.states("q"))
            time.sleep(0.02)
            q.stop()
            return len(stub.calls), ft.sleeps, rec.states("q")
        finally:
            sw._rpc = saved

    n, sleeps, states = run([timeout_exc(), OK_RESPONSE])
    check("queue: timeout -> one retry -> sent",
          n == 2 and sleeps == [5] and states == [("sent", {"signal_timestamp": 1700000000789})], (n, sleeps, states))
    n, sleeps, states = run([timeout_exc(), timeout_exc(), OK_RESPONSE])
    check("queue: timeout twice -> failed/send_timeout, exactly 2 send calls",
          n == 2 and states == [("failed", {"reason": "send_timeout"})], (n, sleeps, states))
    n, sleeps, states = run([pre_send_exc(), pre_send_exc(), pre_send_exc(), OK_RESPONSE])
    check("queue: pre-write error -> normal transient retries, then sent",
          n == 4 and sleeps == [5, 10, 20] and states == [("sent", {"signal_timestamp": 1700000000789})],
          (n, sleeps, states))


def test_jsonrpc_errors_classified():
    it = item("j1")
    saved = sw._rpc
    try:
        for code in (-1, -4, -32600, -32601, -32602):
            sw._rpc = StubRpc({"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": f"bad {SECRET_TEXT}"}})
            st = sw._send_queued_item(it)
            check(f"classify: rpc error {code} -> failed", st[0] == "failed" and st[1] is None and st[2], st)
        for code in (-3, -5, -32603, -99999):
            sw._rpc = StubRpc({"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": "x"}})
            st = sw._send_queued_item(it)
            check(f"classify: rpc error {code} -> transient", st[0] == "transient" and st[1] is None, st)

        sw._rpc = StubRpc(exc=timeout_exc())
        st = sw._send_queued_item(it)
        check("classify: timeout exception -> unknown", st == ("unknown", None, "timeout"), st)

        sw._rpc = None
        st = sw._send_queued_item(it)
        check("classify: rpc not ready -> transient", st == ("transient", None, "rpc_not_ready"), st)

        ok_rpc = StubRpc({"jsonrpc": "2.0", "id": 1, "result": {
            "timestamp": 1700000000456,
            "results": [{"recipientAddress": {"number": "+1234567890"}, "type": "SUCCESS"}]}})
        sw._rpc = ok_rpc
        st = sw._send_queued_item(it)
        check("classify: SUCCESS -> sent with timestamp", st == ("sent", 1700000000456, ""), st)
        check("send call unchanged: send, payload, timeout 30",
              ok_rpc.calls == [("send", it["payload"], 30.0)], ok_rpc.calls)
        tracked = sw._delivery_tracker.get_status(1700000000456)
        check("sent: delivery tracker remembers Joi message_id",
              tracked is not None and tracked["message_id"] == "j1" and tracked["recipient"] == "+1234567890", tracked)

        def res(*types):
            return {"jsonrpc": "2.0", "id": 1, "result": {"timestamp": 11, "results": [
                {"recipientAddress": {"number": f"+12345678{i:02d}"}, "type": t} for i, t in enumerate(types)]}}

        cases = [
            (("SUCCESS", "UNREGISTERED_FAILURE"), "sent"),
            (("UNREGISTERED_FAILURE",), "failed"),
            (("IDENTITY_FAILURE", "PROOF_REQUIRED_FAILURE"), "failed"),
            (("NETWORK_FAILURE",), "transient"),
            (("RATE_LIMIT_FAILURE", "UNREGISTERED_FAILURE"), "transient"),
        ]
        for types, want in cases:
            sw._rpc = StubRpc(res(*types))
            st = sw._send_queued_item(item("j2"))
            check(f"classify: results {'+'.join(types)} -> {want}", st[0] == want, st)
    finally:
        sw._rpc = saved


# ---------- route ----------

def call_route(body):
    with sw.flask_app.test_request_context("/api/v1/message/outbound", method="POST", json=body):
        rv = sw.send_outbound()
    resp, code = rv if isinstance(rv, tuple) else (rv, rv.status_code)
    return code, resp.get_json()


def test_outbound_route_answers_202_with_epoch():
    sw._account = "+1000000000"
    oq = sw._outbound_queue  # module queue, not started: items stay queued
    body = {
        "transport": "signal",
        "message_id": "route-1",
        "recipient": {"id": "owner", "transport_id": "+1234567890"},
        "delivery": {"target": "direct", "group_id": None},
        "content": {"type": "text", "text": SECRET_TEXT},
    }
    code, data = call_route(body)
    check("route: 202 queued", code == 202 and data["status"] == "queued", (code, data))
    check("route: echoes message_id and epoch",
          data["data"] == {"message_id": "route-1", "epoch": sw._outbound_epoch}, data)
    check("route: epoch is a uuid4 hex", bool(re.fullmatch(r"[0-9a-f]{32}", sw._outbound_epoch)))
    check("route: item queued", oq.pending_ids() == ["route-1"], oq.pending_ids())
    queued = oq._pending["route-1"] if hasattr(oq, "_pending") else None
    check("route: payload built as before",
          queued is not None and queued["payload"] == {"account": "+1000000000", "message": SECRET_TEXT,
                                                       "recipients": ["+1234567890"]}
          and queued["recipient_id"] == "+1234567890" and queued["conversation_id"] == "+1234567890", queued)

    code2, data2 = call_route(body)
    check("route: duplicate answers the same 202", code2 == 202 and data2 == data, (code2, data2))
    check("route: duplicate not enqueued", oq.pending_ids() == ["route-1"], oq.pending_ids())

    nobody = dict(body)
    del nobody["message_id"]
    code3, data3 = call_route(nobody)
    gen = data3.get("data", {}).get("message_id") if data3 else None
    check("route: missing message_id -> generated uuid4 hex",
          code3 == 202 and bool(gen and re.fullmatch(r"[0-9a-f]{32}", gen)), data3)
    check("route: generated id queued", oq.pending_ids() == ["route-1", gen], oq.pending_ids())

    group = {
        "message_id": "route-g",
        "recipient": {"id": "owner", "transport_id": "+1234567890"},
        "delivery": {"target": "group", "group_id": "R3JvdXBJZEFCQ0Q="},
        "content": {"type": "text", "text": SECRET_TEXT},
    }
    code4, _ = call_route(group)
    g = oq._pending.get("route-g") if hasattr(oq, "_pending") else None
    check("route: group payload + recipient",
          code4 == 202 and g is not None and g["payload"].get("groupId") == "R3JvdXBJZEFCQ0Q="
          and "recipients" not in g["payload"] and g["recipient_id"] == "R3JvdXBJZEFCQ0Q=", g)

    code5, data5 = call_route({"message_id": "route-bad", "content": {"text": "x"}})
    check("route: validation kept (missing recipient -> 400)", code5 == 400 and data5["error"] == "missing_recipient")
    check("route: invalid request not queued", "route-bad" not in oq.pending_ids())
    code5b, data5b = call_route(dict(body, message_id=123))
    code5c, _ = call_route(dict(body, message_id="x" * 129))
    code5d, _ = call_route(dict(body, message_id=""))
    check("route: non-string / empty / over-long message_id -> 400",
          code5b == 400 and data5b["error"] == "invalid_message_id" and code5c == 400 and code5d == 400,
          (code5b, code5c, code5d))
    check("route: invalid ids not queued", len(oq.pending_ids()) == 3, oq.pending_ids())

    with sw._config_state._lock:
        sw._config_state._kill_switch = True
    try:
        code6, data6 = call_route(dict(body, message_id="route-ks"))
    finally:
        with sw._config_state._lock:
            sw._config_state._kill_switch = False
    check("route: kill switch -> 503 kill_switch_active",
          code6 == 503 and data6 == {"status": "error", "error": "kill_switch_active"}, (code6, data6))

    sw._shutting_down.set()
    try:
        code7, data7 = call_route(dict(body, message_id="route-sd"))
    finally:
        sw._shutting_down.clear()
    check("route: shutting down -> 503 shutting_down",
          code7 == 503 and data7 == {"status": "error", "error": "shutting_down"}, (code7, data7))
    check("route: rejected requests not queued",
          not {"route-ks", "route-sd"} & set(oq.pending_ids()), oq.pending_ids())


TESTS = [
    test_enqueue_returns_queued_and_sends_once,
    test_duplicate_id_not_sent_twice,
    test_transient_retries_with_backoff_then_sent,
    test_stalled_pushed_once_after_60s,
    test_failed_not_retried,
    test_gives_up_after_15_min_as_expired,
    test_drain_returns_unsent_ids_after_timeout,
    test_one_send_at_a_time,
    test_waits_while_rpc_not_ready,
    test_send_fn_exception_is_unknown,
    test_unknown_outcome_retried_at_most_once,
    test_jsonrpc_errors_classified,
    test_send_exceptions_classified_with_real_client,
    test_kill_switch_checked_per_send,
    test_send_timeout_through_queue,
    test_outbound_route_answers_202_with_epoch,
]

for t in TESTS:
    try:
        t()
    except Exception as exc:  # noqa: BLE001
        fails += 1
        print(f"BAD {t.__name__} raised {type(exc).__name__}: {exc}")

leaked = [b for b in capture.blobs if SECRET_TEXT in b]
check("privacy: message text never logged", not leaked, leaked[:1])
leaked = [b for b in capture.blobs if "STDERR_SECRET_4242" in b]
check("privacy: signal-cli stderr / exception text never logged", not leaked, leaked[:1])

print(f"\n{fails} failure(s)")
sys.exit(fails)
