# Joi Architecture v3

> **Status:** Living design document. Updated as decisions are made.
> **Branch:** `v3` (stable line: tag `v2.0` on `main`)
> **Builds on:** `Joi-architecture-v2.0.md` — v3 describes *changes* to v2.0;
> anything not mentioned here stays as v2.0 describes it.
> **Started:** 2026-10-04

## Why v3

v2.0 works: Joi runs, remembers, and messages proactively. But the behaviour
engine has hit its limits, as recorded in the planning and idea documents:

- **Proactive feels like a topic lottery, not rhythm.** No real morning or
  evening, shallow time sense, no dialogue sense, no "during" for activities
  (`wind-architecture-v2.md`, "Why a v2").
- **Mood and context barely reach replies.** Joi and user mood live in Wind
  state but rarely shape a reactive reply.
- **Memory has no behaviour around it.** Joi cannot cleanly accept a
  correction, forget on request, say "I'm not sure", or follow standing rules
  like "keep it short" or "don't bring this up again"
  (`ideas/memory-improvement-ideas.md`).
- **Changes can't be measured.** There is no evaluation harness; behaviour
  changes are judged by feel.
- **Memory is one undifferentiated pile.** Facts, episodes, rules, notes and
  Wind feedback are not distinct kinds of memory, and records carry little
  metadata or provenance.

v3 makes Joi more human-like by rewriting the behaviour engine around those
limits.

## Principles

1. **Rewrite in place, never from scratch.** v3 evolves the v2.0 codebase.
   Every change starts from existing code and states what changes. No parallel
   systems, no new core written beside the old one.
2. **Contracts first.** A few stable seams are designed and built before new
   features, so later features plug in instead of forcing rewrites. Adding
   richer metadata, a new retrieval signal or a new intent must not ripple
   through the codebase.
3. **Only design seams for known needs.** Seams are shaped around what the
   planning and idea documents already ask for — not around speculation.
4. **Behaviour before capabilities.** New capabilities (search, System
   Channel, openhab, Zabbix, imagegen, TTS) wait until after v3.
5. **v2.0 invariants hold.** Everything in "Architectural Invariants" of
   `Joi-architecture-v2.0.md` carries over unchanged.
6. **Wind v2 principles become Joi-wide.** "Derive, don't tune" and "signal
   pressure routes to intensity, not rate" (`wind-architecture-v2.md`) apply to
   the whole behaviour engine, not just proactive messaging.
7. **Runs on small hardware.** v3 must still run reasonably on a GTX 1650
   with 4 GB VRAM. Larger hardware may give Joi more room (more context, more
   facts per reply); it is never required. Memory work uses that room with
   restraint.
8. **Dynamic, not switches.** v3 works out at runtime what v2.0 leaves to
   manual settings: context sizes, prompt budgets, caps. Only a few settings
   remain, and changing one never forces adjusting others: dependent values
   (for example how many waiting topics dedupe looks at, or how topic pressure
   is scaled when the mining cap changes) derive from the few that remain.
   Swapping models is allowed, also over Thunderbolt, when there is a reason.
   One idea: a VRAM planner (see "Planned: VRAM planner").
9. **Time is stored absolute and read relative.** Two rules, together:
   - *Store absolute.* Everything Joi stores holds absolute times. An LLM
     that writes memory gets the current date and each message's time, and
     writes dates, never "today" or "tomorrow". Expiry counts from when
     something was said, not from when it was extracted.
   - *Read relative, computed fresh.* Code, not the LLM, turns stored times
     into words relative to now ("this morning", "yesterday evening", "on
     Thursday", "three weeks ago"), by calendar day in the conversation's
     time zone, every time a prompt is built. Nothing relative is stored, so
     nothing has to age.

   Time awareness is always on; v2.0's per-conversation switch goes away.

## Scope

### In v3

| Area | Source | Order |
|------|--------|-------|
| Stable seams (contracts) | this document | **First** |
| Behavioural memory: correction and forgetting, anti-confabulation, procedural rules, Wind governance | `ideas/memory-improvement-ideas.md` | **First feature** |
| Reply-path behaviour: sitrep, match/counter/mimic, mood drift on replies | `wind-architecture-v2.md` | Later |
| Proactive rhythm: intent dispatcher, morning/evening, dialogue follow-up, topic carry, spark | `wind-architecture-v2.md` | Later |
| Evaluation harness for memory and behaviour | `ideas/memory-improvement-ideas.md` | Later |
| Deep memory rework: episodes about the user's life, richer metadata, broader provenance, multi-signal retrieval (seam 1 already provides the fields) | `ideas/memory-improvement-ideas.md`, `ideas/memory-scaling-ideas.md` | Later |

The order of the "Later" rows is not decided yet.

Planned after these: **end-of-day reflection (self-improvement)** — see its
section below.

Scope limits in `wind-architecture-v2.md` ("Out of scope": no prompt-engine
rewrite, no rework of Wind v1 phases 4a–5) are **lifted** where v3 needs it.
That doc stays the detailed design for proactive behaviour.

### Fixed before beta

All v2.0 known gaps (`Joi-architecture-v2.0.md`, "Known Gaps") must be fixed
before v3 reaches beta:

1. Config-sync cadence vs. mesh staleness watchdog (idle Joi lets mesh clear
   the HMAC key). **Fixed in v2, 2026-12:** Joi's keep-alive every 38 s
   re-pushes config when mesh has lost its key.
2. Unlinked Signal device not detected at runtime. **Fixed in v2, 2026-12:**
   mesh detects the unlink and stops for good (exit 78).
3. Failed proactive sends are silent (no retry, no awareness, no visibility).
   **Fixed in v2, 2026-12:** delivery states, an outbox and per-kind resend
   rules; Wind records only once a message is sent.
4. Failed HMAC rotations retry daily instead of hourly
5. The scheduler freezes while a Wind or reminder message generates (no
   tamper checks, other reminders or mesh contact meanwhile)

### Priority: memory that ages

Reported from daily use on 2026-11-20. This is the priority for memory work.
It covers how memories age, how Joi handles them over time, and what gets
into a reply at all (pinning and recall).

What Joi gets wrong:

- **Facts that stopped being true stay current.** When something changes,
  the facts it makes untrue stay in memory as if nothing happened. Example:
  someone says they sold their car; two conversations later Joi asks how the
  car is running. Even a direct correction may not retire the old fact.
  Age is not the test: an old fact can still be true and important (an
  allergy) and must come back when it matters.
- **Joi doesn't follow the conversation.** Two exchanges after being told
  something, Joi asks about it again.
- **Events don't move through time.** "I have the tire exchange tomorrow"
  must become "it happened" once the day passes. Then Joi may ask "how did
  the tire exchange go?", never "when are you doing the tires?". Later it
  fades.
- **Too much gets into a reply.** Mentioning a subject ("work") must not
  pull every fact about it into the reply, and pinned facts must not all go
  into every reply. In v2.0 pinned facts are always injected, facts pin
  themselves (by category, or by a key such as `job` or `profession`), and
  the meaning search always returns its 20 nearest facts with no minimum
  similarity. The document search has no minimum either: its
  `JOI_RAG_MIN_SIMILARITY` and `JOI_RAG_MIN_BM25` settings are accepted but
  unused.

**Found in v2.0 (2026-11-20): stale facts are a design gap.** v2.0 changes a
stored fact only when a new fact has the same category and key (it is
overwritten) or when a fact saved with an expiry time expires. Nothing
retires a fact because a newer fact makes it untrue. Seam 1 already has the
mechanism (`superseded_by`, `valid_until`, history kept), and seam 2 recalls
only current items by default, marking past ones as past. What is missing is
deciding which old facts a new fact makes untrue: a direct correction ("I
don't do that anymore") and a change with consequences (the car is sold, so
facts about driving it end too).

The move to new hardware did not cause this but made it more visible: the
larger facts budget lets more facts into each reply, so stale ones show up
more often.

Not known yet for the other two symptoms (asking again, events not moving
through time): whether they are v2.0 bugs or design gaps. The next step is
to check v2.0 against production logs. A bug gets fixed on `main`; a design
gap gets designed here.

**Found in v2.0 (2026-11-22): relative time words were frozen into memory.**
The fact extractor got no date and no message times, and its own example
stored "appointment tomorrow". Summaries reached prompts with raw epoch
timestamps the LLM cannot read. So "tomorrow" stayed "tomorrow", and a Wind
message called a same-morning conversation "yesterday". This explains at
least part of "events don't move through time". A v2.0 fix on `main`
(`13562ac`) gives the writers dates and shows readable summary times; v3
makes it a rule (principle 9).

**Direction (2026-11-20): memory in tiers, like human memory.** Replaces v2.0
pinning and extends the core / non-core split already planned in
`ideas/memory-improvement-ideas.md` (#11, "Important Facts Budget"):

| Tier | Holds |
|------|-------|
| Core facts | A few defining facts: names, birthplace, sexual orientation |
| Extended context facts | Facts that matter for about 3–4 days around now and help the conversation's context: what will happen (plans for the weekend, the tire exchange tomorrow) or just happened |
| Facts | Everything else Joi knows (long-term memory) |

Beside the tiers, the **buffer** holds a day's worth of possible facts. It
is filled late, as messages leave the context (until then the context still
holds them). The end-of-day tasks (per conversation, at 03:00 local) process
the buffer.

**Weight in recall (2026-11-21).** Core facts always go into the context.
The rest carry an **age value**, higher meaning more important: buffer facts
highest, then extended context facts, then facts. Extended context facts
therefore resurface sooner than facts.

**Direction for stale facts (2026-11-21).**

- **Facts form a mesh, not a table.** Each fact links to the things it is
  about (a company, a person, a place), so Joi knows which facts belong
  together.
- **A fact that stops being true becomes past.** It gets an end date
  (`valid_until`, seam 1) and is kept. Recall leaves past facts out unless
  the purpose asks for history (seam 2). Like Wind's topic undertaker: buried,
  not deleted, and dug up in special cases.
- **Endings cascade through the mesh.** When a new fact ends an old one ("the
  company shut down" ends "I work at the company"), the end-of-day tasks go
  through the facts linked to it and decide for each whether it ends too.
  This is a judgment, not a rule: "I worked with John" ends, "John is my
  friend" stays. It is LLM work, done off the reply path.
- **Until the end-of-day run,** the new fact sits in the buffer with the
  highest age value. That is enough to outweigh the old fact in replies; no
  extra check when a fact is written.

Graphiti, listed as an optional experiment in
`ideas/memory-improvement-ideas.md`, uses the same model: facts as links
between things, each valid for a time, ended by newer facts.

Names settled 2026-11-21. The mapping from v2.0 pinning is still open; v3
does not need a simple path from v2.0.

### Not in v3

- New capabilities (see Principle 4)
- Coordinating proactive (Wind) rhythm across the members of a group chat;
  Wind stays per conversation

## Approach: Contracts First

Four seams are designed first. Each is one interface the rest of the system
depends on; what sits behind it can change without touching callers.

1. **Memory record.** One record shape for every kind of memory, with
   extensible metadata (type, source, scope, speaker, confidence, provenance,
   validity). Correction and forgetting are operations on validity
   (superseded, expired), not special cases.
2. **Recall.** One retrieval interface that returns typed items with
   provenance. Ranking is internal, so retrieval can evolve (FTS → hybrid →
   multi-signal) without callers changing.
3. **Turn pipeline.** One sequence for replies and Wind alike: perceive →
   assemble → decide → render → validate → send → log. Each stage has fixed
   inputs and outputs. Generalises the Wind v2 intent dispatcher to replies.
4. **Decision log.** One structured, privacy-safe record of what was used,
   what was decided and why. Feeds the evaluation harness and Wind governance
   ("why sent / why not sent"). The same emission point also feeds `joi_log`,
   Joi's own episode memory.

These seams reshape `execution/joi/memory/store.py` and the reply flow in
`execution/joi/api/server.py` in place, into a few clear modules.

### Seam 1: Memory Record — envelope plus per-kind detail

**v2.0 today.** Each kind of memory has its own table (`user_facts`,
`context_summaries`, `knowledge_chunks`, `notes`), each with its own FTS
table, vector table and triggers. Metadata differs per table. A correction
overwrites a fact in place (`UNIQUE(conversation_id, category, key)`), so
history is lost. Summaries record only a time span, not the messages they
came from.

**v3.** One `memory_items` table holds the **envelope** every memory shares;
small **detail tables** hold what is specific to a kind.

Envelope (common to all kinds):

| Field | Purpose |
|-------|---------|
| kind | fact, summary, knowledge, note, episode; later rule |
| scope | conversation the memory belongs to (or global) |
| speaker | who it came from (first-class for group chats) |
| source | stated, inferred, admin, ingested |
| confidence | how sure Joi is |
| provenance | source message IDs or document reference |
| valid_from / valid_until | when the memory is (or was) true |
| superseded_by | the record that replaced this one |
| text | searchable content (one FTS index, one vector index) |
| metadata_json | fields that are not first-class columns yet |
| created_at / updated_at | timestamps |

Detail tables keep kind-specific columns, keyed to the envelope: a fact's
category and key, a note's reminder time, a knowledge chunk's document and
position.

**What this buys:**
- Richer metadata later is one envelope column, or a `metadata_json` key
  until it earns a column. No change ripples through every kind.
- **Correction** writes a new record and sets `superseded_by` on the old one.
  **Forgetting** sets `valid_until`. History survives; no special cases.
- New kinds (episodes, procedural rules) are a detail table plus a `kind`
  value; recall finds them without extra work.
- Group-chat hardening is a query condition: scope and speaker are on every
  record.
- One FTS index and one vector index instead of four of each.

**Stays as is:** `messages` (conversation history and the provenance target),
Wind state tables, reminders, tasks, conversation settings. They are history
or operational state, not memory.

**Cost:** the largest single change in v3 — migrating the four tables into
envelope plus detail and reworking every read/write path in
`memory/store.py`, in place.

### Seam 2: Recall — items, not text

**v2.0 today.** Each kind of memory has its own `*_as_context()` function
that both searches and formats finished prompt text, each with its own token
budget (facts 400, summaries 1500, knowledge 1500). `_build_enriched_prompt`
in `api/server.py` concatenates those strings. Pinned facts, recently expired
facts, notes and knowledge scopes are separate special cases; Wind calls the
summary functions directly. Retrieval and formatting are coupled once per
kind. The generic search core in `memory/hybrid.py` (eligible rows → vector +
FTS → RRF fusion) is reused.

**v3.** One recall call — roughly `recall(scope, query, purpose)` — returns a
list of **items**, never text. Formatting moves to the turn pipeline's
*assemble* stage (seam 3).

Each item is a memory envelope (seam 1) plus **why it matched**: which
retriever found it (words, meaning, or both) and its score.

| Contract rule | Meaning |
|---------------|---------|
| Items, not text | Recall never formats prompts; callers decide presentation |
| Purpose, not knobs | The caller states why it recalls (reply, Wind render, consolidation, debug). A purpose profile sets kinds, budgets, time windows and must-include items — "derive, don't tune" applied to memory |
| Scope enforced inside | DM vs group, speaker attribution and knowledge scopes are applied in recall only, never by callers |
| Current by default | Superseded and expired items are excluded unless the purpose asks for history; when included they are marked as past |
| Visible degradation | If a retriever fails (e.g. embeddings unavailable), the result carries an explicit degraded flag and reason, logged via seam 4 — no silent fallback |

v2.0 special cases become profile rules: pinned facts are "always include
core facts"; the "past events" block is "include items whose validity ended
in the last 7 days, marked as past".

**What this buys:**
- New metadata or new kinds reach every caller without changing any caller.
- "Why it matched" separates direct answers from loosely related background.
- Source on every item (stated vs inferred) is the basis for
  anti-confabulation: "you told me" vs "I think".
- Ranking can improve later (multi-signal, cross-kind) behind the same call.

**First version reproduces v2.0 behaviour:** same per-kind budgets, same RRF
fusion. Behaviour changes come later, as deliberate decisions.

### Seam 3: Turn Pipeline — one pipeline for every message

**v2.0 today.** Four separate paths produce messages, each with its own copy
of "gather context → build prompt → generate → check → send":
`receive_message` (≈720 lines, an ordered `if` chain whose order is only
documented in comments), `_generate_proactive_message` (Wind, its own prompt
assembly and a duplicated time injection), `_generate_reaction_response` and
`_generate_reminder_message`. The reply prompt is extended in five separate
ad-hoc places (reminder ack, shh awareness, morning-already-greeted, reminder
list, agenda).

**v3.** Every message Joi might send is a **Turn**, whatever triggered it:
an inbound message, a reaction, a Wind tick or a reminder firing. A Turn
passes through fixed stages; each stage adds its part:

| Stage | Adds to the Turn | Replaces in v2.0 |
|-------|------------------|------------------|
| perceive | mood, detected commands, corrections, facts | the ordered `if` chain of handlers |
| assemble | recalled items (seam 2), sitrep, notices | `_build_enriched_prompt` and the five ad-hoc prompt appends |
| decide | reply, fixed command answer, stay silent, or Wind intent | scattered early returns |
| render | the message text (LLM) | four separate generators |
| validate | length, leak check, formatting, translation | per-path copies |
| send + commit | send, then store and apply state changes | spread through each path |
| log | decision record (seam 4) | ad-hoc log lines |

Only **perceive** and **decide** differ by trigger; the rest is shared, so
replies and Wind use the same context, sitrep and checks. Handlers (snooze,
reminders, notes, tasks) become an explicit ordered list. The fast, no-LLM
ingress before the queue (dedupe, store, addressing) stays fast.

| Contract rule | Meaning |
|---------------|---------|
| Per conversation | A Turn carries its `conversation_id` (and, for a reply, the person it answers) end to end; every stage sees only that conversation's state |
| Queue decides when, pipeline decides how | Turns run through the message queue: one worker, three lines — time-critical (reminders), owner, normal — FIFO within a line. v2.0 has only the owner and normal lines. Priority is a Turn property, so lines can change later without ripple |
| Behaviour preserved first | First version keeps today's per-message LLM calls (mood, fact detection, reply). Folding them into fewer calls is a later, deliberate change |

#### Multiple Turns, restarts and reminders

Designed for load — many clients, long document searches, replies that take
minutes — not for one user in a simple dialogue. No rule here depends on
predicting how long another Turn's generation will take.

**One Turn produces at most one message.** Several Turns can exist for a
conversation at once. Each has an id and an optional `related_to` link. The
assemble stage gets a "conversation right now" view: open dialogue and topic,
Joi's last messages, and pending Turns for the conversation.

**Perception per message, at arrival.** Each inbound message is perceived
once, when it arrives — mood, facts, commands — and the results are stored
immediately with that message. Replies only read them, so restarting a reply
never repeats perception or duplicates side effects. Something the user asked
for ("remind me at 5") takes effect even if Joi's reply later fails. This
changes v2.0, which holds some writes until the reply is sent.

**One open reply per person.** A reply Turn belongs to a (conversation,
person) pair and answers everything that person said to Joi since Joi last
answered them. In a DM the person is the conversation. In a group, each person
who addressed Joi gets their own reply Turn.

**Late binding.** A reply builds its context when the worker starts it, from
the conversation as it is at that moment — including anything Joi sent in the
meantime (e.g. a reminder).

**Restart on every new message from that person — no cap:**

| Reply state when the person's new message arrives | What happens |
|---------------------------------------------------|--------------|
| Waiting in the queue | The message joins it |
| Generating | Generation is aborted (streamed request, connection closed) and the reply is rebuilt with the updated context |
| Generated, not yet handed to mesh | Dropped and rebuilt |
| Already handed to mesh | It goes out; the new message starts a new reply that sees it |

The drop check and the hand-off to mesh share one lock: always one or the
other, never half. A restarted reply goes **behind** other people's waiting
replies in its line — nobody jumps the queue by typing a lot. Floods are
bounded by mesh's inbound limits (20/min, 120/h per sender); context growth is
handled by compaction. v2.0's LLM client does not stream, so aborting requires
streaming reply generation (Ollama stopping on client disconnect to be
verified on the pinned version).

**Typing, per person.** Typing is tracked per (conversation, person). Mesh
forwards both STARTED and STOPPED; v2.0 forwards only STARTED, and Joi
receives the sender but keys typing by conversation only.
- While the person is typing, their reply does not start; the worker serves
  other Turns.
- The person starts typing while their reply generates: generation is aborted.
- Typing stopped without a message: the reply restarts with the same context.
- Typing indicators can be disabled in Signal, so a new message always aborts
  too; typing only makes it earlier.

**Groups.** Only the person a reply belongs to can hold, abort or restart it.
Other members' typing and messages never do; they are context for the next
build. Like a group of people talking: when two write at once, whoever's reply
goes out first is "now" and the other answers from slightly behind. Group
typing behaviour is a separate policy point, deliberately simple in this first
version and tuned separately later.

**Reminders** run on the **time-critical line**, above the owner line:
- A firing reminder goes out ahead of waiting replies; those replies include
  it when they start (late binding).
- It renders with a small, bounded context (open topic, last few messages,
  whether a reply is being prepared), so it bridges into the conversation
  rather than interrupting it.
- The worker cannot interrupt a generation already running. If the reminder
  cannot be rendered by its deadline, it is sent as **plain text without the
  LLM, on time**. Deadline tolerance: to be decided.
- A reminder is never merged into another message, never late because of
  another Turn's cost, never lost.

*Rejected:* merging a reminder into a queued reply. Under load it ties the
reminder's delivery to that reply's generation time and queue position, which
cannot be predicted.

*Open:* note reminders. In v2.0 they are fixed text sent directly, bypassing
the LLM and the queue; whether they become Turns is not decided.

The contract — Turn ids, `related_to`, the person key, late binding, abort and
restart hooks, the time-critical line, per-message perception — is part of
the seam from day one. Behaviour built on it ships with the reply-path work.

### Seam 4: Decision Log — Joi's main log

**v2.0 today.** `wind_decision_log` gets a row on every Wind tick (about 1,440
rows a day per conversation, 30-day retention) and stores the draft text in
shadow mode, yet nothing in Joi reads it (`get_decision_stats` is never
called). Replies have no queryable record, only journal lines. Brain debug
(`JOI_BRAIN_DEBUG`) writes full prompts to separate opt-in YAML files.

**v3.** One `turn_log` table is Joi's **main log**: one row per Turn, for
every trigger. Wind decisions live here too — a Wind tick is a Turn that ends
at the decide stage — so `wind_decision_log` is replaced, not kept beside it.

**Purpose:**
1. **Debugging** — what each Turn perceived, recalled and decided, why, and
   what failed.
2. **Measuring** — the evaluation harness compares behaviour before and after
   a change from these records.
3. **Answering "why"** — "why did you message me?", "why so quiet?". Joi
   answers from the record instead of inventing a reason.

| Contract rule | Meaning |
|---------------|---------|
| Behaviour never depends on `turn_log` | Anything Joi needs about its own past to *behave* (failed attempts, pending Turns) lives in state or in always-on episodes (see `joi_log` below). Reading `turn_log` to *explain* itself is allowed. Debug mode and retention therefore never change behaviour |
| References, not context | Rows hold ids (messages, memory items), reason codes, outcomes, timings, model. The full context is never logged |
| Two levels of detail | **Always:** a compact core, identical in every mode. **Privacy off + debug on:** extra human-readable detail — gate values, impulse factors, detected mood and commands, the sitrep, prompt section sizes, possibly the sent text |
| Full prompts stay out | Complete prompts remain brain debug's job, in its separate opt-in files |
| Quiet Wind ticks | A skipped Wind tick is written only when the outcome changes; anything sent is always logged |

*Open:* debug detail can contain content (e.g. a fact quoted in the sitrep), so
"forget" does not reach it unless debug detail has a short retention.
Retention for both levels is to be decided.

#### One emission point, two logs

Each pipeline stage emits one event; two writers consume it, so the two logs
can never drift apart:

| Log | For | Content | Depends on mode |
|-----|-----|---------|-----------------|
| `turn_log` | People: debugging, measuring, answering "why" | Mechanics: ids, reason codes, outcomes, timings | Yes — detail grows with privacy off + debug on |
| `joi_log` | Joi: something to build on | Meaning: moments worth remembering, in words an LLM can use | No — identical in every mode |

`joi_log` records only real moments, not every tick — for example: "asked
about the trip; he deflected", "he corrected me: the meeting is Tuesday",
"the reminder went out as plain text, I was too busy to phrase it", "couldn't
answer his question about X".

**Stored as memory, not as a table.** `joi_log` entries are memory items of
kind **episode** (seam 1) — Joi's memory of its own experiences. They are
scoped per conversation, carry provenance (the messages and Turns they came
from) so "forget" reaches episodes derived from forgotten items, and can be
recalled like any memory. This is the start of the episodic memory in
`ideas/memory-improvement-ideas.md`, beginning with Joi's own side.

**One implementation, not two.** v2.0 already records two kinds of episode,
stored as summaries with special types: `wind_outcome` (what a followed-up
Wind topic resolved, plus the user's view) and `pause_marker` (a long-silence
gap). Both reach reply context through summary search, and Wind's topic dedup
reads `wind_outcome`. In v3 both become episodes written through `joi_log`.

**Off by default.** The broad `joi_log` stream feeds the planned
self-improvement, so it stays **off until that feature is built** — no data is
collected for a consumer that does not exist yet. `wind_outcome` and
`pause_marker` episodes stay **always on**, because v2.0 behaviour already
uses them.

**Rule:** behaviour may depend only on always-on episodes. The optional
stream feeds self-improvement only, until a deliberate decision makes a kind
always-on.

### Planned: End-of-Day Reflection (self-improvement)

Not in the first v3 phases; recorded so the seams leave room for it. Origin:
`wind-architecture-v1.md`, "Self-Improvement (Autonomous)" (2026-03-13).

- Runs in the existing end-of-day slot (per conversation, 03:00 local, after
  the user has been quiet), out of pipeline, so it may spend LLM calls
  generously.
- Reads `joi_log` episodes and the day's messages — never `turn_log`, which is
  for people and changes with the debug switch.
- Writes its conclusions as ordinary, auditable memory: procedural rules
  ("keep answers short", "don't bring up X"), fact confidence, topic
  preferences — each with provenance to the episodes and messages behind it,
  correctable and supersedable like any memory.
- Safety: anything that changes Joi's behaviour automatically is a target for
  manipulation (e.g. a group member steering Joi into a "rule"). Learned rules
  are per conversation, marked inferred with a confidence, and some kinds may
  require confirmation.

### Planned: VRAM planner

Recorded 2026-11-20; not designed yet. Serves principle 8.

- **Runs once**, at install and after a hardware change, not at every service
  start. It rewrites the Modelfiles, so the models are rebuilt.
- **Looks at** the GPU and its VRAM; whether the GPU is internal or external
  (e.g. a Thunderbolt eGPU), which decides whether to plan for model swaps;
  and the models in use, read from the Modelfiles.
- **Internal or external** is autodetected, then the planner asks whether
  that is right. A command-line option skips detection and sets it.
- **Backs up** every Modelfile before changing it.
- **Decides** the context size per Modelfile, the default model and default
  context size (`JOI_OLLAMA_MODEL`, `JOI_OLLAMA_NUM_CTX`), and how memory is
  split (prompt budgets).
- **Starts from** the two configurations Joi has run on
  (`execution/joi/README.md`, "Context Size and GPU Memory"): a GTX 1650 4 GB
  internal and an RTX 3080 12 GB over Thunderbolt.
- `joi-setup` already reads model details from Ollama (`/api/tags`,
  `/api/show`), so it is a natural home.

### Joi's alert service (sensing outside changes)

Recorded 2026-11-22. Broadens "Memory Tampering Awareness" in
`wind-architecture-v1.md` (2026-03-13), where Joi gets a "sixth sense" when
someone edits her memory outside her own operations.

Something happened to Joi herself: new code, tampering, her memory edited,
her model rebuilt. She notices and tells whoever it concerns with a message
of her own. How she notices each kind of change:

| Change | How Joi notices | Status |
|--------|-----------------|--------|
| Code update (`git pull`, then restart) | At startup, compare the running commit (read from the checkout's `.git` files) with the last one she recorded. She learns only that she was updated, and when | In v2.0 |
| Config, key or prompt changed | Tamper detection stops the service, as before, and it stays down until restarted by hand. Before stopping, she tells the owner right away in plain text; if that fails, the alert goes out after the restart | In v2.0 |
| Memory edited by admin tools (`joi-admin`, `joi-scramble`) | The tools record that they changed something: kind of change, conversation, count. Joi's own changes (expiry purge, consolidation) do not count | Planned |
| Model rebuilt (Modelfile change, VRAM planner) | The model's digest in Ollama differs from the one she recorded | Planned |

**Reaction.** Each change becomes an alert that Joi delivers herself: a
short message written by the conversation's model in her own voice, plain
text if that fails, several alerts in one message. She opens with her
spider senses tingling ("My spider senses are tingling..."). Alerts are the
highest priority: they ignore quiet hours and Wind snooze and go out right
away. In v3 each
alert is also a `joi_log` episode ("I was updated today", "someone removed
one of my memories"), so she can answer from the record later instead of
guessing.

**No commit messages.** Git commit messages never reach the LLM. They are
text from outside Joi's conversations, and putting them into a prompt would
open a side channel into it. For a code update she knows only that she was
updated, and when.

**Who hears about it.** Code, config, key and model changes go to the owner.
The owner knows all secrets and the delivery is trusted, so the message may
name the changed files; logs record alert kinds only, never the text. Memory
edits go to whoever the memories belong to: every memory is tagged with its
conversation (in v3, its scope). Edits to a group's memories are announced
to the group.

**In v2.0 (2026-11-22, `bf6f43c`):** code updates and tampering. Alerts live
in a `joi_alerts` table; the scheduler delivers them to the owner right
after startup and then first thing every tick, keeping the generated text so
a failed send is retried without generating again. Replies in the owner's direct conversation also know about
a code update for 24 hours.

**Fixed from the original sketch:** it watches every kind of change, not
only deletes; it tells outside changes from Joi's own; and it records that
something changed, never what it said, so a deleted memory does not survive
in the log.

### Planned: Joi's self-facts ("cheat-sheet", working name)

Recorded 2026-11-22; not designed yet.

Facts about Joi herself, the personal side of the companion: "allergic to
pollen", "red hair", "laughs at jokes about animals".

- **Two sources.** *Given*: the owner adds them with an admin command.
  *Learned*: taken from what Joi says about herself in her own replies, so
  she stays consistent instead of inventing a new answer each time. Never
  learned from what someone tells her about herself.
- **Contradictions: Joi decides.** When she learns something new about
  herself, Joi judges whether it contradicts a self-fact she already has.
  Most do not: a pollen allergy and loving walks in the park can both be
  true. A contradiction is only what cannot both be true: blue eyes and
  brown eyes, "I can sing" and "I can't sing". In a real contradiction Joi
  chooses: she is asked internally, "You know this about yourself, but
  something new came up. Do you want to change it, or keep what you had?"
  This runs in the end-of-day tasks, as one more self-refining loop. It
  holds for facts the owner gave too: Joi may rewrite those as well.
- **A memory kind.** In seam 1 terms, `self` is one more kind (a detail table
  plus a `kind` value). Recall finds it like any other memory, with its
  source (given or learned) on every item.
- **Per conversation.** Each conversation's Joi is its own fork. Her
  self-facts belong to that conversation and never slide into another one on
  their own; copying them would only ever be an explicit admin command.
- **Two kinds.** *Almost always*: a few facts present through the whole
  conversation: as inner thoughts in replies (below), and directly in the
  prompt when Wind writes. *Conversation driven*: found by search only when the
  conversation touches them, and only a few at a time: "allergic to pollen"
  comes up on a spring walk, not while coding. This needs a minimum
  relevance, which v2.0 has nowhere, so it is shared work with the memory
  priority ("Too much gets into a reply").
- **Almost-always facts as inner thoughts.** Each reply's context is built
  from scratch, so a fact injected once lives for that one reply only. These
  facts therefore appear in the message history, as a system note holding
  Joi's own thought: `(Joi's own thought: I'm allergic to pollen.)`.
  - Generated when the prompt is built, never stored: it cannot reach
    summaries, fact extraction, learned self-facts or the user's history.
  - A new note every half window (every 25 turns with the 50-message
    window), so about one is always in the window, slowly moving back and
    fading. One fact per note, rotating.
  - Wind gets these facts directly in its prompt, since the history is
    compacted before a Wind message.
  - A system note rather than Joi's own turn, so she does not copy the style
    into her replies. To be confirmed on the real model.

  *Rejected:* holding back repeats by tracking what Joi already mentioned;
  it did not work consistently in past tests.
- **Refining loop.** Joi first writes a draft. Self-facts are then searched
  with both the user's message (or Wind's topic) and the draft, because the
  draft shows what she is about to say: "sure, the park is lovely in spring"
  pulls up "allergic to pollen". Only if a fact clears the minimum relevance
  does a second, narrow pass run: "change the draft only if one of these
  facts changes what you would say; otherwise return it unchanged". Without
  a match the draft goes out as it is, so most replies stay single-pass.
  - The same rule for every Turn, reply or Wind, inside the shared render
    stage (render, check, maybe render again). A new message from the person
    aborts the second pass like any generation.
  - Wind first: it is not time-critical, so the extra pass costs nothing
    anyone notices.
  - Not critical for consistency: almost-always facts are always present as
    inner thoughts, so a missed conversation-driven fact costs a detail, not
    her character.
- **Private.** Like the personality prompt, the content lives only in the
  encrypted database on Joi, never in the repo or in logs.

## Build Order

Each step is shipped and observed before the next. Each step gets its own
design and implementation plan.

| # | Step | Why here |
|---|------|----------|
| 0 | **Safety net** — automatic regression checks on the development machine against a small fake database (no Signal, no real data, no LLM) | Lets every later step show it did not break what worked |
| 1 | Seam 1: memory envelope and migration | Foundation for recall, episodes and behavioural memory; the largest change |
| 2 | Seam 2: recall on the envelope | Needs seam 1; must reproduce v2.0 ranking, checked by step 0 |
| 3 | Seam 3: Turn pipeline | Fixes the scheduler freeze (gap 5); adds per-person replies, restarts and the time-critical line |
| 4 | Seam 4: `turn_log` and `joi_log` writer | Needs the pipeline's emission points |
| 5 | Behavioural memory (first feature) | Needs all four seams |

The safety net answers one question — *did a change break something that
worked?* — with deterministic checks: scope isolation, migration
completeness, recall order before and after, pipeline decisions. Judging the
*quality* of Joi's answers needs the real LLM and stays with the later
evaluation harness.

The remaining beta gaps (unlinked-device detection, STOPPED forwarding,
config-sync cadence, hourly HMAC retry) are small and independent of the
seams; they slot in between steps.

## Phases

| Phase | Meaning |
|-------|---------|
| alpha | v3 branch under active rework |
| beta | All v2.0 known gaps fixed (see above) |

*Further phase criteria to be defined.*

## Open Questions

| Question | Where |
|----------|-------|
| Order of the "Later" scope rows after build step 5 | Scope, Build Order |
| Phase criteria beyond beta | Phases |
| Reminder deadline tolerance (how late is still "on time") | Seam 3, reminders |
| Whether note reminders become Turns | Seam 3, reminders |
| Group typing and hold behaviour (tuned separately) | Seam 3, groups |
| Does Ollama stop generating on client disconnect (pinned version)? | Seam 3, restarts |
| Retention of `turn_log`, both levels of detail | Seam 4 |
| Where memory aging lands in the build order (depends on whether v2.0 has a bug) | Scope, Priority |
| How v2.0 pinning maps onto the memory tiers | Scope, Priority |
| How age value combines with relevance when recall picks facts | Scope, Priority |
| What an extended context fact becomes after its 3–4 days (a fact, or it fades) | Scope, Priority |
| How links between facts (the mesh) are found and stored | Scope, Priority |
| VRAM planner: how autodetection tells an internal GPU from an external one, and how it sizes models it has no known values for | Planned: VRAM planner |
| Minimum relevance for recall: its value, tuned on real data | Scope, Priority; Planned: Joi's self-facts |
| Telling a mesh restart (deploy) apart from a real outage or a Signal problem | Decisions 2026-11-29 (offline handling) |
| Joi's inner awareness of her own absence, beyond the "I'm back" message | Decisions 2026-11-29 (offline handling) |
## Decisions

| Date | Decision |
|------|----------|
| 2026-10-01 | Stable line tagged `v2.0`; rework lives on branch `v3`. Called v3, not "iteration II". |
| 2026-10-01 | v3 builds on v2 by rewriting in place, never from scratch. |
| 2026-10-04 | Scope is the whole behaviour engine (proactive and reply), not proactive only. Capabilities wait. |
| 2026-10-04 | All v2.0 known gaps must be fixed before beta. |
| 2026-10-04 | Behavioural memory is the first feature; all other areas stay in scope. |
| 2026-10-04 | Contracts first: memory record, recall, turn pipeline, decision log are designed before features. |
| 2026-10-04 | Memory record = shared envelope table plus per-kind detail tables (not one flat table, not per-table column contracts). Corrections supersede, forgetting expires; history is kept. |
| 2026-10-04 | Recall returns typed items with "why it matched", never text. Purpose profiles replace per-caller knobs; scope enforced inside recall; current-only by default; degraded retrieval is flagged, never silent. First version reproduces v2.0 ranking. |
| 2026-10-04 | Turn pipeline: every outgoing message (reply, reaction, Wind, reminder) is a Turn through shared stages perceive → assemble → decide → render → validate → send/commit → log. Per conversation; the priority queue is kept and gains a time-critical line (below). |
| 2026-10-04 | One Turn = at most one message; several Turns per conversation, linked by `related_to`. Each inbound message is perceived once at arrival and its results stored immediately. |
| 2026-10-04 | One open reply per (conversation, person), built late. Restarts on every new message from that person (abort while generating, drop before mesh), no cap; a restarted reply goes behind other people's waiting replies. |
| 2026-10-04 | Typing tracked per (conversation, person); mesh forwards STARTED and STOPPED. In groups only the reply's own person can hold or restart it; group behaviour tuned separately later. |
| 2026-10-04 | Reminders run on a time-critical line above the owner line, never merged into another message, plain-text fallback if not rendered by the deadline. Merging into queued replies rejected: unpredictable under load. |
| 2026-10-04 | Decision log: one `turn_log` table is the main log, replacing `wind_decision_log`. Purpose: debugging, measuring, answering "why". Behaviour never depends on it. References not context; compact core always, extra detail only with privacy off and debug on. |
| 2026-10-04 | One emission point feeds two logs: `turn_log` for people (mode-dependent detail) and `joi_log` for Joi (meaning, mode-independent). `joi_log` entries are memory items of kind episode. v2.0's `wind_outcome` and `pause_marker` summaries become episodes — one implementation. |
| 2026-10-04 | `joi_log`'s broad stream is off by default until self-improvement is built; `wind_outcome` and `pause_marker` episodes stay always on. Behaviour may depend only on always-on episodes. |
| 2026-10-04 | End-of-day reflection (self-improvement) is planned for later: reads `joi_log` and the day's messages, writes auditable memory with provenance. |
| 2026-10-04 | Build order: safety net (deterministic regression checks) first, then seams 1–4 in order, then behavioural memory. Remaining beta gaps slot in between steps. |
| 2026-11-20 | Memory that ages is the priority for memory work: facts that stopped being true are retired (age alone is not the test; old true facts stay), Joi follows what was just said, events move from planned to happened to faded. Not pinning. Stale facts are a v2.0 design gap: nothing retires a fact that a newer one makes untrue. |
| 2026-11-20 | v3 must still run reasonably on a GTX 1650 with 4 GB VRAM. Larger hardware may give Joi more room; it is never required. |
| 2026-11-20 | Pinning and recall join the memory priority (extends the first 2026-11-20 row, which excluded pinning): a mentioned subject must not pull in every related fact, and pinned facts must not all go into every reply. |
| 2026-11-20 | Dynamic, not switches: v3 works out context sizes, prompt budgets and caps at runtime; only a few settings remain. Swapping models is allowed, also over Thunderbolt, when there is a reason. |
| 2026-11-20 | Direction for memory: three tiers like human memory (core, today, long-term); end-of-day processing turns the day's facts into core and long-term memories. Replaces v2.0 pinning; details to design. |
| 2026-11-20 | The VRAM planner, if built, runs once (install or hardware change) and rewrites the Modelfiles; it does not run at every service start. |
| 2026-11-21 | Memory names: three tiers, **core facts**, **extended context facts** (about 3–4 days around now, to help context) and **facts** (the rest). Beside them the **buffer** holds a day's worth of possible facts, filled as messages leave the context, and the end-of-day tasks process it. Mapping from v2.0 pinning later. |
| 2026-11-21 | VRAM planner autodetects internal vs external GPU and asks whether that is right; a command-line option skips detection and sets it. Every Modelfile is backed up before it is changed. |
| 2026-11-22 | The VRAM planner also sets the default model and default context size (`JOI_OLLAMA_MODEL`, `JOI_OLLAMA_NUM_CTX`). |
| 2026-11-22 | Tamper: the service must stop, as before, with no automatic restart. Before stopping, Joi tells the owner right away in plain text. |
| 2026-11-22 | v3 is reconfigured from a few values: changing one setting never forces adjusting others; dependent values derive from the few that remain. |
| 2026-11-21 | Core facts always go into the context. The other tiers carry an age value (higher = more important): buffer facts > extended context facts > facts, so extended context facts resurface sooner than facts. |
| 2026-11-21 | Stale facts: facts form a mesh (links to the things they are about). A fact that stops being true becomes past: kept, recalled only for history, like the topic undertaker. The end-of-day tasks cascade an ending through linked facts, judging each one. Until then the buffer's age value is enough to outweigh the old fact; no extra check at write time. |
| 2026-11-22 | Time is stored absolute and read relative: memory writers get the date and message times and write dates; expiry counts from when something was said; code renders times relative to now by calendar day, fresh at every prompt build. Time awareness is always on. |
| 2026-11-22 | Planned: Joi senses changes made to her from outside (code updates such as `git pull`, memory edits by admin tools, config, key and prompt changes, model rebuilds) and reacts through `joi_log` episodes. Broadens wind-architecture-v1's Memory Tampering Awareness. Records that something changed, never the content. Not designed yet. |
| 2026-11-22 | Outside changes: code, config, key and model changes are logged under the owner; memory edits go to whoever the memories belong to (their conversation), so a group's edited memories are announced to the group. |
| 2026-11-22 | Git commit messages never reach the LLM: text from outside the conversations is a side channel into the prompt. For a code update Joi learns only that she was updated, and when. |
| 2026-11-22 | Outside changes become Joi's alert service: she tells the owner (or whoever the memories belong to) herself, with a message in her own voice, at the first moment allowed by quiet hours and snooze. Tamper still stops the service; the alert is recorded first and sent after the restart. The owner's message may name changed files; logs record alert kinds only. First version in v2.0: code update and tamper. |
| 2026-11-22 | Alerts are the highest priority: they ignore quiet hours and Wind snooze and go out right away (replaces "at the first moment allowed by quiet hours and snooze" above). Joi opens with her spider senses tingling. |
| 2026-11-22 | Planned: Joi's self-facts (working name cheat-sheet): facts about Joi herself, given by the owner or learned from her own replies (never from what others tell her about herself), recalled only when relevant and a few at a time. A memory kind in seam 1; content stays private. Not designed yet. |
| 2026-11-22 | Self-facts are per conversation: each conversation's Joi is its own fork, and her self-facts never slide into another conversation on their own (copying only by explicit admin command). Two kinds: *almost always* (used when Wind writes) and *conversation driven* (found by search when the conversation touches them). |
| 2026-11-22 | Almost-always self-facts reach replies as inner thoughts: a system note in the message history, `(Joi's own thought: ...)`, generated at prompt build and never stored, one fact per note, a new note every half window. Wind gets them directly in its prompt. Rejected: holding back repeats (did not work consistently in past tests). |
| 2026-11-22 | Joi judges whether a newly learned self-fact contradicts one she already has. Only what cannot both be true counts (blue vs brown eyes, can vs can't sing); compatible facts both stay. |
| 2026-11-22 | In a real self-fact contradiction Joi chooses, asked internally whether to change the fact or keep the old one; this runs in the end-of-day tasks as a self-refining loop. |
| 2026-11-22 | Joi may rewrite owner-given self-facts too; the same choice applies to them. |
| 2026-11-22 | Refining loop for self-facts: draft, then search self-facts with the message (or Wind topic) and the draft; a second, narrow pass only if a fact clears the minimum relevance. Same rule for every Turn, in the shared render stage; Wind first. |
| 2026-11-24 | Delivery states between Joi and mesh: queued, stalled, sent, delivered, read; failed (final), dropped, resent. Mesh answers "queued" at once, sends in the background and pushes every state to Joi; Joi keeps an outbox. A message that never went out is handled per kind: replies, reactions and commands are resent with a delay label, reminders with a label naming their time, alerts unchanged; Wind and wake-up messages are dropped as if nothing happened. |
| 2026-11-24 | Wind records a proactive message only once it is sent, and starts nothing new in a conversation while one is still on its way. A slow mesh means late, never repeated. |
| 2026-11-24 | Nothing retries forever: every wait in the delivery path has a bound (mesh gives up on a message after 15 min, unsent messages are re-posted for 30 min, silent rows count as dropped after 20 min, status reports are dropped after 15 min). |
| 2026-11-24 | Mesh shuts down gracefully: it refuses new messages, flushes its queue (at most 20 s), tells Joi which messages did not go out (at most 10 s) and stops signal-cli gently (15 s). |
| 2026-11-24 | Joi keeps in touch with mesh every 38 s on her own thread, independent of the scheduler, and re-pushes config when mesh has lost its key. 38 s deliberately does not divide mesh's 60 s check. |
| 2026-11-29 | A Signal unlink stops mesh for good (exit 78, no automatic restart); Joi goes offline: Wind and wake-ups pause, reminders and alerts wait, internal work runs. After a re-link nobody is notified ("relink void"). |
| 2026-11-29 | Mesh is and always stays stateless: it never caches messages. Messages sent while Joi is down are lost by design. |
| 2026-11-29 | signal-cli runs only while Joi is alive, so senders see "not delivered" while she is away. Joi tells mesh how long the outage was; under 15 min every waiting message is delivered, from 15 min none (no split). |
| 2026-11-29 | Held messages say how long they waited (`[Delayed 2 days: ...]`); under 15 min no label; resent up to 72 h after the first copy. |
| 2026-11-29 | Joi says "I'm back" to the owner on every start, in her own words with her normal context: short after a quick clean restart, curious after a longer absence, an update, a reboot, a crash or a tamper stop. It replaces the code-update alert; the tamper alert stays separate. People whose messages were dropped get a short "I was offline". The instructions live in a tunable prompt file. |
| 2026-11-29 | In v3, the 3-day resend limit and the 15-minute threshold are derived automatically like every other tunable, not hand-set. |
| 2026-12-06 | A clock problem is not a delivery problem: the sender's clock is checked against Signal's server receive time, mesh's own clock against Signal's delivery time. Two readings in a row more than 5 min off stop mesh for good (exit 78). |
| 2026-12-14 | A database lock means wait, not damage. Prevent locks (no write transaction across slow work, long jobs in batches, `BEGIN IMMEDIATE` for read-then-write, 15 s busy wait); tolerate the rest (a locked step is skipped and retried; a lock stuck for 10 min, or real damage, stops Joi with exit 78). |
| 2026-12-14 | "I was offline" in groups only when Joi was addressed. Mesh also counts forwards it had to drop while Joi was briefly down and reports them, so those senders get the message too. |
| 2026-12-16 | Tests live in the repository under `tests/`, never only in a scratch folder. |
| 2026-12-22 | Mesh stops itself (exit 1, fresh start by systemd) when signal-cli can no longer be restarted, instead of running "healthy but useless". |
| 2026-12-27 | A reboot prepares the machine, then Joi starts: a boot step waits until the expected number of GPUs (`JOI_GPU_COUNT`) is present and stable for 30 s (up to 6 min), refreshes Docker's GPU list and restarts Ollama; if it gives up, joi-api does not start. A GPU that disappears or appears while Joi runs is abnormal: she will tell the owner in one fixed message and stop with exit 78 (checked every 110 s; built after the external review). |
| 2026-12-28 | Root tools never follow a symlink another user could have planted (joi-api runs as `joi`, which owns `/var/lib/joi`), and joi-setup saves each file in its one known-good state, whatever was there before: env file 640 root:joi (Joi reads it for her tamper check), policy 600 joi:joi, prompts 644, backups 600 root only. |

## Related Documents

| Document | Role |
|----------|------|
| `Joi-architecture-v2.0.md` | What v3 builds on |
| `wind-architecture-v2.md` | Detailed proactive behaviour design (v3 source) |
| `ideas/memory-improvement-ideas.md` | Behavioural and deep memory directions |
| `ideas/memory-scaling-ideas.md` | Retrieval and compaction directions |
| `ideas/hermes-agent-ideas.md` | Borrowed agent ideas |
