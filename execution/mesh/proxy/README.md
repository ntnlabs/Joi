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
without attachments to it (attachments are downloaded first, which can take minutes, and the first
4 s after signal-cli starts are skipped). If two in a row are more than 5 minutes off, it logs `Mesh clock is off by more than 5 minutes; check NTP`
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
