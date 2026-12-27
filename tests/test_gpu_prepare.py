"""joi-gpu-prepare: boot wait/refresh/restart script, run for real against stub nvidia-smi/docker/systemctl/nvidia-ctk."""
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
SCRIPT = str(REPO / "execution" / "joi" / "scripts" / "joi-gpu-prepare")

STUB = r'''#!/usr/bin/env python3
import json, os, sys, time
d = os.environ["STUB_DIR"]
name = os.path.basename(sys.argv[0])
args = " ".join(sys.argv[1:])
now = time.time()
with open(d + "/calls.log", "a") as f:
    f.write(f"{now:.3f} {name} {args}\n")
sc = json.load(open(d + "/scenario.json"))


def out(text, rc=0):
    sys.stdout.write(text)
    sys.stdout.flush()
    sys.exit(rc)


if name == "nvidia-smi":
    st = d + "/first_call"
    if not os.path.exists(st):
        open(st, "w").write(repr(now))
    el = now - float(open(st).read())
    row = None
    for r in sc["timeline"]:
        if r[0] <= el:
            row = r
    _, text, rc, slp = row
    if slp:
        time.sleep(slp)  # one process: timeout kills the only pipe writer
    out(text, rc)
elif name == "docker":
    if sys.argv[1:3] == ["restart", "ollama"]:
        out("ollama\n", sc.get("docker_restart_rc", 0))
    if sys.argv[1:5] == ["exec", "ollama", "nvidia-smi", "-L"]:
        text, rc, *slp = sc["docker_exec"]
        if slp and slp[0]:
            time.sleep(slp[0])  # one process: timeout kills the only pipe writer
        out(text, rc)
elif name == "systemctl":
    if sys.argv[1] == "cat":
        out("", sc.get("systemctl_cat_rc", 0))
    if sys.argv[1] == "restart":
        out("", sc.get("refresh_rc", 0))
elif name == "nvidia-ctk":
    if sys.argv[1:3] == ["cdi", "list"]:
        out(sc["cdi_list"])
    if sys.argv[1:3] == ["cdi", "generate"]:
        out("", sc.get("refresh_rc", 0))
sys.exit(97)
'''

U1 = "GPU-00000000-0000-0000-0000-000000000001"
U2 = "GPU-00000000-0000-0000-0000-000000000002"
L1 = f"GPU 0: NVIDIA GeForce GTX 1650 (UUID: {U1})\n"
L2 = f"GPU 1: NVIDIA GeForce RTX 3080 (UUID: {U2})\n"
TWO, ONE = L1 + L2, L1
ERRLINE = "Unable to determine the device handle for GPU1: 0000:00:00.0: Unknown Error\n"
CDI2 = f"INFO Found 4 CDI devices\nnvidia.com/gpu=0\nnvidia.com/gpu={U1}\nnvidia.com/gpu={U2}\nnvidia.com/gpu=all\n"
CDI1 = f"INFO Found 2 CDI devices\nnvidia.com/gpu=0\nnvidia.com/gpu={U1}\nnvidia.com/gpu=all\n"

fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info!r})" if info and not ok else ""))


def base(**kw):
    sc = {"timeline": [[0, TWO, 0, 0]], "docker_exec": [TWO, 0], "cdi_list": CDI2}
    sc.update(kw)
    return sc


def run(sc, env=None, args=()):
    d = tempfile.mkdtemp(prefix="joi-gpu-test-")
    try:
        bindir = d + "/bin"
        os.mkdir(bindir)
        for n in ("nvidia-smi", "docker", "systemctl", "nvidia-ctk"):
            p = f"{bindir}/{n}"
            open(p, "w").write(STUB)
            os.chmod(p, 0o755)
        json.dump(sc, open(d + "/scenario.json", "w"))
        e = {"PATH": bindir + ":/usr/bin:/bin", "STUB_DIR": d,
             "JOI_GPU_COUNT": "2", "JOI_GPU_WAIT_SECONDS": "4",
             "JOI_GPU_STABLE_SECONDS": "1", "JOI_GPU_POLL_SECONDS": "1"}
        e.update(env or {})
        t = time.time()
        try:
            p = subprocess.run([SCRIPT, *args], env=e, capture_output=True, text=True, timeout=120)
            rc_, out_ = p.returncode, p.stdout + p.stderr
        except FileNotFoundError:  # script missing: report as a failed run, not a crash
            rc_, out_ = 127, "script not found"
        secs = time.time() - t
        calls = []
        if os.path.exists(d + "/calls.log"):
            for ln in open(d + "/calls.log"):
                ts, name, *rest = ln.rstrip("\n").split(" ", 2)
                calls.append((float(ts), name, rest[0] if rest else ""))
        return rc_, out_, calls, secs
    finally:
        shutil.rmtree(d, ignore_errors=True)


def times(calls, name, args):
    return [t for t, n, a in calls if n == name and a == args]


def polls(calls):
    return times(calls, "nvidia-smi", "-L")


def refreshed(calls):
    return bool(times(calls, "systemctl", "restart nvidia-cdi-refresh.service"))


def restarted(calls):
    return bool(times(calls, "docker", "restart ollama"))


def execed(calls):
    return bool(times(calls, "docker", "exec ollama nvidia-smi -L"))


# help
rc, out, calls, _ = run(base(), args=("--help",))
check("help: man page, exit 0, nothing run",
      rc == 0 and all(s in out for s in ("NAME", "SYNOPSIS", "DESCRIPTION", "ENVIRONMENT", "EXIT STATUS", "EXAMPLES")) and calls == [])

# bad config
rc, out, calls, _ = run(base(), env={"JOI_GPU_COUNT": "two"})
check("bad config: COUNT=two -> exit 2, nothing run", rc == 2 and calls == [])
rcs, anycalls = set(), []
for env in ({"JOI_GPU_COUNT": "-1"}, {"JOI_GPU_WAIT_SECONDS": "0"}, {"JOI_GPU_WAIT_SECONDS": "999"},
            {"JOI_GPU_COUNT": "9"}, {"JOI_GPU_STABLE_SECONDS": "121"}, {"JOI_GPU_POLL_SECONDS": "31"}):
    r, _, c, _ = run(base(), env=env)
    rcs.add(r)
    anycalls += c
check("bad config: COUNT=-1 / WAIT=0 / WAIT=999 / out of range -> exit 2, nothing run", rcs == {2} and anycalls == [])
rc, out, calls, _ = run(base(), args=("extra",))
check("bad usage: argument -> exit 2, nothing run", rc == 2 and calls == [])

# count 0
rc, out, calls, _ = run(base(), env={"JOI_GPU_COUNT": "0"})
check("count0: no wait, refresh, docker restart, no exec",
      rc == 0 and not polls(calls) and refreshed(calls) and restarted(calls) and not execed(calls), out)
rc, out, calls, _ = run(base(), env={"JOI_GPU_COUNT": ""})
check("empty COUNT counts as default 0", rc == 0 and not polls(calls) and restarted(calls), out)
rc, out, calls, _ = run(base(cdi_list="", refresh_rc=1), env={"JOI_GPU_COUNT": "0"})
check("count0: failed refresh is only a warning", rc == 0 and restarted(calls), out)

# both present
rc, out, calls, _ = run(base())
p, r = polls(calls), times(calls, "systemctl", "restart nvidia-cdi-refresh.service")
cl, dr, de = times(calls, "nvidia-ctk", "cdi list"), times(calls, "docker", "restart ollama"), times(calls, "docker", "exec ollama nvidia-smi -L")
order_ok = len(p) >= 2 and r and cl and dr and de and p[-1] < r[0] < cl[0] < dr[0] < de[0]
check("both_present: order poll>=2 -> refresh -> cdi list -> docker restart ollama -> exec check", rc == 0 and bool(order_ok), out)
check("ready line names the GPUs", "ready: 2 GPUs (NVIDIA GeForce GTX 1650, NVIDIA GeForce RTX 3080) stable for 1 s" in out, out)

# late dock
rc, out, calls, _ = run(base(timeline=[[0, ONE, 0, 0], [2, TWO, 0, 0]]))
t0 = (polls(calls) or [0])[0]
t_two = min([t for t in polls(calls) if t >= t0 + 2] or [1e18])
check("late_dock: 1 GPU until t=2, then 2 -> ready, restart only after >=1 s with 2 GPUs",
      rc == 0 and restarted(calls) and times(calls, "docker", "restart ollama")[0] >= t_two + 1, out)

# flapping
rc, out, calls, _ = run(base(timeline=[[0, TWO, 0, 0], [1, ONE, 0, 0], [3, TWO, 0, 0]]),
                        env={"JOI_GPU_STABLE_SECONDS": "2", "JOI_GPU_WAIT_SECONDS": "8"})
t0 = (polls(calls) or [0])[0]
check("flapping: 2 GPUs, 1 at t=1..3, 2 from 3 (STABLE=2, WAIT=8) -> ready after t>=5",
      rc == 0 and restarted(calls) and times(calls, "docker", "restart ollama")[0] >= t0 + 5, out)

# flap never stable
tl = [[i, TWO if i % 2 == 0 else ONE, 0, 0] for i in range(8)]
rc, out, calls, _ = run(base(timeline=tl), env={"JOI_GPU_STABLE_SECONDS": "2", "JOI_GPU_WAIT_SECONDS": "5"})
check("flap_never_stable: alternating each second (STABLE=2, WAIT=5) -> exit 1, no refresh, no restart",
      rc == 1 and not refreshed(calls) and not restarted(calls), out)

# never appears
rc, out, calls, secs = run(base(timeline=[[0, ONE, 0, 0]]), env={"JOI_GPU_WAIT_SECONDS": "3"})
check("never_appears: 1 GPU of 2 (WAIT=3) -> exit 1 in < 6 s, log says expected 2, found 1",
      rc == 1 and secs < 6 and "expected 2, found 1" in out, f"{secs:.1f}s {out!r}")

# error line
rc, out, calls, _ = run(base(timeline=[[0, TWO + ERRLINE, 0, 0]]), env={"JOI_GPU_WAIT_SECONDS": "3"})
check("error_line: 2 GPUs + 'Unknown Error' line -> exit 1", rc == 1 and not restarted(calls), out)

# nonzero exit of nvidia-smi
rc, out, calls, _ = run(base(timeline=[[0, TWO, 9, 0]]), env={"JOI_GPU_WAIT_SECONDS": "3"})
check("smi_rc: listing fine but nvidia-smi exits 9 -> exit 1", rc == 1 and not restarted(calls), out)

# hang
rc, out, calls, secs = run(base(timeline=[[0, "", 0, 30]]), env={"JOI_GPU_WAIT_SECONDS": "3"})
check("hang: nvidia-smi sleeps 30 s (WAIT=3) -> exit 1 in < 16 s", rc == 1 and secs < 16, f"{secs:.1f}s")

# no refresh unit
rc, out, calls, _ = run(base(systemctl_cat_rc=1))
check("no_refresh_unit: systemctl cat fails -> nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml, exit 0",
      rc == 0 and bool(times(calls, "nvidia-ctk", "cdi generate --output=/var/run/cdi/nvidia.yaml")) and not refreshed(calls), out)

# stale list
rc, out, calls, _ = run(base(cdi_list=CDI1))
check("stale_list: cdi list has 1 GPU- entry -> exit 1, no docker restart", rc == 1 and not restarted(calls), out)

# refresh failure with count>0
rc, out, calls, _ = run(base(refresh_rc=1))
check("refresh_fails: count>0 -> exit 1, no docker restart", rc == 1 and not restarted(calls), out)

# docker restart fails
rc, out, calls, _ = run(base(docker_restart_rc=1))
check("docker_restart_fails -> exit 1, no exec", rc == 1 and not execed(calls), out)

# container missing GPU
rc, out, calls, _ = run(base(docker_exec=[ONE, 0]))
check("container_missing_gpu: exec lists 1 of 2 -> exit 1", rc == 1 and execed(calls), out)

# container hang
rc, out, calls, secs = run(base(docker_exec=["", 0, 30]))
check("container_hang: docker exec sleeps 30 s -> exit 1 in < 16 s, giving up line",
      rc == 1 and secs < 16 and "giving up" in out, f"{secs:.1f}s")

# container error
rc, out, calls, _ = run(base(docker_exec=[TWO, 1]))
check("container_exec_rc: exec exits 1 -> exit 1", rc == 1, out)

# no uuid in logs (all scenarios above hit this on the success path too)
rc, out, calls, _ = run(base())
check("logs: no UUID in output", "GPU-0000" not in out and "joi-gpu-prepare:" in out)
rc, out, calls, _ = run(base(timeline=[[0, TWO + ERRLINE, 0, 0]]), env={"JOI_GPU_WAIT_SECONDS": "2"})
check("logs: no UUID in output on give-up", rc == 1 and "giving up" in out and "GPU-0000" not in out)

# give-up reasons
rc, out, calls, _ = run(base(timeline=[[0, "", 0, 30]]), env={"JOI_GPU_WAIT_SECONDS": "3"})
check("reason: hung nvidia-smi -> 'timed out'", rc == 1 and "timed out" in out and "GPU-0000" not in out, out)
bad = f"Unable to determine the device handle for {U2}: Unknown Error\n"
rc, out, calls, _ = run(base(timeline=[[0, TWO + bad, 0, 0]]), env={"JOI_GPU_WAIT_SECONDS": "2"})
check("reason: error line logged masked, no UUID",
      rc == 1 and "error line: Unable to determine the device handle for GPU-...: Unknown Error" in out and "GPU-0000" not in out, out)
rc, out, calls, _ = run(base(timeline=[[0, TWO, 3, 0]]), env={"JOI_GPU_WAIT_SECONDS": "2"})
check("reason: nvidia-smi exit 3", rc == 1 and "nvidia-smi exit 3" in out, out)
rc, out, calls, _ = run(base(), env={"JOI_GPU_STABLE_SECONDS": "10", "JOI_GPU_WAIT_SECONDS": "2"})
check("reason: healthy but not stable at deadline -> 'healthy for' ... 'needs'",
      rc == 1 and "healthy for" in out and "needs 10 s" in out and "expected 2, found 2" in out, out)
rc, out, calls, _ = run(base(docker_exec=["", 0, 30]))
check("reason: container hang -> 'timed out'", rc == 1 and "timed out" in out, out)
rc, out, calls, _ = run(base(), env={"JOI_GPU_COUNT": "0"})
check("count0: logs the 'not waiting' line", "not waiting for GPUs" in out, out)

print("FAILURES:", fails)
raise SystemExit(1 if fails else 0)
