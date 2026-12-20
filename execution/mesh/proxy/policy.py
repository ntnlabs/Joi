from dataclasses import dataclass
from functools import lru_cache
import json
import logging
import re
import threading
import time
import unicodedata
from typing import Any, Dict, List, Optional, Set

from rate_limiter import InboundRateLimiter

logger = logging.getLogger("mesh.policy")

# --- Joi's rule for "addressed by name in a group" ---
# A copy of Joi's own rule, which decides whether she answers a group message: _build_address_regex,
# _is_addressing_joi and JOI_NAME_DEFAULT in execution/joi/api/server.py, applied to the text after
# her sanitize_input (control characters removed, NFKC). Keep the two in sync:
# tests/test_missed_notices.py compares them. Her length cut (JOI_MAX_INPUT_LENGTH) is not copied:
# the rule assumes it matches the validation.max_text_length Joi pushes to mesh (both default 1500),
# so evaluate_inbound refuses every longer text. The backlog path does not run evaluate_inbound: a
# mismatch there can only cause a spurious notice (an "@Name" past Joi's cut).
JOI_NAME_DEFAULT = ["Joi"]  # Joi's names when the message carries no group_names
_CTRL_CHAR_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')  # as Joi's sanitize_input


@lru_cache(maxsize=128)
def _address_regex(names_key: tuple) -> re.Pattern:
    """Joi's _build_address_regex: an explicit "@Name" at the start or after whitespace."""
    patterns = []
    for name in names_key:
        escaped = re.escape(name)
        patterns.extend([
            rf"^@{escaped}(?:\s|$|[,:.!?])",   # "@Name" at start
            rf"\s@{escaped}(?:\s|$|[,:.!?])",  # "@Name" in middle/end
        ])
    return re.compile("|".join(patterns), re.IGNORECASE)


def addresses_joi_by_name(text: str, names: Optional[List[str]]) -> bool:
    """Joi's _is_addressing_joi on the text as her sanitize_input leaves it. names: the
    group_names mesh sends her (None or empty: Joi's default)."""
    if not text:
        return False
    text = unicodedata.normalize("NFKC", _CTRL_CHAR_RE.sub("", text.strip()))
    return bool(_address_regex(tuple(sorted(names or JOI_NAME_DEFAULT))).search(text))


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str
    store_only: bool = False  # True = store for context, but don't respond


class MeshPolicy:
    def __init__(self):
        self._lock = threading.Lock()
        self._config: Dict[str, Any] = {}  # Empty until Joi pushes config
        self._init_empty()

    def _init_empty(self) -> None:
        """Initialize with empty policy - deny all until Joi pushes config."""
        self.allowed_senders: Set[str] = set()
        self.owner_id: Optional[str] = None  # Explicit owner from policy
        self.bot_name: Optional[str] = None
        self.group_participants: Dict[str, Set[str]] = {}
        self.group_names: Dict[str, List[str]] = {}
        self.rate_limiter = InboundRateLimiter(max_per_hour=120, max_per_minute=20)
        self.max_text_length = 1500
        self.max_timestamp_skew_ms = 300_000

    def update_from_config(self, config: Dict[str, Any]) -> None:
        """Update policy from config dict pushed by Joi. Thread-safe."""
        with self._lock:
            self._config = config
            self._apply_config()
        logger.info("Policy updated from Joi config push")

    def _apply_config(self) -> None:
        """Apply self._config to internal state. Caller should hold lock."""
        identity = self._config.get("identity", {})
        self.allowed_senders = set(identity.get("allowed_senders", []))
        self.owner_id = identity.get("owner_id")  # Explicit owner from config
        self.bot_name = identity.get("bot_name")

        groups = identity.get("groups", {})
        self.group_participants = {}
        self.group_names = {}
        if isinstance(groups, dict):
            for group_id, group_cfg in groups.items():
                if not isinstance(group_cfg, dict):
                    continue
                participants = group_cfg.get("participants", [])
                if isinstance(group_id, str) and isinstance(participants, list):
                    self.group_participants[group_id] = {
                        p for p in participants if isinstance(p, str)
                    }
                names = group_cfg.get("names", [])
                if isinstance(names, list) and names:
                    self.group_names[group_id] = [n for n in names if isinstance(n, str)]

        inbound_limits = self._config.get("rate_limits", {}).get("inbound", {})
        max_per_hour = int(inbound_limits.get("max_per_hour", 120))
        max_per_minute = int(inbound_limits.get("max_per_minute", 20))
        self.rate_limiter = InboundRateLimiter(max_per_hour=max_per_hour, max_per_minute=max_per_minute)

        validation = self._config.get("validation", {})
        self.max_text_length = int(validation.get("max_text_length", 1500))
        self.max_timestamp_skew_ms = int(validation.get("max_timestamp_skew_ms", 300_000))

    def evaluate_inbound(self, payload: Dict[str, Any]) -> PolicyDecision:
        with self._lock:
            sender = self._sender_transport_id(payload)
            if not sender:
                return PolicyDecision(False, "invalid_sender")

            conversation = payload.get("conversation", {})
            if not isinstance(conversation, dict):
                return PolicyDecision(False, "invalid_conversation")

            convo_type = conversation.get("type")
            convo_id = conversation.get("id")
            if convo_type not in {"direct", "group"} or not isinstance(convo_id, str) or not convo_id:
                return PolicyDecision(False, "invalid_conversation")

            if convo_type == "group":
                # For groups: check group participants, not global allowed_senders
                allowed_participants = self.group_participants.get(convo_id)
                if allowed_participants is None:
                    return PolicyDecision(False, "group_not_allowed")
                # Allow all messages from configured groups (for context)
                # but mark non-participants as store_only (Joi won't respond)
                sender_allowed = sender in allowed_participants
                if not sender_allowed:
                    # Forward for context but don't respond
                    return PolicyDecision(True, "store_only", store_only=True)
            else:
                # For DMs: sender must be in allowed_senders
                if sender not in self.allowed_senders:
                    return PolicyDecision(False, "unknown_sender")

            validation_result = self._validate_content(payload)
            if not validation_result.allowed:
                return validation_result

            timestamp = payload.get("timestamp")
            if not isinstance(timestamp, int):
                return PolicyDecision(False, "invalid_timestamp")
            now_ms = int(time.time() * 1000)
            # The sender's clock against Signal's server receive time of this message: both are
            # taken when it was sent, so how long it waited does not matter (mesh's backlog rule
            # decides that). Without the server time: against now, as before.
            metadata = payload.get("metadata")
            server_ms = metadata.get("server_received_at") if isinstance(metadata, dict) else None
            if not isinstance(server_ms, int) or isinstance(server_ms, bool) or server_ms <= 0:
                server_ms = now_ms
            if abs(server_ms - timestamp) > self.max_timestamp_skew_ms:
                return PolicyDecision(False, "timestamp_out_of_window")

            limit_result = self.rate_limiter.check_and_add(f"inbound:{sender}", now_ms=now_ms)
            if not limit_result.allowed:
                return PolicyDecision(False, limit_result.reason)

            return PolicyDecision(True, "ok")

    def knows_conversation(self, payload: Dict[str, Any]) -> bool:
        """Would evaluate_inbound let this sender and conversation in (a group non-participant too,
        as store_only)? Identity only: no content, time window or rate limit check, and no rate
        budget is used. For counting dropped messages per conversation."""
        with self._lock:
            sender = self._sender_transport_id(payload)
            conversation = payload.get("conversation", {})
            if not sender or not isinstance(conversation, dict):
                return False
            convo_id = conversation.get("id")
            if not isinstance(convo_id, str) or not convo_id:
                return False
            if conversation.get("type") == "group":
                return convo_id in self.group_participants
            return conversation.get("type") == "direct" and sender in self.allowed_senders

    def missed_conversation(self, payload: Dict[str, Any]) -> Optional[str]:
        """The conversation a lost inbound message counts for in Joi's "I was offline" report
        (Joi's conversation id: a DM's sender, a group's id), or None when Joi would not have
        answered it. DMs: an allowed sender. Groups: a participant (a store_only sender never gets
        answers) who mentioned Joi (bot_mentioned) or addressed her by name, as Joi decides it
        (addresses_joi_by_name with the names the receive loop sends her: bot_name, then the
        group's own). Identity and text only: no time window or rate limit, no budget used."""
        with self._lock:
            sender = self._sender_transport_id(payload)
            conversation = payload.get("conversation", {})
            if not sender or not isinstance(conversation, dict):
                return None
            convo_id = conversation.get("id")
            if not isinstance(convo_id, str) or not convo_id:
                return None
            convo_type = conversation.get("type")
            if convo_type == "direct":
                return convo_id if sender in self.allowed_senders else None
            if convo_type != "group" or payload.get("store_only"):
                return None
            if sender not in self.group_participants.get(convo_id, set()):
                return None
            if payload.get("bot_mentioned") is True:
                return convo_id
            names = [self.bot_name] if self.bot_name else []
            names.extend(n for n in self.group_names.get(convo_id, []) if n not in names)
        content = payload.get("content")
        text = content.get("text") if isinstance(content, dict) and content.get("type") == "text" else None
        return convo_id if isinstance(text, str) and addresses_joi_by_name(text, names) else None

    def get_group_names(self, group_id: str) -> Optional[List[str]]:
        """Get the names Joi responds to in a specific group."""
        return self.group_names.get(group_id)

    def get_bot_name(self) -> Optional[str]:
        """Get the bot's display name for @mention detection."""
        return self.bot_name

    def is_owner(self, sender: str) -> bool:
        """Check if sender is the owner (explicit owner_id from policy)."""
        if not self.owner_id:
            return False
        return sender == self.owner_id

    @staticmethod
    def _sender_transport_id(payload: Dict[str, Any]) -> Optional[str]:
        sender = payload.get("sender", {})
        if not isinstance(sender, dict):
            return None
        transport_id = sender.get("transport_id")
        if not isinstance(transport_id, str) or not transport_id:
            return None
        return transport_id

    def _validate_content(self, payload: Dict[str, Any]) -> PolicyDecision:
        content = payload.get("content", {})
        if not isinstance(content, dict):
            return PolicyDecision(False, "invalid_content")

        content_type = content.get("type")
        if content_type not in {"text", "reaction", "attachment"}:
            return PolicyDecision(False, "unsupported_content_type")

        if content_type == "text":
            text = content.get("text")
            if not isinstance(text, str) or not text:
                return PolicyDecision(False, "invalid_text")
            if len(text) > self.max_text_length:
                return PolicyDecision(False, "text_too_long")

        if content_type == "reaction":
            reaction = content.get("reaction")
            if not isinstance(reaction, str) or not reaction:
                return PolicyDecision(False, "invalid_reaction")

        return PolicyDecision(True, "ok")
