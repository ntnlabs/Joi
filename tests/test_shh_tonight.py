"""Run _handle_wind_snooze_command from server.py with a fixed clock and a stub orchestrator."""
import ast
import re
from datetime import datetime as real_datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from zoneinfo import ZoneInfo

SERVER = str(Path(__file__).resolve().parents[1] / "execution" / "joi" / "api" / "server.py")
src = open(SERVER).read()
tree = ast.parse(src)
wanted = {"_handle_wind_snooze_command", "_format_duration_label"}
nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
regexes = [n for n in tree.body if isinstance(n, ast.Assign)
           and any(isinstance(t, ast.Name) and (t.id.startswith("_DURATION_") or t.id in ("_SNOOZE_TRIGGER", "_SNOOZE_CLEAR")) for t in n.targets)]
assert len(nodes) == 2 and regexes

TZ = ZoneInfo("Europe/Bratislava")


def run(text, local_now, quiet_end_minutes):
    fixed = local_now.replace(tzinfo=TZ)

    class FakeDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    snoozed = {}
    orch = SimpleNamespace(
        config=SimpleNamespace(quiet_hours_end=quiet_end_minutes),
        snooze=lambda cid, until: snoozed.update(until=until),
        clear_snooze=lambda cid: None,
    )
    ns = {"re": re, "datetime": FakeDatetime, "timedelta": timedelta, "timezone": timezone,
          "Optional": Optional, "wind_orchestrator": orch, "_get_tz": lambda cid: TZ}
    exec(compile(ast.Module(body=regexes + nodes, type_ignores=[]), SERVER, "exec"), ns)
    try:
        reply = ns["_handle_wind_snooze_command"](text, "+1234567890")
    except Exception as e:
        return f"ERROR {type(e).__name__}: {e}", None
    until = snoozed.get("until")
    return reply, until.astimezone(TZ).strftime("%a %H:%M") if until else None


cases = [
    ("shh tonight at 22:00, quiet ends 07:00", "shh tonight", real_datetime(2026, 11, 22, 22, 0), 420, "Mon 07:00"),
    ("shh tonight at 05:00, quiet ends 07:00", "shh tonight", real_datetime(2026, 11, 23, 5, 0), 420, "Mon 07:00"),
    ("shh tonight, quiet ends 07:30", "shh tonight", real_datetime(2026, 11, 22, 22, 0), 450, "Mon 07:30"),
    ("plain shh (4 h default)", "shh", real_datetime(2026, 11, 22, 15, 0), 420, "Sun 19:00"),
    ("shh 2h", "shh 2h", real_datetime(2026, 11, 22, 15, 0), 420, "Sun 17:00"),
]
bad = 0
for name, text, now, qe, want in cases:
    reply, got = run(text, now, qe)
    ok = got == want
    bad += not ok
    print(f"{'ok ' if ok else 'BAD'} {name:40} -> until {got}  ({reply})")
raise SystemExit(bad)
