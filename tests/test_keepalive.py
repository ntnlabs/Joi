"""Joi keep-alive to mesh: ConfigPushClient.check_mesh_sync + _mesh_keepalive_loop via AST extraction."""
import ast
import logging
import os
import sqlite3
import sys
import threading
from typing import Optional
from types import SimpleNamespace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
JOI = str(REPO / "execution" / "joi")
if os.environ.get("JOI_TEST_DEPS_JOI"):  # fastapi + httpx, from pip --target (see run_all.sh)
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
sys.path.insert(0, JOI)

SERVER = JOI + "/api/server.py"
tree = ast.parse(open(SERVER).read())
want = {"ConfigPushClient": ast.ClassDef, "_mesh_keepalive_loop": ast.FunctionDef}
nodes = [n for n in tree.body if getattr(n, "name", None) in want]
consts = [n for n in tree.body if isinstance(n, ast.Assign) and any(
    isinstance(t, ast.Name) and t.id in ("MESH_KEEPALIVE_SECONDS", "_MESH_STICKY_REASONS", "_MESH_ANNOUNCED_REASONS")
    for t in n.targets)]

fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


class Resp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class FakeHTTP:
    def __init__(self, data, fail=False):
        self.data, self.fail, self.gets = data, fail, 0

    def get(self, url, timeout=None):
        self.gets += 1
        if self.fail:
            raise RuntimeError("down")
        return Resp(self.data)


def status(h, hmac=True):
    return {"status": "ok", "data": {"config_hash": h, "hmac_configured": hmac}}


def make_ns(http):
    ns = {"Optional": Optional, "threading": threading, "logger": logging.getLogger("t"),
          "_get_mesh_client": lambda: http, "PolicyManager": object,
          # Task 12: the loop also writes last-alive and keeps the mesh online state (tested in
          # test_mesh_offline.py); stubbed here
          "MESH_OFFLINE_AFTER_FAILURES": 2, "_mark_alive": lambda stop: None, "_now_ms": lambda: 0,
          "_set_mesh_offline": lambda reason: None,
          "_set_mesh_online": lambda source, now_ms=None, in_sync_stop=None: None,
          "_mesh_offline_state": lambda: (None, None, None), "MESH_BACK_WITHOUT_UP_CHECKS": 4,
          # Task 13: the owner's "I'm back" trigger (tested in test_back_online.py); stubbed here
          "_resend_thread": None, "mesh_is_online": lambda: True,
          "memory": SimpleNamespace(get_state=lambda key: ""), "_start_owner_back_online": lambda source: None,
          "_DB_ERRORS": (sqlite3.DatabaseError,)}
    exec(compile(ast.Module(body=consts + nodes, type_ignores=[]), SERVER, "exec"), ns)
    return ns


def client(ns, last_hash="H"):
    c = ns["ConfigPushClient"]("http://mesh", SimpleNamespace(get_config_hash=lambda: "H"))
    c._last_push_hash = last_hash
    return c


class FakeStop:
    """Fake Event: records wait() timeouts, sets itself after n waits."""
    def __init__(self, n):
        self.n, self.waits = n, []

    def wait(self, t):
        self.waits.append(t)
        return len(self.waits) > self.n

    def is_set(self):
        return len(self.waits) > self.n


class FakeClient:
    def __init__(self, results, push_ok=True, blocked_scheduler=False):
        self.results, self.pushes, self.checks = list(results), [], 0
        self.push_ok = push_ok

    def check_mesh_sync(self):
        self.checks += 1
        r = self.results.pop(0) if self.results else (True, "in_sync")
        if isinstance(r, Exception):
            raise r
        return r

    def push_config(self, force=False):
        self.pushes.append(force)
        if isinstance(self.push_ok, Exception):
            raise self.push_ok
        return self.push_ok, "x" * 20


def run_loop(fc, n):
    ns = make_ns(FakeHTTP(status("H")))
    ns["config_push_client"] = fc
    stop = FakeStop(n)
    ns["_mesh_keepalive_loop"](stop)
    return stop


# check_mesh_sync semantics
ns = make_ns(FakeHTTP(status("H", hmac=False)))
check("hmac_configured false -> mesh_empty", client(ns).check_mesh_sync() == (False, "mesh_empty"))
ns = make_ns(FakeHTTP(status("H")))
check("in sync", client(ns).check_mesh_sync() == (True, "in_sync"))
check("drift", client(ns, "OTHER").check_mesh_sync() == (False, "mesh_drift"))
ns = make_ns(FakeHTTP({"status": "ok", "data": {"config_hash": "H"}}))
check("old mesh without hmac_configured field is not empty", client(ns).check_mesh_sync() == (True, "in_sync"))
ns = make_ns(FakeHTTP(None, fail=True))
check("unreachable", client(ns).check_mesh_sync() == (False, "mesh_unreachable"))

# loop
check("interval constant is 38", make_ns(FakeHTTP(None))["MESH_KEEPALIVE_SECONDS"] == 38)
fc = FakeClient([])
stop = run_loop(fc, 3)
check("test_pings_every_38s_independent_of_scheduler", stop.waits == [38, 38, 38, 38] and fc.checks == 3,
      f"waits={stop.waits} checks={fc.checks}")
# scheduler blocked: the loop never touches a scheduler; the global is absent from the namespace
loop_fn = [n for n in nodes if n.name == "_mesh_keepalive_loop"][0]
names = {x.id for x in ast.walk(loop_fn) if isinstance(x, ast.Name)}
check("loop has no scheduler dependency", not any("sched" in n.lower() for n in names), str(names))

fc = FakeClient([RuntimeError("boom"), (False, "mesh_unreachable"), (True, "in_sync")])
run_loop(fc, 3)
check("test_failure_does_not_stop_loop", fc.checks == 3 and fc.pushes == [])

fc = FakeClient([(False, "mesh_empty")], push_ok=RuntimeError("push boom"))
run_loop(fc, 2)
check("push exception does not kill loop; retry next interval only", fc.checks == 2 and fc.pushes == [True])

fc = FakeClient([(False, "mesh_empty")], push_ok=False)
run_loop(fc, 3)
check("failed push: no tight loop (one push per tick)", fc.checks == 3 and fc.pushes == [True])

fc = FakeClient([])
real = threading.Event()
real.set()
ns = make_ns(FakeHTTP(status("H")))
ns["config_push_client"] = fc
ns["_mesh_keepalive_loop"](real)
check("test_stops_on_shutdown (set before start: no ping)", fc.checks == 0)

fc = FakeClient([(False, "mesh_empty")])
run_loop(fc, 1)
check("test_keyless_mesh_gets_config_pushed", fc.pushes == [True])
fc = FakeClient([(False, "mesh_drift")])
run_loop(fc, 1)
check("drift gets config pushed", fc.pushes == [True])
fc = FakeClient([(True, "in_sync")])
run_loop(fc, 2)
check("test_in_sync_mesh_not_pushed", fc.pushes == [])

print("FAILURES:", fails)
raise SystemExit(fails)
