"""Who gets "I was offline": addressed group messages and dropped forwards (Task 16).

Two halves, each in its own interpreter (mesh and Joi pin different httpx versions); without an
argument the script runs both ("mesh" or "joi" runs one):

  mesh  MeshPolicy.missed_conversation, the backlog rule (_drop_if_backlog), mesh's copy of Joi's
        "addressed by name" rule against Joi's own (AST from server.py), the real forwarder
        (_forward_sync, forward_to_joi) with the worker's hooks, the lifecycle "missed" push
        through the real StatusNotifier and /config/sync route, the merge into "up", the
        staleness flush and the bound. Fake Joi (post_to_joi stand-in), fake HTTP client.
  joi   the lifecycle route and the "missed" handling from server.py via AST, with the real
        _send_back_online_message and MemoryStore state on in-memory SQLite (real CREATE TABLEs);
        fake LLM generation, message queue and mesh hand-off.
"""
import ast
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]  # tests/ sits at the repo root
MESH_DIR = str(REPO / "execution" / "mesh" / "proxy")
JOI = str(REPO / "execution" / "joi")
SERVER = JOI + "/api/server.py"

fails = 0


def check(name, ok, info=""):
    global fails
    fails += not ok
    print(f"{'ok ' if ok else 'BAD'} {name}" + (f"  ({info})" if info else ""), flush=True)


def wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


SECRET_TEXT = "very private message text 4711"
ACCOUNT = "+1000000000"  # mesh's own number
OWNER = "+1234567890"  # owner, allowed DM sender, participant of both groups
FRIEND = "+1234567891"  # allowed DM sender, participant of GROUP
FRIEND2 = "+1234567892"  # allowed DM sender
OUTSIDER = "+1234567893"  # writes in GROUP, not a participant (store_only)
STRANGER = "+1234567899"  # not allowed anywhere
GROUP = "R1JPVVBpZGFiY2RlZmdoaWprbG1ub3A="  # names ["Joi"]
GROUP2 = "R1JPVVAyaWRhYmNkZWZnaGlqa2xtbm9w"  # its own name "Ava"
IDS = (ACCOUNT, OWNER, FRIEND, FRIEND2, OUTSIDER, STRANGER, GROUP, GROUP2)


# ======================================================================================
# mesh
# ======================================================================================

def mesh_main():
    global fails
    sys.path[:0] = [MESH_DIR, str(REPO / "execution")]
    if os.environ.get("JOI_TEST_DEPS_MESH"):  # flask, waitress, httpx, python-json-logger (see run_all.sh)
        sys.path.insert(0, os.environ["JOI_TEST_DEPS_MESH"])
    try:
        import forwarder  # noqa: E402
        import hmac_auth  # noqa: E402
        import policy as policy_mod  # noqa: E402
        import signal_worker as sw  # noqa: E402
        from outbound import StatusNotifier  # noqa: E402
        from policy import MeshPolicy  # noqa: E402
    except Exception as exc:
        print(f"BAD import: {type(exc).__name__}: {exc}")
        sys.exit(1)

    class LogCapture(logging.Handler):
        def __init__(self):
            super().__init__(level=logging.DEBUG)
            self.records = []

        def emit(self, record):
            self.records.append(record)

    capture = LogCapture()
    for h in logging.getLogger().handlers:
        h.setLevel(logging.CRITICAL + 1)
    logging.getLogger().addHandler(capture)
    logging.getLogger().setLevel(logging.DEBUG)

    def actions(start=0):
        return [getattr(r, "action", None) for r in capture.records[start:]]

    CONFIG = {
        "version": 1,
        "identity": {"bot_name": "Joi", "owner_id": OWNER, "allowed_senders": [OWNER, FRIEND, FRIEND2],
                     "groups": {GROUP: {"participants": [OWNER, FRIEND], "names": ["Joi"]},
                                GROUP2: {"participants": [OWNER], "names": ["Ava"]}}},
        "rate_limits": {"inbound": {"max_per_hour": 120, "max_per_minute": 20}},
        "validation": {"max_text_length": 1500, "max_timestamp_skew_ms": 300000},
        "security": {"privacy_mode": True, "kill_switch": False},
        "routing": {"enabled": False, "default_backend": "joi", "backends": {}, "rules": []},
    }
    policy = MeshPolicy()
    policy.update_from_config(json.loads(json.dumps(CONFIG)))
    sw._account = ACCOUNT
    sw._account_uuid = ""

    T = int(time.time() * 1000)

    def raw(source, text=None, group=None, server_ts=None, mentions=None, reaction=False, attachment=False):
        """A signal-cli receive notification (dataMessage)."""
        ts = server_ts if server_ts is not None else T - 60_000
        dm = {"timestamp": ts - 300}
        if text is not None:
            dm["message"] = text
        if group:
            dm["groupInfo"] = {"groupId": group, "type": "DELIVER"}
        if mentions is not None:
            dm["mentions"] = mentions
        if reaction:
            dm["reaction"] = {"emoji": "x", "targetAuthorNumber": ACCOUNT, "targetSentTimestamp": 1, "isRemove": False}
        if attachment:
            dm["attachments"] = [{"id": "a1", "filename": "f.bin", "size": 3}]
        env = {"source": source, "sourceNumber": source, "sourceUuid": f"uuid-{source[-4:]}", "sourceName": "n",
               "sourceDevice": 1, "timestamp": ts - 300, "serverReceivedTimestamp": ts,
               "serverDeliveredTimestamp": ts + 5, "dataMessage": dm}
        return {"envelope": env, "account": ACCOUNT}

    def forwarded(r):
        """The payload the receive loop hands the forwarder (as main() builds it)."""
        p = sw._normalize_signal_message(r, bot_account=ACCOUNT, bot_uuid="")
        decision = policy.evaluate_inbound(p)
        assert decision.allowed, decision
        if decision.store_only:
            p["store_only"] = True
        p["is_owner"] = policy.is_owner(p["sender"]["transport_id"])
        convo = p["conversation"]
        if convo["type"] == "group":
            names = [policy.get_bot_name()] if policy.get_bot_name() else []
            names.extend(n for n in (policy.get_group_names(convo["id"]) or []) if n not in names)
            if names:
                p["group_names"] = names
        p["content"].pop("transport_native", None)
        return p

    class FakeJoi:
        """post_to_joi stand-in: takes every push."""
        def __init__(self):
            self.calls = []
            self.lock = threading.Lock()

        def __call__(self, path, payload, timeout, conversation_id=None):
            with self.lock:
                self.calls.append((path, json.loads(json.dumps(payload))))
            return "ok"

        def lifecycle(self, event=None):
            return [c[1] for c in self.calls
                    if c[0] == sw.LIFECYCLE_PATH and (event is None or c[1].get("event") == event)]

    def fresh(up_pending=False, alive=True):
        """Mesh state for one test: a running notifier with a fake Joi, nothing counted."""
        if sw._status_notifier is not None:
            sw._status_notifier.stop()
        joi = FakeJoi()
        flag = {"alive": alive}
        n = StatusNotifier(post_fn=joi, joi_alive=lambda: flag["alive"], retry_seconds=0.01)
        n.start()
        sw._status_notifier = n
        sw._up_pending = up_pending
        sw._outbound_epoch = "epoch-1"
        sw._cli_lock = threading.Lock()
        sw._cli_state = "stopped"
        sw._cli_worker = None
        sw._cli_want = None
        sw._cli_pauses = 0
        sw._joi_quiet_since_ms = None
        sw._missed = {}
        sw._missed_reported = False
        sw._backlog_counts = {"message": 0, "receipt": 0, "typing": 0, "other": 0}
        sw._backlog_drop = False
        sw._cli_started_at_ms = T
        sw._forward_missed = {}
        sw._forward_missed_full = False
        return joi, flag

    def settle():
        time.sleep(0.15)  # the notifier delivers at once while Joi is alive

    # ---------- mesh's copy of Joi's rule against Joi's own ----------
    def test_name_rule_matches_joi():
        tree = ast.parse(open(SERVER).read())
        want_fns = {"_build_address_regex", "_is_addressing_joi", "sanitize_input"}
        want_vars = {"JOI_NAME_DEFAULT", "_CTRL_CHAR_RE", "MAX_INPUT_LENGTH"}

        def names_of(n):
            return {t.id for t in n.targets if isinstance(t, ast.Name)} if isinstance(n, ast.Assign) else set()

        body = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in want_fns)
                or (names_of(n) & want_vars)]
        import unicodedata
        from functools import lru_cache
        from typing import List, Optional
        ns = {"re": re, "unicodedata": unicodedata, "lru_cache": lru_cache, "os": os,
              "Optional": Optional, "List": List}
        exec(compile(ast.Module(body=body, type_ignores=[]), SERVER, "exec"), ns)
        check("Joi's rule found in server.py", all(k in ns for k in want_fns | want_vars),
              sorted((want_fns | want_vars) - set(ns)))
        check("mesh's default names are Joi's", policy_mod.JOI_NAME_DEFAULT == ns["JOI_NAME_DEFAULT"])

        def joi_says(text, names):
            return ns["_is_addressing_joi"](ns["sanitize_input"](text.strip()), names=names if names else None)

        texts = [
            "@Joi hi", "@joi hi", "@JOI", "@Joi", "@Joi, look", "@Joi: x", "@Joi. x", "@Joi! x", "@Joi? x",
            "hey @Joi", "hey @joi, look", "hey\n@Joi", "hey\t@Joi please", "  @Joi  ", "@Joiner hi", "@Joi-bot hi",
            "@Joi's thing", "Joi hi", "hi Joi", "mail x@Joi.com", "x@Joi", "@ Joi", "＠Ｊｏｉ hi",
            "@\x01Joi hi", "a\x02 @Joi", "@Ava hi", "hey @ava!", "@Avalon", "@Joi​ hi", "￼ hi",
            "@J.o.i", "@Jo", "", "@", "@Joi\r\nnext", " @Joi",
        ]
        name_sets = [None, [], ["Joi"], ["Joi", "Ava"], ["Ava"], ["J.o.i"], ["Jo"]]
        diffs = []
        for t in texts:
            for names in name_sets:
                mesh = policy_mod.addresses_joi_by_name(t, names)
                if mesh != joi_says(t, names):
                    diffs.append((t, names, mesh))
        check("test_name_rule_matches_joi: mesh decides exactly as Joi on every sample",
              not diffs, repr(diffs[:5]))
        src = open(Path(MESH_DIR) / "policy.py").read()
        check("mesh's copy points at Joi's original", "_build_address_regex" in src and "_is_addressing_joi" in src
              and "execution/joi/api/server.py" in src)

    # ---------- backlog ----------
    def backlog(raws):
        """Run envelopes through the backlog rule (dropping: all waited on Signal's server)."""
        sw._backlog_drop = True
        sw._cli_started_at_ms = T
        saved_now = sw._now_ms
        sw._now_ms = lambda: T + 1000
        try:
            return [sw._drop_if_backlog(r, policy) for r in raws]
        finally:
            sw._now_ms = saved_now

    def test_group_unaddressed_not_missed():
        fresh(up_pending=True)
        raws = [
            raw(OWNER, f"hello everyone {SECRET_TEXT}", group=GROUP),  # participant, not addressed
            raw(FRIEND, f"Joi can you {SECRET_TEXT}", group=GROUP),  # her name without "@"
            raw(OWNER, f"mail me at x@Joi.com {SECRET_TEXT}", group=GROUP),  # "@Joi" inside a word
            raw(OUTSIDER, f"@Joi {SECRET_TEXT}", group=GROUP),  # addressed, but store_only (no answers)
            raw(FRIEND, f"@Ava {SECRET_TEXT}", group=GROUP),  # GROUP2's name, not GROUP's
            raw(FRIEND, f"@Joi {SECRET_TEXT}", group=GROUP2),  # addressed, but not a participant there
            raw(OWNER, group=GROUP, reaction=True),  # a reaction addresses nobody by name
            raw(OWNER, group=GROUP, attachment=True),  # attachment only: no text
            raw(OWNER, f"dm {SECRET_TEXT}"),  # DMs: unchanged
            raw(FRIEND2, reaction=True),
        ]
        dropped = backlog(raws)
        check("test_group_unaddressed_not_missed: every waiting envelope dropped", all(dropped), dropped)
        check("unaddressed group messages: not in missed; DMs still are",
              sw._missed == {OWNER: 1, FRIEND2: 1}, sw._missed)
        check("the group messages still count as dropped messages (summary counts)",
              sw._backlog_counts.get("message") == 10 and sw._backlog_counts.get("other") == 0, sw._backlog_counts)
        for r in raws[:8]:
            p = sw._normalize_signal_message(r, bot_account=ACCOUNT)
            if p is not None and policy.missed_conversation(p) is not None:
                check("missed_conversation: None for an unaddressed group message", False, p["content"].get("text"))
                break
        else:
            check("missed_conversation: None for each unaddressed group message", True)
        # a store_only flag on a forwarded payload wins even for a participant
        p = forwarded(raw(OWNER, f"@Joi {SECRET_TEXT}", group=GROUP))
        p["store_only"] = True
        check("store_only payload never counts", policy.missed_conversation(p) is None)

    def test_group_mentioned_missed():
        joi, _ = fresh(up_pending=True)
        raws = [
            raw(OWNER, f"@Joi {SECRET_TEXT}", group=GROUP),
            raw(FRIEND, f"hey @joi, {SECRET_TEXT}", group=GROUP),
            raw(FRIEND, "￼ look", group=GROUP, mentions=[{"number": ACCOUNT, "start": 0, "length": 1}]),
            raw(OWNER, "＠Ｊｏｉ " + SECRET_TEXT, group=GROUP),  # fullwidth: NFKC as Joi does
            raw(OWNER, f"@Ava {SECRET_TEXT}", group=GROUP2),  # the group's own name
            raw(OWNER, f"@Joi {SECRET_TEXT}", group=GROUP2),  # bot_name counts in every group
            raw(FRIEND, f"dm {SECRET_TEXT}"),
        ]
        backlog(raws)
        check("test_group_mentioned_missed: addressed or mentioned group messages count, per group",
              sw._missed == {GROUP: 4, GROUP2: 2, FRIEND: 1}, sw._missed)
        mentioned = sw._normalize_signal_message(raws[2], bot_account=ACCOUNT)
        check("the Signal mention sets bot_mentioned (counts without her name in the text)",
              mentioned["bot_mentioned"] is True and policy.missed_conversation(mentioned) == GROUP)
        sw._cli_pauses = 3
        sw._report_up(3)
        settle()
        ups = joi.lifecycle("up")
        check("up carries them", len(ups) == 1 and ups[0]["missed"] == {GROUP: 4, GROUP2: 2, FRIEND: 1}, ups)
        # without bot_name and group names: Joi's default ("Joi")
        bare = MeshPolicy()
        cfg = json.loads(json.dumps(CONFIG))
        cfg["identity"].pop("bot_name")
        cfg["identity"]["groups"][GROUP]["names"] = []
        bare.update_from_config(cfg)
        p_joi = sw._normalize_signal_message(raw(OWNER, f"@Joi {SECRET_TEXT}", group=GROUP), bot_account=ACCOUNT)
        p_ava = sw._normalize_signal_message(raw(OWNER, f"@Ava {SECRET_TEXT}", group=GROUP), bot_account=ACCOUNT)
        check("no names configured: Joi's default name counts, others do not",
              bare.missed_conversation(p_joi) == GROUP and bare.missed_conversation(p_ava) is None)

    # ---------- dropped forwards ----------
    class FakeHttp:
        """forwarder's httpx client stand-in: fails while `fail` is set, records each post."""
        def __init__(self):
            self.fail = True
            self.posts = []

        def post(self, url, content=None, headers=None, timeout=None):
            self.posts.append(json.loads(content))
            if self.fail:
                raise ConnectionError("joi down")
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None)

    class FakeTime:
        """forwarder's time module: the 10 s retry wait is not waited."""
        def __init__(self):
            self.sleeps = []

        def sleep(self, s):
            self.sleeps.append(s)

        def __getattr__(self, name):
            return getattr(time, name)

    http_client = FakeHttp()
    fake_time = FakeTime()
    forwarder._client = http_client
    forwarder.time = fake_time

    def install_hooks():
        # what main() wires (checked below on main's source)
        forwarder.set_forward_hooks(on_dropped=lambda p: sw._count_forward_dropped(p, policy),
                                    on_forwarded=sw._report_forward_missed)

    def forward(payload):
        forwarder._forward_sync("http://joi/api/v1/message/inbound", payload, None, b"k" * 32)

    KEY = bytes.fromhex("ab" * 32)
    http = sw.flask_app.test_client()

    def config_push():
        """Joi's config push through the real route and HMAC hook (bootstrap, then signed)."""
        sw._config_state.clear_hmac()
        sw._config_state.set_mesh_policy(policy)
        body = json.loads(json.dumps(CONFIG))
        body.update({"timestamp_ms": int(time.time() * 1000), "bootstrap_hmac_key": KEY.hex(),
                     "bootstrap_challenge": "c" * 32, "outage_ms": 0, "backlog_drop_after_ms": 900000})
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", **hmac_auth.create_request_headers(data, KEY)}
        saved = sw._request_signal_cli
        sw._request_signal_cli = lambda outage_ms, drop_after_ms: None  # no signal-cli here
        try:
            return http.post("/config/sync", data=data, headers=headers).status_code
        finally:
            sw._request_signal_cli = saved

    def test_main_wires_the_hooks():
        tree = ast.parse(open(Path(MESH_DIR) / "signal_worker.py").read())
        main = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"][0]
        calls = [c for c in ast.walk(main) if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "set_forward_hooks"]
        names = {n.id for c in calls for n in ast.walk(c) if isinstance(n, ast.Name)}
        check("main() wires the forwarder: drops counted, a taken forward reports",
              len(calls) == 1 and {"_count_forward_dropped", "_report_forward_missed", "policy"} <= names, names)

    def test_dropped_forward_counted_and_reported():
        joi, _ = fresh()
        install_hooks()
        http_client.fail = True
        http_client.posts.clear()
        fake_time.sleeps.clear()
        n0 = len(capture.records)
        lost = [
            forwarded(raw(OWNER, f"dm-1 {SECRET_TEXT}")),
            forwarded(raw(OWNER, f"dm-2 {SECRET_TEXT}")),
            forwarded(raw(FRIEND2, f"dm-3 {SECRET_TEXT}")),
            forwarded(raw(FRIEND, f"@Joi {SECRET_TEXT}", group=GROUP)),
            forwarded(raw(FRIEND, f"chatting {SECRET_TEXT}", group=GROUP)),  # not addressed
            forwarded(raw(OUTSIDER, f"@Joi {SECRET_TEXT}", group=GROUP)),  # store_only
            forwarded(raw(FRIEND, reaction=True)),  # a DM reaction: Joi answers those
        ]
        for p in lost:
            forward(p)
        check("test_dropped_forward_counted_and_reported: each tried twice, 10 s apart, then dropped",
              len(http_client.posts) == 14 and fake_time.sleeps == [10] * 7
              and actions(n0).count("forward_dropped") == 7, (len(http_client.posts), fake_time.sleeps))
        check("counted per conversation with the backlog's rule (unaddressed and store_only group messages not)",
              sw._forward_missed == {OWNER: 2, FRIEND2: 1, GROUP: 1, FRIEND: 1}, sw._forward_missed)
        check("nothing pushed before a successful Joi contact", joi.lifecycle() == [], joi.lifecycle())
        # the forwarder's other give-up: a full worker queue
        saved = (forwarder._workers_started, forwarder._worker_queues, forwarder._get_hmac_secret)

        class FullQueue:
            def put(self, item, timeout=None):
                import queue
                raise queue.Full()

        os.environ["MESH_ENABLE_FORWARD"] = "1"
        forwarder._workers_started = True
        forwarder._worker_queues = [FullQueue() for _ in range(forwarder._NUM_WORKERS)]
        forwarder._get_hmac_secret = lambda: b"k" * 32
        try:
            forwarder.forward_to_joi(forwarded(raw(FRIEND2, f"dm-4 {SECRET_TEXT}")))
        finally:
            forwarder._workers_started, forwarder._worker_queues, forwarder._get_hmac_secret = saved
            os.environ.pop("MESH_ENABLE_FORWARD", None)
        check("a message dropped for a full forward queue counts too", sw._forward_missed.get(FRIEND2) == 2,
              sw._forward_missed)
        # the next forward Joi takes is a successful contact: one "missed" push
        http_client.fail = False
        forward(forwarded(raw(FRIEND, f"back {SECRET_TEXT}")))
        settle()
        pushed = joi.lifecycle("missed")
        p = pushed[0] if pushed else {}
        check("a forward Joi took pushes lifecycle missed through the notifier",
              len(pushed) == 1 and set(p) == {"event", "epoch", "report_id", "missed"} and p["epoch"] == "epoch-1"
              and p["missed"] == {OWNER: 2, FRIEND2: 2, GROUP: 1, FRIEND: 1}, pushed)
        check("report_id: a fresh uuid hex", isinstance(p.get("report_id"), str) and re.fullmatch(r"[0-9a-f]{32}", p["report_id"]),
              p.get("report_id"))
        check("counts cleared once queued", sw._forward_missed == {}, sw._forward_missed)
        forward(forwarded(raw(FRIEND, f"again {SECRET_TEXT}")))
        settle()
        check("the next successful forward pushes nothing more", len(joi.lifecycle()) == 1, joi.lifecycle())
        # retry succeeded: also a successful contact
        sw._count_forward_dropped(forwarded(raw(OWNER, f"dm-5 {SECRET_TEXT}")), policy)
        http_client.fail = True
        http_client.posts.clear()

        class FailOnce(FakeHttp):
            def post(self, url, content=None, headers=None, timeout=None):
                self.posts.append(1)
                if len(self.posts) == 1:
                    raise ConnectionError("blip")
                return SimpleNamespace(status_code=200, raise_for_status=lambda: None)

        forwarder._client = FailOnce()
        try:
            forward(forwarded(raw(FRIEND, f"blip {SECRET_TEXT}")))
        finally:
            forwarder._client = http_client
        settle()
        second = joi.lifecycle("missed")
        check("a forward that succeeds on its retry also reports",
              len(second) == 2 and second[1]["missed"] == {OWNER: 1} and second[1]["report_id"] != p.get("report_id"),
              second)
        # Joi's config push is a successful contact too
        sw._count_forward_dropped(forwarded(raw(FRIEND2, f"dm-6 {SECRET_TEXT}")), policy)
        code = config_push()
        settle()
        third = joi.lifecycle("missed")
        check("Joi's config push reports them", code == 200 and len(third) == 3 and third[2]["missed"] == {FRIEND2: 1},
              (code, third[2:]))
        code = config_push()
        settle()
        check("a config push with nothing counted pushes nothing", code == 200 and len(joi.lifecycle()) == 3)
        # a failing hook never breaks forwarding
        forwarder.set_forward_hooks(on_dropped=lambda p: 1 / 0, on_forwarded=lambda: 1 / 0)
        http_client.fail = True
        try:
            forward(forwarded(raw(OWNER, f"dm-7 {SECRET_TEXT}")))
            http_client.fail = False
            forward(forwarded(raw(OWNER, f"dm-8 {SECRET_TEXT}")))
            raised = None
        except Exception as exc:  # noqa: BLE001
            raised = type(exc).__name__
        finally:
            install_hooks()
        check("a failing hook is logged, never raised into forwarding",
              raised is None and actions(n0).count("forward_hook_error") == 2, raised)

    def test_merge_with_up():
        # 1. dropped forwards while "up" is pending: the contact pushes nothing, "up" carries them
        joi, _ = fresh(up_pending=True)
        install_hooks()
        sw._count_forward_dropped(forwarded(raw(OWNER, f"x {SECRET_TEXT}")), policy)
        sw._count_forward_dropped(forwarded(raw(FRIEND, f"@Joi {SECRET_TEXT}", group=GROUP)), policy)
        sw._report_forward_missed()  # e.g. Joi's config push that starts signal-cli
        settle()
        check("test_merge_with_up: no missed push while up is still to be pushed", joi.lifecycle() == [], joi.lifecycle())
        sw._missed = {OWNER: 2, FRIEND2: 1}  # the backlog's own
        sw._cli_pauses = 5
        n0 = len(capture.records)
        sw._report_up(5)
        settle()
        ups = joi.lifecycle("up")
        check("one up, its missed merged with the dropped forwards (sums per conversation)",
              len(ups) == 1 and ups[0]["missed"] == {OWNER: 3, FRIEND2: 1, GROUP: 1} and joi.lifecycle("missed") == [],
              joi.lifecycle())
        up_log = [r for r in capture.records[n0:] if getattr(r, "action", None) == "mesh_up"]
        check("up log: counts only (dropped forwards 2)", up_log and getattr(up_log[0], "dropped_forwards", None) == 2)
        check("dropped forwards cleared by the up", sw._forward_missed == {}, sw._forward_missed)
        sw._report_forward_missed()
        settle()
        check("a later contact pushes no missed", joi.lifecycle("missed") == [])
        # 2. a missed push still queued when Joi goes stale: the flush puts it back, the next up carries it
        joi, alive = fresh(up_pending=False, alive=False)
        sw._count_forward_dropped(forwarded(raw(FRIEND2, f"y {SECRET_TEXT}")), policy)
        sw._count_forward_dropped(forwarded(raw(FRIEND2, f"z {SECRET_TEXT}")), policy)
        sw._report_forward_missed()
        queued = [it[1].get("event") for it in sw._status_notifier._items]
        check("missed queued (Joi not answering yet)", queued == ["missed"] and sw._forward_missed == {}, queued)
        sw._flush_for_stale_joi()
        check("staleness flush: no lifecycle push left, the counts back for the next up",
              list(sw._status_notifier._items) == [] and sw._forward_missed == {FRIEND2: 2} and sw._up_pending is True,
              (list(sw._status_notifier._items), sw._forward_missed))
        alive["alive"] = True  # Joi's next config push
        sw._report_forward_missed()
        settle()
        check("the config push after the flush pushes no missed (up pending)", joi.lifecycle() == [], joi.lifecycle())
        sw._report_up(sw._cli_pauses)
        settle()
        check("the new up carries them, one push in all",
              [(c.get("event"), c.get("missed")) for c in joi.lifecycle()] == [("up", {FRIEND2: 2})], joi.lifecycle())
        # 3. "up" already pushed for this lifetime: _report_up pushes nothing and keeps the counts
        joi, _ = fresh(up_pending=False)
        sw._count_forward_dropped(forwarded(raw(OWNER, f"w {SECRET_TEXT}")), policy)
        sw._report_up(0)
        check("no second up: the dropped forwards stay for the next contact",
              sw._forward_missed == {OWNER: 1} and joi.lifecycle("up") == [], sw._forward_missed)
        sw._report_forward_missed()
        settle()
        check("then reported as missed", [c["missed"] for c in joi.lifecycle("missed")] == [{OWNER: 1}], joi.lifecycle())
        # 4. an "up" carrying dropped forwards still queued when Joi goes stale: the flush puts its
        #    counts back (the backlog's too: Joi never got them), the next up carries them
        joi, alive = fresh(up_pending=True, alive=False)
        sw._count_forward_dropped(forwarded(raw(OWNER, f"v {SECRET_TEXT}")), policy)
        sw._missed = {FRIEND2: 3}  # that run's backlog
        sw._report_up(sw._cli_pauses)
        queued = [(it[1].get("event"), it[1].get("missed")) for it in sw._status_notifier._items]
        check("fix 1: up queued with the dropped forwards merged, counts cleared",
              queued == [("up", {FRIEND2: 3, OWNER: 1})] and sw._forward_missed == {}, (queued, sw._forward_missed))
        sw._flush_for_stale_joi()
        check("fix 1: the flush takes the undelivered up and puts its counts back",
              list(sw._status_notifier._items) == [] and sw._forward_missed == {FRIEND2: 3, OWNER: 1},
              sw._forward_missed)
        alive["alive"] = True
        sw._missed = {FRIEND: 1}  # the next run's backlog
        sw._report_up(sw._cli_pauses)
        settle()
        check("fix 1: the next up carries them with its own backlog, one push in all",
              [(c.get("event"), c.get("missed")) for c in joi.lifecycle()] == [("up", {FRIEND: 1, FRIEND2: 3, OWNER: 1})],
              joi.lifecycle())

    def test_bound():
        joi, _ = fresh()
        many = MeshPolicy()
        cfg = json.loads(json.dumps(CONFIG))
        senders = [f"test-sender-{i:04d}" for i in range(1005)]
        cfg["identity"]["allowed_senders"] = senders
        many.update_from_config(cfg)

        def dm(sender):
            return {"sender": {"id": sender, "transport_id": sender}, "conversation": {"type": "direct", "id": sender},
                    "content": {"type": "text", "text": "x"}}

        n0 = len(capture.records)
        for s in senders:
            sw._count_forward_dropped(dm(s), many)
        sw._count_forward_dropped(dm(senders[0]), many)  # a known conversation still counts
        sw._count_forward_dropped(dm(senders[-1]), many)  # a new one beyond the bound does not
        full = [r for r in capture.records[n0:] if getattr(r, "action", None) == "forward_missed_full"]
        check("test_bound: at most 1000 conversations, the rest not added",
              sw.FORWARD_MISSED_MAX_CONVERSATIONS == 1000 and len(sw._forward_missed) == 1000
              and senders[-1] not in sw._forward_missed and sw._forward_missed[senders[0]] == 2, len(sw._forward_missed))
        check("logged once, as an error with the bound only", len(full) == 1 and full[0].levelno == logging.ERROR
              and not any(s in full[0].getMessage() + repr(full[0].__dict__) for s in senders), len(full))
        sw._report_forward_missed()
        settle()
        pushed = joi.lifecycle("missed")
        check("reported in one push, then empty; the next overflow logs again",
              len(pushed) == 1 and len(pushed[0]["missed"]) == 1000 and sw._forward_missed == {}
              and sw._forward_missed_full is False)

    def test_logs_have_no_ids_or_text():
        leaked = []
        for r in capture.records:
            if getattr(r, "action", None) not in ("forward_missed_counted", "forward_missed_skipped", "forward_missed_reported",
                                                  "forward_missed_full", "forward_hook_error", "mesh_up", "backlog_dropped",
                                                  "forward_dropped", "forward"):
                continue
            blob = r.getMessage() + " " + repr(r.__dict__)
            hits = [i for i in IDS if i in blob] + ([SECRET_TEXT] if SECRET_TEXT in blob else [])
            if hits:
                leaked.append((r.getMessage(), getattr(r, "action", None), hits[:2]))
        check("new and touched log lines: no phone number, group id or message text", not leaked, leaked[:3])
        seen = set(actions())
        check("the new log lines were seen", {"forward_missed_counted", "forward_missed_skipped",
                                               "forward_missed_reported", "forward_missed_full"} <= seen)

    tests = [test_name_rule_matches_joi, test_group_unaddressed_not_missed, test_group_mentioned_missed,
             test_main_wires_the_hooks, test_dropped_forward_counted_and_reported, test_merge_with_up, test_bound,
             test_logs_have_no_ids_or_text]
    for t in tests:
        print(f"--- {t.__name__}", flush=True)
        try:
            t()
        except BaseException as exc:  # noqa: BLE001 - a missing implementation shows up here
            import traceback
            traceback.print_exc()
            check(t.__name__, False, f"{type(exc).__name__}: {exc}")
    if sw._status_notifier is not None:
        sw._status_notifier.stop()
    print(f"mesh: {fails} failure(s)", flush=True)
    return fails


# ======================================================================================
# joi
# ======================================================================================

def joi_main():
    global fails
    if os.environ.get("JOI_TEST_DEPS_JOI"):  # fastapi + httpx, from pip --target (see run_all.sh)
        sys.path.insert(0, os.environ["JOI_TEST_DEPS_JOI"])
    sys.path.insert(0, JOI)
    os.environ.setdefault("JOI_REQUIRE_ENCRYPTED_DB", "0")
    import tempfile
    import uuid
    from typing import Any, Callable, Dict, List, Optional, Tuple
    from fastapi import FastAPI, Request  # noqa: E402
    from fastapi.concurrency import run_in_threadpool  # noqa: E402
    from fastapi.responses import JSONResponse  # noqa: E402
    from fastapi.testclient import TestClient  # noqa: E402
    import memory.store as store_mod  # noqa: E402
    from memory.store import MemoryStore  # noqa: E402
    _DB_ERRORS = getattr(store_mod, "DB_ERRORS", (sqlite3.DatabaseError,))

    records = []

    class Capture(logging.Handler):
        def __init__(self):
            super().__init__(level=logging.DEBUG)

        def emit(self, record):
            records.append(record)

    logging.getLogger().addHandler(Capture())
    logging.getLogger().setLevel(logging.DEBUG)
    for noisy in ("httpx", "httpcore", "asyncio", "anyio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    def actions(start=0):
        return [getattr(r, "action", None) for r in records[start:]]

    # ---------- DB: the real CREATE TABLEs, real MemoryStore state methods ----------
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    for table in ("messages", "system_state"):
        m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\);", store_mod.SCHEMA_SQL, re.S)
        conn.execute(m.group(0))
    db_lock = threading.RLock()

    def _locked(fn):
        def wrap(self, *a, **k):
            with db_lock:
                return fn(self, *a, **k)
        return wrap

    class Mem:
        def _connect(self):
            return conn

    for name in ("get_state", "set_state", "set_states", "has_messages_since"):
        setattr(Mem, name, _locked(getattr(MemoryStore, name)))
    mem = Mem()

    def add_message(cid, created_at):
        with db_lock:
            conn.execute("INSERT INTO messages (message_id, direction, content_type, content_text, conversation_id, "
                         "timestamp, created_at) VALUES (?, 'inbound', 'text', 'x', ?, ?, ?)",
                         (uuid.uuid4().hex, cid, created_at, created_at))
            conn.commit()

    # ---------- fakes ----------
    T0 = (int(time.time() * 1000) // 60_000) * 60_000

    class FakeTime:
        FIXED_MS = T0

        def __getattr__(self, n):
            return getattr(time, n)

        def time(self):
            return self.FIXED_MS / 1000

    fake_time = FakeTime()
    gens = []  # (conversation_id, instruction, facts)
    sent = []  # _send_to_mesh calls
    gate = {"event": None}
    gen_fails = {"on": False}  # generation fails (None): the fallback text goes out

    def fake_generate(cid, instruction, facts):
        if gate["event"] is not None:
            gate["event"].wait(10)
        gens.append((cid, instruction, list(facts)))
        return None if gen_fails["on"] else f"gen-{uuid.uuid4().hex[:8]}"

    def fake_send(**kw):
        sent.append(kw)
        return True

    class FakeQueue:
        def enqueue(self, message_id, handler, is_owner=False, timeout=300.0):
            return handler(SimpleNamespace(cancelled=False, heartbeat=lambda: None))

    class Policy:
        def get_owner_id(self):
            return OWNER

        def get_allowed_senders(self):
            return [OWNER, FRIEND, FRIEND2]

        def get_groups(self):
            return {GROUP: {"participants": [OWNER, FRIEND], "names": ["Joi"]}}

        def is_privacy_mode(self):
            return True

    exits = []

    def fake_exit(code):
        exits.append(code)
        raise SystemExit(code)

    # ---------- server.py pieces via AST ----------
    tree = ast.parse(open(SERVER).read())
    want_fns = {
        "_push_payload", "_apply_mesh_lifecycle", "mesh_lifecycle", "_now_ms", "_missed_to_notify",
        "_send_back_online_message", "_back_online_instructions", "_send_offline_notices",
        "on_mesh_missed", "_start_missed_notices", "_send_owner_missed",
    }
    want_vars = {"BACK_ONLINE_PROMPT_FILE", "BACK_ONLINE_DEFAULTS", "BACK_ONLINE_FALLBACKS", "_back_online_lock",
                 "_offline_notice_lock", "_owner_told_at", "_resend_thread", "_MESH_STICKY_REASONS",
                 "_MISSED_FACT", "MISSED_AFTER_OWNER_TOLD_MS", "_MISSED_OWNER_FALLBACK", "MISSED_REPORTS_KEPT"}

    def names_of(n):
        if isinstance(n, ast.Assign):
            return {t.id for t in n.targets if isinstance(t, ast.Name)}
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            return {n.target.id}
        return set()

    fns = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in want_fns]
    vars_ = [n for n in tree.body if names_of(n) & want_vars]
    got_fns = {f.name for f in fns}
    got_vars = set().union(*[names_of(n) for n in vars_]) if vars_ else set()
    check("server.py has the missed-report functions", want_fns <= got_fns, f"missing={sorted(want_fns - got_fns)}")
    check("server.py has the missed-report values", want_vars <= got_vars, f"missing={sorted(want_vars - got_vars)}")

    PROMPTS = Path(tempfile.mkdtemp(prefix="joi-test-"))
    app = FastAPI()

    def build_ns():
        ns = {
            "json": json, "time": fake_time, "logging": logging, "uuid": uuid, "threading": threading,
            "os": SimpleNamespace(_exit=fake_exit, getenv=os.getenv, path=os.path, environ=os.environ), "Path": Path,
            "Optional": Optional, "Tuple": Tuple, "Dict": Dict, "Any": Any, "List": List, "Callable": Callable,
            "InboundConversation": SimpleNamespace, "logger": logging.getLogger("joi.api"),
            "memory": mem, "policy_manager": Policy(), "message_queue": FakeQueue(), "scheduler": None,
            "app": app, "Request": Request, "JSONResponse": JSONResponse, "run_in_threadpool": run_in_threadpool,
            "PROMPTS_DIR": PROMPTS, "_generate_back_online_message": fake_generate, "_send_to_mesh": fake_send,
            "get_translate_lang_by_id": lambda cid: None, "_translate_text": lambda t, lang, d: t,
            "_DB_ERRORS": _DB_ERRORS, "handle_db_error": store_mod.handle_db_error,
            "db_wait_on_lock": store_mod.db_wait_on_lock,
            # the up / shutting_down branches are tested in test_back_online.py / test_mesh_offline.py
            "_set_mesh_online": lambda *a, **k: None, "_set_mesh_offline": lambda *a, **k: None,
            "_start_resend_pass": lambda *a, **k: None,
        }
        exec(compile(ast.Module(body=vars_ + fns, type_ignores=[]), SERVER, "exec"), ns)
        return ns

    ns = build_ns()
    http = TestClient(app)
    DEFAULTS = ns.get("BACK_ONLINE_DEFAULTS", {})
    FACT = "you couldn't read some messages for a few minutes"
    check("the fact line for a missed report", ns.get("_MISSED_FACT") == FACT, ns.get("_MISSED_FACT"))

    def join_threads():
        for t in list(threading.enumerate()):
            if t.name == "mesh-missed":
                t.join(10)

    def missed(body_missed, report_id="r-1", **extra):
        body = {"event": "missed", "epoch": "E1", "report_id": report_id, "missed": body_missed}
        body.update(extra)
        r = http.post("/api/v1/mesh/lifecycle", json=body)
        join_threads()
        return r

    def notices(kind="offline_notice"):
        return sorted(kw["recipient_transport_id"] for kw in sent if kw["kind"] == kind)

    def gen_for(cid):
        return [g for g in gens if g[0] == cid]

    def reset():
        join_threads()
        with db_lock:
            conn.execute("DELETE FROM messages")
            conn.execute("DELETE FROM system_state")
            conn.commit()
        gens.clear()
        sent.clear()
        exits.clear()
        gate["event"] = None
        gen_fails["on"] = False
        fake_time.FIXED_MS = T0
        ns["_owner_told_at"] = None
        ns["_resend_thread"] = None
        records.clear()

    def test_joi_missed_event_sends_notices():
        reset()
        add_message(FRIEND2, T0)  # FRIEND2's conversation went on at the moment the report came
        gate["event"] = threading.Event()
        t0 = time.monotonic()
        r = http.post("/api/v1/mesh/lifecycle", json={"event": "missed", "epoch": "E1", "report_id": "r-1", "missed": {
            FRIEND: 2, GROUP: 1, STRANGER: 4, OWNER: 1, FRIEND2: 1, "+1234567898": 0, "bad": "x"}})
        elapsed = time.monotonic() - t0
        check("test_joi_missed_event_sends_notices: 200 at once while generation runs in the background",
              r.status_code == 200 and r.json() == {"status": "ok"} and elapsed < 1.0, f"{r.status_code} {elapsed:.2f}s")
        gate["event"].set()
        join_threads()
        check("notices to the known conversations only (not the stranger), skipped where it went on",
              notices() == sorted([FRIEND, GROUP]), notices())
        f = gen_for(FRIEND)
        check("others: others_offline instruction and the one fact line, no reasons",
              len(f) == 1 and f[0][1] == DEFAULTS.get("others_offline") and f[0][2] == [FACT], f)
        check("group notice goes to the group", [kw["conversation"].type for kw in sent
                                                 if kw["recipient_transport_id"] == GROUP] == ["group"])
        o = gen_for(OWNER)
        check("owner (not told, nothing pending): owner_curious with the Signal-free fact",
              notices("back_online") == [OWNER] and len(o) == 1 and o[0][1] == DEFAULTS.get("owner_curious")
              and o[0][2] == [FACT] and "Signal" not in o[0][2][0], o)
        check("the owner gets no offline_notice of her own", OWNER not in notices())
        check("unknown ids skipped (count only), the skip logged",
              "back_online_unknown_missed" in actions() and "back_online_notice_skipped" in actions())
        check("owner told time set", ns["_owner_told_at"] == T0)

    def test_owner_covered_by_start_message():
        # pending record: the start's message is still to come
        reset()
        mem.set_state("pending_back_online", json.dumps({"since": T0 - 60_000, "until": T0, "reason": "clean",
                                                         "updated": False}))
        missed({OWNER: 2, FRIEND: 1}, "r-p")
        check("test_owner_covered_by_start_message: pending start message covers the owner",
              notices("back_online") == [] and notices() == [FRIEND] and not gen_for(OWNER))
        check("pending record left for the start message", mem.get_state("pending_back_online"))
        check("covered logged", "back_online_missed_covered" in actions())
        # told within 5 min: covered; longer ago: told again
        reset()
        ns["_owner_told_at"] = T0 - 5 * 60_000
        missed({OWNER: 1}, "r-t1")
        check("owner told 5 min before the report: covered", notices("back_online") == [], sent)
        reset()
        ns["_owner_told_at"] = T0 - 5 * 60_000 - 1
        missed({OWNER: 1}, "r-t2")
        check("owner told longer ago: owner_curious again", notices("back_online") == [OWNER], sent)
        check("the window is 5 min", ns.get("MISSED_AFTER_OWNER_TOLD_MS") == 5 * 60_000)
        # an owner message under way (lock held) covers it
        reset()
        assert ns["_back_online_lock"].acquire(blocking=False)
        try:
            missed({OWNER: 1, FRIEND: 1}, "r-l")
        finally:
            ns["_back_online_lock"].release()
        check("owner message under way: covered, the others still told",
              notices("back_online") == [] and notices() == [FRIEND])
        # the owner's conversation went on since the report: nothing
        reset()
        add_message(OWNER, T0 + 1)
        missed({OWNER: 1}, "r-o")
        check("owner's conversation went on: no owner message", notices("back_online") == [] and not gen_for(OWNER))

    def test_missed_event_once():
        reset()
        missed({FRIEND: 1, OWNER: 1}, "r-once")
        missed({FRIEND: 1, OWNER: 1}, "r-once")  # mesh pushed it again (its answer was lost)
        check("test_missed_event_once: a repeated report: one notice, one owner message",
              notices() == [FRIEND] and notices("back_online") == [OWNER], sent)
        check("repeat logged", "back_online_missed_repeat" in actions())
        old = dict(ns)
        ns.clear()
        ns.update(build_ns())  # Joi restarts between the two copies: the handled report is stored
        try:
            missed({FRIEND: 1}, "r-once")
            check("restart, then the same report again: still one", notices() == [FRIEND], notices())
        finally:
            ns.clear()
            ns.update(old)
        fake_time.FIXED_MS = T0 + 10 * 60_000
        missed({FRIEND: 1}, "r-next")
        check("the next report: its own notice", notices() == [FRIEND, FRIEND], notices())
        # an up's guard (epoch) and a report's are kept apart
        check("report and up guards are separate keys",
              json.loads(mem.get_state("offline_notice_report")) == ["r-once", "r-next"]
              and not mem.get_state("offline_notice_epoch"), mem.get_state("offline_notice_report"))
        # fix round 1: report threads may run in any order; A, B, then A again is still a repeat
        reset()
        missed({FRIEND: 1}, "r-A")
        missed({FRIEND2: 1}, "r-B")
        missed({FRIEND: 1}, "r-A")  # mesh's retry of A, handled after B
        check("fix 2: A, B, A2: A notified once", notices() == [FRIEND, FRIEND2], notices())
        for i in range(20):
            missed({}, f"r-empty-{i}")  # empty reports store nothing
        for i in range(17):
            missed({GROUP: 1}, f"r-{i:02d}")
        kept = json.loads(mem.get_state("offline_notice_report"))
        check("fix 2: the last 16 report ids are kept, newest last",
              ns["MISSED_REPORTS_KEPT"] == 16 and kept == [f"r-{i:02d}" for i in range(1, 17)], kept)
        before = len(notices())
        missed({GROUP: 1}, "r-16")
        missed({GROUP: 1}, "r-01")
        check("fix 2: a kept id is a repeat, one pushed out counts again",
              len(notices()) == before, (before, len(notices())))
        missed({GROUP: 1}, "r-00")
        check("fix 2: an id older than the last 16 is handled again (bounded memory)", len(notices()) == before + 1)
        # a stored value from before the list (a plain id) still counts as handled
        reset()
        mem.set_state("offline_notice_report", "r-plain")
        missed({FRIEND: 1}, "r-plain")
        missed({FRIEND: 1}, "r-new")
        check("fix 2: a plain stored id is read as a one-element list",
              notices() == [FRIEND] and json.loads(mem.get_state("offline_notice_report")) == ["r-plain", "r-new"])

    def test_owner_missed_fallback_not_critical():
        reset()
        gen_fails["on"] = True
        missed({OWNER: 1, FRIEND: 1}, "r-f")
        texts = {kw["recipient_transport_id"]: kw["text"] for kw in sent}
        check("test_owner_missed_fallback_not_critical: generation fails -> the owner's own fallback, "
              "not \"I'm back.\"", texts.get(OWNER) == "I couldn't read some messages for a few minutes. I'm here now."
              and ns.get("_MISSED_OWNER_FALLBACK") == texts.get(OWNER), texts)
        check("the others keep the offline fallback",
              texts.get(FRIEND) == "I was offline for a while and couldn't read messages. I'm back now.", texts)
        crit = {kw["recipient_transport_id"]: kw.get("is_critical") for kw in sent}
        check("the owner's missed-report message is under the outbound rate limit, like the notices",
              crit == {OWNER: False, FRIEND: False}, crit)
        check("still the owner kind (back_online)", [kw["kind"] for kw in sent if kw["recipient_transport_id"] == OWNER]
              == ["back_online"])

    def test_waits_for_resend_pass():
        reset()
        release = threading.Event()
        held = threading.Thread(target=lambda: release.wait(10), name="mesh-resend", daemon=True)
        held.start()
        ns["_resend_thread"] = held
        http.post("/api/v1/mesh/lifecycle", json={"event": "missed", "report_id": "r-w", "missed": {FRIEND: 1}})
        time.sleep(0.2)
        before = list(sent)
        release.set()
        join_threads()
        check("test_waits_for_resend_pass: notices only after a resend pass under way (held messages first)",
              before == [] and notices() == [FRIEND], (before, notices()))

    def test_malformed_body_400_else_200():
        reset()
        bad = http.post("/api/v1/mesh/lifecycle", content=b"[1, 2]", headers={"Content-Type": "application/json"})
        cases = {
            "no report_id": {"event": "missed", "missed": {FRIEND: 1}},
            "empty report_id": {"event": "missed", "report_id": "", "missed": {FRIEND: 1}},
            "number report_id": {"event": "missed", "report_id": 7, "missed": {FRIEND: 1}},
            "long report_id": {"event": "missed", "report_id": "r" * 65, "missed": {FRIEND: 1}},
            "missed a list": {"event": "missed", "report_id": "r-x", "missed": [FRIEND]},
            "no missed": {"event": "missed", "report_id": "r-x"},
        }
        got = {k: (lambda r: (r.status_code, r.json().get("error")))(http.post("/api/v1/mesh/lifecycle", json=v))
               for k, v in cases.items()}
        check("test_malformed_body_400_else_200: not a JSON object -> 400 invalid_json",
              bad.status_code == 400 and bad.json().get("error") == "invalid_json")
        check("malformed missed reports -> 400 invalid_report_id / invalid_missed", got == {
            "no report_id": (400, "invalid_report_id"), "empty report_id": (400, "invalid_report_id"),
            "number report_id": (400, "invalid_report_id"), "long report_id": (400, "invalid_report_id"),
            "missed a list": (400, "invalid_missed"), "no missed": (400, "invalid_missed")}, got)
        ok = [http.post("/api/v1/mesh/lifecycle", json=b).status_code for b in (
            {"event": "missed", "report_id": "r-e", "missed": {}},
            {"event": "missed", "report_id": "r-z", "missed": {FRIEND: 0, GROUP: "2", OWNER: True}},
            {"event": "missed", "report_id": "r-u", "missed": {STRANGER: 3}, "epoch": 5, "extra": [1]},
        )]
        join_threads()
        check("well-formed (empty, bad counts, unknown ids, odd extras) -> 200, nothing sent",
              ok == [200, 200, 200] and sent == [] and gens == [], (ok, sent))
        check("an unknown event is still 400 invalid_event", http.post("/api/v1/mesh/lifecycle", json={
            "event": "nope"}).json().get("error") == "invalid_event")

    def test_logs_have_no_ids_or_text():
        reset()
        missed({FRIEND: 1, GROUP: 2, OWNER: 1, STRANGER: 1}, "r-log")
        texts = [kw["text"] for kw in sent]
        leaked = []
        for r in records:
            blob = r.getMessage() + " " + " ".join(f"{k}={v}" for k, v in vars(r).items() if k not in ("args", "msg"))
            hits = [i for i in IDS if i in blob] + [t for t in texts if t in blob] + ([FACT] if FACT in blob else [])
            if hits:
                leaked.append((r.getMessage(), getattr(r, "action", None), hits[:2]))
        check("test_logs_have_no_ids_or_text: no phone number, group id, text or fact in any log line",
              texts and not leaked, leaked[:3])
        check("the report's log line: counts and the report id's start",
              any(getattr(r, "action", None) == "mesh_missed" and getattr(r, "conversations", None) == 4
                  and getattr(r, "report_id", None) == "r-log" for r in records))

    tests = [test_joi_missed_event_sends_notices, test_owner_covered_by_start_message, test_missed_event_once,
             test_owner_missed_fallback_not_critical,
             test_waits_for_resend_pass, test_malformed_body_400_else_200, test_logs_have_no_ids_or_text]
    for t in tests:
        print(f"--- {t.__name__}", flush=True)
        try:
            t()
        except BaseException as exc:  # noqa: BLE001 - a missing implementation shows up here
            import traceback
            traceback.print_exc()
            check(t.__name__, False, f"{type(exc).__name__}: {exc}")
    print(f"joi: {fails} failure(s)", flush=True)
    return fails


# ======================================================================================

if __name__ == "__main__":
    part = sys.argv[1] if len(sys.argv) > 1 else None
    if part == "mesh":
        sys.exit(1 if mesh_main() else 0)
    if part == "joi":
        sys.exit(1 if joi_main() else 0)
    import subprocess
    rc = 0
    for name in ("mesh", "joi"):
        print(f"=== {name}", flush=True)
        rc |= subprocess.run([sys.executable, "-I", __file__, name], timeout=600).returncode != 0
    print("FAILED" if rc else "all passed", flush=True)
    sys.exit(1 if rc else 0)
