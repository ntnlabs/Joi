# Joi API

The core Joi AI assistant API running on the Joi VM.

## Quick Start

```bash
# Install dependencies (system-wide)
sudo apt install python3-pip
sudo pip3 install flask requests

# Run
./run.sh
```

## Ollama Setup

Ollama runs in Docker with GPU support:

```bash
# Install nvidia-container-toolkit (if not already)
sudo apt install nvidia-container-toolkit
sudo systemctl restart docker

# Run Ollama with GPU
docker run -d --gpus all \
  -v ollama:/root/.ollama \
  -p 11434:11434 \
  --name ollama \
  --restart unless-stopped \
  ollama/ollama

# Pull the model
docker exec ollama ollama pull llama3

# Verify GPU is being used
docker exec ollama nvidia-smi
docker exec ollama ollama ps  # Should show GPU in PROCESSOR column
```

**Note:** Without `--gpus all`, Ollama runs on CPU which is significantly slower and may cause timeouts with larger context windows.

## Environment Variables

See [env-reference.md](../../env-reference.md) for complete documentation.

### Core
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_BIND_HOST` | 0.0.0.0 | API bind address |
| `JOI_BIND_PORT` | 8443 | API port |
| `JOI_LOG_LEVEL` | INFO | Logging level |

### LLM
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_OLLAMA_URL` | http://localhost:11434 | Ollama API URL |
| `JOI_OLLAMA_MODEL` | llama3 | Model to use |
| `JOI_LLM_TIMEOUT` | 180 | LLM request timeout (seconds) |

### Mesh
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_MESH_URL` | http://mesh:8444 | Mesh proxy URL for outbound |

### Memory
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_MEMORY_DB` | /var/lib/joi/memory.db | SQLite database path |
| `JOI_CONTEXT_MESSAGES` | 50 | Recent messages in LLM context (min 22) |
| `JOI_REQUIRE_ENCRYPTED_DB` | 1 | Require encrypted DB (fail if not available) |

### Compaction
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_COMPACT_BATCH_SIZE` | 20 | Messages to compact when context exceeded (10 <= x < context/2) |
| `JOI_CONSOLIDATION_MODEL` | (none) | Optional model for fact extraction (low temp recommended) |
| `JOI_MESSAGE_RETENTION_DAYS` | 0 | Days before fully-processed messages are hard-deleted (0 = keep forever, max 90) |

### RAG
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_RAG_ENABLED` | 1 | Enable knowledge retrieval |
| `JOI_RAG_MAX_TOKENS` | 500 | Max tokens for RAG context |

### Time Awareness

Timezone and time awareness are per-conversation settings stored in the database
(not environment variables). Users set their timezone via Signal command:
`timezone Europe/Prague` or `timezone New York` (LLM-resolved). Time awareness
(injecting current datetime into prompts) is on by default; switch it off for a
conversation with `joi-admin time-awareness <conversation_id> off`.
Default timezone is UTC when not set.

### Scheduler
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_SCHEDULER_ENABLED` | 1 | Enable background scheduler |
| `JOI_SCHEDULER_INTERVAL` | 60 | Tick interval in seconds |
| `JOI_SCHEDULER_STARTUP_DELAY` | 10 | Startup delay in seconds |

### GPU
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_GPU_COUNT` | 0 | GPUs Joi must have at boot (0-8; 0 = no wait, no check) |
| `JOI_GPU_WAIT_SECONDS` | 360 | Give up waiting for the GPUs after this long (1-480) |
| `JOI_GPU_STABLE_SECONDS` | 30 | The GPU count must hold this long (1-120) |
| `JOI_GPU_POLL_SECONDS` | 5 | Seconds between checks (1-30) |

GPU preparation at boot: `joi-gpu-prepare.service` runs before `joi-api` (a drop-in makes
`joi-api` require it). It waits until `JOI_GPU_COUNT` GPUs are listed and stable, refreshes
Docker's GPU list, restarts the `ollama` container and checks the container sees the GPUs.
If it gives up (exit 1) or a setting is bad (exit 2), `joi-api` does not start. This matters
for a Thunderbolt eGPU dock that attaches minutes late after a reboot; see
`sysprep/maintenance.md`, "eGPU Lost". Details: `/opt/joi/execution/joi/scripts/joi-gpu-prepare --help`.

### Prompts
| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_PROMPTS_DIR` | /var/lib/joi/prompts | Directory for per-user/group prompts |

## Custom Models (Modelfile)

Ollama Modelfiles let you create custom model variants with baked-in personality and parameters.

### Creating a Custom Model

```bash
# 1. Copy and customize the template
cp ollama/Modelfile.example ollama/Modelfile
vim ollama/Modelfile

# 2. Build the model
docker exec joi-brain ollama create joi -f /opt/joi/execution/joi/ollama/Modelfile

# 3. Test it
docker exec -it joi-brain ollama run joi "Hey"

# 4. Use it (global default)
# In /etc/default/joi-api:
JOI_OLLAMA_MODEL=joi
```

### What Gets Baked In

| Setting | Effect |
|---------|--------|
| `FROM` | Base model to customize |
| `PARAMETER temperature` | Creativity (0.0-1.0) |
| `PARAMETER top_p` | Vocabulary diversity |
| `PARAMETER num_ctx` | Context window size |
| `SYSTEM` | Base personality prompt |

Changes require re-running `ollama create` to take effect.

### Context Size and GPU Memory

Ollama keeps one loaded copy of a base model and reuses it for every
Modelfile built from that base, but only while they all use the same
`num_ctx`. A request with a different `num_ctx` makes Ollama unload the model
and load it again with the new context.

What that costs depends on how the GPU is connected:

- **Internal GPU** (e.g. GTX 1650): reloads are quick, and a smaller context
  per role keeps more of the model in VRAM. Different values per Modelfile
  pay off.
- **eGPU over Thunderbolt**: every reload crosses the Thunderbolt link and is
  slower. Prefer one value in every Modelfile built from the same base, and
  reload only when a role has a real reason to need a different context.

Models with a different base (translation, embeddings) always load
separately, whatever their `num_ctx`. On a small card they push the main
model out of VRAM.

Values Joi has run with:

| Modelfile | Role | GTX 1650, 4 GB, internal | RTX 3080, 12 GB, Thunderbolt eGPU |
|-----------|------|--------------------------|-----------------------------------|
| `Modelfile.example` | Main replies (template) | 4096 | 8192 |
| `Modelfile_detector` | Intent and mood detection | 4096 | 8192 |
| `Modelfile_curiosity` | Wind topics | 6144 | 8192 |
| `Modelfile_consolidator` | Fact extraction and summaries | 8192 | 8192 |
| `Modelfile_engagement` | Wind engagement | 2048 | 8192 |
| `Modelfile_translate_*` | Translation (different base) | 2048 | 8192 |

The prompt budgets were raised with the larger card: `JOI_FACTS_FTS_MAX_TOKENS`
400 on the 1650, 800 on the 3080; `JOI_MAX_PINNED_FACTS` 20 and 40.

The repo ships the 3080 values. For a 4 GB card, change `PARAMETER num_ctx`
in each Modelfile and run `ollama create` again. `JOI_OLLAMA_NUM_CTX` in
`/etc/default/joi-api` overrides every Modelfile with one value.

### Multiple Model Variants

Create different models for different use cases:

```bash
ollama create joi -f Modelfile.joi           # Default personality
ollama create joi-creative -f Modelfile.creative  # More creative
ollama create joi-formal -f Modelfile.formal      # Business-like
```

## Per-User/Group Configuration

Different users or groups can use different models and context sizes via config files.

### Directory Structure

All files are optional. Create only what you need - system falls back to env vars or hardcoded defaults.

```
/var/lib/joi/prompts/
├── default.txt              # Default system prompt
├── default.model            # Default model name
├── default.context          # Default context message count
├── default.compact_window   # Default compaction batch size
├── default.consolidation    # Default consolidation model
├── default.fact_prompt      # Default fact extraction prompt
├── default.summary_prompt   # Default summarization prompt
├── users/
│   ├── +1234567890.txt            # User's system prompt
│   ├── +1234567890.model          # User's model
│   ├── +1234567890.context        # User's context size
│   ├── +1234567890.compact_window # User's compact batch size
│   ├── +1234567890.consolidation  # User's consolidation model
│   ├── +1234567890.fact_prompt    # User's fact extraction prompt
│   ├── +1234567890.summary_prompt # User's summarization prompt
│   └── +1234567890.knowledge      # User's additional RAG scopes
└── groups/
    ├── ABC123.txt                 # Group's system prompt
    ├── ABC123.model               # Group's model
    ├── ABC123.context             # Group's context size
    ├── ABC123.compact_window      # Group's compact batch size
    ├── ABC123.consolidation       # Group's consolidation model
    ├── ABC123.fact_prompt         # Group's fact extraction prompt
    ├── ABC123.summary_prompt      # Group's summarization prompt
    └── ABC123.knowledge           # Group's additional RAG scopes
```

### File Types

| File | Contains | Fallback |
|------|----------|----------|
| `.txt` | System prompt text | default.txt → hardcoded |
| `.model` | Model name (e.g., `joi-creative`) | default.model → `JOI_OLLAMA_MODEL` |
| `.context` | Number of messages (e.g., `50`) | default.context → `JOI_CONTEXT_MESSAGES` |
| `.compact_window` | Compaction batch size (e.g., `20`) | default.compact_window → `JOI_COMPACT_BATCH_SIZE` |
| `.consolidation` | Consolidation model name | default.consolidation → `JOI_CONSOLIDATION_MODEL` |
| `.fact_prompt` | Fact extraction prompt (must have `{conversation}`) | default.fact_prompt → hardcoded |
| `.summary_prompt` | Summarization prompt (must have `{conversation}`) | default.summary_prompt → hardcoded |
| `.knowledge` | Additional RAG scopes (one per line) | Own scope only |

### Model/Prompt Combinations

| Has .model? | Has .txt? | Result |
|-------------|-----------|--------|
| No | No | Default model + default prompt |
| No | Yes | Default model + user's prompt |
| No | Empty | Default model + default prompt (empty = no file) |
| Yes | No | User's model + NO prompt (Modelfile handles it) |
| Yes | Yes | User's model + user's prompt (additions) |
| Yes | Empty | User's model + NO prompt (Modelfile handles it) |

**Note:** To use NO prompt without a custom model, you must create a `.model` file. Without it, the default prompt is always used.

### Example Setup

```bash
# User gets creative model with smaller context (for smaller model)
echo "joi-creative" > /var/lib/joi/prompts/users/+1234567890.model
echo "20" > /var/lib/joi/prompts/users/+1234567890.context
echo "10" > /var/lib/joi/prompts/users/+1234567890.compact_window

# Group gets formal model with larger context and more aggressive compaction
echo "joi-formal" > /var/lib/joi/prompts/groups/ABC123.model
echo "100" > /var/lib/joi/prompts/groups/ABC123.context
echo "30" > /var/lib/joi/prompts/groups/ABC123.compact_window
echo "This is a work group. Keep responses professional." > /var/lib/joi/prompts/groups/ABC123.txt
```

## Endpoints

### Health Check

```bash
curl http://localhost:8443/health
```

### Inbound Message (from mesh)

```bash
curl -X POST http://localhost:8443/api/v1/message/inbound \
  -H "Content-Type: application/json" \
  -d '{
    "transport": "signal",
    "message_id": "test-123",
    "sender": {"id": "owner", "transport_id": "+<REDACTED>"},
    "conversation": {"type": "direct", "id": "+<REDACTED>"},
    "content": {"type": "text", "text": "Hello!"},
    "timestamp": 1234567890000
  }'
```

## Mesh Delivery, Offline Behaviour and "I'm Back"

Contracts: `api-contracts.md` (sections 2, 3.5, 3.6). Tables and state keys: `memory-store-schema.md`.

### Delivery states

Every message Joi hands to mesh gets an `outbox` row. Mesh answers 202 `queued` at once and pushes
the rest to `/api/v1/message/status`: `stalled` (not sent after 60 s), `sent`, `delivered`,
`read`, `failed`. Wind, wake-up, alert and "I'm back" messages are recorded (history, Wind state,
alert delivered) only once they reach `sent`; Wind therefore never records a message that did
not go out. The scheduler re-posts `unsent` rows with the same id each tick for 30 minutes (mesh
ignores a duplicate id); a `queued`/`stalled` row with no news for 20 minutes counts as lost.

When mesh stops or restarts, it says which messages it never sent (`shutting_down`), and says `up`
when it is back. Joi then resends what was lost, once: replies, reactions, commands, reminders,
note reminders and alerts. Wind and wake-up messages are dropped. A tamper alert is never resent
as it was: its text says she is stopping right now. Its row is marked failed (also an `unsent`
one the next start finds), and the pending tamper alert goes out in past tense once mesh is back.
A message held less than 15
minutes goes out unchanged; from 15 minutes on it carries a label such as
`[Delayed 3 hours: this was on its way when Joi went offline]`, and reminders
`[Delayed 3 hours: Joi's reminder for 09:30, held up while she was offline]`. Alerts are never
labelled. A message first sent more than 72 hours ago is marked failed instead (checked before the kind, so Wind, wake-up and "I'm back" rows also end as failed, not dropped). Resends are not
stored in the conversation history.

A reminder or note reminder that fires 15 minutes or more after its due time (it waited while
mesh was offline, or while Joi was down) carries the same reminder label, counted from its due
time; reminders due together get the same label. Under 15 minutes there is none. If it is lost
and resent later, the resend still carries one label, counted from the due time.

Mesh keeps its pending state pushes (`sent`, `delivered`, `read`, `failed`) when Joi goes quiet
for a while; they arrive after her next config push, before mesh's `up`, so a message that went
out during the silence is not resent.

### Keep-alive and offline state

A keep-alive thread reads mesh's `/config/status` every 38 s (not a divisor of mesh's 60 s check,
and not tied to the scheduler, which an LLM generation can block for minutes). It force-pushes
the config when mesh lost its key, and writes `joi_last_alive_at`.

Joi counts mesh as offline when it announces `shutting_down` (reason `stop`, `signal_unlinked`,
`clock_skew` or `signal_cli_failed`) or after 2 missed keep-alives (about 76 s). Online again
on mesh's `up`, or on a keep-alive success after an "unreachable" outage (also after a stop whose
`up` was lost, once 4 keep-alives in a row saw mesh in sync). The state is stored, so it survives a
Joi restart.

While mesh is offline:
- Wind and wake-ups skip (`mesh_offline` in the Wind decision log); nothing is generated or sent.
- Reminders, note reminders and alerts wait and go out once mesh is back.
- Internal work (such as Wind's topic mining) keeps running.
- Unsent rows are not re-posted.

A `signal_unlinked` or `clock_skew` stop is logged by Joi as an ERROR and needs a person on the mesh
VM (see `execution/mesh/proxy/README.md`). If only mesh's clock is off by more than Joi's HMAC
timestamp tolerance (5 minutes by default), Joi rejects mesh's `clock_skew` push and shows mesh as
`unreachable` instead; the mesh journal has the reason.

### Why she was down

At each start Joi classifies the gap since `joi_last_alive_at`: updated (code commit changed),
tamper stop, machine rebooted (boot time after the last-alive time), clean restart (her shutdown
wrote `joi_clean_stop_at`), or crash/power cut (none of those). The clean-stop mark is the first
thing her shutdown writes, and uvicorn gives a request still in flight (an LLM reply) at most 45 s.
A request thread may outlive that, but the mark is already written, so a restart under load still
counts as clean (systemd's stop timeout is 90 s). A gap longer than 76 s between two
keep-alive writes without a restart (a frozen or suspended VM) counts as a crash. The result is
kept in `pending_back_online` until the owner has been told.

### "I'm back" and "I was offline"

- The owner gets one message on every Joi start, in Joi's own words, once mesh is ready (after
  its `up`, after the held messages). It replaces the old code-update alert. The tamper alert is
  separate and unchanged.
- It is short after a clean restart under 15 minutes without an update, and curious after
  anything else (15 minutes or more, an update, a reboot, a crash, a tamper stop, or a Signal
  outage). The text is generated with that conversation's normal context plus short fact lines
  ("you were updated", "you were switched off for a while", "the computer you live on was
  restarted", "you were switched off unexpectedly", "your Signal app was down; you couldn't send
  or receive") and the span. No git or repo text goes into the prompt.
- Everyone in the `missed` list of mesh's `up` (their messages were dropped while signal-cli was
  stopped) gets a short "I was offline". Nobody else hears anything. It ignores quiet hours and
  snooze and is stored in that conversation's history as her message only once sent; a dropped
  one is not resent. It is skipped when that conversation already went on after mesh came back
  (someone wrote, or she answered), checked before it is generated and again before it is sent.
  Fallbacks when generation fails: "I'm back." and "I was offline for a while and couldn't read
  messages. I'm back now."
- The same goes for messages mesh's forwarder gave up on (Joi down or not answering for a few
  minutes, for example during `systemctl restart joi-api` while she writes a reply): mesh reports
  them with lifecycle `missed` on its next successful contact with her (or inside its next `up`).
  Each report is handled once (the last 16 `report_id`s are stored). The notice gets one fact
  line, "you couldn't read some messages for a few minutes", and still no reasons. The owner is
  covered by her message for the current start (still to come, under way, or handed in the last 5
  minutes); otherwise she gets a curious message with that fact line, under the normal outbound
  rate limit (only the start's message skips it), with its own fallback: "I couldn't read some
  messages for a few minutes. I'm here now."
- Only messages she would have answered count: every message from an allowed DM sender; in a group
  only one from a participant who mentioned her or wrote `@Name` (mesh applies her own rule).

### Tunable instructions: `_back_online.txt`

The instructions for the three messages live in `/var/lib/joi/prompts/_back_online.txt` (the
prompts directory root, `JOI_PROMPTS_DIR`). The file is optional; a missing file, section or
empty section keeps the built-in default. A line `[owner_short]`, `[owner_curious]` or
`[others_offline]` starts a section, lines starting with `#` are comments, unknown sections are
ignored (with a warning):

```
# Joi's "I'm back" instructions
[owner_short]
You were just switched on again. Say a short hello that you're back.

[owner_curious]
You were away for a while and are back now. You might want to ask why, or what changed.

[others_offline]
You were offline for a while and could not read or answer messages. Tell them briefly that you were offline and are back.
```

The values shown are the built-in defaults. The file is fingerprinted like the other prompt files:
creating or editing it while Joi runs trips the tamper stop (exit code 78, no automatic restart),
and the change counts after the restart. Edit it with Joi stopped, or expect that stop.

### Exit code 78

Joi's own exit 78 (tamper stop, or a database error where a half-written record must not go
unnoticed) is unchanged: the unit does not restart her, a person starts her. Every database error
of either driver (stdlib sqlite3 or sqlcipher3) takes this path: the outbox writes, the resend
pass, the sent actions, the back-online messages, the keep-alive's own state and Wind's impulse
check use one policy (`handle_db_error` in `memory/store.py`). The one exception: once a clean
stop has begun, a thread that meets the closed store logs it and gives up, without an exit 78.
Mesh uses 78 too, for different reasons (Signal unlinked, wrong clock); see the mesh README.

A lock means "wait", not "damage". Every connection waits up to 15 s for another writer's lock;
no write transaction is held across an LLM call, an HTTP post or a sleep, and purges delete in
batches of 500 rows. A step that still meets "database is locked" is skipped with a warning and
retried by the next tick or message (the outbox, alerts, Wind, the keep-alive). Where a skip
would lose data (the user's message and Joi's reply, an outbox row about to be posted, a sent
record whose claim is taken, the records of a reminder already sent (history, fired mark, next due time), consolidation, the resend pass and the
"I'm back" messages) Joi waits the lock out instead. Locks failing without a break for 10
minutes stop Joi (exit 78), as does every other database error, at once (after a reminder
is handed over too: damage there stops Joi, never a second send).

### Deploying this

Joi first, then mesh: see "Deploying a Code Update" in `sysprep/maintenance.md`.

## Architecture

```
mesh (Signal) ──► POST /api/v1/message/inbound ──► Joi API
                                                      │
                                                      ▼
                                                   Ollama
                                                      │
                                                      ▼
mesh (Signal) ◄── POST /api/v1/message/outbound ◄── Joi API
```

## Admin Tools

### joi-admin

Memory and key management utility. **Safe by default** - no flags = no action.

```bash
sudo joi-admin purge [FLAGS]
```

#### Data Flags

| Flag | Deletes |
|------|---------|
| `--contexts` | Messages and context summaries |
| `--facts` | Learned user facts |
| `--knowledge` | RAG knowledge chunks |
| `--all-data` | All of the above |

#### Scope Flags

| Flag | Effect |
|------|--------|
| `--conversation ID` | Limit to specific conversation (phone/group ID) |
| *(none)* | Affects ALL conversations |

#### Key Flags

| Flag | Effect |
|------|--------|
| `--hmac-key` | Regenerate HMAC signing key |
| `--nebula-keys` | Remove Nebula host keys (requires re-enrollment) |
| `--all-keys` | Both HMAC and Nebula keys |

#### Nuclear Options

| Flag | Effect |
|------|--------|
| `--everything` | `--all-data` + `--all-keys` |
| `--nebula-ca` | Also remove Nebula CA cert (true factory reset) |

#### Common Use Cases

```bash
# Clear conversation history (//reload equivalent)
sudo joi-admin purge --contexts --conversation +1234567890

# Clear history + facts (//restart equivalent)
sudo joi-admin purge --contexts --facts --conversation +1234567890

# Full conversation reset (//reset equivalent)
sudo joi-admin purge --all-data --conversation +1234567890

# Customer handoff (wipe everything)
sudo joi-admin purge --all-data --all-keys

# True factory reset
sudo joi-admin purge --everything --nebula-ca
```

## RAG Knowledge

Knowledge is scoped per-user/group by default. Each conversation can only access its own knowledge.

### Ingesting Knowledge

**Scope is required** - knowledge without scope is inaccessible.

```bash
# Ingest for a specific user
./scripts/ingest-knowledge.py notes.txt --scope +1234567890

# Ingest for a group
./scripts/ingest-knowledge.py docs/ --scope "GroupID123"
```

### Auto-Ingestion (Watched Directory)

Drop files into scope directories for automatic ingestion:

```
/var/lib/joi/ingestion/
├── input/
│   ├── +1234567890/     # files here → scope "+1234567890"
│   └── GroupABC123/     # files here → scope "GroupABC123"
└── done/                # processed files tracked here
```

The scheduler checks every tick (60s default). Supported: `.txt`, `.md` files.

**Directory setup** (setgid allows admin users to drop files):

```bash
sudo mkdir -p /var/lib/joi/ingestion/input /var/lib/joi/ingestion/done
sudo chown -R joi:joi /var/lib/joi/ingestion
sudo chmod 2775 /var/lib/joi/ingestion/input
sudo usermod -aG joi <your-admin-user>
```

| Variable | Default | Description |
|----------|---------|-------------|
| `JOI_INGESTION_DIR` | /var/lib/joi/ingestion | Base ingestion directory |
| `JOI_INGESTION_KEEP_FILES` | 0 | 0=touch marker + delete original, 1=move to done/ |
| `JOI_INGESTION_CHUNK_SIZE` | 500 | Chunk size in characters |
| `JOI_INGESTION_OVERLAP` | 50 | Overlap between chunks |

### Sharing Knowledge Between Users/Groups

Create a `.knowledge` file to grant access to other scopes:

```bash
# Give user +5678 access to +1234's knowledge
echo "+1234567890" > /var/lib/joi/prompts/users/+5678901234.knowledge

# Give a group access to multiple user's knowledge
cat > /var/lib/joi/prompts/groups/ABC123.knowledge << 'EOF'
+1234567890
+5678901234
EOF
```

Each user/group always has access to their own scope. The `.knowledge` file adds additional scopes.

### Managing Knowledge

**List all knowledge with scopes:**

```bash
./scripts/ingest-knowledge.py --list
# Output:
# Scope                                    Source                         Chunks
# --------------------------------------------------------------------------------
# +1234567890                              notes.txt                           3
# GroupABC123                              docs/guide.md                       5
# (no scope)                               orphaned.txt                        1
```

**Move knowledge between scopes (rescope):**

```bash
# Fix orphaned knowledge (empty scope → user)
./scripts/ingest-knowledge.py --rescope "" "+1234567890"

# Move knowledge to different scope
./scripts/ingest-knowledge.py --rescope "OldGroupID" "NewGroupID"
```

**Delete knowledge source:**

```bash
./scripts/ingest-knowledge.py --delete "notes.txt"
```
