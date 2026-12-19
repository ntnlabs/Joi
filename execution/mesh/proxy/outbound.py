"""Outbound message queue: accept Joi's messages at once, send them in the background.

One daemon worker sends one message at a time (signal-cli is fragile: never two sends
in flight). A message is retried until signal-cli accepts it (sent), refuses it for a
reason retrying cannot fix (failed), or 15 min pass since it was queued (failed, reason
"expired"); then the worker moves on to the next one. A send whose outcome is unknown
(e.g. a timeout after the request reached signal-cli, which may still deliver it) is
tried at most once more, so a slow mesh never turns into a resend loop.

Queue and message-id memory are in-memory only: mesh stays stateless across restarts.
"""
import logging
import queue
import threading
import time
from collections import OrderedDict, deque
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("mesh.outbound")

STALLED_AFTER_SECONDS = 60  # push "stalled" once the message in progress is this long past its enqueue
GIVE_UP_AFTER_SECONDS = 15 * 60  # then "failed" with reason "expired"
RETRY_DELAYS_SECONDS = (5, 10, 20, 30)  # between attempts; the last delay repeats
MAX_UNKNOWN_OUTCOMES = 2  # the second send with an unknown outcome fails with reason "send_timeout"
NOT_READY_POLL_SECONDS = 1  # while signal-cli is down, check again this often
DEDUPE_TTL_SECONDS = 24 * 3600  # a message_id seen this recently is a duplicate
DEDUPE_MAX_IDS = 10_000

# send_fn(item) -> ("sent", signal_timestamp, "") | ("transient", None, reason) | ("failed", None, reason)
#                | ("unknown", None, reason)  -- request reached signal-cli but no answer: it may still be sent
SendFn = Callable[[Dict[str, Any]], Tuple[str, Optional[int], str]]
# notify_fn(item, state, extra) with state "stalled" | "sent" | "failed"
NotifyFn = Callable[[Dict[str, Any], str, Dict[str, Any]], None]

STATUS_PUSH_TIMEOUT_SECONDS = 5  # one push attempt
STATUS_RETRY_SECONDS = 10  # between attempts at the head of the notifier queue
NOTIFIER_MAX_QUEUE = 1000
PUSH_GIVE_UP_SECONDS = 15 * 60  # a push still undelivered this long after its first attempt is dropped

_STOP = object()  # wakes the worker when stop() is called


class OutboundQueue:
    """FIFO of outbound messages with a single background sender.

    item = {"message_id": str, "conversation_id": str, "recipient_id": str, "payload": dict}

    `clock` and `sleep` are injectable for tests; by default the worker sleeps on its
    stop event so stop() interrupts a retry wait. drain() always waits in real time.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Optional[Callable[[float], Any]] = None,
    ):
        self._clock = clock
        self._stop = threading.Event()
        self._sleep = sleep if sleep is not None else self._stop.wait
        self._queue: "queue.Queue[Any]" = queue.Queue()  # (enqueued_at, item) or _STOP
        self._cond = threading.Condition()  # guards _seen and _pending; notified when an item finishes
        self._seen: "OrderedDict[str, float]" = OrderedDict()  # message_id -> enqueue time, oldest first
        self._pending: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()  # queued + in progress, FIFO
        self._current: Optional[str] = None  # message_id being sent right now (guarded by _cond)
        self._thread: Optional[threading.Thread] = None
        self._send_fn: Optional[SendFn] = None
        self._notify_fn: Optional[NotifyFn] = None
        self._is_ready: Optional[Callable[[], bool]] = None

    def enqueue(self, item: Dict[str, Any]) -> bool:
        """Queue a message. False if its message_id was seen in the last 24 h (not queued again)."""
        message_id = item["message_id"]
        with self._cond:
            now = self._clock()
            while self._seen:
                oldest_id, seen_at = next(iter(self._seen.items()))
                if now - seen_at < DEDUPE_TTL_SECONDS:
                    break
                del self._seen[oldest_id]
            if message_id in self._seen or message_id in self._pending:
                return False
            self._seen[message_id] = now
            if len(self._seen) > DEDUPE_MAX_IDS:
                self._seen.popitem(last=False)
            self._pending[message_id] = item
            self._queue.put((now, item))
        return True

    def start(self, send_fn: SendFn, notify_fn: NotifyFn, is_ready: Callable[[], bool]) -> None:
        """Start the single sender thread."""
        if self._thread is not None:
            raise RuntimeError("OutboundQueue already started")
        self._send_fn = send_fn
        self._notify_fn = notify_fn
        self._is_ready = is_ready
        self._thread = threading.Thread(target=self._run, name="outbound-sender", daemon=True)
        self._thread.start()
        logger.info("Outbound sender started", extra={"action": "outbound_start"})

    def pending_ids(self) -> List[str]:
        """Ids not yet finished: the one in progress plus everything queued, in order."""
        with self._cond:
            return list(self._pending)

    def drain(self, timeout: float) -> List[str]:
        """Wait until every message is finished or `timeout` seconds pass; return the ids still unsent."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return list(self._pending)

    def clear(self) -> List[str]:
        """Drop every message that is not being sent right now; return their ids.

        A send in progress is never interrupted. Dropped ids are forgotten, so a later
        request with the same id is accepted again.
        """
        with self._cond:
            dropped = [mid for mid in self._pending if mid != self._current]
            for mid in dropped:
                del self._pending[mid]
                self._seen.pop(mid, None)
            self._cond.notify_all()
        return dropped

    def stop(self) -> None:
        """Stop the worker after its current step; an unfinished message stays pending."""
        self._stop.set()
        self._queue.put(_STOP)

    # --- worker ---

    def _run(self) -> None:
        while not self._stop.is_set():
            entry = self._queue.get()
            if entry is _STOP or self._stop.is_set():
                break
            enqueued_at, item = entry
            if self._deliver(item, enqueued_at):
                with self._cond:
                    self._pending.pop(item["message_id"], None)
                    self._cond.notify_all()
        logger.info("Outbound sender stopped", extra={"action": "outbound_stop"})

    def _deliver(self, item: Dict[str, Any], enqueued_at: float) -> bool:
        """Try one message until sent, failed or expired (True), or until stop() (False).

        The stalled and expiry clocks run from enqueue time: waiting behind other messages counts.
        """
        message_id = item["message_id"]
        next_try = enqueued_at
        stalled = False
        attempts = 0
        unknowns = 0
        while not self._stop.is_set():
            if not self._is_pending(message_id):
                return True  # dropped by clear(): stop quietly, no notify
            now = self._clock()
            age = now - enqueued_at
            if age >= GIVE_UP_AFTER_SECONDS:
                logger.warning("Outbound message expired unsent", extra={
                    "message_id": message_id,
                    "attempts": attempts,
                    "action": "outbound_expired",
                })
                self._notify(item, "failed", {"reason": "expired"})
                return True
            if not stalled and age >= STALLED_AFTER_SECONDS:
                stalled = True
                self._notify(item, "stalled", {})
            if now < next_try:
                deadline = enqueued_at + (GIVE_UP_AFTER_SECONDS if stalled else STALLED_AFTER_SECONDS)
                self._sleep(min(next_try, deadline) - now)
                continue
            if not self._ready():
                next_try = now + NOT_READY_POLL_SECONDS
                continue

            with self._cond:
                if message_id not in self._pending:
                    return True  # dropped by clear() after the last check
                self._current = message_id  # from here until the RPC returns, clear() keeps it
            attempts += 1
            try:
                state, signal_timestamp, reason = self._send(item)
            finally:
                with self._cond:
                    self._current = None
            if state == "sent":
                self._notify(item, "sent", {"signal_timestamp": signal_timestamp})
                return True
            if state == "failed":
                self._notify(item, "failed", {"reason": reason})
                return True
            if state == "unknown":
                # signal-cli may still deliver the earlier request: never resend blindly more than once
                unknowns += 1
                if unknowns >= MAX_UNKNOWN_OUTCOMES:
                    logger.warning("Outbound send outcome unknown again, giving up", extra={
                        "message_id": message_id,
                        "reason": reason,
                        "attempts": attempts,
                        "action": "outbound_send_timeout",
                    })
                    self._notify(item, "failed", {"reason": "send_timeout"})
                    return True
            delay = RETRY_DELAYS_SECONDS[min(attempts, len(RETRY_DELAYS_SECONDS)) - 1]
            logger.warning("Outbound send not confirmed, will retry", extra={
                "message_id": message_id,
                "state": state,
                "reason": reason,
                "attempts": attempts,
                "delay_seconds": delay,
                "action": "outbound_retry",
            })
            next_try = self._clock() + delay
        return False

    def _is_pending(self, message_id: str) -> bool:
        with self._cond:
            return message_id in self._pending

    def _ready(self) -> bool:
        try:
            return bool(self._is_ready())
        except Exception as exc:  # noqa: BLE001 - never let a callback kill the sender
            logger.error("Outbound readiness check failed", extra={
                "error_type": type(exc).__name__,
                "action": "outbound_ready_error",
            })
            return False

    def _send(self, item: Dict[str, Any]) -> Tuple[str, Optional[int], str]:
        try:
            return self._send_fn(item)
        except Exception as exc:  # noqa: BLE001 - it may have been raised after the send: outcome unknown
            # Exception text is not logged: it can carry signal-cli stderr (phone numbers)
            logger.error("Outbound send raised", extra={
                "message_id": item["message_id"],
                "error_type": type(exc).__name__,
                "action": "outbound_send_error",
            })
            return ("unknown", None, "exception")

    def _notify(self, item: Dict[str, Any], state: str, extra: Dict[str, Any]) -> None:
        try:
            self._notify_fn(item, state, extra)
        except Exception as exc:  # noqa: BLE001 - never let a callback kill the sender
            logger.error("Outbound state notify failed", extra={
                "message_id": item["message_id"],
                "state": state,
                "error_type": type(exc).__name__,
                "action": "outbound_notify_error",
            })


class StatusNotifier:
    """Pushes state changes to Joi in FIFO order, in memory only.

    One daemon worker retries the head of the queue every `retry_seconds` while
    `joi_alive()` is true; nothing is attempted while Joi counts as stale. The staleness flush
    drops only the lifecycle pushes (clear(path)): status pushes wait for Joi's next config push,
    which brings the key back (each attempt is signed then). `post_fn(path, payload, timeout, conversation_id)`
    makes one attempt and returns "ok", "retry" or "reject:<http status>" (True/False mean ok/retry).
    A rejected push, or one still undelivered PUSH_GIVE_UP_SECONDS after its first attempt,
    is dropped with an error log so it cannot block the pushes behind it.
    """

    def __init__(
        self,
        post_fn: Callable[..., bool],
        joi_alive: Callable[[], bool],
        retry_seconds: float = STATUS_RETRY_SECONDS,
        max_queue: int = NOTIFIER_MAX_QUEUE,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._clock = clock
        self._post_fn = post_fn
        self._joi_alive = joi_alive
        self._retry = retry_seconds
        self._max = max_queue
        self._items: "deque[list]" = deque()  # [path, payload, conversation_id, first_try_time_or_None]
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("StatusNotifier already started")
        self._thread = threading.Thread(target=self._run, name="status-notifier", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()

    def push(self, path: str, payload: Dict[str, Any], conversation_id: Optional[str]) -> None:
        """Queue a push. When the queue is full the oldest entry is dropped."""
        with self._cond:
            if len(self._items) >= self._max:
                self._items.popleft()
                logger.error("Status notifier queue full, dropped the oldest push", extra={
                    "max_queue": self._max,
                    "action": "notifier_overflow",
                })
            self._items.append([path, payload, conversation_id, None])
            self._cond.notify_all()

    def clear(self, path: Optional[str] = None) -> int:
        """Drop everything queued, or only the pushes to `path`; return the count.

        An entry the worker is attempting right now is removed too: the worker only ever removes
        the same entry, so it drops nothing else when that attempt ends.
        """
        with self._cond:
            count = len(self._items)
            if path is None:
                self._items.clear()
            else:
                self._items = deque(item for item in self._items if item[0] != path)
            count -= len(self._items)
        return count

    def take(self, path: str) -> List[Dict[str, Any]]:
        """Remove the pushes queued for `path` and return their payloads, oldest first (as clear(path))."""
        with self._cond:
            taken = [item[1] for item in self._items if item[0] == path]
            self._items = deque(item for item in self._items if item[0] != path)
        return taken

    def flush(self, timeout: float) -> int:
        """Deliver queued pushes now (shutdown): one attempt each, oldest first, until the queue
        is empty or `timeout` seconds pass; return how many remain.

        Stops at the first push Joi does not take (Joi is not answering: the rest would only use
        up the time) and attempts nothing while Joi counts as stale. A rejected push is dropped.
        Call stop() first so the worker does not attempt the same pushes alongside.
        """
        deadline = time.monotonic() + timeout
        while True:
            with self._cond:
                if not self._items:
                    return 0
                head = self._items[0]
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._alive():
                break
            path, payload, conversation_id, _ = head
            result, status = "retry", None
            try:
                result, status = self._outcome(self._post_fn(
                    path, payload, min(STATUS_PUSH_TIMEOUT_SECONDS, remaining), conversation_id))
            except Exception as exc:  # noqa: BLE001
                logger.error("Status push raised", extra={"error_type": type(exc).__name__, "action": "notifier_send_error"})
            if result == "retry":
                break
            if result == "reject":
                logger.error("Status push dropped", extra={
                    "path": path,
                    "message_id": payload.get("message_id"),
                    "status": status,
                    "reason": "rejected",
                    "action": "notifier_push_dropped",
                })
            with self._cond:
                if self._items and self._items[0] is head:
                    self._items.popleft()
        with self._cond:
            return len(self._items)

    def send_now(self, path: str, payload: Dict[str, Any], timeout: float) -> bool:
        """One direct attempt, bypassing the queue (for shutdown)."""
        try:
            return self._outcome(self._post_fn(path, payload, timeout, None))[0] == "ok"
        except Exception as exc:  # noqa: BLE001
            logger.error("Status push raised", extra={"error_type": type(exc).__name__, "action": "notifier_send_error"})
            return False

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                while not self._items and not self._stop.is_set():
                    self._cond.wait()
                if self._stop.is_set():
                    break
                head = self._items[0]
            if not self._alive():
                self._stop.wait(self._retry)
                continue
            path, payload, conversation_id, first = head
            if first is None:
                first = head[3] = self._clock()
            result, status = "retry", None
            try:
                result, status = self._outcome(self._post_fn(path, payload, STATUS_PUSH_TIMEOUT_SECONDS, conversation_id))
            except Exception as exc:  # noqa: BLE001
                logger.error("Status push raised", extra={"error_type": type(exc).__name__, "action": "notifier_send_error"})
            drop = result in ("ok", "reject")
            if result == "reject" or (result == "retry" and self._clock() - first >= PUSH_GIVE_UP_SECONDS):
                drop = True
                logger.error("Status push dropped", extra={
                    "path": path,
                    "message_id": payload.get("message_id"),
                    "status": status,
                    "reason": "rejected" if result == "reject" else "gave_up",
                    "action": "notifier_push_dropped",
                })
            if drop:
                with self._cond:
                    # the head may have been cleared or dropped meanwhile: only remove the same entry
                    if self._items and self._items[0] is head:
                        self._items.popleft()
            else:
                self._stop.wait(self._retry)

    @staticmethod
    def _outcome(result: Any) -> Tuple[str, Optional[int]]:
        """Map a post_fn answer to ("ok" | "retry" | "reject", http status or None)."""
        if result is True or result == "ok":
            return "ok", None
        if isinstance(result, str) and result.startswith("reject"):
            _, _, status = result.partition(":")
            return "reject", int(status) if status.isdigit() else None
        return "retry", None

    def _alive(self) -> bool:
        try:
            return bool(self._joi_alive())
        except Exception:  # noqa: BLE001
            return False
