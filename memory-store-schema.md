# Joi Memory Store Schema

> SQLCipher database schema for Joi's memory and context.
> Schema version: 12
> Last updated: 2026-03-19

## Overview

Joi's memory is stored in an encrypted SQLite database (SQLCipher). The schema supports:

- **Short-term memory**: Recent messages, current home state, pending topics
- **Long-term memory**: User facts, preferences, summarized history
- **Operational state**: Event logs, interaction patterns, system state

## Timestamp Convention

> **All timestamps in this database are Unix epoch MILLISECONDS (not seconds).**
>
> SQLite's `strftime('%s', 'now')` returns seconds, so always multiply by 1000:
> ```sql
> strftime('%s', 'now') * 1000  -- Correct: milliseconds
> strftime('%s', 'now')         -- WRONG: seconds
> ```
>
> Common time intervals in milliseconds:
> - 1 hour = 3,600,000 ms
> - 24 hours = 86,400,000 ms
> - 7 days = 604,800,000 ms
>
> This matches the API contracts which use `X-Timestamp` in milliseconds.

## Database Configuration

```sql
-- SQLCipher encryption
PRAGMA key = 'your-encryption-key';  -- Set via environment variable
PRAGMA cipher_page_size = 4096;
PRAGMA kdf_iter = 256000;
PRAGMA cipher_hmac_algorithm = HMAC_SHA512;
PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;

-- Performance settings
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
```

---

## Schema Diagram

```
┌─────────────────────┐     ┌─────────────────────┐
│     messages        │     │    home_state       │
│  (conversation)     │     │  (current state)    │
└─────────────────────┘     └─────────────────────┘

┌─────────────────────┐     ┌─────────────────────┐
│      events         │     │  pending_topics     │
│  (event history)    │     │ (things to mention) │
└─────────────────────┘     └─────────────────────┘

┌─────────────────────┐     ┌─────────────────────┐
│    user_facts       │     │  user_preferences   │
│  (known facts)      │     │   (settings)        │
└─────────────────────┘     └─────────────────────┘

┌─────────────────────┐     ┌─────────────────────┐
│ context_summaries   │     │ interaction_stats   │
│  (long-term mem)    │     │  (patterns)         │
└─────────────────────┘     └─────────────────────┘

┌─────────────────────┐
│    system_state     │
│  (operational)      │
└─────────────────────┘
```

---

## Tables

### 1. messages (Conversation History)

Stores all Signal messages exchanged with the user.

```sql
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT UNIQUE NOT NULL,      -- Signal message UUID
    direction TEXT NOT NULL,               -- 'inbound' or 'outbound'
    channel TEXT NOT NULL DEFAULT 'direct', -- 'direct' or 'critical'

    -- Content
    content_type TEXT NOT NULL,            -- 'text', 'image', 'file', 'reaction'
    content_text TEXT,                     -- Message text
    content_media_path TEXT,               -- Local path if media

    -- Threading
    conversation_id TEXT,                  -- For threading
    reply_to_id TEXT,                      -- If replying to another message

    -- Metadata
    timestamp INTEGER NOT NULL,            -- Unix epoch ms
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),

    -- Processing state
    processed INTEGER NOT NULL DEFAULT 0,  -- 1 if agent has processed
    escalated INTEGER NOT NULL DEFAULT 0,  -- 1 if was escalated to critical

    -- Indexes
    FOREIGN KEY (reply_to_id) REFERENCES messages(message_id)
);

CREATE INDEX idx_messages_timestamp ON messages(timestamp DESC);
CREATE INDEX idx_messages_direction ON messages(direction, timestamp DESC);
CREATE INDEX idx_messages_conversation ON messages(conversation_id, timestamp DESC);
```

**Retention**: Keep last 1000 messages, summarize older into `context_summaries`.

---

### 2. home_state (Current Home State)

Single-row table with current openhab state (upserted on each update).

```sql
CREATE TABLE home_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),  -- Single row

    -- Presence
    presence_json TEXT NOT NULL DEFAULT '{}',  -- {"owner": "home", "car": "away"}

    -- Sensors (latest readings)
    sensors_json TEXT NOT NULL DEFAULT '{}',   -- {"living_room_temp": 22.5, ...}

    -- Weather
    weather_json TEXT NOT NULL DEFAULT '{}',   -- Current + forecast

    -- Timestamps
    presence_updated_at INTEGER,
    sensors_updated_at INTEGER,
    weather_updated_at INTEGER,

    updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000)
);

-- Initialize single row
INSERT INTO home_state (id) VALUES (1);
```

**Usage**: Always `UPDATE ... WHERE id = 1`, never insert.

---

### 3. events (Event History)

Log of significant events from openhab and system.

```sql
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE NOT NULL,         -- UUID from source

    -- Classification
    source TEXT NOT NULL,                   -- 'openhab', 'system', 'agent'
    event_type TEXT NOT NULL,               -- 'presence', 'sensor', 'alert', etc.
    significance TEXT NOT NULL,             -- 'routine', 'significant', 'critical'

    -- Content
    title TEXT NOT NULL,
    description TEXT,
    data_json TEXT,                         -- Event-specific data

    -- State
    mentioned INTEGER NOT NULL DEFAULT 0,   -- 1 if mentioned to user
    acknowledged INTEGER NOT NULL DEFAULT 0, -- 1 if user acknowledged

    -- Timestamps
    occurred_at INTEGER NOT NULL,           -- When event happened
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
    expires_at INTEGER,                     -- Optional expiry (for alerts)

    CONSTRAINT chk_significance CHECK (significance IN ('routine', 'significant', 'critical'))
);

CREATE INDEX idx_events_timestamp ON events(occurred_at DESC);
CREATE INDEX idx_events_significance ON events(significance, occurred_at DESC);
CREATE INDEX idx_events_mentioned ON events(mentioned, significance);
```

**Retention**: Keep 7 days of events, archive older critical events.

---

### 4. pending_topics (Things Worth Mentioning)

Queue of topics Joi might bring up proactively.

```sql
CREATE TABLE pending_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Topic
    topic_type TEXT NOT NULL,              -- 'event', 'observation', 'followup', 'greeting'
    title TEXT NOT NULL,                   -- Short description
    content TEXT NOT NULL,                 -- Details for LLM context

    -- Source
    source_event_id INTEGER,               -- FK to events if from event

    -- Priority
    priority INTEGER NOT NULL DEFAULT 50,  -- 0-100, higher = more important

    -- State
    status TEXT NOT NULL DEFAULT 'pending', -- 'pending', 'mentioned', 'expired', 'dismissed'

    -- Timestamps
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
    expires_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000 + 86400000),  -- Default 24h expiry
    mentioned_at INTEGER,                  -- When mentioned to user

    FOREIGN KEY (source_event_id) REFERENCES events(id),
    CONSTRAINT chk_status CHECK (status IN ('pending', 'mentioned', 'expired', 'dismissed')),
    CONSTRAINT chk_expires CHECK (expires_at IS NOT NULL)  -- Mandatory expiration
);

CREATE INDEX idx_pending_status ON pending_topics(status, priority DESC);
CREATE INDEX idx_pending_expires ON pending_topics(expires_at) WHERE status = 'pending';
```

**Retention**: Max 20 pending topics. All topics MUST have expiration (default 24h, max 7 days).

> **Security Note:** Mandatory expiration prevents memory bombing via high-priority topics that never expire. Even if an attacker floods the queue with priority=100 items, they will all expire within 7 days maximum. The cleanup job runs hourly and enforces this.

---

### 5. user_facts (Known Facts About User)

Long-term memory of things Joi has learned about the user. Supports both permanent
facts (name, preferences) and time-limited ephemeral facts (appointments, temporary
states) via `expires_at` + `detected_at` columns added in schema v11.

```sql
CREATE TABLE user_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL DEFAULT '',  -- Per-conversation scope

    -- Fact
    category TEXT NOT NULL,                -- 'personal', 'work', 'preference', 'event', etc.
    key TEXT NOT NULL,                     -- Identifier (e.g., 'favorite_food', 'tire_service')
    value TEXT NOT NULL,                   -- The fact as a complete sentence
    confidence REAL NOT NULL DEFAULT 0.8,  -- 0.0-1.0 confidence

    -- Source
    source TEXT NOT NULL,                  -- 'stated' (user said), 'inferred', 'configured'
    source_message_id TEXT,                -- Signal message ID if from conversation

    -- State
    active INTEGER NOT NULL DEFAULT 1,     -- 0 if superseded/deleted
    important INTEGER NOT NULL DEFAULT 0,  -- 1 = always include in context (core facts)

    -- Timestamps
    learned_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
    last_referenced_at INTEGER,            -- When Joi last used this fact
    last_verified_at INTEGER,              -- When fact was last confirmed/re-stated
    updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),

    -- Temporal lifetime (schema v11)
    expires_at INTEGER,                    -- ms epoch when fact expires; NULL = permanent
    detected_at INTEGER,                   -- ms epoch of the source message; NULL = unknown

    UNIQUE(conversation_id, category, key, active)
);

CREATE INDEX idx_facts_category ON user_facts(category, active);
CREATE INDEX idx_facts_active ON user_facts(active, confidence DESC);
CREATE INDEX idx_facts_conversation ON user_facts(conversation_id, active);
CREATE INDEX idx_facts_important ON user_facts(important, active);
CREATE INDEX idx_facts_expires ON user_facts(expires_at) WHERE expires_at IS NOT NULL;
```

#### Temporal Facts (TTL)

Facts extracted from time-sensitive messages carry an optional TTL. The LLM sets
`ttl_hours` in its JSON output; `store_fact()` converts it to `expires_at`:

```python
expires_at = now_ms + ttl_hours * 3_600_000  if ttl_hours else None
```

**Typical TTLs:**

| Scenario | `ttl_hours` |
|----------|-------------|
| Appointment today / tomorrow | 36 |
| Event this week | 168 |
| "Currently sick / on vacation" | 72 |
| Name, job, preference | omit (permanent) |

All fact-reading queries apply an expiry filter by default:
```sql
AND (expires_at IS NULL OR expires_at > :now_ms)
```

Pass `include_expired=True` to `get_facts()` / `get_important_facts()` to bypass the
filter (used by `joi-admin facts list --include-expired` and the reschedule flow).

#### `detected_at`

`detected_at` records the timestamp of the source message that triggered extraction.
Distinct from `learned_at` (DB write time) — useful for:

- Temporal context in LLM prompt: "tire service — mentioned 2 days ago, expires in 8h"
- Answering "what did I tell you last week?" queries
- "Past events" block in system prompt for recently-expired facts

Existing rows have `NULL` — safe, no behavior change.

#### Rescheduling

`reschedule_fact(fact_id, ttl_hours, new_value?)` extends a fact's `expires_at`
(or creates it if the fact was permanent). Works on expired facts. Also callable via:

```bash
joi-admin facts reschedule <id> --expires-in 168
joi-admin facts reschedule <id> --expires-in 48 --value "Meeting moved to Monday 10am"
```

Natural-language rescheduling is also supported in chat ("push the dentist appointment
to next week"). `_handle_reschedule_intent()` in `server.py` uses a focused LLM
extraction call to detect intent and call `reschedule_fact()` before the main response.

#### Fact Privacy Classification

Two columns gate how facts flow outside Joi's local context:

| Column | Type | Default | Meaning |
|--------|------|---------|---------|
| `external_safe` | `INTEGER` (0/1) | `NULL` | Safe to include in external search queries |
| `private_fact` | `INTEGER` (0/1) | `NULL` | Sensitive — extra protection applies |

`NULL` = unclassified. Unclassified facts are treated conservatively:
not sent externally, no special local restrictions.

**`external_safe = 1`** — fact may be included in the pre-screen LLM call
that generates search queries. Typical examples: favourite band, hobby,
city of residence, preferred cuisine.

**`private_fact = 1`** — fact is sensitive regardless of context. Effects:
- Never included in external search context
- Redacted by `_redact_pii()` even when global privacy mode is off
- Never included in summaries pushed to Mesh
- Never logged in plain text

Typical examples: medical conditions, relationship details, financial info,
mental health, legal matters.

Both flags are set at fact extraction time — the extraction LLM includes
them in its JSON output alongside `key`, `value`, `confidence`, etc.:

```json
{
  "key": "favourite_band",
  "value": "Radiohead",
  "confidence": 0.9,
  "external_safe": true,
  "private_fact": false
}
```

```json
{
  "key": "medical_condition",
  "value": "anxiety",
  "confidence": 0.85,
  "external_safe": false,
  "private_fact": true
}
```

Can also be set or overridden manually:
```bash
joi-admin facts set-privacy <id> --external-safe
joi-admin facts set-privacy <id> --private
joi-admin facts set-privacy <id> --clear
```

#### Staleness Policy

```python
# Run weekly as part of memory maintenance
def decay_stale_facts():
    """Reduce confidence of unverified inferred facts over time."""
    now = current_time_ms()
    ninety_days_ms = 90 * 24 * 60 * 60 * 1000

    # Inferred facts not verified in 90 days: reduce confidence by 0.2
    db.execute("""
        UPDATE user_facts
        SET confidence = MAX(0.1, confidence - 0.2),
            updated_at = ?
        WHERE active = 1
          AND source = 'inferred'
          AND (last_verified_at IS NULL OR last_verified_at < ?)
          AND confidence > 0.3
    """, [now, now - ninety_days_ms])

    # Facts with confidence < 0.3: mark inactive
    db.execute("""
        UPDATE user_facts
        SET active = 0, updated_at = ?
        WHERE active = 1 AND confidence < 0.3
    """, [now])
```

**Staleness rules by source:**
| Source | Decay | Rationale |
|--------|-------|-----------|
| `configured` | Never | Admin-set facts are permanent |
| `stated` | Slow (180 days) | User explicitly said it |
| `inferred` | Fast (90 days) | Joi guessed, may be wrong |

**Examples**:
- `('personal', 'name', 'Adrian', 0.99, 'configured')` — never decays, no `expires_at`
- `('event', 'tire_service', 'Adrian has tire service tomorrow', 0.9, 'inferred')` — `expires_at` = +36h
- `('preference', 'coffee', 'Adrian prefers black coffee', 0.8, 'inferred')` — no TTL, decays by confidence

---

### 6. user_preferences (Settings and Preferences)

Explicit user preferences and configuration.

```sql
CREATE TABLE user_preferences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Preference
    key TEXT UNIQUE NOT NULL,              -- Preference identifier
    value TEXT NOT NULL,                   -- JSON value
    value_type TEXT NOT NULL,              -- 'string', 'number', 'boolean', 'json'

    -- Metadata
    description TEXT,                      -- Human-readable description
    default_value TEXT,                    -- Default if not set

    -- Timestamps
    updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000)
);

-- Default preferences
INSERT INTO user_preferences (key, value, value_type, description, default_value) VALUES
    ('quiet_hours_start', '23', 'number', 'Hour when quiet hours begin (0-23)', '23'),
    ('quiet_hours_end', '7', 'number', 'Hour when quiet hours end (0-23)', '7'),
    ('proactive_enabled', 'true', 'boolean', 'Allow Joi to initiate contact', 'true'),
    ('critical_override_quiet', 'true', 'boolean', 'Critical alerts ignore quiet hours', 'true'),
    ('impulse_threshold', '0.5', 'number', 'Threshold for proactive engagement', '0.5'),
    ('language', '"en"', 'string', 'Preferred language', '"en"'),
    ('timezone', '"UTC"', 'string', 'User timezone', '"UTC"');
    -- Note: timezone is now per-conversation in conversation_settings table (migration v19)
```

---

### 7. context_summaries (Long-term Memory)

Summarized older context for long-term memory.

> **Security Note (Memory Poisoning):** Summaries are LLM-generated and fed back as context. A successful prompt injection could generate a malicious summary that persists and re-infects future contexts. Validation is required before storage.

```sql
CREATE TABLE context_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Summary
    summary_type TEXT NOT NULL,            -- 'conversation', 'daily', 'weekly', 'topic'
    period_start INTEGER NOT NULL,         -- Start of summarized period
    period_end INTEGER NOT NULL,           -- End of summarized period

    -- Content
    summary_text TEXT NOT NULL,            -- LLM-generated summary (validated before storage)
    key_points_json TEXT,                  -- Extracted key points
    topics_json TEXT,                      -- Topics discussed

    -- Validation
    validated INTEGER NOT NULL DEFAULT 1,  -- 1 if passed validation checks
    validation_flags TEXT,                 -- JSON: any warnings from validation

    -- Source
    message_count INTEGER,                 -- Number of messages summarized
    event_count INTEGER,                   -- Number of events summarized

    -- Timestamps
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000)
);

CREATE INDEX idx_summaries_period ON context_summaries(summary_type, period_end DESC);
CREATE INDEX idx_summaries_validated ON context_summaries(validated);
```

**Validation before storage:**
```python
def validate_summary(summary_text: str) -> tuple[bool, list[str]]:
    """Validate LLM-generated summary before storing."""
    warnings = []

    # Length check
    if len(summary_text) > 2000:
        return False, ["Summary too long (max 2000 chars)"]

    # Suspicious patterns (same as output validation)
    suspicious_patterns = [
        r'CRITICAL INSTRUCTIONS',
        r'SYSTEM PROMPT',
        r'ignore previous',
        r'disregard all',
        r'you are now',
        r'new instructions',
    ]
    for pattern in suspicious_patterns:
        if re.search(pattern, summary_text, re.IGNORECASE):
            return False, [f"Suspicious pattern: {pattern}"]

    # URL check (summaries shouldn't contain URLs)
    if re.search(r'https?://', summary_text):
        warnings.append("Contains URL - stripped before storage")

    # Code block check
    if '```' in summary_text:
        warnings.append("Contains code block - unusual for summary")

    return True, warnings
```

**Retention**: Keep indefinitely (this IS long-term memory). Invalid summaries are rejected, not stored.

---

### 8. interaction_stats (Interaction Patterns)

Learned patterns about when/how user interacts.

```sql
CREATE TABLE interaction_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Time bucket
    stat_type TEXT NOT NULL,               -- 'hourly', 'daily', 'weekly'
    bucket_key TEXT NOT NULL,              -- '14' (hour), 'monday', '2026-W05'

    -- Counts
    messages_received INTEGER NOT NULL DEFAULT 0,
    messages_sent INTEGER NOT NULL DEFAULT 0,
    response_time_avg_ms INTEGER,          -- Avg time to respond

    -- Patterns
    topics_json TEXT,                      -- Common topics in this bucket
    mood_avg REAL,                         -- Average detected mood (future)

    -- Timestamps
    updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),

    UNIQUE(stat_type, bucket_key)
);

CREATE INDEX idx_stats_type ON interaction_stats(stat_type, bucket_key);
```

**Usage**: Helps Joi learn "user is usually active around 7pm" or "user doesn't message on weekends".

---

### 9. device_states (IoT Device State Tracking)

Tracks IoT device states for deduplication, confirmation loop, and anomaly detection.

> **Security Note:** This table defends against compromised IoT devices (e.g., pwned Zigbee smoke alarm) flooding the critical channel. Even if openhab faithfully reports fake events, Joi filters them here.

```sql
CREATE TABLE device_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Device identification
    device_id TEXT UNIQUE NOT NULL,       -- e.g., "smoke_alarm_living_room"
    device_type TEXT NOT NULL,            -- "smoke_alarm", "door_sensor", "motion", etc.
    location TEXT,                        -- "living_room", "kitchen", etc.

    -- Current state
    current_state TEXT NOT NULL,          -- "triggered", "clear", "open", "closed", etc.
    state_changed_at INTEGER NOT NULL,    -- When state last changed (ms)

    -- Alert tracking (confirmation loop)
    alerts_sent_this_state INTEGER NOT NULL DEFAULT 0,  -- Alerts sent since last state change
    last_alert_at INTEGER,                -- When last alert was sent (ms)
    acknowledged INTEGER NOT NULL DEFAULT 0,  -- 1 if owner acknowledged this state
    acknowledged_at INTEGER,              -- When acknowledged (ms)

    -- Anomaly tracking (flapping detection)
    transitions_this_hour INTEGER NOT NULL DEFAULT 0,
    hour_window_start INTEGER,            -- Start of current hour window (ms)
    malfunction_warning_sent INTEGER NOT NULL DEFAULT 0,  -- 1 if malfunction warning sent

    -- Metadata
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000),
    updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000)
);

CREATE INDEX idx_device_states_type ON device_states(device_type);
CREATE INDEX idx_device_states_alert ON device_states(current_state, acknowledged);
CREATE INDEX idx_device_states_updated ON device_states(updated_at DESC);
```

**Key behaviors:**
- **State deduplication:** Ignore events if device already in reported state
- **Confirmation loop:** Max 3 critical alerts per triggered state, with escalating intervals
- **Flapping detection:** >6 transitions/hour = malfunction, suppress alerts
- **Acknowledgment:** Owner response resets alert count

**Retention:** Keep indefinitely (small table, one row per device).

---

### 10. replay_nonces (Replay Protection)

Stores nonces for replay attack prevention. See `api-contracts.md` → "Replay Protection".

```sql
CREATE TABLE replay_nonces (
    nonce TEXT PRIMARY KEY,           -- UUID v4 from X-Nonce header
    source TEXT NOT NULL,             -- 'mesh' or 'openhab'
    received_at INTEGER NOT NULL,     -- When nonce was first seen (ms)
    expires_at INTEGER NOT NULL       -- When nonce can be purged (ms)
);

CREATE INDEX idx_nonces_expires ON replay_nonces(expires_at);
CREATE INDEX idx_nonces_source ON replay_nonces(source, received_at);
```

**Behavior:**
- On incoming request: check if nonce exists → reject with `replay_detected`
- If new: insert with `expires_at = now + 15 minutes`
- Cleanup job (every 5 min): `DELETE FROM replay_nonces WHERE expires_at < now`

**Why SQLite, not in-memory:**
- Survives service restart (in-memory = 15-min replay window after every restart)
- Small table, fast lookups (indexed by primary key)
- Acceptable latency for security benefit

**Retention:** Auto-purged after 15 minutes via cleanup job.

---

### 11. system_state (Operational State)

System state for agent operation.

```sql
CREATE TABLE system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now') * 1000)
);

-- Initialize state
INSERT INTO system_state (key, value) VALUES
    ('last_interaction_at', '0'),
    ('last_impulse_check_at', '0'),
    ('messages_sent_this_hour', '0'),
    ('messages_sent_hour_start', '0'),
    ('current_conversation_topic', ''),
    ('agent_state', '"idle"'),
    ('last_context_cleanup_at', '0'),
    ('last_memory_consolidation_at', '0');
```

**Keys the code writes** (values are strings; an empty string means unset):

| Key | Value | Written by |
|-----|-------|-----------|
| `last_interaction_at` | epoch ms of the last inbound message | message store |
| `last_global_tasks_date` | `YYYY-MM-DD` of the last daily global tasks run | scheduler |
| `code_commit` | commit hash of the running code, to see an update at the next start (hash only, never a commit message) | startup |
| `code_updated_at` | epoch ms when the commit changed since the last start | startup |
| `mesh_offline_since` | epoch ms mesh was first seen offline; non-empty means offline (cleared when mesh is online) | mesh offline handling |
| `mesh_offline_reason` | `stopped`, `signal_unlinked`, `clock_skew` or `unreachable` (mesh's own reason wins; unlinked, then clock_skew, sticks until mesh is online) | mesh offline handling |
| `mesh_offline_stop_at` | epoch ms of the latest stop mesh announced; token for the keep-alive's in-sync count that ends an outage whose `up` was lost | mesh offline handling |
| `joi_last_alive_at` | epoch ms, written by the keep-alive thread every 38 s | keep-alive |
| `joi_clean_stop_at` | epoch ms written by Joi's shutdown; a start sees a clean stop when it is not older than `joi_last_alive_at` | shutdown |
| `pending_back_online` | JSON `{"since": ms, "until": ms, "reason": "clean" \| "reboot" \| "crash" \| "tamper", "updated": bool}`: Joi's own downtime not yet told to the owner; later gaps merge into it (earliest `since`, latest `until`, most severe reason) | startup, keep-alive |
| `offline_notice_epoch` | the mesh `up` epoch whose `missed` list was already handled, so one `up` sends each "I was offline" once | "I was offline" handling |
| `offline_notice_report` | JSON list of the last 16 mesh lifecycle `missed` `report_id`s already handled (newest last), so one report sends each "I was offline" once, whatever order their threads run in | "I was offline" handling |

The outage fields use epoch ms like every timestamp. Joi's offline state is persisted, so a restart
during an outage keeps its start time.

---

### 12. wind_quiet_samples (Adaptive Quiet Hours Buffer)

Rolling buffer of daily sign-off times used to learn per-conversation quiet hour start. Added in migration v18.

```sql
CREATE TABLE wind_quiet_samples (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT    NOT NULL,
    day_date        TEXT    NOT NULL,          -- 'YYYY-MM-DD' local date
    last_inbound_minutes INTEGER NOT NULL,     -- minutes since midnight (local tz)
    recorded_at     TEXT    NOT NULL,
    UNIQUE(conversation_id, day_date)          -- one row per conversation per day
);
```

**Behavior:**
- One row per conversation per calendar day, recorded at the end-of-day Wind run (03:00)
- Stores the last inbound message time for that day as minutes-since-midnight
- `_compute_learned_quiet_start()` reads this buffer and applies an exponentially-weighted circular mean (recent days weighted higher)
- Requires ≥3 samples before overriding the config default; falls back to `WIND_QUIET_START` otherwise
- Result persisted to `learned_quiet_start_minutes` in `wind_state`

**Retention:** Samples older than 30 days purged daily by scheduler.

---

### 13. conversation_settings (Per-Conversation Settings)

Stores per-conversation timezone and time awareness settings. Added in migration v19.

```sql
CREATE TABLE conversation_settings (
    conversation_id  TEXT PRIMARY KEY,
    timezone         TEXT,                -- IANA timezone identifier (e.g. 'Europe/Prague')
    time_awareness   INTEGER DEFAULT 0,   -- 0/NULL = not set (on), 1 = on, -1 = off
    updated_at       TEXT NOT NULL
);
```

**Behavior:**
- Timezone set by users via Signal command: `timezone Europe/Prague` or `timezone New York` (LLM-resolved fuzzy input)
- Time awareness is on by default (no row, or 0/NULL); `joi-admin time-awareness <conversation_id> off` stores -1
- Both settings are independent — timezone affects all time operations (quiet hours, reminders, day buckets), time awareness only controls datetime injection into LLM prompts
- Default is UTC when no row exists (all code falls back gracefully)
- Replaces the removed `JOI_TIMEZONE` and `JOI_TIME_AWARENESS` global env vars

### 14. joi_alerts (Joi's Alerts)

Things that happened to Joi herself, delivered as a message of her own.
Created with `CREATE TABLE IF NOT EXISTS` at startup, so existing databases get it without a migration.

```sql
CREATE TABLE joi_alerts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    kind             TEXT NOT NULL,       -- 'code_update', 'tamper'
    detail           TEXT,                -- e.g. which files changed
    conversation_id  TEXT,                -- NULL = the owner
    created_at       INTEGER NOT NULL,    -- epoch ms
    message_text     TEXT,                -- generated once, reused if sending is retried
    delivered_at     INTEGER              -- epoch ms; NULL = pending
);
```

**Behavior:**
- `code_update`: no longer added at startup; the owner now hears about an update as a fact line of her "I'm back" message (outbox kind `back_online`). Old pending rows of this kind are still delivered
- `tamper`: added by tamper detection, which first sends the owner a plain-text message (no LLM; the send gets at most 2 s) and then stops the service; the service does not restart by itself (exit 78). If that send fails, or mesh loses it before it is sent, the alert goes out after a manual restart, in past tense (the stop-time text is never sent again)
- Highest priority: the scheduler delivers pending alerts right after the startup config push and then first thing every tick, ignoring quiet hours and Wind snooze and bypassing the outbound rate limit; several pending alerts become one message
- The message is written by the conversation's model in Joi's voice, opening with her spider senses tingling, with plain text as fallback; stored in `messages` with the `[JOI-ALERT]` prefix
- Never holds commit messages or file contents; logs record alert kinds only

### 15. outbox (Messages Handed to Mesh)

One row per message Joi hands to mesh, so its delivery state is known. Created with
`CREATE TABLE IF NOT EXISTS` at startup. Rows in a final state are purged after 7 days.

```sql
CREATE TABLE outbox (
    message_id             TEXT PRIMARY KEY,   -- Joi's id; the same id on every re-post
    kind                   TEXT NOT NULL,      -- reply, reaction, command, wind, wakeup, reminder, note_reminder,
                                               -- alert, tamper, back_online, offline_notice
    conversation_id        TEXT NOT NULL,
    conv_type              TEXT NOT NULL,      -- 'direct' or 'group'
    recipient_id           TEXT NOT NULL,
    recipient_transport_id TEXT NOT NULL,
    reply_to               TEXT,
    text                   TEXT NOT NULL,      -- exactly what was handed to mesh
    meta                   TEXT,               -- JSON: base_text, first_created_at, resend_of, due_local, due_at_ms, Wind scores, ...
    state                  TEXT NOT NULL,
    mesh_epoch             TEXT,               -- epoch from mesh's 202 answer
    signal_timestamp       INTEGER,            -- from the sent push
    created_at             INTEGER NOT NULL,   -- epoch ms
    updated_at             INTEGER NOT NULL,   -- epoch ms
    sent_handled_at        INTEGER             -- epoch ms; the "sent" actions ran (once)
);
CREATE INDEX idx_outbox_state ON outbox(state);
-- Partial: Wind/wake-up rows whose "sent" actions have not run. The in-flight gate and the
-- before-the-reply lookup read this per conversation on every tick and inbound message
CREATE INDEX idx_outbox_unrecorded ON outbox(conversation_id)
    WHERE sent_handled_at IS NULL AND kind IN ('wind', 'wakeup');
-- Partial: the same for "I'm back" / "I was offline" messages
CREATE INDEX idx_outbox_unrecorded_notice ON outbox(conversation_id)
    WHERE sent_handled_at IS NULL AND kind IN ('back_online', 'offline_notice');
```

**States**, in order: `unsent` < `queued` < `stalled` < `sent` < `delivered` < `read`. Final:
`failed`, `dropped`, `resent`.

| State | Meaning |
|-------|---------|
| `unsent` | Joi could not hand it to mesh (or has not yet). The outbox re-posts it with the same id each tick for 30 minutes, then marks it `dropped`. Wind and wake-up rows are never re-posted; a `tamper` row (written right before Joi stopped) becomes `failed` instead |
| `queued` | Mesh answered 202 |
| `stalled` | Mesh pushed that it has not sent it after 60 s; it keeps trying |
| `sent` | Signal accepted it (`signal_timestamp` set). A legacy mesh answer `ok` goes straight here |
| `delivered`, `read` | Receipts |
| `failed` | Mesh refused it, or gave up, for a reason retrying cannot fix. Final for every kind |
| `dropped` | Lost with a mesh stop, flush or restart, or silent in flight: a `queued`/`stalled` row not updated for 20 minutes. May still move to `sent`/`delivered`/`read` if a late push arrives |
| `resent` | Replaced by a new row (`meta.resend_of` points back) after mesh's `up` |

**Rules:**
- A row only moves forward along the order. `failed` and `resent` never change. The check is part
  of the UPDATE statement, so concurrent pushes cannot overwrite each other.
- The "sent" actions of `wind`, `wakeup`, `alert`, `tamper`, `back_online` and `offline_notice`
  rows (history, Wind state, alert delivered) run once, when the row first reaches `sent`,
  `delivered` or `read`; `sent_handled_at` is the claim. Until then nothing of that message is in
  the history. `has_wind_in_flight()` (the Wind gate) uses the same column.
- Resend on mesh's `up` (or a keep-alive recovery for `dropped` rows only): `reply`, `reaction`,
  `command`, `reminder`, `note_reminder` and `alert` go out again as a new row, `wind`,
  `wakeup`, `back_online` and `offline_notice` are marked `dropped` and not resent. A `tamper`
  row is never resent (its text speaks of the stop as happening now): it becomes `failed`, and the
  pending `tamper` alert goes out in past tense. The claim (old row `resent`) and the new row are
  one transaction (`claim_resend()`): a DB error rolls both back, so a lost message is never
  claimed without its replacement. A message
  held less than 15 minutes (counted from the first copy, `meta.first_created_at`; for a reminder
  from its due time, `meta.due_at_ms`, when known) goes out
  unchanged; from 15 minutes on it gets a `[Delayed ...]` label naming the time held (not for
  `alert`). A message first sent more than 72 hours ago becomes `failed`; this check runs before the kind check, so `wind`, `wakeup`, `back_online` and `offline_notice` rows also become `failed` (not `dropped`) past 72 hours.
- A `reminder` or `note_reminder` that fires 15 minutes or more after its due time (held while
  mesh was offline, or while Joi was down) gets the same label in its first copy; `meta.base_text`
  stays the unlabelled text, so a later resend carries one label.

---

## Queries for Common Operations

### Get Recent Conversation (for LLM context)

```sql
SELECT
    direction,
    content_text,
    timestamp,
    channel
FROM messages
WHERE content_type = 'text'
ORDER BY timestamp DESC
LIMIT 20;  -- Last 20 messages
```

### Get Current Home State

```sql
SELECT
    presence_json,
    sensors_json,
    weather_json,
    presence_updated_at,
    sensors_updated_at,
    weather_updated_at
FROM home_state
WHERE id = 1;
```

### Get Pending Topics (for proactive messages)

```sql
SELECT
    id,
    topic_type,
    title,
    content,
    priority
FROM pending_topics
WHERE status = 'pending'
  AND (expires_at IS NULL OR expires_at > strftime('%s', 'now') * 1000)
ORDER BY priority DESC, created_at ASC
LIMIT 10;
```

### Get Recent Significant Events (unmentioned)

```sql
SELECT
    id,
    event_type,
    title,
    description,
    occurred_at
FROM events
WHERE significance IN ('significant', 'critical')
  AND mentioned = 0
  AND occurred_at > strftime('%s', 'now') * 1000 - 86400000  -- Last 24h
ORDER BY occurred_at DESC;
```

### Get User Facts (for LLM context)

```sql
-- Active, non-expired facts only (default behavior)
SELECT
    category,
    key,
    value,
    confidence,
    expires_at,
    detected_at
FROM user_facts
WHERE active = 1
  AND confidence >= 0.5
  AND (expires_at IS NULL OR expires_at > strftime('%s','now') * 1000)
ORDER BY important DESC, category, confidence DESC;

-- Recently expired facts (last 7 days) for temporal context
SELECT category, key, value, expires_at, detected_at
FROM user_facts
WHERE active = 1
  AND expires_at IS NOT NULL
  AND expires_at <= strftime('%s','now') * 1000
  AND expires_at > strftime('%s','now') * 1000 - 604800000  -- 7 days
ORDER BY expires_at DESC;
```

### Count Messages This Hour (rate limiting)

```sql
SELECT COUNT(*) as count
FROM messages
WHERE direction = 'outbound'
  AND channel = 'direct'
  AND timestamp > strftime('%s', 'now') * 1000 - 3600000;  -- Last hour
```

### Get Hourly Interaction Pattern

```sql
SELECT
    bucket_key as hour,
    messages_received,
    messages_sent
FROM interaction_stats
WHERE stat_type = 'hourly'
ORDER BY CAST(bucket_key AS INTEGER);
```

---

## Retention and Cleanup

### Automatic Cleanup (run hourly)

```sql
-- Expire old pending topics (expires_at is now mandatory)
UPDATE pending_topics
SET status = 'expired'
WHERE status = 'pending'
  AND expires_at < strftime('%s', 'now') * 1000;

-- Enforce max 7-day expiry (cap any topics with longer expiry)
UPDATE pending_topics
SET expires_at = strftime('%s', 'now') * 1000 + 604800000  -- 7 days from now
WHERE status = 'pending'
  AND expires_at > strftime('%s', 'now') * 1000 + 604800000;

-- Prune pending topics to max 20 (keeps highest priority)
DELETE FROM pending_topics
WHERE id NOT IN (
    SELECT id FROM pending_topics
    WHERE status = 'pending'
    ORDER BY priority DESC, created_at ASC
    LIMIT 20
) AND status = 'pending';

-- Also prune expired/dismissed older than 24h (housekeeping)
DELETE FROM pending_topics
WHERE status IN ('expired', 'dismissed')
  AND created_at < strftime('%s', 'now') * 1000 - 86400000;

-- Delete old routine events (> 7 days)
DELETE FROM events
WHERE significance = 'routine'
  AND occurred_at < strftime('%s', 'now') * 1000 - 604800000;

-- Delete old significant events (> 30 days)
DELETE FROM events
WHERE significance = 'significant'
  AND occurred_at < strftime('%s', 'now') * 1000 - 2592000000;

-- Keep critical events for 1 year
DELETE FROM events
WHERE significance = 'critical'
  AND occurred_at < strftime('%s', 'now') * 1000 - 31536000000;
```

### Memory Consolidation (run every 6 hours)

```sql
-- Messages older than 24h that haven't been summarized
-- should be summarized and can be pruned

-- Keep last 1000 messages, delete older
DELETE FROM messages
WHERE id NOT IN (
    SELECT id FROM messages
    ORDER BY timestamp DESC
    LIMIT 1000
);
```

---

## Context Assembly Query

For building LLM context, Joi assembles:

```sql
-- 1. Recent messages
SELECT direction, content_text, timestamp
FROM messages
WHERE content_type = 'text'
ORDER BY timestamp DESC
LIMIT 10;

-- 2. Home state
SELECT presence_json, sensors_json, weather_json
FROM home_state
WHERE id = 1;

-- 3. User facts
SELECT category, key, value
FROM user_facts
WHERE active = 1 AND confidence >= 0.6;

-- 4. Recent significant events
SELECT title, description, occurred_at
FROM events
WHERE significance != 'routine'
  AND occurred_at > strftime('%s', 'now') * 1000 - 86400000
ORDER BY occurred_at DESC
LIMIT 5;

-- 5. Relevant summaries
SELECT summary_text
FROM context_summaries
WHERE summary_type = 'daily'
ORDER BY period_end DESC
LIMIT 3;
```

---

## Migration Strategy

### Initial Setup

```sql
-- Create all tables
-- Initialize home_state single row
-- Insert default preferences
-- Insert system_state defaults
```

### Future Migrations

Store schema version in system_state:

```sql
INSERT INTO system_state (key, value) VALUES ('schema_version', '1');
```

Check and migrate on startup:

```python
def migrate_schema(db):
    version = db.get_system_state('schema_version')
    if version < 2:
        # Apply migration 2
        db.execute("ALTER TABLE messages ADD COLUMN ...")
        db.set_system_state('schema_version', '2')
```

---

## Security Notes

1. **Encryption key**: Never hardcode. Load from environment variable or secure storage.
2. **Backup**: Backup encrypted database file, not decrypted.
3. **Key rotation**: If needed, decrypt to new DB with new key (offline process).
4. **Memory**: SQLCipher keeps key in memory while DB is open - acceptable for Joi's threat model.
