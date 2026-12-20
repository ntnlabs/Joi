"""
Joi Memory Store - SQLite/SQLCipher database for conversation and state.

See memory-store-schema.md for full schema documentation.
"""

import json
import logging
import os
import re
import sqlite3 as _stdlib_sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Dict, List, Optional

# SQLCipher support: use sqlcipher3 if available, otherwise sqlite3
try:
    import sqlcipher3 as sqlite3
    SQLCIPHER_AVAILABLE = True
except ImportError:
    import sqlite3
    SQLCIPHER_AVAILABLE = False

# sqlite-vec extension: required for vector search.
# Service refuses to start if not installed (fail-loud per Joi philosophy).
try:
    import sqlite_vec
    SQLITE_VEC_AVAILABLE = True
except ImportError:
    sqlite_vec = None
    SQLITE_VEC_AVAILABLE = False

logger = logging.getLogger("joi.memory")

# --- DB errors: one policy for the whole process ---
# Either driver's errors: sqlcipher3's classes are not subclasses of the stdlib ones
DB_ERRORS = (_stdlib_sqlite3.DatabaseError, sqlite3.DatabaseError)
_PROGRAMMING_ERRORS = (_stdlib_sqlite3.ProgrammingError, sqlite3.ProgrammingError)
_OPERATIONAL_ERRORS = (_stdlib_sqlite3.OperationalError, sqlite3.OperationalError)
# A lock means "wait", not "damage". Every connection waits this long for another writer's lock
# (sqlite's busy timeout); a step that still meets a lock is skipped and retried later, or, where a
# skip would lose data, tried again in place (db_wait_on_lock). Locks failing without a break for
# DB_LOCKED_FATAL_AFTER_SECONDS stop Joi (exit 78); every other DB error stops her at once.
DB_BUSY_TIMEOUT_SECONDS = 15.0
DB_LOCKED_FATAL_AFTER_SECONDS = 600
_LOCK_RETRY_PAUSE_SECONDS = 1.0  # wait tier: pause between two tries (each try also waits the busy timeout)
_PURGE_BATCH_ROWS = 500  # purges delete this many rows per transaction, so other writers get in between
_db_closing = threading.Event()  # set once the process began its clean stop
_lock_clock = threading.Lock()
_locked_since: Optional[float] = None  # monotonic time of the first lock failure since the last commit
_wait_tier = threading.local()  # depth > 0: this thread waits out locks (db_wait_on_lock)


def db_shutdown_begun() -> None:
    """The process began its clean stop: from now on a closed connection is expected, not a fault."""
    _db_closing.set()


def _is_locked(exc: BaseException) -> bool:
    """SQLITE_BUSY / SQLITE_LOCKED ("database is locked", "database table is locked")."""
    return isinstance(exc, _OPERATIONAL_ERRORS) and "locked" in str(exc).lower()


def _lock_failed(exc: BaseException, action: str, fields: Dict[str, Any]) -> float:
    """Count a lock failure; return how long locks have failed without a commit in between.

    Locks failing for DB_LOCKED_FATAL_AFTER_SECONDS or more: CRITICAL, then os._exit(78).
    """
    global _locked_since
    now = time.monotonic()
    with _lock_clock:
        if _locked_since is None:
            _locked_since = now
        locked_for = now - _locked_since
    if locked_for >= DB_LOCKED_FATAL_AFTER_SECONDS:
        logger.critical("DB locked for 10 minutes - SHUTTING DOWN", extra={
            "error_type": type(exc).__name__, "action": action, "locked_for_s": int(locked_for), **fields})
        time.sleep(1)  # let the log line out
        os._exit(78)
    return locked_for


def _lock_cleared() -> None:
    """A write transaction committed: the database is not stuck, the 10-minute clock stops."""
    global _locked_since
    if _locked_since is not None:
        with _lock_clock:
            _locked_since = None


def handle_db_error(exc: BaseException, action: str, **fields: Any) -> None:
    """The one DB-error policy (integrity over uptime).

    - "database is locked" (another writer held the lock past the 15 s busy wait): a warning, and
      the caller skips the step; the next tick or message retries it. Locks failing without a
      break for 10 minutes: CRITICAL, then os._exit(78).
    - a ProgrammingError from a closed connection once db_shutdown_begun() was called (a thread
      still at work when the clean stop closed the store): logged, the caller gives up.
    - any other DB error (damage): CRITICAL, then os._exit(78) at once.
    Logs the error type and the caller's fields (ids, kinds, counts), never the error text.
    """
    text = str(exc).lower()
    error_type = type(exc).__name__
    if _db_closing.is_set() and isinstance(exc, _PROGRAMMING_ERRORS) and "closed" in text:
        logger.info("DB closed by the clean stop: operation skipped", extra={
            "error_type": error_type, "action": action, **fields})
        return
    if _is_locked(exc):
        locked_for = _lock_failed(exc, action, fields)
        logger.warning("DB locked: step skipped, retried later", extra={
            "error_type": error_type, "action": action, "locked_for_s": int(locked_for), **fields})
        return
    logger.critical("DB error - SHUTTING DOWN", extra={"error_type": error_type, "action": action, **fields})
    time.sleep(1)  # let the log line out
    os._exit(78)


@contextmanager
def db_wait_on_lock():
    """The wait tier, for this thread while the block runs: a statement that meets a lock is
    tried again (a warning each time) until it gets through, instead of raising to be skipped.

    For writes whose skip would lose data (the user's message, Joi's reply, a record whose claim
    is taken). The 10-minute rule still holds (exit 78). Only a statement that opened no
    transaction before it is tried again; other DB errors are raised at once.
    """
    _wait_tier.depth = getattr(_wait_tier, "depth", 0) + 1
    try:
        yield
    finally:
        _wait_tier.depth -= 1


@contextmanager
def write_txn(conn):
    """One write transaction: BEGIN IMMEDIATE (waits the busy timeout for the write lock up
    front, as a read-then-write must: in WAL a deferred one that read first gets BUSY at once),
    COMMIT when the block ends, ROLLBACK on any error, so no lock outlives a failure.

    Never nested and never joins: a transaction already open on entry was leaked by an earlier
    step on this thread (it would keep the write lock through whatever comes next), so it is
    logged and rolled back first.
    """
    if conn.in_transaction:
        logger.error("DB transaction left open on this thread's connection: rolled back", extra={
            "action": "db_txn_leaked"})
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def delete_in_batches(conn, table: str, where: str, params: tuple = ()) -> int:
    """DELETE FROM table WHERE <where>, _PURGE_BATCH_ROWS rows per transaction. Returns the count."""
    total = 0
    while True:
        cur = conn.execute(
            f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {where} LIMIT ?)",
            (*params, _PURGE_BATCH_ROWS),
        )
        conn.commit()
        total += cur.rowcount
        if cur.rowcount < _PURGE_BATCH_ROWS:
            return total


class _Connection(sqlite3.Connection):
    """A store connection: never keeps a transaction after a failed first write or a lock error,
    and waits locks out in the wait tier.

    Python's sqlite3 opens the implicit transaction before the write runs and leaves it open when
    the write fails. After "database is locked" the thread's next read would take a snapshot
    inside it, and every later write on the connection fails at once (WAL cannot upgrade a stale
    snapshot), with no busy wait. After any other error on the first write (an IntegrityError) it
    keeps the write lock until something commits. So a lock error always rolls back (then counts
    towards the 10-minute rule), and so does any error on the statement that opened the
    transaction (nothing was written in it yet).
    """

    def _rollback_quietly(self) -> None:
        try:
            self.rollback()
        except DB_ERRORS:
            pass

    def _on_locked(self, exc: BaseException, fresh: bool) -> bool:
        """Roll back; True when the statement is to be tried again (wait tier, nothing written yet)."""
        self._rollback_quietly()
        locked_for = _lock_failed(exc, "db_locked", {})
        if not (fresh and getattr(_wait_tier, "depth", 0)):
            return False
        logger.warning("DB locked: waiting", extra={
            "error_type": type(exc).__name__, "locked_for_s": int(locked_for), "action": "db_locked_wait"})
        time.sleep(_LOCK_RETRY_PAUSE_SECONDS)
        return True

    def _failed(self, exc: BaseException, fresh: bool) -> bool:
        """A statement failed; True when it is to be tried again (a lock in the wait tier)."""
        if _is_locked(exc):
            return self._on_locked(exc, fresh)
        if fresh and self.in_transaction:
            self._rollback_quietly()  # the failed statement opened it: nothing to keep, no lock held on
        return False

    def execute(self, sql, parameters=(), /):
        while True:
            fresh = not self.in_transaction
            try:
                return super().execute(sql, parameters)
            except BaseException as exc:
                if not self._failed(exc, fresh):
                    raise

    def executemany(self, sql, seq_of_parameters, /):
        rows = list(seq_of_parameters)  # a retry needs them again
        while True:
            fresh = not self.in_transaction
            try:
                return super().executemany(sql, rows)
            except BaseException as exc:
                if not self._failed(exc, fresh):
                    raise

    def commit(self):
        held = self.in_transaction
        try:
            super().commit()
        except _OPERATIONAL_ERRORS as exc:
            if _is_locked(exc):
                self._on_locked(exc, False)
            raise
        if held:
            _lock_cleared()


# Common stopwords filtered out from FTS queries
_STOPWORDS = {
    # English
    "i", "me", "my", "we", "our", "you", "your", "he", "she", "they", "it",
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "is", "was", "are", "were", "be", "been",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "that", "this", "what", "which", "who",
    # Slovak function words (no semantic value in FTS)
    "je", "sa", "to", "ta", "ten", "tá", "tú", "tej", "tých",
    "nie", "aj", "ani", "ale", "ak", "že", "čo", "kto", "kde", "keď",
    "som", "si", "sú", "sme", "ste", "bol", "bola", "bolo", "boli",
    "ho", "mu", "ju", "ich", "im", "tu", "tam", "tak", "už", "len",
    "pri", "pre", "bez", "nad", "pod", "cez", "ako", "aby",
}

DEFAULT_KEY_FILE = "/etc/joi/memory.key"


def load_encryption_key(key_file: Optional[str] = None) -> Optional[str]:
    """
    Load encryption key from file.

    Uses JOI_MEMORY_KEY_FILE if set, otherwise falls back to /etc/joi/memory.key.
    Returns None if key file not found — MemoryStore enforces via JOI_REQUIRE_ENCRYPTED_DB.

    Generate the key file with:
        sudo /opt/joi/execution/joi/scripts/generate-memory-key.sh
    """
    key_file_path = key_file or os.getenv("JOI_MEMORY_KEY_FILE", DEFAULT_KEY_FILE)

    key_path = Path(key_file_path)

    try:
        if not key_path.exists():
            logger.warning(
                "Key file %s not found — generate with: "
                "sudo /opt/joi/execution/joi/scripts/generate-memory-key.sh",
                key_path,
            )
            return None

        # Check permissions — refuse to use key if too permissive (like ssh/munge)
        mode = key_path.stat().st_mode & 0o777
        if mode > 0o600:
            logger.critical(
                "Key file %s has insecure permissions %o (must be 600 or stricter) — "
                "fix with: chmod 600 %s",
                key_path, mode, key_path,
                extra={"action": "startup_fatal"},
            )
            os._exit(78)

        key = key_path.read_text().strip()
        if not key:
            logger.warning("Key file %s is empty", key_path)
            return None
        if len(key) < 32:
            logger.warning("Encryption key is shorter than recommended (32+ chars)")
        if not re.fullmatch(r"[0-9a-fA-F]+", key):
            logger.critical(
                "Key file %s does not contain a valid hex string — "
                "regenerate with: sudo /opt/joi/execution/joi/scripts/generate-memory-key.sh",
                key_path,
                extra={"action": "startup_fatal"},
            )
            os._exit(78)
        return key

    except PermissionError:
        logger.warning("Cannot access key file %s (permission denied)", key_path)
        return None
    except Exception as e:
        logger.error("Failed to read encryption key", extra={"path": str(key_path), "error": str(e)})
        return None


# Joi's own proactive/system outbound messages: summaries and Wind tension mining skip them.
# Lives here because consolidation, the Wind orchestrator and the API all import store already.
PROACTIVE_MARKERS = ("[JOI-WIND]", "[JOI-REMINDER]", "[JOI-ALERT]", "[JOI-WAKEUP]", "[JOI-NOTE-REMINDER]", "[JOI-BACK]", "[JOI-NOTICE]")


@dataclass
class Message:
    """A stored message."""
    id: int
    message_id: str
    direction: str  # 'inbound' or 'outbound'
    channel: str
    content_type: str
    content_text: Optional[str]
    conversation_id: Optional[str]
    reply_to_id: Optional[str]
    timestamp: int
    created_at: int
    archived: bool = False
    sender_id: Optional[str] = None  # transport_id (phone number)
    sender_name: Optional[str] = None  # display name
    translated_text: Optional[str] = None  # English version when translation is active


@dataclass
class UserFact:
    """A fact about the user."""
    id: int
    conversation_id: str  # Which conversation this fact belongs to
    category: str  # 'personal', 'preference', 'relationship', etc.
    key: str
    value: str
    confidence: float
    source: str  # 'stated', 'inferred', 'configured'
    learned_at: int
    last_verified_at: Optional[int]
    pinned_override: Optional[int] = None  # NULL=use whitelist, 0=unpin, 1=pin
    expires_at: Optional[int] = None  # ms epoch; None = permanent
    detected_at: Optional[int] = None  # ms epoch of source message; None = unknown


@dataclass
class ContextSummary:
    """A summarized conversation period."""
    id: int
    summary_type: str  # 'conversation', 'daily', 'weekly'
    period_start: int
    period_end: int
    summary_text: str
    message_count: int
    created_at: int
    key_points_json: Optional[str] = None


@dataclass
class KnowledgeChunk:
    """A chunk of knowledge from a document."""
    id: int
    source: str  # document path or identifier
    title: str
    content: str
    chunk_index: int
    created_at: int
    scope: str = ""  # access scope (conversation_id or empty for global)


# Schema version for migrations
SCHEMA_VERSION = 15

# SQL for creating tables
SCHEMA_SQL = f"""
-- Messages table (conversation history)
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT UNIQUE NOT NULL,
    direction TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'direct',
    content_type TEXT NOT NULL,
    content_text TEXT,
    content_media_path TEXT,
    conversation_id TEXT,
    reply_to_id TEXT,
    sender_id TEXT,
    sender_name TEXT,
    translated_text TEXT,
    timestamp INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
    processed INTEGER NOT NULL DEFAULT 0,
    escalated INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_direction ON messages(direction, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_archived ON messages(archived, timestamp DESC);

-- System state table (operational state)
CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000)
);

-- Initialize default system state if not exists
INSERT OR IGNORE INTO system_state (key, value) VALUES
    ('schema_version', '{SCHEMA_VERSION}'),
    ('last_interaction_at', '0'),
    ('last_impulse_check_at', '0'),
    ('messages_sent_this_hour', '0'),
    ('messages_sent_hour_start', '0'),
    ('current_conversation_topic', ''),
    ('agent_state', '"idle"'),
    ('last_context_cleanup_at', '0'),
    ('last_memory_consolidation_at', '0');

-- User facts table (long-term memory about user, per-conversation)
CREATE TABLE IF NOT EXISTS user_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT,
    category TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.5,
    source TEXT NOT NULL DEFAULT 'inferred',
    learned_at INTEGER NOT NULL,
    last_verified_at INTEGER,
    pinned_override INTEGER,           -- NULL = use whitelist; 0 = unpin; 1 = pin
    embedding BLOB NOT NULL,           -- bge-m3 1024-dim packed float32 (4096 bytes)
    expires_at INTEGER,
    detected_at INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    UNIQUE(conversation_id, category, key)
);

CREATE INDEX IF NOT EXISTS idx_facts_category ON user_facts(category, active);
CREATE INDEX IF NOT EXISTS idx_facts_active ON user_facts(active, confidence DESC);
CREATE INDEX IF NOT EXISTS idx_facts_conversation ON user_facts(conversation_id, active);
CREATE INDEX IF NOT EXISTS idx_facts_pinned ON user_facts(pinned_override, conversation_id, active);
CREATE INDEX IF NOT EXISTS idx_facts_expires ON user_facts(expires_at) WHERE expires_at IS NOT NULL;

-- Context summaries table (compressed conversation history, per-conversation)
CREATE TABLE IF NOT EXISTS context_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL DEFAULT '',
    summary_type TEXT NOT NULL,
    period_start INTEGER NOT NULL,
    period_end INTEGER NOT NULL,
    summary_text TEXT NOT NULL,
    key_points_json TEXT,
    message_count INTEGER,
    embedding BLOB NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000)
);

CREATE INDEX IF NOT EXISTS idx_summaries_period ON context_summaries(summary_type, period_end DESC);
CREATE INDEX IF NOT EXISTS idx_summaries_conversation ON context_summaries(conversation_id, period_end DESC);

-- Knowledge chunks table (for RAG)
CREATE TABLE IF NOT EXISTS knowledge_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT,
    embedding BLOB NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
    UNIQUE(scope, source, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_knowledge_source ON knowledge_chunks(source);
CREATE INDEX IF NOT EXISTS idx_knowledge_scope ON knowledge_chunks(scope);

-- Wind state table (per-conversation proactive messaging state)
CREATE TABLE IF NOT EXISTS wind_state (
    conversation_id TEXT PRIMARY KEY,
    last_user_interaction_at TEXT,
    last_outbound_at TEXT,
    last_proactive_sent_at TEXT,
    last_impulse_check_at TEXT,
    proactive_sent_today INTEGER DEFAULT 0,
    proactive_day_bucket TEXT,
    unanswered_proactive_count INTEGER DEFAULT 0,
    wind_snooze_until TEXT,
    updated_at TEXT NOT NULL,
    -- WindMood columns
    threshold_offset REAL DEFAULT NULL,
    accumulated_impulse REAL DEFAULT 0.0,
    -- Engagement tracking columns (Phase 4a)
    engagement_score REAL DEFAULT 0.5,
    total_proactives_sent INTEGER DEFAULT 0,
    total_engaged INTEGER DEFAULT 0,
    total_ignored INTEGER DEFAULT 0,
    total_deflected INTEGER DEFAULT 0,
    last_engaged_at TEXT,
    last_deflected_at TEXT,
    -- Hot conversation suppression (Phase 5)
    convo_gap_ema_seconds REAL DEFAULT NULL,
    -- Tension mining pointer (epoch ms of newest mined message)
    last_tension_mined_message_ts INTEGER DEFAULT NULL,
    -- Rolling 24h fire timestamps for sliding window cap (v12)
    proactive_fire_times_json TEXT DEFAULT NULL,
    -- Phase 4d: Named emotional state (Plutchik)
    mood_state TEXT DEFAULT 'neutral',
    mood_intensity REAL DEFAULT 0.5,
    mood_updated_at TEXT DEFAULT NULL,
    -- User mood (per-message classification)
    user_mood_state TEXT DEFAULT 'neutral',
    user_mood_intensity REAL DEFAULT 0.5,
    user_mood_updated_at TEXT DEFAULT NULL,
    -- Adaptive quiet start learned from inbound message timestamps
    learned_quiet_start_minutes INTEGER DEFAULT NULL,
    -- End-of-day task tracking (v15)
    last_daily_tasks_at TEXT DEFAULT NULL,
    -- Wake-up procedure tracking (v16)
    last_wakeup_at TEXT DEFAULT NULL,
    -- Wake-up proactive scheduled send time (v17)
    wakeup_send_at TEXT DEFAULT NULL,
    -- Wind shh awareness (v21): when shh was issued + whether resume notice still owed
    wind_snooze_set_at TEXT DEFAULT NULL,
    wind_snooze_resume_pending INTEGER DEFAULT 0,
    -- First-of-day Wind tracking (v22)
    morning_message_sent INTEGER DEFAULT 0
);

-- Pending topics table (topic queue for Wind)
CREATE TABLE IF NOT EXISTS pending_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    topic_type TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT,
    priority INTEGER DEFAULT 50,
    status TEXT DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT,
    due_at TEXT,
    mentioned_at TEXT,
    novelty_key TEXT,
    source_event_id TEXT,
    -- Engagement tracking columns (Phase 4a)
    outcome TEXT DEFAULT NULL,
    outcome_at TEXT DEFAULT NULL,
    retry_count INTEGER DEFAULT 0,
    last_retry_at TEXT DEFAULT NULL,
    sent_message_id TEXT DEFAULT NULL,
    -- Outcome curiosity emotional context (Phase 4c)
    emotional_context TEXT DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_topics_conv_status
    ON pending_topics(conversation_id, status);
CREATE INDEX IF NOT EXISTS idx_pending_topics_due
    ON pending_topics(due_at, status);

-- Topic feedback table (per-conversation topic family preferences)
CREATE TABLE IF NOT EXISTS topic_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    topic_family TEXT NOT NULL,
    rejection_weight REAL DEFAULT 0.0,
    interest_weight REAL DEFAULT 0.0,
    engagement_count INTEGER DEFAULT 0,
    ignore_count INTEGER DEFAULT 0,
    deflection_count INTEGER DEFAULT 0,
    last_positive_at TEXT,
    last_negative_at TEXT,
    cooldown_until TEXT,
    undertaker INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(conversation_id, topic_family)
);
CREATE INDEX IF NOT EXISTS idx_topic_feedback_conv
    ON topic_feedback(conversation_id);

-- Wind decision log table (observability)
CREATE TABLE IF NOT EXISTS wind_decision_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    eligible INTEGER,
    gate_result TEXT,
    impulse_score REAL,
    threshold REAL,
    factor_breakdown TEXT,
    selected_topic_id INTEGER,
    decision TEXT NOT NULL,
    skip_reason TEXT,
    draft_message TEXT
);
CREATE INDEX IF NOT EXISTS idx_wind_log_conv_ts
    ON wind_decision_log(conversation_id, timestamp);

-- Reminders table (standalone, not part of Wind)
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    title TEXT NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    recurrence TEXT,
    created_at TEXT NOT NULL,
    fired_at TEXT,
    expires_at TEXT,
    snooze_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_reminders_due
    ON reminders(due_at, status);
CREATE INDEX IF NOT EXISTS idx_reminders_conv
    ON reminders(conversation_id, status);

-- FTS5 virtual table for full-text search
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
    title,
    content,
    content=knowledge_chunks,
    content_rowid=id
);

-- Triggers to keep FTS in sync with knowledge_chunks
CREATE TRIGGER IF NOT EXISTS knowledge_ai AFTER INSERT ON knowledge_chunks BEGIN
    INSERT INTO knowledge_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
END;

CREATE TRIGGER IF NOT EXISTS knowledge_ad AFTER DELETE ON knowledge_chunks BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, title, content) VALUES('delete', old.id, old.title, old.content);
END;

CREATE TRIGGER IF NOT EXISTS knowledge_au AFTER UPDATE ON knowledge_chunks BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, title, content) VALUES('delete', old.id, old.title, old.content);
    INSERT INTO knowledge_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
END;

-- FTS5 for user_facts (indexes key and value)
CREATE VIRTUAL TABLE IF NOT EXISTS user_facts_fts USING fts5(
    key,
    value,
    content=user_facts,
    content_rowid=id
);

CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON user_facts BEGIN
    INSERT INTO user_facts_fts(rowid, key, value) VALUES (new.id, new.key, new.value);
END;

CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON user_facts BEGIN
    INSERT INTO user_facts_fts(user_facts_fts, rowid, key, value) VALUES('delete', old.id, old.key, old.value);
END;

CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON user_facts BEGIN
    INSERT INTO user_facts_fts(user_facts_fts, rowid, key, value) VALUES('delete', old.id, old.key, old.value);
    INSERT INTO user_facts_fts(rowid, key, value) VALUES (new.id, new.key, new.value);
END;

-- FTS5 for context_summaries (indexes summary_text)
CREATE VIRTUAL TABLE IF NOT EXISTS summaries_fts USING fts5(
    summary_text,
    content=context_summaries,
    content_rowid=id
);

CREATE TRIGGER IF NOT EXISTS summaries_ai AFTER INSERT ON context_summaries BEGIN
    INSERT INTO summaries_fts(rowid, summary_text) VALUES (new.id, new.summary_text);
END;

CREATE TRIGGER IF NOT EXISTS summaries_ad AFTER DELETE ON context_summaries BEGIN
    INSERT INTO summaries_fts(summaries_fts, rowid, summary_text) VALUES('delete', old.id, old.summary_text);
END;

CREATE TRIGGER IF NOT EXISTS summaries_au AFTER UPDATE ON context_summaries BEGIN
    INSERT INTO summaries_fts(summaries_fts, rowid, summary_text) VALUES('delete', old.id, old.summary_text);
    INSERT INTO summaries_fts(rowid, summary_text) VALUES (new.id, new.summary_text);
END;

-- Notes table (user-created named notes with optional soft reminder)
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    embedding BLOB NOT NULL,
    remind_at TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_notes_conv ON notes (conversation_id, archived);
CREATE INDEX IF NOT EXISTS idx_notes_remind ON notes (remind_at)
    WHERE remind_at IS NOT NULL AND archived = 0;

-- FTS5 for notes (indexes title and content)
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    title,
    content,
    content=notes,
    content_rowid=id
);

CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
    INSERT INTO notes_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
END;

CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, title, content) VALUES('delete', old.id, old.title, old.content);
END;

CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, title, content) VALUES('delete', old.id, old.title, old.content);
    INSERT INTO notes_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
END;

-- Tasks table (named checkable lists, per-conversation)
CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT    NOT NULL,
    list_name       TEXT    NOT NULL,
    item_text       TEXT    NOT NULL,
    done            INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    done_at         INTEGER,
    archived        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tasks_conversation_list ON tasks (conversation_id, list_name, archived);

-- Wind quiet samples table (rolling buffer of daily sign-off times for adaptive quiet hours)
CREATE TABLE IF NOT EXISTS wind_quiet_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    day_date TEXT NOT NULL,          -- 'YYYY-MM-DD' local date
    last_inbound_minutes INTEGER NOT NULL,  -- minutes since midnight (local tz)
    recorded_at TEXT NOT NULL,
    UNIQUE(conversation_id, day_date)  -- one row per conversation per day
);

-- Per-conversation settings (timezone, time awareness)
CREATE TABLE IF NOT EXISTS conversation_settings (
    conversation_id TEXT PRIMARY KEY,
    timezone TEXT,
    time_awareness INTEGER DEFAULT 0,  -- 0/NULL = not set (on), 1 = on, -1 = off
    updated_at TEXT NOT NULL
);

-- Joi's alerts: things that happened to Joi herself (code update, tamper),
-- delivered as a message of her own. conversation_id NULL = the owner.
CREATE TABLE IF NOT EXISTS joi_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,               -- 'code_update', 'tamper'
    detail TEXT,                      -- e.g. which files changed
    conversation_id TEXT,
    created_at INTEGER NOT NULL,      -- epoch ms
    message_text TEXT,                -- generated once, reused if sending is retried
    delivered_at INTEGER              -- epoch ms; NULL = pending
);

-- Outbox: one row per message handed to mesh, so its delivery state is known.
-- States: unsent < queued < stalled < sent < delivered < read; terminal: failed, dropped, resent.
CREATE TABLE IF NOT EXISTS outbox (
    message_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,                   -- reply, reaction, command, wind, wakeup, reminder, note_reminder, alert, tamper,
                                          -- back_online, offline_notice
    conversation_id TEXT NOT NULL,
    conv_type TEXT NOT NULL,              -- 'direct' or 'group'
    recipient_id TEXT NOT NULL,
    recipient_transport_id TEXT NOT NULL,
    reply_to TEXT,
    text TEXT NOT NULL,                   -- exactly what was handed to mesh
    meta TEXT,                            -- JSON
    state TEXT NOT NULL,
    mesh_epoch TEXT,
    signal_timestamp INTEGER,
    created_at INTEGER NOT NULL,          -- epoch ms
    updated_at INTEGER NOT NULL,          -- epoch ms
    sent_handled_at INTEGER               -- epoch ms; the "sent" actions ran (once)
);
CREATE INDEX IF NOT EXISTS idx_outbox_state ON outbox(state);
-- Wind/wake-up rows whose "sent" actions have not run: the in-flight gate and the
-- before-the-reply lookup run per conversation on every tick / inbound message
CREATE INDEX IF NOT EXISTS idx_outbox_unrecorded ON outbox(conversation_id)
    WHERE sent_handled_at IS NULL AND kind IN ('wind', 'wakeup');
-- The same for Joi's "I'm back" / "I was offline" messages (looked up before every reply)
CREATE INDEX IF NOT EXISTS idx_outbox_unrecorded_notice ON outbox(conversation_id)
    WHERE sent_handled_at IS NULL AND kind IN ('back_online', 'offline_notice');

-- sqlite-vec virtual tables: dense vector index per surface, keyed by main-table rowid.
-- Created here for fresh installs; migration code creates them for existing DBs.
CREATE VIRTUAL TABLE IF NOT EXISTS vec_user_facts USING vec0(embedding float[1024]);
CREATE VIRTUAL TABLE IF NOT EXISTS vec_summaries  USING vec0(embedding float[1024]);
CREATE VIRTUAL TABLE IF NOT EXISTS vec_knowledge  USING vec0(embedding float[1024]);
CREATE VIRTUAL TABLE IF NOT EXISTS vec_notes      USING vec0(embedding float[1024]);

-- AFTER DELETE triggers: cascade hard deletes from main → vec0.
-- (FTS5 has its own existing triggers; don't touch them.)
CREATE TRIGGER IF NOT EXISTS user_facts_vec_delete AFTER DELETE ON user_facts BEGIN
    DELETE FROM vec_user_facts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS context_summaries_vec_delete AFTER DELETE ON context_summaries BEGIN
    DELETE FROM vec_summaries WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS knowledge_chunks_vec_delete AFTER DELETE ON knowledge_chunks BEGIN
    DELETE FROM vec_knowledge WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS notes_vec_delete AFTER DELETE ON notes BEGIN
    DELETE FROM vec_notes WHERE rowid = old.id;
END;
"""


def _embed_input_for_fact(category: str, key: str, value: str) -> str:
    """Text passed to bge-m3 for fact embedding."""
    return f"{category}/{key}: {value}"


def _embed_input_for_summary(summary_text: str) -> str:
    """Text passed to bge-m3 for summary embedding."""
    return summary_text


def _embed_input_for_chunk(title: str, content: str) -> str:
    """Text passed to bge-m3 for knowledge chunk embedding."""
    return f"{title}\n\n{content}"


def _embed_input_for_note(title: str, content: str) -> str:
    """Text passed to bge-m3 for note embedding."""
    return f"{title}\n\n{content}"


def _when_label(start_ms: int, end_ms: int, tz: ZoneInfo, now: datetime) -> str:
    """Readable local time span by calendar day, e.g. "today 09:10-10:40".

    Computed at read time and never stored, so it stays right as days pass.
    """
    today = now.astimezone(tz).date()

    def day(dt: datetime) -> str:
        delta = (today - dt.date()).days
        if delta == 0:
            return "today"
        if delta == 1:
            return "yesterday"
        if 1 < delta < 7:
            return dt.strftime("%A")
        return dt.strftime("%A %Y-%m-%d")

    start = datetime.fromtimestamp(start_ms / 1000, tz)
    end = datetime.fromtimestamp(end_ms / 1000, tz)
    if start.date() == end.date():
        return f"{day(start)} {start:%H:%M}-{end:%H:%M}"
    return f"{day(start)} {start:%H:%M} to {day(end)} {end:%H:%M}"


def ago_label(ts_ms: int, tz: ZoneInfo, now: datetime) -> str:
    """How long ago ts_ms was, by calendar day in tz: "3h ago", "yesterday", "4 days ago".

    Hours within the same day; "yesterday" means the previous calendar day,
    not 24-48 hours ago.
    """
    then = datetime.fromtimestamp(ts_ms / 1000, tz)
    days = (now.astimezone(tz).date() - then.date()).days
    if days <= 0:
        hours = int((now - then).total_seconds() // 3600)
        return "just now" if hours < 1 else f"{hours}h ago"
    if days == 1:
        return "yesterday"
    return f"{days} days ago"


def duration_label(ms: int) -> str:
    """Whole-unit length of a span, rounded down: "5 min", "1 hour", "3 hours", "2 days"."""
    minutes = max(1, int(ms // 60_000))
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    if hours < 24:
        return "1 hour" if hours == 1 else f"{hours} hours"
    days = hours // 24
    return "1 day" if days == 1 else f"{days} days"


def _fact_temporal_suffix(fact: "UserFact", now_ms: int, tz: ZoneInfo) -> str:
    """Return a parenthetical temporal annotation for a fact, or empty string if none."""
    parts = []
    if fact.detected_at:
        now = datetime.fromtimestamp(now_ms / 1000, timezone.utc)
        parts.append(f"mentioned {ago_label(fact.detected_at, tz, now)}")
    if fact.expires_at:
        ttl_ms = fact.expires_at - now_ms
        if ttl_ms <= 0:
            parts.append("expired")
        elif ttl_ms < 2 * 3_600_000:
            parts.append(f"expires in {max(1, int(ttl_ms / 60_000))}m")
        elif ttl_ms < 48 * 3_600_000:
            parts.append(f"expires in {int(ttl_ms / 3_600_000)}h")
        else:
            parts.append(f"expires in {int(ttl_ms / 86_400_000)}d")
    return f" ({', '.join(parts)})" if parts else ""


# SQLite default SQLITE_MAX_VARIABLE_NUMBER ~ 999; reserve headroom for
# query_vec + top_n params, so cap eligible at 900. If we ever hit this,
# bge-m3 ranking on the cap'd subset still produces useful results, but
# log so an operator can investigate growth.
ELIGIBLE_CAP = 900


class MemoryStore:
    """
    SQLite-based memory store for Joi.

    Thread-safe via connection-per-thread pattern.
    Supports SQLCipher encryption when key is provided.
    """

    def __init__(self, db_path: str, encryption_key: Optional[str] = None):
        """
        Initialize memory store.

        Args:
            db_path: Path to SQLite database file
            encryption_key: SQLCipher encryption key (if None, tries to load from file)
        """
        self._db_path = db_path
        self._local = threading.local()
        self._all_connections: list = []
        self._all_connections_lock = threading.Lock()

        # Load encryption key from file if not provided directly
        if encryption_key is None:
            encryption_key = load_encryption_key()

        self._encryption_key = encryption_key
        self._encrypted = False

        # Check if we can actually use encryption
        if self._encryption_key:
            if SQLCIPHER_AVAILABLE:
                self._encrypted = True
                logger.info("SQLCipher encryption enabled")
            else:
                logger.warning(
                    "Encryption key provided but sqlcipher3 not installed - "
                    "running UNENCRYPTED. Install: pip install sqlcipher3-binary"
                )

        # Enforce encryption requirement if configured (default: required)
        require_encrypted = os.getenv("JOI_REQUIRE_ENCRYPTED_DB", "1") == "1"
        if require_encrypted and not self._encrypted:
            if self._encryption_key and not SQLCIPHER_AVAILABLE:
                logger.critical(
                    "Encryption key found but sqlcipher3 not installed — "
                    "install: pip install sqlcipher3-binary",
                    extra={"action": "startup_fatal"},
                )
            else:
                logger.critical(
                    "Encrypted database required but no key available. "
                    "Set JOI_MEMORY_KEY_FILE or place key at %s. "
                    "Generate: sudo /opt/joi/execution/joi/scripts/generate-memory-key.sh",
                    DEFAULT_KEY_FILE,
                    extra={"action": "startup_fatal"},
                )
            os._exit(78)

        # Enforce sqlite-vec availability (required for vector search v1)
        if not SQLITE_VEC_AVAILABLE:
            logger.critical(
                "sqlite-vec extension not installed. Install: pip install sqlite-vec",
                extra={"action": "startup_fatal"},
            )
            os._exit(78)

        # Ensure directory exists
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        # Check if this is a fresh database
        is_new_db = not Path(db_path).exists()

        # Initialize schema
        self._init_schema()

        if is_new_db:
            logger.info("Created new memory database", extra={
                "path": str(db_path),
                "encrypted": self._encrypted,
                "action": "db_create"
            })

        logger.info("Memory store initialized", extra={
            "path": str(db_path),
            "encrypted": self._encrypted,
            "action": "init"
        })

    def _connect(self) -> sqlite3.Connection:
        """Get or create a connection for the current thread."""
        if not hasattr(self._local, 'conn') or self._local.conn is None:
            conn = sqlite3.connect(self._db_path, timeout=DB_BUSY_TIMEOUT_SECONDS,
                                   check_same_thread=False, factory=_Connection)
            conn.row_factory = sqlite3.Row

            # SQLCipher encryption - must be set before any other operations
            if self._encrypted and self._encryption_key:
                # PRAGMA doesn't support parameterized queries
                # Use key as passphrase (matches migration script's ATTACH ... KEY 'passphrase')
                # Escape single quotes to prevent SQL injection
                escaped_key = self._encryption_key.replace("'", "''")
                conn.execute(f"PRAGMA key = '{escaped_key}';")

                # Verify encryption is working by querying the database
                try:
                    conn.execute("SELECT count(*) FROM sqlite_master")
                except Exception as e:
                    raise RuntimeError(
                        f"Failed to open encrypted database - wrong key? Error: {e}"
                    ) from e

            # Performance settings
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")

            # Load sqlite-vec extension on every fresh connection.
            # enable_load_extension must be True; sqlite_vec.load() registers the vec0 module.
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)

            self._local.conn = conn
            with self._all_connections_lock:
                self._all_connections.append(conn)
        return self._local.conn

    def rollback(self) -> None:
        """Roll back the current thread's connection transaction."""
        try:
            self._connect().rollback()
        except Exception:
            pass

    def _init_schema(self) -> None:
        """Initialize database schema."""
        conn = self._connect()
        # Run migrations first (for existing databases)
        self._run_migrations(conn)
        # Then create any missing tables/indexes
        conn.executescript(SCHEMA_SQL)
        conn.commit()

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        """Run database migrations for schema updates."""
        # Check if messages table exists first
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='messages'")
        if not cursor.fetchone():
            return  # Fresh database, no migrations needed

        # Check columns in messages table
        cursor = conn.execute("PRAGMA table_info(messages)")
        columns = [row[1] for row in cursor.fetchall()]

        if "archived" not in columns:
            logger.info("Migration: Adding 'archived' column to messages table")
            conn.execute("ALTER TABLE messages ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            conn.commit()

        if "sender_id" not in columns:
            logger.info("Migration: Adding 'sender_id' column to messages table")
            conn.execute("ALTER TABLE messages ADD COLUMN sender_id TEXT")
            conn.commit()

        if "sender_name" not in columns:
            logger.info("Migration: Adding 'sender_name' column to messages table")
            conn.execute("ALTER TABLE messages ADD COLUMN sender_name TEXT")
            conn.commit()

        # Check user_facts table for conversation_id and important
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_facts'")
        if cursor.fetchone():
            cursor = conn.execute("PRAGMA table_info(user_facts)")
            fact_columns = [row[1] for row in cursor.fetchall()]
            if "conversation_id" not in fact_columns:
                logger.info("Migration: Adding 'conversation_id' column to user_facts table")
                # SQLite doesn't support ALTER CONSTRAINT, so rebuild table with new constraint
                conn.execute("""
                    CREATE TABLE user_facts_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        conversation_id TEXT NOT NULL DEFAULT '',
                        category TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT NOT NULL,
                        confidence REAL NOT NULL DEFAULT 0.8,
                        source TEXT NOT NULL,
                        source_message_id TEXT,
                        active INTEGER NOT NULL DEFAULT 1,
                        important INTEGER NOT NULL DEFAULT 0,
                        learned_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
                        last_referenced_at INTEGER,
                        last_verified_at INTEGER,
                        updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
                        UNIQUE(conversation_id, category, key, active)
                    )
                """)
                # Copy existing data (conversation_id defaults to '' for backward compatibility)
                conn.execute("""
                    INSERT INTO user_facts_new (
                        id, conversation_id, category, key, value, confidence, source,
                        source_message_id, active, learned_at, last_referenced_at,
                        last_verified_at, updated_at
                    )
                    SELECT
                        id, '' as conversation_id, category, key, value, confidence, source,
                        source_message_id, active, learned_at, last_referenced_at,
                        last_verified_at, updated_at
                    FROM user_facts
                """)
                conn.execute("DROP TABLE user_facts")
                conn.execute("ALTER TABLE user_facts_new RENAME TO user_facts")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_facts_conversation ON user_facts(conversation_id, active)")
                conn.commit()
            if "important" not in fact_columns:
                logger.info("Migration: Adding 'important' column to user_facts table")
                conn.execute("ALTER TABLE user_facts ADD COLUMN important INTEGER NOT NULL DEFAULT 0")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_facts_important ON user_facts(important, active)")
                conn.commit()

            # Check if unique constraint needs fixing (column exists but wrong constraint)
            # Old DBs may have UNIQUE(category, key, active) instead of UNIQUE(conversation_id, category, key, active)
            if "conversation_id" in fact_columns:
                cursor = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='user_facts'"
                )
                row = cursor.fetchone()
                if row and row[0] and "UNIQUE(category, key, active)" in row[0]:
                    logger.info("Migration: Fixing user_facts unique constraint to include conversation_id")
                    # Rebuild table with correct constraint
                    conn.execute("""
                        CREATE TABLE user_facts_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            conversation_id TEXT NOT NULL DEFAULT '',
                            category TEXT NOT NULL,
                            key TEXT NOT NULL,
                            value TEXT NOT NULL,
                            confidence REAL NOT NULL DEFAULT 0.8,
                            source TEXT NOT NULL,
                            source_message_id TEXT,
                            active INTEGER NOT NULL DEFAULT 1,
                            important INTEGER NOT NULL DEFAULT 0,
                            learned_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
                            last_referenced_at INTEGER,
                            last_verified_at INTEGER,
                            updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
                            UNIQUE(conversation_id, category, key, active)
                        )
                    """)
                    conn.execute("""
                        INSERT INTO user_facts_new (
                            id, conversation_id, category, key, value, confidence, source,
                            source_message_id, active, important, learned_at, last_referenced_at,
                            last_verified_at, updated_at
                        )
                        SELECT
                            id, conversation_id, category, key, value, confidence, source,
                            source_message_id, active, important, learned_at, last_referenced_at,
                            last_verified_at, updated_at
                        FROM user_facts
                    """)
                    conn.execute("DROP TABLE user_facts")
                    conn.execute("ALTER TABLE user_facts_new RENAME TO user_facts")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_facts_conversation ON user_facts(conversation_id, active)")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_facts_important ON user_facts(important, active)")
                    conn.commit()

        # Check context_summaries table for conversation_id
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='context_summaries'")
        if cursor.fetchone():
            cursor = conn.execute("PRAGMA table_info(context_summaries)")
            summary_columns = [row[1] for row in cursor.fetchall()]
            if "conversation_id" not in summary_columns:
                logger.info("Migration: Adding 'conversation_id' column to context_summaries table")
                conn.execute("ALTER TABLE context_summaries ADD COLUMN conversation_id TEXT NOT NULL DEFAULT ''")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_summaries_conversation ON context_summaries(conversation_id, period_end DESC)")
                conn.commit()

        # Check knowledge_chunks table for scope column
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='knowledge_chunks'")
        if cursor.fetchone():
            cursor = conn.execute("PRAGMA table_info(knowledge_chunks)")
            knowledge_columns = [row[1] for row in cursor.fetchall()]
            if "scope" not in knowledge_columns:
                logger.info("Migration: Adding 'scope' column to knowledge_chunks table")
                conn.execute("ALTER TABLE knowledge_chunks ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_scope ON knowledge_chunks(scope)")
                conn.commit()
            if "embedding" not in knowledge_columns:
                logger.info("Migration: Adding 'embedding' column to knowledge_chunks table")
                conn.execute("ALTER TABLE knowledge_chunks ADD COLUMN embedding BLOB")
                conn.commit()

        # Check pending_topics table for due_at column (v6)
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='pending_topics'")
        if cursor.fetchone():
            cursor = conn.execute("PRAGMA table_info(pending_topics)")
            topic_columns = {row[1] for row in cursor.fetchall()}
            if "due_at" not in topic_columns:
                logger.info("Migration: Adding 'due_at' column to pending_topics table")
                conn.execute("ALTER TABLE pending_topics ADD COLUMN due_at TEXT")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_topics_due ON pending_topics(due_at, status)")
                conn.commit()

        # Check wind_state table for WindMood columns (v7)
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cursor = conn.execute("PRAGMA table_info(wind_state)")
            wind_columns = {row[1] for row in cursor.fetchall()}
            if "threshold_offset" not in wind_columns:
                logger.info("Migration: Adding 'threshold_offset' column to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN threshold_offset REAL DEFAULT NULL")
                conn.commit()
            if "accumulated_impulse" not in wind_columns:
                logger.info("Migration: Adding 'accumulated_impulse' column to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN accumulated_impulse REAL DEFAULT 0.0")
                conn.commit()
            # Phase 4a engagement tracking columns (v8)
            if "engagement_score" not in wind_columns:
                logger.info("Migration: Adding engagement tracking columns to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN engagement_score REAL DEFAULT 0.5")
                conn.execute("ALTER TABLE wind_state ADD COLUMN total_proactives_sent INTEGER DEFAULT 0")
                conn.execute("ALTER TABLE wind_state ADD COLUMN total_engaged INTEGER DEFAULT 0")
                conn.execute("ALTER TABLE wind_state ADD COLUMN total_ignored INTEGER DEFAULT 0")
                conn.execute("ALTER TABLE wind_state ADD COLUMN total_deflected INTEGER DEFAULT 0")
                conn.execute("ALTER TABLE wind_state ADD COLUMN last_engaged_at TEXT")
                conn.execute("ALTER TABLE wind_state ADD COLUMN last_deflected_at TEXT")
                conn.commit()
            # Phase 5: Hot conversation gap EMA
            if "convo_gap_ema_seconds" not in wind_columns:
                logger.info("Migration: Adding 'convo_gap_ema_seconds' column to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN convo_gap_ema_seconds REAL DEFAULT NULL")
                conn.commit()
            # Tension mining pointer
            if "last_tension_mined_message_ts" not in wind_columns:
                logger.info("Migration: Adding 'last_tension_mined_message_ts' column to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN last_tension_mined_message_ts INTEGER DEFAULT NULL")
                conn.commit()
            # Phase 4d: Mood system
            if "mood_state" not in wind_columns:
                logger.info("Migration: Adding mood columns to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN mood_state TEXT DEFAULT 'neutral'")
                conn.execute("ALTER TABLE wind_state ADD COLUMN mood_intensity REAL DEFAULT 0.5")
                conn.execute("ALTER TABLE wind_state ADD COLUMN mood_updated_at TEXT DEFAULT NULL")
                conn.commit()

        # Check pending_topics table for engagement columns (v8)
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='pending_topics'")
        if cursor.fetchone():
            cursor = conn.execute("PRAGMA table_info(pending_topics)")
            topic_columns = {row[1] for row in cursor.fetchall()}
            if "outcome" not in topic_columns:
                logger.info("Migration: Adding engagement columns to pending_topics table")
                conn.execute("ALTER TABLE pending_topics ADD COLUMN outcome TEXT DEFAULT NULL")
                conn.execute("ALTER TABLE pending_topics ADD COLUMN outcome_at TEXT DEFAULT NULL")
                conn.execute("ALTER TABLE pending_topics ADD COLUMN retry_count INTEGER DEFAULT 0")
                conn.execute("ALTER TABLE pending_topics ADD COLUMN last_retry_at TEXT DEFAULT NULL")
                conn.execute("ALTER TABLE pending_topics ADD COLUMN sent_message_id TEXT DEFAULT NULL")
                conn.commit()
            if "emotional_context" not in topic_columns:
                logger.info("Migration: Adding emotional_context column to pending_topics table")
                conn.execute("ALTER TABLE pending_topics ADD COLUMN emotional_context TEXT DEFAULT NULL")
                conn.commit()

        # Phase 4b: Check topic_feedback for undertaker column
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='topic_feedback'")
        if cursor.fetchone():
            cursor = conn.execute("PRAGMA table_info(topic_feedback)")
            feedback_columns = {row[1] for row in cursor.fetchall()}
            if "undertaker" not in feedback_columns:
                logger.info("Migration: Adding 'undertaker' column to topic_feedback table")
                conn.execute("ALTER TABLE topic_feedback ADD COLUMN undertaker INTEGER DEFAULT 0")
                conn.commit()

        # Migration v9: Remove FK constraint on messages.reply_to_id
        # Signal quote IDs are timestamps; they never match stored UUIDs, causing
        # INSERT OR IGNORE to silently drop rows. reply_to_id is advisory only.
        cursor = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'"
        )
        row = cursor.fetchone()
        if row and row[0] and "FOREIGN KEY" in row[0]:
            logger.info("Migration v9: Removing FK constraint from messages.reply_to_id")
            conn.execute("""
                CREATE TABLE messages_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT UNIQUE NOT NULL,
                    direction TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'direct',
                    content_type TEXT NOT NULL,
                    content_text TEXT,
                    content_media_path TEXT,
                    conversation_id TEXT,
                    reply_to_id TEXT,
                    sender_id TEXT,
                    sender_name TEXT,
                    timestamp INTEGER NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
                    processed INTEGER NOT NULL DEFAULT 0,
                    escalated INTEGER NOT NULL DEFAULT 0,
                    archived INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                INSERT INTO messages_new SELECT
                    id, message_id, direction, channel, content_type, content_text,
                    content_media_path, conversation_id, reply_to_id, sender_id, sender_name,
                    timestamp, created_at, processed, escalated, archived
                FROM messages
            """)
            conn.execute("DROP TABLE messages")
            conn.execute("ALTER TABLE messages_new RENAME TO messages")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_direction ON messages(direction, timestamp DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, timestamp DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_archived ON messages(archived, timestamp DESC)")
            conn.commit()

        # Migration v11: Add expires_at and detected_at to user_facts
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_facts'")
        if cursor.fetchone():
            cursor = conn.execute("PRAGMA table_info(user_facts)")
            fact_cols_v11 = {row[1] for row in cursor.fetchall()}
            if "expires_at" not in fact_cols_v11:
                logger.info("Migration v11: Adding 'expires_at' and 'detected_at' columns to user_facts")
                conn.execute("ALTER TABLE user_facts ADD COLUMN expires_at INTEGER")
                conn.execute("ALTER TABLE user_facts ADD COLUMN detected_at INTEGER")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_facts_expires ON user_facts(expires_at)"
                    " WHERE expires_at IS NOT NULL"
                )
                conn.commit()

        # Migration v12: rolling 24h fire timestamps for sliding window cap
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cols = {row[1] for row in conn.execute("PRAGMA table_info(wind_state)")}
            if "proactive_fire_times_json" not in cols:
                logger.info("Migration v12: Adding 'proactive_fire_times_json' column to wind_state table")
                conn.execute(
                    "ALTER TABLE wind_state ADD COLUMN proactive_fire_times_json TEXT DEFAULT NULL"
                )
                conn.commit()

        # Migration v13: user mood tracking columns
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cols = {row[1] for row in conn.execute("PRAGMA table_info(wind_state)")}
            if "user_mood_state" not in cols:
                logger.info("Migration v13: Adding user mood columns to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN user_mood_state TEXT DEFAULT 'neutral'")
                conn.execute("ALTER TABLE wind_state ADD COLUMN user_mood_intensity REAL DEFAULT 0.5")
                conn.execute("ALTER TABLE wind_state ADD COLUMN user_mood_updated_at TEXT DEFAULT NULL")
                conn.commit()

        # Migration v13 (cont.): notes table is created via SCHEMA_SQL (CREATE TABLE IF NOT EXISTS)
        # No ALTER TABLE needed — new table always created on startup if missing.

        # Migration v14: adaptive quiet start
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cols = {row[1] for row in conn.execute("PRAGMA table_info(wind_state)")}
            if "learned_quiet_start_minutes" not in cols:
                logger.info("Migration v14: Adding 'learned_quiet_start_minutes' column to wind_state table")
                conn.execute(
                    "ALTER TABLE wind_state ADD COLUMN learned_quiet_start_minutes INTEGER DEFAULT NULL"
                )
                conn.commit()

        # Migration v14: tasks table is created via SCHEMA_SQL (CREATE TABLE IF NOT EXISTS)
        # No ALTER TABLE needed — new table always created on startup if missing.

        # Migration v15: per-conversation end-of-day task tracking
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cols = {row[1] for row in conn.execute("PRAGMA table_info(wind_state)")}
            if "last_daily_tasks_at" not in cols:
                logger.info("Migration v15: Adding 'last_daily_tasks_at' column to wind_state table")
                conn.execute(
                    "ALTER TABLE wind_state ADD COLUMN last_daily_tasks_at TEXT DEFAULT NULL"
                )
                conn.commit()

        # Migration v16: wake-up procedure tracking
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cols = {row[1] for row in conn.execute("PRAGMA table_info(wind_state)")}
            if "last_wakeup_at" not in cols:
                logger.info("Migration v16: Adding 'last_wakeup_at' column to wind_state table")
                conn.execute(
                    "ALTER TABLE wind_state ADD COLUMN last_wakeup_at TEXT DEFAULT NULL"
                )
                conn.commit()

        # Migration v17: wake-up proactive scheduled send time
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cols = {row[1] for row in conn.execute("PRAGMA table_info(wind_state)")}
            if "wakeup_send_at" not in cols:
                logger.info("Migration v17: Adding 'wakeup_send_at' column to wind_state table")
                conn.execute(
                    "ALTER TABLE wind_state ADD COLUMN wakeup_send_at TEXT DEFAULT NULL"
                )
                conn.commit()

        # Migration v18: wind quiet samples rolling buffer
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='wind_quiet_samples'"
        )
        if not cursor.fetchone():
            logger.info("Migration v18: Creating 'wind_quiet_samples' table")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS wind_quiet_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    day_date TEXT NOT NULL,
                    last_inbound_minutes INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    UNIQUE(conversation_id, day_date)
                )
                """
            )
            conn.commit()

        # Migration v19: per-conversation settings (timezone, time awareness)
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='conversation_settings'"
        )
        if not cursor.fetchone():
            logger.info("Migration v19: Creating 'conversation_settings' table")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_settings (
                    conversation_id TEXT PRIMARY KEY,
                    timezone TEXT,
                    time_awareness INTEGER DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

        # Migration v20: translation support — add translated_text column to messages
        cursor = conn.execute("PRAGMA table_info(messages)")
        columns = {row["name"] for row in cursor.fetchall()}
        if "translated_text" not in columns:
            logger.info("Migration v20: Adding 'translated_text' column to messages")
            conn.execute("ALTER TABLE messages ADD COLUMN translated_text TEXT")
            conn.commit()

        # Migration v21: track when wind snooze was set + whether resume is unacknowledged
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cols = {row[1] for row in conn.execute("PRAGMA table_info(wind_state)")}
            if "wind_snooze_set_at" not in cols:
                logger.info("Migration v21: Adding 'wind_snooze_set_at' column to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN wind_snooze_set_at TEXT DEFAULT NULL")
                conn.commit()
            if "wind_snooze_resume_pending" not in cols:
                logger.info("Migration v21: Adding 'wind_snooze_resume_pending' column to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN wind_snooze_resume_pending INTEGER DEFAULT 0")
                conn.commit()

        # Migration v22: per-conversation calendar-day flag for first-of-day Wind framing
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wind_state'")
        if cursor.fetchone():
            cols = {row[1] for row in conn.execute("PRAGMA table_info(wind_state)")}
            if "morning_message_sent" not in cols:
                logger.info("Migration v22: Adding 'morning_message_sent' column to wind_state table")
                conn.execute("ALTER TABLE wind_state ADD COLUMN morning_message_sent INTEGER DEFAULT 0")
                conn.commit()

        # ============================================================
        # Schema v14 -> v15: Search Rework (hybrid vec + FTS retrieval)
        # ============================================================
        cursor = conn.execute("SELECT value FROM system_state WHERE key = 'schema_version'")
        row = cursor.fetchone()
        current_version = int(row[0]) if row else 0

        if current_version < 15:
            self._migrate_to_v15_search_rework(conn)

        # Check FTS integrity and rebuild if needed
        self._check_and_repair_fts_indexes(conn)

    def _migrate_to_v15_search_rework(self, conn: sqlite3.Connection) -> None:
        """Migrate to schema v15: hybrid retrieval + pinned_override.

        Fail-loud: any failure crashes the process via os._exit(78). NOTE that
        rollback is best-effort only — Python's sqlite3.executescript() issues
        an implicit COMMIT before running its script, so once
        _rebuild_tables_v15 has begun, partial table rebuilds are already
        persisted on disk. The conn.rollback() in the except block only undoes
        statements made via conn.execute() since the last implicit commit.

        Recovery from any failure: the operator MUST restore the pre-migration
        backup. The migration is idempotent for the additive parts (ALTERs and
        vec_<surface> creates use IF NOT EXISTS guards, and _bulk_reembed_v15
        wipes vec_<surface> on each run), so a re-run after backup restore is
        safe.

        Pre-deploy requirement: take a snapshot of db.sqlite. The Task 12
        runbook documents the exact command.
        """
        import time
        logger.info("Migration v15 starting (search rework)", extra={"action": "migrate_v15"})

        try:
            # --- Step 1: Schema additions (additive, idempotent ALTERs) ---

            facts_cols = [r[1] for r in conn.execute("PRAGMA table_info(user_facts)").fetchall()]
            if "pinned_override" not in facts_cols:
                logger.info("v15: adding user_facts.pinned_override")
                conn.execute("ALTER TABLE user_facts ADD COLUMN pinned_override INTEGER")
            if "embedding" not in facts_cols:
                logger.info("v15: adding user_facts.embedding (nullable, NOT NULL enforced after backfill)")
                conn.execute("ALTER TABLE user_facts ADD COLUMN embedding BLOB")

            summaries_cols = [r[1] for r in conn.execute("PRAGMA table_info(context_summaries)").fetchall()]
            if "embedding" not in summaries_cols:
                logger.info("v15: adding context_summaries.embedding")
                conn.execute("ALTER TABLE context_summaries ADD COLUMN embedding BLOB")

            conn.execute("CREATE INDEX IF NOT EXISTS idx_facts_pinned ON user_facts(pinned_override, conversation_id, active)")

            # --- Step 2: Wipe legacy nomic embeddings (incompatible dims) ---
            logger.info("v15: wiping legacy nomic embeddings (knowledge_chunks, notes)")
            conn.execute("UPDATE knowledge_chunks SET embedding = NULL")
            conn.execute("UPDATE notes SET embedding = NULL")

            # --- Step 3: Create vec0 virtual tables + delete triggers ---
            logger.info("v15: creating vec0 virtual tables and delete triggers")
            for vec_table in ("vec_user_facts", "vec_summaries", "vec_knowledge", "vec_notes"):
                conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {vec_table} USING vec0(embedding float[1024])")

            conn.executescript("""
                CREATE TRIGGER IF NOT EXISTS user_facts_vec_delete AFTER DELETE ON user_facts BEGIN
                    DELETE FROM vec_user_facts WHERE rowid = old.id;
                END;
                CREATE TRIGGER IF NOT EXISTS context_summaries_vec_delete AFTER DELETE ON context_summaries BEGIN
                    DELETE FROM vec_summaries WHERE rowid = old.id;
                END;
                CREATE TRIGGER IF NOT EXISTS knowledge_chunks_vec_delete AFTER DELETE ON knowledge_chunks BEGIN
                    DELETE FROM vec_knowledge WHERE rowid = old.id;
                END;
                CREATE TRIGGER IF NOT EXISTS notes_vec_delete AFTER DELETE ON notes BEGIN
                    DELETE FROM vec_notes WHERE rowid = old.id;
                END;
            """)

            # --- Step 3.5: Inventory legacy important=1 facts (lost in rebuild) ---
            # The new pinning model is whitelist + explicit pinned_override.
            # We intentionally do NOT translate important=1 -> pinned_override=1
            # (per design). But we MUST tell the operator which facts will lose
            # their pin so they can re-pin via `joi-admin facts pin <id>`.
            #
            # Filter out facts that will auto-pin post-migration without operator
            # action: whitelist matches OR source='admin' (operator-curated).
            from .pinning import CORE_FACT_KEYS
            important_rows = conn.execute(
                "SELECT id, conversation_id, category, key, source FROM user_facts WHERE important = 1 AND active = 1"
            ).fetchall()
            at_risk_rows = [
                r for r in important_rows
                if (r["category"], r["key"]) not in CORE_FACT_KEYS
                and r["source"] != "admin"
            ]
            if at_risk_rows:
                logger.warning(
                    "v15: legacy important=1 facts will lose their pin; re-pin via joi-admin",
                    extra={
                        "count": len(at_risk_rows),
                        "whitelist_covered": len(important_rows) - len(at_risk_rows),
                        "fact_ids": [r["id"] for r in at_risk_rows],
                        "action": "migrate_v15_lost_pins",
                    },
                )
                # Also write an audit row to system_state so the operator can
                # retrieve the list post-restart even if the journal rolled.
                import json
                conn.execute(
                    "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
                    (
                        "v15_lost_pin_audit",
                        json.dumps([
                            {"id": r["id"], "conversation_id": r["conversation_id"],
                             "category": r["category"], "key": r["key"]}
                            for r in at_risk_rows
                        ]),
                        int(time.time() * 1000),
                    ),
                )

            # --- Step 4: Bulk re-embed all rows ---
            self._bulk_reembed_v15(conn)

            # --- Step 5: Rebuild tables to enforce NOT NULL + drop legacy `important` ---
            self._rebuild_tables_v15(conn)

            # --- Step 6: Bump version + cutover marker ---
            conn.execute(
                "UPDATE system_state SET value = '15', updated_at = ? WHERE key = 'schema_version'",
                (int(time.time() * 1000),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
                ("search_v2_migrated", "1", int(time.time() * 1000)),
            )
            conn.commit()
            logger.info("Migration v15 complete", extra={"action": "migrate_v15_done"})

        except Exception as e:
            conn.rollback()
            logger.critical(
                "Migration v15 failed — partial schema state may be persisted on disk; "
                "RESTORE pre-migration backup before next start",
                extra={"error": str(e), "action": "migrate_v15_fatal"},
            )
            os._exit(78)

    def _bulk_reembed_v15(self, conn: sqlite3.Connection) -> None:
        """Re-embed every row across all four surfaces. Fail-loud on any failure.

        Each row's embedding goes into TWO places: the main table BLOB column
        and the matching vec_<surface> virtual table (rowid match).
        """
        import time

        surfaces = [
            # (main_table, vec_table, select_sql, embed_input_fn)
            (
                "user_facts",
                "vec_user_facts",
                "SELECT id, category, key, value FROM user_facts",
                lambda row: _embed_input_for_fact(row["category"], row["key"], row["value"]),
            ),
            (
                "context_summaries",
                "vec_summaries",
                "SELECT id, summary_text FROM context_summaries",
                lambda row: _embed_input_for_summary(row["summary_text"]),
            ),
            (
                "knowledge_chunks",
                "vec_knowledge",
                "SELECT id, title, content FROM knowledge_chunks",
                lambda row: _embed_input_for_chunk(row["title"], row["content"]),
            ),
            (
                "notes",
                "vec_notes",
                "SELECT id, title, content FROM notes",
                lambda row: _embed_input_for_note(row["title"], row["content"]),
            ),
        ]

        for main_table, vec_table, select_sql, embed_fn in surfaces:
            # Wipe vec_<surface> first so a re-run after partial failure starts
            # clean. The vec_<surface> rows from the prior run would otherwise
            # cause UNIQUE rowid violations on the new INSERT.
            conn.execute(f"DELETE FROM {vec_table}")

            count_row = conn.execute(f"SELECT COUNT(*) FROM {main_table}").fetchone()
            total = count_row[0] if count_row else 0
            logger.info(
                "v15 reembed: starting surface",
                extra={"surface": main_table, "total": total, "action": "migrate_v15_reembed"},
            )

            t0 = time.time()
            processed = 0
            for row in conn.execute(select_sql):
                text = embed_fn(row)
                vec_bytes = self._get_embedding(text)
                if vec_bytes is None or len(vec_bytes) != 4096:
                    raise RuntimeError(
                        f"v15 reembed failed for {main_table} id={row['id']}: "
                        f"expected 4096 bytes (1024 float32), got "
                        f"{len(vec_bytes) if vec_bytes else 'None'}. "
                        f"Check JOI_EMBEDDING_MODEL=bge-m3 and Ollama health."
                    )
                conn.execute(
                    f"UPDATE {main_table} SET embedding = ? WHERE id = ?",
                    (vec_bytes, row["id"]),
                )
                conn.execute(
                    f"INSERT INTO {vec_table} (rowid, embedding) VALUES (?, ?)",
                    (row["id"], vec_bytes),
                )
                processed += 1
                if processed % 100 == 0:
                    logger.info(
                        "v15 reembed: progress",
                        extra={
                            "surface": main_table,
                            "processed": processed,
                            "total": total,
                            "elapsed_s": round(time.time() - t0, 1),
                            "action": "migrate_v15_reembed",
                        },
                    )

            logger.info(
                "v15 reembed: surface complete",
                extra={
                    "surface": main_table,
                    "processed": processed,
                    "elapsed_s": round(time.time() - t0, 1),
                    "action": "migrate_v15_reembed_done",
                },
            )

    def _rebuild_tables_v15(self, conn: sqlite3.Connection) -> None:
        """Rebuild main tables to enforce NOT NULL on embedding and drop `important`.

        SQLite has no direct ALTER COLUMN ... NOT NULL. Pattern:
        CREATE NEW with constraints, INSERT FROM OLD, DROP OLD, RENAME NEW.
        Indexes and triggers attached to the old table are dropped automatically;
        we recreate them via SCHEMA_SQL after the rebuild.

        IMPORTANT: rowids are preserved via explicit `INSERT INTO new (id, ...)
        SELECT id, ... FROM old`. This is load-bearing — the FTS5 mirror tables
        (user_facts_fts, summaries_fts, knowledge_fts, notes_fts) are NOT
        dropped here (they are separate virtual tables) and they reference
        rows by rowid. If we let SQLite auto-assign new rowids, the FTS5
        mirror would point at stale data and queries would silently corrupt.
        Same applies to the vec_<surface> mirrors created in step 3 above.
        """
        logger.info("v15: rebuilding tables to enforce NOT NULL + drop legacy")

        # --- user_facts ---
        # New schema OMITS legacy `important` column.
        conn.executescript("""
            CREATE TABLE user_facts_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT,
                category TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 0.5,
                source TEXT NOT NULL DEFAULT 'inferred',
                learned_at INTEGER NOT NULL,
                last_verified_at INTEGER,
                pinned_override INTEGER,
                embedding BLOB NOT NULL,
                expires_at INTEGER,
                detected_at INTEGER,
                active INTEGER NOT NULL DEFAULT 1,
                UNIQUE(conversation_id, category, key)
            );
            INSERT INTO user_facts_new (
                id, conversation_id, category, key, value, confidence, source,
                learned_at, last_verified_at, pinned_override, embedding,
                expires_at, detected_at, active
            )
            SELECT id, conversation_id, category, key, value, confidence, source,
                   learned_at, last_verified_at, pinned_override, embedding,
                   expires_at, detected_at, active
            FROM user_facts;
            DROP TABLE user_facts;
            ALTER TABLE user_facts_new RENAME TO user_facts;
        """)

        # --- context_summaries ---
        # Column order matches SCHEMA_SQL: id, conversation_id, summary_type,
        # period_start, period_end, summary_text, key_points_json, message_count,
        # embedding, created_at
        conn.executescript("""
            CREATE TABLE context_summaries_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL DEFAULT '',
                summary_type TEXT NOT NULL,
                period_start INTEGER NOT NULL,
                period_end INTEGER NOT NULL,
                summary_text TEXT NOT NULL,
                key_points_json TEXT,
                message_count INTEGER,
                embedding BLOB NOT NULL,
                created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000)
            );
            INSERT INTO context_summaries_new (
                id, conversation_id, summary_type, period_start, period_end,
                summary_text, key_points_json, message_count, embedding, created_at
            )
            SELECT id, conversation_id, summary_type, period_start, period_end,
                   summary_text, key_points_json, message_count, embedding, created_at
            FROM context_summaries;
            DROP TABLE context_summaries;
            ALTER TABLE context_summaries_new RENAME TO context_summaries;
        """)

        # --- knowledge_chunks ---
        # Preserves UNIQUE(scope, source, chunk_index) constraint from SCHEMA_SQL.
        conn.executescript("""
            CREATE TABLE knowledge_chunks_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                chunk_index INTEGER NOT NULL DEFAULT 0,
                metadata_json TEXT,
                embedding BLOB NOT NULL,
                created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
                UNIQUE(scope, source, chunk_index)
            );
            INSERT INTO knowledge_chunks_new (
                id, scope, source, title, content, chunk_index, metadata_json,
                embedding, created_at
            )
            SELECT id, scope, source, title, content, chunk_index, metadata_json,
                   embedding, created_at
            FROM knowledge_chunks;
            DROP TABLE knowledge_chunks;
            ALTER TABLE knowledge_chunks_new RENAME TO knowledge_chunks;
        """)

        # --- notes ---
        # remind_at is TEXT (not INTEGER) per SCHEMA_SQL; content has NOT NULL DEFAULT ''.
        conn.executescript("""
            CREATE TABLE notes_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                embedding BLOB NOT NULL,
                remind_at TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO notes_new (
                id, conversation_id, title, content, embedding, remind_at,
                created_at, updated_at, archived
            )
            SELECT id, conversation_id, title, content, embedding, remind_at,
                   created_at, updated_at, archived
            FROM notes;
            DROP TABLE notes;
            ALTER TABLE notes_new RENAME TO notes;
        """)

        # All FTS triggers/indexes were dropped with the old tables.
        # Re-running the full SCHEMA_SQL recreates them via IF NOT EXISTS guards.
        logger.info("v15: re-running SCHEMA_SQL to recreate triggers/indexes/FTS")
        conn.executescript(SCHEMA_SQL)

    def _check_and_repair_fts_indexes(self, conn: sqlite3.Connection) -> None:
        """Check FTS index integrity and repair if out of sync."""
        integrity = self._check_fts_integrity_internal(conn)
        for index_name, status in integrity.items():
            if not status["ok"]:
                if status["fts_count"] == 0 and status["main_count"] > 0:
                    # Empty FTS with data - rebuild
                    logger.info(
                        "FTS index %s is empty but main table has %d rows - rebuilding",
                        index_name, status["main_count"]
                    )
                    self._rebuild_fts_index_internal(conn, index_name)
                else:
                    # Count mismatch - log warning, don't auto-rebuild (might lose data)
                    logger.warning(
                        "FTS index %s out of sync: FTS=%d, main=%d (diff=%d). "
                        "Run rebuild_fts_index('%s') to repair.",
                        index_name, status["fts_count"], status["main_count"],
                        status["difference"], index_name
                    )

    def _check_fts_integrity_internal(self, conn: sqlite3.Connection) -> dict:
        """Internal: Check FTS integrity without acquiring new connection."""
        results = {}

        # Define FTS tables and their corresponding main tables
        fts_configs = [
            ("user_facts_fts", "user_facts", None),
            ("summaries_fts", "context_summaries", None),
            ("knowledge_fts", "knowledge_chunks", None),
            ("notes_fts", "notes", None),
        ]

        for fts_table, main_table, where_clause in fts_configs:
            try:
                # Count FTS rows
                cursor = conn.execute(f"SELECT COUNT(*) FROM {fts_table}")
                fts_count = cursor.fetchone()[0]

                # Count main table rows
                if where_clause:
                    cursor = conn.execute(f"SELECT COUNT(*) FROM {main_table} WHERE {where_clause}")
                else:
                    cursor = conn.execute(f"SELECT COUNT(*) FROM {main_table}")
                main_count = cursor.fetchone()[0]

                difference = abs(fts_count - main_count)
                results[fts_table] = {
                    "ok": difference == 0,
                    "fts_count": fts_count,
                    "main_count": main_count,
                    "difference": difference,
                }
            except sqlite3.OperationalError as e:
                results[fts_table] = {
                    "ok": False,
                    "error": str(e),
                    "fts_count": 0,
                    "main_count": 0,
                    "difference": 0,
                }

        return results

    def _rebuild_fts_index_internal(self, conn: sqlite3.Connection, index_name: str) -> bool:
        """Internal: Rebuild a specific FTS index."""
        try:
            conn.execute(f"INSERT INTO {index_name}({index_name}) VALUES('rebuild')")
            conn.commit()
            logger.info("Rebuilt FTS index", extra={"index": index_name, "action": "fts_rebuild"})
            return True
        except sqlite3.OperationalError as e:
            logger.error("Failed to rebuild FTS index", extra={"index": index_name, "error": str(e)})
            return False

    # --- Note Operations ---

    def add_note(
        self,
        conversation_id: str,
        title: str,
        content: str,
        remind_at: Optional[str] = None,
    ) -> int:
        """Insert a new note. Returns the new note id."""
        now_ms = int(time.time() * 1000)
        conn = self._connect()
        vec_bytes = self._embed_or_fail(
            _embed_input_for_note(title, content),
            surface="notes",
            key_for_log=f"{conversation_id}/{title[:40]}",
        )
        with write_txn(conn):
            cursor = conn.execute(
                """
                INSERT INTO notes (conversation_id, title, content, embedding,
                                   remind_at, created_at, updated_at, archived)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (conversation_id, title, content, vec_bytes, remind_at, now_ms, now_ms),
            )
            note_id = cursor.lastrowid
            assert note_id is not None, "INSERT into notes did not return a rowid"
            self._mirror_vec(conn, "vec_notes", note_id, vec_bytes)
        return note_id

    def get_note_by_title(self, conversation_id: str, title: str) -> Optional[dict]:
        """
        Find active note by title (case-insensitive partial/substring match).
        Returns a row dict or None.
        """
        conn = self._connect()
        escaped = title.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        cursor = conn.execute(
            """
            SELECT id, conversation_id, title, content, embedding, remind_at, created_at, updated_at, archived
            FROM notes
            WHERE conversation_id = ? AND LOWER(title) LIKE LOWER(?) ESCAPE '\\' AND archived = 0
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (conversation_id, f"%{escaped}%"),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def append_note_content(self, note_id: int, text: str) -> None:
        """Append text to a note's content and recompute embedding."""
        now_ms = int(time.time() * 1000)
        conn = self._connect()
        row = conn.execute(
            "SELECT title, content FROM notes WHERE id = ?", (note_id,)
        ).fetchone()
        if not row:
            return
        new_content = row["content"] + ("\n" if row["content"] else "") + text
        title = row["title"]
        vec_bytes = self._embed_or_fail(
            _embed_input_for_note(title, new_content),
            surface="notes",
            key_for_log=f"id={note_id}",
        )
        with write_txn(conn):
            conn.execute(
                "UPDATE notes SET content = ?, embedding = ?, updated_at = ? WHERE id = ?",
                (new_content, vec_bytes, now_ms, note_id),
            )
            self._mirror_vec(conn, "vec_notes", note_id, vec_bytes)
        logger.info("Note appended", extra={"note_id": note_id, "action": "note_append"})

    def replace_note_content(self, note_id: int, new_content: str) -> None:
        """Replace note content entirely and recompute embedding."""
        now_ms = int(time.time() * 1000)
        conn = self._connect()
        row = conn.execute(
            "SELECT title FROM notes WHERE id = ?", (note_id,)
        ).fetchone()
        if not row:
            return
        title = row["title"]
        vec_bytes = self._embed_or_fail(
            _embed_input_for_note(title, new_content),
            surface="notes",
            key_for_log=f"id={note_id}",
        )
        with write_txn(conn):
            conn.execute(
                "UPDATE notes SET content = ?, embedding = ?, updated_at = ? WHERE id = ?",
                (new_content, vec_bytes, now_ms, note_id),
            )
            self._mirror_vec(conn, "vec_notes", note_id, vec_bytes)
        logger.info("Note replaced", extra={"note_id": note_id, "action": "note_replace"})

    def archive_note(self, note_id: int) -> None:
        """Soft-delete a note by setting archived=1."""
        now_ms = int(time.time() * 1000)
        conn = self._connect()
        conn.execute(
            "UPDATE notes SET archived = 1, updated_at = ? WHERE id = ?",
            (now_ms, note_id),
        )
        conn.commit()
        logger.debug("Note archived", extra={"note_id": note_id, "action": "note_archive"})

    def list_notes(self, conversation_id: str) -> list:
        """Return all active notes for a conversation, newest first."""
        conn = self._connect()
        cursor = conn.execute(
            """
            SELECT id, conversation_id, title, content, embedding, remind_at, created_at, updated_at, archived
            FROM notes
            WHERE conversation_id = ? AND archived = 0
            ORDER BY updated_at DESC
            """,
            (conversation_id,),
        )
        return [dict(row) for row in cursor.fetchall()]

    def search_notes(self, conversation_id: str, query: str, limit: int = 5) -> list:
        """Hybrid (vector + FTS) search over notes for a conversation.

        Returns a list of row dicts in fused-rank order.
        Dict keys: id, conversation_id, title, content, embedding,
                   remind_at, created_at, updated_at, archived.
        """
        from . import hybrid as _hybrid

        if not query:
            return []
        conn = self._connect()

        pre_sql = "SELECT id FROM notes WHERE conversation_id = ? AND archived = 0"
        eligible = _hybrid.eligible_rowids(conn, pre_sql, [conversation_id])
        if len(eligible) > ELIGIBLE_CAP:
            logger.warning(
                "hybrid_search.eligible_capped",
                extra={
                    "surface": "notes",
                    "conversation_id": conversation_id,
                    "total": len(eligible),
                    "cap": ELIGIBLE_CAP,
                    "action": "eligible_cap",
                },
            )
            eligible = eligible[:ELIGIBLE_CAP]
        if not eligible:
            return []

        query_vec = self._get_embedding(query)
        if query_vec is None or len(query_vec) != 4096:
            logger.warning(
                "hybrid_search.embed_failed",
                extra={"surface": "notes", "conversation_id": conversation_id, "action": "embed_fail"},
            )
            return []

        vec_hits = _hybrid.vec_search(conn, "vec_notes", query_vec, eligible)
        fts_hits = _hybrid.fts_search(
            conn, "notes_fts", self._sanitize_fts_query(query), eligible,
        )
        fused = _hybrid.rrf_fuse([vec_hits, fts_hits])

        logger.info(
            "hybrid_search.executed",
            extra={
                "surface": "notes",
                "conversation_id": conversation_id,
                "query_len": len(query),
                "vec_hits": len(vec_hits),
                "fts_hits": len(fts_hits),
                "fused_unique": len(fused),
                "action": "hybrid_search",
            },
        )

        top_ids = [rowid for rowid, _ in fused[:limit]]
        if not top_ids:
            return []
        placeholders = ",".join("?" for _ in top_ids)
        rows = conn.execute(
            f"""
            SELECT id, conversation_id, title, content, embedding,
                   remind_at, created_at, updated_at, archived
            FROM notes WHERE id IN ({placeholders})
            """,
            top_ids,
        ).fetchall()
        by_id = {row["id"]: row for row in rows}
        return [dict(by_id[rid]) for rid in top_ids if rid in by_id]

    def set_note_remind_at(self, note_id: int, remind_at: Optional[str]) -> None:
        """Set or clear the remind_at timestamp for a note (ISO8601 UTC string or None)."""
        now_ms = int(time.time() * 1000)
        conn = self._connect()
        conn.execute(
            "UPDATE notes SET remind_at = ?, updated_at = ? WHERE id = ?",
            (remind_at, now_ms, note_id),
        )
        conn.commit()
        logger.info("Note remind_at set", extra={"note_id": note_id, "remind_at": remind_at, "action": "note_remind_set"})

    def get_due_note_reminders(self) -> list:
        """Return all non-archived notes whose remind_at <= now (ISO8601 UTC comparison)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        cursor = conn.execute(
            """
            SELECT id, conversation_id, title, content, embedding, remind_at, created_at, updated_at, archived
            FROM notes
            WHERE remind_at IS NOT NULL AND remind_at <= ? AND archived = 0
            """,
            (now_iso,),
        )
        return [dict(row) for row in cursor.fetchall()]

    def clear_note_remind_at(self, note_id: int) -> None:
        """Clear remind_at after it fires (one-time only)."""
        self.set_note_remind_at(note_id, None)

    # --- Task Operations ---

    @staticmethod
    def _normalize_list_name(name: str) -> str:
        return name.strip().lower()

    def add_task(self, conversation_id: str, list_name: str, item_text: str) -> int:
        """Insert a new task item. Returns the new task id."""
        now_ms = int(time.time() * 1000)
        list_name = self._normalize_list_name(list_name)
        item_text = item_text.strip()
        conn = self._connect()

        # Deduplicate: return existing active item rather than inserting duplicate
        existing = conn.execute(
            """
            SELECT id FROM tasks
            WHERE conversation_id = ? AND list_name = ? AND item_text = ?
              AND archived = 0 AND done = 0
            LIMIT 1
            """,
            (conversation_id, list_name, item_text),
        ).fetchone()
        if existing:
            logger.debug("Task already exists, skipping insert", extra={
                "task_id": existing[0],
                "conversation_id": conversation_id,
                "list_name": list_name,
                "action": "task_add_skipped",
            })
            return existing[0]

        cursor = conn.execute(
            """
            INSERT INTO tasks (conversation_id, list_name, item_text, done, created_at, archived)
            VALUES (?, ?, ?, 0, ?, 0)
            """,
            (conversation_id, list_name, item_text, now_ms),
        )
        conn.commit()
        task_id = cursor.lastrowid or 0
        logger.debug("Task added", extra={
            "task_id": task_id,
            "conversation_id": conversation_id,
            "list_name": list_name,
            "action": "task_add",
        })
        return task_id

    def get_tasks(self, conversation_id: str, list_name: str, include_archived: bool = False) -> list:
        """Return tasks for a list, ordered by created_at."""
        list_name = self._normalize_list_name(list_name)
        conn = self._connect()
        where = "conversation_id = ? AND list_name = ?"
        params: list = [conversation_id, list_name]
        if not include_archived:
            where += " AND archived = 0"
        cursor = conn.execute(
            f"SELECT id, conversation_id, list_name, item_text, done, created_at, done_at, archived"
            f" FROM tasks WHERE {where} ORDER BY created_at ASC",
            params,
        )
        return [dict(row) for row in cursor.fetchall()]

    def get_task_lists(self, conversation_id: str) -> list:
        """Return distinct active list names for a conversation, alphabetically."""
        conn = self._connect()
        cursor = conn.execute(
            "SELECT DISTINCT list_name FROM tasks"
            " WHERE conversation_id = ? AND archived = 0"
            " ORDER BY list_name ASC",
            (conversation_id,),
        )
        return [row[0] for row in cursor.fetchall()]

    def mark_task_done(self, task_id: int) -> None:
        """Mark a task item as done."""
        now_ms = int(time.time() * 1000)
        conn = self._connect()
        conn.execute(
            "UPDATE tasks SET done = 1, done_at = ? WHERE id = ?",
            (now_ms, task_id),
        )
        conn.commit()
        logger.debug("Task marked done", extra={"task_id": task_id, "action": "task_done"})

    def reopen_task(self, task_id: int) -> None:
        """Reopen a done task item."""
        conn = self._connect()
        conn.execute(
            "UPDATE tasks SET done = 0, done_at = NULL WHERE id = ?",
            (task_id,),
        )
        conn.commit()
        logger.debug("Task reopened", extra={"task_id": task_id, "action": "task_reopen"})

    def archive_task(self, task_id: int) -> None:
        """Soft-delete a single task item."""
        conn = self._connect()
        conn.execute("UPDATE tasks SET archived = 1 WHERE id = ?", (task_id,))
        conn.commit()
        logger.debug("Task archived", extra={"task_id": task_id, "action": "task_archive"})

    def archive_task_list(self, conversation_id: str, list_name: str) -> int:
        """Soft-delete all items in a list. Returns count archived."""
        list_name = self._normalize_list_name(list_name)
        conn = self._connect()
        cursor = conn.execute(
            "UPDATE tasks SET archived = 1"
            " WHERE conversation_id = ? AND list_name = ? AND archived = 0",
            (conversation_id, list_name),
        )
        conn.commit()
        count = cursor.rowcount
        logger.info("Task list archived", extra={
            "conversation_id": conversation_id,
            "list_name": list_name,
            "count": count,
            "action": "task_list_archive",
        })
        return count

    def hard_delete_tasks(self, conversation_id: Optional[str] = None) -> int:
        """Hard-delete task rows. If conversation_id given, scoped to that conversation."""
        conn = self._connect()
        if conversation_id:
            cursor = conn.execute(
                "DELETE FROM tasks WHERE conversation_id = ?", (conversation_id,)
            )
        else:
            cursor = conn.execute("DELETE FROM tasks")
        conn.commit()
        return cursor.rowcount

    def check_fts_integrity(self) -> dict:
        """
        Check integrity of all FTS indexes.

        Returns dict with status for each FTS table:
        {
            "user_facts_fts": {"ok": True, "fts_count": 100, "main_count": 100, "difference": 0},
            "summaries_fts": {"ok": False, "fts_count": 50, "main_count": 55, "difference": 5},
            ...
        }
        """
        conn = self._connect()
        return self._check_fts_integrity_internal(conn)

    def rebuild_fts_index(self, index_name: str) -> tuple[bool, str]:
        """
        Rebuild a specific FTS index.

        Args:
            index_name: One of 'user_facts_fts', 'summaries_fts', 'knowledge_fts', 'notes_fts'

        Returns:
            (success, message)
        """
        valid_indexes = ["user_facts_fts", "summaries_fts", "knowledge_fts", "notes_fts"]
        if index_name not in valid_indexes:
            return False, f"Invalid index name. Must be one of: {valid_indexes}"

        conn = self._connect()

        # Get counts before rebuild
        integrity_before = self._check_fts_integrity_internal(conn)
        before = integrity_before.get(index_name, {})

        # Rebuild
        success = self._rebuild_fts_index_internal(conn, index_name)
        if not success:
            return False, "rebuild_failed"

        # Get counts after rebuild
        integrity_after = self._check_fts_integrity_internal(conn)
        after = integrity_after.get(index_name, {})

        return True, f"Rebuilt {index_name}: {before.get('fts_count', 0)} -> {after.get('fts_count', 0)} rows"

    def rebuild_all_fts_indexes(self) -> dict:
        """
        Rebuild all FTS indexes.

        Returns dict with results for each index.
        """
        results = {}
        for index_name in ["user_facts_fts", "summaries_fts", "knowledge_fts", "notes_fts"]:
            success, message = self.rebuild_fts_index(index_name)
            results[index_name] = {"success": success, "message": message}
        return results

    def close(self) -> None:
        """Close all database connections for all threads."""
        with self._all_connections_lock:
            for conn in self._all_connections:
                try:
                    conn.close()
                except Exception:
                    pass
            self._all_connections.clear()
        self._local.conn = None

    # --- Message Operations ---

    def store_message(
        self,
        message_id: str,
        direction: str,
        content_type: str,
        content_text: Optional[str],
        timestamp: int,
        channel: str = "direct",
        conversation_id: Optional[str] = None,
        reply_to_id: Optional[str] = None,
        content_media_path: Optional[str] = None,
        sender_id: Optional[str] = None,
        sender_name: Optional[str] = None,
    ) -> int:
        """
        Store a message in the database.

        Args:
            message_id: Unique message identifier (from Signal)
            direction: 'inbound' or 'outbound'
            content_type: 'text', 'reaction', etc.
            content_text: Message text content
            timestamp: Unix epoch milliseconds
            channel: 'direct' or 'critical'
            conversation_id: Conversation/thread ID
            reply_to_id: Message ID being replied to
            content_media_path: Local path if media attachment
            sender_id: Sender's transport ID (phone number for Signal)
            sender_name: Sender's display name

        Returns:
            Database row ID of inserted message
        """
        conn = self._connect()
        now_ms = int(time.time() * 1000)

        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO messages (
                message_id, direction, channel, content_type, content_text,
                content_media_path, conversation_id, reply_to_id, sender_id, sender_name,
                timestamp, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id, direction, channel, content_type, content_text,
                content_media_path, conversation_id, reply_to_id, sender_id, sender_name,
                timestamp, now_ms
            )
        )
        conn.commit()

        # Update last_interaction_at for inbound messages
        if direction == "inbound":
            self.set_state("last_interaction_at", str(now_ms))

        logger.debug("Stored message", extra={"direction": direction, "message_id": message_id})
        return cursor.lastrowid if cursor.rowcount > 0 else 0

    def update_translated_text(self, message_id: str, translated_text: str) -> None:
        """
        Set the translated_text for an already-stored message.

        Used by translation pipeline to store the English version after
        the original has been stored.
        """
        conn = self._connect()
        conn.execute(
            "UPDATE messages SET translated_text = ? WHERE message_id = ?",
            (translated_text, message_id),
        )
        conn.commit()

    def get_recent_messages(
        self,
        limit: int = 20,
        conversation_id: Optional[str] = None,
        content_type: str = "text",
        since_ts: Optional[int] = None,
        include_archived: bool = False,
    ) -> List[Message]:
        """
        Get recent messages for LLM context.

        Args:
            limit: Maximum number of messages to return
            conversation_id: Filter by conversation (optional)
            content_type: Filter by content type (default: text)
            since_ts: Only return messages with timestamp >= this value (ms, optional)
            include_archived: If True, include messages marked archived=1
                (compacted by consolidator). Default False preserves existing
                caller behavior — they want only live messages.

        Returns:
            List of Message objects, oldest first (for context building)
        """
        conn = self._connect()
        _archived_clause = "" if include_archived else "AND archived = 0"

        if conversation_id:
            if since_ts is not None:
                cursor = conn.execute(
                    f"""
                    SELECT id, message_id, direction, channel, content_type,
                           content_text, conversation_id, reply_to_id, timestamp, created_at,
                           archived, sender_id, sender_name, translated_text
                    FROM messages
                    WHERE content_type = ? AND conversation_id = ? {_archived_clause}
                      AND timestamp >= ?
                    ORDER BY timestamp DESC
                    LIMIT ?
                    """,
                    (content_type, conversation_id, since_ts, limit)
                )
            else:
                cursor = conn.execute(
                    f"""
                    SELECT id, message_id, direction, channel, content_type,
                           content_text, conversation_id, reply_to_id, timestamp, created_at,
                           archived, sender_id, sender_name, translated_text
                    FROM messages
                    WHERE content_type = ? AND conversation_id = ? {_archived_clause}
                    ORDER BY timestamp DESC
                    LIMIT ?
                    """,
                    (content_type, conversation_id, limit)
                )
        else:
            if since_ts is not None:
                cursor = conn.execute(
                    f"""
                    SELECT id, message_id, direction, channel, content_type,
                           content_text, conversation_id, reply_to_id, timestamp, created_at,
                           archived, sender_id, sender_name, translated_text
                    FROM messages
                    WHERE content_type = ? {_archived_clause}
                      AND timestamp >= ?
                    ORDER BY timestamp DESC
                    LIMIT ?
                    """,
                    (content_type, since_ts, limit)
                )
            else:
                cursor = conn.execute(
                    f"""
                    SELECT id, message_id, direction, channel, content_type,
                           content_text, conversation_id, reply_to_id, timestamp, created_at,
                           archived, sender_id, sender_name, translated_text
                    FROM messages
                    WHERE content_type = ? {_archived_clause}
                    ORDER BY timestamp DESC
                    LIMIT ?
                    """,
                    (content_type, limit)
                )

        rows = cursor.fetchall()

        # Convert to Message objects and reverse to get oldest-first order
        messages = [
            Message(
                id=row["id"],
                message_id=row["message_id"],
                direction=row["direction"],
                channel=row["channel"],
                content_type=row["content_type"],
                content_text=row["content_text"],
                conversation_id=row["conversation_id"],
                reply_to_id=row["reply_to_id"],
                timestamp=row["timestamp"],
                created_at=row["created_at"],
                archived=bool(row["archived"]),
                sender_id=row["sender_id"],
                sender_name=row["sender_name"],
                translated_text=row["translated_text"],
            )
            for row in rows
        ]

        return list(reversed(messages))

    def get_oldest_messages(
        self,
        limit: int = 20,
        conversation_id: Optional[str] = None,
        content_type: str = "text",
        after_ts: Optional[int] = None,
    ) -> List[Message]:
        """
        Get oldest messages for compaction or tension mining.

        Args:
            limit: Maximum number of messages to return
            conversation_id: Filter by conversation (required for compaction)
            content_type: Filter by content type (default: text)
            after_ts: If set, only return messages with timestamp > after_ts (epoch ms)

        Returns:
            List of Message objects, oldest first
        """
        conn = self._connect()

        if conversation_id:
            if after_ts is not None:
                cursor = conn.execute(
                    """
                    SELECT id, message_id, direction, channel, content_type,
                           content_text, conversation_id, reply_to_id, timestamp, created_at,
                           archived, sender_id, sender_name, translated_text
                    FROM messages
                    WHERE content_type = ? AND conversation_id = ? AND archived = 0
                      AND timestamp > ?
                    ORDER BY timestamp ASC
                    LIMIT ?
                    """,
                    (content_type, conversation_id, after_ts, limit)
                )
            else:
                cursor = conn.execute(
                    """
                    SELECT id, message_id, direction, channel, content_type,
                           content_text, conversation_id, reply_to_id, timestamp, created_at,
                           archived, sender_id, sender_name, translated_text
                    FROM messages
                    WHERE content_type = ? AND conversation_id = ? AND archived = 0
                    ORDER BY timestamp ASC
                    LIMIT ?
                    """,
                    (content_type, conversation_id, limit)
                )
        else:
            cursor = conn.execute(
                """
                SELECT id, message_id, direction, channel, content_type,
                       content_text, conversation_id, reply_to_id, timestamp, created_at,
                       archived, sender_id, sender_name, translated_text
                FROM messages
                WHERE content_type = ? AND archived = 0
                ORDER BY timestamp ASC
                LIMIT ?
                """,
                (content_type, limit)
            )

        rows = cursor.fetchall()

        return [
            Message(
                id=row["id"],
                message_id=row["message_id"],
                direction=row["direction"],
                channel=row["channel"],
                content_type=row["content_type"],
                content_text=row["content_text"],
                conversation_id=row["conversation_id"],
                reply_to_id=row["reply_to_id"],
                timestamp=row["timestamp"],
                created_at=row["created_at"],
                archived=bool(row["archived"]),
                sender_id=row["sender_id"],
                sender_name=row["sender_name"],
                translated_text=row["translated_text"],
            )
            for row in rows
        ]

    def get_message_count(self, direction: Optional[str] = None, since_ms: Optional[int] = None, include_archived: bool = False) -> int:
        """Count messages, optionally filtered by direction and time."""
        conn = self._connect()

        query = "SELECT COUNT(*) FROM messages WHERE 1=1"
        params: List[Any] = []

        if not include_archived:
            query += " AND archived = 0"

        if direction:
            query += " AND direction = ?"
            params.append(direction)

        if since_ms:
            query += " AND timestamp > ?"
            params.append(since_ms)

        cursor = conn.execute(query, params)
        return cursor.fetchone()[0]

    def has_messages_since(self, conversation_id: str, since_ms: int) -> bool:
        """True if the conversation stored any message, in or out, at or after since_ms (when Joi
        stored it, archived ones too): it went on, e.g. someone wrote and she answered."""
        row = self._connect().execute(
            "SELECT 1 FROM messages WHERE conversation_id = ? AND created_at >= ? LIMIT 1",
            (conversation_id, since_ms),
        ).fetchone()
        return row is not None

    # --- System State Operations ---

    def get_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """Get a system state value."""
        conn = self._connect()
        cursor = conn.execute(
            "SELECT value FROM system_state WHERE key = ?",
            (key,)
        )
        row = cursor.fetchone()
        return row["value"] if row else default

    def add_alert(self, kind: str, detail: Optional[str] = None, conversation_id: Optional[str] = None) -> int:
        """Queue an alert about something that happened to Joi (None = for the owner). Returns its id."""
        conn = self._connect()
        cursor = conn.execute(
            "INSERT INTO joi_alerts (kind, detail, conversation_id, created_at) VALUES (?, ?, ?, ?)",
            (kind, detail, conversation_id, int(time.time() * 1000)),
        )
        conn.commit()
        return cursor.lastrowid

    def has_alert_since(self, kind: str, since_ms: int) -> bool:
        """True if an alert of this kind was created at or after since_ms (delivered or not)."""
        row = self._connect().execute(
            "SELECT 1 FROM joi_alerts WHERE kind = ? AND created_at >= ? LIMIT 1", (kind, since_ms)
        ).fetchone()
        return row is not None

    def get_pending_alerts(self) -> List[Dict[str, Any]]:
        """Return undelivered alerts, oldest first."""
        conn = self._connect()
        rows = conn.execute(
            """
            SELECT id, kind, detail, conversation_id, created_at, message_text
            FROM joi_alerts WHERE delivered_at IS NULL ORDER BY id
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def set_alert_message(self, alert_ids: List[int], text: str) -> None:
        """Store the generated message so a retried send reuses it."""
        conn = self._connect()
        conn.executemany("UPDATE joi_alerts SET message_text = ? WHERE id = ?", [(text, i) for i in alert_ids])
        conn.commit()

    def mark_alerts_delivered(self, alert_ids: List[int]) -> None:
        """Mark alerts as delivered."""
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        conn.executemany("UPDATE joi_alerts SET delivered_at = ? WHERE id = ?", [(now_ms, i) for i in alert_ids])
        conn.commit()

    # --- Outbox (messages handed to mesh) ---

    _OUTBOX_ORDER = ["unsent", "queued", "stalled", "sent", "delivered", "read"]
    _OUTBOX_TERMINAL = ("failed", "dropped", "resent")

    @staticmethod
    def _outbox_row(row) -> Dict[str, Any]:
        d = dict(row)
        if d.get("meta"):
            try:
                d["meta"] = json.loads(d["meta"])
            except ValueError:
                d["meta"] = {}
        else:
            d["meta"] = {}
        return d

    def add_outbox(self, row: Dict[str, Any]) -> None:
        """Insert an outbox row (existing message_id is left untouched)."""
        now_ms = int(time.time() * 1000)
        meta = row.get("meta")
        conn = self._connect()
        conn.execute(
            """
            INSERT OR IGNORE INTO outbox (message_id, kind, conversation_id, conv_type, recipient_id,
                recipient_transport_id, reply_to, text, meta, state, mesh_epoch, signal_timestamp,
                created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["message_id"], row["kind"], row["conversation_id"], row["conv_type"],
                row["recipient_id"], row["recipient_transport_id"], row.get("reply_to"), row["text"],
                json.dumps(meta) if isinstance(meta, dict) else meta,
                row.get("state", "unsent"), row.get("mesh_epoch"), row.get("signal_timestamp"),
                row.get("created_at", now_ms), row.get("updated_at", now_ms),
            ),
        )
        conn.commit()

    def get_outbox(self, message_id: str) -> Optional[Dict[str, Any]]:
        row = self._connect().execute("SELECT * FROM outbox WHERE message_id = ?", (message_id,)).fetchone()
        return self._outbox_row(row) if row else None

    def set_outbox_state(
        self,
        message_id: str,
        state: str,
        signal_timestamp: Optional[int] = None,
        mesh_epoch: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Move a row to `state` if the forward-only rules allow it; return the row after the call.

        Order: unsent < queued < stalled < sent < delivered < read. A dropped row may still
        move to sent/delivered/read (late ack). failed and resent never change. A refused
        change leaves the row as it was. None if the id is unknown.
        """
        order = self._OUTBOX_ORDER
        sent_idx = order.index("sent")
        if state not in order and state not in self._OUTBOX_TERMINAL:
            raise ValueError(f"unknown outbox state: {state}")
        # The rule is checked inside the UPDATE itself, so a concurrent change from another
        # thread (e.g. a status push) cannot be overwritten between a read and a write.
        if state in self._OUTBOX_TERMINAL:
            # failed/dropped/resent: only from not-yet-sent states (dropped may become failed/resent)
            prior = list(order[:sent_idx]) + ["dropped"]
        else:
            # forward only; a dropped row may still move to sent/delivered/read (late ack)
            prior = list(order[:order.index(state) + 1])
            if order.index(state) >= sent_idx:
                prior.append("dropped")
        marks = ",".join("?" for _ in prior)
        conn = self._connect()
        conn.execute(
            f"""
            UPDATE outbox SET state = ?,
                signal_timestamp = COALESCE(?, signal_timestamp),
                mesh_epoch = COALESCE(?, mesh_epoch),
                updated_at = ?
            WHERE message_id = ? AND state IN ({marks})
            """,
            (state, signal_timestamp, mesh_epoch, int(time.time() * 1000), message_id, *prior),
        )
        conn.commit()
        return self.get_outbox(message_id)

    def claim_resend(self, old_id: str, new_row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Claim a lost row (move it to resent) and insert its replacement, in one transaction.

        The claim applies only while the row never reached sent (unsent/queued/stalled/dropped,
        as set_outbox_state allows); when it is refused nothing is inserted. A DB error rolls both
        back and is raised: the row is still there to resend, never claimed without a replacement.
        Returns the old row after the call (state resent when this call claimed it), None if unknown.
        """
        prior = list(self._OUTBOX_ORDER[:self._OUTBOX_ORDER.index("sent")]) + ["dropped"]
        marks = ",".join("?" for _ in prior)
        now_ms = int(time.time() * 1000)
        meta = new_row.get("meta")
        with write_txn(self._connect()) as conn:
            cur = conn.execute(
                f"UPDATE outbox SET state = 'resent', updated_at = ? WHERE message_id = ? AND state IN ({marks})",
                (now_ms, old_id, *prior),
            )
            if cur.rowcount == 1:
                conn.execute(
                    """
                    INSERT INTO outbox (message_id, kind, conversation_id, conv_type, recipient_id,
                        recipient_transport_id, reply_to, text, meta, state, mesh_epoch, signal_timestamp,
                        created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_row["message_id"], new_row["kind"], new_row["conversation_id"], new_row["conv_type"],
                        new_row["recipient_id"], new_row["recipient_transport_id"], new_row.get("reply_to"),
                        new_row["text"], json.dumps(meta) if isinstance(meta, dict) else meta,
                        new_row.get("state", "unsent"), None, None, now_ms, now_ms,
                    ),
                )
        return self.get_outbox(old_id)

    def get_outbox_in_states(self, states: List[str]) -> List[Dict[str, Any]]:
        if not states:
            return []
        marks = ",".join("?" for _ in states)
        rows = self._connect().execute(
            f"SELECT * FROM outbox WHERE state IN ({marks}) ORDER BY created_at", list(states)
        ).fetchall()
        return [self._outbox_row(r) for r in rows]

    def has_wind_in_flight(self, conversation_id: str) -> bool:
        """True if a wind/wakeup message of this conversation is fresh (20 min) and either still
        queued/stalled or sent but not recorded yet (its "sent" actions have not run).

        queued/stalled rows always have sent_handled_at NULL (it is only set once sent), so one
        sent_handled_at IS NULL term covers both and lets the query use idx_outbox_unrecorded.
        """
        cutoff = int(time.time() * 1000) - 20 * 60 * 1000
        row = self._connect().execute(
            """
            SELECT 1 FROM outbox
            WHERE conversation_id = ? AND sent_handled_at IS NULL AND kind IN ('wind', 'wakeup')
              AND state IN ('queued', 'stalled', 'sent', 'delivered', 'read') AND updated_at >= ?
            LIMIT 1
            """,
            (conversation_id, cutoff),
        ).fetchone()
        return row is not None

    def claim_sent_actions(self, message_id: str, now_ms: int) -> bool:
        """Take the one-time right to run a row's "sent" actions (Wind/wake-up/alert/back-online records).

        True for exactly one caller, and only once the row is sent/delivered/read.
        """
        conn = self._connect()
        cur = conn.execute(
            """
            UPDATE outbox SET sent_handled_at = ?
            WHERE message_id = ? AND sent_handled_at IS NULL AND state IN ('sent', 'delivered', 'read')
            """,
            (now_ms, message_id),
        )
        conn.commit()
        return cur.rowcount == 1

    def get_unrecorded_sent(self, conversation_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Wind/wake-up rows that reached sent/delivered/read but are not recorded yet.

        One conversation's rows, or every conversation's when conversation_id is None (restart).
        Uses idx_outbox_unrecorded (same WHERE terms).
        """
        where = "sent_handled_at IS NULL AND kind IN ('wind', 'wakeup') AND state IN ('sent', 'delivered', 'read')"
        params: list = []
        if conversation_id is not None:
            where = "conversation_id = ? AND " + where
            params.append(conversation_id)
        rows = self._connect().execute(
            f"SELECT * FROM outbox WHERE {where} ORDER BY created_at", params
        ).fetchall()
        return [self._outbox_row(r) for r in rows]

    def get_unrecorded_notices(self, conversation_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """back_online/offline_notice rows that reached sent/delivered/read but are not in history yet.

        One conversation's rows, or every conversation's when conversation_id is None (restart).
        Uses idx_outbox_unrecorded_notice (same WHERE terms).
        """
        where = ("sent_handled_at IS NULL AND kind IN ('back_online', 'offline_notice') "
                 "AND state IN ('sent', 'delivered', 'read')")
        params: list = []
        if conversation_id is not None:
            where = "conversation_id = ? AND " + where
            params.append(conversation_id)
        rows = self._connect().execute(
            f"SELECT * FROM outbox WHERE {where} ORDER BY created_at", params
        ).fetchall()
        return [self._outbox_row(r) for r in rows]

    def get_alert_outbox(self) -> List[Dict[str, Any]]:
        """Every alert/tamper outbox row (retention keeps it small), oldest first."""
        rows = self._connect().execute(
            "SELECT * FROM outbox WHERE kind IN ('alert', 'tamper') ORDER BY created_at, rowid"
        ).fetchall()
        return [self._outbox_row(r) for r in rows]

    def drop_stale_in_flight(self, before_ms: int) -> int:
        """queued/stalled rows not updated since before_ms become dropped. Returns the count."""
        conn = self._connect()
        cur = conn.execute(
            "UPDATE outbox SET state = 'dropped', updated_at = ? WHERE state IN ('queued', 'stalled') AND updated_at < ?",
            (int(time.time() * 1000), before_ms),
        )
        conn.commit()
        return cur.rowcount

    def purge_outbox(self, before_ms: int) -> int:
        """Delete rows in a final state (failed, dropped, resent, sent, delivered, read) older than before_ms."""
        return delete_in_batches(
            self._connect(), "outbox",
            "updated_at < ? AND state IN ('failed','dropped','resent','sent','delivered','read')", (before_ms,),
        )

    def set_state(self, key: str, value: str) -> None:
        """Set a system state value."""
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        conn.execute(
            """
            INSERT INTO system_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = ?
            """,
            (key, value, now_ms, value, now_ms)
        )
        conn.commit()

    def set_states(self, values: Dict[str, str]) -> None:
        """Set several system state values in one transaction (all or none)."""
        now_ms = int(time.time() * 1000)
        with write_txn(self._connect()) as conn:
            for key, value in values.items():
                conn.execute(
                    """
                    INSERT INTO system_state (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = ?
                    """,
                    (key, value, now_ms, value, now_ms)
                )

    def get_last_interaction_ms(self) -> int:
        """Get timestamp of last user interaction."""
        val = self.get_state("last_interaction_at", "0")
        return int(val) if val else 0

    def get_distinct_conversation_ids(self, min_messages: int = 1) -> List[str]:
        """Get list of distinct conversation IDs with at least min_messages."""
        conn = self._connect()
        cursor = conn.execute(
            """
            SELECT conversation_id, COUNT(*) as msg_count
            FROM messages
            WHERE conversation_id IS NOT NULL AND conversation_id != ''
                  AND archived = 0 AND content_type = 'text'
            GROUP BY conversation_id
            HAVING msg_count >= ?
            ORDER BY MAX(timestamp) DESC
            """,
            (min_messages,)
        )
        return [row["conversation_id"] for row in cursor.fetchall()]

    def get_message_count_for_conversation(self, conversation_id: str, include_archived: bool = False) -> int:
        """Get count of messages for a specific conversation."""
        conn = self._connect()
        if include_archived:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ? AND content_type = 'text'",
                (conversation_id,)
            )
        else:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ? AND content_type = 'text' AND archived = 0",
                (conversation_id,)
            )
        row = cursor.fetchone()
        return row[0] if row else 0

    def get_last_interaction_for_conversation(self, conversation_id: str) -> int:
        """Get timestamp of last message in a conversation."""
        conn = self._connect()
        cursor = conn.execute(
            "SELECT MAX(timestamp) FROM messages WHERE conversation_id = ? AND content_type = 'text'",
            (conversation_id,)
        )
        row = cursor.fetchone()
        return row[0] if row and row[0] else 0

    # --- User Facts Operations ---

    def store_fact(
        self,
        category: str,
        key: str,
        value: str,
        confidence: float = 0.8,
        source: str = "inferred",
        source_message_id: Optional[str] = None,
        conversation_id: str = "",
        pinned_override: Optional[int] = None,   # was: important: bool = False
        ttl_hours: Optional[float] = None,
        detected_at: Optional[int] = None,
    ) -> int:
        """
        Store or update a fact about the user for a specific conversation.

        If fact with same conversation_id+category+key exists, updates it.

        Args:
            pinned_override: None=don't touch existing pin, 0=unpin, 1=pin.
            source_message_id: DEPRECATED in v15 — column dropped from
                user_facts. Parameter accepted for backwards compatibility but
                silently ignored. Will be removed when external callers update.
            ttl_hours: Hours until fact expires. None = permanent.
            detected_at: ms epoch of the source message. None = unknown.
        """
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        # Expiry counts from when the fact was said, not from when it was extracted
        # (extraction can run hours later, at compaction).
        expires_at = int((detected_at or now_ms) + ttl_hours * 3_600_000) if ttl_hours else None

        # Embed first — fails loud if Ollama is down (no partial state persisted).
        vec_bytes = self._embed_or_fail(
            _embed_input_for_fact(category, key, value),
            surface="user_facts",
            key_for_log=f"{conversation_id or 'global'}/{category}/{key}",
        )

        # One transaction (BEGIN IMMEDIATE: update, read back, insert, mirror), rolled back on any error.
        # COALESCE(?, pinned_override): when the caller passes None, keep the
        # existing pin; when 0 or 1, overwrite. This is the modern equivalent
        # of the v14 "promote-only" rule and protects operator-set pins.
        with write_txn(conn):
            cursor = conn.execute(
                """
                UPDATE user_facts
                SET value = ?, confidence = ?, source = ?,
                    pinned_override = COALESCE(?, pinned_override), embedding = ?,
                    last_verified_at = ?, expires_at = ?, detected_at = ?
                WHERE conversation_id = ? AND category = ? AND key = ? AND active = 1
                """,
                (value, confidence, source, pinned_override, vec_bytes,
                 now_ms, expires_at, detected_at,
                 conversation_id, category, key)
            )

            if cursor.rowcount == 0:
                cursor = conn.execute(
                    """
                    INSERT INTO user_facts (
                        conversation_id, category, key, value, confidence, source,
                        pinned_override, embedding, learned_at, expires_at, detected_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (conversation_id, category, key, value, confidence, source,
                     pinned_override, vec_bytes, now_ms, expires_at, detected_at)
                )
                fact_id = cursor.lastrowid
            else:
                row = conn.execute(
                    "SELECT id FROM user_facts WHERE conversation_id = ? AND category = ? AND key = ? AND active = 1",
                    (conversation_id, category, key),
                ).fetchone()
                fact_id = row["id"]

            if fact_id is None:
                raise RuntimeError(
                    "store_fact: failed to resolve fact_id (no rowid and no existing row); "
                    "vec0 mirror would corrupt — refusing to write"
                )
            self._mirror_vec(conn, "vec_user_facts", fact_id, vec_bytes)
        logger.debug("Stored fact", extra={
            "conversation_id": conversation_id or "global",
            "category": category,
            "key": key,
            "value": value,
            "confidence": confidence,
            "pinned_override": pinned_override,
            "ttl_hours": ttl_hours,
        })
        return fact_id

    def get_fact_keys(
        self,
        conversation_id: str,
        limit: int = 100,
    ) -> List[str]:
        """
        Get existing category/key pairs for a conversation.

        Used to feed into extraction prompts so the LLM reuses existing keys
        instead of generating variants (e.g., 'fav_color' vs 'favorite_color').

        Returns at most `limit` pairs to avoid bloating the prompt.
        """
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        rows = conn.execute(
            """
            SELECT DISTINCT category, key FROM user_facts
            WHERE conversation_id = ? AND active = 1
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY category, key
            LIMIT ?
            """,
            (conversation_id, now_ms, limit),
        ).fetchall()
        return [f"{row[0]}/{row[1]}" for row in rows]

    def get_facts(
        self,
        min_confidence: float = 0.5,
        category: Optional[str] = None,
        conversation_id: Optional[str] = None,
        limit: int = 50,
        as_of: Optional[int] = None,
        include_expired: bool = False,
    ) -> List[UserFact]:
        """Get active user facts for a conversation, optionally filtered by category.

        Args:
            as_of: ms epoch to query facts as of (default: now). Used for temporal
                   queries like "what was my schedule yesterday?". Ignored when
                   include_expired=True.
            include_expired: If True, include expired facts (skips expiry filter).
        """
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        as_of_ms = as_of if as_of is not None else now_ms

        # Build query based on filters
        conditions = ["active = 1", "confidence >= ?"]
        params: list = [min_confidence]

        if not include_expired:
            conditions.append("learned_at <= ?")
            params.append(as_of_ms)
            conditions.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(as_of_ms)

        if conversation_id is not None:
            conditions.append("conversation_id = ?")
            params.append(conversation_id)

        if category:
            conditions.append("category = ?")
            params.append(category)

        params.append(limit)
        where_clause = " AND ".join(conditions)

        cursor = conn.execute(
            f"""
            SELECT id, conversation_id, category, key, value, confidence, source,
                   learned_at, last_verified_at, pinned_override, expires_at, detected_at
            FROM user_facts
            WHERE {where_clause}
            ORDER BY category, confidence DESC
            LIMIT ?
            """,
            params
        )

        return [
            UserFact(
                id=row["id"],
                conversation_id=row["conversation_id"] or "",
                category=row["category"],
                key=row["key"],
                value=row["value"],
                confidence=row["confidence"],
                source=row["source"],
                learned_at=row["learned_at"],
                last_verified_at=row["last_verified_at"],
                pinned_override=row["pinned_override"],
                expires_at=row["expires_at"],
                detected_at=row["detected_at"],
            )
            for row in cursor.fetchall()
        ]

    def get_facts_as_text(self, min_confidence: float = 0.5, conversation_id: Optional[str] = None) -> str:
        """Get facts formatted as text for LLM context."""
        facts = self.get_facts(min_confidence=min_confidence, conversation_id=conversation_id)
        if not facts:
            return ""

        now_ms = int(time.time() * 1000)
        tz = self.get_conversation_zoneinfo(conversation_id)
        lines = ["Known facts about the user:"]
        by_category: Dict[str, List[UserFact]] = {}
        for fact in facts:
            by_category.setdefault(fact.category, []).append(fact)

        for category, cat_facts in sorted(by_category.items()):
            lines.append(f"\n{category.title()}:")
            for fact in cat_facts:
                suffix = _fact_temporal_suffix(fact, now_ms, tz)
                lines.append(f"  - {fact.key}: {fact.value}{suffix}")

        return "\n".join(lines)

    def search_facts(
        self,
        query: str,
        limit: int = 10,
        min_confidence: float = 0.5,
        conversation_id: Optional[str] = None,
    ) -> List[UserFact]:
        """
        Search user facts using FTS5 with BM25 ranking.

        Args:
            query: Search query (plain text, will be sanitized)
            limit: Maximum number of results
            min_confidence: Minimum confidence threshold
            conversation_id: Filter by conversation ID (None = all)

        Returns:
            List of matching UserFact objects, ranked by relevance
        """
        conn = self._connect()

        fts_query = self._sanitize_fts_query(query)
        if not fts_query:
            return []

        now_ms = int(time.time() * 1000)

        try:
            # Build conversation filter
            if conversation_id is not None:
                convo_filter = "AND f.conversation_id = ?"
                params = [fts_query, min_confidence, now_ms, conversation_id, limit]
            else:
                convo_filter = ""
                params = [fts_query, min_confidence, now_ms, limit]

            cursor = conn.execute(
                f"""
                SELECT f.id, f.conversation_id, f.category, f.key, f.value,
                       f.confidence, f.source, f.learned_at, f.last_verified_at,
                       f.pinned_override, f.expires_at, f.detected_at,
                       bm25(user_facts_fts) as rank
                FROM user_facts f
                JOIN user_facts_fts fts ON f.id = fts.rowid
                WHERE user_facts_fts MATCH ?
                  AND f.active = 1
                  AND f.confidence >= ?
                  AND (f.expires_at IS NULL OR f.expires_at > ?)
                  {convo_filter}
                ORDER BY rank
                LIMIT ?
                """,
                params
            )
            rows = cursor.fetchall()
            logger.debug("Facts FTS: matches found", extra={"count": len(rows), "query": fts_query[:50]})
        except sqlite3.OperationalError as e:
            logger.warning("Facts FTS5 search failed", extra={"error": str(e)})
            return []

        return [
            UserFact(
                id=row["id"],
                conversation_id=row["conversation_id"] or "",
                category=row["category"],
                key=row["key"],
                value=row["value"],
                confidence=row["confidence"],
                source=row["source"],
                learned_at=row["learned_at"],
                last_verified_at=row["last_verified_at"],
                pinned_override=row["pinned_override"],
                expires_at=row["expires_at"],
                detected_at=row["detected_at"],
            )
            for row in rows
        ]

    def get_pinned_facts(
        self,
        min_confidence: float = 0.5,
        conversation_id: Optional[str] = None,
        limit: Optional[int] = None,
        as_of: Optional[int] = None,
        include_expired: bool = False,
    ) -> List[UserFact]:
        """Return pinned (core) facts. Logic in pinning.is_pinned().

        Bounded by MAX_CORE_FACTS (truncated by learned_at DESC).
        """
        from .pinning import MAX_CORE_FACTS, pinned_filter_sql_clause

        conn = self._connect()
        now_ms = int(time.time() * 1000)
        as_of_ms = as_of if as_of is not None else now_ms

        pin_sql, pin_params = pinned_filter_sql_clause()

        conditions = [
            "active = 1",
            "confidence >= ?",
            pin_sql,
        ]
        params: list = [min_confidence, *pin_params]

        if not include_expired:
            conditions.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(as_of_ms)

        if conversation_id is not None:
            conditions.append("conversation_id = ?")
            params.append(conversation_id)

        effective_limit = limit if limit is not None else MAX_CORE_FACTS
        params.append(effective_limit)
        where_clause = " AND ".join(conditions)

        cursor = conn.execute(
            f"""
            SELECT id, conversation_id, category, key, value, confidence, source,
                   learned_at, last_verified_at, pinned_override, expires_at, detected_at
            FROM user_facts
            WHERE {where_clause}
            ORDER BY learned_at DESC
            LIMIT ?
            """,
            params,
        )

        rows = cursor.fetchall()
        if len(rows) >= effective_limit:
            logger.warning(
                "Pinned facts hit cap — operator should review",
                extra={
                    "conversation_id": conversation_id,
                    "cap": effective_limit,
                    "action": "pinned_cap_hit",
                },
            )

        return [
            UserFact(
                id=row["id"],
                conversation_id=row["conversation_id"] or "",
                category=row["category"],
                key=row["key"],
                value=row["value"],
                confidence=row["confidence"],
                source=row["source"],
                learned_at=row["learned_at"],
                last_verified_at=row["last_verified_at"],
                pinned_override=row["pinned_override"],
                expires_at=row["expires_at"],
                detected_at=row["detected_at"],
            )
            for row in rows
        ]

    def get_facts_as_context(
        self,
        query: str,
        max_tokens: int = 300,
        min_confidence: float = 0.6,
        conversation_id: Optional[str] = None,
    ) -> str:
        """Hybrid retrieval: pinned facts + RRF over non-pinned.

        Pinned facts are always injected first (bounded by MAX_CORE_FACTS).
        Non-pinned facts are ranked by RRF of (vector, FTS) and truncated
        to remaining token budget.
        """
        from . import hybrid as _hybrid

        # 1. Pinned facts (always included)
        pinned = self.get_pinned_facts(
            min_confidence=min_confidence,
            conversation_id=conversation_id,
        )
        pinned_text = self._format_facts_as_text(pinned)
        pinned_tokens = self._estimate_tokens(pinned_text)
        remaining = max_tokens - pinned_tokens

        logger.info(
            "pinned_facts.injected",
            extra={
                "conversation_id": conversation_id,
                "count": len(pinned),
                "categories": sorted({f.category for f in pinned}),
                "tokens": pinned_tokens,
                "action": "pinned_inject",
            },
        )

        if remaining <= 0 or not query:
            return pinned_text

        # 2. Hybrid retrieval for non-pinned
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        pre_sql, pre_params = self._eligible_facts_sql(conversation_id, min_confidence, now_ms)
        eligible = _hybrid.eligible_rowids(conn, pre_sql, pre_params)
        if len(eligible) > ELIGIBLE_CAP:
            logger.warning(
                "hybrid_search.eligible_capped",
                extra={
                    "surface": "user_facts",
                    "conversation_id": conversation_id,
                    "total": len(eligible),
                    "cap": ELIGIBLE_CAP,
                    "action": "eligible_cap",
                },
            )
            eligible = eligible[:ELIGIBLE_CAP]
        if not eligible:
            return pinned_text

        # Embed query once, reuse for vector retriever
        query_vec = self._get_embedding(query)
        if query_vec is None or len(query_vec) != 4096:
            logger.warning(
                "hybrid_search.embed_failed",
                extra={
                    "surface": "user_facts",
                    "conversation_id": conversation_id,
                    "model": os.getenv("JOI_EMBEDDING_MODEL", ""),
                    "action": "embed_fail",
                },
            )
            return pinned_text  # degrade to pinned-only this turn; do not crash on read path

        vec_hits = _hybrid.vec_search(conn, "vec_user_facts", query_vec, eligible)
        fts_hits = _hybrid.fts_search(
            conn, "user_facts_fts", self._sanitize_fts_query(query), eligible,
        )
        fused = _hybrid.rrf_fuse([vec_hits, fts_hits])

        logger.info(
            "hybrid_search.executed",
            extra={
                "surface": "user_facts",
                "conversation_id": conversation_id,
                "query_len": len(query),
                "vec_hits": len(vec_hits),
                "fts_hits": len(fts_hits),
                "fused_unique": len(fused),
                "action": "hybrid_search",
            },
        )

        # 3. Hydrate top fused rowids and truncate to budget
        top_ids = [rowid for rowid, _ in fused[:50]]  # generous: format-stage will cap
        if not top_ids:
            return pinned_text
        placeholders = ",".join("?" for _ in top_ids)
        rows = conn.execute(
            f"""
            SELECT id, conversation_id, category, key, value, confidence, source,
                   learned_at, last_verified_at, pinned_override, expires_at, detected_at
            FROM user_facts WHERE id IN ({placeholders})
            """,
            top_ids,
        ).fetchall()
        # Preserve fused order
        by_id = {row["id"]: row for row in rows}
        ordered_facts = [
            UserFact(
                id=row["id"],
                conversation_id=row["conversation_id"] or "",
                category=row["category"],
                key=row["key"],
                value=row["value"],
                confidence=row["confidence"],
                source=row["source"],
                learned_at=row["learned_at"],
                last_verified_at=row["last_verified_at"],
                pinned_override=row["pinned_override"],
                expires_at=row["expires_at"],
                detected_at=row["detected_at"],
            )
            for rowid in top_ids
            if (row := by_id.get(rowid)) is not None
        ]

        non_core_text = self._format_facts_as_text_to_budget(ordered_facts, remaining)
        if not pinned_text:
            return non_core_text
        if not non_core_text:
            return pinned_text
        return pinned_text + "\n" + non_core_text

    def reschedule_fact(
        self,
        fact_id: int,
        conversation_id: str,
        ttl_hours: float,
        new_value: Optional[str] = None,
    ) -> bool:
        """
        Reschedule a temporal fact (including expired ones) to a new expiry time.

        Optionally updates the value (e.g. "meeting moved to Monday 10am").
        Works on expired facts — no active/expiry pre-check.

        Returns True if fact was found and updated, False otherwise.
        """
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        new_expires_at = int(now_ms + ttl_hours * 3_600_000)

        if new_value is not None:
            cursor = conn.execute(
                "UPDATE user_facts SET expires_at = ?, value = ? WHERE id = ? AND conversation_id = ?",
                (new_expires_at, new_value, fact_id, conversation_id),
            )
        else:
            cursor = conn.execute(
                "UPDATE user_facts SET expires_at = ? WHERE id = ? AND conversation_id = ?",
                (new_expires_at, fact_id, conversation_id),
            )
        conn.commit()
        return cursor.rowcount > 0

    def get_recently_expired_facts(
        self,
        days: int = 7,
        conversation_id: Optional[str] = None,
        limit: int = 20,
    ) -> List[UserFact]:
        """Get facts that expired within the last N days."""
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        since_ms = now_ms - days * 24 * 3_600_000

        conditions = [
            "active = 1",
            "expires_at IS NOT NULL",
            "expires_at <= ?",
            "expires_at > ?",
        ]
        params: list = [now_ms, since_ms]

        if conversation_id is not None:
            conditions.append("conversation_id = ?")
            params.append(conversation_id)

        params.append(limit)
        where_clause = " AND ".join(conditions)

        cursor = conn.execute(
            f"""
            SELECT id, conversation_id, category, key, value, confidence, source,
                   learned_at, last_verified_at, pinned_override, expires_at, detected_at
            FROM user_facts
            WHERE {where_clause}
            ORDER BY expires_at DESC
            LIMIT ?
            """,
            params,
        )

        return [
            UserFact(
                id=row["id"],
                conversation_id=row["conversation_id"] or "",
                category=row["category"],
                key=row["key"],
                value=row["value"],
                confidence=row["confidence"],
                source=row["source"],
                learned_at=row["learned_at"],
                last_verified_at=row["last_verified_at"],
                pinned_override=row["pinned_override"],
                expires_at=row["expires_at"],
                detected_at=row["detected_at"],
            )
            for row in cursor.fetchall()
        ]

    def purge_expired_facts(self, conversation_id: str) -> int:
        """Hard-delete facts whose TTL has expired for a conversation."""
        now_ms = int(time.time() * 1000)
        count = delete_in_batches(
            self._connect(), "user_facts",
            "conversation_id = ? AND expires_at IS NOT NULL AND expires_at < ?", (conversation_id, now_ms),
        )
        if count > 0:
            logger.info("Purged expired facts", extra={
                "conversation_id": conversation_id,
                "count": count,
            })
        return count

    # --- Context Summaries Operations ---

    def store_summary(
        self,
        summary_type: str,
        period_start: int,
        period_end: int,
        summary_text: str,
        message_count: int = 0,
        key_points_json: Optional[str] = None,
        conversation_id: str = "",
    ) -> int:
        """Store a conversation summary for a specific conversation."""
        conn = self._connect()
        now_ms = int(time.time() * 1000)

        vec_bytes = self._embed_or_fail(
            _embed_input_for_summary(summary_text),
            surface="context_summaries",
            key_for_log=f"{conversation_id or 'global'}/{summary_type}/{period_start}",
        )
        with write_txn(conn):
            cursor = conn.execute(
                """
                INSERT INTO context_summaries (
                    conversation_id, summary_type, period_start, period_end, summary_text,
                    key_points_json, message_count, created_at, embedding
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (conversation_id, summary_type, period_start, period_end, summary_text,
                 key_points_json, message_count, now_ms, vec_bytes)
            )
            summary_id = cursor.lastrowid
            assert summary_id is not None, "INSERT into context_summaries did not return a rowid"
            self._mirror_vec(conn, "vec_summaries", summary_id, vec_bytes)

        logger.info("Stored summary", extra={
            "summary_type": summary_type,
            "conversation_id": conversation_id or "global",
            "period_start": period_start,
            "period_end": period_end,
            "message_count": message_count,
            "action": "summary_store"
        })
        return summary_id

    def get_recent_summaries(
        self,
        summary_type: str = "conversation",
        days: int = 7,
        limit: int = 10,
        conversation_id: Optional[str] = None,
    ) -> List[ContextSummary]:
        """Get recent summaries within the last N days for a conversation."""
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        cutoff_ms = now_ms - (days * 24 * 60 * 60 * 1000)

        if conversation_id is not None:
            cursor = conn.execute(
                """
                SELECT id, summary_type, period_start, period_end, summary_text,
                       message_count, created_at, key_points_json
                FROM context_summaries
                WHERE conversation_id = ? AND summary_type = ? AND period_end > ?
                ORDER BY period_end DESC
                LIMIT ?
                """,
                (conversation_id, summary_type, cutoff_ms, limit)
            )
        else:
            cursor = conn.execute(
                """
                SELECT id, summary_type, period_start, period_end, summary_text,
                       message_count, created_at, key_points_json
                FROM context_summaries
                WHERE summary_type = ? AND period_end > ?
                ORDER BY period_end DESC
                LIMIT ?
                """,
                (summary_type, cutoff_ms, limit)
            )

        return [
            ContextSummary(
                id=row["id"],
                summary_type=row["summary_type"],
                period_start=row["period_start"],
                period_end=row["period_end"],
                summary_text=row["summary_text"],
                message_count=row["message_count"] or 0,
                created_at=row["created_at"],
                key_points_json=row["key_points_json"],
            )
            for row in cursor.fetchall()
        ]

    def count_facts(self, min_confidence: float = 0.0) -> int:
        """Return count of active facts without loading them."""
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        cursor = conn.execute(
            """
            SELECT COUNT(*) FROM user_facts
            WHERE active = 1 AND confidence >= ?
              AND learned_at <= ? AND (expires_at IS NULL OR expires_at > ?)
            """,
            (min_confidence, now_ms, now_ms)
        )
        return cursor.fetchone()[0] or 0

    def count_summaries(self, days: int = 30) -> int:
        """Return count of recent summaries without loading them."""
        conn = self._connect()
        now_ms = int(time.time() * 1000)
        cutoff_ms = now_ms - (days * 24 * 60 * 60 * 1000)
        cursor = conn.execute(
            "SELECT COUNT(*) FROM context_summaries WHERE period_end > ?",
            (cutoff_ms,)
        )
        return cursor.fetchone()[0] or 0

    def get_summaries_as_text(self, days: int = 7, conversation_id: Optional[str] = None,
                              max_chars: int = 6000) -> str:
        """Get summaries formatted as text for LLM context."""
        summaries = self.get_recent_summaries(days=days, conversation_id=conversation_id)
        if not summaries:
            return ""

        lines = ["Earlier in this conversation (already discussed):"]
        total_chars = 0
        for summary in reversed(summaries):  # Oldest first
            # Format timestamp as date
            date_str = datetime.fromtimestamp(summary.period_end / 1000).strftime("%Y-%m-%d")
            block = f"\n[{date_str}]\n{summary.summary_text}"
            if total_chars + len(block) > max_chars:
                break
            lines.append(block)
            total_chars += len(block)

        return "\n".join(lines)

    def search_summaries(
        self,
        query: str,
        limit: int = 5,
        days: int = 30,
        conversation_id: Optional[str] = None,
    ) -> List[ContextSummary]:
        """
        Search summaries using FTS5 with BM25 ranking.

        Args:
            query: Search query (plain text, will be sanitized)
            limit: Maximum number of results
            days: Only search summaries from last N days
            conversation_id: Filter by conversation ID (None = all)

        Returns:
            List of matching ContextSummary objects, ranked by relevance
        """
        conn = self._connect()

        # Sanitize query for FTS5: extract only word characters (alphanumeric + underscore)
        # This prevents FTS5 syntax injection - no quotes, operators, or special chars can pass through
        all_words = re.findall(r'\w+', query)
        words = [w for w in all_words if w.lower() not in _STOPWORDS and len(w) > 1]
        if not words:
            words = all_words  # Fall back to full list so FTS still runs
        if not words:
            return []

        # Calculate cutoff time
        now_ms = int(time.time() * 1000)
        cutoff_ms = now_ms - (days * 24 * 60 * 60 * 1000)

        # Join words with OR, each word quoted to treat as literal
        # Safe because \w+ guarantees no double quotes in words
        fts_query = " OR ".join(f'"{word}"' for word in words[:20])

        try:
            # Build conversation filter
            if conversation_id is not None:
                convo_filter = "AND s.conversation_id = ?"
                params = [fts_query, cutoff_ms, conversation_id, limit]
            else:
                convo_filter = ""
                params = [fts_query, cutoff_ms, limit]

            cursor = conn.execute(
                f"""
                SELECT s.id, s.summary_type, s.period_start, s.period_end,
                       s.summary_text, s.message_count, s.created_at,
                       bm25(summaries_fts) as rank
                FROM context_summaries s
                JOIN summaries_fts fts ON s.id = fts.rowid
                WHERE summaries_fts MATCH ?
                  AND s.period_end > ?
                  {convo_filter}
                ORDER BY rank
                LIMIT ?
                """,
                params
            )
            rows = cursor.fetchall()
            logger.debug("Summaries FTS: matches found", extra={"count": len(rows), "query": fts_query[:50]})
        except sqlite3.OperationalError as e:
            logger.warning("Summaries FTS5 search failed", extra={"error": str(e)})
            return []

        return [
            ContextSummary(
                id=row["id"],
                summary_type=row["summary_type"],
                period_start=row["period_start"],
                period_end=row["period_end"],
                summary_text=row["summary_text"],
                message_count=row["message_count"] or 0,
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def get_summaries_as_context(
        self,
        query: str,
        max_tokens: int = 800,
        days: int = 30,
        conversation_id: Optional[str] = None,
    ) -> str:
        """Hybrid retrieval over context_summaries.

        Pre-filter: created_at >= now - days*86400*1000 (NOTE: filters by
        when the summary row was written, not by the period it covers —
        this differs from legacy search_summaries which used period_end).

        Pipeline: SQL pre-filter -> top-N from vec + FTS -> RRF fusion ->
        top-K hydrated in fused-rank order -> token-budget truncation.
        Embedding failure logs and returns "" (read path degrades).
        """
        from . import hybrid as _hybrid

        if not query:
            return ""

        conn = self._connect()
        now_ms = int(time.time() * 1000)
        cutoff_ms = now_ms - days * 86400 * 1000

        # Pre-filter SQL
        conditions = ["created_at >= ?"]
        params: list = [cutoff_ms]
        if conversation_id is not None:
            conditions.append("conversation_id = ?")
            params.append(conversation_id)
        pre_sql = f"SELECT id FROM context_summaries WHERE {' AND '.join(conditions)}"

        eligible = _hybrid.eligible_rowids(conn, pre_sql, params)
        if len(eligible) > ELIGIBLE_CAP:
            logger.warning(
                "hybrid_search.eligible_capped",
                extra={
                    "surface": "context_summaries",
                    "conversation_id": conversation_id,
                    "total": len(eligible),
                    "cap": ELIGIBLE_CAP,
                    "action": "eligible_cap",
                },
            )
            eligible = eligible[:ELIGIBLE_CAP]
        if not eligible:
            return ""

        query_vec = self._get_embedding(query)
        if query_vec is None or len(query_vec) != 4096:
            logger.warning(
                "hybrid_search.embed_failed",
                extra={
                    "surface": "context_summaries",
                    "conversation_id": conversation_id,
                    "action": "embed_fail",
                },
            )
            return ""

        vec_hits = _hybrid.vec_search(conn, "vec_summaries", query_vec, eligible)
        fts_hits = _hybrid.fts_search(
            conn, "summaries_fts", self._sanitize_fts_query(query), eligible,
        )
        fused = _hybrid.rrf_fuse([vec_hits, fts_hits])

        logger.info(
            "hybrid_search.executed",
            extra={
                "surface": "context_summaries",
                "conversation_id": conversation_id,
                "query_len": len(query),
                "vec_hits": len(vec_hits),
                "fts_hits": len(fts_hits),
                "fused_unique": len(fused),
                "action": "hybrid_search",
            },
        )

        if not fused:
            return ""

        top_ids = [rowid for rowid, _ in fused[:30]]
        placeholders = ",".join("?" for _ in top_ids)
        rows = conn.execute(
            f"""
            SELECT id, summary_type, period_start, period_end, summary_text
            FROM context_summaries WHERE id IN ({placeholders})
            """,
            top_ids,
        ).fetchall()
        # Preserve RRF fused order — IN (...) returns rows in arbitrary order,
        # so we must NOT add ORDER BY (which would discard the semantic ranking).
        by_id = {row["id"]: row for row in rows}

        # Readable local time per summary (raw epoch ms meant nothing to the LLM)
        tz = self.get_conversation_zoneinfo(conversation_id)
        now = datetime.now(timezone.utc)

        # Format respecting token budget, in fused-rank order
        out_parts: list[str] = []
        used_tokens = 0
        for rid in top_ids:
            row = by_id.get(rid)
            if row is None:
                continue
            when = _when_label(row['period_start'], row['period_end'], tz, now)
            chunk = f"[{row['summary_type']}, {when}]\n{row['summary_text']}"
            cost = self._estimate_tokens(chunk)
            if used_tokens + cost > max_tokens:
                break
            out_parts.append(chunk)
            used_tokens += cost

        return "\n\n".join(out_parts)

    # --- Messages for Summarization ---

    def get_messages_for_summarization(
        self,
        older_than_ms: int = None,
        limit: int = 200,
        exclude_recent: int = 0,
        conversation_id: Optional[str] = None,
    ) -> List[Message]:
        """
        Get old non-archived messages that should be summarized.

        Args:
            older_than_ms: Only get messages older than this (optional)
            limit: Maximum messages to return
            exclude_recent: Always exclude the N most recent messages (for context window)
            conversation_id: Filter by conversation ID (None = all conversations)
        """
        conn = self._connect()

        # Build conversation filter
        convo_filter = ""
        convo_params = []
        if conversation_id is not None:
            convo_filter = " AND conversation_id = ?"
            convo_params = [conversation_id]

        if exclude_recent > 0:
            # Get messages excluding the most recent N (preserve context window)
            cursor = conn.execute(
                f"""
                SELECT id, message_id, direction, channel, content_type,
                       content_text, conversation_id, reply_to_id, timestamp, created_at, archived
                FROM messages
                WHERE content_type = 'text' AND archived = 0{convo_filter}
                  AND id NOT IN (
                      SELECT id FROM messages
                      WHERE content_type = 'text' AND archived = 0{convo_filter}
                      ORDER BY timestamp DESC
                      LIMIT ?
                  )
                ORDER BY timestamp ASC
                LIMIT ?
                """,
                convo_params + convo_params + [exclude_recent, limit]
            )
        else:
            # Original behavior: filter by timestamp
            cursor = conn.execute(
                f"""
                SELECT id, message_id, direction, channel, content_type,
                       content_text, conversation_id, reply_to_id, timestamp, created_at, archived
                FROM messages
                WHERE content_type = 'text' AND timestamp < ? AND archived = 0{convo_filter}
                ORDER BY timestamp ASC
                LIMIT ?
                """,
                [older_than_ms or 0] + convo_params + [limit]
            )

        return [
            Message(
                id=row["id"],
                message_id=row["message_id"],
                direction=row["direction"],
                channel=row["channel"],
                content_type=row["content_type"],
                content_text=row["content_text"],
                conversation_id=row["conversation_id"],
                reply_to_id=row["reply_to_id"],
                timestamp=row["timestamp"],
                created_at=row["created_at"],
                archived=bool(row["archived"]),
            )
            for row in cursor.fetchall()
        ]

    def archive_messages_before(self, before_ms: int, conversation_id: Optional[str] = None) -> int:
        """Archive (soft-delete) messages older than timestamp."""
        conn = self._connect()

        if conversation_id is not None:
            cursor = conn.execute(
                "UPDATE messages SET archived = 1 WHERE timestamp < ? AND conversation_id = ? AND archived = 0",
                (before_ms, conversation_id)
            )
        else:
            cursor = conn.execute(
                "UPDATE messages SET archived = 1 WHERE timestamp < ? AND archived = 0",
                (before_ms,)
            )
        conn.commit()

        archived = cursor.rowcount
        if archived > 0:
            logger.info("Archived messages", extra={"count": archived, "before_ms": before_ms})
        return archived

    def delete_processed_messages_before(self, before_ms: int) -> int:
        """
        Hard-delete fully-processed messages older than before_ms.

        A message qualifies when:
          - archived = 1 (compaction has run)
          - no wind_state row exists for the conversation (Wind not enabled), OR
          - timestamp < last_tension_mined_message_ts (Wind has mined past this message)

        A wind_state row with last_tension_mined_message_ts IS NULL means Wind is
        configured but has never run — messages are NOT eligible for deletion yet.

        In batches of _PURGE_BATCH_ROWS, one transaction each (read the batch, clear the replies
        that point at it, delete it), so other writers get in between.
        """
        conn = self._connect()
        deleted = 0
        while True:
            with write_txn(conn):
                rows = conn.execute(
                    """
                    SELECT m.rowid, m.message_id FROM messages m
                    LEFT JOIN wind_state ws ON ws.conversation_id = m.conversation_id
                    WHERE m.archived = 1
                      AND m.timestamp < ?
                      AND (ws.conversation_id IS NULL
                           OR m.timestamp < ws.last_tension_mined_message_ts)
                    LIMIT ?
                    """,
                    (before_ms, _PURGE_BATCH_ROWS)
                ).fetchall()
                if rows:
                    marks = ",".join("?" for _ in rows)
                    conn.execute(f"UPDATE messages SET reply_to_id = NULL WHERE reply_to_id IN ({marks})",
                                 [r[1] for r in rows])
                    conn.execute(f"DELETE FROM messages WHERE rowid IN ({marks})", [r[0] for r in rows])
            deleted += len(rows)
            if len(rows) < _PURGE_BATCH_ROWS:
                break
        if deleted > 0:
            logger.info("Purged processed messages", extra={"count": deleted, "before_ms": before_ms})
        return deleted

    def delete_messages_before(self, before_ms: int, conversation_id: Optional[str] = None) -> int:
        """Hard delete messages older than timestamp (use archive_messages_before for soft delete)."""
        conn = self._connect()

        # First, clear reply_to_id references to messages we're about to delete
        # to avoid FOREIGN KEY constraint failures
        if conversation_id is not None:
            conn.execute(
                """
                UPDATE messages SET reply_to_id = NULL
                WHERE reply_to_id IN (
                    SELECT message_id FROM messages WHERE timestamp < ? AND conversation_id = ?
                )
                """,
                (before_ms, conversation_id)
            )
            cursor = conn.execute(
                "DELETE FROM messages WHERE timestamp < ? AND conversation_id = ?",
                (before_ms, conversation_id)
            )
        else:
            conn.execute(
                """
                UPDATE messages SET reply_to_id = NULL
                WHERE reply_to_id IN (
                    SELECT message_id FROM messages WHERE timestamp < ?
                )
                """,
                (before_ms,)
            )
            cursor = conn.execute(
                "DELETE FROM messages WHERE timestamp < ?",
                (before_ms,)
            )
        conn.commit()

        deleted = cursor.rowcount
        if deleted > 0:
            logger.info("Deleted messages", extra={"count": deleted, "before_ms": before_ms})
        return deleted

    def delete_messages_by_ids(self, message_ids: List[str], conversation_id: Optional[str] = None) -> int:
        """Delete specific messages by their message_id (not row id)."""
        if not message_ids:
            return 0

        conn = self._connect()
        placeholders = ",".join("?" * len(message_ids))

        # First, clear reply_to_id references
        if conversation_id:
            conn.execute(
                f"""
                UPDATE messages SET reply_to_id = NULL
                WHERE reply_to_id IN ({placeholders}) AND conversation_id = ?
                """,
                (*message_ids, conversation_id)
            )
            cursor = conn.execute(
                f"DELETE FROM messages WHERE message_id IN ({placeholders}) AND conversation_id = ?",
                (*message_ids, conversation_id)
            )
        else:
            conn.execute(
                f"""
                UPDATE messages SET reply_to_id = NULL
                WHERE reply_to_id IN ({placeholders})
                """,
                message_ids
            )
            cursor = conn.execute(
                f"DELETE FROM messages WHERE message_id IN ({placeholders})",
                message_ids
            )
        conn.commit()

        deleted = cursor.rowcount
        if deleted > 0:
            logger.info("Deleted messages by ID", extra={"count": deleted})
        return deleted

    def archive_messages_by_ids(self, message_ids: List[str], conversation_id: Optional[str] = None) -> int:
        """Archive specific messages by their message_id (soft delete), _PURGE_BATCH_ROWS per transaction."""
        if not message_ids:
            return 0

        conn = self._connect()
        archived = 0
        for start in range(0, len(message_ids), _PURGE_BATCH_ROWS):
            batch = message_ids[start:start + _PURGE_BATCH_ROWS]
            placeholders = ",".join("?" * len(batch))
            if conversation_id:
                cursor = conn.execute(
                    f"UPDATE messages SET archived = 1 WHERE message_id IN ({placeholders}) AND conversation_id = ?",
                    (*batch, conversation_id)
                )
            else:
                cursor = conn.execute(
                    f"UPDATE messages SET archived = 1 WHERE message_id IN ({placeholders})",
                    batch
                )
            conn.commit()
            archived += cursor.rowcount

        if archived > 0:
            logger.info("Archived messages by ID", extra={"count": archived})
        return archived

    # --- Private retrieval helpers ---

    def _eligible_facts_sql(
        self,
        conversation_id: Optional[str],
        min_confidence: float,
        as_of_ms: int,
    ) -> tuple[str, list]:
        from .pinning import pinned_filter_sql_clause
        pin_sql, pin_params = pinned_filter_sql_clause()

        conditions = [
            "active = 1",
            "confidence >= ?",
            "(expires_at IS NULL OR expires_at > ?)",
            f"NOT {pin_sql}",
        ]
        params: list = [min_confidence, as_of_ms, *pin_params]
        if conversation_id is not None:
            conditions.append("conversation_id = ?")
            params.append(conversation_id)
        return f"SELECT id FROM user_facts WHERE {' AND '.join(conditions)}", params

    def _sanitize_fts_query(self, query: str) -> str:
        """Sanitize free-text query for FTS5 MATCH. Returns "" if nothing usable."""
        all_words = re.findall(r"\w+", query)
        words = [w for w in all_words if w.lower() not in _STOPWORDS and len(w) > 1]
        if not words:
            words = all_words
        if not words:
            return ""
        return " OR ".join(f'"{word}"' for word in words[:20])

    def _format_facts_as_text(self, facts: List[UserFact]) -> str:
        if not facts:
            return ""
        lines = [f"- {f.category}/{f.key}: {f.value}" for f in facts]
        return "\n".join(lines)

    def _estimate_tokens(self, text: str) -> int:
        # Rough estimate: 1 token per ~4 characters (OK for budget capping)
        return max(1, len(text) // 4)

    def _format_facts_as_text_to_budget(self, facts: List[UserFact], max_tokens: int) -> str:
        out: list[str] = []
        used = 0
        for f in facts:
            line = f"- {f.category}/{f.key}: {f.value}"
            cost = self._estimate_tokens(line)
            if used + cost > max_tokens:
                break
            out.append(line)
            used += cost
        return "\n".join(out)

    # --- Knowledge Operations (RAG) ---

    def _get_embedding(self, text: str) -> Optional[bytes]:
        """Get embedding vector for text via Ollama. Returns packed float32 bytes or None."""
        import struct
        import math
        model = os.getenv("JOI_EMBEDDING_MODEL", "").strip()
        if not model:
            return None
        ollama_url = os.getenv("JOI_OLLAMA_URL", "http://localhost:11434").rstrip("/")
        # bge-m3 under Ollama with flash-attention produces NaN embeddings on
        # certain token sequences (e.g. long sentence ending in `Word)`), which
        # Ollama then 500s on serialization. Forcing num_gpu=0 routes the
        # embedding call to the CPU path, which uses a different attention
        # kernel and is numerically stable. Default ON; opt out with
        # JOI_EMBED_CPU_ONLY=0 if your model+server combo is known good.
        request_body: Dict[str, Any] = {"model": model, "input": text}
        if os.getenv("JOI_EMBED_CPU_ONLY", "1") == "1":
            request_body["options"] = {"num_gpu": 0}
        try:
            import httpx
            resp = httpx.post(
                f"{ollama_url}/api/embed",
                json=request_body,
                timeout=60.0,
            )
            resp.raise_for_status()
            data = resp.json()
            # Ollama returns {"embeddings": [[float, ...]]}
            vec = data.get("embeddings", [[]])[0]
            if not vec:
                return None
            return struct.pack(f"{len(vec)}f", *vec)
        except Exception as e:
            logger.warning("Embedding request failed", extra={"error": str(e), "model": model})
            return None

    def _embed_or_fail(self, text: str, surface: str, key_for_log: str) -> bytes:
        """Embed `text` via Ollama; fail-loud if empty/wrong-dims.

        Returns 4096-byte (1024-dim float32) blob. Raises RuntimeError on
        any failure — caller must let it propagate so the surrounding
        transaction rolls back and no partial state is persisted.
        """
        vec_bytes = self._get_embedding(text)
        if vec_bytes is None or len(vec_bytes) != 4096:
            raise RuntimeError(
                f"Embedding failed for {surface} ({key_for_log}): "
                f"expected 4096 bytes, got {len(vec_bytes) if vec_bytes else 'None'}. "
                f"Check JOI_EMBEDDING_MODEL=bge-m3 and Ollama health."
            )
        return vec_bytes

    def _mirror_vec(
        self,
        conn: sqlite3.Connection,
        vec_table: str,
        row_id: int,
        vec_bytes: bytes,
    ) -> None:
        """Mirror an embedding into the matching vec0 virtual table.

        vec0 has no UPSERT — DELETE-then-INSERT. Safe to call for both
        first-time inserts (DELETE is a no-op) and updates.
        """
        conn.execute(f"DELETE FROM {vec_table} WHERE rowid = ?", (row_id,))
        conn.execute(
            f"INSERT INTO {vec_table} (rowid, embedding) VALUES (?, ?)",
            (row_id, vec_bytes),
        )

    def store_knowledge_chunk(
        self,
        source: str,
        title: str,
        content: str,
        chunk_index: int = 0,
        metadata_json: Optional[str] = None,
        scope: str = "",
    ) -> int:
        """Store a knowledge chunk for RAG retrieval.

        Args:
            source: Source identifier (e.g., filename)
            title: Chunk title
            content: Chunk content
            chunk_index: Index within source (for multi-chunk docs)
            metadata_json: Optional JSON metadata
            scope: Access scope (conversation_id or empty for legacy global)
        """
        conn = self._connect()
        now_ms = int(time.time() * 1000)

        vec_bytes = self._embed_or_fail(
            _embed_input_for_chunk(title, content),
            surface="knowledge_chunks",
            key_for_log=f"{source}#{chunk_index}",
        )
        with write_txn(conn):
            cursor = conn.execute(
                """
                INSERT INTO knowledge_chunks (
                    scope, source, title, content, chunk_index, metadata_json, embedding, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (scope, source, title, content, chunk_index, metadata_json, vec_bytes, now_ms)
            )
            chunk_id = cursor.lastrowid
            assert chunk_id is not None, "INSERT into knowledge_chunks did not return a rowid"
            self._mirror_vec(conn, "vec_knowledge", chunk_id, vec_bytes)

        logger.debug("Stored knowledge chunk", extra={
            "source": source,
            "chunk_index": chunk_index,
            "scope": scope or None,
        })
        return chunk_id

    def search_knowledge(
        self,
        query: str,
        limit: int = 10,
        scopes: Optional[List[str]] = None,
    ) -> list:
        """Hybrid (vector + FTS) search over knowledge_chunks.

        Args:
            query: Search query (plain text)
            limit: Maximum number of results
            scopes: List of allowed scopes (None = all, empty list = none).
                    Empty string ('') means legacy global knowledge.

        Returns:
            List of row dicts (id, scope, source, title, content, chunk_index, created_at),
            in fused-rank order.
        """
        from . import hybrid as _hybrid

        if not query:
            return []

        # Empty scopes list = no access
        if scopes is not None and len(scopes) == 0:
            return []

        conn = self._connect()

        if scopes is None:
            pre_sql = "SELECT id FROM knowledge_chunks"
            pre_params: list = []
        else:
            placeholders = ",".join("?" * len(scopes))
            pre_sql = f"SELECT id FROM knowledge_chunks WHERE scope IN ({placeholders})"
            pre_params = list(scopes)

        eligible = _hybrid.eligible_rowids(conn, pre_sql, pre_params)
        if len(eligible) > ELIGIBLE_CAP:
            logger.warning(
                "hybrid_search.eligible_capped",
                extra={
                    "surface": "knowledge_chunks",
                    "scopes": scopes,
                    "total": len(eligible),
                    "cap": ELIGIBLE_CAP,
                    "action": "eligible_cap",
                },
            )
            eligible = eligible[:ELIGIBLE_CAP]
        if not eligible:
            return []

        query_vec = self._get_embedding(query)
        if query_vec is None or len(query_vec) != 4096:
            logger.warning(
                "hybrid_search.embed_failed",
                extra={"surface": "knowledge_chunks", "scopes": scopes, "action": "embed_fail"},
            )
            return []

        vec_hits = _hybrid.vec_search(conn, "vec_knowledge", query_vec, eligible)
        fts_hits = _hybrid.fts_search(
            conn, "knowledge_fts", self._sanitize_fts_query(query), eligible,
        )
        fused = _hybrid.rrf_fuse([vec_hits, fts_hits])

        logger.info(
            "hybrid_search.executed",
            extra={
                "surface": "knowledge_chunks",
                "scopes": scopes,
                "query_len": len(query),
                "vec_hits": len(vec_hits),
                "fts_hits": len(fts_hits),
                "fused_unique": len(fused),
                "action": "hybrid_search",
            },
        )

        top_ids = [rowid for rowid, _ in fused[:limit]]
        if not top_ids:
            return []
        placeholders = ",".join("?" for _ in top_ids)
        rows = conn.execute(
            f"""
            SELECT id, scope, source, title, content, chunk_index, created_at
            FROM knowledge_chunks WHERE id IN ({placeholders})
            """,
            top_ids,
        ).fetchall()
        by_id = {row["id"]: row for row in rows}
        return [dict(by_id[rid]) for rid in top_ids if rid in by_id]



    def get_knowledge_by_source(self, source: str, scope: Optional[str] = None) -> List[KnowledgeChunk]:
        """Get all chunks from a specific source, optionally filtered by scope."""
        conn = self._connect()

        if scope is not None:
            cursor = conn.execute(
                """
                SELECT id, scope, source, title, content, chunk_index, created_at
                FROM knowledge_chunks
                WHERE source = ? AND scope = ?
                ORDER BY chunk_index
                """,
                (source, scope)
            )
        else:
            cursor = conn.execute(
                """
                SELECT id, scope, source, title, content, chunk_index, created_at
                FROM knowledge_chunks
                WHERE source = ?
                ORDER BY chunk_index
                """,
                (source,)
            )

        return [
            KnowledgeChunk(
                id=row["id"],
                scope=row["scope"],
                source=row["source"],
                title=row["title"],
                content=row["content"],
                chunk_index=row["chunk_index"],
                created_at=row["created_at"],
            )
            for row in cursor.fetchall()
        ]

    def delete_knowledge_source(self, source: str, scope: Optional[str] = None) -> int:
        """Delete all chunks from a source, optionally filtered by scope."""
        conn = self._connect()

        if scope is not None:
            cursor = conn.execute(
                "DELETE FROM knowledge_chunks WHERE source = ? AND scope = ?",
                (source, scope)
            )
        else:
            cursor = conn.execute(
                "DELETE FROM knowledge_chunks WHERE source = ?",
                (source,)
            )
        conn.commit()

        deleted = cursor.rowcount
        if deleted > 0:
            logger.info("Deleted chunks from source", extra={
                "count": deleted,
                "source": source,
                "scope": scope or None
            })
        return deleted

    def rescope_knowledge(self, old_scope: str, new_scope: str) -> int:
        """Move all knowledge from one scope to another."""
        conn = self._connect()

        cursor = conn.execute(
            "UPDATE knowledge_chunks SET scope = ? WHERE scope = ?",
            (new_scope, old_scope)
        )
        conn.commit()

        updated = cursor.rowcount
        if updated > 0:
            logger.info("Rescoped chunks", extra={
                "count": updated,
                "old_scope": old_scope,
                "new_scope": new_scope
            })
        return updated

    def get_knowledge_chunks_for_scope(self, scope: str, limit: int = 20) -> List[KnowledgeChunk]:
        """Get knowledge chunks for a scope (for spontaneous sharing selection)."""
        conn = self._connect()
        cursor = conn.execute(
            """
            SELECT id, scope, source, title, content, chunk_index, created_at
            FROM knowledge_chunks
            WHERE scope = ?
            ORDER BY RANDOM()
            LIMIT ?
            """,
            (scope, limit)
        )
        return [
            KnowledgeChunk(
                id=row["id"],
                scope=row["scope"],
                source=row["source"],
                title=row["title"],
                content=row["content"],
                chunk_index=row["chunk_index"],
                created_at=row["created_at"],
            )
            for row in cursor.fetchall()
        ]

    def get_knowledge_sources(self) -> List[Dict[str, Any]]:
        """Get list of all knowledge sources with chunk counts and scopes."""
        conn = self._connect()

        cursor = conn.execute(
            """
            SELECT scope, source, COUNT(*) as chunk_count, MAX(created_at) as last_updated
            FROM knowledge_chunks
            GROUP BY scope, source
            ORDER BY scope, source
            """
        )

        return [
            {
                "scope": row["scope"],
                "source": row["source"],
                "chunk_count": row["chunk_count"],
                "last_updated": row["last_updated"],
            }
            for row in cursor.fetchall()
        ]

    def get_knowledge_as_context(
        self,
        query: str,
        max_tokens: int = 1000,
        scopes: Optional[List[str]] = None,
        min_similarity: float = 0.0,
        min_bm25: float = 0.0,
    ) -> str:
        """Search knowledge and format as context for LLM.

        Args:
            query: Search query
            max_tokens: Approximate max tokens (chars / 4)
            scopes: Allowed knowledge scopes (None = all)
            min_similarity: Unused (kept for API compatibility; RRF fusion handles ranking)
            min_bm25: Unused (kept for API compatibility; RRF fusion handles ranking)

        Returns:
            Formatted context string
        """
        chunks = self.search_knowledge(query, limit=10, scopes=scopes)
        if not chunks:
            return ""

        logger.debug("Knowledge: hybrid results", extra={"count": len(chunks)})

        max_chars = max_tokens * 4  # Rough estimate
        lines = []
        total_chars = 0

        for chunk in chunks:
            chunk_text = f"\n[{chunk['title']}]\n{chunk['content']}"
            if total_chars + len(chunk_text) > max_chars:
                break
            lines.append(chunk_text)
            total_chars += len(chunk_text)

        if not lines:
            return ""
        return "Relevant knowledge:" + "\n".join(lines)

    # --- Cleanup Operations ---

    def cleanup_old_messages(self, keep_count: int = 1000) -> int:
        """
        Remove old messages, keeping the most recent ones.

        Args:
            keep_count: Number of recent messages to keep

        Returns:
            Number of messages deleted
        """
        conn = self._connect()

        cursor = conn.execute(
            """
            DELETE FROM messages
            WHERE id NOT IN (
                SELECT id FROM messages
                ORDER BY timestamp DESC
                LIMIT ?
            )
            """,
            (keep_count,)
        )
        conn.commit()

        deleted = cursor.rowcount
        if deleted > 0:
            logger.info("Cleaned up old messages", extra={"count": deleted})
        return deleted


    def record_quiet_sample(self, conversation_id: str, day_date: str, minutes: int) -> None:
        """Record or update today's last-inbound time (minutes since midnight)."""
        conn = self._connect()
        conn.execute(
            """
            INSERT INTO wind_quiet_samples (conversation_id, day_date, last_inbound_minutes, recorded_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(conversation_id, day_date) DO UPDATE SET
                last_inbound_minutes = excluded.last_inbound_minutes,
                recorded_at = excluded.recorded_at
            """,
            (conversation_id, day_date, minutes, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()

    def get_quiet_samples(self, conversation_id: str, limit: int = 14) -> list:
        """Return last N daily sign-off times (minutes since midnight), newest first."""
        conn = self._connect()
        rows = conn.execute(
            """
            SELECT last_inbound_minutes FROM wind_quiet_samples
            WHERE conversation_id = ?
            ORDER BY day_date DESC
            LIMIT ?
            """,
            (conversation_id, limit),
        ).fetchall()
        return [row["last_inbound_minutes"] for row in rows]

    def purge_old_quiet_samples(self, keep_days: int = 60) -> None:
        """Delete quiet samples older than keep_days."""
        delete_in_batches(self._connect(), "wind_quiet_samples", "day_date < date('now', ?)", (f"-{keep_days} days",))

    # --- Conversation settings (timezone, time awareness) ---

    def get_conversation_tz(self, conversation_id: str) -> Optional[str]:
        """Return IANA timezone string for a conversation, or None if not set."""
        conn = self._connect()
        row = conn.execute(
            "SELECT timezone FROM conversation_settings WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        if row and row["timezone"]:
            return row["timezone"]
        return None

    def get_conversation_zoneinfo(self, conversation_id: Optional[str]) -> ZoneInfo:
        """Conversation timezone as ZoneInfo; UTC when unset or invalid."""
        tz_name = self.get_conversation_tz(conversation_id) if conversation_id else None
        if tz_name:
            try:
                return ZoneInfo(tz_name)
            except Exception:
                pass
        return ZoneInfo("UTC")

    def set_conversation_timezone(self, conversation_id: str, tz_name: str) -> None:
        """Set IANA timezone for a conversation."""
        conn = self._connect()
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO conversation_settings (conversation_id, timezone, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET timezone = excluded.timezone, updated_at = excluded.updated_at
            """,
            (conversation_id, tz_name, now_iso),
        )
        conn.commit()

    def get_time_awareness(self, conversation_id: str) -> bool:
        """Return whether time awareness is on for a conversation (default on).

        Stored value: 0/NULL = not set (on), 1 = on, -1 = switched off.
        """
        conn = self._connect()
        row = conn.execute(
            "SELECT time_awareness FROM conversation_settings WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        return not (row and row["time_awareness"] == -1)

    def set_time_awareness(self, conversation_id: str, enabled: bool) -> None:
        """Set time awareness toggle for a conversation."""
        conn = self._connect()
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO conversation_settings (conversation_id, time_awareness, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET time_awareness = excluded.time_awareness, updated_at = excluded.updated_at
            """,
            (conversation_id, 1 if enabled else -1, now_iso),
        )
        conn.commit()


def create_memory_store() -> MemoryStore:
    """
    Factory function to create MemoryStore with settings from environment.

    Environment variables:
        JOI_MEMORY_DB: Path to database file (default: /var/lib/joi/memory.db)
        JOI_MEMORY_KEY_FILE: Path to encryption key file (required when DB is encrypted)

    The encryption key is loaded from the key file, not from environment variables,
    to avoid key leakage in logs or process listings.
    """
    db_path = os.getenv("JOI_MEMORY_DB", "/var/lib/joi/memory.db")

    # Key is loaded from file inside MemoryStore.__init__
    return MemoryStore(db_path)
