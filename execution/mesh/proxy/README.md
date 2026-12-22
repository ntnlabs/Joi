# Mesh Proxy

## Architecture

**Mesh is stateless.** It stores nothing on disk - all config comes from Joi via config push.

On startup:
1. Mesh starts with empty policy (denies all messages); signal-cli is not started yet
2. Joi pushes config via `/config/sync` endpoint
3. Mesh applies config in memory, then starts signal-cli in the background and starts processing

signal-cli runs only while Joi is alive: while it is stopped, senders' phones show messages as
not delivered. Joi's push carries how long the outage was (`outage_ms`, next to the config, not
part of its hash); from 15 minutes on, every inbound message that waited on Signal's server is
dropped (judged by the envelope's `serverReceivedTimestamp`), shorter outages deliver them all.
4 s after signal-cli is ready, mesh tells Joi it is up, with the dropped message counts per
conversation.

On restart:
1. Config is lost (by design - no traces)
2. Joi pushes config again on next scheduler tick or startup

## First Run Setup

1. **Configure environment** in `/etc/default/mesh-signal-worker`:
   - `SIGNAL_ACCOUNT` - Your Signal phone number
   - `MESH_JOI_URL` - Joi's base URL (e.g. `http://10.42.0.10:8443`)
   - No HMAC secret needed — mesh receives the key from Joi on first contact (bootstrap)

2. **Configure policy on Joi** at `/var/lib/joi/policy/mesh-policy.json`:

```json
{
  "identity": {
    "bot_name": "Your Bot Name",
    "allowed_senders": ["+<YOUR_PHONE>"],
    "groups": {}
  }
}
```

3. **Start mesh first**, then Joi - Joi will push config on startup

## Run API

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./run.sh
```

## Run Signal Worker

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./run-worker.sh
```

## signal-cli JSON-RPC mode (on-connection notifications)

The worker uses notification-driven receive mode and does not poll `receive`.

The worker uses stdio JSON-RPC and spawns `signal-cli` directly:

```bash
signal-cli --config /var/lib/signal-cli jsonRpc --receive-mode=on-connection
```

Note: socket mode is not supported by this build.

## Health

```bash
curl http://127.0.0.1:8444/health
```

## Delivery Tracking

Outbound messages are tracked for delivery confirmation. When Signal sends delivery/read receipts, the tracker updates status.

**Query status for a specific message (by timestamp):**

Note: This endpoint requires HMAC authentication (X-Nonce, X-Timestamp, X-HMAC-SHA256 headers).

```bash
# From Joi (with HMAC headers)
curl -H "X-Nonce: ..." -H "X-Timestamp: ..." -H "X-HMAC-SHA256: ..." \
  "http://mesh:8444/api/v1/delivery/status?timestamp=1234567890123"
```

Response:
```json
{
  "status": "ok",
  "data": {
    "timestamp": 1234567890123,
    "delivered": true,
    "read": false,
    "delivered_at": 1234567891000,
    "read_at": null,
    "sent_at": 1234567890500
  }
}
```

Messages are tracked for 24 hours (configurable via `DeliveryTracker` TTL).

## Outbound Queue and Delivery States

`POST /api/v1/message/outbound` does not send inline: it queues the message in memory and answers
`202 {"status": "queued", "data": {"message_id", "epoch"}}`. One background sender hands messages to
signal-cli one at a time (retry delays 5, 10, 20, 30, 30, ... s). A repeated `message_id`
(seen in the last 24 h) is acknowledged but not queued again. Full contract: `api-contracts.md`.

Mesh pushes every state change to Joi (`POST /api/v1/message/status`: `stalled` after 60 s,
`sent`, `delivered`, `read`, `failed`) and three lifecycle events (`POST /api/v1/mesh/lifecycle`:
`up`, `shutting_down`, `missed`). Pushes run in order, are retried every 10 s only while Joi
counts as alive (contact within the last 2 watchdog cycles), and are given up after 15 min or at
once when Joi answers a 4xx other than 401/403/408/429. A message mesh cannot send is given up
15 min after it was queued (`failed`, reason `expired`); one whose outcome is unknown is tried once
more at most.

Everything in the queue and notifier is in memory: mesh stays stateless. When Joi goes quiet (2
missed watchdog cycles) mesh clears the key, empties the queue, stops signal-cli and starts a new
epoch; Joi's next config push starts signal-cli again and mesh sends `up`. The notifier keeps its
pending state pushes (`sent`, `delivered`, `read`, `failed`; signed at each attempt, so they go out
once Joi's push brings the key back, ahead of the new `up`) and drops only pending lifecycle pushes
(an old `up` would carry the old epoch; the counts of a pending `missed` or `up` go back into the
counts for the new `up`). Its bounds stay: 1000 pushes, 15 min each.

### Lost inbound messages ("I was offline")

Joi tells people whose messages she never got that she was offline. Mesh counts those messages per
conversation (counts only, never content or ids in the logs) in two places:

- the waiting backlog it drops after a long outage, reported in `up.missed`;
- messages the forwarder gave up on ("Forward failed after retry, dropping message", or a full
  forward queue), for example in the first minutes of a Joi crash or during `systemctl restart
  joi-api` while she is writing a reply. On the next successful contact with Joi (a forward she
  takes, or her config push) mesh pushes them as lifecycle `missed` with a fresh `report_id`, and
  clears them. While an `up` is still to be pushed they wait and the `up` carries them.

A message counts only where Joi would have answered it: every message from an allowed DM sender;
in a group, one from a participant that mentions Joi or addresses her by name (`@Joi`, `@<group
name>`), the same rule Joi uses (mesh's copy is in `policy.py`; `tests/test_missed_notices.py`
compares the two). Store-only senders never count. The forwarder's counts live in memory only (a
mesh restart loses them) and cover at most 1000 conversations; beyond that mesh logs one error and
stops adding.

### Graceful stop (SIGTERM)

`systemctl stop` / `restart`: mesh refuses new outbound (`503 shutting_down`) but keeps receiving
and forwarding inbound messages, flushes the queue for at most 20 s, tells Joi which ids were not
sent and why (`shutting_down`, at most 10 s), closes signal-cli gracefully (15 s) and exits. The
unit uses `KillMode=mixed` and `TimeoutStopSec=60`, so signal-cli is never killed before its
15 s. The watchdog's restart of a dead or unresponsive signal-cli gives the old process the same
15 s. Do not `kill -9` the worker.

### Exit code 78: mesh stopped itself and stays stopped

The unit has `RestartPreventExitStatus=78`, so systemd does not restart mesh after 78. Two causes,
told apart by the CRITICAL line in `journalctl -u mesh-signal-worker`:

| CRITICAL line | Cause | Fix |
|---------------|-------|-----|
| `Signal device unlinked; re-link required (sysprep/mesh/stage2.md section 7)` | Signal removed the linked device (signal-cli reports the account as missing; mesh confirms with `listAccounts` before stopping) | Re-link as in `sysprep/mesh/stage2.md` section 7, then `systemctl start mesh-signal-worker` |
| `Mesh clock is off by more than 5 minutes; check NTP` | Two messages in a row were more than 5 minutes off Signal's delivery time | Fix the clock (`chronyc tracking`), then `systemctl start mesh-signal-worker` |

In both cases mesh first tells Joi (`shutting_down` with reason `signal_unlinked` or
`clock_skew`), so Joi logs an ERROR, goes offline and holds her outbound work. If only mesh's clock
is off by more than Joi's HMAC timestamp tolerance (5 minutes by default), Joi rejects that push
and shows mesh as `unreachable` instead (offline after 2 missed keep-alives). After a re-link the
new device gets no old messages, nobody is notified. Joi's own exit 78 (tamper stop, DB error) is a
different thing and unchanged; see Joi's README.

An exit code 1 after "signal-cli did not start" is normal: systemd starts mesh fresh. So is one
after the CRITICAL "signal-cli restart failed: max attempts exceeded": once the watchdog has used
up its 5 restarts of a dead or unresponsive signal-cli (per mesh process), mesh does not run on
without it but stops the graceful way (`shutting_down`, reason `signal_cli_failed`; Joi goes
offline), and systemd starts it fresh with the count at 0.

## Test Send (disabled by default)

Enable explicitly:

```bash
export MESH_ENABLE_TEST=1
export SIGNAL_ACCOUNT=+<REDACTED>
```

Then call:

```bash
curl -X POST "http://127.0.0.1:8444/send_test?recipient=+<REDACTED>&message=hello"
```

## Environment Variables

- `SIGNAL_ACCOUNT` (required - Signal phone number)
- `MESH_JOI_URL` (required - Joi base URL)
- `MESH_WORKER_HTTP_PORT` (default: 8444)
- `SIGNAL_CLI_BIN` (default: /usr/local/bin/signal-cli)
- `SIGNAL_CLI_CONFIG_DIR` (default: /var/lib/signal-cli)
- `MESH_LOG_LEVEL` (default: INFO)
- `MESH_HMAC_SECRET` (optional - emergency fallback for existing deployments only)
- `MESH_CONFIG_STALENESS_CHECKS` (default: 2 - consecutive missed Joi contact cycles before key cleared)

## HMAC Authentication

All requests between Joi and mesh are authenticated with HMAC-SHA256:
- Header format: `X-Nonce`, `X-Timestamp`, `X-HMAC-SHA256`
- Timestamp tolerance: 5 minutes
- Nonce replay protection: 15 minutes

**Bootstrap (first contact / after mesh restart):**
1. Mesh starts with no HMAC key (waiting state)
2. Joi sends a `/config/sync` push — allowed through unauthenticated (UFW restricts port 8444 to Joi's IP)
3. Mesh stores the key in memory and responds with a challenge response
4. Joi verifies the challenge response — bootstrap confirmed
5. All subsequent pushes are HMAC-authenticated

**Key rotation** is handled automatically by Joi (weekly by default). During rotation:
1. Joi pushes new key via HMAC-authenticated config sync (`hmac_rotation` field)
2. Mesh stores new key in memory; keeps old key for 60-second grace period
3. Both keys valid during grace period; old key expires after grace period

**Key staleness:** If Joi goes silent for 2 consecutive watchdog cycles (~120 s), mesh clears the key, stops signal-cli gracefully and returns to waiting state. Joi re-bootstraps automatically on next contact, which starts signal-cli again.

The HMAC key is never written to disk on mesh. Restart clears it; Joi re-bootstraps within ~60 s.

## Forwarding to Joi (optional)

Set to enable forwarding from the signal worker:

- `MESH_ENABLE_FORWARD=1`
- `MESH_JOI_INBOUND_URL` (default: http://joi:8443/api/v1/message/inbound)
- `MESH_FORWARD_TIMEOUT` (default: 120 seconds)

## Run Worker as systemd (`signal` user)

This is the recommended mode for production on mesh VM.

1. Install unit and env file:

```bash
sudo cp systemd/mesh-signal-worker.service /etc/systemd/system/
sudo cp systemd/mesh-signal-worker.env.example /etc/default/mesh-signal-worker
```

`sysprep/mesh/setup.sh` installs the unit as a symlink into the checkout, so a `git pull` changes
it and only `sudo systemctl daemon-reload` is needed. An install that copied the unit with `cp`
must copy it again (`sudo cp systemd/mesh-signal-worker.service /etc/systemd/system/`) and run
`sudo systemctl daemon-reload`, or it keeps the old stop behaviour (no `KillMode=mixed`,
`TimeoutStopSec=60`, `RestartPreventExitStatus=78`). Check with
`systemctl show mesh-signal-worker -p KillMode -p TimeoutStopUSec -p RestartPreventExitStatus`.

2. Edit account and HMAC secret:

```bash
sudo nano /etc/default/mesh-signal-worker
```

Required settings:
- `SIGNAL_ACCOUNT` - Your Signal phone number
- `MESH_JOI_URL` - Joi's base URL
- `MESH_ENABLE_FORWARD=1` - Enable forwarding to Joi

3. Stop old `signal-cli` daemon service if it is still enabled:

```bash
sudo systemctl disable --now signal-cli
```

4. Enable/start worker:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now mesh-signal-worker
sudo systemctl status mesh-signal-worker
```

5. **Configure policy on Joi** (not on mesh - mesh is stateless):

Policy is managed on Joi at `/var/lib/joi/policy/mesh-policy.json` and pushed to mesh automatically. See the First Run Setup section above.

## Troubleshooting

### Startup Health Check

The worker verifies signal-cli connectivity when it starts signal-cli after Joi's config push, by calling `listAccounts`. If this fails, the worker stops with exit code 1 and systemd starts it fresh (if Signal unlinked the device, it stops with 78 and stays stopped). Check:

```bash
# Test signal-cli directly
signal-cli --config /var/lib/signal-cli jsonRpc --receive-mode=on-connection
# Should print JSON-RPC responses
```

### Mesh Clock

Mesh compares its clock with Signal's time of delivering each receipt, typing indicator and message
without attachments to it (attachments are downloaded first, which can take minutes). Mesh's clock
is read when mesh reads the envelope from signal-cli, not when it gets round to handling it, so a
receive loop that falls behind (a full forward queue, a flood, a long backlog) is never a clock
problem. Skipped: envelopes read in the first 4 s after every signal-cli start, also a watchdog
restart (signal-cli re-emits the envelopes it retries, with their old delivery time; the count of
off envelopes starts again at 0), and envelopes signal-cli could not decrypt or whose sender is untrusted (they carry an `exception`). If two in a row are more than 5 minutes off, it logs `Mesh clock is off by more than 5 minutes; check NTP`
(CRITICAL), tells Joi (reason `clock_skew`) and stops with exit code 78, so systemd does not
restart it. Fix the clock (`chronyc tracking`), then `systemctl start mesh-signal-worker`.

A sender's clock is checked against Signal's receive time of that message: more than 5 minutes
apart (`max_timestamp_skew_ms`) and the message is dropped as `timestamp_out_of_window`. How long
a message waited on Signal's server never counts as a clock problem.

### UntrustedIdentityException

When a contact's safety number changes (new device, reinstall), Signal requires trust verification. The worker logs:

```
WARNING - UNTRUSTED IDENTITY: <uuid> - run: signal-cli trust <uuid>
```

Fix by trusting the identity:

```bash
sudo -u signal signal-cli --config /var/lib/signal-cli trust -a +<YOUR_ACCOUNT> <UUID>
```

### Empty Envelopes

Occasional empty envelopes from signal-cli are normal (typing indicators, read receipts without data). These are logged at DEBUG level and can be ignored.

### Group Mentions Not Working

Signal mentions require:
1. The bot must be mentioned via Signal's autocomplete (typing @)
2. signal-cli must be recent enough to include `mentions` array in messages

If mentions aren't detected, check logs for "mentions array" debug output.
