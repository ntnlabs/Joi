"""Check the tamper deadline setting and that dedupe sees the whole topic queue."""
import importlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
JOI = str(REPO / "execution" / "joi")
sys.path.insert(0, JOI)
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


# ---------- 1. JOI_TAMPER_ALERT_DEADLINE_SECONDS ----------
import api.scheduler as sched  # noqa: E402
cases = [(None, 2.0), ("1", 1.0), ("5", 5.0), ("3.5", 3.5), ("0.5", 2.0), ("6", 2.0),
         ("abc", 2.0), ("", 2.0), ("nan", 2.0), ("inf", 2.0), ("-3", 2.0)]
for raw, want in cases:
    if raw is None:
        os.environ.pop("JOI_TAMPER_ALERT_DEADLINE_SECONDS", None)
    else:
        os.environ["JOI_TAMPER_ALERT_DEADLINE_SECONDS"] = raw
    got = sched._tamper_alert_deadline()
    check(f"deadline {raw!r:7} -> {got}", got == want)
os.environ.pop("JOI_TAMPER_ALERT_DEADLINE_SECONDS", None)

# ---------- 2. get_all_pending_topics vs get_pending_topics ----------
import memory.store as store_mod  # noqa: E402
from wind.topics import TopicManager  # noqa: E402
from wind.orchestrator import WindOrchestrator  # noqa: E402

create = re.search(r"CREATE TABLE IF NOT EXISTS pending_topics \(.*?\);", store_mod.SCHEMA_SQL, re.S).group(0)
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.execute(create)
tm = TopicManager(lambda: conn)
now = datetime.now(timezone.utc)
CID = "+1234567890"


def add(title, priority, status="pending", due=None, expires=None, ttype="tension"):
    conn.execute(
        "INSERT INTO pending_topics (conversation_id, topic_type, title, content, priority, status, created_at, due_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (CID, ttype, title, f"about {title}", priority, status, now.isoformat(),
         due.isoformat() if due else None, expires.isoformat() if expires else None))


for i in range(20):
    add(f"mined topic {i}", 40)
for i in range(5):
    add(f"followup {i}", 60, ttype="followup")
add("waiting out retry delay", 40, due=now + timedelta(hours=6))
add("expired", 40, expires=now - timedelta(days=1))
add("dismissed", 40, status="dismissed")
conn.commit()

old = tm.get_pending_topics(CID)
new = tm.get_all_pending_topics(CID)
titles = {t.title for t in new}
check("old query still limited to 10", len(old) == 10)
check("whole queue: 26 topics (20 mined + 5 followups + 1 in retry delay)", len(new) == 26, str(len(new)))
check("includes the topic waiting out a retry delay", "waiting out retry delay" in titles)
check("excludes expired and dismissed", "expired" not in titles and "dismissed" not in titles)

# ---------- 3. dedupe can now merge a topic the old limit never showed ----------
by_title = {t.title: t.id for t in new}
keep, dup = by_title["mined topic 0"], by_title["mined topic 19"]   # topic 19 sorts last: outside the old 10
seen_ids = []


def generate(prompt, model=None):
    seen_ids.extend(int(m) for m in re.findall(r"\[(\d+):", prompt))
    return SimpleNamespace(error=None, text=json.dumps([{
        "keep": keep, "dismiss": [dup], "merged_title": "merged topic",
        "merged_content": "merged", "reason": "same thread"}]))


fake_self = SimpleNamespace(topic_manager=tm, _llm_client=SimpleNamespace(generate=generate), _curiosity_model="joi-curiosity")
WindOrchestrator._deduplicate_topics(fake_self, CID)
status = conn.execute("SELECT status FROM pending_topics WHERE id = ?", (dup,)).fetchone()[0]
check("dedupe prompt listed the whole queue", len(seen_ids) == 26, f"{len(seen_ids)} topics shown")
check("topic beyond the old limit of 10 got merged away", status != "pending", f"status={status}")

print("FAILURES:", fails)
raise SystemExit(fails)
