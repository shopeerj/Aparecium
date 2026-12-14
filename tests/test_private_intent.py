"""Synthetic private messages. The fixture simulates the classifier, never the policy."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mtgbuddy import private_intent
from mtgbuddy.codex_notes import CodexNotes
from mtgbuddy.dry_run import BINDING, ZOOM_URL, chat_event, workflow_for
from mtgbuddy.live_receipts import LiveReceipts
from mtgbuddy.project_replay import FixtureProjectModel
from mtgbuddy.skill_check import sample_project
from mtgbuddy.storage import Store


def result(intent, locale="en", purpose="ask", section="none", term="", topic="none"):
    return dict(intent=intent, locale=locale, purpose=purpose, section=section, term=term, topic=topic)


class Classifier:
    model = "fixture-intent"
    cost = 0

    def __init__(self, fixed=None):
        self.fixed = fixed
        self.calls = []

    def classify_private(self, data, *, event_key, timeout):
        self.calls.append(data)
        if self.fixed is not None:
            return self.fixed
        text = data["text"].lower()
        if text == "bonjour":
            return result("greeting", "fr")
        if text == "hi":
            return result("greeting")
        if "puedes" in text or "kamu" in text:
            return result("capabilities", "es" if "puedes" in text else "id")
        if any(key in text for key in ("weather", "email", "poem")):
            return result("outside", purpose="request")
        if "please join" in text:
            return result("join", purpose="request", topic="meeting")
        if "exact words" in text:
            return result("query", section="quote", term="帮我代听")
        if "open action" in text:
            return result("query", section="tasks")
        if "latest update" in text:
            return result("query", section="progress")
        if "eta" in text:
            return result("query", "zh", section="progress")
        if "进展和待办" in text:
            return result("query", "zh", section="progress_tasks")
        if "不要" in text:
            return result("no_dispatch", "zh", "negate")
        if "代听" in text or "zoom" in text:
            return result("how_to", "zh" if "代听" in text else "en", topic="meeting")
        if "什么" in text and "english" not in text:
            return result("capabilities", "zh")
        return result("capabilities")


class PrivateIntentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.root = Path(tmp.name)
        self.addCleanup(tmp.cleanup)
        for target in ("socket.socket.connect", "subprocess.run"):
            blocker = patch(target, side_effect=AssertionError("external access"))
            blocker.start()
            self.addCleanup(blocker.stop)
        self.seq = 0

    def create(self, name, *, model=None, seeded=False, project="Atlas"):
        path = self.root / name
        self.w = (sample_project(path) if seeded else
                  workflow_for(path, projects=True, tracking_model=FixtureProjectModel()))
        self.w.intent_model = model or Classifier()
        if not seeded:
            self.chat("新建项目 " + project)

    def chat(self, text, **params):
        self.seq += 1
        before = len(self.w.services.receipts("send"))
        self.w.store.accept("seatalk", chat_event("test-" + str(self.seq), text, **params))
        self.w.drain()
        sent = self.w.services.receipts("send")[before:]
        self.assertTrue(all(item["chat"] == BINDING.chat for item in sent))
        return "\n".join(m["text"] for m in sent)

    def counts(self):
        tables = ("projects", "project_materials", "project_pending", "meetings", "join_confirmation",
                  "meeting_dispatch_approvals")
        with self.w.store.connect() as db:
            return {t: db.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in tables}

    def test_34_private_messages(self):
        cases = json.loads(Path(__file__).with_name("private_intent_cases.json").read_text())
        self.assertEqual(len(cases), 34)
        for case, setup, question, expected, marker in cases:
            with self.subTest(case=case, input=question):
                self.create(case, seeded=case in {"13", "14", "15", "16", "17", "33"},
                            project="Weekly Highlights" if setup == "pending" else "Atlas")
                if setup == "intake":
                    self.chat("接下来发的都归 Atlas")
                if setup == "pending":
                    self.chat(ZOOM_URL)
                before = self.counts()
                dispatches = len(self.w.services.receipts("dispatch"))
                reply = self.chat(question.replace("{link}", ZOOM_URL))
                after = self.counts()
                delta = {k: v - before[k] for k, v in after.items() if before[k] != v}
                changes = {"note_only": {"project_materials": 1}, "confirm_only": {"join_confirmation": 1},
                           "choose_project": {"project_pending": 1}, "dispatch_once": {"meetings": 1}}
                if case == "25":
                    changes["dispatch_once"]["project_pending"] = -1
                self.assertEqual(delta, changes.get(expected, {}))
                self.assertEqual(len(self.w.services.receipts("dispatch")) - dispatches,
                                 int(expected == "dispatch_once"))
                self.assertIn(marker, reply)
                self.assertNotIn(ZOOM_URL, reply)
                if expected == "note_only":
                    with self.w.store.connect() as db:
                        self.assertEqual(db.execute("SELECT kind FROM project_materials").fetchone()[0], "note")
                if case in ("13", "14"):
                    self.assertIn("小林负责在 12 月 10 日 18:00 前提交支付验收结果。", reply)
                    self.assertIn("这次发布的值班名单我来补。", reply)
                if case == "14":
                    self.assertNotIn("首批灰度", reply)
                if case == "15":
                    for phrase in ("陈晨", "周宁", "周五窗口没保留", "Previously confirmed"):
                        self.assertIn(phrase, reply)
                if case == "02":
                    self.assertIn("Zoom", reply)
                    self.assertNotIn("PDF", reply)
                    self.assertIn("Aparecium guide", self.chat("/help"))
                    self.assertFalse(self.w.intent_model.calls)
                if expected == "keep_pending":
                    with self.w.store.connect() as db:
                        self.assertEqual(db.execute("SELECT content FROM project_pending").fetchone()[0], ZOOM_URL)

    def test_bilingual_help_is_local_even_with_a_pending_invite(self):
        self.create("switch")
        self.chat(ZOOM_URL)
        before = self.counts()
        with patch.object(self.w.intent_model, "classify_private", side_effect=AssertionError("unexpected call")):
            for text, marker in (
                ("What can u do for me?", "Hi, I'm Aparecium"),
                ("/help", "Aparecium guide"),
                ("你可以帮我做什么", "你好，我是 Aparecium"),
                ("/help", "使用指南"),
                ("What  are your capabilities？", "Hi, I'm Aparecium"),
                ("请问，你可以帮我做什么？", "你好，我是 Aparecium"),
                ("How do I get you to join Zoom?", "Send an approved Zoom link"),
                ("你能帮我代听吗？", "代听会议"),
            ):
                sent = len(self.w.services.receipts("send"))
                answer = self.chat(text)
                self.assertIn(marker, answer)
                self.assertIn("/help", answer)
                self.assertEqual(len(self.w.services.receipts("send")), sent + 1)
                if marker == "Hi, I'm Aparecium":
                    self.assertNotRegex(answer, r"[\u3400-\u9fff]")
                self.assertEqual(before, self.counts())
        self.assertIn("重新核对", self.chat("1"))
        self.assertFalse(self.w.services.receipts("dispatch"))
        with self.w.store.connect() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM trace WHERE stage='private_intent' AND reason LIKE 'local_%' AND cost=0"
            ).fetchone()[0], 6)

    def test_text_classification_accepts_cold_start_but_discards_expired_result(self):
        for delay in (4.5, 8.5):
            self.create(f"slow-{delay}")
            with patch("mtgbuddy.private_intent.time.time", return_value=1000) as clock:
                def classify(data, *, timeout, event_key):
                    self.assertEqual(timeout, 8)
                    clock.return_value += delay
                    return result("query", section="tasks")
                with patch.object(self.w.intent_model, "classify_private", side_effect=classify):
                    reply = self.chat("Could you list the remaining tasks for Atlas?")
            if delay < 8:
                self.assertIn("No verified", reply)
            else:
                self.assertIn("Nothing was changed", reply)
                self.assertIn("/help", reply)
                self.assertNotIn("No verified", reply)
            self.assertFalse(self.counts()["project_pending"])
            self.assertFalse(self.w.services.receipts("dispatch"))

    def test_timeout_does_not_assume_help_for_mixed_requests_or_process_a_note(self):
        self.create("other")
        self.chat("接下来发的都归 Atlas")
        before = self.counts()
        with patch.object(self.w.intent_model, "classify_private", side_effect=TimeoutError) as classify:
            for text, marker in (("你可以帮我做什么？Please reply in English.", "Nothing was changed"),
                                 ("What can u do for me? Please respond in Chinese.", "未执行任何操作"),
                                 ("What can u do for me? " + ZOOM_URL, "Nothing was changed"),
                                 ("有哪些适合我的玩法", "未执行任何操作")):
                response = self.chat(text)
                self.assertIn(marker, response)
                self.assertIn("Zoom", response)
                self.assertIn("/help", response)
                self.assertNotIn(ZOOM_URL, response)
                self.assertEqual(before, self.counts())
            self.assertEqual(classify.call_count, 4)
        self.assertFalse(self.w.services.receipts("dispatch"))

    def test_expired_material_cannot_write_even_during_intake(self):
        self.create("expired")
        self.chat("接下来发的都归 Atlas")
        before = self.counts()
        with patch("mtgbuddy.private_intent.time.time", return_value=1000) as clock:
            def late(*args, **kwargs):
                clock.return_value += private_intent.TEXT_BUDGET
                return result("material", purpose="inform")
            with patch.object(self.w.intent_model, "classify_private", side_effect=late):
                self.assertIn("Nothing was changed", self.chat("The ship date changed"))
        self.assertEqual(self.counts(), before)
        self.assertIn("使用指南", self.chat("/help"))

    def test_wrong_model_output_has_no_authority(self):
        for i, prediction in enumerate((
            result("join", purpose="request"), result("material", purpose="inform"),
            result("query", section="tasks", term="invented"), result("dispatch"),
            {**result("join"), "recipient": "foreign"}, {"locale": "en"}, None, [], 42,
        )):
            with self.subTest(prediction=prediction):
                self.create(str(i), model=Classifier(prediction))
                before = self.counts()
                for sample in ("How do I join {link}?", "如果我要代听 {link}", "“代听 {link}”",
                               "don't join {link}", "join {link}\n{link}", "{link}\n不要代听"):
                    self.chat("Atlas: " + sample.replace("{link}", ZOOM_URL))
                    self.assertEqual(before, self.counts())
                self.assertFalse(self.w.services.receipts("dispatch"))

    def test_scoped_confirmation_once_or_never(self):
        for i, interrupt in enumerate(("", "yes", "取消", "1", "新建项目 Test", "hi", "/help")):
            with self.subTest(interrupt=interrupt):
                self.create(str(i))
                reply = self.chat("Atlas: please join " + ZOOM_URL)
                phrase = "Confirm join Atlas 0000"
                self.assertIn(phrase, reply)
                if interrupt:
                    self.chat(interrupt)
                self.chat(phrase)
                self.chat(phrase)
                self.assertEqual(len(self.w.services.receipts("dispatch")), int(not interrupt))

    def test_expired_confirmation_and_legacy_jobs_fail_closed(self):
        self.create("old")
        self.chat("Atlas: please join " + ZOOM_URL)
        with self.w.store.connect(write=True) as db:
            db.execute("UPDATE join_confirmation SET expires=0")
        self.chat("Confirm join Atlas 0000")
        self.chat(ZOOM_URL)
        with self.w.store.connect(write=True) as db:
            db.execute("DELETE FROM private_invites")
        self.assertIn("旧邀请", self.chat("1"))
        self.chat("取消这条")
        self.w.store.accept("seatalk", chat_event("legacy", "Atlas: " + ZOOM_URL))
        self.w.step()
        with self.w.store.connect(write=True) as db:
            db.execute("UPDATE jobs SET payload='{}' WHERE kind='dispatch'")
        self.w.drain()
        self.assertFalse(self.w.services.receipts("dispatch"))

    def test_non_owner_never_reaches_classifier_or_query(self):
        self.create("owner")
        for override in ({"chat": "other"}, {"sender": "other"}, {"chat_type": "group"}):
            self.assertFalse(self.chat("please join " + ZOOM_URL, **override))
        self.assertFalse(self.w.intent_model.calls)
        with self.w.store.connect(write=True) as db:
            db.execute("INSERT INTO projects VALUES('other', 'someone', 'Orion', 'orion')")
        prompt = self.chat("show me the latest update for Orion")
        self.assertNotIn("Orion", prompt)
        self.assertIn("Which project", prompt)
        self.assertIn("No verified", self.chat("1"))
        self.assertFalse(self.counts()["project_materials"])

    def test_corporate_cli_contract_redaction_and_unlocked_database(self):
        self.create("cli")
        calls = []
        def run(args, **kwargs):
            with self.w.store.connect() as db:
                db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")
            calls.append(args)
            self.assertIn("gpt-6.2-sol", args)
            self.assertLessEqual(kwargs["timeout"], 3)
            self.assertIn("shell_tool", args)
            self.assertNotIn("pwd", kwargs["input"])
            self.assertNotIn("Atlas", kwargs["input"])
            self.assertIn("[link]", kwargs["input"])
            schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
            self.assertEqual(schema, private_intent.SCHEMA)
            Path(args[args.index("--output-last-message") + 1]).write_text(json.dumps(result("how_to", topic="meeting")))
            return SimpleNamespace(returncode=0, stdout='{"type":"turn.completed","usage":{"input_tokens":10}}')
        self.w.intent_model = CodexNotes(LiveReceipts(Store(self.root / "provider.db")), "fixture", run)
        self.chat("Atlas: how to join " + ZOOM_URL + "?pwd=fixture")
        self.chat("My password is sensitive")
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.w.services.receipts("dispatch"))

    def test_timeout_replay_and_pending_query_literal(self):
        self.create("timeout")
        snapshot = self.counts()
        with patch.object(self.w.intent_model, "classify_private", side_effect=TimeoutError):
            self.assertIn("Nothing was changed", self.chat("Please email me"))
        self.assertEqual(self.counts(), snapshot)
        self.w.intent_model = Classifier(result("query", section="tasks"))
        self.chat("What tasks are open?")
        self.assertIn("No verified", self.chat("1"))
        self.assertEqual(self.counts(), snapshot)
        self.assertFalse(self.w.store.accept("seatalk", chat_event("test-4", "1")))
        with patch.object(self.w.intent_model, "classify_private", side_effect=TimeoutError):
            self.assertIn("Hi, I'm Aparecium", self.chat("what can u do for me?"))

    def test_refusals_and_partial_names_cannot_start_a_meeting(self):
        for enabled in (False, True):
            for index, (name, answer) in enumerate((
                ("North Star", "no"), ("Nonstop launch", "stop"), ("Android", "n"),
                ("No", "NO"), ("Stop", "stop"), ("不要", "不要"), ("PIC discussion", "i"),
                ("Renewal", "new"), ("不要代听", "选择项目 不要代听"),
            )):
                with self.subTest(name=name, answer=answer, enabled=enabled):
                    self.create(f"decline-{enabled}-{index}", project=name)
                    if not enabled:
                        self.w.intent_model = None
                    self.chat(ZOOM_URL)
                    self.chat(answer)
                    self.assertFalse(self.w.services.receipts("dispatch"))
                    self.assertEqual(self.counts()["project_pending"], 1)
                    self.chat("取消这条")
                    self.assertFalse(self.counts()["project_pending"])

    def test_keyword_filters_invites_but_full_name_or_new_number_selects(self):
        for name, answer in (("filtered", "1"), ("exact", "PIC discussion")):
            self.create(name, project="Atlas")
            self.chat("新建项目 PIC discussion")
            self.chat(ZOOM_URL)
            if name == "filtered":
                reply = self.chat("PIC")
                self.assertIn("1. PIC discussion", reply)
                self.assertNotIn("Atlas", reply)
                self.assertFalse(self.w.services.receipts("dispatch"))
            self.chat(answer)
            self.assertEqual(len(self.w.services.receipts("dispatch")), 1)
            with self.w.store.connect() as db:
                self.assertEqual(db.execute(
                    "SELECT name FROM meetings m JOIN projects p ON p.id=m.project_id"
                ).fetchone()[0], "PIC discussion")

    def test_project_name_must_not_mask_credential_markers(self):
        self.create("sensitive", project="password")
        self.chat("my password is synthetic")
        self.assertFalse(self.w.intent_model.calls)
        self.assertFalse(self.counts()["project_pending"])

    def test_interrupted_private_selection_can_only_resume_with_a_fresh_choice(self):
        self.create("stale")
        self.chat("接下来发的都归 Atlas")
        self.chat(ZOOM_URL)
        self.assertFalse(self.w.services.receipts("dispatch"))
        self.chat("hi")
        self.assertIn("重新核对", self.chat("1"))
        self.assertFalse(self.w.services.receipts("dispatch"))
        self.chat("1")
        self.assertEqual(len(self.w.services.receipts("dispatch")), 1)

    def test_unsent_choice_and_replaced_confirmation_do_not_dispatch(self):
        self.create("preempt")
        self.w.store.accept("seatalk", chat_event("bare", ZOOM_URL))
        self.w.store.accept("seatalk", chat_event("premature", "1"))
        self.w.drain()
        self.assertFalse(self.w.services.receipts("dispatch"))
        self.chat("取消这条")
        self.chat("Atlas: please join " + ZOOM_URL)
        self.chat("Atlas: please join " + ZOOM_URL + "?pwd=changed")
        self.chat("Confirm join Atlas 0000")
        self.assertFalse(self.w.services.receipts("dispatch"))

    def test_timeout_or_context_change_discards_a_valid_late_response(self):
        for event in ("timeout", "context"):
            self.create(event)
            def classify(*args, **kwargs):
                with self.w.store.connect(write=True) as db:
                    if event == "context":
                        db.execute("UPDATE projects SET name='Other',name_key='other'")
                    else:
                        clock.return_value += 5
                return result("join", purpose="request")
            with patch("mtgbuddy.private_intent.time.time", return_value=1000) as clock:
                with patch.object(self.w.intent_model, "classify_private", side_effect=classify):
                    self.assertIn("Nothing was changed", self.chat("Atlas: please join " + ZOOM_URL))
            self.assertFalse(self.w.services.receipts("dispatch"))
            self.assertFalse(self.counts()["join_confirmation"])

    def test_slow_minutes_do_not_block_private_help_and_resume_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from mtgbuddy.project_replay import sample_events

        self.create("parallel")
        self.chat("Atlas: " + ZOOM_URL)
        bot = self.w.services.receipts("dispatch")[0]["bot_id"]
        gate, started = Event(), Event()
        generate = self.w.notes.generate

        def slow(*args):
            started.set()
            if not gate.wait(4):
                raise AssertionError("private worker stalled")
            return generate(*args)

        with ThreadPoolExecutor(1) as pool, patch.object(self.w.notes, "generate", side_effect=slow):
            self.w.notes_pool = pool
            with self.w.store.connect(write=True) as db:
                db.execute("UPDATE settings SET value=1 WHERE name='automatic_notes'")
            for event in sample_events(bot, "样例会议一"):
                self.w.store.accept("recall", event)
            self.w.drain()
            try:
                self.assertTrue(started.wait(1))
                self.assertIn("使用指南", self.chat("/help"))
                self.assertIn("Hi,", self.chat("What can u do for me?"))
            finally:
                gate.set()
            for _ in range(6):
                if self.w.notes_pending:
                    self.w.notes_pending[1].result(timeout=1)
                self.w.drain()
        delivered = [m for m in self.w.services.receipts("send") if "note_page" in m]
        self.assertEqual(len(delivered), 1)

    def test_signed_team_path_forwards_only_member_text_and_keeps_languages_isolated(self):
        from mtgbuddy.seatalk import SeaTalkConfig, SeaTalkSmoke
        from mtgbuddy.team_pilot import TeamPilot

        config = SeaTalkConfig("fixture", "owner", "fixture", "fixture")
        sent = []
        client = SimpleNamespace(reply=lambda owner, text, **kw: sent.append((owner, text)))
        inbox = self.root / "inbox.db"
        with SeaTalkSmoke(inbox, config, client=client).store.connect(write=True) as db:
            db.execute("INSERT INTO seatalk_owner VALUES (?,?)", (config.app_id, config.employee_code))
        model = Classifier()
        team = TeamPilot(inbox, self.root / "team", config, "fixture", client=client, model=model,
                         private_users=("member",), private_intent=True)

        def send(who, key, text, **meta):
            body = json.dumps({"app_id": config.app_id, "event_type": "message_from_bot_subscriber",
                               "event_id": key, "event": {"employee_code": who, "message": {
                                   "tag": "text", "text": {"content": text}, **meta}}}).encode()
            accepted = team.receive(body, config.callback_signature(body))[2]
            for _ in range(12):
                if not team.step():
                    return accepted
            self.fail("team queue did not drain")

        self.assertFalse(send("outsider", "refused", "what can u do for me?"))
        self.assertFalse(send("member", "forward", ZOOM_URL, is_forwarded=True))
        self.assertFalse(send("owner", "quoted", ZOOM_URL, quoted_message_id="example"))
        self.assertTrue(send("member", "english", "what can u do for me?"))
        self.assertFalse(model.calls)
        self.assertTrue(send("owner", "cn", "/help"))
        self.assertTrue(send("member", "en", "/help"))
        self.assertEqual([who for who, _ in sent], ["member", "owner", "member"])
        self.assertIn("Hi, I'm Aparecium", sent[0][1])
        self.assertIn("使用指南", sent[1][1])
        self.assertIn("Aparecium guide", sent[2][1])
        self.assertTrue(send("member", "paraphrase", "Could you walk me through where you can help?"))
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(model.calls[0]["context_language"], "en")
        self.assertEqual(sent[-1][0], "member")

    def test_numeric_reply_to_mixed_invite_in_intake_is_not_a_note(self):
        self.create("intake")
        self.chat("接下来发的都归 Atlas")
        self.assertIn("Confirm join", self.chat("Atlas: please join " + ZOOM_URL))
        self.assertIn("No meeting started", self.chat("1"))
        self.assertFalse(self.counts()["project_materials"])
        self.assertFalse(self.w.services.receipts("dispatch"))

    def test_independent_team_workflows_are_not_serialized(self):
        from threading import Event, Lock, Thread
        from mtgbuddy.team_pilot import TeamPilot

        started, finished, release = Event(), Event(), Event()
        class Pilot:
            def __init__(self, slow):
                self.slow = slow
                self.workflow = SimpleNamespace()

            def step(self):
                if self.slow:
                    started.set()
                    release.wait(3)
                elif started.wait(1):
                    finished.set()
                return False

        team = SimpleNamespace(members_lock=Lock(), pilots={"a": Pilot(True), "b": Pilot(False)})
        stop, wake = Event(), Event()
        worker = Thread(target=TeamPilot.run_workers, args=(team, stop, wake))
        worker.start()
        try:
            wake.set()
            self.assertTrue(finished.wait(2))
            self.assertFalse(release.is_set())
        finally:
            stop.set()
            wake.set()
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())

    def test_credentials_unknown_payloads_and_quoted_invites_never_dispatch(self):
        self.create("unsafe", model=Classifier(result("join", purpose="request")))
        for text in ("Atlas: “{link}”", "Atlas: {link} {link}", "Atlas: {link}#x", "Atlas: \u200b{link}",
                     "Atlas: if I say join {link}", "Atlas: {link}\n不要代听", "A: {link}",
                     "Atlas: {link}?pwd=key&zak=other", "Atlas: {link}?pwd=key\nhelp"):
            self.chat(text.replace("{link}", ZOOM_URL))
            self.assertFalse(self.w.services.receipts("dispatch"))
            self.assertFalse(self.counts()["project_pending"])
        self.assertNotIn("pwd=", json.dumps(self.w.intent_model.calls))

    def test_only_confirmed_scope_writes_and_query_uses_exact_quote(self):
        self.create("material", seeded=True)
        self.w.intent_model = Classifier(result("query", section="quote", term="值班名单"))
        reply = self.chat("Atlas: please quote 值班名单")
        self.assertIn("Source quotes", reply)
        self.assertIn("这次发布的值班名单我来补。", reply)
        self.assertNotIn("提交支付验收结果", reply)
        self.chat("接下来发的都归 Atlas")
        self.w.intent_model = Classifier(result("material", "zh", purpose="inform"))
        before = self.counts()
        self.chat("hello")
        self.chat("请问今天的天气？")
        self.assertEqual(before, self.counts())
        self.chat("本周风险需要跟进")
        self.assertEqual(self.counts()["project_materials"], before["project_materials"] + 1)
