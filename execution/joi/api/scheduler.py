"""Background scheduler for periodic tasks."""

import logging
import os
import queue
import random
import time
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from memory.consolidation import _redact_convo_id

# DB errors from either driver (sqlcipher3's classes are not stdlib subclasses) and the one policy
# for them (memory/store.py: a lock is skipped, or waited out where a skip would lose data
# (db_wait_on_lock); a lock stuck for 10 minutes and any other DB error: exit 78)
from memory.store import DB_ERRORS as _DB_ERRORS, db_wait_on_lock, duration_label, handle_db_error
from reminders import latest_occurrence, next_future_occurrence, parse_recurrence_interval

logger = logging.getLogger("joi.api.scheduler")

# Tick intervals (assuming 60s base interval)
_TICKS_CONFIG_SYNC = 10      # Config sync every ~10 minutes
_TICKS_HOURLY = 60           # Maintenance tasks every ~1 hour
_TICKS_MEMBERSHIP = 15       # Membership cache check every ~15 minutes

# Outbox (messages handed to mesh)
_UNSENT_RETRY_MINUTES = 30       # an unsent row is re-posted each tick this long, then dropped
_IN_FLIGHT_GIVE_UP_MINUTES = 20  # queued/stalled with no update this long: dropped (mesh gives up at 15)
_OUTBOX_RETENTION_DAYS = 7       # final rows are purged after this


# Outbox kinds whose "sent" actions record them (in history, Wind state, alerts delivered)
_SENT_ACTION_KINDS = ("wind", "wakeup", "alert", "tamper", "back_online", "offline_notice")
# Joi's "I'm back" / "I was offline": the history prefix each is stored with once sent
_BACK_ONLINE_PREFIXES = {"back_online": "[JOI-BACK] ", "offline_notice": "[JOI-NOTICE] "}

# Joi's messages that go out late: held this long or longer they carry a "[Delayed ...]" label
DELAY_LABEL_AFTER_MINUTES = 15


def delay_label(kind: str, held_since_ms: int, now_ms: int, due_local: Optional[str] = None, tz=None) -> str:
    """The label of a message of Joi's that goes out late, "" when none is due.

    One label for both cases: a reminder that fires late (held by the mesh-offline gate or by Joi's
    own downtime) and a resend of a message mesh lost. held_since_ms: when it should have gone out
    (a reminder's due time, else when its first copy was handed to mesh). Under
    DELAY_LABEL_AFTER_MINUTES, and always for alert/tamper (critical, never labelled): "". A reminder
    or note reminder names its due time (due_local, HH:MM), with the weekday of held_since_ms in tz
    once the delay reaches 24 h; anything else says it was on its way. English only.
    """
    delay_ms = now_ms - held_since_ms
    if kind in ("alert", "tamper") or delay_ms < DELAY_LABEL_AFTER_MINUTES * 60_000:
        return ""
    held = duration_label(delay_ms)
    if kind in ("reminder", "note_reminder"):
        when = due_local or ""
        if when and tz is not None and delay_ms >= 24 * 3600 * 1000:
            when = f"{datetime.fromtimestamp(held_since_ms / 1000, tz):%a} {when}"
        for_when = f" for {when}" if when else ""
        return f"[Delayed {held}: Joi's reminder{for_when}, held up while she was offline] "
    return f"[Delayed {held}: this was on its way when Joi went offline]\n"


def _tamper_alert_deadline() -> float:
    """Seconds the tamper alert may delay the stop: JOI_TAMPER_ALERT_DEADLINE_SECONDS, 1-5.

    Anything outside 1-5, or not a number, falls back to 2 seconds.
    """
    raw = os.getenv("JOI_TAMPER_ALERT_DEADLINE_SECONDS", "2")
    try:
        value = float(raw)
    except ValueError:
        value = None
    if value is None or not 1 <= value <= 5:
        logger.warning("JOI_TAMPER_ALERT_DEADLINE_SECONDS out of range 1-5, using 2", extra={
            "value": raw, "action": "config_fallback"
        })
        return 2.0
    return value


_TAMPER_ALERT_DEADLINE = _tamper_alert_deadline()


def _tamper_message_id(alert_id: int) -> str:
    """Fixed outbox id of a tamper alert, so a restart can tell it already went to the outbox."""
    return f"tamper-{alert_id}"


class Scheduler:
    """
    Background scheduler for periodic tasks (wind/impulse, reminders, etc.)

    Runs as a daemon thread inside the API process.
    Only runs when the service is up - no external cron needed.

    Dependencies are injected via set_dependencies() after construction
    to avoid circular imports.
    """

    def __init__(self, interval_seconds: float = 60.0, startup_delay: float = 10.0):
        self._interval = interval_seconds
        self._startup_delay = startup_delay
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False
        self._last_tick: Optional[float] = None
        self._tick_count = 0
        self._error_count = 0
        self._last_global_tasks_date: Optional[str] = None

        # Dependencies (set via set_dependencies)
        self._memory = None
        self._nonce_store = None
        self._config_push_client = None
        self._hmac_rotator = None
        self._membership_cache = None
        self._wind_orchestrator = None
        self._policy_manager = None
        self._consolidator = None
        self._check_fingerprints: Optional[Callable] = None
        self._get_wind_config: Optional[Callable] = None
        self._generate_proactive_message: Optional[Callable] = None
        self._generate_reminder_message: Optional[Callable] = None
        self._send_to_mesh: Optional[Callable] = None
        self._run_auto_ingestion: Optional[Callable] = None
        self._cleanup_send_caches: Optional[Callable] = None
        self._InboundConversation = None
        self._reminder_manager = None
        self._note_manager = None
        self._message_queue = None
        self._translate_outbound: Optional[Callable] = None
        self._generate_alert_message: Optional[Callable] = None
        self._is_mesh_online: Optional[Callable[[], bool]] = None  # None: mesh always counts as online
        # Wind/wake-up message_ids mesh reported sent; filled by on_outbox_state (endpoint
        # thread, no DB work there), drained by _tick on the scheduler thread
        self._sent_outbox_ids: "queue.Queue[str]" = queue.Queue()
        # Held while a row's "sent" actions run: the scheduler drain and the inbound path
        # (record_sent_for_conversation) may both reach the same row
        self._sent_actions_lock = threading.RLock()

    def set_dependencies(
        self,
        memory,
        nonce_store,
        config_push_client,
        hmac_rotator,
        membership_cache,
        wind_orchestrator,
        policy_manager,
        consolidator,
        check_fingerprints: Callable,
        get_wind_config: Callable,
        generate_proactive_message: Callable,
        generate_reminder_message: Callable,
        send_to_mesh: Callable,
        run_auto_ingestion: Callable,
        cleanup_send_caches: Callable,
        InboundConversation,
        reminder_manager,
        note_manager=None,
        message_queue=None,
        translate_outbound: Optional[Callable] = None,
        generate_alert_message: Optional[Callable] = None,
        is_mesh_online: Optional[Callable[[], bool]] = None,
    ):
        """Set dependencies after construction to avoid circular imports."""
        self._memory = memory
        self._nonce_store = nonce_store
        self._config_push_client = config_push_client
        self._hmac_rotator = hmac_rotator
        self._membership_cache = membership_cache
        self._wind_orchestrator = wind_orchestrator
        self._policy_manager = policy_manager
        self._consolidator = consolidator
        self._check_fingerprints = check_fingerprints
        self._get_wind_config = get_wind_config
        self._cleanup_send_caches = cleanup_send_caches
        self._generate_proactive_message = generate_proactive_message
        self._generate_reminder_message = generate_reminder_message
        self._send_to_mesh = send_to_mesh
        self._run_auto_ingestion = run_auto_ingestion
        self._InboundConversation = InboundConversation
        self._reminder_manager = reminder_manager
        self._note_manager = note_manager
        self._message_queue = message_queue
        self._translate_outbound = translate_outbound
        self._generate_alert_message = generate_alert_message
        self._is_mesh_online = is_mesh_online

    def _mesh_offline(self) -> bool:
        """True while mesh is offline: Wind, wake-ups, reminders, alerts and re-posts wait.

        Internal work and the tamper alert do not.
        """
        return self._is_mesh_online is not None and not self._is_mesh_online()

    def _due_local(self, due, conversation_id: str) -> str:
        """Due time as HH:MM in the conversation's local time zone (due: aware datetime or ISO string)."""
        try:
            if isinstance(due, str):
                due = datetime.fromisoformat(due.replace("Z", "+00:00"))
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
            return due.astimezone(self._get_conversation_tz(conversation_id)).strftime("%H:%M")
        except Exception:
            return ""

    @staticmethod
    def _due_ms(due) -> Optional[int]:
        """Due time in epoch ms (due: aware datetime or ISO string, naive = UTC); None if unreadable."""
        try:
            if isinstance(due, str):
                due = datetime.fromisoformat(due.replace("Z", "+00:00"))
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
            return int(due.timestamp() * 1000)
        except Exception:
            return None

    def _late_label(self, kind: str, due, conversation_id: str, tick_ms: int) -> tuple:
        """(label, due_local, due_ms) for a reminder or note reminder firing now: the resend's label
        when it fires DELAY_LABEL_AFTER_MINUTES or more after its due time (held by the mesh-offline
        gate or by Joi's own downtime), else "". tick_ms is the pass's start, so reminders due
        together get the same label however long each generation takes."""
        due_local = self._due_local(due, conversation_id)
        due_ms = self._due_ms(due)
        if due_ms is None:
            return "", due_local, None
        return (delay_label(kind, due_ms, tick_ms, due_local, self._get_conversation_tz(conversation_id)),
                due_local, due_ms)

    def _get_conversation_tz(self, conversation_id: str):
        """Per-conversation timezone, falls back to UTC."""
        from zoneinfo import ZoneInfo
        if self._memory:
            tz_name = self._memory.get_conversation_tz(conversation_id)
            if tz_name:
                try:
                    return ZoneInfo(tz_name)
                except Exception:
                    pass
        return ZoneInfo("UTC")

    def _translate_if_needed(self, text: str, conversation_id: str) -> str:
        """Translate outbound text if translation is enabled for this conversation.

        Returns translated text, or original text if no translation needed.
        On translation failure, calls os._exit(78).
        """
        if not self._translate_outbound:
            return text

        from config.prompts import get_translate_lang_by_id
        lang = get_translate_lang_by_id(conversation_id)
        if not lang:
            return text

        translated = self._translate_outbound(text, lang, "outbound")
        if translated is None:
            logger.info("Translation failure in scheduler, halting", extra={
                "conversation_id": conversation_id,
                "direction": "outbound",
                "action": "translate_halt",
            })
            os._exit(78)
        return translated

    def start(self):
        """Start the scheduler thread."""
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._running = True
        self._thread = threading.Thread(target=self._scheduler_loop, daemon=True)
        self._thread.start()
        logger.info("Scheduler started", extra={
            "interval_seconds": self._interval,
            "startup_delay_seconds": self._startup_delay,
            "action": "scheduler_start"
        })

    def stop(self):
        """Stop the scheduler thread gracefully."""
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5.0)
            self._thread = None
        logger.info("Scheduler stopped", extra={
            "tick_count": self._tick_count,
            "error_count": self._error_count,
            "action": "scheduler_stop"
        })

    def _scheduler_loop(self):
        """Main scheduler loop."""
        # Wait for startup delay to let service stabilize
        if self._startup_delay > 0:
            logger.debug("Scheduler waiting for startup", extra={"delay_seconds": self._startup_delay})
            if self._stop_event.wait(self._startup_delay):
                return  # Stop requested during startup delay

        # Push config to mesh on startup
        self._startup_config_push()

        # Deliver alerts from before the restart right away
        try:
            self._deliver_alerts()
        except Exception as e:
            logger.error("Alert startup delivery failed", extra={"error": str(e)})

        # Restore persisted global tasks date so restarts don't re-fire before 03:00
        if self._memory:
            stored = self._memory.get_state("last_global_tasks_date")
            if stored:
                self._last_global_tasks_date = stored

        # Wind/wake-up rows mesh reported sent before a restart, not recorded yet (the
        # queue filled by on_outbox_state lives in memory): the first tick records them
        if self._memory:
            for row in self._memory.get_unrecorded_sent():
                self._sent_outbox_ids.put(row["message_id"])
            # same for alerts: delivered only once sent, so a sent-but-unclaimed row counts
            for row in self._memory.get_alert_outbox():
                if row["state"] in ("sent", "delivered", "read") and row.get("sent_handled_at") is None:
                    self._sent_outbox_ids.put(row["message_id"])
            # and for "I'm back" / "I was offline": in history only once sent
            for row in self._memory.get_unrecorded_notices():
                self._sent_outbox_ids.put(row["message_id"])

        logger.info("Scheduler active", extra={"first_tick_in_seconds": self._interval})

        while self._running:
            # Wait for interval (or stop signal)
            if self._stop_event.wait(self._interval):
                break  # Stop requested

            if not self._running:
                break

            # Execute tick with error isolation
            try:
                self._tick()
                self._tick_count += 1
                self._last_tick = time.time()
            except Exception as e:
                self._error_count += 1
                logger.error("Scheduler tick error", extra={
                    "error_count": self._error_count,
                    "error": str(e)
                })
                # Continue running - don't let errors kill the scheduler

    def _tick(self):
        """
        Single scheduler tick - runs periodic maintenance tasks:
        - Auto-ingestion of knowledge files
        - Config sync with mesh
        - Tamper detection
        - Nonce cleanup and FTS integrity checks
        - HMAC rotation checks
        - Membership cache refresh
        - Wind proactive messaging
        - Due reminders
        """
        logger.debug("Scheduler tick", extra={"tick_number": self._tick_count + 1})

        # Auto-ingestion check every tick (cheap if no files)
        self._check_ingestion()

        # Config sync check every ~10 minutes
        if self._tick_count % _TICKS_CONFIG_SYNC == 0:
            self._check_config_sync()

        # Tamper detection every tick (SHA256 is cheap)
        self._check_tamper()

        # Record Wind/wake-up messages mesh reported sent (before Wind runs again below)
        self._handle_sent_outbox()

        # Deliver Joi's alerts (code update, tamper) first, highest priority
        self._deliver_alerts()

        # Re-post messages mesh did not take (after the alerts, so those keep priority)
        self._retry_unsent_outbox()

        # Low-priority maintenance tasks every ~1 hour
        if self._tick_count % _TICKS_HOURLY == 0:
            self._cleanup_nonces()
            self._cleanup_send_cache()
            self._check_fts_integrity()

        # End-of-day tasks (clock-time gated, not tick-count based)
        now_utc = datetime.now(timezone.utc)
        # Per-conversation tasks: each conversation fires independently when quiet
        if self._wind_orchestrator:
            for conv_id in (self._wind_orchestrator.config.allowlist or []):
                conv_tz = self._get_conversation_tz(conv_id)
                if self._should_run_daily_tasks_for(conv_id, now_utc, conv_tz):
                    self._run_daily_tasks_for(conv_id, now_utc, conv_tz)
                if self._should_run_wakeup_for(conv_id, now_utc):
                    self._run_wakeup_for(conv_id, now_utc, conv_tz)
                # A message that reached sent since the drain: record it before the gate
                self.record_sent_for_conversation(conv_id)
                if self._should_send_wakeup_for(conv_id, now_utc, conv_tz):
                    self._send_wakeup_proactive(conv_id, now_utc, conv_tz)
        # Global tasks: fire once per calendar day regardless of conversation activity
        if self._should_run_global_tasks(now_utc):
            self._run_global_daily_tasks(now_utc)

        # Refresh membership cache (only runs if business mode + dm_group_knowledge)
        if self._tick_count % _TICKS_MEMBERSHIP == 0:
            self._refresh_membership()

        # Wind proactive messaging check every tick
        self._check_wind_impulse()

        # Check for due reminders every tick
        self._check_reminders()

        # Check for due note reminders every tick
        self._check_note_reminders()


    def _check_tamper(self):
        """Check for config file tampering. Shuts down service if detected."""
        if not self._check_fingerprints:
            return
        try:
            changed = self._check_fingerprints()
            if changed:
                # Only the count here: _check_fingerprints already logged each file
                # (redacted in privacy mode)
                logger.critical("SECURITY: config files tampered - SHUTTING DOWN", extra={
                    "tampered_count": len(changed),
                    "action": "tamper_detected"
                })
                # Tell the owner before stopping, but never let the network delay the
                # stop: the send gets a hard deadline, and the stored alert is the
                # fallback (delivered after a manual restart)
                if self._memory:
                    try:
                        names = sorted(os.path.basename(p) for p in changed)
                        alert_id = self._memory.add_alert("tamper", detail=", ".join(names))
                        sender = threading.Thread(
                            target=self._send_tamper_alert_now, args=(alert_id, names), daemon=True
                        )
                        sender.start()
                        sender.join(timeout=_TAMPER_ALERT_DEADLINE)
                    except Exception as e:
                        logger.error("Could not record or send tamper alert", extra={"error": str(e)})
                # Give logs time to flush, then terminate entire process
                time.sleep(1)
                os._exit(78)  # EX_CONFIG - must use _exit to kill process, not just thread
        except Exception as e:
            logger.warning("Scheduler: tamper check failed", extra={"error": str(e)})

    def _send_tamper_alert_now(self, alert_id: int, names: list) -> None:
        """Send the tamper alert to the owner right away, before the service stops.

        Plain text and no translation: there is no time to wait for an LLM. The
        service does not restart by itself after a tamper stop (exit 78).
        """
        owner_id = self._policy_manager.get_owner_id() if self._policy_manager else None
        if not owner_id or not self._send_to_mesh:
            return
        text = (
            f"My spider senses are tingling. Some of my files just changed ({', '.join(names)}), "
            "so I'm shutting myself down to be safe. I stay off until someone restarts me."
        )
        tamper_id = _tamper_message_id(alert_id)
        success = self._send_to_mesh(
            recipient_id="owner",
            recipient_transport_id=owner_id,
            conversation=self._InboundConversation(type="direct", id=owner_id),
            text=text,
            reply_to=None,
            is_critical=True,
            kind="tamper",
            meta={"alert_ids": [alert_id]},
            message_id=tamper_id,
        )
        if not success:
            logger.warning("Tamper alert not sent; will go out after a restart", extra={"action": "alert_retry"})
            return
        # Counts as delivered only once sent (a legacy mesh answers "ok" once sent: now)
        self._run_sent_actions(tamper_id)

    def _cleanup_nonces(self):
        """Cleanup expired nonces from the replay protection store."""
        if self._nonce_store:
            try:
                deleted = self._nonce_store.cleanup_expired()
                if deleted > 0:
                    logger.info("Scheduler: cleaned up expired nonces", extra={"count": deleted})
            except Exception as e:
                logger.warning("Scheduler: nonce cleanup failed", extra={"error": str(e)})

    def _cleanup_send_cache(self):
        """Cleanup stale entries from send rate-limiting caches."""
        if self._cleanup_send_caches:
            try:
                self._cleanup_send_caches()
            except Exception as e:
                logger.warning("Scheduler: send cache cleanup failed", extra={"error": str(e)})

    def _check_fts_integrity(self):
        """Periodic check of FTS index integrity."""
        if not self._memory:
            return
        try:
            integrity = self._memory.check_fts_integrity()
            issues = [
                (name, status) for name, status in integrity.items()
                if not status.get("ok", False)
            ]
            if issues:
                for name, status in issues:
                    if "error" in status:
                        logger.warning("FTS index error", extra={
                            "index": name,
                            "error": status["error"]
                        })
                    else:
                        logger.warning("FTS index out of sync", extra={
                            "index": name,
                            "fts_count": status["fts_count"],
                            "main_count": status["main_count"]
                        })
            else:
                logger.debug("Scheduler: FTS integrity check passed")
        except Exception as e:
            logger.warning("Scheduler: FTS integrity check failed", extra={"error": str(e)})

    def _check_ingestion(self):
        """Check for pending knowledge files to ingest."""
        if not self._run_auto_ingestion or not self._memory:
            return
        try:
            self._run_auto_ingestion(self._memory)
        except Exception as e:
            logger.warning("Scheduler: auto-ingestion failed", extra={"error": str(e)})

    def _check_config_sync(self):
        """Check if config needs to be pushed to mesh."""
        if not self._config_push_client:
            return
        try:
            # First check: did local config change?
            if self._config_push_client.needs_push():
                logger.info("Scheduler: local config changed, pushing to mesh", extra={"action": "config_push"})
                success, result = self._config_push_client.push_config()
                if success:
                    logger.info("Scheduler: config push successful", extra={"config_hash": result[:16]})
                else:
                    logger.warning("Scheduler: config push failed", extra={"error": result})
                return  # Done for this tick

            # Second check: does mesh have what we expect?
            in_sync, reason = self._config_push_client.check_mesh_sync()
            if not in_sync:
                if reason == "mesh_unreachable":
                    logger.debug("Scheduler: mesh unreachable, will retry next tick", extra={"reason": reason})
                elif reason == "mesh_empty":
                    logger.info("Scheduler: mesh has no config (restart?), pushing...", extra={"reason": reason})
                    success, result = self._config_push_client.push_config(force=True)
                    if success:
                        logger.info("Scheduler: config push successful", extra={"config_hash": result[:16]})
                    else:
                        logger.warning("Scheduler: config push failed", extra={"error": result})
                elif reason == "mesh_drift":
                    logger.warning("Scheduler: mesh config drift detected, pushing fresh config...", extra={"reason": reason})
                    success, result = self._config_push_client.push_config(force=True)
                    if success:
                        logger.info("Scheduler: config push successful", extra={"config_hash": result[:16]})
                    else:
                        logger.warning("Scheduler: config push failed", extra={"error": result})
        except Exception as e:
            logger.warning("Scheduler: config sync check failed", extra={"error": str(e)})

    def _check_hmac_rotation(self):
        """Check if HMAC rotation is due (weekly)."""
        if not self._hmac_rotator:
            return
        try:
            if self._hmac_rotator.should_rotate():
                logger.info("Scheduler: HMAC rotation due, rotating...", extra={"action": "hmac_rotation"})
                success, result = self._hmac_rotator.rotate(use_grace_period=True)
                if success:
                    logger.info("Scheduler: HMAC rotation successful", extra={"action": "hmac_rotation", "status": "success"})
                else:
                    logger.warning("Scheduler: HMAC rotation failed", extra={"action": "hmac_rotation", "error": result})
        except Exception as e:
            logger.warning("Scheduler: HMAC rotation check failed", extra={"error": str(e)})

    def _is_conversation_quiet(self, conversation_id: str, now: datetime) -> bool:
        """Return True if the conversation has been silent long enough for daily tasks."""
        if not self._wind_orchestrator:
            return True
        config = self._wind_orchestrator.config
        threshold_s = config.daily_tasks_silence_minutes * 60
        state = self._wind_orchestrator.state_manager.get_state(conversation_id)
        if state and state.last_user_interaction_at:
            elapsed = (now - state.last_user_interaction_at).total_seconds()
            if elapsed < threshold_s:
                logger.debug("Daily tasks deferred: conversation recently active", extra={
                    "conversation_id": conversation_id,
                    "elapsed_minutes": round(elapsed / 60, 1),
                    "required_minutes": config.daily_tasks_silence_minutes,
                })
                return False
        return True

    def _should_run_daily_tasks_for(self, conversation_id: str, now: datetime, tz=None) -> bool:
        """Check if end-of-day tasks should run for this conversation on this tick."""
        if not self._wind_orchestrator:
            return False
        config = self._wind_orchestrator.config
        if tz is None:
            tz = self._get_conversation_tz(conversation_id)
        local_now = now.astimezone(tz)

        # Clock-time gate: must be at or past end_of_day_time
        current_minutes = local_now.hour * 60 + local_now.minute
        if current_minutes < config.end_of_day_time:
            return False

        # Day gate: must be a new shifted day since last run (3h shift matches 03:00 default)
        state = self._wind_orchestrator.state_manager.get_state(conversation_id)
        if state and state.last_daily_tasks_at:
            last_local = state.last_daily_tasks_at.astimezone(tz)
            last_shifted_date = (last_local - timedelta(hours=3)).date()
            now_shifted_date = (local_now - timedelta(hours=3)).date()
            if now_shifted_date <= last_shifted_date:
                return False

        # Silence gate
        return self._is_conversation_quiet(conversation_id, now)

    def _should_run_global_tasks(self, now: datetime) -> bool:
        """Return True if global daily tasks should run today (once per calendar day)."""
        if not self._wind_orchestrator:
            return False  # No config to determine end_of_day_time
        from zoneinfo import ZoneInfo
        config = self._wind_orchestrator.config
        tz = ZoneInfo("UTC")
        local_now = now.astimezone(tz)
        current_minutes = local_now.hour * 60 + local_now.minute
        if current_minutes < config.end_of_day_time:
            return False
        today_str = local_now.strftime("%Y-%m-%d")
        return self._last_global_tasks_date != today_str

    def _run_daily_tasks_for(self, conversation_id: str, now: datetime, tz=None) -> None:
        """Run end-of-day tasks for a single conversation."""
        logger.info("Running end-of-day tasks", extra={
            "conversation_id": conversation_id,
            "action": "daily_tasks_start",
        })
        try:
            self._wind_orchestrator._record_quiet_sample_for(conversation_id, now)
        except Exception as e:
            logger.warning("Daily tasks: quiet sample recording failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })
        try:
            self._wind_orchestrator.deduplicate_topics_for(conversation_id)
        except Exception as e:
            logger.warning("Daily tasks: topic dedup failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })
        try:
            self._wind_orchestrator.mine_emotional_depth_for(conversation_id)
        except Exception as e:
            logger.warning("Daily tasks: emotional mining failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })
        try:
            self._wind_orchestrator.state_manager.rollup_mood(conversation_id)
        except Exception as e:
            logger.warning("Daily tasks: mood rollup failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })
        try:
            self._wind_orchestrator.feedback_manager.apply_daily_decay(conversation_id)
        except Exception as e:
            logger.warning("Daily tasks: feedback decay failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })
        # Skip topic decay if user has been silent more than 2 days — no point penalising
        # topics when the user isn't around, and it leaves room for the wake-up procedure.
        state = self._wind_orchestrator.state_manager.get_state(conversation_id)
        silence_days = 0.0
        if state and state.last_user_interaction_at:
            silence_days = (now - state.last_user_interaction_at).total_seconds() / 86400
        decay_allowed = silence_days < 2
        if decay_allowed:
            try:
                # Topic priority decay + affinity protection — runs last so dedup and mining are settled
                base_pts = getattr(self._wind_orchestrator.config, 'topic_priority_decay_points', 4)
                ref_count = getattr(self._wind_orchestrator.config, 'topic_priority_decay_reference', 8)
                decayed_points = self._wind_orchestrator.topic_manager.apply_priority_decay(
                    conversation_id, base_pts, ref_count
                )
                affinity_factor = getattr(self._wind_orchestrator.config, 'topic_priority_affinity_factor', 0.5)
                undertaker_threshold = getattr(self._wind_orchestrator.config, 'topic_priority_undertaker_release_threshold', 0.5)
                self._wind_orchestrator.topic_manager.apply_affinity_protection(
                    conversation_id, decayed_points, self._wind_orchestrator.feedback_manager,
                    affinity_factor, undertaker_threshold
                )
            except Exception as e:
                logger.warning("Daily tasks: topic priority decay failed", extra={
                    "conversation_id": conversation_id, "error": str(e),
                })
        self._wind_orchestrator.state_manager.update_state(
            conversation_id,
            last_daily_tasks_at=now,
            morning_message_sent=False,
        )
        logger.info("End-of-day tasks complete", extra={
            "conversation_id": conversation_id,
            "action": "daily_tasks_done",
        })

    def _should_run_wakeup_for(self, conversation_id: str, now: datetime) -> bool:
        """Return True if this conversation has been silent long enough to warrant a wake-up."""
        if not self._wind_orchestrator:
            return False
        config = self._wind_orchestrator.config
        state = self._wind_orchestrator.state_manager.get_state(conversation_id)
        if not state or not state.last_user_interaction_at:
            return False
        # Already woken up in this silence gap
        if state.last_wakeup_at and state.last_wakeup_at > state.last_user_interaction_at:
            return False
        floor_s = getattr(config, 'wakeup_floor_hours', 72.0) * 3600
        cap_s = getattr(config, 'wakeup_cap_hours', 96.0) * 3600
        multiplier = getattr(config, 'wakeup_ema_multiplier', 3.0)
        ema_threshold = (state.convo_gap_ema_seconds or 0) * multiplier
        threshold_s = max(floor_s, min(cap_s, ema_threshold))
        current_silence = (now - state.last_user_interaction_at).total_seconds()
        return current_silence >= threshold_s

    def _run_wakeup_for(self, conversation_id: str, now: datetime, tz=None) -> None:
        """Run the wake-up procedure for a conversation returning from long silence."""
        logger.info("Running wake-up procedure", extra={
            "conversation_id": conversation_id,
            "action": "wakeup_start",
        })
        state = self._wind_orchestrator.state_manager.get_state(conversation_id)
        pause_start = state.last_user_interaction_at if state else None

        # Step 1: Compact context
        try:
            self._compact_before_wind(conversation_id)
        except Exception as e:
            logger.warning("Wake-up: context compaction failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })

        # Step 2: Purge expired facts
        try:
            if self._memory:
                self._memory.purge_expired_facts(conversation_id)
        except Exception as e:
            logger.warning("Wake-up: fact purge failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })

        # Step 3: Inject gap marker into context
        try:
            if self._memory and pause_start:
                _tz = tz or self._get_conversation_tz(conversation_id)
                duration_days = max(1, int((now - pause_start).total_seconds() / 86400))
                start_str = pause_start.astimezone(_tz).strftime("%Y-%m-%d")
                end_str = now.astimezone(_tz).strftime("%Y-%m-%d")
                marker = f"[JOI-PAUSE duration={duration_days}d dates={start_str}\u2192{end_str}]"
                self._memory.store_summary(
                    summary_type="pause_marker",
                    period_start=int(pause_start.timestamp() * 1000),
                    period_end=int(now.timestamp() * 1000),
                    summary_text=marker,
                    conversation_id=conversation_id,
                )
        except Exception as e:
            logger.warning("Wake-up: gap marker injection failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })

        # Step 4: Schedule proactive re-engagement + reset impulse
        try:
            wakeup_send_at = self._compute_wakeup_send_at(
                self._wind_orchestrator.config, state, now, tz=tz
            )
            self._wind_orchestrator.state_manager.update_state(
                conversation_id,
                accumulated_impulse=0.0,
                last_wakeup_at=now,
                wakeup_send_at=wakeup_send_at,
            )
            logger.info("Wake-up: proactive scheduled", extra={
                "conversation_id": conversation_id,
                "wakeup_send_at": wakeup_send_at.isoformat(),
            })
        except Exception as e:
            logger.warning("Wake-up: scheduling failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })

        logger.info("Wake-up procedure complete", extra={
            "conversation_id": conversation_id,
            "action": "wakeup_done",
        })

    def _compute_wakeup_send_at(self, config, state, now: datetime, tz=None) -> datetime:
        """Return a random UTC datetime in the next full non-quiet window (always tomorrow's)."""
        if tz is None:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo("UTC")
        local_now = now.astimezone(tz)
        today_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        tomorrow_midnight = today_midnight + timedelta(days=1)

        end_min = config.quiet_hours_end   # e.g. 420 = 07:00
        start_min = (
            state.learned_quiet_start_minutes
            if state and state.learned_quiet_start_minutes is not None
            else config.quiet_hours_start   # e.g. 1380 = 23:00
        )

        window_start = tomorrow_midnight + timedelta(minutes=end_min)
        window_end   = tomorrow_midnight + timedelta(minutes=start_min)

        # Guard: unusual config where quiet window leaves no non-quiet time
        if window_end <= window_start:
            return window_start.astimezone(timezone.utc)

        window_seconds = (window_end - window_start).total_seconds()
        offset = random.uniform(0, window_seconds)
        return (window_start + timedelta(seconds=offset)).astimezone(timezone.utc)

    def _should_send_wakeup_for(self, conversation_id: str, now: datetime, tz=None) -> bool:
        """Return True if the scheduled wake-up proactive is due and outside quiet hours."""
        if not self._wind_orchestrator:
            return False
        state = self._wind_orchestrator.state_manager.get_state(conversation_id)
        if not state or not state.wakeup_send_at:
            return False
        if now < state.wakeup_send_at:
            return False
        if self._mesh_offline():
            return False  # stays scheduled; goes out once mesh is back
        if self._memory and self._memory.has_wind_in_flight(conversation_id):
            return False  # the last Wind/wake-up message is still on its way
        return not self._in_quiet_hours(conversation_id, now, tz)

    def _in_quiet_hours(self, conversation_id: str, now: datetime, tz=None) -> bool:
        """True if now is inside the conversation's quiet hours (learned start when known).

        Replicates the ImpulseEngine check, which is not accessible here.
        """
        config = self._wind_orchestrator.config
        state = self._wind_orchestrator.state_manager.get_state(conversation_id)
        if tz is None:
            tz = self._get_conversation_tz(conversation_id)
        local = now.astimezone(tz)
        current = local.hour * 60 + local.minute
        start = (
            state.learned_quiet_start_minutes
            if state and state.learned_quiet_start_minutes is not None
            else config.quiet_hours_start
        )
        end = config.quiet_hours_end
        return (current >= start or current < end) if start > end else (start <= current < end)

    def _deliver_alerts(self) -> None:
        """Send pending alerts as a message of Joi's own (owner unless set otherwise).

        Highest priority: ignores quiet hours and Wind snooze and bypasses the
        outbound rate limit. The text is generated once and reused if the send has
        to be retried. Logs kinds only, never the text.
        """
        if not self._memory or not self._generate_alert_message:
            return
        if self._mesh_offline():
            return  # alerts stay pending until mesh is back
        alerts = self._filter_alerts_in_flight(self._memory.get_pending_alerts())
        if not alerts:
            return
        owner_id = self._policy_manager.get_owner_id() if self._policy_manager else None

        by_target: dict = {}
        for alert in alerts:
            target = alert["conversation_id"] or owner_id
            if target:
                by_target.setdefault(target, []).append(alert)

        for conversation_id, batch in by_target.items():
            ids = [a["id"] for a in batch]
            text = batch[0]["message_text"] if all(a["message_text"] for a in batch) else None
            if text is None:
                text = self._generate_alert_message(conversation_id, batch)
                self._memory.set_alert_message(ids, text)

            conv_type = "direct" if conversation_id.startswith("+") else "group"
            conversation = self._InboundConversation(type=conv_type, id=conversation_id)
            original_en = text
            text = self._translate_if_needed(text, conversation_id)
            send_id = str(uuid.uuid4())
            success = self._send_to_mesh(
                recipient_id="owner" if conversation_id == owner_id else conversation_id,
                recipient_transport_id=conversation_id,
                conversation=conversation,
                text=text,
                reply_to=None,
                is_critical=True,
                kind="alert",
                meta={"alert_ids": ids, "original_en": original_en},
                message_id=send_id,
            )
            kinds = sorted({a["kind"] for a in batch})
            if not success:
                logger.warning("Alert send failed, will retry", extra={"kinds": kinds, "action": "alert_retry"})
                continue
            # Delivered only once sent: a queued/unsent copy stays in flight (the outbox owns
            # the retry) and its sent push runs the same action. A legacy mesh is sent now.
            self._run_sent_actions(send_id)

    def _filter_alerts_in_flight(self, alerts: list) -> list:
        """The pending alerts that need a (new) copy; the rest already have one on its way.

        Looks at the outbox rows that carry each alert id (meta.alert_ids). A row unsent/queued/
        stalled, or sent but not yet claimed, is in flight: skip. A claimed sent row has run its
        action, so the alert is not pending any more. A dropped row (no mesh "up" resent it) is
        moved to failed first, and only if that move applied does the alert get a fresh copy:
        if the "up" pass claimed it first the move is refused and its resend decides. A failed
        row means send again. Resent rows are ignored: their replacement carries the same ids.
        """
        if not alerts:
            return alerts
        by_alert: dict = {}
        for row in self._memory.get_alert_outbox():
            for aid in (row["meta"] or {}).get("alert_ids") or []:
                by_alert.setdefault(aid, []).append(row)
        need = []
        for alert in alerts:
            rows = by_alert.get(alert["id"], [])
            if any(r["state"] in ("unsent", "queued", "stalled")
                   or (r["state"] in ("sent", "delivered", "read") and r.get("sent_handled_at") is None)
                   for r in rows):
                continue
            skip = False
            for r in rows:
                if r["state"] == "dropped":
                    after = self._memory.set_outbox_state(r["message_id"], "failed")
                    if after is None or after["state"] != "failed":
                        skip = True  # the "up" pass claimed it: its resend decides
                        break
            if skip:
                continue
            need.append(alert)
        return need

    def on_outbox_state(self, row: dict, state: str) -> None:
        """Called by the status endpoint (FastAPI threadpool) for every push while a row is sent/delivered/read.

        Only queues the message_id of a Wind/wake-up/alert/back-online row: its "sent" actions
        run on the scheduler thread in the next tick (_handle_sent_outbox), or earlier if the user
        writes first (record_sent_for_conversation). Duplicates are normal (receipts, mesh
        retries); the claim runs them once.
        """
        if row.get("kind") in _SENT_ACTION_KINDS and row.get("state") in ("sent", "delivered", "read"):
            self._sent_outbox_ids.put(row["message_id"])

    def _handle_sent_outbox(self) -> None:
        """Each tick: run the "sent" actions of every row queued by on_outbox_state."""
        while True:
            try:
                message_id = self._sent_outbox_ids.get_nowait()
            except queue.Empty:
                return
            self._run_sent_actions(message_id)

    def record_sent_for_conversation(self, conversation_id: str) -> int:
        """Record this conversation's Wind/wake-up and "I'm back"/"I was offline" messages mesh
        reported sent but not recorded yet.

        Called by the inbound path before a user message is handled, so a reply that arrives
        before the next tick finds the message in history (and a Wind topic awaiting a response).
        The lock waits for a drain already running the same row; the claim keeps it once.
        Returns how many messages it recorded.
        """
        if not self._memory:
            return 0
        recorded = 0
        with self._sent_actions_lock:
            try:
                rows = (self._memory.get_unrecorded_sent(conversation_id)
                        + self._memory.get_unrecorded_notices(conversation_id))
            except _DB_ERRORS as e:
                handle_db_error(e, "outbox_sent_lookup_db_fail")
                return 0
            for row in rows:
                if self._run_sent_actions(row["message_id"]):
                    recorded += 1
        if recorded:
            logger.info("Outbox: sent messages recorded before the reply", extra={
                "count": recorded, "action": "outbox_sent_recorded_on_inbound",
            })
        return recorded

    def _run_sent_actions(self, message_id: str) -> bool:
        """Record a Wind/wake-up/alert/back-online message as sent, once: only the caller that wins
        the claim runs it.

        Runs on the scheduler thread (drain, legacy "ok" at the send) and on the inbound path
        (record_sent_for_conversation), under _sent_actions_lock. The first arrival at sent,
        delivered or read wins (a receipt can overtake the sent push; a late sent after dropped
        counts too). A lock is waited out (db_wait_on_lock): a record skipped once its claim is taken
        would never be retried. Any other DB error stops Joi (handle_db_error, exit 78: a half-written
        record with the claim taken must not go unnoticed); any other error is logged and not retried,
        the claim is already taken. Logs ids only. True when this call recorded the message.
        """
        if not self._memory:
            return False
        with self._sent_actions_lock, db_wait_on_lock():
            kind = None
            try:
                row = self._memory.get_outbox(message_id)
                if row is None or row["kind"] not in _SENT_ACTION_KINDS:
                    return False
                kind = row["kind"]
                if not self._memory.claim_sent_actions(message_id, int(time.time() * 1000)):
                    return False
                if kind == "wind":
                    self._on_wind_sent(row)
                elif kind in ("alert", "tamper"):
                    self._on_alert_sent(row)
                elif kind in _BACK_ONLINE_PREFIXES:
                    self._on_back_online_sent(row)
                else:
                    self._on_wakeup_sent(row)
            except _DB_ERRORS as e:
                handle_db_error(e, "outbox_sent_actions_db_fail", message_id=message_id, kind=kind)
                return False
            except Exception as e:
                logger.error("Outbox: sent actions failed, not retried", extra={
                    "message_id": message_id, "kind": kind, "error_type": type(e).__name__,
                    "action": "outbox_sent_actions_failed",
                })
                return False
        logger.info("Outbox: message recorded as sent", extra={
            "message_id": message_id, "kind": row["kind"], "state": row["state"], "action": "outbox_sent_recorded",
        })
        return True

    @staticmethod
    def _sent_at_ms(row: dict) -> int:
        """When the message went out: Signal's timestamp from mesh's sent push, else the queue time."""
        ts = row.get("signal_timestamp")
        return ts if isinstance(ts, int) and ts > 0 else row["created_at"]

    def _on_alert_sent(self, row: dict) -> None:
        """An alert/tamper message reached sent: now it counts as delivered and goes into the history."""
        meta = row["meta"] or {}
        self._memory.mark_alerts_delivered(list(meta.get("alert_ids") or []))
        msg_id = str(uuid.uuid4())
        self._memory.store_message(
            message_id=msg_id,
            direction="outbound",
            content_type="text",
            content_text=f"[JOI-ALERT] {row['text']}",
            timestamp=self._sent_at_ms(row),
            conversation_id=row["conversation_id"],
        )
        original_en = meta.get("original_en")
        if original_en and original_en != row["text"]:
            self._memory.update_translated_text(msg_id, f"[JOI-ALERT] {original_en}")
        logger.info("Alert delivered", extra={
            "kind": row["kind"], "count": len(meta.get("alert_ids") or []), "action": "alert_delivered",
        })

    def _on_back_online_sent(self, row: dict) -> None:
        """An "I'm back" / "I was offline" message reached sent: now it goes into that conversation's history."""
        prefix = _BACK_ONLINE_PREFIXES[row["kind"]]
        msg_id = str(uuid.uuid4())
        self._memory.store_message(
            message_id=msg_id,
            direction="outbound",
            content_type="text",
            content_text=prefix + row["text"],
            timestamp=self._sent_at_ms(row),
            conversation_id=row["conversation_id"],
        )
        original_en = (row["meta"] or {}).get("original_en")
        if original_en and original_en != row["text"]:
            self._memory.update_translated_text(msg_id, prefix + original_en)

    def _on_wind_sent(self, row: dict) -> None:
        """A Wind message reached sent: what _check_wind_impulse did right after a successful send."""
        conv_id = row["conversation_id"]
        meta = row["meta"]
        message_text = row["text"]
        original_en = meta.get("original_en", message_text)
        # read everything first, so a broken row fails before anything is written
        topic_id = meta["topic_id"]
        score = meta["impulse_score"]
        accumulated_impulse = meta["accumulated_impulse"]
        threshold_offset = meta["threshold_offset"]
        threshold = meta["threshold"]
        topic = self._wind_orchestrator.topic_manager.get_topic_by_id(topic_id)

        # Generate message_id for tracking
        message_id = str(uuid.uuid4())

        # Store outbound message in memory first
        self._memory.store_message(
            message_id=message_id,
            direction="outbound",
            content_type="text",
            content_text=f"[JOI-WIND] {message_text}",
            timestamp=self._sent_at_ms(row),
            conversation_id=conv_id,
        )

        # Store English original for LLM context
        if message_text != original_en:
            self._memory.update_translated_text(message_id, f"[JOI-WIND] {original_en}")

        if topic is not None:
            # Record successful send with message_id for engagement tracking
            self._wind_orchestrator.record_proactive_sent(
                conversation_id=conv_id,
                topic=topic,
                impulse_score=score,
                message_text=message_text,
                message_id=message_id,
                accumulated_impulse=accumulated_impulse,
                threshold_offset=threshold_offset,
                threshold=threshold,
            )
        else:
            # Topic deleted while the message was on its way: still count the proactive
            # (cooldown, daily cap, unanswered streak), there is no topic left to mark
            logger.warning("Wind: topic gone before the message was sent", extra={
                "message_id": row["message_id"], "topic_id": topic_id, "action": "wind_sent_topic_gone",
            })
            self._wind_orchestrator.state_manager.record_proactive_sent(conv_id)

        # Acknowledge any pending shh-resume notice (delivered by Task 3 injection).
        self._ack_snooze_resume(conv_id)

        # Mark this calendar day's first-of-day Wind as used; the read-side
        # auto-resets across calendar days, end-of-day reset clears within day.
        self._wind_orchestrator.state_manager.update_state(
            conv_id,
            morning_message_sent=True,
        )

    def _on_wakeup_sent(self, row: dict) -> None:
        """A wake-up message reached sent: what _send_wakeup_proactive did right after a successful send."""
        conversation_id = row["conversation_id"]
        message_text = row["text"]
        original_en = row["meta"].get("original_en", message_text)
        sent_ms = self._sent_at_ms(row)
        sent_at = datetime.fromtimestamp(sent_ms / 1000, tz=timezone.utc)

        msg_id = str(uuid.uuid4())
        self._memory.store_message(
            message_id=msg_id,
            direction="outbound",
            content_type="text",
            content_text=f"[JOI-WAKEUP] {message_text}",
            timestamp=sent_ms,
            conversation_id=conversation_id,
        )
        if message_text != original_en:
            self._memory.update_translated_text(msg_id, f"[JOI-WAKEUP] {original_en}")

        # Deliberately does NOT update proactive_fire_times — wake-up is a one-time special
        # event per silence gap, not a regular Wind proactive, so it should not count toward
        # fatigue or the rolling daily cap.
        self._wind_orchestrator.state_manager.update_state(
            conversation_id,
            wakeup_send_at=None,
            last_proactive_sent_at=sent_at,
            last_outbound_at=sent_at,
        )
        self._ack_snooze_resume(conversation_id)
        self._wind_orchestrator.state_manager.update_state(
            conversation_id,
            morning_message_sent=True,
        )

    def _retry_unsent_outbox(self) -> None:
        """Each tick: drop rows silent in flight, then re-post young unsent rows (same id).

        queued/stalled rows not updated for 20 min become dropped (a late sent is still
        accepted). unsent rows younger than 30 min are re-posted with the same message_id so
        mesh can dedupe; older ones become dropped and are resent by mesh's next "up".
        Wind/wake-up rows are never re-posted. Nor is a tamper row: Joi stops right after writing
        it, so one seen here is from a process that stopped, and its text speaks of that stop as
        happening now; it becomes failed, and the pending tamper alert goes out in past tense
        (_deliver_alerts). Stops at the first re-post mesh still does not
        take, so an unreachable mesh costs one attempt per tick. While mesh is offline nothing is
        re-posted (the drop rules still run). Logs ids and counts only.
        """
        if not self._memory or not self._send_to_mesh:
            return
        offline = self._mesh_offline()
        now_ms = int(time.time() * 1000)
        stale = self._memory.drop_stale_in_flight(now_ms - _IN_FLIGHT_GIVE_UP_MINUTES * 60 * 1000)
        if stale:
            logger.warning("Outbox: in-flight messages silent too long, marked dropped", extra={
                "count": stale, "action": "outbox_drop_stale",
            })
        retry_since = now_ms - _UNSENT_RETRY_MINUTES * 60 * 1000
        for row in self._memory.get_outbox_in_states(["unsent"]):
            message_id, kind = row["message_id"], row["kind"]
            if kind == "tamper":
                after = self._memory.set_outbox_state(message_id, "failed")
                if after is not None and after["state"] == "failed":
                    logger.warning("Outbox: tamper alert from before the stop never re-posted, marked failed", extra={
                        "message_id": message_id, "action": "outbox_tamper_failed",
                    })
                continue
            if row["created_at"] < retry_since:
                after = self._memory.set_outbox_state(message_id, "dropped")
                if after is not None and after["state"] == "dropped":
                    logger.warning("Outbox: unsent too long, marked dropped", extra={
                        "message_id": message_id, "kind": kind, "action": "outbox_unsent_dropped",
                    })
                continue
            if kind in ("wind", "wakeup") or offline:
                continue
            self._send_to_mesh(
                recipient_id=row["recipient_id"],
                recipient_transport_id=row["recipient_transport_id"],
                conversation=self._InboundConversation(type=row["conv_type"], id=row["conversation_id"]),
                text=row["text"],
                reply_to=row["reply_to"],
                is_critical=kind in ("alert", "tamper"),
                kind=kind,
                meta=row["meta"],
                message_id=message_id,
            )
            after = self._memory.get_outbox(message_id)
            state = after["state"] if after else None
            logger.info("Outbox: unsent message re-posted", extra={
                "message_id": message_id, "kind": kind, "state": state, "action": "outbox_retry",
            })
            if state == "unsent":
                break  # mesh still not taking messages: try the rest next tick

    def _send_wakeup_proactive(self, conversation_id: str, now: datetime, tz=None) -> None:
        """Send the scheduled proactive re-engagement message after long silence."""
        logger.info("Sending wake-up proactive", extra={
            "conversation_id": conversation_id,
            "action": "wakeup_proactive_send",
        })
        state = self._wind_orchestrator.state_manager.get_state(conversation_id)
        pause_start = state.last_user_interaction_at if state else None

        duration_days = max(1, int((now - pause_start).total_seconds() / 86400)) if pause_start else 1
        user_mood = None
        if state and state.user_mood_state and state.user_mood_state != "neutral":
            user_mood = f"{state.user_mood_state} (intensity {state.user_mood_intensity:.1f})"

        try:
            if self._message_queue:
                message_text = self._message_queue.enqueue(
                    message_id=f"wakeup-{conversation_id}-{int(time.time())}",
                    handler=lambda msg, _d=duration_days, _m=user_mood, _c=conversation_id: (
                        self._generate_proactive_message(
                            topic_title=f"Reconnect after {_d}-day absence",
                            topic_content=None,
                            conversation_id=_c,
                            topic_type="wakeup",
                            emotional_context=_m,
                        )
                    ),
                    is_owner=False,
                    timeout=600.0,
                )
            else:
                message_text = self._generate_proactive_message(
                    topic_title=f"Reconnect after {duration_days}-day absence",
                    topic_content=None,
                    conversation_id=conversation_id,
                    topic_type="wakeup",
                    emotional_context=user_mood,
                )
        except Exception as e:
            logger.warning("Wake-up proactive: generation failed", extra={
                "conversation_id": conversation_id, "error": str(e),
            })
            self._wind_orchestrator.state_manager.update_state(
                conversation_id, wakeup_send_at=None
            )
            return

        if not message_text:
            self._wind_orchestrator.state_manager.update_state(
                conversation_id, wakeup_send_at=None
            )
            return

        is_group = not conversation_id.startswith("+")
        conv_type = "group" if is_group else "direct"
        conversation = self._InboundConversation(type=conv_type, id=conversation_id)

        # Translate outbound if needed
        original_en = message_text
        message_text = self._translate_if_needed(message_text, conversation_id)

        # Nothing is recorded here: a queued wake-up stays scheduled until mesh reports it sent
        # (_on_wakeup_sent); while it is queued, _should_send_wakeup_for holds the next one back
        message_id = uuid.uuid4().hex
        success = self._send_to_mesh(
            recipient_id="owner",
            recipient_transport_id=conversation_id,
            conversation=conversation,
            text=message_text,
            reply_to=None,
            is_critical=False,
            kind="wakeup",
            meta={"base_text": message_text, "original_en": original_en},
            message_id=message_id,
        )
        if success:
            self._run_sent_actions(message_id)  # a legacy mesh answers "ok" once sent: record now
        else:
            # Mesh did not take it (dropped, failed or rate limited): give this wake-up up as
            # before, but record nothing else (it was not sent)
            self._wind_orchestrator.state_manager.update_state(conversation_id, wakeup_send_at=None)

        logger.info("Wake-up proactive sent", extra={
            "conversation_id": conversation_id,
            "message_id": message_id,
            "action": "wakeup_proactive_done",
            "success": success,
        })

    def _ack_snooze_resume(self, conversation_id: str) -> None:
        """Clear the pending shh-resume flag after a successful proactive send.

        Safe to call unconditionally on every successful proactive send. If the
        flag was True at generation time, the resume notice was injected into
        the proactive message (server.py: _generate_proactive_message); calling
        this after a successful mesh send marks the notice as delivered.
        If the flag was already False, this is a no-op write.

        See the plan, Task 4.
        """
        self._wind_orchestrator.state_manager.update_state(
            conversation_id,
            wind_snooze_resume_pending=False,
        )

    def _run_global_daily_tasks(self, now: datetime) -> None:
        """Run global daily maintenance tasks (once per calendar day, in-memory gate)."""
        from zoneinfo import ZoneInfo
        today_str = now.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d")
        self._last_global_tasks_date = today_str
        if self._memory:
            self._memory.set_state("last_global_tasks_date", today_str)
        logger.info("Running global daily tasks", extra={"action": "global_daily_tasks_start"})
        self._check_hmac_rotation()
        self._purge_old_reminders()
        self._purge_old_messages()
        if self._memory:
            try:
                self._memory.purge_old_quiet_samples(keep_days=60)
            except Exception as e:
                logger.warning("Global daily tasks: quiet samples purge failed", extra={"error": str(e)})
            try:
                cutoff_ms = int(now.timestamp() * 1000) - _OUTBOX_RETENTION_DAYS * 86400 * 1000
                purged = self._memory.purge_outbox(cutoff_ms)
                if purged:
                    logger.info("Purged old outbox rows", extra={"count": purged, "action": "purge_outbox"})
            except Exception as e:
                logger.warning("Global daily tasks: outbox purge failed", extra={"error": str(e)})
        try:
            deleted = self._wind_orchestrator.decision_logger.cleanup_old_logs(days=30)
            if deleted:
                logger.info("Purged old Wind decision logs", extra={"count": deleted, "action": "purge_wind_logs"})
        except Exception as e:
            logger.warning("Global daily tasks: Wind decision log purge failed", extra={"error": str(e)})
        logger.info("Global daily tasks complete", extra={"action": "global_daily_tasks_done"})

    def _purge_old_messages(self):
        """Hard-delete fully-processed messages older than JOI_MESSAGE_RETENTION_DAYS (0=disabled)."""
        raw = int(os.getenv("JOI_MESSAGE_RETENTION_DAYS", "0"))
        retention_days = 0 if raw <= 0 else min(90, raw)
        if not retention_days:
            return
        cutoff_ms = int((time.time() - retention_days * 86400) * 1000)
        try:
            deleted = self._memory.delete_processed_messages_before(cutoff_ms)
            if deleted:
                logger.info(
                    "Purged old messages",
                    extra={"count": deleted, "retention_days": retention_days, "action": "purge_old_messages"},
                )
        except Exception as e:
            logger.warning("Scheduler: message purge failed", extra={"error": str(e)})

    def _purge_old_reminders(self):
        """Purge terminal reminders older than JOI_REMINDER_RETENTION_DAYS (default 180, 0=disabled)."""
        if not self._reminder_manager:
            return
        retention = int(os.getenv("JOI_REMINDER_RETENTION_DAYS", "180"))
        try:
            self._reminder_manager.purge_old(retention)
        except Exception as e:
            logger.warning("Scheduler: reminder purge failed", extra={"error": str(e)})

    def _refresh_membership(self):
        """Refresh group membership cache (only if feature is active)."""
        if not self._membership_cache:
            return
        try:
            # membership_cache.refresh() internally checks if it should be active
            if self._membership_cache.refresh():
                logger.debug("Scheduler: membership cache refreshed")
        except Exception as e:
            logger.warning("Scheduler: membership refresh failed", extra={"error": str(e)})

    def _check_wind_impulse(self):
        """Check Wind proactive messaging impulse for all eligible conversations."""
        if not self._wind_orchestrator or not self._get_wind_config:
            return
        try:
            # Update config from policy manager (in case it changed)
            self._wind_orchestrator.update_config(self._get_wind_config())

            # Messages that reached sent since the drain: record them before Wind decides, so
            # the in-flight gate, cooldown and topic state are current
            for conv_id in (self._wind_orchestrator.config.allowlist or []):
                self.record_sent_for_conversation(conv_id)

            # Run Wind tick - returns list of (conv_id, should_send, skip_reason, topic, score,
            #                                    accumulated_impulse, threshold_offset, threshold)
            # Note: tick() evaluates gates at tick time. The scheduler then does slow LLM generation
            # before sending. This means user activity that arrives during generation is not re-checked
            # here — this is intentional (natural timing feel). The silence gate in impulse.py is the
            # authoritative guard; the occasional overlap adds serendipity to Wind's timing.
            # While mesh is offline, Wind's internal work runs but every conversation is skipped
            # (mesh_offline) before its impulse check: nothing is generated or sent
            results = self._wind_orchestrator.tick(mesh_online=not self._mesh_offline())

            # Process any conversations that should receive proactive messages
            for conv_id, should_send, skip_reason, topic, score, accumulated_impulse, threshold_offset, threshold in results:
                if not should_send or not topic:
                    continue

                # Compact context before sending to ensure clean context when user replies
                self._compact_before_wind(conv_id)

                # Generate proactive message (via MessageQueue so user messages get priority)
                try:
                    if self._message_queue:
                        message_text = self._message_queue.enqueue(
                            message_id=f"wind-{conv_id}-{int(time.time())}",
                            handler=lambda msg, _topic=topic, _conv_id=conv_id: self._generate_proactive_message(
                                topic_title=_topic.title,
                                topic_content=_topic.content,
                                conversation_id=_conv_id,
                                topic_type=_topic.topic_type,
                                emotional_context=_topic.emotional_context,
                            ),
                            is_owner=False,
                            timeout=600.0,
                        )
                    else:
                        message_text = self._generate_proactive_message(
                            topic_title=topic.title,
                            topic_content=topic.content,
                            conversation_id=conv_id,
                            topic_type=topic.topic_type,
                            emotional_context=topic.emotional_context,
                        )
                except Exception as e:
                    logger.warning("Wind: LLM generation failed", extra={"error": str(e), "conversation_id": conv_id})
                    continue

                if not message_text:
                    logger.warning("Wind: failed to generate message", extra={"conversation_id": conv_id})
                    continue

                # Determine conversation type (DMs start with +, groups are base64)
                is_group = not conv_id.startswith("+")
                conv_type = "group" if is_group else "direct"

                # Create conversation object for _send_to_mesh
                conversation = self._InboundConversation(type=conv_type, id=conv_id)

                # For DMs, recipient is the conversation_id (phone number)
                # For groups, we'd need to handle differently (not supported yet)
                if is_group:
                    logger.warning("Wind: group proactive sends not yet supported", extra={"conversation_id": conv_id})
                    continue

                recipient_id = "owner"  # Proactive sends go to allowlisted users
                recipient_transport_id = conv_id

                # Translate outbound if needed
                original_en = message_text
                message_text = self._translate_if_needed(message_text, conv_id)

                # Send the message. Nothing is recorded here: the message, record_proactive_sent,
                # the shh ack and the morning flag happen once mesh reports it sent
                # (_on_wind_sent); while it is queued, check_impulse_all skips it as in_flight
                outbox_id = uuid.uuid4().hex
                success = self._send_to_mesh(
                    recipient_id=recipient_id,
                    recipient_transport_id=recipient_transport_id,
                    conversation=conversation,
                    text=message_text,
                    reply_to=None,
                    is_critical=False,
                    kind="wind",
                    meta={
                        "base_text": message_text,
                        "original_en": original_en,
                        "topic_id": topic.id,
                        "impulse_score": score,
                        "accumulated_impulse": accumulated_impulse,
                        "threshold_offset": threshold_offset,
                        "threshold": threshold,
                    },
                    message_id=outbox_id,
                )

                if success:
                    self._run_sent_actions(outbox_id)  # a legacy mesh answers "ok" once sent: record now
                else:
                    logger.error("Wind: failed to send", extra={"conversation_id": conv_id})

            # Check for timed-out topics (no response within timeout period)
            self._wind_orchestrator.check_timeout_topics()

        except Exception as e:
            logger.warning("Scheduler: Wind impulse check failed", extra={"error": str(e)})

    def _check_reminders(self):
        """Check for due reminders and send them.

        One that fires 15 min or more after its due time (held while mesh was offline, or while
        Joi was down) carries the resend's label, counted from the due time at the pass's start.
        A recurring one that missed several occurrences fires once, for the latest (with its label);
        the older ones are skipped (logged as a count) and the next due time is the first future
        occurrence. Once sent, its records wait out a lock (db_wait_on_lock): a skipped mark_fired
        would send it again.
        """
        if not self._reminder_manager or not self._generate_reminder_message:
            return
        if self._mesh_offline():
            return  # due reminders stay pending and fire once mesh is back
        tick_ms = int(time.time() * 1000)
        try:
            due_reminders = self._reminder_manager.get_due()
        except Exception as e:
            logger.error("Scheduler: failed to fetch due reminders", extra={"error": str(e)}, exc_info=True)
            return

        for reminder in due_reminders:
            try:
                # Determine recurrence context for prompt
                is_recurring = bool(reminder.recurrence)
                # Recurring and missed more than once (downtime): only the latest occurrence fires
                interval = parse_recurrence_interval(reminder.recurrence) if reminder.recurrence else None
                due_at, skipped = reminder.due_at, 0
                if interval and due_at:
                    if due_at.tzinfo is None:
                        due_at = due_at.replace(tzinfo=timezone.utc)
                    due_at, skipped = latest_occurrence(
                        due_at, interval, datetime.fromtimestamp(tick_ms / 1000, timezone.utc))

                # Generate reminder message (via MessageQueue so user messages get priority)
                try:
                    if self._message_queue:
                        message_text = self._message_queue.enqueue(
                            message_id=f"reminder-{reminder.id}-{int(time.time())}",
                            handler=lambda msg, _r=reminder, _recurring=is_recurring: self._generate_reminder_message(
                                title=_r.title,
                                conversation_id=_r.conversation_id,
                                is_recurring=_recurring,
                                snooze_count=_r.snooze_count,
                            ),
                            is_owner=False,
                            timeout=600.0,
                        )
                    else:
                        message_text = self._generate_reminder_message(
                            title=reminder.title,
                            conversation_id=reminder.conversation_id,
                            is_recurring=is_recurring,
                            snooze_count=reminder.snooze_count,
                        )
                except Exception as e:
                    logger.warning("Reminder: LLM generation failed", extra={"error": str(e), "reminder_id": reminder.id})
                    continue  # Retry on next tick — don't mark fired for transient queue errors

                if not message_text:
                    logger.warning("Reminder: failed to generate message", extra={
                        "reminder_id": reminder.id,
                        "action": "reminder_generate_fail",
                    })
                    # Mark fired to avoid retrying forever
                    self._reminder_manager.mark_fired(reminder.id)
                    continue

                # Only DM sends for now
                is_group = not reminder.conversation_id.startswith("+")
                if is_group:
                    logger.warning("Reminder: group sends not yet supported", extra={
                        "reminder_id": reminder.id,
                    })
                    self._reminder_manager.mark_fired(reminder.id)
                    continue

                conv_type = "direct"
                conversation = self._InboundConversation(type=conv_type, id=reminder.conversation_id)

                # Translate outbound if needed
                original_en = message_text
                message_text = self._translate_if_needed(message_text, reminder.conversation_id)
                # Late (held by the offline gate or Joi's downtime): the resend's label; base_text stays
                # unlabelled and due_at_ms is kept, so a resend counts from the due time with one label
                label, due_local, due_ms = self._late_label("reminder", due_at, reminder.conversation_id, tick_ms)

                success = self._send_to_mesh(
                    recipient_id="owner",
                    recipient_transport_id=reminder.conversation_id,
                    conversation=conversation,
                    text=label + message_text,
                    reply_to=None,
                    is_critical=False,
                    kind="reminder",
                    meta={"due_local": due_local, "base_text": message_text, "due_at_ms": due_ms},
                )

                if success:
                    message_id = str(uuid.uuid4())

                    with db_wait_on_lock():
                        self._memory.store_message(
                            message_id=message_id,
                            direction="outbound",
                            content_type="text",
                            content_text=f"[JOI-REMINDER] {label}{message_text}",
                            timestamp=int(time.time() * 1000),
                            conversation_id=reminder.conversation_id,
                        )

                        if message_text != original_en:
                            self._memory.update_translated_text(message_id, f"[JOI-REMINDER] {label}{original_en}")

                        # Mark fired then reschedule if recurring: the first occurrence still to come
                        self._reminder_manager.mark_fired(reminder.id)
                        if interval and due_at:
                            self._reminder_manager.reschedule(
                                reminder.id, next_future_occurrence(due_at, interval, datetime.now(timezone.utc)))
                    if skipped:
                        logger.info("Reminder: older missed occurrences skipped", extra={
                            "reminder_id": reminder.id, "skipped": skipped, "action": "reminder_catch_up",
                        })

                    # If Wind fired recently, push cooldown so user has 30 min to reply
                    if self._wind_orchestrator:
                        state = self._wind_orchestrator.state_manager.get_state(reminder.conversation_id)
                        if state and state.last_proactive_sent_at:
                            elapsed_min = (datetime.now(timezone.utc) - state.last_proactive_sent_at).total_seconds() / 60
                            if elapsed_min < 30:
                                cooldown_min = self._wind_orchestrator.config.min_cooldown_minutes
                                self._wind_orchestrator.state_manager.update_state(
                                    reminder.conversation_id,
                                    last_proactive_sent_at=datetime.now(timezone.utc) - timedelta(minutes=cooldown_min - 30),
                                )

                    logger.info("Reminder sent", extra={
                        "reminder_id": reminder.id,
                        "conversation_id": self._log_convo(reminder.conversation_id),
                        "recurring": is_recurring,
                        "late_label": bool(label),
                        "action": "reminder_sent",
                    })
                else:
                    logger.error("Reminder: failed to send", extra={
                        "reminder_id": reminder.id,
                        "conversation_id": self._log_convo(reminder.conversation_id),
                        "action": "reminder_send_fail",
                    })

            except _DB_ERRORS as e:
                handle_db_error(e, "reminder_db_fail", reminder_id=reminder.id)  # damage: exit 78; a lock: retried
            except Exception as e:
                logger.error("Scheduler: reminder processing failed", extra={
                    "reminder_id": reminder.id,
                    "error": str(e),
                }, exc_info=True)

    def _log_convo(self, conversation_id: str) -> str:
        """Conversation id for a log line: redacted in privacy mode."""
        if self._policy_manager and self._policy_manager.is_privacy_mode():
            return _redact_convo_id(conversation_id)
        return conversation_id

    def _check_note_reminders(self):
        """Check for notes with a past remind_at and send soft notifications.

        Late ones (15 min or more after remind_at) carry the resend's label, as in _check_reminders.
        """
        if not self._note_manager:
            return
        if self._mesh_offline():
            return  # flagged notes stay flagged and go out once mesh is back
        tick_ms = int(time.time() * 1000)
        try:
            due_notes = self._note_manager.get_due_reminders()
        except Exception as e:
            logger.error("Scheduler: failed to fetch due note reminders", extra={"error": str(e)}, exc_info=True)
            return

        for note in due_notes:
            try:
                # Only DM sends
                is_group = not note.conversation_id.startswith("+")
                if is_group:
                    logger.warning("Note reminder: group sends not yet supported", extra={"note_id": note.id})
                    self._note_manager.clear_remind_at(note.id)
                    continue

                preview = note.content[:100] + ("..." if len(note.content) > 100 else "")
                message_text = f"A note you flagged: {note.title}"
                if preview and not self._policy_manager.is_privacy_mode():
                    message_text += f" — {preview}"

                conv_type = "direct"
                conversation = self._InboundConversation(type=conv_type, id=note.conversation_id)
                label, due_local, due_ms = self._late_label("note_reminder", note.remind_at, note.conversation_id, tick_ms)

                success = self._send_to_mesh(
                    recipient_id="owner",
                    recipient_transport_id=note.conversation_id,
                    conversation=conversation,
                    text=label + message_text,
                    reply_to=None,
                    is_critical=False,
                    kind="note_reminder",
                    meta={"due_local": due_local, "base_text": message_text, "due_at_ms": due_ms},
                )

                if success:
                    with db_wait_on_lock():  # a skipped clear would send it again
                        if self._memory:
                            message_id = str(uuid.uuid4())
                            self._memory.store_message(
                                message_id=message_id,
                                direction="outbound",
                                content_type="text",
                                content_text=f"[JOI-NOTE-REMINDER] {label}{message_text}",
                                timestamp=int(time.time() * 1000),
                                conversation_id=note.conversation_id,
                            )
                        self._note_manager.clear_remind_at(note.id)
                    logger.info("Note reminder sent", extra={
                        "note_id": note.id,
                        "conversation_id": self._log_convo(note.conversation_id),
                        "late_label": bool(label),
                        "action": "note_reminder_sent",
                    })
                else:
                    logger.error("Note reminder: failed to send", extra={
                        "note_id": note.id,
                        "conversation_id": self._log_convo(note.conversation_id),
                        "action": "note_reminder_send_fail",
                    })

            except _DB_ERRORS as e:
                handle_db_error(e, "note_reminder_db_fail", note_id=note.id)  # damage: exit 78; a lock: retried
            except Exception as e:
                logger.error("Scheduler: note reminder processing failed", extra={
                    "note_id": note.id,
                    "error": str(e),
                }, exc_info=True)

    def _compact_before_wind(self, conversation_id: str) -> None:
        """Compact ALL context before Wind send for a fresh start."""
        if not self._consolidator or not self._memory:
            return

        msg_count = self._memory.get_message_count_for_conversation(conversation_id)

        if msg_count <= 0:
            return  # Nothing to compact

        logger.info("Wind: compacting all context before send", extra={
            "conversation_id": conversation_id,
            "message_count": msg_count,
            "action": "wind_compact"
        })

        try:
            self._consolidator._consolidate_conversation(
                conversation_id=conversation_id,
                context_messages=0,  # Not used when compact_all=True
                compact_batch_size=0,  # Not used when compact_all=True
                compact_all=True,
            )
        except Exception as e:
            logger.warning("Wind: compaction failed", extra={
                "conversation_id": conversation_id,
                "error": str(e)
            })


    def _startup_config_push(self):
        """Push config to mesh on startup to ensure sync."""
        if not self._config_push_client:
            return
        try:
            logger.info("Startup: pushing config to mesh...", extra={"action": "startup_config_push"})
            success, result = self._config_push_client.push_config(force=True)
            if success:
                logger.info("Startup: config push successful", extra={"config_hash": result[:16]})
            else:
                logger.warning("Startup: config push failed", extra={"error": result})
        except Exception as e:
            logger.warning("Startup: config push failed", extra={"error": str(e)})

    def get_status(self) -> dict:
        """Get scheduler status for health endpoint."""
        return {
            "running": self._running,
            "interval_seconds": self._interval,
            "tick_count": self._tick_count,
            "error_count": self._error_count,
            "last_tick": self._last_tick,
        }
