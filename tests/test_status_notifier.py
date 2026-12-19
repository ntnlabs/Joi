"""Mesh status notifier (Task 2): StatusNotifier, receipts, stale flush, "up" lifecycle push."""
import logging
import os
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
    from outbound import OutboundQueue, StatusNotifier  # noqa: E402
    import forwarder  # noqa: E402
    import signal_worker as sw  # noqa: E402
except Exception as exc:
    print(f"BAD import: {type(exc).__name__}: {exc}")
    sys.exit(1)

for h in logging.getLogger().handlers:
    h.setLevel(logging.CRITICAL + 1)


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return cond()


class FakePost:
    """post_to_joi stand-in: fails the first `fail_first` calls, records successes in order."""
    def __init__(self, fail_first=0):
        self.fail_first = fail_first
        self.calls = 0
        self.ok = []
        self.lock = threading.Lock()

    def __call__(self, path, payload, timeout, conversation_id=None):
        with self.lock:
            self.calls += 1
            if self.calls <= self.fail_first:
                return False
            self.ok.append((path, payload, conversation_id))
            return True


def mk(post, alive=lambda: True, **kw):
    n = StatusNotifier(post_fn=post, joi_alive=alive, retry_seconds=0.01, **kw)
    n.start()
    return n


# 1 retries while alive, order preserved
post = FakePost(fail_first=3)
n = mk(post)
for i in range(5):
    n.push("/p", {"i": i}, f"c{i}")
check("push_retries_while_joi_alive", wait_for(lambda: len(post.ok) == 5)
      and [p[1]["i"] for p in post.ok] == [0, 1, 2, 3, 4] and post.calls == 8,
      f"calls={post.calls}")
n.stop()

# 2 stale flush empties notifier and queue; nothing retried while not alive
alive = {"v": False}
post = FakePost()
n = mk(post, alive=lambda: alive["v"])
n.push("/p", {"i": 1}, None)
n.push("/p", {"i": 2}, None)
time.sleep(0.1)
check("no push attempted while joi stale", post.calls == 0)
check("notifier.clear returns count", n.clear() == 2)
alive["v"] = True
time.sleep(0.1)
check("cleared pushes never sent", post.calls == 0)
n.stop()

q = OutboundQueue()
gate, started = threading.Event(), threading.Event()


def slow_send(item):
    started.set()
    gate.wait(5)
    return ("sent", 1, "")


q.start(slow_send, lambda *a: None, lambda: True)
for mid in ("a", "b", "c"):
    q.enqueue({"message_id": mid, "conversation_id": "x", "recipient_id": "x", "payload": {}})
started.wait(2)
dropped = q.clear()
check("stale_flush_empties_queue: clear returns waiting ids, keeps in-progress", sorted(dropped) == ["b", "c"], str(dropped))
gate.set()
check("in-progress send still finishes", wait_for(lambda: q.pending_ids() == []))
sent_ids = []
check("cleared ids can be queued again", q.enqueue({"message_id": "b", "conversation_id": "x", "recipient_id": "x", "payload": {}}))
q.stop()

# 3/6 up lifecycle through config_sync
sw._status_notifier = None
rec = []


class RecNotifier:
    def push(self, path, payload, cid):
        rec.append((path, payload, cid))

    def clear(self, path=None):
        keep = [r for r in rec if path is not None and r[0] != path]
        n = len(rec) - len(keep)
        rec[:] = keep
        return n

    def take(self, path):  # Task 16: the staleness flush takes lifecycle pushes (a pending "missed" goes back)
        taken = [r[1] for r in rec if r[0] == path]
        rec[:] = [r for r in rec if r[0] != path]
        return taken


sw._status_notifier = RecNotifier()
check("_up_pending starts True", sw._up_pending is True)
check("no up before first config sync", rec == [])
# Task 14: the signal-cli bring-up after Joi's config push calls this once signal-cli is ready
sw._push_up_if_pending(None, {})
ups = [r for r in rec if r[0] == sw.LIFECYCLE_PATH]
check("up_pushed_after_first_config_sync_at_startup: exactly one",
      len(ups) == 1 and ups[0][1] == {"event": "up", "epoch": sw._outbound_epoch, "unsent": [],
                                      "joi_quiet_since": None, "missed": {}})
sw._push_up_if_pending(None, {})
check("second config sync pushes no second up", len([r for r in rec if r[0] == sw.LIFECYCLE_PATH]) == 1)

# the real /config/sync route: no up from the route itself (Task 14), it asks for signal-cli instead
rec.clear()
sw._up_pending = True
requested = []
_orig_request = sw._request_signal_cli
sw._request_signal_cli = lambda outage_ms, drop_after_ms: requested.append((outage_ms, drop_after_ms))
try:
    c = sw.flask_app.test_client()
    resp = c.post("/config/sync", json={"identity": {}, "outage_ms": 5, "backlog_drop_after_ms": 900000})
    check("config_sync route pushes no up itself, asks for signal-cli with Joi's outage fields",
          resp.status_code == 200 and rec == [] and requested == [(5, 900000)], f"status={resp.status_code} {requested}")
    resp = c.post("/config/sync", json={"identity": {}})
    check("route: second sync no up", rec == [] and requested[-1] == (None, None))
finally:
    sw._request_signal_cli = _orig_request

# stale flush: renews epoch, sets _up_pending, drops pushes and queue, 202 reads the new epoch
rec.clear()
rec.append((sw.STATUS_PATH, {"message_id": "kept"}, None))
rec.append((sw.LIFECYCLE_PATH, {"event": "up", "epoch": sw._outbound_epoch}, None))
old_epoch = sw._outbound_epoch
sw._up_pending = False
sw._flush_for_stale_joi()
check("flush renews epoch", sw._outbound_epoch != old_epoch)
check("flush drops lifecycle pushes, keeps status pushes (fix wave F1a)",
      rec == [(sw.STATUS_PATH, {"message_id": "kept"}, None)], str(rec))
check("flush sets _up_pending", sw._up_pending is True)
rec.clear()
sw._push_up_if_pending(None, {})
check("up_pushed_after_config_push_following_flush",
      len(rec) == 1 and rec[0][1]["event"] == "up" and rec[0][1]["epoch"] == sw._outbound_epoch != old_epoch)

# 202 carries the renewed epoch
sw._shutting_down.clear()
sw._account = "+1000000000"
with sw.flask_app.test_request_context("/api/v1/message/outbound", method="POST", json={
        "message_id": "m-epoch", "recipient": {"transport_id": "+1234567890"}, "content": {"text": "hi"}}):
    rv = sw.send_outbound()
resp, code = rv if isinstance(rv, tuple) else (rv, rv.status_code)
check("202 reads renewed epoch", code == 202 and resp.get_json()["data"]["epoch"] == sw._outbound_epoch != old_epoch, str(code))
sw._outbound_queue.clear()

# 4 bound drops oldest
post = FakePost()
n = StatusNotifier(post_fn=post, joi_alive=lambda: False, retry_seconds=0.01, max_queue=3)
n.start()
for i in range(5):
    n.push("/p", {"i": i}, None)
check("queue_bound_drops_oldest", n.clear() == 3)
n = StatusNotifier(post_fn=post, joi_alive=lambda: False, retry_seconds=0.01, max_queue=3)
for i in range(5):
    n.push("/p", {"i": i}, None)
check("bound keeps the newest", [x[1]["i"] for x in n._items] == [2, 3, 4])

# 5 receipt pushes delivered / read with message_id
rec.clear()
sw._delivery_tracker.register_sent(555001, "+1234567890", "joi-msg-1")
sw._delivery_tracker.register_sent(555002, "+1234567890", None)
raw = {"envelope": {"sourceNumber": "+1234567890", "receiptMessage": {"isDelivery": True, "timestamps": [555001, 555002]}}}
check("receipt handled", sw._handle_receipt_message(raw) is True)
check("receipt_pushes_delivered_with_message_id",
      rec == [(sw.STATUS_PATH, {"message_id": "joi-msg-1", "state": "delivered", "signal_timestamp": None, "reason": None},
               "+1234567890")], str(rec))
rec.clear()
sw._handle_receipt_message({"envelope": {"sourceNumber": "+1234567890", "receiptMessage": {"isRead": True, "timestamps": [555001]}}})
check("read receipt pushed", len(rec) == 1 and rec[0][1]["state"] == "read" and rec[0][1]["message_id"] == "joi-msg-1")
rec.clear()
sw._handle_receipt_message(raw)
check("repeat receipt pushes nothing", rec == [])
check("mark_* return ids", sw._delivery_tracker.mark_read([999]) == [])

# notify hook payload shape
rec.clear()
item = {"message_id": "m1", "conversation_id": "+1234567890", "recipient_id": "+1234567890", "payload": {}}
sw._notify_outbound_state(item, "sent", {"signal_timestamp": 42})
sw._notify_outbound_state(item, "failed", {"reason": "expired"})
sw._notify_outbound_state(item, "stalled", {})
check("status payloads carry all four keys",
      [r[1] for r in rec] == [
          {"message_id": "m1", "state": "sent", "signal_timestamp": 42, "reason": None},
          {"message_id": "m1", "state": "failed", "signal_timestamp": None, "reason": "expired"},
          {"message_id": "m1", "state": "stalled", "signal_timestamp": None, "reason": None}], str(rec))
check("conversation id passed for routing", all(r[2] == "+1234567890" for r in rec))

# post_to_joi: routing key + signing + single attempt
class Resp:
    status_code = 204


seen = {}


class FakeClient:
    def post(self, url, content, headers, timeout):
        seen.update(url=url, headers=headers, timeout=timeout)
        return Resp()


class FakeRouting:
    def is_enabled(self):
        return True

    def get_backend_for_payload(self, payload):
        seen["routing_payload"] = payload
        return "back", "http://backend:1"


import os
os.environ["MESH_HMAC_SECRET_BACK"] = "ab" * 32
sigs = []
_orig_crh = forwarder.create_request_headers
forwarder.create_request_headers = lambda body, secret: (sigs.append(secret), _orig_crh(body, secret))[1]
forwarder._get_client = lambda: FakeClient()
forwarder._get_hmac_secret = lambda: b"k" * 32
forwarder._routing_state = FakeRouting()
ok = forwarder.post_to_joi("/api/v1/message/status", {"a": 1}, 5, "grp-id")
check("post_to_joi routes by conversation_id, signs, True on 2xx",
      ok == "ok" and seen["url"] == "http://backend:1/api/v1/message/status" and "X-HMAC-SHA256" in seen["headers"]
      and seen["routing_payload"]["conversation"]["id"] == "grp-id" and seen["routing_payload"]["sender"]["transport_id"] == "grp-id")
check("routed push signed with the backend secret", sigs[-1] == bytes.fromhex("ab" * 32), str(sigs))
for code, want in ((503, "retry"), (401, "retry"), (403, "retry"), (408, "retry"), (429, "retry"), (404, "reject:404"), (422, "reject:422")):
    Resp.status_code = code
    check(f"post_to_joi {code} -> {want}", forwarder.post_to_joi("/p", {}, 5, None) == want)
forwarder._routing_state = None
forwarder._get_hmac_secret = lambda: None
check("post_to_joi fail-closed without key", forwarder.post_to_joi("/p", {}, 5, None) == "retry")


# --- fix round 1 ---
# reject drops the head, next push delivered
class Scripted:
    def __init__(self, answers):
        self.answers, self.ok, self.calls = list(answers), [], 0

    def __call__(self, path, payload, timeout, cid=None):
        self.calls += 1
        a = self.answers.pop(0) if self.answers else "ok"
        if a == "ok":
            self.ok.append(payload["message_id"])
        return a


post = Scripted(["reject:422"])
n = mk(post)
n.push("/p", {"message_id": "bad"}, None)
n.push("/p", {"message_id": "good"}, None)
check("reject drops the head, the next push is delivered", wait_for(lambda: post.ok == ["good"]) and post.calls == 2, str(post.ok))
n.stop()

# retried head past 15 minutes is dropped
t = {"now": 0.0}
post = Scripted(["retry"] * 1000)
n = StatusNotifier(post_fn=post, joi_alive=lambda: True, retry_seconds=0.01, clock=lambda: t["now"])
n.start()
n.push("/p", {"message_id": "stuck"}, None)
n.push("/p", {"message_id": "next"}, None)
wait_for(lambda: post.calls >= 3)
check("head still retried before 15 min", len(n._items) == 2)
post.answers = ["retry", "retry"] + []
t["now"] = 15 * 60 + 1
check("head past 15 min is dropped, next push delivered",
      wait_for(lambda: len(n._items) <= 1) and wait_for(lambda: n._items == [] or n._items[0][1]["message_id"] == "next"))
n.stop()

# transient send, then clear: no further send, id returned
q = OutboundQueue()
sent_calls = []


def transient(item):
    sent_calls.append(item["message_id"])
    return ("transient", None, "net")


q.start(transient, lambda *a: None, lambda: True)
q.enqueue({"message_id": "a", "conversation_id": "x", "recipient_id": "x", "payload": {}})
wait_for(lambda: len(sent_calls) == 1)
time.sleep(0.05)  # worker is now in retry backoff, not in the RPC
cleared = q.clear()
check("backoff item is dropped by clear and returned", cleared == ["a"] and q.pending_ids() == [], str(cleared))
time.sleep(6)  # past the first 5 s retry delay
check("no further send after clear", sent_calls == ["a"], str(sent_calls))
q.stop()

# not-ready item dropped by clear
q = OutboundQueue()
calls = []
q.start(lambda i: (calls.append(1), ("sent", 1, ""))[1], lambda *a: None, lambda: False)
q.enqueue({"message_id": "w", "conversation_id": "x", "recipient_id": "x", "payload": {}})
time.sleep(0.05)
check("waiting-for-signal-cli item dropped by clear", q.clear() == ["w"])
q.stop()

# receipts: sender check
rec.clear()
sw._delivery_tracker.register_sent(777001, "+1234567890", "dm-1")
bad = {"envelope": {"sourceNumber": "+1999999999", "receiptMessage": {"isDelivery": True, "timestamps": [777001]}}}
sw._handle_receipt_message(bad)
check("receipt from wrong sender gives no push", rec == [])
none_src = {"envelope": {"receiptMessage": {"isDelivery": True, "timestamps": [777001]}}}
sw._handle_receipt_message(none_src)
check("receipt without sender gives no push", rec == [])
good = {"envelope": {"sourceNumber": "+1234567890", "receiptMessage": {"isDelivery": True, "timestamps": [777001]}}}
sw._handle_receipt_message(good)
check("right sender (after a wrong one) gives a push", len(rec) == 1 and rec[0][1]["message_id"] == "dm-1")
rec.clear()
sw._delivery_tracker.register_sent(777002, "grp-xyz", "g-1", is_group=True)
sw._handle_receipt_message({"envelope": {"sourceUuid": "uuid-of-member", "receiptMessage": {"isDelivery": True, "timestamps": [777002]}}})
check("group message accepts any sender", len(rec) == 1 and rec[0][1]["message_id"] == "g-1")
rec.clear()
for i in range(150):
    sw._delivery_tracker.register_sent(880000 + i, "+1234567890", f"bulk-{i}")
sw._handle_receipt_message({"envelope": {"sourceNumber": "+1234567890", "receiptMessage": {
    "isDelivery": True, "timestamps": list(range(880000, 880150))}}})
check("150 timestamps: only 100 handled", len(rec) == 100, str(len(rec)))


# --- final fix wave F1a: the staleness flush keeps status pushes, drops lifecycle pushes ---
def test_flush_keeps_status_pushes():
    """A "sent" pending when Joi goes stale reaches her after her next config push, ahead of the
    new "up"; a stale "up" with the old epoch never goes out. Bounds unchanged."""
    import outbound as outbound_mod
    alive = {"v": False}  # Joi stale: nothing attempted
    post = FakePost()
    n = StatusNotifier(post_fn=post, joi_alive=lambda: alive["v"], retry_seconds=0.01)
    n.start()
    saved = sw._status_notifier
    sw._status_notifier = n
    try:
        old_epoch = sw._outbound_epoch
        sw._push_status("m-sent", "sent", "+1234567890", signal_timestamp=77)
        n.push(sw.LIFECYCLE_PATH, {"event": "up", "epoch": old_epoch, "unsent": [], "joi_quiet_since": None,
                                   "missed": {}}, None)  # an "up" Joi never got
        sw._push_status("m-read", "read", "+1234567890")
        sw._push_status("m-failed", "failed", "+1234567890", reason="expired")
        sw._up_pending = False
        sw._flush_for_stale_joi()
        check("F1a flush: status pushes kept, the old-epoch up dropped",
              [p[1].get("message_id") or p[1].get("event") for p in n._items] == ["m-sent", "m-read", "m-failed"],
              str([p[1] for p in n._items]))
        alive["v"] = True  # Joi's config push restored the key
        sw._push_up_if_pending(None, {})
        got = wait_for(lambda: len(post.ok) == 4)
        order = [(p[0], p[1].get("message_id") or p[1].get("event")) for p in post.ok]
        check("F1a: sent/read/failed reach Joi after her push, ahead of the new up",
              got and order == [(sw.STATUS_PATH, "m-sent"), (sw.STATUS_PATH, "m-read"), (sw.STATUS_PATH, "m-failed"),
                                (sw.LIFECYCLE_PATH, "up")], str(order))
        ups = [p[1] for p in post.ok if p[0] == sw.LIFECYCLE_PATH]
        check("F1a: the only up carries the new epoch", len(ups) == 1 and ups[0]["epoch"] == sw._outbound_epoch != old_epoch,
              str(ups))
        check("F1a: the sent push is unchanged (id, state, Signal timestamp)",
              post.ok[0][1] == {"message_id": "m-sent", "state": "sent", "signal_timestamp": 77, "reason": None}
              and post.ok[0][2] == "+1234567890", str(post.ok[0]))
        check("F1a: bounds unchanged (queue 1000, give up after 15 min)",
              outbound_mod.NOTIFIER_MAX_QUEUE == 1000 and outbound_mod.PUSH_GIVE_UP_SECONDS == 15 * 60
              and n._max == 1000)
    finally:
        n.stop()
        sw._status_notifier = saved
        sw._outbound_queue.clear()


try:
    test_flush_keeps_status_pushes()
except Exception as exc:  # noqa: BLE001
    fails += 1
    print(f"BAD test_flush_keeps_status_pushes raised {type(exc).__name__}: {exc}")

print(f"\n{fails} failure(s)")
sys.exit(1 if fails else 0)
