"""Inbound dedupe key, summary/mining filters and two log-privacy fixes (Task 17)."""
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
# Mesh and Joi both have a top-level "config" module, so the Joi half runs in a child process ("joi" argument)
JOI_HALF = len(sys.argv) > 1 and sys.argv[1] == "joi"
if not JOI_HALF:
    sys.path[:0] = [str(REPO / "execution" / "mesh" / "proxy"), str(REPO / "execution")]
    if os.environ.get("JOI_TEST_DEPS_MESH"):
        sys.path.insert(0, os.environ["JOI_TEST_DEPS_MESH"])
fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""))


PEER = "+1234567890"
GROUP = "abcdEFGHijklMNOPqrstUVWXyz0123456789abcdefg="


def data_env(ts, group=None, uuid="uuid-1", text="hi"):
    dm = {"message": text}
    if group:
        dm["groupInfo"] = {"groupId": group}
    return {"envelope": {"sourceNumber": PEER, "sourceUuid": uuid, "timestamp": ts, "dataMessage": dm}}


if not JOI_HALF:
    # ---------- 1. mesh: dedupe key ----------
    import signal_worker as sw  # noqa: E402


    def admitted(cache, raw):
        payload = sw._normalize_signal_message(raw, bot_account="+1000000000")
        key = sw._inbound_dedupe_key(raw) or payload["message_id"]
        return cache.check_and_add(key)


    def test_cached_reemission_deduped():
        cache = sw.MessageDedupeCache()
        first = admitted(cache, data_env(1700000000001))
        again = admitted(cache, data_env(1700000000001))  # signal-cli re-emits: no serverGuid, new random id
        grp1 = admitted(cache, data_env(1700000000002, group=GROUP))
        grp2 = admitted(cache, data_env(1700000000002, group=GROUP))
        check("first delivery admitted", first)
        check("cached re-emission dropped", not again)
        check("group re-emission dropped", grp1 and not grp2)


    def test_distinct_messages_not_deduped():
        cache = sw.MessageDedupeCache()
        results = [
            admitted(cache, data_env(1700000000001)),
            admitted(cache, data_env(1700000000002)),                   # other timestamp
            admitted(cache, data_env(1700000000001, uuid="uuid-2")),    # other sender
            admitted(cache, data_env(1700000000001, group=GROUP)),      # same ts, group instead of direct
        ]
        check("distinct messages all admitted", all(results), str(results))
        receipt = {"envelope": {"sourceNumber": PEER, "sourceUuid": "uuid-1", "timestamp": 1700000000001,
                                "receiptMessage": {"type": "DELIVERY", "timestamps": [1]}}}
        typing = {"envelope": {"sourceNumber": PEER, "sourceUuid": "uuid-1", "timestamp": 1700000000001,
                               "typingMessage": {"action": "STARTED"}}}
        check("receipt and typing have no data key", sw._inbound_dedupe_key(receipt) is None
              and sw._inbound_dedupe_key(typing) is None)
        check("no timestamp -> no key", sw._inbound_dedupe_key({"envelope": {"sourceUuid": "u", "dataMessage": {"message": "x"}}}) is None)


    test_cached_reemission_deduped()
    test_distinct_messages_not_deduped()

    # ---------- 2. mesh: signal-cli exception text is not logged ----------
    records = []


    class Grab(logging.Handler):
        def emit(self, record):
            records.append(record)


    h = Grab()
    sw.logger.addHandler(h)
    sw.logger.setLevel(logging.DEBUG)
    for typ in ("UntrustedIdentityException", "ProtocolException"):
        sw._normalize_signal_message({"exception": {"type": typ, "message": f"failed for {PEER}"}})
    sw.logger.removeHandler(h)
    dump = " ".join(str(r.getMessage()) + str(r.__dict__) for r in records)
    check("exception logs written", len(records) == 2)
    check("exception text with phone number not logged", PEER not in dump and "failed for" not in dump)
    check("exception type still logged", "UntrustedIdentityException" in dump and "ProtocolException" in dump)


# ---------- 3. Joi: shared tuple, summary and mining filters ----------
if not JOI_HALF:
    import subprocess
    child = subprocess.run([sys.executable, "-I", __file__, "joi"])
    fails += child.returncode != 0
    print(f"\n{'FAILED: ' + str(fails) if fails else 'all passed'}")
    sys.exit(1 if fails else 0)
sys.path.insert(0, str(REPO / "execution" / "joi"))
if os.environ.get("JOI_TEST_DEPS_JOI"):
    sys.path.insert(1, os.environ["JOI_TEST_DEPS_JOI"])
os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
try:
    from memory.store import PROACTIVE_MARKERS  # noqa: E402
except ImportError as exc:
    print(f"BAD import: {exc}")
    PROACTIVE_MARKERS = None
check("shared tuple exists", PROACTIVE_MARKERS is not None)
MARKS = ("[JOI-WIND]", "[JOI-REMINDER]", "[JOI-BACK]", "[JOI-NOTICE]", "[JOI-ALERT]", "[JOI-WAKEUP]", "[JOI-NOTE-REMINDER]")


def msg(i, text, direction="outbound"):
    return SimpleNamespace(content_text=text, direction=direction, timestamp=1000 + i, conversation_id=PEER, message_id=str(i))


def test_alert_and_wakeup_skipped_in_summaries_and_mining():
    from memory.consolidation import MemoryConsolidator
    from wind.orchestrator import WindOrchestrator

    for mark in MARKS:
        # summaries: nothing but this notice -> nothing left to summarize, LLM never reached
        cons = object.__new__(MemoryConsolidator)
        try:
            out = cons.summarize_messages([msg(1, f"{mark} text")], store=False)
            ok = out is None
        except Exception as e:  # filter missed it and the code went on to the LLM
            ok, out = False, repr(e)
        check(f"summary skips {mark}", ok, str(out))

        # mining: 4 real messages + the notice are fewer than 5 -> state marked, no LLM
        calls = []
        orch = object.__new__(WindOrchestrator)
        orch.state_manager = SimpleNamespace(update_state=lambda cid, **kw: calls.append(kw))
        msgs = [msg(i, f"hello {i}", "inbound") for i in range(4)] + [msg(9, f"{mark} text")]
        try:
            orch._mine_tension_from_messages(msgs, PEER, None)
            ok = len(calls) == 1
        except Exception as e:
            ok = False
        check(f"mining skips {mark}", ok)


if PROACTIVE_MARKERS is not None:
    check("shared tuple has all seven", set(MARKS) <= set(PROACTIVE_MARKERS))
    test_alert_and_wakeup_skipped_in_summaries_and_mining()

# ---------- 4. Joi: reminder logs carry no title and a redacted id in privacy mode ----------
if PROACTIVE_MARKERS is not None:
    import api.scheduler as sched_mod  # noqa: E402
    lines = []

    class Grab2(logging.Handler):
        def emit(self, record):
            lines.append(record)

    h2 = Grab2()
    sched_mod.logger.addHandler(h2)
    sched_mod.logger.setLevel(logging.DEBUG)
    TITLE = "Secret dentist visit"
    for privacy in (True, False):
        lines.clear()
        s = object.__new__(sched_mod.Scheduler)
        s._policy_manager = SimpleNamespace(is_privacy_mode=lambda p=privacy: p, get_owner_id=lambda: PEER)
        s._mesh_offline = lambda: False
        s._send_to_mesh = lambda **kw: True
        s._late_label = lambda kind, at, cid, tick: ("", "10:00", 0)
        s._memory = SimpleNamespace(store_message=lambda **kw: None, update_translated_text=lambda *a: None)
        s._wind_orchestrator = None
        s._InboundConversation = lambda type, id: SimpleNamespace(type=type, id=id)
        due = SimpleNamespace(id=5, title=TITLE, conversation_id=PEER, message="take pills", content=TITLE,
                              remind_at=None, due_at=None, recurrence=None, interval=None)
        s._note_manager = SimpleNamespace(get_due_reminders=lambda: [SimpleNamespace(
            id=7, title=TITLE, content="body", conversation_id=PEER, remind_at=0)], clear_remind_at=lambda n: None)
        try:
            s._check_note_reminders()
        except Exception as e:
            print(f"note reminder run: {type(e).__name__}: {e}")
        sent = [r for r in lines if getattr(r, "action", "") == "note_reminder_sent"]
        check(f"note reminder logged (privacy={privacy})", len(sent) == 1)
        if sent:
            cid = sent[0].conversation_id
            check(f"note reminder id (privacy={privacy})", cid == ("+***7890" if privacy else PEER), cid)
            check("no title in note log", TITLE not in str(sent[0].__dict__))
    sched_mod.logger.removeHandler(h2)

    src = (REPO / "execution/joi/api/scheduler.py").read_text()
    i = src.index('logger.info("Reminder sent"')
    block = src[i:src.index("})", i)]
    check("Reminder sent log has no title", "title" not in block)
    check("Reminder sent log redacts id", "self._log_convo(reminder.conversation_id)" in block)
    check("redaction helper matches project format", sched_mod._redact_convo_id(GROUP) == "[GRP:abcd...]")

print(f"\n{'FAILED: ' + str(fails) if fails else 'all passed'}")
sys.exit(1 if fails else 0)
