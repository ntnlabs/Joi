import hashlib
import hmac as _hmac_lib
import json
import logging
import os
import secrets
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, jsonify, request

from config import load_settings
from logging_config import configure_logging

# Configure structured logging early
configure_logging()
from forwarder import (
    forward_to_joi, forward_document_to_joi, forward_typing, pending_inbound_count, post_to_joi,
    set_config_state, set_routing_state,
)
from hmac_auth import (
    InMemoryNonceStore,
    get_shared_secret,
    verify_hmac,
    verify_timestamp,
    DEFAULT_TIMESTAMP_TOLERANCE_MS,
)
from jsonrpc_stdio import JsonRpcStdioClient
from outbound import OutboundQueue, StatusNotifier
from policy import MeshPolicy


logger = logging.getLogger("mesh.signal_worker")

# Thread pool for typing indicator forwards (best-effort, bounded)
_typing_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="typing-fwd")

# HMAC authentication
_hmac_secret = get_shared_secret()  # Initial secret from env (emergency fallback only)
_nonce_store = InMemoryNonceStore()  # Always create - needed when HMAC becomes available
_hmac_timestamp_tolerance = int(os.getenv("MESH_HMAC_TIMESTAMP_TOLERANCE_MS", str(DEFAULT_TIMESTAMP_TOLERANCE_MS)))

# Staleness detection: how many consecutive missed Joi contact cycles before clearing key
MESH_CONFIG_STALENESS_CHECKS = int(os.getenv("MESH_CONFIG_STALENESS_CHECKS", "2"))

# Track last inbound request from Joi (updated on every request — UFW ensures only Joi reaches port 8444)
_last_joi_contact: float = 0.0
_joi_missed_checks: int = 0

# Document handling configuration
# Note: Only extensions supported by ingestion.py (txt, md)
# Extension-based filtering (MIME types from Signal are unreliable)
# UTF-8 validation provides the real security check
ALLOWED_DOCUMENT_EXTENSIONS = {".txt", ".md"}
EXTENSION_TO_MIME = {".txt": "text/plain", ".md": "text/markdown"}
MAX_DOCUMENT_SIZE_BYTES = int(os.getenv("MESH_MAX_DOCUMENT_SIZE", str(1 * 1024 * 1024)))  # 1MB default
SIGNAL_ATTACHMENTS_DIR = Path(os.getenv("SIGNAL_ATTACHMENTS_DIR", "/var/lib/signal-cli/attachments"))


def _redact_pii(value: str, pii_type: str = "phone") -> str:
    """
    Redact PII when privacy mode is enabled. Fails CLOSED - returns redacted on error.

    Args:
        value: The value to potentially redact
        pii_type: Type of PII ("phone", "group", "uuid")

    Returns:
        Redacted value if privacy mode or on error, original only if privacy mode explicitly disabled
    """
    def _do_redact(val: str, ptype: str) -> str:
        """Apply redaction based on type."""
        if ptype == "phone":
            # Show last 4 digits: +1234567890 -> +***7890
            return f"+***{val[-4:]}" if len(val) >= 4 else "+***"
        elif ptype == "group":
            # Show first 4 chars of group ID
            return f"[GRP:{val[:4]}...]" if len(val) >= 4 else "[GRP:...]"
        elif ptype == "uuid":
            # Show first 8 chars of UUID
            return f"{val[:8]}..." if len(val) > 8 else "***"
        else:
            return "[REDACTED]"

    try:
        if _config_state.is_privacy_mode():
            return _do_redact(value, pii_type)
        return value
    except Exception:
        # Fail CLOSED - if we can't check privacy mode, assume it's enabled
        return _do_redact(value, pii_type)


# --- Dedupe Cache ---

class MessageDedupeCache:
    """Thread-safe cache to prevent duplicate message processing."""

    def __init__(self, ttl_seconds: int = 3600, max_size: int = 10000):
        self._cache: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
        self._max_size = max_size
        self._last_prune = time.time()

    def check_and_add(self, message_id: str) -> bool:
        """
        Check if message_id is a duplicate.
        Returns True if it's a NEW message (not seen before).
        Returns False if it's a DUPLICATE (already processed).
        """
        now = time.time()
        with self._lock:
            # Prune old entries periodically (every 5 minutes)
            if now - self._last_prune > 300:
                self._prune(now)
                self._last_prune = now

            if message_id in self._cache:
                return False  # Duplicate

            self._cache[message_id] = now
            return True  # New message

    def _prune(self, now: float) -> None:
        """Remove entries older than TTL."""
        cutoff = now - self._ttl
        expired = [k for k, v in self._cache.items() if v < cutoff]
        for k in expired:
            del self._cache[k]

        # If still too large, remove oldest entries
        if len(self._cache) > self._max_size:
            sorted_items = sorted(self._cache.items(), key=lambda x: x[1])
            to_remove = len(self._cache) - self._max_size
            for k, _ in sorted_items[:to_remove]:
                del self._cache[k]

        if expired:
            logger.debug("Pruned expired dedupe entries", extra={"count": len(expired), "action": "dedupe_prune"})


# --- Delivery Tracker ---

class DeliveryTracker:
    """Track sent messages and their delivery status."""

    def __init__(self, ttl_seconds: int = 86400, max_size: int = 10000):
        # timestamp -> {message_id, recipient, sent_at, delivered_at, read_at}
        self._messages: Dict[int, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
        self._max_size = max_size

    def register_sent(self, timestamp: int, recipient: str, message_id: Optional[str] = None, is_group: bool = False) -> None:
        """Register a sent message for delivery tracking."""
        with self._lock:
            self._prune()
            self._messages[timestamp] = {
                "message_id": message_id,
                "recipient": recipient,
                "is_group": is_group,
                "sent_at": int(time.time() * 1000),
                "delivered_at": None,
                "read_at": None,
            }
            logger.debug("Tracking message", extra={
                "timestamp": timestamp,
                "recipient": _redact_pii(recipient, "phone")
            })

    @staticmethod
    def _sender_ok(entry: Dict[str, Any], sender_ids: Optional[Tuple[str, ...]]) -> bool:
        """A 1:1 message accepts receipts only from its recipient; a group message from any sender.

        sender_ids=None (no check requested) accepts.
        """
        if sender_ids is None or entry.get("is_group"):
            return True
        return entry["recipient"] in sender_ids

    def recipient_of(self, message_id: str) -> Optional[str]:
        """Recipient (transport id) of a tracked message, or None."""
        with self._lock:
            for entry in self._messages.values():
                if entry["message_id"] == message_id:
                    return entry["recipient"]
        return None

    def mark_delivered(self, timestamps: List[int], sender_ids: Optional[Tuple[str, ...]] = None) -> List[str]:
        """Mark messages as delivered. Returns the message_ids newly marked."""
        marked: List[str] = []
        now = int(time.time() * 1000)
        with self._lock:
            for ts in timestamps:
                if ts in self._messages and self._messages[ts]["delivered_at"] is None and self._sender_ok(self._messages[ts], sender_ids):
                    self._messages[ts]["delivered_at"] = now
                    if self._messages[ts]["message_id"]:
                        marked.append(self._messages[ts]["message_id"])
                    logger.info("Message delivered", extra={"timestamp": ts})
        return marked

    def mark_read(self, timestamps: List[int], sender_ids: Optional[Tuple[str, ...]] = None) -> List[str]:
        """Mark messages as read. Returns the message_ids newly marked."""
        marked: List[str] = []
        now = int(time.time() * 1000)
        with self._lock:
            for ts in timestamps:
                if ts in self._messages and self._messages[ts]["read_at"] is None and self._sender_ok(self._messages[ts], sender_ids):
                    self._messages[ts]["read_at"] = now
                    # Also mark as delivered if not already
                    if self._messages[ts]["delivered_at"] is None:
                        self._messages[ts]["delivered_at"] = now
                    if self._messages[ts]["message_id"]:
                        marked.append(self._messages[ts]["message_id"])
                    logger.info("Message read", extra={"timestamp": ts})
        return marked

    def get_status(self, timestamp: int) -> Optional[Dict[str, Any]]:
        """Get delivery status for a message."""
        with self._lock:
            return self._messages.get(timestamp)

    def get_all_status(self) -> Dict[int, Dict[str, Any]]:
        """Get all tracked messages (for debugging)."""
        with self._lock:
            return dict(self._messages)

    def _prune(self) -> None:
        """Remove old entries."""
        now = time.time()
        cutoff = int((now - self._ttl) * 1000)
        expired = [ts for ts, data in self._messages.items() if data["sent_at"] < cutoff]
        for ts in expired:
            del self._messages[ts]

        if len(self._messages) > self._max_size:
            sorted_items = sorted(self._messages.items(), key=lambda x: x[1]["sent_at"])
            to_remove = len(self._messages) - self._max_size
            for ts, _ in sorted_items[:to_remove]:
                del self._messages[ts]


_delivery_tracker = DeliveryTracker()


# --- Routing State for Multi-Backend Routing ---


class RoutingState:
    """Thread-safe routing configuration for multi-backend message forwarding."""

    def __init__(self):
        self._lock = threading.Lock()
        self._enabled = False
        self._default_backend = "joi"
        self._backends: Dict[str, str] = {}  # name -> url
        self._rules: List[Dict[str, Any]] = []

    def update_from_config(self, routing_config: Dict[str, Any]) -> None:
        """Update routing from pushed config."""
        with self._lock:
            self._enabled = routing_config.get("enabled", False)
            self._default_backend = routing_config.get("default_backend", "joi")
            self._backends = {
                name: cfg.get("url", "")
                for name, cfg in routing_config.get("backends", {}).items()
            }
            self._rules = routing_config.get("rules", [])

        if self._enabled:
            logger.info("Routing enabled", extra={
                "backend_count": len(self._backends),
                "rule_count": len(self._rules)
            })
        else:
            logger.debug("Routing disabled, using default backend")

    def is_enabled(self) -> bool:
        """Check if multi-backend routing is enabled."""
        with self._lock:
            return self._enabled

    def get_backend_for_payload(self, payload: Dict[str, Any]) -> Tuple[str, str]:
        """Determine backend for message. Returns (name, url)."""
        with self._lock:
            if not self._enabled:
                return self._default_backend, self._backends.get(self._default_backend, "")

            conversation = payload.get("conversation", {})
            conv_type = conversation.get("type")
            conv_id = conversation.get("id", "")
            sender_id = payload.get("sender", {}).get("transport_id", "")

            # Check rules in order
            for rule in self._rules:
                match = rule.get("match", {})
                backend = rule.get("backend")

                # Group match
                if "group" in match and conv_type == "group":
                    if match["group"] == conv_id:
                        url = self._backends.get(backend, "")
                        if url:
                            return backend, url

                # User match (DM or group sender)
                if "user" in match:
                    if match["user"] == sender_id or match["user"] == conv_id:
                        url = self._backends.get(backend, "")
                        if url:
                            return backend, url

            # Default
            return self._default_backend, self._backends.get(self._default_backend, "")


# --- Config State for Joi-pushed config (memory-only, no disk) ---


class ConfigState:
    """
    Thread-safe config state management for pushed config from Joi.

    Memory-only - no disk persistence. Mesh is stateless, always waits for Joi push.

    SECURITY: Joi is authoritative. Mesh starts clean, receives config from Joi.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._config: Dict[str, Any] = {}
        self._config_hash: str = ""
        self._last_update: float = 0

        # HMAC rotation support (in-memory only — never written to disk)
        self._old_hmac_secret: Optional[bytes] = None
        self._old_hmac_expires: float = 0
        self._new_hmac_secret: Optional[bytes] = None
        self._hmac_configured: bool = False  # True once key has been pushed by Joi

        # Reference to MeshPolicy instance (set by main)
        self._mesh_policy: Optional[MeshPolicy] = None

        # Reference to RoutingState instance (set by main)
        self._routing_state: Optional[RoutingState] = None

        # Security flags (pushed from Joi)
        self._privacy_mode: bool = False
        self._kill_switch: bool = False

    def set_mesh_policy(self, policy: MeshPolicy) -> None:
        """Set reference to MeshPolicy instance for reloading."""
        self._mesh_policy = policy

    def set_routing_state(self, routing_state: RoutingState) -> None:
        """Set reference to RoutingState instance for routing updates."""
        self._routing_state = routing_state

    def apply_config(self, config: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        """
        Apply new config from Joi (memory only, no disk persistence).

        Returns (config_hash, challenge_response). challenge_response is None
        if no bootstrap_challenge was included in the payload.
        """
        with self._lock:
            # Handle bootstrap key (only when not yet configured)
            bootstrap_key_hex = config.pop("bootstrap_hmac_key", None)
            bootstrap_challenge = config.pop("bootstrap_challenge", None)
            challenge_response: Optional[str] = None

            if bootstrap_key_hex and not self._hmac_configured:
                try:
                    self._new_hmac_secret = bytes.fromhex(bootstrap_key_hex)
                    self._hmac_configured = True
                    logger.info("Bootstrap HMAC key accepted from Joi", extra={"action": "hmac_bootstrap"})
                except ValueError:
                    logger.error("Bootstrap HMAC key is not valid hex — ignoring", extra={"action": "hmac_bootstrap_error"})

            # Compute challenge response (always, if challenge provided and key is available)
            if bootstrap_challenge and self._new_hmac_secret:
                challenge_response = _hmac_lib.new(
                    self._new_hmac_secret,
                    bootstrap_challenge.encode(),
                    hashlib.sha256,
                ).hexdigest()

            # Handle HMAC rotation if present
            rotation = config.pop("hmac_rotation", None)
            if rotation:
                self._handle_hmac_rotation(rotation)

            # Handle security flags (extract before storing)
            security = config.get("security", {})
            old_kill_switch = self._kill_switch
            self._privacy_mode = bool(security.get("privacy_mode", False))
            self._kill_switch = bool(security.get("kill_switch", False))

            # Log security flag changes
            if self._kill_switch and not old_kill_switch:
                logger.warning("KILL SWITCH ACTIVATED - forwarding disabled", extra={
                    "action": "kill_switch",
                    "status": "activated"
                })
            elif not self._kill_switch and old_kill_switch:
                logger.info("Kill switch deactivated - forwarding resumed", extra={
                    "action": "kill_switch",
                    "status": "deactivated"
                })

            if self._privacy_mode:
                logger.info("Privacy mode enabled - PII redacted in logs", extra={"privacy_mode": True})

            # Remove timestamp_ms before storing (it's metadata, not config)
            config.pop("timestamp_ms", None)

            self._config = config
            self._config_hash = self._compute_hash(config)
            self._last_update = time.time()

            # Update MeshPolicy in memory (no disk)
            if self._mesh_policy:
                self._mesh_policy.update_from_config(config)

            # Update RoutingState from config
            routing = config.get("routing", {})
            if self._routing_state:
                self._routing_state.update_from_config(routing)

            return self._config_hash, challenge_response

    def is_hmac_configured(self) -> bool:
        """Return True if an HMAC key has been pushed by Joi."""
        with self._lock:
            return self._hmac_configured

    def clear_hmac(self) -> None:
        """Clear HMAC key — mesh returns to waiting-for-bootstrap state."""
        with self._lock:
            self._new_hmac_secret = None
            self._old_hmac_secret = None
            self._hmac_configured = False
            logger.info("HMAC key cleared — waiting for Joi push", extra={"action": "hmac_cleared"})

    def is_kill_switch_active(self) -> bool:
        """Check if kill switch is active (forwarding disabled)."""
        with self._lock:
            return self._kill_switch

    def is_privacy_mode(self) -> bool:
        """Check if privacy mode is enabled (PII redaction)."""
        with self._lock:
            return self._privacy_mode

    def _handle_hmac_rotation(self, rotation: Dict[str, Any]) -> None:
        """Handle HMAC key rotation from config push."""
        new_secret_hex = rotation.get("new_secret")
        grace_period_ms = rotation.get("grace_period_ms", 60000)

        if new_secret_hex:
            # Save current secret as old (for grace period)
            # Use in-memory key if set (from previous rotation), otherwise env fallback
            self._old_hmac_secret = self._new_hmac_secret if self._new_hmac_secret else get_shared_secret()
            self._old_hmac_expires = time.time() + (grace_period_ms / 1000)

            # Store new secret in memory only — never write to disk
            self._new_hmac_secret = bytes.fromhex(new_secret_hex)
            self._hmac_configured = True

            logger.info("HMAC rotation: new key active", extra={
                "action": "hmac_rotation",
                "grace_period_seconds": grace_period_ms // 1000
            })

    def _compute_hash(self, config: Dict[str, Any]) -> str:
        """Compute SHA256 hash of config."""
        normalized = json.dumps(config, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def get_hash(self) -> str:
        """Get current config hash."""
        with self._lock:
            return self._config_hash

    def get_hmac_secrets(self) -> Tuple[bytes, Optional[bytes]]:
        """
        Get HMAC secrets for verification.

        Returns (current_secret, old_secret_if_in_grace_period).
        During rotation, both keys are valid.
        """
        with self._lock:
            # If we have a new secret that hasn't been loaded into module-level yet
            current = self._new_hmac_secret if self._new_hmac_secret else get_shared_secret()

            # Check if old secret is still valid (grace period)
            if self._old_hmac_secret and time.time() < self._old_hmac_expires:
                return current, self._old_hmac_secret

            return current, None


_routing_state = RoutingState()
_config_state = ConfigState()
_config_state.set_routing_state(_routing_state)


# Global RPC client (shared between receiver thread and HTTP server)
_rpc: Optional[JsonRpcStdioClient] = None
_rpc_lock = threading.RLock()  # Reentrant: watchdog calls restart while holding lock
_account: str = ""
_account_uuid: str = ""
_dedupe_cache = MessageDedupeCache()

# Signal-cli config for restart capability
_signal_cli_bin: str = ""
_signal_cli_config_dir: str = ""
_rpc_restart_count: int = 0
_rpc_last_health_check: float = 0.0
_rpc_healthy: bool = True

# Watchdog settings
WATCHDOG_INTERVAL_SECONDS = 60  # Check health every 60 seconds
WATCHDOG_TIMEOUT_SECONDS = 10  # Health check timeout
MAX_RESTART_ATTEMPTS = 5  # Max restarts before giving up
RESTART_COOLDOWN_SECONDS = 30  # Wait between restart attempts

# Outbound: Joi's messages are accepted at once (202) and sent one at a time in the background
_outbound_queue = OutboundQueue()
_shutting_down = threading.Event()  # set on shutdown: new outbound messages are refused
_outbound_epoch: str = uuid.uuid4().hex  # identifies this queue's lifetime; returned with every 202
# Graceful stop on SIGTERM/SIGINT; the total stays well under the unit's TimeoutStopSec=60
SHUTDOWN_FLUSH_SECONDS = 20  # wait this long for the outbound queue to empty
SHUTDOWN_NOTIFY_SECONDS = 10  # then this long for pending status pushes + the shutting_down push
SIGNAL_CLI_STOP_SECONDS = 15  # then this long for signal-cli to exit on SIGTERM before SIGKILL
EXIT_CHECK_SECONDS = 1.0  # the receive loop checks _exit_now at least this often
_exit_now = threading.Event()  # set by the shutdown thread when done: the receive loop ends
_shutdown_started = threading.Lock()  # taken once (never released): one shutdown per process
# Signal unlinked this device: same exit code as Joi's tamper stop; the unit's
# RestartPreventExitStatus=78 keeps mesh stopped until someone re-links and starts it
UNLINKED_EXIT_CODE = 78
_shutdown_reason = "stop"  # sent with the shutting_down push: "stop" (SIGTERM/SIGINT) or "signal_unlinked"
_exit_code = 0  # main() exits with this once the shutdown is done (UNLINKED_EXIT_CODE after an unlink)
_outbound_accept_lock = threading.Lock()  # the outbound route queues under it; the flush waits for it
MAX_OUTBOUND_MESSAGE_ID_LENGTH = 128
MAX_RECEIPT_TIMESTAMPS = 100  # timestamps handled per receipt; the rest are ignored
STATUS_PATH = "/api/v1/message/status"
LIFECYCLE_PATH = "/api/v1/mesh/lifecycle"
_status_notifier: Optional[StatusNotifier] = None  # created in main(); pushes states to Joi
# True until the first /config/sync of this queue lifetime (startup or after a staleness flush)
# has been applied: then "up" is pushed. Set by the watchdog, read by the Flask handler.
_up_pending = True
_up_pending_lock = threading.Lock()


def _joi_alive() -> bool:
    """Joi counts as alive while mesh holds its key and has not missed too many checks."""
    return _joi_missed_checks < MESH_CONFIG_STALENESS_CHECKS and _config_state.is_hmac_configured()


def _push_status(message_id: str, state: str, conversation_id: Optional[str], **extra: Any) -> None:
    """Queue a state push for Joi (all four payload keys always present)."""
    if _status_notifier is None:
        return
    _status_notifier.push(STATUS_PATH, {
        "message_id": message_id,
        "state": state,
        "signal_timestamp": extra.get("signal_timestamp"),
        "reason": extra.get("reason"),
    }, conversation_id)


def _notify_outbound_state(item: Dict[str, Any], state: str, extra: Dict[str, Any]) -> None:
    """OutboundQueue notify hook: log, then push the state to Joi."""
    _log_outbound_state(item, state, extra)
    _push_status(item["message_id"], state, item["conversation_id"], **extra)


def _flush_for_stale_joi() -> None:
    """Joi went stale: forget everything queued for it; "up" follows its next config push."""
    global _outbound_epoch, _up_pending
    dropped_pushes = _status_notifier.clear() if _status_notifier is not None else 0
    dropped_messages = _outbound_queue.clear()
    _outbound_epoch = uuid.uuid4().hex
    with _up_pending_lock:
        _up_pending = True
    logger.warning("Joi stale: flushed notifier and outbound queue", extra={
        "dropped_pushes": dropped_pushes,
        "dropped_messages": len(dropped_messages),
        "action": "stale_flush",
    })


def _push_up_if_pending() -> None:
    """After a successful config sync: tell Joi mesh's queue started empty (once per lifetime)."""
    global _up_pending
    with _up_pending_lock:
        if not _up_pending:
            return
        _up_pending = False
        epoch = _outbound_epoch
    if _status_notifier is not None:
        _status_notifier.push(LIFECYCLE_PATH, {"event": "up", "epoch": epoch, "unsent": []}, None)


def _start_shutdown(reason: str, exit_code: int, signum: Optional[int] = None) -> bool:
    """Start this process's one graceful shutdown: refuse new outbound, start the shutdown thread.

    Returns False (and changes nothing) when a shutdown is already under way. No logging here:
    the signal handler calls it, and a log write it interrupts must not be re-entered.
    """
    global _shutdown_reason, _exit_code
    if not _shutdown_started.acquire(blocking=False):
        return False
    _shutdown_reason, _exit_code = reason, exit_code
    _shutting_down.set()
    threading.Thread(target=_graceful_shutdown, args=(signum,), name="mesh-shutdown", daemon=True).start()
    return True


def _begin_shutdown(signum, frame) -> None:
    """SIGTERM/SIGINT handler (main thread): start the shutdown once; later signals do nothing."""
    _start_shutdown("stop", 0, signum)


def _stop_for_unlink(source: str) -> None:
    """Signal unlinked this device (source: startup, send or watchdog): stop mesh for good.

    Logs the one CRITICAL line, then the graceful shutdown with reason "signal_unlinked" and exit
    code 78. Never blocks (it only starts the shutdown thread), so any thread may call it. Does
    nothing when a shutdown is already under way, from an earlier detection or a SIGTERM: the
    process exits anyway, and the next start checks the account again.
    """
    if not _start_shutdown("signal_unlinked", UNLINKED_EXIT_CODE):
        return
    logger.critical("Signal device unlinked; re-link required (sysprep/mesh/stage2.md section 7)", extra={
        "source": source, "action": "signal_unlinked",
    })


def _graceful_shutdown(signum: Optional[int] = None) -> None:
    """Shutdown thread: flush the outbound queue, tell Joi which ids were not sent, then let main() exit.

    Inbound keeps flowing meanwhile: the receive loop runs until _exit_now, then main() closes
    signal-cli gracefully. _exit_now is set even if a step fails, so mesh never hangs here.
    After an unlink no send can succeed and none is started (see _send_queued_item), so the
    queue is reported unsent at once instead of waiting out the flush.
    """
    try:
        flush_seconds = 0 if _shutdown_reason == "signal_unlinked" else SHUTDOWN_FLUSH_SECONDS
        logger.warning("Shutdown requested: refusing new outbound, flushing the queue", extra={
            "signal": signum,
            "reason": _shutdown_reason,
            "pending": len(_outbound_queue.pending_ids()),
            "timeout_seconds": flush_seconds,
            "action": "shutdown_begin",
        })
        with _outbound_accept_lock:
            pass  # a request that passed the shutting_down check before the signal finishes queueing first
        # A send inside the RPC call is waited for (after an unlink none can be: its detector holds
        # _rpc_lock or is the sender itself, and no send starts afterwards)
        unsent = _outbound_queue.drain(flush_seconds)
        _outbound_queue.stop()
        notifier = _status_notifier
        if notifier is None:
            logger.warning("Shutdown: no status notifier, Joi not told", extra={
                "unsent": len(unsent), "action": "shutdown_notify_skipped"})
            return
        # One budget for both: pending pushes (e.g. "sent") first, so they reach Joi before the
        # lifecycle push; the second half is kept for the lifecycle push itself.
        deadline = time.monotonic() + SHUTDOWN_NOTIFY_SECONDS
        notifier.stop()  # no background attempts from here: flush() delivers in order
        left = notifier.flush(SHUTDOWN_NOTIFY_SECONDS / 2)
        remaining = deadline - time.monotonic()
        told = remaining > 0 and notifier.send_now(LIFECYCLE_PATH, {
            "event": "shutting_down", "epoch": _outbound_epoch, "unsent": unsent, "reason": _shutdown_reason,
        }, timeout=remaining)
        logger.warning("Shutdown: queue flushed, Joi notified", extra={
            "unsent": len(unsent),
            "pushes_left": left,
            "joi_told": told,
            "action": "shutdown_notified",
        })
    except Exception as exc:  # noqa: BLE001 - never block the exit
        logger.error("Shutdown sequence failed", extra={"error_type": type(exc).__name__, "action": "shutdown_error"})
    finally:
        _exit_now.set()


def _start_signal_cli() -> JsonRpcStdioClient:
    """Start signal-cli subprocess and return RPC client."""
    global _rpc_healthy
    logger.info("Starting signal-cli subprocess...", extra={"action": "signal_cli_start"})
    rpc = JsonRpcStdioClient(
        [
            _signal_cli_bin,
            "--config",
            _signal_cli_config_dir,
            "jsonRpc",
            "--receive-mode=on-connection",
        ]
    )
    _rpc_healthy = True
    logger.info("signal-cli started", extra={"pid": rpc.get_pid()})
    return rpc


def _restart_signal_cli() -> bool:
    """
    Restart signal-cli subprocess.

    Returns True if restart succeeded, False otherwise.
    """
    global _rpc, _rpc_restart_count, _rpc_healthy

    with _rpc_lock:
        _rpc_restart_count += 1

        if _rpc_restart_count > MAX_RESTART_ATTEMPTS:
            logger.critical("signal-cli restart failed: max attempts exceeded", extra={
                "max_attempts": MAX_RESTART_ATTEMPTS,
                "action": "restart_failed"
            })
            return False

        logger.warning("Restarting signal-cli", extra={
            "attempt": _rpc_restart_count,
            "max_attempts": MAX_RESTART_ATTEMPTS
        })

        # Close old client if exists
        if _rpc:
            try:
                _rpc.close()
            except Exception as e:
                logger.warning("Error closing old signal-cli", extra={"error": str(e)})

        # Wait before restart
        time.sleep(RESTART_COOLDOWN_SECONDS)

        if _shutting_down.is_set():  # shutdown began during the cooldown: never start a new signal-cli
            logger.warning("Shutting down - signal-cli not restarted", extra={"action": "restart_skipped"})
            return False

        try:
            _rpc = _start_signal_cli()

            # Verify it's responding
            result = _rpc.call("listAccounts", {}, timeout=10.0)
            if "error" in result:
                logger.error("signal-cli restart failed health check", extra={"error": result["error"]})
                _rpc_healthy = False
                return False

            logger.info("signal-cli restarted successfully", extra={"action": "restart_success"})
            _rpc_healthy = True
            return True

        except Exception as e:
            logger.error("signal-cli restart failed", extra={"error": str(e)})
            _rpc_healthy = False
            return False


def _watchdog_loop():
    """
    Watchdog thread that monitors signal-cli health and Joi contact staleness.

    Periodically checks if signal-cli is alive and responding.
    Triggers restart if unhealthy; stops mesh (no restart) if Signal unlinked the device.
    Also clears the HMAC key after MESH_CONFIG_STALENESS_CHECKS consecutive cycles
    with no contact from Joi (mesh returns to bootstrap-waiting state).
    """
    global _rpc_last_health_check, _rpc_healthy, _joi_missed_checks

    logger.info("Watchdog started", extra={"interval_seconds": WATCHDOG_INTERVAL_SECONDS})

    while True:
        time.sleep(WATCHDOG_INTERVAL_SECONDS)

        if _shutting_down.is_set():  # no staleness flush and no signal-cli restart while stopping
            logger.info("Watchdog stopped: shutting down", extra={"action": "watchdog_stop"})
            return

        try:
            # --- Joi staleness check ---
            if _config_state.is_hmac_configured():
                if _last_joi_contact < time.time() - WATCHDOG_INTERVAL_SECONDS:
                    _joi_missed_checks += 1
                    logger.warning("No contact from Joi this cycle", extra={
                        "missed_checks": _joi_missed_checks,
                        "max_before_clear": MESH_CONFIG_STALENESS_CHECKS,
                        "action": "joi_contact_missed",
                    })
                    if _joi_missed_checks >= MESH_CONFIG_STALENESS_CHECKS:
                        logger.warning("Consecutive missed Joi contact checks reached limit — clearing HMAC key", extra={
                            "missed_checks": _joi_missed_checks,
                            "action": "config_stale",
                        })
                        _config_state.clear_hmac()
                        _flush_for_stale_joi()
                        _joi_missed_checks = 0
                else:
                    _joi_missed_checks = 0

            with _rpc_lock:
                if not _rpc:
                    continue

                # Check if process is alive
                if not _rpc.is_alive():
                    logger.error("Watchdog: signal-cli process died")
                    _rpc_healthy = False
                    if _shutting_down.is_set():  # shutdown began during this cycle
                        return
                    _restart_signal_cli()
                    continue

                # Do active health check (one listAccounts: it must still list our number)
                _rpc_last_health_check = time.time()
                health = _rpc.health_check(timeout=WATCHDOG_TIMEOUT_SECONDS, expected_account=_account)
                if health == "unlinked":
                    _stop_for_unlink("watchdog")  # a restart cannot re-link the device: stop instead
                    return
                if health != "ok":
                    logger.error("Watchdog: signal-cli not responding to health check")
                    _rpc_healthy = False
                    if _shutting_down.is_set():  # shutdown began during this cycle
                        return
                    _restart_signal_cli()
                    continue

                _rpc_healthy = True
                logger.debug("Watchdog: signal-cli healthy", extra={"pid": _rpc.get_pid()})

        except Exception as e:
            logger.error("Watchdog error", extra={"error": str(e)})


# --- Flask app for outbound API ---
flask_app = Flask("mesh-outbound")
flask_app.logger.setLevel(logging.WARNING)  # Quiet Flask logs
logging.getLogger("werkzeug").setLevel(logging.WARNING)  # Quiet werkzeug request logs


def _is_hmac_available() -> bool:
    """Check if HMAC authentication is available (dynamic check)."""
    # Key pushed by Joi via bootstrap or rotation
    if _config_state.is_hmac_configured():
        return True
    # Emergency fallback: env var (existing deployments during transition)
    return get_shared_secret() is not None


@flask_app.before_request
def verify_hmac_auth():
    """Verify HMAC authentication for incoming requests from Joi."""
    global _last_joi_contact
    # Update contact time on every inbound request — UFW guarantees only Joi reaches port 8444.
    # Must be before the early-return exemptions so /config/status polls count as heartbeats.
    _last_joi_contact = time.time()

    # Skip health and read-only status endpoints
    if request.path in ("/health", "/config/status"):
        return None

    # Reject oversized requests before reading body
    MAX_BODY = 10 * 1024 * 1024  # 10MB
    content_length = request.content_length
    if content_length and content_length > MAX_BODY:
        return jsonify({"status": "error", "error": "request_too_large"}), 413

    # Bootstrap exception: Joi pushes the key on first contact; no key means no auth yet.
    # UFW + Nebula restrict this port to Joi's IP, so unauthenticated bootstrap is safe.
    if not _is_hmac_available():
        if request.path == "/config/sync":
            logger.info("Bootstrap: allowing unauthenticated /config/sync (no key yet)", extra={
                "action": "hmac_bootstrap_allow"
            })
            return None
        # Fail-closed for all other paths
        logger.error("HMAC auth failed: no secret configured (fail-closed)", extra={
            "action": "auth_failed",
            "reason": "hmac_not_configured"
        })
        return jsonify({"status": "error", "error": {"code": "hmac_not_configured", "message": "HMAC authentication not configured"}}), 503

    # Extract headers
    nonce = request.headers.get("X-Nonce")
    timestamp_str = request.headers.get("X-Timestamp")
    signature = request.headers.get("X-HMAC-SHA256")

    # Check all required headers present
    if not all([nonce, timestamp_str, signature]):
        logger.warning("HMAC auth failed: missing headers", extra={
            "action": "auth_failed",
            "reason": "missing_headers"
        })
        return jsonify({"status": "error", "error": {"code": "hmac_missing_headers", "message": "Missing authentication headers"}}), 401

    # Parse timestamp
    try:
        timestamp = int(timestamp_str)
    except ValueError:
        logger.warning("HMAC auth failed: invalid timestamp format", extra={
            "action": "auth_failed",
            "reason": "invalid_timestamp"
        })
        return jsonify({"status": "error", "error": {"code": "hmac_invalid_timestamp", "message": "Invalid timestamp format"}}), 401

    # Verify timestamp freshness (cheap check first)
    ts_valid, ts_error = verify_timestamp(timestamp, _hmac_timestamp_tolerance)
    if not ts_valid:
        logger.warning("HMAC auth failed: timestamp", extra={
            "action": "auth_failed",
            "reason": ts_error
        })
        return jsonify({"status": "error", "error": {"code": ts_error, "message": "Request timestamp out of tolerance"}}), 401

    # Get raw body for HMAC verification
    body = request.get_data()

    # Verify HMAC signature BEFORE storing nonce (prevents unauthenticated nonce DoS)
    current_secret, old_secret = _config_state.get_hmac_secrets()

    # Use module-level secret if config state doesn't have one yet
    if current_secret is None:
        current_secret = _hmac_secret

    signature_valid = False
    if verify_hmac(nonce, timestamp, body, signature, current_secret):
        signature_valid = True
        logger.debug("HMAC auth passed (current key)", extra={"path": request.path})
    elif old_secret and verify_hmac(nonce, timestamp, body, signature, old_secret):
        signature_valid = True
        logger.info("HMAC auth passed (grace period key)", extra={"path": request.path})

    if not signature_valid:
        logger.warning("HMAC auth failed: invalid signature", extra={
            "action": "auth_failed",
            "reason": "invalid_signature"
        })
        return jsonify({"status": "error", "error": {"code": "hmac_invalid_signature", "message": "Invalid HMAC signature"}}), 401

    # Signature valid - now check and store nonce for replay protection
    nonce_valid, nonce_error = _nonce_store.check_and_store(nonce, source="joi")
    if not nonce_valid:
        logger.warning("HMAC auth failed: nonce replay", extra={
            "action": "auth_failed",
            "reason": nonce_error,
            "nonce": nonce[:8]
        })
        return jsonify({"status": "error", "error": {"code": nonce_error, "message": "Nonce already used"}}), 401

    return None


@flask_app.route("/hmac/ping", methods=["GET"])
def hmac_ping():
    """HMAC authentication probe. Auth is verified by the before_request hook.
    Used by Joi to confirm a specific HMAC key is accepted by mesh."""
    return jsonify({"status": "ok"})


@flask_app.route("/health", methods=["GET"])
def health():
    hmac_status = "enabled" if _is_hmac_available() else "disabled"
    signal_status = "healthy" if _rpc_healthy else "unhealthy"
    signal_pid = _rpc.get_pid() if _rpc else None

    # Overall status depends on signal-cli health
    overall_status = "ok" if _rpc_healthy else "degraded"

    return jsonify({
        "status": overall_status,
        "mode": "worker",
        "hmac": hmac_status,
        "signal_cli": {
            "status": signal_status,
            "pid": signal_pid,
            "restart_count": _rpc_restart_count,
        }
    })


@flask_app.route("/api/v1/delivery/status", methods=["GET"])
def delivery_status():
    """Query delivery status for a message by timestamp."""
    ts_str = request.args.get("timestamp")
    if not ts_str:
        return jsonify({"status": "error", "error": "missing_timestamp"}), 400

    try:
        ts = int(ts_str)
    except ValueError:
        return jsonify({"status": "error", "error": "invalid_timestamp"}), 400

    status = _delivery_tracker.get_status(ts)
    if status is None:
        return jsonify({"status": "ok", "data": None, "message": "not_tracked"})

    return jsonify({
        "status": "ok",
        "data": {
            "timestamp": ts,
            "delivered": status["delivered_at"] is not None,
            "read": status["read_at"] is not None,
            "delivered_at": status["delivered_at"],
            "read_at": status["read_at"],
            "sent_at": status["sent_at"],
        }
    })


@flask_app.route("/config/sync", methods=["POST"])
def config_sync():
    """
    Receive config push from Joi.

    Joi is authoritative for policy config. This endpoint accepts
    pushed config, persists it, and reloads MeshPolicy.

    HMAC authentication is required (verified by before_request middleware).
    """
    data = request.get_json()
    if not data:
        return jsonify({"status": "error", "error": "invalid_json"}), 400

    # Validate required fields
    if "identity" not in data:
        return jsonify({"status": "error", "error": "missing_identity"}), 400

    # Apply config and get hash (and optional challenge response for bootstrap confirmation)
    try:
        config_hash, challenge_response = _config_state.apply_config(data)
    except Exception as e:
        logger.error("Config sync failed", extra={"error": str(e)})
        return jsonify({"status": "error", "error": "apply_failed"}), 500

    logger.info("Config sync applied", extra={"config_hash": config_hash[:16]})
    _push_up_if_pending()

    response_data: Dict[str, Any] = {
        "config_hash": config_hash,
        "applied_at": int(time.time() * 1000),
    }
    if challenge_response is not None:
        response_data["challenge_response"] = challenge_response

    return jsonify({"status": "ok", "data": response_data})


@flask_app.route("/config/status", methods=["GET"])
def config_status():
    """Get current config sync status."""
    return jsonify({
        "status": "ok",
        "data": {
            "config_hash": _config_state.get_hash(),
            "hmac_configured": _config_state.is_hmac_configured(),
        }
    })


def _list_groups() -> List[Dict]:
    """Query signal-cli for all groups and their members."""
    global _rpc
    with _rpc_lock:
        if _rpc is None:
            logger.warning("Cannot list groups: RPC not ready")
            return []
        try:
            result = _rpc.call("listGroups", {}, timeout=30.0)
            if "error" in result:
                logger.warning("listGroups error", extra={"error": result["error"]})
                return []
            return result.get("result", [])
        except Exception as exc:
            logger.error("listGroups failed", extra={"error": str(exc)})
            return []


@flask_app.route("/groups/members", methods=["GET"])
def get_group_members():
    """Return all groups with their member lists.

    Returns both phone numbers and UUIDs for each member to handle
    ID format mismatches between signal-cli and message sender IDs.
    """
    groups = _list_groups()
    result = {}
    for g in groups:
        group_id = g.get("id")
        members = g.get("members", [])
        if group_id and members:
            # Extract ALL member identifiers (both number and uuid)
            # This ensures matching works regardless of ID format
            member_ids = set()  # Use set to deduplicate
            for m in members:
                if isinstance(m, dict):
                    # Add both number and uuid if available
                    number = m.get("number")
                    uuid_id = m.get("uuid")
                    if number:
                        member_ids.add(number)
                    if uuid_id:
                        member_ids.add(uuid_id)
                elif isinstance(m, str) and m:
                    member_ids.add(m)
            if member_ids:
                result[group_id] = list(member_ids)
    return jsonify({"status": "ok", "data": result})


# signal-cli JSON-RPC error codes that retrying cannot fix: user error, untrusted key,
# invalid request, method not found, invalid params. Every other code is retried.
_SEND_FAILED_RPC_CODES = frozenset({-1, -4, -32600, -32601, -32602})
# Per-recipient send results that retrying cannot fix
_SEND_FAILED_RESULT_TYPES = frozenset({"UNREGISTERED_FAILURE", "IDENTITY_FAILURE", "PROOF_REQUIRED_FAILURE"})


def _classify_send_exception(exc: Exception) -> Tuple[str, str]:
    """Classify an exception from _rpc.call("send") by whether the request reached signal-cli.

    Before the write nothing was sent, so a retry is safe ("transient"). After the write
    signal-cli may still deliver the message ("unknown"). Anything not recognised as
    before-the-write counts as after it. Only jsonrpc_stdio's fixed message head is
    inspected, never the stderr text it appends.
    """
    if isinstance(exc.__cause__ or exc.__context__, BrokenPipeError):
        return ("transient", "write_failed")  # stdin closed: the request never got through
    if isinstance(exc, ValueError):
        return ("transient", "write_failed")  # write to an already closed stdin
    if isinstance(exc, RuntimeError):
        head = str(exc).split(". stderr:", 1)[0]
        if head.endswith("(pre-send)"):
            return ("transient", "not_running")
        if head.startswith("Timeout waiting for JSON-RPC response"):
            return ("unknown", "timeout")
        if "stdout closed" in head:
            return ("unknown", "closed")
        if head.endswith("(wait)"):
            return ("unknown", "exited")
    return ("unknown", "unexpected")


def _account_present(result: Dict[str, Any], account: str) -> bool:
    """Parse a listAccounts answer: False only when it lists accounts and `account` is not among them.

    An answer that is not a list of accounts proves nothing and counts as present.
    """
    accounts = result.get("result")
    if not isinstance(accounts, list):
        return True
    return any(isinstance(a, dict) and a.get("number") == account for a in accounts)


def _account_missing_error(error: Any) -> bool:
    """signal-cli's error once Signal has unlinked this device: "Specified account does not exist"."""
    message = error.get("message") if isinstance(error, dict) else None
    return isinstance(message, str) and "account does not exist" in message.lower()


def _confirm_unlink(message_id: str) -> None:
    """A send said the account does not exist: one listAccounts decides whether Signal unlinked us.

    Called by the outbound worker after the send released _rpc_lock; the check takes the lock like
    any RPC. It never waits for the shutdown it may start, so the drain cannot deadlock with it.
    """
    try:
        with _rpc_lock:
            if _rpc is None or _shutting_down.is_set():
                return  # no new RPC while stopping; the next start checks the account again
            result = _rpc.call("listAccounts", {}, timeout=WATCHDOG_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - its text can carry signal-cli stderr: not logged
        reason = f"check_failed_{type(exc).__name__}"
    else:
        if "error" in result:
            reason = "check_error"
        elif _account_present(result, _account):
            reason = "still_listed"
        else:
            _stop_for_unlink("send")
            return
    logger.warning("Send said the account does not exist, not confirmed: mesh keeps running", extra={
        "message_id": message_id, "reason": reason, "action": "account_missing_unconfirmed",
    })


def _send_queued_item(item: Dict[str, Any]) -> Tuple[str, Optional[int], str]:
    """Send one queued outbound message via signal-cli (called only by the outbound worker).

    Returns ("sent", signal_timestamp, ""), ("transient", None, reason), ("failed", None, reason)
    or ("unknown", None, reason) when the request reached signal-cli but no answer came back.
    """
    message_id = item["message_id"]

    # Send via signal-cli
    with _rpc_lock:
        if _shutdown_reason == "signal_unlinked":  # no send can work any more: it stays unsent
            return ("transient", None, "signal_unlinked")
        if _config_state.is_kill_switch_active():
            logger.warning("Kill switch active - not sending queued message", extra={
                "message_id": message_id, "action": "message_blocked", "reason": "kill_switch",
            })
            return ("failed", None, "kill_switch_active")
        if _rpc is None:
            return ("transient", None, "rpc_not_ready")
        try:
            result = _rpc.call("send", item["payload"], timeout=30.0)
        except Exception as exc:
            state, category = _classify_send_exception(exc)
            # Exception text is not logged: it carries signal-cli stderr (may hold phone numbers)
            logger.error("Signal send failed", extra={
                "error_type": type(exc).__name__, "category": category, "state": state,
                "message_id": message_id, "action": "send_failed",
            })
            return (state, None, category)

    if "error" in result:
        error = result["error"]
        code = error.get("code") if isinstance(error, dict) else None
        if code == -32602 and _account_missing_error(error):
            # Signal may have unlinked this device: the message stays queued (never failed)
            logger.warning("Signal send: account does not exist, checking the account", extra={
                "code": code, "message_id": message_id, "action": "send_account_missing",
            })
            _confirm_unlink(message_id)  # _rpc_lock was released above
            return ("transient", None, "account_missing")
        state = "failed" if code in _SEND_FAILED_RPC_CODES else "transient"
        logger.warning("Signal send error", extra={
            "code": code, "state": state, "message_id": message_id, "action": "send_failed",
        })
        return (state, None, f"rpc_error_{code}")

    # Extract timestamp from result
    sent_at = None
    res = result.get("result")
    if isinstance(res, dict):
        sent_at = res.get("timestamp")
    elif isinstance(res, list) and res and isinstance(res[0], dict):
        sent_at = res[0].get("timestamp")

    # Per-recipient outcome: SUCCESS for anyone means Signal took it (never send it again)
    recipient_results = res.get("results") if isinstance(res, dict) else None
    if isinstance(recipient_results, list) and recipient_results:
        types = [r.get("type") if isinstance(r, dict) else None for r in recipient_results]
        if "SUCCESS" not in types:
            state = "failed" if all(t in _SEND_FAILED_RESULT_TYPES for t in types) else "transient"
            reason = ",".join(sorted({str(t).lower() for t in types}))
            logger.warning("Signal send accepted by no recipient", extra={
                "result_types": reason, "state": state, "message_id": message_id, "action": "send_failed",
            })
            return (state, None, reason)

    # Track for delivery confirmation
    recipient_id = item["recipient_id"]
    if sent_at:
        _delivery_tracker.register_sent(sent_at, recipient_id, message_id, is_group="groupId" in item["payload"])

    is_group = "groupId" in item["payload"]
    recipient_display = _redact_pii(recipient_id, "group") if is_group else _redact_pii(recipient_id, "phone")
    logger.info("Sent message", extra={
        "recipient": recipient_display,
        "timestamp": sent_at,
        "message_id": message_id,
        "action": "message_sent"
    })
    return ("sent", sent_at, "")


def _log_outbound_state(item: Dict[str, Any], state: str, extra: Dict[str, Any]) -> None:
    """Outbound state hook: log sent / stalled / failed."""
    logger.info("Outbound message state", extra={
        "message_id": item["message_id"], "state": state, **extra, "action": "outbound_state",
    })


@flask_app.route("/api/v1/message/outbound", methods=["POST"])
def send_outbound():
    """Accept an outbound message from Joi into the queue; the outbound worker sends it."""
    if _shutting_down.is_set():
        logger.warning("Shutting down - refusing outbound message", extra={
            "action": "message_blocked",
            "reason": "shutting_down"
        })
        return jsonify({"status": "error", "error": "shutting_down"}), 503

    # Check kill switch - block all message sending when active
    if _config_state.is_kill_switch_active():
        logger.warning("Kill switch active - blocking outbound message", extra={
            "action": "message_blocked",
            "reason": "kill_switch"
        })
        return jsonify({"status": "error", "error": "kill_switch_active"}), 503

    data = request.get_json()
    if not data:
        return jsonify({"status": "error", "error": "invalid_json"}), 400

    # Extract fields from request (per api-contracts.md)
    recipient = data.get("recipient", {})
    transport_id = recipient.get("transport_id")
    content = data.get("content", {})
    text = content.get("text")
    delivery = data.get("delivery", {})
    target = delivery.get("target", "direct")
    group_id = delivery.get("group_id")

    if not transport_id and target != "group":
        return jsonify({"status": "error", "error": "missing_recipient"}), 400
    if not text:
        return jsonify({"status": "error", "error": "missing_text"}), 400

    # Build signal-cli payload
    payload: Dict[str, Any] = {
        "account": _account,
        "message": text,
    }

    if target == "group":
        if not group_id:
            return jsonify({"status": "error", "error": "missing_group_id"}), 400
        payload["groupId"] = group_id
    else:
        payload["recipients"] = [transport_id]

    # Joi's id for this message (a retry after a lost answer reuses it); mesh makes one if absent
    message_id = data.get("message_id")
    if message_id is None:
        message_id = uuid.uuid4().hex
    elif not isinstance(message_id, str) or not 0 < len(message_id) <= MAX_OUTBOUND_MESSAGE_ID_LENGTH:
        return jsonify({"status": "error", "error": "invalid_message_id"}), 400

    recipient_id = group_id if target == "group" else transport_id
    recipient_display = _redact_pii(group_id, "group") if target == "group" else _redact_pii(transport_id, "phone")
    with _outbound_accept_lock:  # the shutdown flush starts only after this: nothing is queued behind it
        if _shutting_down.is_set():  # the signal landed after the check above
            return jsonify({"status": "error", "error": "shutting_down"}), 503
        queued = _outbound_queue.enqueue({
            "message_id": message_id,
            "conversation_id": recipient_id,
            "recipient_id": recipient_id,
            "payload": payload,
        })
    if queued:
        logger.info("Queued message", extra={
            "recipient": recipient_display,
            "message_id": message_id,
            "action": "message_queued"
        })
    else:
        logger.info("Duplicate outbound message ignored", extra={
            "message_id": message_id,
            "action": "message_duplicate"
        })
    return jsonify({"status": "queued", "data": {"message_id": message_id, "epoch": _outbound_epoch}}), 202


@flask_app.route("/api/v1/typing", methods=["POST"])
def send_typing_indicator():
    """Send a typing indicator to Signal. Best-effort, always returns 200."""
    global _rpc, _account

    data = request.get_json()
    if not data:
        return jsonify({"status": "ok"}), 200

    delivery = data.get("delivery", {})
    target = delivery.get("target", "direct")
    group_id = delivery.get("group_id")
    recipient = data.get("recipient", {})
    transport_id = recipient.get("transport_id")

    payload: Dict[str, Any] = {"account": _account}
    if target == "group":
        if not group_id:
            return jsonify({"status": "ok"}), 200
        payload["groupId"] = group_id
    else:
        if not transport_id:
            return jsonify({"status": "ok"}), 200
        payload["recipients"] = [transport_id]

    with _rpc_lock:
        if _rpc is None:
            return jsonify({"status": "ok"}), 200
        try:
            _rpc.call("sendTyping", payload, timeout=5.0)
        except Exception as exc:
            logger.debug("Typing indicator failed", extra={"error": str(exc)})

    return jsonify({"status": "ok"}), 200


# --- Helper functions ---

def _handle_receipt_message(raw: Dict[str, Any]) -> bool:
    """
    Handle receipt messages (delivery/read confirmations).
    Returns True if this was a receipt message, False otherwise.
    """
    envelope = _as_dict(raw.get("envelope"))
    if not envelope:
        return False

    receipt = _as_dict(envelope.get("receiptMessage"))
    if not receipt:
        return False

    # Signal-cli uses boolean fields: isDelivery, isRead, isViewed
    is_delivery = receipt.get("isDelivery", False)
    is_read = receipt.get("isRead", False)
    is_viewed = receipt.get("isViewed", False)  # For media messages

    timestamps = receipt.get("timestamps", [])

    logger.debug(
        "Receipt: isDelivery=%s isRead=%s isViewed=%s count=%s",
        is_delivery, is_read, is_viewed, len(timestamps) if isinstance(timestamps, list) else 1
    )

    if not timestamps:
        return True  # It's a receipt but no timestamps to process

    if not isinstance(timestamps, list):
        timestamps = [timestamps]

    # Convert to ints
    timestamps = [int(ts) for ts in timestamps if isinstance(ts, (int, float))][:MAX_RECEIPT_TIMESTAMPS]

    # Who sent the receipt: for a 1:1 message only its recipient counts (a group member's is always real)
    sender_ids = tuple(
        str(v) for v in (envelope.get("sourceNumber"), envelope.get("sourceUuid"), envelope.get("source")) if v
    )

    if is_delivery:
        delivered = _delivery_tracker.mark_delivered(timestamps, sender_ids)
        if delivered:
            logger.info("Processed delivery receipts", extra={"count": len(delivered), "action": "receipt_delivery"})
            for message_id in delivered:
                _push_status(message_id, "delivered", _delivery_tracker.recipient_of(message_id))
    if is_read or is_viewed:
        read = _delivery_tracker.mark_read(timestamps, sender_ids)
        if read:
            logger.info("Processed read receipts", extra={"count": len(read), "action": "receipt_read"})
            for message_id in read:
                _push_status(message_id, "read", _delivery_tracker.recipient_of(message_id))

    return True


def _as_dict(value: Any) -> Dict[str, Any]:
    """Return value if it is a dict, otherwise return an empty dict."""
    return value if isinstance(value, dict) else {}


def _as_list_of_dicts(value: Any) -> List[Dict[str, Any]]:
    """Return value filtered to dicts if it is a list, otherwise return an empty list."""
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    return []


def _extract_messages(notifications: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    for item in notifications:
        if item.get("method") != "receive":
            continue
        params = item.get("params")
        if isinstance(params, dict):
            result = params.get("result")
            if isinstance(result, list):
                messages.extend(_as_list_of_dicts(result))
            elif "envelope" in params:
                messages.append(params)
        elif isinstance(params, list):
            messages.extend(_as_list_of_dicts(params))
    return messages


def _extract_message_text(data_message: Dict[str, Any]) -> Optional[str]:
    text = data_message.get("message")
    if isinstance(text, str):
        stripped = text.strip()
        if stripped:
            return stripped
    return None


def _check_bot_mentioned(
    data_message: Dict[str, Any],
    bot_account: str,
    bot_uuid: str = "",
    bot_names: Optional[List[str]] = None,
) -> bool:
    """Check if the bot is mentioned in the message.

    Checks Signal mentions array for phone number or UUID match.
    Note: signal-cli 0.13.24 doesn't provide mentions array (issue #1940).
    """
    mentions = data_message.get("mentions")
    message_text = data_message.get("message", "") or ""

    # Debug logging when U+FFFC detected (native Signal mention)
    if "\ufffc" in message_text:
        logger.debug("U+FFFC detected (native mention), awaiting signal-cli fix #1940")

    # Method 1: Check mentions array (preferred, if signal-cli provides it)
    if isinstance(mentions, list):
        for mention in mentions:
            if isinstance(mention, dict):
                # Check phone number
                number = mention.get("number")
                if number and isinstance(number, str) and number == bot_account:
                    logger.debug("Bot mentioned via phone number in mentions array")
                    return True
                # Check UUID (Signal autocomplete uses UUID)
                uuid = mention.get("uuid")
                if uuid and bot_uuid and isinstance(uuid, str) and uuid == bot_uuid:
                    logger.debug("Bot mentioned via UUID in mentions array")
                    return True

    # Method 2: Fallback disabled - too many false positives in business context.
    # signal-cli 0.13.24 doesn't provide mentions array, so we can't know WHO was mentioned.
    # Bug reported: https://github.com/AsamK/signal-cli/issues/1940
    # Users should use text-based addressing (type bot name) instead of Signal autocomplete.
    # TODO: Re-enable when signal-cli provides mentions array
    # if message_text.startswith("\ufffc"):
    #     logger.debug("Bot mentioned via fallback (U+FFFC at start of message)")
    #     return True

    return False


def _process_attachments(
    data_message: Dict[str, Any],
    sender_id: str,
    conversation_type: str,
    conversation_id: str,
) -> None:
    """
    Process document attachments from a Signal message.

    Validates type/size, reads content, forwards to Joi for ingestion,
    then deletes the attachment file.
    """
    attachments = data_message.get("attachments")
    if not isinstance(attachments, list) or not attachments:
        return

    for attachment in attachments:
        if not isinstance(attachment, dict):
            continue

        filename = attachment.get("filename", "")
        file_size = attachment.get("size", 0)
        attachment_id = attachment.get("id")

        # Check if filename has allowed extension
        # Extension-based filtering is more reliable than MIME type from Signal
        if not filename:
            logger.debug("Skipping attachment without filename")
            continue

        ext = os.path.splitext(filename)[1].lower()
        if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
            logger.debug("Skipping attachment with unsupported extension", extra={"extension": ext})
            continue

        # Check file size
        if file_size > MAX_DOCUMENT_SIZE_BYTES:
            logger.warning(
                "Attachment too large: %d bytes (max %d)",
                file_size, MAX_DOCUMENT_SIZE_BYTES
            )
            continue

        # Find the attachment file
        if not attachment_id:
            logger.warning("Attachment missing ID, cannot locate file")
            continue

        attachment_path = (SIGNAL_ATTACHMENTS_DIR / attachment_id).resolve()
        if not str(attachment_path).startswith(str(SIGNAL_ATTACHMENTS_DIR.resolve())):
            logger.warning("Path traversal blocked", extra={"attachment_id": str(attachment_id), "action": "path_traversal_blocked"})
            continue
        if not attachment_path.exists():
            logger.warning("Attachment file not found", extra={"path": str(attachment_path)})
            continue

        # Read file content
        try:
            with open(attachment_path, "rb") as f:
                content = f.read()
        except Exception as e:
            logger.error("Failed to read attachment", extra={"path": str(attachment_path), "error": str(e)})
            continue

        # Validate content is valid UTF-8 text (security: extension alone isn't enough)
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            logger.warning(
                "Attachment rejected: not valid UTF-8 text (filename=%s)",
                filename
            )
            # Delete the invalid file
            try:
                attachment_path.unlink()
            except Exception:
                pass
            continue

        # Determine scope (same logic as fact_key)
        scope = conversation_id  # group_id for groups, sender phone for DMs

        logger.info("Processing document", extra={
            "doc_filename": filename,
            "size_bytes": len(content),
            "scope": _redact_pii(scope, "group" if conversation_type == "group" else "phone"),
            "action": "document_process"
        })

        # Forward to Joi for ingestion
        content_type = EXTENSION_TO_MIME.get(ext, "text/plain")
        try:
            success = forward_document_to_joi(
                filename=filename,
                content=content,
                content_type=content_type,
                scope=scope,
                sender_id=sender_id,
            )
            if not success:
                logger.warning("Document forward to Joi returned failure", extra={"doc_filename": filename})
                continue
            logger.info("Document forwarded to Joi", extra={"doc_filename": filename, "action": "document_forward"})
        except Exception as e:
            logger.error("Failed to forward document to Joi", extra={"error": str(e)})
            attachment_path.unlink(missing_ok=True)
            continue

        # Delete attachment after successful forward
        try:
            attachment_path.unlink()
            logger.debug("Deleted attachment file", extra={"path": str(attachment_path)})
        except Exception as e:
            logger.warning("Failed to delete attachment", extra={"path": str(attachment_path), "error": str(e)})


def _normalize_signal_message(raw: Dict[str, Any], bot_account: str = "", bot_uuid: str = "") -> Optional[Dict[str, Any]]:
    # Check for exceptions (e.g., UntrustedIdentityException) - log at INFO level
    exception = raw.get("exception")
    if isinstance(exception, dict):
        exc_type = exception.get("type", "Unknown")
        exc_msg = exception.get("message", "")
        if exc_type == "UntrustedIdentityException":
            logger.warning("UNTRUSTED IDENTITY - run: signal-cli trust <uuid>", extra={
                "exception_type": exc_type,
                "exc_message": exc_msg,
                "action": "untrusted_identity"
            })
        else:
            logger.warning("Signal exception", extra={"exception_type": exc_type, "exc_message": exc_msg})
        return None

    envelope = _as_dict(raw.get("envelope"))
    if not envelope:
        return None

    # Debug: log envelope source fields (useful for UUID vs phone troubleshooting)
    logger.debug("Envelope source fields", extra={
        "source": envelope.get("source"),
        "source_number": envelope.get("sourceNumber"),
        "source_uuid": envelope.get("sourceUuid")
    })

    data_message = _as_dict(envelope.get("dataMessage"))

    # Debug: log what type of envelope this is (helps diagnose skipped events)
    if not data_message:
        envelope_types = [k for k in envelope.keys() if k.endswith("Message") or k == "typingMessage"]
        if envelope_types:
            logger.debug("Envelope has no dataMessage, found: %s", envelope_types)
        else:
            # No message type at all - dump full raw for investigation
            logger.debug("Empty envelope (no message type), raw: %s", raw)

    reaction = _as_dict(data_message.get("reaction"))
    message_text = _extract_message_text(data_message)
    bot_mentioned = _check_bot_mentioned(data_message, bot_account, bot_uuid) if bot_account else False

    content_type = "text"
    content_reaction: Optional[str] = None
    if reaction:
        content_type = "reaction"
        emoji = reaction.get("emoji")
        if isinstance(emoji, str):
            content_reaction = emoji
    elif message_text is None:
        # Check if there are attachments - pass through for document processing
        attachments = data_message.get("attachments")
        if isinstance(attachments, list) and attachments:
            content_type = "attachment"
            message_text = ""  # Empty text, but we'll process attachments
        else:
            # Log why we're skipping (dataMessage exists but no text/attachments)
            if data_message:
                logger.debug("dataMessage has no text/attachments, keys: %s", list(data_message.keys()))
            return None

    # Prefer phone number over UUID for sender identification
    # signal-cli may use "source" (phone), "sourceNumber" (phone), or "sourceUuid" (UUID)
    source = envelope.get("sourceNumber") or envelope.get("source")
    if not isinstance(source, str) or not source:
        # Fallback to UUID if no phone number
        source = envelope.get("sourceUuid") or "unknown"

    timestamp = envelope.get("timestamp")
    if not isinstance(timestamp, int):
        timestamp = int(time.time() * 1000)

    message_id = envelope.get("serverGuid")
    if not isinstance(message_id, str) or not message_id:
        message_id = str(uuid.uuid4())

    group_info = _as_dict(data_message.get("groupInfo"))
    group_id = group_info.get("groupId")
    if isinstance(group_id, str) and group_id:
        conversation_type = "group"
        conversation_id = group_id
    else:
        conversation_type = "direct"
        conversation_id = source

    quote_data = _as_dict(data_message.get("quote"))
    quote: Optional[Dict[str, Any]] = None
    quote_id = quote_data.get("id")
    if isinstance(quote_id, int):
        quote = {"message_id": str(quote_id), "text": None}

    return {
        "transport": "signal",
        "message_id": message_id,
        "sender": {
            "id": source,  # Use actual transport_id, not hardcoded "owner"
            "transport_id": source,
            "display_name": envelope.get("sourceName"),
        },
        "conversation": {
            "type": conversation_type,
            "id": conversation_id,
        },
        "priority": "normal",
        "content": {
            "type": content_type,
            "text": message_text,
            "voice_transcription": None,
            "voice_transcription_failed": False,
            "voice_failure_reason": None,
            "voice_duration_ms": None,
            "caption": None,
            "media_url": None,
            "reaction": content_reaction,
            "transport_native": raw,
        },
        "metadata": {
            "mesh_received_at": int(time.time() * 1000),
            "original_format": content_type,
        },
        "timestamp": timestamp,
        "quote": quote,
        "bot_mentioned": bot_mentioned,
    }


_rate_limit_notice_sent: Dict[str, float] = {}  # sender -> timestamp
_rate_limit_notice_cooldown = 60.0  # Only send notice once per minute per sender


def _send_rate_limit_notice(payload: Dict[str, Any]) -> None:
    """Send a rate limit notice back to the user (max once per minute)."""
    global _rpc, _account

    sender = payload.get("sender", {}).get("transport_id")
    conversation = payload.get("conversation", {})
    convo_type = conversation.get("type")
    convo_id = conversation.get("id")

    if not sender:
        return

    if _shutting_down.is_set():  # no new RPC while stopping: it could push signal-cli's close past the stop timeout
        logger.debug("Skipping rate limit notice (shutting down)", extra={"action": "rate_limit_notice_skipped"})
        return

    # Check cooldown - don't spam rate limit notices
    now = time.time()

    # Prune stale entries
    cutoff = now - _rate_limit_notice_cooldown * 2
    stale_keys = [k for k, v in _rate_limit_notice_sent.items() if v <= cutoff]
    for k in stale_keys:
        del _rate_limit_notice_sent[k]

    last_sent = _rate_limit_notice_sent.get(sender, 0)
    if now - last_sent < _rate_limit_notice_cooldown:
        logger.debug("Skipping rate limit notice (cooldown)", extra={"sender": _redact_pii(sender, "phone")})
        return
    _rate_limit_notice_sent[sender] = now

    notice_text = "You're sending messages too quickly. Please slow down a bit."

    send_payload: Dict[str, Any] = {
        "account": _account,
        "message": notice_text,
    }

    if convo_type == "group" and convo_id:
        send_payload["groupId"] = convo_id
    else:
        send_payload["recipients"] = [sender]

    with _rpc_lock:
        if _rpc is None:
            logger.warning("Cannot send rate limit notice: RPC not ready")
            return
        if _shutting_down.is_set():  # shutdown began while waiting for the lock
            logger.debug("Skipping rate limit notice (shutting down)", extra={"action": "rate_limit_notice_skipped"})
            return
        try:
            _rpc.call("send", send_payload, timeout=10.0)
            logger.info("Sent rate limit notice", extra={"sender": _redact_pii(sender, "phone"), "action": "rate_limit_notice"})
        except Exception as exc:
            logger.error("Failed to send rate limit notice", extra={"error": str(exc)})


def run_http_server(port: int, host: str = "0.0.0.0"):
    """Run Flask server in a thread using waitress (production WSGI server)."""
    from waitress import serve
    logger.info("HTTP server (waitress) listening", extra={"host": host, "port": port, "action": "http_start"})
    # waitress is production-ready: thread pool, proper HTTP parsing, no dev warnings
    # threads=4 handles concurrent requests (e.g., multiple outbound sends)
    serve(flask_app, host=host, port=port, threads=4, _quiet=True)


def main() -> None:
    global _rpc, _account, _account_uuid, _signal_cli_bin, _signal_cli_config_dir, _status_notifier

    settings = load_settings()
    _account = os.getenv("SIGNAL_ACCOUNT", "")
    if not _account:
        raise SystemExit("SIGNAL_ACCOUNT not set")
    _account_uuid = os.getenv("SIGNAL_BOT_UUID", "")  # Optional, will try to fetch if not set

    http_port = int(os.getenv("MESH_WORKER_HTTP_PORT", "8444"))
    notification_wait_seconds = float(os.getenv("MESH_SIGNAL_POLL_SECONDS", "5"))

    # Store signal-cli config for restart capability
    _signal_cli_bin = os.getenv("SIGNAL_CLI_BIN", "/usr/local/bin/signal-cli")
    _signal_cli_config_dir = os.getenv("SIGNAL_CLI_CONFIG_DIR", "/var/lib/signal-cli")
    if not Path(_signal_cli_bin).exists():
        raise SystemExit(f"SIGNAL_CLI_BIN not found: {_signal_cli_bin}")
    if not Path(_signal_cli_config_dir).exists():
        raise SystemExit(f"SIGNAL_CLI_CONFIG_DIR not found: {_signal_cli_config_dir}")

    # Mesh is stateless - always start with empty policy, wait for Joi push
    policy = MeshPolicy()

    # Set up config state for Joi-pushed config (memory-only)
    _config_state.set_mesh_policy(policy)
    set_config_state(_config_state)  # Share with forwarder to avoid module import issues
    set_routing_state(_routing_state)  # Share routing state for multi-backend forwarding

    # Graceful stop from here on: with KillMode=mixed only this process gets systemd's SIGTERM,
    # and signal-cli must be closed by us (main thread only: signal.signal requires it)
    signal.signal(signal.SIGTERM, _begin_shutdown)
    signal.signal(signal.SIGINT, _begin_shutdown)

    # Start signal-cli subprocess
    _rpc = _start_signal_cli()

    # From here a startup failure (SystemExit included) must not leave signal-cli to systemd:
    # with KillMode=mixed whatever is left when this process exits gets SIGKILL at once
    try:
        # Startup health check - verify signal-cli is responding
        logger.info("Testing signal-cli connection...")
        # signal-cli's error and exception texts are never logged: they can carry phone numbers
        try:
            result = _rpc.call("listAccounts", {}, timeout=10.0)
            if "error" in result:
                err = result["error"]
                code = err.get("code") if isinstance(err, dict) else None
                raise SystemExit(f"signal-cli health check failed: code {code}")
            accounts = result.get("result")
            logger.info("signal-cli OK", extra={
                "accounts_registered": len(accounts) if isinstance(accounts, list) else 0, "action": "health_check"})
            if not _account_present(result, _account):  # Signal unlinked this device
                _stop_for_unlink("startup")
                raise SystemExit(UNLINKED_EXIT_CODE)
        except Exception as e:
            if "SystemExit" in type(e).__name__:
                raise
            raise SystemExit(f"signal-cli not responding: {type(e).__name__}")

        # Test Signal server connectivity
        logger.info("Testing Signal server connection...")
        try:
            result = _rpc.call("sendSyncRequest", {"account": _account}, timeout=30.0)
            if "error" in result:
                err = result["error"]
                if _account_missing_error(err):  # Signal unlinked this device
                    _stop_for_unlink("startup")
                    raise SystemExit(UNLINKED_EXIT_CODE)
                # Some errors are warnings, not fatal
                if "not a primary device" in str(err).lower():
                    logger.info("Signal server OK (linked device)", extra={"action": "server_check"})
                else:
                    logger.warning("Signal server test returned error", extra={
                        "code": err.get("code") if isinstance(err, dict) else None, "action": "server_check"})
            else:
                logger.info("Signal server OK (sync request successful)", extra={"action": "server_check"})
        except Exception as e:
            logger.warning("Signal server test failed (continuing anyway)", extra={
                "error_type": type(e).__name__, "action": "server_check"})

        log_level = os.getenv("LOG_LEVEL", "INFO")
        logger.info("Signal worker started", extra={"log_level": log_level, "action": "startup"})
        logger.info("Waiting for config push from Joi (denying all messages)")
        if _is_hmac_available():
            logger.info("HMAC authentication enabled")
        else:
            logger.warning("HMAC authentication DISABLED - set MESH_HMAC_SECRET")

        # Start the status notifier (state pushes to Joi); "up" is pushed by config_sync()
        _status_notifier = StatusNotifier(post_fn=post_to_joi, joi_alive=_joi_alive)
        _status_notifier.start()

        # Start the outbound sender (one send at a time; waits while signal-cli is down)
        _outbound_queue.start(
            send_fn=_send_queued_item,
            notify_fn=_notify_outbound_state,
            is_ready=lambda: _rpc_healthy and _rpc is not None,
        )

        # Start HTTP server in background thread
        http_thread = threading.Thread(target=run_http_server, args=(http_port, settings.bind_host), daemon=True)
        http_thread.start()

        # Start watchdog thread to monitor signal-cli health
        watchdog_thread = threading.Thread(target=_watchdog_loop, daemon=True)
        watchdog_thread.start()
    except BaseException:
        if _rpc is not None:
            logger.error("Startup failed, stopping signal-cli", extra={
                "timeout_seconds": SIGNAL_CLI_STOP_SECONDS, "action": "signal_cli_stop"})
            _rpc.close(timeout=SIGNAL_CLI_STOP_SECONDS)
        raise

    # Short polls so the loop sees _exit_now quickly; notifications are still returned as they arrive
    poll_seconds = min(notification_wait_seconds, EXIT_CHECK_SECONDS)
    try:
        while not _exit_now.is_set():  # keeps receiving and forwarding during a shutdown flush
            try:
                # Check if RPC is healthy before polling
                if not _rpc_healthy or _rpc is None:
                    logger.warning("RPC unhealthy, waiting for watchdog to restart...")
                    _exit_now.wait(5)
                    continue

                notification = _rpc.pop_notification(timeout=poll_seconds)
                if notification is None:
                    continue

                messages = _extract_messages([notification])

                if messages:
                    logger.debug("Received raw messages from Signal", extra={"count": len(messages)})
                for msg in messages:
                    # Check for delivery/read receipts first
                    if _handle_receipt_message(msg):
                        continue  # Receipt handled, no further processing needed

                    # Forward typing indicators to Joi for Wind suppression (best-effort)
                    envelope = msg.get("envelope", {})
                    typing_msg = envelope.get("typingMessage")
                    if isinstance(typing_msg, dict) and typing_msg.get("action") == "STARTED":
                        sender = envelope.get("sourceNumber") or envelope.get("source") or ""
                        if sender:
                            group_id = typing_msg.get("groupId")
                            convo_id = group_id if group_id else sender
                            _typing_pool.submit(forward_typing, sender=sender, conversation_id=convo_id)
                        continue

                    payload = _normalize_signal_message(msg, bot_account=_account, bot_uuid=_account_uuid)
                    if payload is None:
                        logger.debug("Skipping unsupported Signal event")
                        continue

                    # Dedupe check - drop if we've seen this message_id before
                    message_id = payload.get("message_id")
                    if not _dedupe_cache.check_and_add(message_id):
                        logger.info("Dropping duplicate message", extra={"message_id": message_id, "action": "dedupe_drop"})
                        continue

                    decision = policy.evaluate_inbound(payload)
                    if not decision.allowed:
                        sender = payload.get("sender", {}).get("transport_id", "unknown")
                        if decision.reason == "unknown_sender":
                            # Don't redact unknown senders - admin needs full ID to add them
                            logger.info("Dropping unknown sender", extra={"sender": sender, "action": "drop"})
                        elif decision.reason.startswith("rate_limited"):
                            sender_display = _redact_pii(sender, "phone")
                            logger.warning("Rate limited sender", extra={
                                "sender": sender_display,
                                "reason": decision.reason,
                                "action": "rate_limit"
                            })
                            _send_rate_limit_notice(payload)
                        else:
                            sender_display = _redact_pii(sender, "phone")
                            logger.warning("Dropping sender", extra={
                                "sender": sender_display,
                                "reason": decision.reason,
                                "action": "drop"
                            })
                        continue

                    # Add store_only flag to payload for Joi
                    if decision.store_only:
                        payload["store_only"] = True
                        # Show full sender for store_only - admin needs ID to add them to participants
                        sender = payload.get("sender", {}).get("transport_id", "unknown")
                        logger.info("Forwarding to Joi (store_only)", extra={
                            "message_id": payload.get("message_id"),
                            "sender": sender,
                            "action": "forward"
                        })
                    else:
                        logger.info("Forwarding to Joi", extra={
                            "message_id": payload.get("message_id"),
                            "action": "forward"
                        })

                    # Add is_owner flag for priority handling
                    # Owner = first entry in allowed_senders list
                    sender_id = payload.get("sender", {}).get("transport_id", "")
                    payload["is_owner"] = policy.is_owner(sender_id)

                    # Add group_names for @mention detection
                    convo = payload.get("conversation", {})
                    if convo.get("type") == "group":
                        group_id = convo.get("id")
                        # Start with bot_name, add per-group names on top
                        names = []
                        bot_name = policy.get_bot_name()
                        if bot_name:
                            names.append(bot_name)
                        group_names = policy.get_group_names(group_id)
                        if group_names:
                            names.extend(n for n in group_names if n not in names)
                        if names:
                            payload["group_names"] = names
                            logger.debug("Group names for addressing", extra={"names": names})

                            # Re-check bot_mentioned (in case signal-cli provides mentions array)
                            if not payload.get("bot_mentioned"):
                                raw_native = payload.get("content", {}).get("transport_native", {})
                                envelope = _as_dict(raw_native.get("envelope"))
                                data_message = _as_dict(envelope.get("dataMessage")) if envelope else {}
                                if data_message and _check_bot_mentioned(data_message, _account, _account_uuid, names):
                                    payload["bot_mentioned"] = True
                                    logger.debug("Bot mention detected via mentions array", extra={"action": "mention_detect"})
                        else:
                            logger.debug("No group names found", extra={
                                "bot_name": bot_name,
                                "group_id": group_id[:8] if group_id else None
                            })

                    # Check kill switch before forwarding
                    if _config_state.is_kill_switch_active():
                        logger.warning("Kill switch active - dropping message (not forwarding to Joi)")
                        continue

                    # Process document attachments (only for allowed senders, not store_only)
                    content_type = payload.get("content", {}).get("type", "")
                    if not decision.store_only:
                        raw_native = payload.get("content", {}).get("transport_native", {})
                        envelope = _as_dict(raw_native.get("envelope"))
                        data_message = _as_dict(envelope.get("dataMessage")) if envelope else {}
                        if data_message:
                            threading.Thread(
                                target=_process_attachments,
                                kwargs=dict(
                                    data_message=data_message,
                                    sender_id=payload.get("sender", {}).get("transport_id", ""),
                                    conversation_type=convo.get("type", "direct"),
                                    conversation_id=convo.get("id", ""),
                                ),
                                daemon=True,
                            ).start()

                    # Skip Joi forwarding for attachment-only messages (nothing to respond to)
                    if content_type == "attachment":
                        logger.info("Attachment-only message processed, skipping Joi forward")
                        continue

                    payload.get("content", {}).pop("transport_native", None)
                    forward_to_joi(payload)
            except Exception as exc:  # noqa: BLE001
                logger.error("signal_worker error", extra={"error": str(exc)})
                time.sleep(1)
    finally:
        # Crash path (no shutdown thread ran): refuse new outbound and start no new send while
        # closing. Taking the lock also makes any later signal a no-op.
        if _shutdown_started.acquire(blocking=False):
            _shutting_down.set()
            _outbound_queue.stop()
        elif _exit_now.is_set():  # graceful path: the forward workers are daemon threads, their backlog dies with us
            abandoned = pending_inbound_count()
            if abandoned > 0:
                logger.error("Inbound messages not yet handed to Joi are lost at exit", extra={
                    "inbound_abandoned": abandoned, "action": "inbound_abandoned_at_exit"})
        logger.info("Stopping signal-cli", extra={"timeout_seconds": SIGNAL_CLI_STOP_SECONDS, "action": "signal_cli_stop"})
        _rpc.close(timeout=SIGNAL_CLI_STOP_SECONDS)
        logger.info("signal-cli stopped", extra={"action": "signal_cli_stopped"})
    if _exit_code:  # UNLINKED_EXIT_CODE after an unlink: systemd does not restart mesh
        raise SystemExit(_exit_code)


if __name__ == "__main__":
    main()
