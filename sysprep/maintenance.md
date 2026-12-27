# Maintenance Guide

Recurring maintenance tasks for Joi and Mesh VMs.

## Deploying a Code Update (Joi, then mesh)

Order matters: Joi accepts both the old and the new mesh answers, mesh needs the new Joi.

1. **Joi first.** On the Joi VM: pull (the repo history was rewritten once, so
   `git fetch --prune --prune-tags` and `git reset --hard origin/main` if a plain pull complains),
   then (one-time, for the GPU preparation step: skip if already done) install the unit and
   drop-in and set `JOI_GPU_COUNT` in `/etc/default/joi-api`:
   `sudo cp /opt/joi/execution/joi/systemd/joi-gpu-prepare.service /etc/systemd/system/`,
   `sudo mkdir -p /etc/systemd/system/joi-api.service.d`,
   `sudo cp /opt/joi/execution/joi/systemd/joi-api.service.d/gpu-prepare.conf /etc/systemd/system/joi-api.service.d/`,
   `sudo systemctl daemon-reload` (copying works for symlink installs too). Rebuild the
   settings tool every time (stage 3, section 4a; quick, and offline from the module cache):
   `sudo sh -c 'cd /opt/joi/execution/joi/setup && go build -o joi-setup . && install -m 0755 joi-setup /opt/joi/bin/joi-setup'`.
   One-time, for the joi-setup permissions fix: an older joi-setup left its backups readable by
   every user, and saved files as `root:root`. List them with
   `sudo sh -c 'ls -l /etc/default/joi-api* /var/lib/joi/policy/ /var/lib/joi/prompts/*/*.bak.*'`
   (a root shell, so the folder only Joi can enter is listed too); delete old `*.bak.*` files you do not need, or `sudo chmod 600` them. `/etc/default/joi-api`
   must be `-rw-r----- root joi` and `mesh-policy.json` `-rw------- joi joi`
   (fix with `chown`/`chmod` if not; the next joi-setup save sets them anyway).
   Then `sudo systemctl restart joi-api`. This first restart also runs the GPU preparation once (it
   restarts Ollama, and with `JOI_GPU_COUNT` set it waits for the GPUs, up to
   `JOI_GPU_WAIT_SECONDS`). Later restarts of joi-api do not re-run it. Check that replies still go out: send a message and see
   the answer arrive. While mesh is still the old version, Joi's log shows the legacy `ok` answer
   and the message goes straight to `sent`. The owner's "I'm back" comes after this restart, once
   mesh is ready.
   Until mesh is updated, the old mesh logs config-hash mismatches and Joi pushes the config again
   every 10 minutes (the new config carries fields the old mesh does not know). This is harmless
   and ends once mesh is updated.
2. **Then mesh.** On the mesh VM: pull, copy the unit again
   (`sudo cp /opt/joi/execution/mesh/proxy/systemd/mesh-signal-worker.service /etc/systemd/system/`;
   an install with a symlink skips the copy), `sudo systemctl daemon-reload`, then
   `sudo systemctl restart mesh-signal-worker`.
3. **Check.**
   - Mesh log (`journalctl -u mesh-signal-worker`): "Waiting for config push from Joi", then
     "Joi is alive: starting signal-cli" (after Joi's config push), "signal-cli ready: receiving"
     and "signal-cli up for Joi: up pushed".
   - Joi log (`journalctl -u joi-api`): the lifecycle `up` (`mesh_up`). No "I'm back" is expected
     here: the owner got it after the Joi restart in step 1. A mesh restart under 15 minutes sends
     none; a longer one only to people whose waiting messages it dropped.
   - Send a message: Joi's log shows `queued`, then `sent`, then `delivered`.

A mesh exit code 78 afterwards is a Signal unlink or a wrong clock, not a failed deploy; see
`execution/mesh/proxy/README.md`.

---

## Docker Ecosystem Update

Updates Docker Engine, containerd, and plugins while preserving all volumes and data.

**Safe to update:** Volumes (`/var/lib/docker/volumes/`) persist across upgrades. Ollama models, container configs, and NVIDIA runtime settings survive.

### Pre-flight

```bash
docker --version
docker volume ls
docker ps
```

### Update Procedure

```bash
# 1. Stop containers gracefully
docker stop ollama

# 2. Update Docker packages
sudo apt update
sudo apt install --only-upgrade docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# 3. Restart Docker daemon
sudo systemctl restart docker

# 4. Verify NVIDIA runtime still default (Joi VM)
docker info | grep -i "default runtime"
# Should show: Default Runtime: nvidia

# 5. Verify volumes survived
docker volume ls
# Should show: ollama

# 6. Start containers
docker start ollama

# 7. Verify models intact
docker exec ollama ollama list
```

### If NVIDIA Runtime Lost

If `Default Runtime` shows `runc` instead of `nvidia`, restore the config:

```bash
cat > /etc/docker/daemon.json << 'EOF'
{
  "default-runtime": "nvidia",
  "runtimes": {
    "nvidia": {
      "path": "nvidia-container-runtime",
      "runtimeArgs": []
    }
  }
}
EOF

sudo systemctl restart docker
docker info | grep -i "default runtime"
```

### Rollback (if needed)

```bash
# Check available versions
apt list -a docker-ce

# Install specific version
sudo apt install docker-ce=<version> docker-ce-cli=<version>
```

---

## NVIDIA Driver Update

Update NVIDIA drivers on Joi VM (physical host with GPU).

### Pre-flight

```bash
nvidia-smi
docker exec ollama nvidia-smi
```

### Update Procedure

```bash
# 1. Stop GPU workloads
docker stop ollama

# 2. Update driver
sudo apt update
sudo apt install --only-upgrade nvidia-driver-<version>

# 3. Reboot required
sudo reboot

# 4. After reboot, verify
nvidia-smi
docker start ollama
docker exec ollama nvidia-smi
```

---

## System Updates (General)

Regular package updates for both VMs.

### Safe Updates (no reboot)

```bash
sudo apt update
sudo apt upgrade
```

### Kernel Updates (requires reboot)

```bash
sudo apt update
sudo apt full-upgrade
sudo reboot
```

### After Reboot Checklist

**Joi VM:**
```bash
systemctl status joi-gpu-prepare
systemctl status joi-api
docker ps
docker exec ollama nvidia-smi
docker exec ollama nvidia-smi -L
curl http://127.0.0.1:8443/health
```

`systemctl restart` or `start` of `joi-gpu-prepare` or `joi-api` can sit silent for up to about
6 minutes while the boot step waits for the GPUs. Do not press Ctrl-C early.

**If the boot step gave up** (`joi-gpu-prepare` failed, `joi-api` not started):

1. `journalctl -b -u joi-gpu-prepare` shows why (the last "giving up" line).
2. All GPUs now listed by `nvidia-smi -L`: `sudo systemctl start joi-api`. This re-runs the failed
   step; it blocks at least the stable window, up to `JOI_GPU_WAIT_SECONDS`.
3. An error line or a GPU missing: follow "eGPU Lost" below.
4. `docker restart ollama` failed: `docker ps -a`, or run `docker restart ollama` by hand to see the error.

**Mesh VM:**
```bash
systemctl status mesh-signal-worker
curl http://127.0.0.1:8444/health
```

---

## eGPU Lost (Thunderbolt dock)

If the Thunderbolt dock drops, even briefly, the GPU can stay lost: `nvidia-smi` reports it with
"Unknown Error" or not at all, and Ollama falls back to the CPU. After a reboot the dock can also
attach minutes late, so the GPU list Docker wrote at boot misses the eGPU and Ollama gets no GPU.
`joi-gpu-prepare` (set `JOI_GPU_COUNT`) handles the
late dock at boot. If the GPU is lost while running:

1. `sudo systemctl stop joi-api`
2. Cut the dock's power until its light goes out, then restore it.
3. Reboot.
4. Check `nvidia-smi -L` (all GPUs listed) and `systemctl status joi-gpu-prepare` (active, exited).

**Never `modprobe -r nvidia` with a lost GPU.** It hangs the machine, which then needs a hard
power-off, and because the disk is LUKS-encrypted the passphrase is asked at the console, so it
cannot be fixed remotely.

A GPU wedged so badly that `nvidia-smi` cannot even be killed is bounded only by the unit's 600 s
start timeout (it still fails closed: `joi-api` does not start).

Without a reboot (GPU is back, only Docker/Ollama is stale), re-run the step:
`sudo systemctl restart joi-gpu-prepare && sudo systemctl start joi-api`.

---

## Ollama Container Update

Updates the Ollama container image while preserving all models (stored in volume).

### Check Current Version

```bash
docker exec ollama ollama --version
```

### Check for Updates

```bash
docker pull ollama/ollama
# "Image is up to date" = already latest
# Downloads layers = newer version available, continue with update
```

### Update Procedure

```bash
# 1. Pull latest image (if not already done above)
docker pull ollama/ollama

# 2. Stop and remove old container
docker stop ollama
docker rm ollama

# 3. Run new container with same parameters
docker run -d --gpus all \
  -v ollama:/root/.ollama \
  -p 11434:11434 \
  --name ollama \
  --restart unless-stopped \
  ollama/ollama

# 4. Verify models intact
docker exec ollama ollama list
docker exec ollama nvidia-smi
```

**Note:** The `-v ollama:/root/.ollama` volume mount preserves all models across container recreations.

---

## Ollama Model Management

### List Models

```bash
docker exec ollama ollama list
```

### Pull New Model

```bash
docker exec ollama ollama pull <model>:<tag>
```

### Remove Model

```bash
docker exec ollama ollama rm <model>:<tag>
```

### Check Disk Usage

```bash
docker system df
du -sh /var/lib/docker/volumes/ollama/
```

---

## Log Management

### View Logs

```bash
# Joi API
journalctl -u joi-api -f

# Mesh worker
journalctl -u mesh-signal-worker -f

# Docker/Ollama
docker logs --tail 100 -f ollama
```

### Clear Old Logs

```bash
# Vacuum journald logs older than 7 days
sudo journalctl --vacuum-time=7d

# Or by size (keep last 500MB)
sudo journalctl --vacuum-size=500M
```

---

## Database Maintenance

### Check Database Size

```bash
ls -lh /var/lib/joi/memory.db*
```

### Vacuum (reclaim space after deletions)

```bash
# Stop service first
sudo systemctl stop joi-api

# Vacuum
sqlite3 /var/lib/joi/memory.db "VACUUM;"

# Or with SQLCipher (if encrypted)
sqlcipher /var/lib/joi/memory.db
> PRAGMA key = '<your-key>';
> VACUUM;
> .quit

# Restart
sudo systemctl start joi-api
```

---

## Backup Checklist

### Critical Files (Joi VM)

| Path | Contents |
|------|----------|
| `/etc/default/joi-api` | All secrets (HMAC, DB key) |
| `/var/lib/joi/memory.db` | Conversation history, facts |
| `/var/lib/joi/prompts/` | Per-user/group configs |
| `/var/lib/joi/policy/` | Mesh policy |
| `/var/lib/joi/knowledge/` | RAG knowledge base |
| `/etc/nebula/` | Nebula keys and config |

### Critical Files (Mesh VM)

| Path | Contents |
|------|----------|
| `/etc/default/mesh-signal-worker` | Signal account, Joi endpoint (no HMAC secret — key is pushed by Joi) |
| `/var/lib/signal-cli/` | Signal account data |
| `/etc/nebula/` | Nebula keys and config |

### Docker Volumes

```bash
# List volumes
docker volume ls

# Backup Ollama models (large!)
docker run --rm -v ollama:/data -v $(pwd):/backup alpine tar czf /backup/ollama-backup.tar.gz /data
```
