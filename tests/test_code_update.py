"""Run _read_git_head and _check_code_update from server.py against stubs."""
import ast
import tempfile
import time
from pathlib import Path
from typing import Optional

SERVER = Path(__file__).resolve().parents[1] / "execution" / "joi" / "api" / "server.py"
tree = ast.parse(SERVER.read_text())
funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {"_read_git_head", "_check_code_update"}]
assert len(funcs) == 2


class Mem:
    def __init__(self):
        self.state = {}

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def set_state(self, key, value):
        self.state[key] = value

    def add_alert(self, kind, detail=None, conversation_id=None):
        self.state.setdefault('_alerts', []).append(kind)
        return len(self.state['_alerts'])


logs = []


class Log:
    def info(self, msg, extra=None):
        logs.append(("info", msg, extra))

    def warning(self, msg, extra=None):
        logs.append(("warning", msg, extra))


ns = {"Path": Path, "Optional": Optional, "time": time, "logger": Log(), "memory": Mem()}
exec(compile(ast.Module(body=funcs, type_ignores=[]), str(SERVER), "exec"), ns)
check = ns["_check_code_update"]

a, b = "a" * 40, "b" * 40
repo = Path(tempfile.mkdtemp()) / "r"
(repo / ".git/refs/heads").mkdir(parents=True)
(repo / ".git/HEAD").write_text("ref: refs/heads/main\n")
(repo / ".git/refs/heads/main").write_text(a + "\n")
ns["REPO_ROOT"] = repo
mem = ns["memory"]

steps = [
    ("first start", None),
    ("restart, same code", None),
    ("after git pull", b),
    ("manual 'manual' then restart", "manual"),
]
for label, action in steps:
    if action == b:
        (repo / ".git/refs/heads/main").write_text(b + "\n")
    elif action == "manual":
        mem.state["code_commit"] = "manual"
        mem.state.pop("code_updated_at", None)
    logs.clear()
    check()
    lines = [f"{lvl}: {msg} {extra}" for lvl, msg, extra in logs]
    print(f"{label:30} -> {len(logs)} line(s): {lines}  updated_at={'set' if 'code_updated_at' in mem.state else 'none'}")

ns["REPO_ROOT"] = repo.parent / "missing"
logs.clear()
check()
print(f"{'no .git':30} -> {[(l[0], l[1]) for l in logs]}")

# Task 13: the update reaches the owner as a fact line of her "I'm back", never as an alert
alerts = mem.state.get("_alerts", [])
print(f"{'alerts added':30} -> {alerts}")
assert not alerts, f"code_update alert added: {alerts}"
