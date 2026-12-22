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
    set_config_state, set_forward_hooks, set_routing_state,
)
from hmac_auth import (
    InMemoryNonceStore,
    get_shared_secret,
    verify_hmac,
    verify_timestamp,
    DEFAULT_TIMESTAMP_TOLERANCE_MS,
)
from jsonrpc_stdio import RECEIVED_AT_KEY, JsonRpcStdioClient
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


def _inbound_dedupe_key(raw: Dict[str, Any]) -> Optional[str]:
    """Stable key for a data message: signal-cli never sends serverGuid, and it re-emits cached
    envelopes on start. Sender identity + envelope timestamp (+ group id), tagged "data" so a
    receipt or typing envelope can never collide with it. None = cannot tell, so do not dedupe."""
    envelope = _as_dict(raw.get("envelope"))
    timestamp = envelope.get("timestamp")
    sender = envelope.get("sourceUuid") or envelope.get("sourceNumber") or envelope.get("source")
    if not isinstance(timestamp, int) or isinstance(timestamp, bool) or not isinstance(sender, str) or not sender:
        return None
    data_message = _as_dict(envelope.get("dataMessage"))
    if not data_message:  # receipts, typing, sync: not a data message, never deduped
        return None
    group_id = _as_dict(data_message.get("groupInfo")).get("groupId")
    return f"data|{sender}|{timestamp}|{group_id if isinstance(group_id, str) else ''}"

# Signal-cli config for restart capability
_signal_cli_bin: str = ""
_signal_cli_config_dir: str = ""
_rpc_restart_count: int = 0
_rpc_last_health_check: float = 0.0
_rpc_healthy: bool = True

# Watchdog settings
WATCHDOG_INTERVAL_SECONDS = 60  # Check health every 60 seconds
WATCHDOG_TIMEOUT_SECONDS = 10  # Health check timeout
MAX_RESTART_ATTEMPTS = 5  # watchdog restarts per mesh process; the next failure stops mesh (exit 1)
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
# Mesh's own clock when it read an envelope from signal-cli against Signal's time of delivering it to
# this device: this many in a row further off than MESH_CLOCK_SKEW_LIMIT_MS stop mesh for good (exit
# 78, like the unlink). Mesh runs in a controlled environment: a wrong clock is a fault, never
# something to work around.
MESH_CLOCK_SKEW_LIMIT_MS = 5 * 60 * 1000
MESH_CLOCK_SKEW_STRIKES = 2
CLOCK_SKEW_EXIT_CODE = UNLINKED_EXIT_CODE
CLOCK_SKEW_FLUSH_SECONDS = 1  # after a send in progress has finished, the sender records it in this time
_clock_strikes = 0  # envelopes off in a row (under _cli_lock)
# Mesh-clock checks start here (mesh clock, ms): BACKLOG_SETTLE_SECONDS after the current signal-cli
# process was ready, set on EVERY start (bring-up and watchdog restart), when the strikes go back to
# 0 too. None while a start is under way. Separate from _cli_started_at_ms (the bring-up's backlog
# rule). An envelope is judged by when it was read, not when the receive loop gets to it.
_clock_check_from_ms: Optional[int] = None
# Sent with the shutting_down push: "stop" (SIGTERM/SIGINT), "signal_unlinked", "clock_skew", or
# "signal_cli_failed" (signal-cli did not start after Joi's push, or the watchdog's restarts are
# used up; Joi treats it as a stop)
_shutdown_reason = "stop"
_exit_code = 0  # main() exits with this once the shutdown is done (78 after an unlink or a wrong clock, 1 after a failed start or restart)
# No send can work, or may be made, after these: queued messages stay unsent and are reported at once
_NO_SEND_REASONS = ("signal_unlinked", "clock_skew")
_outbound_accept_lock = threading.Lock()  # the outbound route queues under it; the flush waits for it
MAX_OUTBOUND_MESSAGE_ID_LENGTH = 128
MAX_RECEIPT_TIMESTAMPS = 100  # timestamps handled per receipt; the rest are ignored
STATUS_PATH = "/api/v1/message/status"
LIFECYCLE_PATH = "/api/v1/mesh/lifecycle"
_status_notifier: Optional[StatusNotifier] = None  # created in main(); pushes states to Joi
# True until "up" is pushed for this queue lifetime (startup or after a staleness flush): the
# signal-cli bring-up that follows Joi's config push pushes it. Set by the watchdog's flush.
_up_pending = True
_up_pending_lock = threading.Lock()

# signal-cli runs only while Joi is alive: not at mesh start; Joi's first successful config push
# starts it (one bring-up in the background), the staleness flush stops it again (pause). All
# starting and stopping happens in one worker thread at a time, never in a request handler.
BACKLOG_SETTLE_SECONDS = 4  # the backlog burst after signal-cli is ready: "up" waits this long, and
#                             without a server timestamp an envelope in this time counts as backlog
CLI_WAIT_SECONDS = 0.25  # while signal-cli is not running the receive loop looks for it this often
_cli_lock = threading.Lock()  # guards the _cli_* state, the backlog rule, missed and the counts
_cli_state = "stopped"  # stopped (not started yet, or paused while Joi is away) | starting | running | stopping
_cli_worker: Optional[threading.Thread] = None  # the thread starting or stopping signal-cli, if any
_cli_want: Optional[Tuple[Any, Any]] = None  # (outage_ms, backlog_drop_after_ms) of the push that wants signal-cli running; None: paused
_cli_pauses = 0  # staleness pauses so far: a bring-up that sees this change ends itself
_joi_quiet_since_ms: Optional[int] = None  # Joi's last contact before the latest staleness pause, for "up"
# The backlog rule of the current signal-cli run, set before signal-cli is published
_backlog_drop = False  # Joi's outage reached its threshold: drop everything that waited on Signal's server
_cli_started_at_ms = 0  # when this run became ready (mesh clock, ms)
_missed: Dict[str, int] = {}  # dropped messages per conversation, until "up" carries them
_missed_reported = False  # "up" has taken _missed: a later drop is only logged
_backlog_counts: Dict[str, int] = {}  # dropped envelopes by kind: message, receipt, typing, other
# Inbound messages the forwarder gave up on, per conversation (counts only, in memory: a mesh
# restart loses them), until Joi's next successful contact pushes them as lifecycle "missed", or
# the pending "up" carries them. The staleness flush puts back the counts of a "missed" or "up"
# Joi never got. Also guarded by _cli_lock.
FORWARD_MISSED_MAX_CONVERSATIONS = 1000  # more are not added (logged once per report)
_forward_missed: Dict[str, int] = {}
_forward_missed_full = False  # the bound was hit (and logged) since the last report


def _now_ms() -> int:
    """Mesh's wall clock in ms (Signal's server timestamps are compared with it)."""
    return int(time.time() * 1000)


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
    """Joi went stale: drop the queued messages and pause signal-cli (senders' phones then show
    "not delivered"); Joi's next config push starts it again, then "up" follows.

    Status pushes (sent/delivered/read/failed) are kept, in order: they are signed at each attempt,
    so they reach Joi once her config push brings the key back, ahead of the new "up". Without
    them Joi would resend messages that already went out. Only
    lifecycle pushes are dropped: a pending "up" carries the old epoch and would make Joi resend
    what mesh accepts in the new one. The counts of a pending "missed" or "up" (its missed: the
    backlog's and the dropped forwards merged into it) go back to the dropped forwards, so the new
    "up" carries them. The notifier's bounds (1000 pushes, 15 min each) still hold.
    """
    global _outbound_epoch, _up_pending, _joi_quiet_since_ms, _cli_want, _cli_pauses
    with _cli_lock:
        # The pause first, in one step with the values "up" carries: a bring-up about to push "up"
        # sees the pause under this lock and pushes nothing (its run's missed would be stale)
        _cli_want = None
        _cli_pauses += 1
        _joi_quiet_since_ms = int(_last_joi_contact * 1000) if _last_joi_contact > 0 else None
        _outbound_epoch = uuid.uuid4().hex
        with _up_pending_lock:
            _up_pending = True
        # In the same step, so the next bring-up's "up" (new epoch) can never be among them
        taken = _status_notifier.take(LIFECYCLE_PATH) if _status_notifier is not None else []
        for payload in taken:  # Joi never got these: their lost messages are still to report
            if payload.get("event") in ("missed", "up"):
                _add_forward_missed_locked(payload.get("missed") or {})
        dropped_pushes = len(taken)
        _wake_cli_worker_locked()  # signal-cli stops gracefully in the worker
    dropped_messages = _outbound_queue.clear()
    logger.warning("Joi stale: flushed outbound queue and lifecycle pushes, pausing signal-cli", extra={
        "dropped_pushes": dropped_pushes,
        "dropped_messages": len(dropped_messages),
        "action": "stale_flush",
    })


def _push_up_if_pending(joi_quiet_since: Optional[int], missed: Dict[str, int]) -> bool:
    """signal-cli is up for Joi: tell Joi mesh's queue started empty (once per lifetime), when Joi
    went quiet (None unless this start follows a staleness pause) and the dropped messages per
    conversation. Returns True when pushed."""
    global _up_pending
    with _up_pending_lock:
        if not _up_pending:
            return False
        _up_pending = False
        epoch = _outbound_epoch
    if _status_notifier is not None:
        _status_notifier.push(LIFECYCLE_PATH, {
            "event": "up", "epoch": epoch, "unsent": [], "joi_quiet_since": joi_quiet_since, "missed": missed,
        }, None)
    return True


# --- signal-cli follows Joi ---

def _request_signal_cli(outage_ms: Any, drop_after_ms: Any) -> None:
    """Joi's config push was applied: Joi is alive, so signal-cli should run.

    Starts the worker when signal-cli is stopped; while it is starting or running nothing more
    happens (one bring-up per push storm). The first push since the pause sets the backlog rule.
    Never waits, so the request handler answers at once.
    """
    global _cli_want
    with _cli_lock:
        if _shutting_down.is_set():
            return
        if _cli_want is None:
            _cli_want = (outage_ms, drop_after_ms)
        _wake_cli_worker_locked()


def _wake_cli_worker_locked() -> None:
    """Start the worker when signal-cli must be started or stopped and none runs (caller holds _cli_lock)."""
    global _cli_worker
    if _cli_worker is not None or _shutting_down.is_set():
        return
    if (_cli_want is not None and _cli_state == "stopped") or (_cli_want is None and _cli_state == "running"):
        _cli_worker = threading.Thread(target=_cli_worker_loop, name="signal-cli-control", daemon=True)
        _cli_worker.start()


def _cli_worker_loop() -> None:
    """The one thread that starts and stops signal-cli, until it is as Joi needs it.

    Starts nothing once shutdown has begun: main() waits for this thread, then closes a running
    signal-cli itself. An unexpected error stops mesh (exit 1) rather than leave signal-cli unknown.
    """
    global _cli_worker, _cli_state
    while True:
        with _cli_lock:  # deciding to end and clearing _cli_worker is one step: no request is lost
            if not _shutting_down.is_set() and _cli_want is not None and _cli_state == "stopped":
                _cli_state = "starting"
                want, pauses = _cli_want, _cli_pauses
            elif not _shutting_down.is_set() and _cli_want is None and _cli_state == "running":
                _cli_state = "stopping"
                want, pauses = None, _cli_pauses
            else:
                _cli_worker = None
                return
        try:
            if want is not None:
                _bring_up_signal_cli(want[0], want[1], pauses)
            else:
                _stop_paused_signal_cli()
        except Exception as exc:  # noqa: BLE001
            with _cli_lock:
                _cli_worker = None
            if _start_shutdown("signal_cli_failed", 1):
                logger.error("signal-cli control failed: stopping mesh", extra={
                    "error_type": type(exc).__name__, "action": "signal_cli_start_failed"})
            return


def _backlog_rule(outage_ms: Any, drop_after_ms: Any) -> bool:
    """Joi's rule for the inbound messages that waited on Signal's server: drop them all when its
    outage reached the threshold, else deliver them all. Without valid values: deliver (as before)."""
    def valid(v: Any) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0

    if valid(outage_ms) and valid(drop_after_ms):
        return outage_ms >= drop_after_ms
    logger.warning("Config push without the outage fields: waiting messages are delivered", extra={
        "action": "backlog_rule_missing"})
    return False


def _check_signal_cli(rpc: JsonRpcStdioClient, cancelled: Any) -> str:
    """The startup checks on a new signal-cli: "ok", "unlinked", "failed" or "cancelled".

    signal-cli's error and exception texts are never logged: they can carry phone numbers.
    """
    logger.info("Testing signal-cli connection...")
    try:
        result = rpc.call("listAccounts", {}, timeout=10.0)
    except Exception as exc:  # noqa: BLE001
        logger.error("signal-cli not responding", extra={"error_type": type(exc).__name__, "action": "health_check"})
        return "failed"
    if "error" in result:
        err = result["error"]
        logger.error("signal-cli health check failed", extra={
            "code": err.get("code") if isinstance(err, dict) else None, "action": "health_check"})
        return "failed"
    accounts = result.get("result")
    logger.info("signal-cli OK", extra={
        "accounts_registered": len(accounts) if isinstance(accounts, list) else 0, "action": "health_check"})
    if not _account_present(result, _account):  # Signal unlinked this device
        return "unlinked"
    if cancelled():
        return "cancelled"

    # Test Signal server connectivity
    logger.info("Testing Signal server connection...")
    try:
        result = rpc.call("sendSyncRequest", {"account": _account}, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Signal server test failed (continuing anyway)", extra={
            "error_type": type(exc).__name__, "action": "server_check"})
        return "ok"
    if "error" in result:
        err = result["error"]
        if _account_missing_error(err):  # Signal unlinked this device
            return "unlinked"
        # Some errors are warnings, not fatal
        if "not a primary device" in str(err).lower():
            logger.info("Signal server OK (linked device)", extra={"action": "server_check"})
        else:
            logger.warning("Signal server test returned error", extra={
                "code": err.get("code") if isinstance(err, dict) else None, "action": "server_check"})
    else:
        logger.info("Signal server OK (sync request successful)", extra={"action": "server_check"})
    return "ok"


def _bring_up_signal_cli(outage_ms: Any, drop_after_ms: Any, pauses: int) -> None:
    """Worker: start signal-cli for Joi and run the startup checks; once ready, publish it, wait
    BACKLOG_SETTLE_SECONDS for the backlog burst and push "up".

    Ends early, with signal-cli closed gracefully and no "up", when shutdown begins or Joi goes
    stale again (a newer pause). An unlink stops mesh with exit 78; any other failed start with
    exit 1, so systemd starts mesh fresh.
    """
    global _rpc, _cli_state, _backlog_drop, _cli_started_at_ms, _missed, _missed_reported, _backlog_counts
    global _clock_strikes, _clock_check_from_ms

    def cancelled() -> bool:
        return _shutting_down.is_set() or _cli_pauses != pauses

    drop = _backlog_rule(outage_ms, drop_after_ms)
    logger.info("Joi is alive: starting signal-cli", extra={
        "outage_ms": outage_ms if isinstance(outage_ms, int) else None,
        "backlog_drop_after_ms": drop_after_ms if isinstance(drop_after_ms, int) else None,
        "drop_backlog": drop, "action": "signal_cli_bring_up",
    })
    rpc: Optional[JsonRpcStdioClient] = None
    published = False
    outcome = "failed"
    try:
        if cancelled():
            outcome = "cancelled"
        else:
            rpc = _start_signal_cli()
            outcome = "cancelled" if cancelled() else _check_signal_cli(rpc, cancelled)
            if outcome == "ok" and cancelled():
                outcome = "cancelled"
        if outcome == "ok":
            with _cli_lock:
                _backlog_drop = drop
                _cli_started_at_ms = _now_ms()
                _missed, _missed_reported = {}, False
                _backlog_counts = {"message": 0, "receipt": 0, "typing": 0, "other": 0}
                _clock_strikes = 0
                _clock_check_from_ms = _cli_started_at_ms + BACKLOG_SETTLE_SECONDS * 1000
                _cli_state = "running"
            with _rpc_lock:
                _rpc = rpc
            rpc, published = None, True  # whoever stops signal-cli from here closes _rpc
            logger.info("signal-cli ready: receiving", extra={"drop_backlog": drop, "action": "signal_cli_ready"})
            deadline = time.monotonic() + BACKLOG_SETTLE_SECONDS
            while not cancelled():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                _shutting_down.wait(min(left, 0.1))
            if not cancelled():
                _report_up(pauses)
    except BaseException as exc:  # noqa: BLE001 - signal-cli must still be closed; its text is never logged
        outcome = "failed"
        logger.error("signal-cli bring-up raised", extra={
            "error_type": type(exc).__name__, "action": "signal_cli_start_failed"})
    if outcome == "unlinked":
        _stop_for_unlink("startup")
    elif outcome == "failed" and _start_shutdown("signal_cli_failed", 1):
        logger.error("signal-cli did not start: stopping mesh (systemd starts it fresh)", extra={
            "action": "signal_cli_start_failed"})
    if rpc is not None:
        logger.info("Stopping signal-cli", extra={
            "timeout_seconds": SIGNAL_CLI_STOP_SECONDS, "outcome": outcome, "action": "signal_cli_stop"})
        rpc.close(timeout=SIGNAL_CLI_STOP_SECONDS)
    if not published:
        with _cli_lock:
            _cli_state = "stopped"


def _report_up(pauses: int) -> None:
    """End of a bring-up: push "up", log what the backlog rule dropped (counts only).

    "up" carries the backlog's missed merged with the dropped forwards still to report (a pending
    "missed" and "up" become one "up"). Nothing is pushed when Joi went stale since this bring-up
    began (`pauses` changed): the staleness flush and this check are one step each under
    _cli_lock, so a stale "up" with this run's missed never goes out and never uses up the next
    bring-up's "up".
    """
    global _joi_quiet_since_ms, _missed_reported, _forward_missed, _forward_missed_full
    with _cli_lock:
        if _cli_pauses != pauses:
            return
        missed = dict(_missed)
        forwards = sum(_forward_missed.values())
        for cid, n in _forward_missed.items():
            missed[cid] = missed.get(cid, 0) + n
        counts = dict(_backlog_counts)
        drop = _backlog_drop
        _missed_reported = True
        quiet_since, _joi_quiet_since_ms = _joi_quiet_since_ms, None
        pushed = _push_up_if_pending(quiet_since, missed)
        if pushed:
            _forward_missed, _forward_missed_full = {}, False
        else:
            forwards = 0  # not in an "up": the next successful contact reports them
    if drop:
        logger.warning("Joi was away too long: waiting inbound dropped", extra={
            "messages": counts.get("message", 0), "receipts": counts.get("receipt", 0),
            "typing": counts.get("typing", 0), "other": counts.get("other", 0),
            "conversations": len(missed), "action": "backlog_dropped",
        })
    if pushed:
        logger.info("signal-cli up for Joi: up pushed", extra={
            "missed_conversations": len(missed), "dropped_forwards": forwards,
            "after_pause": quiet_since is not None, "action": "mesh_up"})


def _stop_paused_signal_cli() -> None:
    """Worker: Joi went stale, stop signal-cli gracefully (an in-flight send or health check ends first)."""
    global _rpc, _cli_state
    try:
        with _rpc_lock:
            rpc, _rpc = _rpc, None
        if rpc is not None:
            logger.info("Joi away: stopping signal-cli", extra={
                "timeout_seconds": SIGNAL_CLI_STOP_SECONDS, "action": "signal_cli_pause"})
            rpc.close(timeout=SIGNAL_CLI_STOP_SECONDS)
            logger.info("signal-cli paused until Joi's next config push", extra={"action": "signal_cli_paused"})
    finally:
        with _cli_lock:
            _cli_state = "stopped"


def _drop_if_backlog(raw: Dict[str, Any], policy: MeshPolicy) -> bool:
    """The backlog rule of this signal-cli run: True when `raw` is dropped (counted, never handled).

    Only while dropping (Joi's outage reached its threshold): every envelope that reached
    Signal's server before signal-cli was ready (serverReceivedTimestamp), or, without that
    timestamp, every one seen in the first BACKLOG_SETTLE_SECONDS after ready: messages,
    receipts, typing and the rest. A message Joi would have got counts in `missed` under Joi's
    conversation id (DM: the sender's transport id, group: the group id) when she would have
    answered it (MeshPolicy.missed_conversation: in a group only a participant who addressed her).
    """
    with _cli_lock:
        drop, started_at = _backlog_drop, _cli_started_at_ms
    if not drop:
        return False
    envelope = _as_dict(raw.get("envelope"))
    server_ts = envelope.get("serverReceivedTimestamp")
    if isinstance(server_ts, int) and not isinstance(server_ts, bool) and server_ts > 0:
        if server_ts >= started_at:
            return False
    elif _now_ms() >= started_at + BACKLOG_SETTLE_SECONDS * 1000:
        return False
    conversation_id = None
    if _as_dict(envelope.get("receiptMessage")):
        kind = "receipt"
    elif _as_dict(envelope.get("typingMessage")):
        kind = "typing"
    else:
        payload = _normalize_signal_message(raw, bot_account=_account, bot_uuid=_account_uuid)
        if payload is not None and policy.knows_conversation(payload):
            kind, conversation_id = "message", policy.missed_conversation(payload)
        else:
            kind = "other"  # not for Joi anyway (unknown sender, sync, undecryptable, ...)
    with _cli_lock:
        _backlog_counts[kind] = _backlog_counts.get(kind, 0) + 1
        late = _missed_reported
        if conversation_id is not None and not late:
            _missed[conversation_id] = _missed.get(conversation_id, 0) + 1
    if late:
        logger.warning("Waiting inbound dropped after up (not in missed)", extra={
            "kind": kind, "action": "backlog_dropped_after_up"})
    return True


def _add_forward_missed_locked(counts: Dict[str, Any]) -> None:
    """Add per-conversation counts to the dropped forwards (caller holds _cli_lock). At most
    FORWARD_MISSED_MAX_CONVERSATIONS conversations: a new one beyond is not added (logged once)."""
    global _forward_missed_full
    for cid, n in counts.items():
        if not isinstance(cid, str) or not isinstance(n, int) or isinstance(n, bool) or n <= 0:
            continue
        if cid not in _forward_missed and len(_forward_missed) >= FORWARD_MISSED_MAX_CONVERSATIONS:
            if not _forward_missed_full:
                _forward_missed_full = True
                logger.error("Dropped forwards: too many conversations, the rest are not counted", extra={
                    "max_conversations": FORWARD_MISSED_MAX_CONVERSATIONS, "action": "forward_missed_full"})
            continue
        _forward_missed[cid] = _forward_missed.get(cid, 0) + n


def _count_forward_dropped(payload: Dict[str, Any], policy: MeshPolicy) -> None:
    """Forwarder hook: Joi never got this inbound message (the forwarder gave up on it). It counts
    for her "I was offline" report as a dropped backlog message does (MeshPolicy.missed_conversation),
    until her next successful contact reports it. Logs counts only."""
    conversation_id = policy.missed_conversation(payload)
    if conversation_id is None:
        logger.info("Dropped forward not counted (Joi would not have answered it)", extra={
            "action": "forward_missed_skipped"})
        return
    with _cli_lock:
        _add_forward_missed_locked({conversation_id: 1})
        conversations, messages = len(_forward_missed), sum(_forward_missed.values())
    logger.info("Dropped forward counted for Joi's offline notice", extra={
        "conversations": conversations, "messages": messages, "action": "forward_missed_counted"})


def _report_forward_missed() -> None:
    """A successful Joi contact (a forward she took, or her config push): push the dropped
    forwards counted so far as lifecycle "missed", with a report_id Joi pushes each report once by.
    Nothing while "up" is still to be pushed: it carries them. Cleared once queued (a staleness
    flush puts a pending one back, for the next "up")."""
    global _forward_missed, _forward_missed_full
    if not _forward_missed:  # the common case, without the lock
        return
    with _cli_lock:
        if not _forward_missed or _status_notifier is None:
            return
        with _up_pending_lock:
            if _up_pending:
                return
            epoch = _outbound_epoch
        missed, _forward_missed, _forward_missed_full = _forward_missed, {}, False
        report_id = uuid.uuid4().hex
        # under _cli_lock: one step with the flush, which takes pending lifecycle pushes back
        _status_notifier.push(LIFECYCLE_PATH, {
            "event": "missed", "epoch": epoch, "report_id": report_id, "missed": missed,
        }, None)
    logger.info("Dropped forwards reported to Joi", extra={
        "conversations": len(missed), "messages": sum(missed.values()), "report_id": report_id[:8],
        "action": "forward_missed_reported"})


def _positive_ms(value: Any) -> Optional[int]:
    """An epoch-ms timestamp from signal-cli's envelope, or None when missing or 0 (unknown)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _carries_attachments(envelope: Dict[str, Any]) -> bool:
    """True when the envelope's message has anything signal-cli downloads before handing it over:
    attachments, a sticker, link preview images, quoted attachment thumbnails or contact avatars
    (all attachments in Signal's protocol). Looks at a plain or edited message and a synced sent
    message (signal-cli puts its message fields directly on sentMessage) or synced edit."""
    sent = _as_dict(_as_dict(envelope.get("syncMessage")).get("sentMessage"))
    messages = [
        _as_dict(envelope.get("dataMessage")),
        _as_dict(_as_dict(envelope.get("editMessage")).get("dataMessage")),
        sent,
        _as_dict(_as_dict(sent.get("editMessage")).get("dataMessage")),
    ]
    for msg in messages:
        if any(msg.get(key) for key in ("attachments", "sticker", "previews", "contacts")):
            return True
        if _as_dict(msg.get("quote")).get("attachments"):
            return True
    return False


def _check_mesh_clock(raw: Dict[str, Any], received_at_ms: Any) -> None:
    """Mesh's own clock at arrival against Signal's time of delivering this envelope to this device
    (serverDeliveredTimestamp). MESH_CLOCK_SKEW_STRIKES envelopes in a row further off than
    MESH_CLOCK_SKEW_LIMIT_MS stop mesh for good; any envelope within it resets the count, and one
    without a delivery time neither counts nor resets.

    `received_at_ms` is the JSON-RPC reader's stamp on the notification (RECEIVED_AT_KEY): mesh's
    clock when it read the line from signal-cli. Never the time the receive loop gets to it: a loop
    that falls behind (a full forward queue, a flood of store_only group messages, a long backlog)
    is no clock fault (judged by it, any sender could stop mesh for good). A notification without
    the stamp (any other source) is no probe: it neither counts nor resets.

    The start burst of every signal-cli start (bring-up or watchdog restart: read before
    _clock_check_from_ms) is not judged: there signal-cli re-emits the cached envelopes it retries
    at every start, with their original, old delivery time. Nor is an envelope that carries
    attachments (signal-cli downloads them before handing it over, which can take minutes on a slow
    link), nor one that carries an "exception" (signal-cli could not decrypt it, or the sender's
    identity is untrusted: it may be a retried one). Receipts, typing and messages without
    attachments are the clock probes.
    """
    global _clock_strikes
    received_at = _positive_ms(received_at_ms)
    if received_at is None or raw.get("exception") is not None:
        return
    envelope = _as_dict(raw.get("envelope"))
    delivered = _positive_ms(envelope.get("serverDeliveredTimestamp"))
    if delivered is None or _carries_attachments(envelope):
        return
    with _cli_lock:  # a watchdog restart resets the count: one step with it
        if _clock_check_from_ms is None or received_at < _clock_check_from_ms:
            return
        offset_ms = received_at - delivered
        if abs(offset_ms) <= MESH_CLOCK_SKEW_LIMIT_MS:
            _clock_strikes = 0
            return
        _clock_strikes += 1
        strikes = _clock_strikes
    if strikes < MESH_CLOCK_SKEW_STRIKES:
        logger.warning("Mesh clock looks off against Signal's delivery time", extra={
            "offset_seconds": offset_ms // 1000, "envelopes": strikes, "action": "clock_skew_suspect"})
        return
    _stop_for_clock_skew(offset_ms)


def _stop_for_clock_skew(offset_ms: int) -> None:
    """Mesh's clock is wrong: one CRITICAL line, no more sends, graceful stop with reason
    clock_skew and exit 78 (stays stopped until someone fixes the clock and starts it). Does nothing
    when a shutdown is already under way."""
    if not _start_shutdown("clock_skew", CLOCK_SKEW_EXIT_CODE):
        return
    logger.critical("Mesh clock is off by more than 5 minutes; check NTP", extra={
        "offset_seconds": offset_ms // 1000, "envelopes": _clock_strikes, "action": "clock_skew"})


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
    After an unlink or a wrong mesh clock no send is started (see _send_queued_item), and after a
    failed signal-cli start there is no signal-cli at all, so the queue is reported unsent at once
    instead of waiting out the flush.
    """
    try:
        nothing_can_send = _shutdown_reason in _NO_SEND_REASONS or (_shutdown_reason == "signal_cli_failed" and _rpc is None)
        flush_seconds = 0 if nothing_can_send else SHUTDOWN_FLUSH_SECONDS
        if _shutdown_reason == "clock_skew":
            # Found by the receive loop: a send may be inside signal-cli right now. It finishes first
            # (no new one starts), and the short wait lets the sender record it, so it is never
            # reported unsent after it went out.
            with _rpc_lock:
                pass
            flush_seconds = CLOCK_SKEW_FLUSH_SECONDS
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
    Restart signal-cli subprocess (watchdog, under _rpc_lock).

    The old process gets the same graceful stop as on shutdown (SIGTERM, SIGKILL only after
    SIGNAL_CLI_STOP_SECONDS). A new start's burst of re-emitted cached envelopes is not judged by
    the mesh-clock check: it starts again once the new process answers (_clock_check_from_ms),
    with the strike count back at 0. signal-cli's error texts are never logged (they can carry
    phone numbers): error types and codes only.

    Past MAX_RESTART_ATTEMPTS nothing is restarted: mesh stops itself (see below).

    Returns True if restart succeeded, False otherwise.
    """
    global _rpc, _rpc_restart_count, _rpc_healthy, _clock_check_from_ms, _clock_strikes

    with _rpc_lock:
        _rpc_restart_count += 1

        if _rpc_restart_count > MAX_RESTART_ATTEMPTS:
            # Never run on without signal-cli (keep-alives would still tell Joi mesh is online): the
            # graceful stop, reason signal_cli_failed, exit 1, so systemd starts a fresh mesh with
            # the count at 0. It only starts the shutdown thread (nothing here waits for it under
            # _rpc_lock); main() closes signal-cli with the 15 s wait. A shutdown already under way
            # (unlink, wrong clock, SIGTERM) keeps its reason and exit code.
            if _start_shutdown("signal_cli_failed", 1):
                logger.critical("signal-cli restart failed: max attempts exceeded; stopping mesh (systemd starts it fresh)", extra={
                    "restarts": _rpc_restart_count - 1,
                    "max_attempts": MAX_RESTART_ATTEMPTS,
                    "action": "restart_failed",
                })
            return False

        logger.warning("Restarting signal-cli", extra={
            "attempt": _rpc_restart_count,
            "max_attempts": MAX_RESTART_ATTEMPTS
        })

        # Close old client if exists (graceful: an unresponsive one gets the full wait before SIGKILL)
        if _rpc:
            try:
                _rpc.close(timeout=SIGNAL_CLI_STOP_SECONDS)
            except Exception as e:
                logger.warning("Error closing old signal-cli", extra={
                    "error_type": type(e).__name__, "action": "restart_close_error"})

        # Wait before restart
        time.sleep(RESTART_COOLDOWN_SECONDS)

        if _shutting_down.is_set() or _cli_state != "running" or _cli_want is None:  # shutdown or a pause began during the cooldown
            logger.warning("Shutting down or paused - signal-cli not restarted", extra={"action": "restart_skipped"})
            return False

        with _cli_lock:  # the new process's start burst is not judged; its count starts at 0
            _clock_check_from_ms = None
            _clock_strikes = 0
        try:
            _rpc = _start_signal_cli()

            # Verify it's responding
            result = _rpc.call("listAccounts", {}, timeout=10.0)
            if "error" in result:
                err = result["error"]
                logger.error("signal-cli restart failed health check", extra={
                    "code": err.get("code") if isinstance(err, dict) else None, "action": "restart_failed_check"})
                _rpc_healthy = False
                return False

            with _cli_lock:
                _clock_check_from_ms = _now_ms() + BACKLOG_SETTLE_SECONDS * 1000
            logger.info("signal-cli restarted successfully", extra={"action": "restart_success"})
            _rpc_healthy = True
            return True

        except Exception as e:
            logger.error("signal-cli restart failed", extra={
                "error_type": type(e).__name__, "action": "restart_error"})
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
                # Not started yet, starting, or paused (or pausing) while Joi is away: leave signal-cli alone
                if not _rpc or _cli_state != "running" or _cli_want is None:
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
            "state": _cli_state,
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
    if not data or not isinstance(data, dict):
        return jsonify({"status": "error", "error": "invalid_json"}), 400

    # Validate required fields
    if "identity" not in data:
        return jsonify({"status": "error", "error": "missing_identity"}), 400

    # Next to the config like the bootstrap fields, never part of it or its hash: Joi's outage so
    # far and its threshold, for the backlog rule when this push starts signal-cli
    outage_ms = data.pop("outage_ms", None)
    drop_after_ms = data.pop("backlog_drop_after_ms", None)

    # Apply config and get hash (and optional challenge response for bootstrap confirmation)
    try:
        config_hash, challenge_response = _config_state.apply_config(data)
    except Exception as e:
        logger.error("Config sync failed", extra={"error": str(e)})
        return jsonify({"status": "error", "error": "apply_failed"}), 500

    logger.info("Config sync applied", extra={"config_hash": config_hash[:16]})
    _request_signal_cli(outage_ms, drop_after_ms)  # Joi is alive: signal-cli runs (started in the background)
    _report_forward_missed()  # a successful Joi contact: dropped forwards go out (unless "up" carries them)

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
        if _shutdown_reason in _NO_SEND_REASONS:  # unlinked or a wrong clock: it stays unsent
            return ("transient", None, _shutdown_reason)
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
        if exc_type == "UntrustedIdentityException":
            logger.warning("UNTRUSTED IDENTITY - run: signal-cli trust <uuid>", extra={
                "exception_type": exc_type,
                "action": "untrusted_identity"
            })
        else:
            # Type only: signal-cli's text can carry phone numbers
            logger.warning("Signal exception", extra={"exception_type": exc_type})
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
    server_received_at = _positive_ms(envelope.get("serverReceivedTimestamp"))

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
            # Signal's server receive time: the policy checks the sender's clock against it
            "server_received_at": server_received_at,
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
    global _account, _account_uuid, _signal_cli_bin, _signal_cli_config_dir, _status_notifier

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
    # Lost inbound messages count for Joi's "I was offline"; a forward she took is a successful contact
    set_forward_hooks(on_dropped=lambda payload: _count_forward_dropped(payload, policy),
                      on_forwarded=_report_forward_missed)

    # Graceful stop from here on: with KillMode=mixed only this process gets systemd's SIGTERM,
    # and signal-cli must be closed by us (main thread only: signal.signal requires it)
    signal.signal(signal.SIGTERM, _begin_shutdown)
    signal.signal(signal.SIGINT, _begin_shutdown)

    log_level = os.getenv("LOG_LEVEL", "INFO")
    logger.info("Signal worker started", extra={"log_level": log_level, "action": "startup"})
    # signal-cli is not started here: until Joi's config push senders' phones show "not delivered"
    logger.info("Waiting for config push from Joi (denying all messages; signal-cli starts after it)")
    if _is_hmac_available():
        logger.info("HMAC authentication enabled")
    else:
        logger.warning("HMAC authentication DISABLED - set MESH_HMAC_SECRET")

    # Short polls so the loop sees _exit_now quickly; notifications are still returned as they arrive
    poll_seconds = min(notification_wait_seconds, EXIT_CHECK_SECONDS)
    # From here the finally below closes signal-cli if one runs: Joi's push may start it as soon as
    # HTTP is up, and with KillMode=mixed whatever is left when this process exits gets SIGKILL at once
    try:
        # Start the status notifier (state pushes to Joi); "up" is pushed by the signal-cli bring-up
        _status_notifier = StatusNotifier(post_fn=post_to_joi, joi_alive=_joi_alive)
        _status_notifier.start()

        # Start the outbound sender (one send at a time; waits while signal-cli is down)
        _outbound_queue.start(
            send_fn=_send_queued_item,
            notify_fn=_notify_outbound_state,
            is_ready=lambda: _rpc_healthy and _rpc is not None,
        )

        # Start watchdog thread to monitor Joi contact and signal-cli health
        watchdog_thread = threading.Thread(target=_watchdog_loop, daemon=True)
        watchdog_thread.start()

        # Start HTTP server in background thread (last: Joi's config push starts signal-cli)
        http_thread = threading.Thread(target=run_http_server, args=(http_port, settings.bind_host), daemon=True)
        http_thread.start()

        while not _exit_now.is_set():  # keeps receiving and forwarding during a shutdown flush
            try:
                rpc = _rpc
                if rpc is None:  # signal-cli not started yet, or paused while Joi is away
                    _exit_now.wait(CLI_WAIT_SECONDS)
                    continue
                # Check if RPC is healthy before polling
                if not _rpc_healthy:
                    logger.warning("RPC unhealthy, waiting for watchdog to restart...")
                    _exit_now.wait(5)
                    continue

                notification = rpc.pop_notification(timeout=poll_seconds)
                if notification is None:
                    continue

                messages = _extract_messages([notification])
                received_at_ms = notification.get(RECEIVED_AT_KEY)  # when the reader read it

                if messages:
                    logger.debug("Received raw messages from Signal", extra={"count": len(messages)})
                for msg in messages:
                    # a wrong mesh clock at arrival stops mesh (two envelopes in a row)
                    _check_mesh_clock(msg, received_at_ms)

                    # After a long outage everything that waited on Signal's server is dropped first
                    if _drop_if_backlog(msg, policy):
                        continue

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
                    dedupe_key = _inbound_dedupe_key(msg) or message_id
                    if not _dedupe_cache.check_and_add(dedupe_key):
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
        # A bring-up or pause in progress finishes first (none starts once shutdown has begun, and
        # it closes the signal-cli it has not published): then a running signal-cli is closed once
        with _cli_lock:
            worker = _cli_worker
        if worker is not None:
            worker.join()
        if _rpc is not None:
            logger.info("Stopping signal-cli", extra={"timeout_seconds": SIGNAL_CLI_STOP_SECONDS, "action": "signal_cli_stop"})
            _rpc.close(timeout=SIGNAL_CLI_STOP_SECONDS)
            logger.info("signal-cli stopped", extra={"action": "signal_cli_stopped"})
    # Always the stored code: 78 after an unlink (systemd does not restart mesh), 1 after a failed
    # signal-cli start or restart (systemd starts mesh fresh), 0 for a normal stop
    if _exit_code:
        raise SystemExit(_exit_code)


if __name__ == "__main__":
    main()
