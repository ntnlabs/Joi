"""Final-review fixes (G1 to G6): back-online generation under a lock, the freeze record and the
last-alive time in one write, damage after a reminder's hand-over, the stored-marker strip list.

Standalone: python3 -I tests/test_final_fixes.py (deps from JOI_TEST_DEPS_JOI, see run_all.sh).
Server functions are taken from server.py by AST and run against stand-ins.
"""
import ast
import logging
import os
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
JOI = str(REPO / "execution" / "joi")
if os.environ.get("JOI_TEST_DEPS_JOI"):
    sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
sys.path.insert(0, JOI)
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
os.environ.pop("JOI_CURIOSITY_MODEL", None)
import memory.store as store_mod  # noqa: E402

SERVER = JOI + "/api/server.py"
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""), flush=True)


class Exit78(BaseException):
    pass


exits: List[int] = []


def fake_exit(code):
    exits.append(code)
    raise Exit78(code)


os._exit = fake_exit
LOCKED = sqlite3.OperationalError("database is locked")
DAMAGE = sqlite3.DatabaseError("database disk image is malformed")
TREE = ast.parse(open(SERVER).read())


def fn_of(name):
    return [n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name]


def load(names, ns):
    exec(compile(ast.Module(body=[f for n in names for f in fn_of(n)], type_ignores=[]), SERVER, "exec"), ns)
    return ns


# ---------------------------------------------------------------- G1
def test_g1():
    for err, label in ((LOCKED, "a lock"), (DAMAGE, "damage")):
        exits.clear()
        sent = []
        wait_depth = []

        class Queue:
            def enqueue(self, message_id, handler, is_owner, timeout):
                try:
                    return handler(SimpleNamespace(cancelled=False))
                except Exception:
                    raise

        def gen(cid, instruction, facts, _e=err):
            raise _e

        ns = {
            "Optional": Optional, "List": List, "uuid": __import__("uuid"), "os": os,
            "logger": logging.getLogger("t"), "_DB_ERRORS": store_mod.DB_ERRORS,
            "handle_db_error": store_mod.handle_db_error, "db_wait_on_lock": store_mod.db_wait_on_lock,
            "_is_locked": store_mod._is_locked,
            "memory": SimpleNamespace(has_messages_since=lambda c, s: False, get_outbox=lambda i: None),
            "message_queue": Queue(), "_generate_back_online_message": gen,
            "BACK_ONLINE_FALLBACKS": {"back_online": "FALLBACK TEXT"},
            "get_translate_lang_by_id": lambda c: None, "InboundConversation": SimpleNamespace,
            "_send_to_mesh": lambda **kw: sent.append(kw) or True, "scheduler": None,
            "_translate_text": None,
        }
        load(["_send_back_online_message"], ns)
        try:
            handed = ns["_send_back_online_message"]("+1234567890", "back_online", "say hi", [], "+1234567890")
        except Exit78:
            handed = None
        if err is LOCKED:
            check("G1: a lock during generation still delivers the fallback text",
                  handed is True and len(sent) == 1 and sent[0]["text"] == "FALLBACK TEXT" and not exits,
                  f"handed={handed} sent={len(sent)} exits={exits}")
        else:
            check("G1: damage during generation exits 78 and sends nothing", exits == [78] and not sent,
                  f"exits={exits} sent={len(sent)}")
    # the generation runs in the wait tier
    depth = []

    class Queue2:
        def enqueue(self, message_id, handler, is_owner, timeout):
            return handler(SimpleNamespace(cancelled=False))

    def gen2(cid, instruction, facts):
        depth.append(getattr(store_mod._wait_tier, "depth", 0))
        return "generated"
    ns = {
        "Optional": Optional, "List": List, "uuid": __import__("uuid"), "os": os, "logger": logging.getLogger("t"),
        "_DB_ERRORS": store_mod.DB_ERRORS, "handle_db_error": store_mod.handle_db_error,
        "db_wait_on_lock": store_mod.db_wait_on_lock, "_is_locked": store_mod._is_locked,
        "memory": SimpleNamespace(has_messages_since=lambda c, s: False, get_outbox=lambda i: None),
        "message_queue": Queue2(), "_generate_back_online_message": gen2,
        "BACK_ONLINE_FALLBACKS": {"back_online": "FALLBACK TEXT"}, "get_translate_lang_by_id": lambda c: None,
        "InboundConversation": SimpleNamespace, "_send_to_mesh": lambda **kw: True, "scheduler": None,
    }
    load(["_send_back_online_message"], ns)
    ns["_send_back_online_message"]("+1234567890", "back_online", "say hi", [], "+1234567890")
    check("G1: generation runs in the wait tier", depth == [1], str(depth))


# ---------------------------------------------------------------- G2
def test_g2():
    class Mem:
        """set_states is all or none; set_state writes at once. The first combined write meets a lock."""
        def __init__(self):
            self.d: Dict[str, str] = {}
            self.lock_next_combined = True
            self.set_state_calls = 0

        def get_state(self, k, default=None):
            return self.d.get(k, default)

        def set_state(self, k, v):
            self.set_state_calls += 1
            if self.lock_next_combined and k == "joi_last_alive_at":
                self.lock_next_combined = False
                raise LOCKED
            self.d[k] = v

        def set_states(self, values):
            if self.lock_next_combined and "joi_last_alive_at" in values:
                self.lock_next_combined = False
                raise LOCKED
            self.d.update(values)
    mem = Mem()
    mem.d["joi_last_alive_at"] = "1000"
    clock = [1000 + 200_000]
    records = []
    ns = {
        "threading": threading, "Optional": Optional, "Tuple": Tuple, "Dict": Dict, "json": __import__("json"), "logger": logging.getLogger("t"),
        "memory": mem, "_alive_lock": threading.Lock(), "_pending_lock": threading.RLock(),
        "_now_ms": lambda: clock[0], "_state_int": lambda k: int(mem.d[k]) if mem.d.get(k) else None,
        "JOI_FROZEN_AFTER_MS": 76_000, "_DOWNTIME_SEVERITY": ["clean", "reboot", "crash", "tamper"],
    }
    load(["_mark_alive", "_record_downtime"], ns)
    stop = threading.Event()
    try:
        ns["_mark_alive"](stop)
    except sqlite3.OperationalError:
        pass
    check("G2: a lock on the combined write leaves neither key changed",
          "pending_back_online" not in mem.d and mem.d["joi_last_alive_at"] == "1000", str(mem.d))
    clock[0] += 38_000
    ns["_mark_alive"](stop)
    rec = __import__("json").loads(mem.d.get("pending_back_online", "null"))
    check("G2: the next ping records the freeze once (since = the old last-alive time)",
          rec is not None and rec["since"] == 1000 and mem.d["joi_last_alive_at"] == str(clock[0]), str(mem.d))
    clock[0] += 38_000
    ns["_mark_alive"](stop)
    rec2 = __import__("json").loads(mem.d["pending_back_online"])
    check("G2: the following ping adds nothing", rec2 == rec, f"{rec} -> {rec2}")


# ---------------------------------------------------------------- G3
def test_g3():
    from api.scheduler import Scheduler
    now = datetime.now(timezone.utc).replace(microsecond=0)

    for kind in ("reminder", "note_reminder"):
        for err, want in ((DAMAGE, [78]), (LOCKED, [])):
            exits.clear()
            sent = []

            def send(**kw):
                sent.append(kw)
                return True

            class Rem:
                def get_due(self):
                    return [SimpleNamespace(id=7, conversation_id="+1234567890", title="x", due_at=now - timedelta(minutes=1),
                                            status="pending", recurrence=None, snooze_count=0)]

                def mark_fired(self, rid):
                    raise err

                def reschedule(self, *a):
                    pass

            class Notes:
                def get_notes_with_due_reminders(self, *a, **k):
                    return [SimpleNamespace(id=9, conversation_id="+1234567890", title="t", content="c",
                                            remind_at=now - timedelta(minutes=1))]
                get_due_reminders = get_notes_with_due_reminders

                def clear_remind_at(self, nid):
                    raise err

            def store_message(**kw):
                if kind == "note_reminder" or True:
                    return None
            mem = SimpleNamespace(store_message=store_message, update_translated_text=lambda *a: None,
                                  get_conversation_tz=lambda cid: "UTC", get_state=lambda k, d=None: d)
            s = Scheduler(interval_seconds=60, startup_delay=0)
            s.set_dependencies(
                memory=mem, nonce_store=None, config_push_client=None, hmac_rotator=None, membership_cache=None,
                wind_orchestrator=None, policy_manager=SimpleNamespace(is_privacy_mode=lambda: True), consolidator=None,
                check_fingerprints=lambda: [], get_wind_config=lambda: None, generate_proactive_message=lambda **k: None,
                generate_reminder_message=lambda **k: "time", send_to_mesh=send,
                run_auto_ingestion=lambda: None, cleanup_send_caches=lambda: None,
                InboundConversation=lambda type, id: SimpleNamespace(type=type, id=id), reminder_manager=Rem(),
                note_manager=Notes(), message_queue=None, translate_outbound=None, generate_alert_message=None,
                is_mesh_online=lambda: True)
            try:
                (s._check_reminders if kind == "reminder" else s._check_note_reminders)()
            except Exit78:
                pass
            except Exception as e:
                check(f"G3 {kind}: harness", False, f"{type(e).__name__}: {e}")
                continue
            what = "damage" if err is DAMAGE else "a lock"
            check(f"G3 {kind}: {what} after the hand-over -> exit {want}, one send",
                  exits == want and len(sent) == 1, f"exits={exits} sent={len(sent)}")


# ---------------------------------------------------------------- G4
def test_g4():
    ns = {}
    src = open(SERVER).read()
    tree = TREE
    node = [n for n in tree.body if isinstance(n, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id == "_STORAGE_PREFIXES" for t in n.targets)][0]
    ns = {"PROACTIVE_MARKERS": store_mod.PROACTIVE_MARKERS}
    exec(compile(ast.Module(body=[node], type_ignores=[]), SERVER, "exec"), ns)
    pref = ns["_STORAGE_PREFIXES"]
    check("G4: every proactive marker (plus a space) is a storage prefix",
          all(m + " " in pref for m in store_mod.PROACTIVE_MARKERS), str(pref))
    ns2 = {"List": List, "Dict": Dict, "_STORAGE_PREFIXES": pref}
    load(["_build_chat_messages"], ns2)
    msgs = [SimpleNamespace(content_text="[JOI-NOTE-REMINDER] A note you flagged: x", translated_text=None,
                            direction="outbound", sender_name=None, sender_id=None)]
    out = ns2["_build_chat_messages"](msgs)
    check("G4: a stored note reminder reaches the chat messages without its marker",
          out == [{"role": "assistant", "content": "A note you flagged: x"}], str(out))
    sched = open(JOI + "/api/scheduler.py").read()
    t2 = ast.parse(sched)
    bo = [n for n in t2.body if isinstance(n, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id == "_BACK_ONLINE_PREFIXES" for t in n.targets)][0]
    ns3 = {}
    exec(compile(ast.Module(body=[bo], type_ignores=[]), "s", "exec"), ns3)
    check("G4: scheduler's _BACK_ONLINE_PREFIXES are all proactive markers",
          all(v.strip() in store_mod.PROACTIVE_MARKERS and v.endswith(" ") for v in ns3["_BACK_ONLINE_PREFIXES"].values()))


test_g1()
test_g2()
test_g3()
test_g4()
print("FAILS:", fails)
sys.exit(1 if fails else 0)
