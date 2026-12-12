# Mesh Stage 3 Walkthrough (mesh-signal-worker + Integration)

Use this after:

- `sysprep/mesh/setup.sh` (stage 1)
- `sysprep/mesh/stage2.md` (Nebula)

This stage is manual on purpose. It starts after Mesh stage 2 has a working Nebula tunnel and a working `signal-cli` daemon/socket.

## What Stage 3 Does

- Install Mesh worker Python dependencies on the host
- Install/refresh Mesh worker service unit(s) from the repo
- Configure Mesh environment file(s)
- Start `mesh-signal-worker`
- Verify Mesh listener on port `8444` over Nebula
- Validate Mesh ↔ Joi integration path

## Preconditions

- Mesh stage 2 completed (`sysprep/mesh/stage2.md`)
- Nebula is running and overlay connectivity works
- `signal-cli` is linked and daemon socket works (`/var/run/signal-cli/socket`)
- Joi Nebula node is reachable (for integration tests)

## 1. Install Mesh Worker Python Dependencies (First)

`mesh-signal-worker` runs on the host Python runtime and requires its Python dependencies to be installed before the service can start.

If package installs are needed in this session, open the Mesh update window first:

```bash
./update.sh --enable
```

Install Python tooling and Mesh worker dependencies:

```bash
apt update
apt install -y python3-pip
cd /opt/joi/execution/mesh/proxy
pip install -r requirements.txt --break-system-packages --ignore-installed
```

Install the shared package (HMAC core, used by both Joi and Mesh):

```bash
pip install -e /opt/joi/execution/shared --break-system-packages
```

Close the update window if you do not need it for the next steps:

```bash
./update.sh --disable
```

## 2. Install / Refresh Mesh Worker Service Unit(s)

```bash
cp /opt/joi/execution/mesh/proxy/systemd/mesh-signal-worker.service /etc/systemd/system/
systemctl daemon-reload
```

Run both lines again after every update that changes the unit (an install made by `setup.sh` has a
symlink instead and only needs `systemctl daemon-reload`). The unit carries `KillMode=mixed`,
`TimeoutStopSec=60` (mesh flushes its queue and closes signal-cli gracefully on a stop) and
`RestartPreventExitStatus=78`: exit 78 means Signal unlinked the device (re-link per
`stage2.md` section 7) or mesh's clock is wrong (fix NTP); either way `systemctl start` after the
fix. See `execution/mesh/proxy/README.md`.

## 3. Configure Mesh Environment File

Review `/etc/default/mesh-signal-worker` and set the host-specific values (Signal account, Joi endpoint, etc.).

**No HMAC secret is needed on mesh.** The key is pushed by Joi on first contact (bootstrap).
Mesh starts in a waiting state and accepts one unauthenticated `/config/sync` push from Joi.
After that, all communication is HMAC-authenticated. The key is memory-only; restarting mesh
clears it and Joi re-bootstraps within 60 s.

signal-cli also starts only after that push (and stops again while Joi is away), so until Joi is
running the journal shows "Waiting for config push from Joi" and no signal-cli process exists.

Protect permissions after editing:

```bash
chmod 640 /etc/default/mesh-signal-worker
chown root:signal /etc/default/mesh-signal-worker
```

> **Migration note (existing mesh):** If a `/var/lib/signal-cli/hmac.secret` file exists
> from a previous install, remove it after upgrading:
> ```bash
> rm -f /var/lib/signal-cli/hmac.secret
> ```

## 4. Start mesh-signal-worker

```bash
systemctl enable --now mesh-signal-worker
systemctl status mesh-signal-worker
journalctl -u mesh-signal-worker -n 100 --no-pager
```

## 5. Verify Mesh API Listener (`8444`)

```bash
ss -ltnp | grep 8444
```

## 6. Verify Joi ↔ Mesh Path Over Nebula

From Joi:

```bash
nc -vz 10.42.0.1 8444
```

Expected:
- open/success when `mesh-signal-worker` is running
- earlier `Connection refused` was normal before the worker was started

## 7. Runtime Checks

Signal socket:

```bash
ls -l /var/run/signal-cli/socket
```

Service logs:

```bash
journalctl -u mesh-signal-worker -f
```

## 8. Post-Checks

- `systemctl status mesh-signal-worker`
- `ss -ltnp | grep 8444`
- `ls -l /var/run/signal-cli/socket`
- `systemctl status nebula`

## Notes

- `signal-cli` runtime/linking belongs to stage 2.
- Mesh stage 3 starts at the worker service and integration boundary.
