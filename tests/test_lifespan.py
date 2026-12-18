import ast, os, sys, warnings
from pathlib import Path
# fastapi + httpx (pip --target dir): argv[1] if given, else $JOI_TEST_DEPS_JOI (see run_all.sh)
_deps = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("JOI_TEST_DEPS_JOI")
if _deps:
    sys.path.insert(0, _deps)
warnings.simplefilter("error", DeprecationWarning)   # any deprecation fails the test
from contextlib import asynccontextmanager
import fastapi
from fastapi import FastAPI
from fastapi.testclient import TestClient

SERVER = str(Path(__file__).resolve().parents[1] / "execution" / "joi" / "api" / "server.py")
t = ast.parse(open(SERVER).read())
fn = [n for n in t.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_lifespan"]
assert fn, "_lifespan not found"
calls = []
ns = {"asynccontextmanager": asynccontextmanager, "FastAPI": FastAPI,
      "startup_event": lambda: calls.append("startup"), "shutdown_event": lambda: calls.append("shutdown")}
exec(compile(ast.Module(body=fn, type_ignores=[]), SERVER, "exec"), ns)
app = FastAPI(title="joi-api", version="0.1.0", lifespan=ns["_lifespan"])

@app.get("/health")
def health():
    calls.append("request")
    return {"status": "ok"}

with TestClient(app) as client:
    assert client.get("/health").json() == {"status": "ok"}
print(f"fastapi {fastapi.__version__}: order = {calls}")
assert calls == ["startup", "request", "shutdown"], calls
print("PASS: startup before requests, shutdown after, no DeprecationWarning")
