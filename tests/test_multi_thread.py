"""Signed offline replays, including upgrades from a single verified provider route."""
import json
import tempfile
import unittest
from pathlib import Path

from mtgbuddy.seatalk import SeaTalkHandler
from mtgbuddy.skills.project_progress.threads import MENTION, REMOVED, REPLY, _link
from mtgbuddy.team_pilot import TeamPilot
from mtgbuddy.thread_replay import GROUP, OWNER, ROOT, ROOT_LINK, START, ThreadReplay, message
from mtgbuddy.webhooks import running_server


MEMBER = "fixture-user"
FIRST = _link("first-share")
SECOND = _link("second-share")
LEGACY = {"group_id": "old-group", "thread_id": "old-callback", "shared_root_id": ROOT}


class Model:
    model = "fixture"
    cost = 0

    def __init__(self):
        self.inputs = []

    def classify_private(self, *args, **kwargs):
        raise AssertionError("An explicit thread command was routed to the classifier")

    def interpret_project(self, evidence, topics, *, attempt):
        self.inputs.append([entry["text"] for entry in evidence.values()])
        return []


class Replay(ThreadReplay):
    def __init__(self, root):
        self.recipients = []
        self.formats = []
        super().__init__(root)

    def team(self):
        self.model = Model()
        self.pilot = TeamPilot(self.inbox, self.root / "project", self.config, "unused",
                               client=self.client, private_users=(MEMBER,), model=self.model, private_intent=True, pdf_uploads=(),
                               thread_link=ROOT_LINK, thread_route=LEGACY, multi_thread=True)
        for pilot in self.pilot.pilots.values():
            pilot.thread_sync.clock = lambda: self.now
        self.pilot.primary.thread_sync.legacy.clock = lambda: self.now
        return running_server(self.pilot, background=False, handler=SeaTalkHandler)

    def post(self, path, payload, token=""):
        if path == "/messaging/v2/single_chat":
            assert payload["employee_code"] in (OWNER, MEMBER)
            self.recipients.append(payload["employee_code"])
            self.formats.append(payload["message"]["tag"])
            payload = {**payload, "employee_code": OWNER}
        return super().post(path, payload, token)

    def prove(self, port, thread, link="", *, employee=OWNER, group=GROUP, mid=None, **kwargs):
        msg = message(mid or "proof-" + thread, ("@Aparecium 绑定 " + link).strip(),
                      self.now, thread=thread, employee=employee)
        self.event(port, msg, kind=MENTION, group=group, **kwargs)

    def rows(self, employee=OWNER):
        with self.pilot.pilots[employee].workflow_store.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM project_thread_binding ORDER BY slot")]


class MultiThreadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runbot = Replay(Path(tmp.name))

    def test_shared_meeting_pdf_and_thread_guides_remain_cards(self):
        from mtgbuddy.private_intent import english_guide
        from mtgbuddy.recall import RecallClient
        from mtgbuddy.team_credit import TeamCredit

        run = self.runbot
        state = run.root / "project"
        pilot = TeamPilot(run.inbox, state, run.config, "unused", model=Model(), client=run.client,
                          private_intent=True, pdf_uploads=(), thread_link=ROOT_LINK,
                          thread_route=LEGACY, multi_thread=True, recall=RecallClient("fixture", self.fail),
                          team_credit=TeamCredit(state, initial_cents=100))
        workflow = pilot.primary.workflow
        for guide, title, expected in ((workflow.guide, "Aparecium 使用指南", "片段纪要"),
                                       (english_guide(workflow), "Aparecium guide", "partial notes")):
            self.assertIn("停止代听", guide)
            self.assertIn(expected, guide)
            self.assertIn("线程列表", guide)
            self.assertNotIn("线程纪要 2", guide)
            run.client.reply(OWNER, guide, card_title=title)
            self.assertEqual(run.formats[-1], "interactive_message")

    def test_project_directory_local_selection_and_no_reuse(self):
        run = self.runbot
        with run.team() as port:
            for name in ("Atlas", "Orion", "Empty"):
                run.chat(port, "新建项目 " + name)
            for project, root in (("Atlas", "alpha"), ("Orion", "one"), ("Atlas", "beta")):
                run.chat(port, project + "：绑定 " + _link(root))
                run.prove(port, root)
                run.event(port, message("data-" + root, "样例" + root, START+2, thread=root))
            listing = run.chat(port, "Atlas：线程列表")
            for value in ("1. 同步中", "2. 同步中", _link("alpha"), _link("beta")):
                self.assertIn(value, listing)
            self.assertNotIn(_link("one"), listing)
            self.assertNotIn(_link("alpha"), run.chat(port, "Orion：线程列表"))
            self.assertNotRegex(run.chat(port, "Orion：线程列表"), r"\d+\. |线程纪要 \d+")
            self.assertIn("还没有", run.chat(port, "Empty：线程列表"))
            self.assertIn("项目", run.chat(port, "解绑线程 1"))
            self.assertEqual(len(run.rows()), 3)
            self.assertIn("请选择一条", run.chat(port, "Atlas：线程纪要"))
            run.chat(port, "Atlas：线程纪要 2")
            run.chat(port, "Orion：线程纪要")
            self.assertEqual(run.model.inputs, [["样例beta"], ["样例one"]])
            self.assertIn("已解除", run.chat(port, "Atlas：解绑线程 1"))
            self.assertNotIn("2. ", run.chat(port, "Atlas：线程列表"))
        with run.team() as port:
            run.chat(port, "Atlas：绑定 " + _link("again"))
            self.assertIn("没有匹配", run.chat(port, "Atlas：解绑线程 1"))
            listing = run.chat(port, "Atlas：有哪些线程？")
            self.assertIn("2. 同步中", listing)
            self.assertIn("3. 待确认", listing)
            self.assertNotIn("alpha", listing)
            self.assertEqual(run.reads, [])

    def test_unscoped_number_cannot_switch_projects_after_unlink_and_restart(self):
        run = self.runbot
        with run.team() as port:
            for name, link in (("Atlas", FIRST), ("Beta", SECOND)):
                run.chat(port, "新建项目 " + name)
                run.chat(port, name + "：绑定 " + link)
            run.prove(port, "second-share")
            self.assertIn("项目", run.chat(port, "解绑线程 1"))
            self.assertIn("已解除", run.chat(port, "Atlas：解绑线程 1"))
            remaining = run.rows()
        with run.team() as port:
            for cmd in ("暂停线程同步 1", "解绑线程 1"):
                self.assertIn("项目", run.chat(port, cmd))
                self.assertEqual(run.rows(), remaining)
            self.assertIn("已暂停", run.chat(port, "Beta：暂停线程同步"))
            self.assertIn("已解除", run.chat(port, "Beta：解绑线程"))

    def test_upgrade_rebuilds_local_choices_and_expires_old_prompts(self):
        run = self.runbot
        with run.team() as port:
            for name, link in (("Atlas", FIRST), ("Beta", SECOND)):
                run.chat(port, "新建项目 " + name)
                run.chat(port, name + "：绑定 " + link)
            run.prove(port, "opaque")
            run.chat(port, "Beta：线程状态")
            before = run.rows()
            with run.pilot.workflow_store.connect(write=True) as db:
                db.execute("DROP TABLE project_thread_number")
        with run.team() as port:
            run.chat(port, "确认绑定 1")
            self.assertEqual(run.rows(), before)
            with run.pilot.workflow_store.connect() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT local_number FROM project_thread_number")], [1, 1])
            self.assertIn(SECOND, run.chat(port, "Beta：线程状态"))
            self.assertIn("已绑定", run.chat(port, "确认"))
            self.assertIn("直接发送", run.chat(port, "Beta：线程纪要 2"))

    def test_no_fabricated_links_and_no_cross_project_confirmation(self):
        run = self.runbot
        with run.team() as port:
            for name, link in (("Atlas", FIRST), ("Beta", SECOND)):
                run.chat(port, "新建项目 " + name)
                run.chat(port, name + "：绑定 " + link)
            run.prove(port, "opaque")
            self.assertIn("多个项目", run.outgoing[-1])
            run.chat(port, "确认绑定 1")
            self.assertEqual([r["state"] for r in run.rows()], ["pending", "pending"])
            review = run.chat(port, "Beta：线程状态")
            self.assertIn(SECOND, review)
            self.assertNotIn(FIRST, review)
            self.assertIn("已绑定", run.chat(port, "确认"))
            self.assertEqual([r["state"] for r in run.rows()], ["pending", "active"])
            run.event(port, message("new", "@Aparecium 绑定到 Beta", START, thread="hidden-root"), kind=MENTION)
            listing = run.chat(port, "Beta：线程列表")
            self.assertIn("未提供", listing)
            self.assertNotIn("hidden-root", listing)
            self.assertIn(SECOND, listing)

    def test_both_dm_forms_and_scoped_controls(self):
        run = self.runbot
        with run.team() as port:
            guide = run.chat(port, "/help")
            self.assertEqual(run.formats[-1], "interactive_message")
            self.assertIn("上传 PDF", guide)
            for term in ("项目名：绑定", "绑定 根消息链接", "线程纪要", "解绑线程", "线程列表", "再次查看完整指南"):
                self.assertIn(term, guide)
            self.assertNotIn("补同步", guide)
            run.chat(port, "新建项目 Atlas")
            reply = run.chat(port, "Demo AI Assistant: 绑定 " + FIRST)
            self.assertIn("没有找到「Demo AI Assistant」", reply)
            self.assertIn("1. Atlas", reply)
            self.assertIn("已登记", run.chat(port, "新建项目 Demo AI Assistant"))
            self.assertIn("已登记", run.chat(port, "Demo AI Assistant: 绑定 " + FIRST))
            self.assertIn("已登记", run.chat(port, "绑定 " + FIRST))
            self.assertIn("2. Demo AI Assistant", run.chat(port, "绑定 " + SECOND))
            self.assertIn("已登记", run.chat(port, "2"))
            self.assertEqual(len(run.rows()), 2)
            self.assertIn("请选择一条", run.chat(port, "解绑线程"))
            run.prove(port, "second-callback", SECOND)
            run.prove(port, "first-share")
            self.assertEqual([r["state"] for r in run.rows()], ["active", "active"])
            self.assertIn("已归入", run.chat(port, "Atlas：绑定 " + FIRST))
            delivered = len(run.recipients)
            empty = run.chat(port, "Demo AI Assistant：线程纪要 2")
            self.assertEqual(len(run.recipients), delivered + 1)
            self.assertIn("Demo AI Assistant：线程纪要 2", empty)
            for phrase in ("北京时间", "同步前", "无需重新绑定"):
                self.assertIn(phrase, empty)
            self.assertFalse(run.model.inputs)
            run.event(port, message("same-mid", "样例甲周五", START+1, thread="first-share"))
            run.event(port, message("same-mid", "样例乙周二", START+1, thread="second-callback"))
            self.assertIn("请选择一条", run.chat(port, "Demo AI Assistant：线程纪要"))
            self.assertIn("没有匹配", run.chat(port, "Atlas：解绑线程 2"))
            self.assertIn("请选择一条", run.chat(port, "暂停线程同步"))
            self.assertIn("已暂停", run.chat(port, "暂停线程同步 1"))
            self.assertEqual([r["state"] for r in run.rows()], ["paused", "active"])
            run.event(port, message("paused", "样例不应出现", START+2, thread="first-share"))
        with run.team() as port:
            self.assertIn("已暂停", run.chat(port, "线程状态"))
            quotes = run.chat(port, "Demo AI Assistant：查看原文 样例")
            self.assertIn("样例甲周五", quotes)
            self.assertIn("样例乙周二", quotes)
            self.assertNotIn("不应出现", quotes)
            self.assertIn("second-share", quotes)
            self.assertIn("未找到", run.chat(port, "Atlas：查看原文 样例"))
            run.chat(port, "Demo AI Assistant：线程纪要 2")
            self.assertEqual(run.model.inputs, [["样例乙周二"]])
            self.assertIn("已继续", run.chat(port, "继续线程同步 " + FIRST))
            self.assertIn("已解除", run.chat(port, "解绑线程 " + SECOND))
            result = run.chat(port, "Demo AI Assistant：查看原文 样例")
            self.assertIn("样例甲周五", result)
            self.assertNotIn("样例乙周二", result)
            self.assertEqual(run.reads, [])

    def test_only_own_signed_confirmation_then_ordinary_replies(self):
        run = self.runbot
        with run.team() as port:
            for employee in (OWNER, MEMBER):
                run.chat(port, "新建项目 Atlas", employee=employee)
                run.chat(port, "Atlas：绑定+" + FIRST, employee=employee)
            run.prove(port, "first-share", signature="", expected=401)
            run.prove(port, "first-share", employee="not-allowed")
            run.event(port, message("early", "未确认", START, thread="first-share"))
            self.assertEqual([run.rows(u)[0]["state"] for u in (OWNER, MEMBER)], ["pending", "pending"])
            run.now += 3
            run.prove(port, "first-share", employee=MEMBER)
            self.assertEqual(run.recipients[-1], MEMBER)
            self.assertEqual(run.rows()[0]["state"], "pending")
            for msg, group in [
                (message("stale", "样例过早", START+1, thread="first-share"), GROUP),
                (message("wrong", "样例错群", START+4, thread="first-share"), "wrong"),
                (message("other", "样例错线程", START+4, thread="other"), GROUP),
            ]:
                run.event(port, msg, group=group)
            normal = message("ordinary", "样例普通回复", START+4, thread="first-share", employee="colleague")
            run.event(port, normal)
            run.event(port, normal)
            answer = run.chat(port, "Atlas：查看原文 样例", employee=MEMBER)
            self.assertEqual(answer.count("样例普通回复"), 1)
            self.assertNotRegex(answer, "过早|错群|错线程")
            self.assertEqual(run.recipients[-1], MEMBER)
            self.assertIn("未找到", run.chat(port, "Atlas：查看原文 样例"))
            run.prove(port, "first-share", mid="own-proof")
            run.event(port, message("both", "共同可见", START+6, thread="first-share"))
            for employee in (OWNER, MEMBER):
                self.assertIn("共同可见", run.chat(port, "Atlas：查看原文 共同", employee=employee))
            run.chat(port, "解绑线程", employee=MEMBER)
            self.assertIn("共同可见", run.chat(port, "Atlas：查看原文 共同"))
            self.assertEqual(run.rows(MEMBER), [])
            for root in ("another", "and-more"):
                run.chat(port, "Atlas: 绑定 " + _link(root), employee=MEMBER)
                run.prove(port, root, employee=MEMBER)
            self.assertEqual(len(run.rows(MEMBER)), 2)
            self.assertEqual(len(run.rows()), 1)

    def test_old_schema_old_source_and_route_survive_upgrade_and_removal(self):
        run = self.runbot
        with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
            run.chat(port, "新建项目 Legacy")
            run.chat(port, "Legacy：绑定 " + ROOT_LINK)
            run.event(port, message("old", "历史演练", START+1), group="old-group")
        with run.pilot.workflow_store.connect(write=True) as db:
            db.executescript("""
                ALTER TABLE project_thread_binding RENAME TO fixture;
                CREATE TABLE project_thread_binding (
                  owner TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
                  binding_key TEXT NOT NULL, thread_id TEXT NOT NULL, group_id TEXT, state TEXT NOT NULL,
                  nonce TEXT, since INTEGER NOT NULL, expires INTEGER, bound_at INTEGER, binding_message TEXT);
                INSERT INTO project_thread_binding SELECT owner,project_id,binding_key,thread_id,group_id,
                  state,nonce,since,expires,bound_at,binding_message FROM fixture;
                DROP TABLE fixture;
                DROP TABLE project_thread_offer;
                CREATE TABLE project_thread_offer (owner TEXT PRIMARY KEY,thread_id TEXT NOT NULL,
                  group_id TEXT NOT NULL,message_id TEXT NOT NULL,sent_at INTEGER NOT NULL);
                INSERT INTO project_thread_offer VALUES ('other','older','group','message',1);
            """)
            previous = dict(db.execute("SELECT * FROM project_thread_binding").fetchone())
        for _ in range(2):
            with run.team() as port:
                self.assertEqual({k: run.rows()[0][k] for k in previous}, previous)
                self.assertIn("历史演练", run.chat(port, "Legacy：查看原文 演练"))
                with run.pilot.workflow_store.connect() as db:
                    self.assertEqual(db.execute("SELECT thread_id FROM project_thread_offer").fetchone()[0], "older")
        with run.team() as port:
            run.now += 10
            run.chat(port, "Legacy: 绑定 " + FIRST)
            run.prove(port, "new", FIRST)
            run.event(port, message("fresh", "新演练", START+11, thread="old-callback"), group="old-group")
            run.event(port, message("fake", "错演练", START+11), group="old-group")
            answer = run.chat(port, "Legacy：查看原文 演练")
            self.assertIn("新演练", answer)
            self.assertNotIn("错演练", answer)
            run.submit(port, REMOVED, {"group_id": GROUP})
            self.assertEqual([r["thread_id"] for r in run.rows()], [ROOT])

    def test_concurrent_offers_and_project_names(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "新建项目 Beta")
            run.prove(port, "one")
            run.prove(port, "two")
            run.chat(port, "1")
            run.chat(port, "2")
            self.assertEqual([(r["thread_id"], r["state"]) for r in run.rows()],
                             [("one", "active"), ("two", "active")])
            run.event(port, message("third", "@Aparecium 绑定到 Atlas", START, thread="three"), kind=MENTION)
            self.assertEqual(len(run.rows()), 3)
            run.event(port, message("reply", "样例第二条", START+1, thread="two"))
            self.assertIn("未找到", run.chat(port, "Atlas：查看原文 样例"))
            self.assertIn("样例第二条", run.chat(port, "Beta：查看原文 样例"))
            run.submit(port, REMOVED, {"group_id": GROUP})
            self.assertEqual(run.rows(), [])

    def test_ambiguous_project_and_invalid_links(self):
        run = self.runbot
        with run.team() as port:
            for name in ("Alpha A", "Alpha B"):
                run.chat(port, "新建项目 " + name)
            for link in (FIRST.replace(".io/", ".io.invalid/"), FIRST + "&message_id=two", FIRST + "#extra"):
                self.assertIn("根消息", run.chat(port, "Alpha A: 绑定 " + link))
            self.assertEqual(run.rows(), [])
            self.assertIn("匹配到多个", run.chat(port, "Alpha: 绑定 " + FIRST))
            run.chat(port, "2")
            self.assertIn("Alpha B", run.chat(port, "线程状态"))
            run.prove(port, "unrelated")
            self.assertEqual(run.rows()[0]["state"], "pending")
            run.prove(port, "confirmed", FIRST)
            run.chat(port, "Alpha A: 绑定 " + SECOND)
            run.prove(port, "confirmed", SECOND, mid="pair-again")
            self.assertEqual([row["state"] for row in run.rows()], ["active", "pending"])

    def test_cancel_replay_and_removed_offer_cannot_restore_access(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.prove(port, "first-share")
            run.chat(port, "取消这条")
            run.chat(port, "Atlas：绑定 " + FIRST)
            self.assertEqual(run.rows()[0]["state"], "pending")
            run.prove(port, "first-share")  # Duplicate of the cancelled proof.
            self.assertEqual(run.rows()[0]["state"], "pending")
            run.prove(port, "first-share", mid="confirm")
            self.assertIn("已解除", run.chat(port, "解绑线程 1"))
            run.prove(port, "first-share", mid="confirm")
            self.assertEqual(run.rows(), [])
            run.prove(port, "next")
            run.submit(port, REMOVED, {"group_id": GROUP})
            with run.pilot.workflow_store.connect() as db:
                for table in ("project_pending", "project_thread_offer"):
                    self.assertFalse(db.execute(f"SELECT 1 FROM {table} WHERE owner=?", (OWNER,)).fetchone())
            run.chat(port, "Atlas：绑定 " + FIRST)
            self.assertIn("没有匹配", run.chat(port, "解绑线程 1"))
            self.assertEqual(run.rows()[0]["slot"], 2)

    def test_queued_quotes_and_minutes_do_not_survive_unlink_and_rebind(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.prove(port, "first-share")
            run.event(port, message("data", "待撤销的文字", START+1, thread="first-share"))
            pilot = run.pilot.primary
            for tag, cmd in (("summary", "线程纪要"), ("quote", "查看原文 撤销")):
                pilot.receive_command(tag, OWNER, "Atlas: " + cmd)
                self.assertTrue(pilot._relay())
                self.assertTrue(pilot.workflow.step())
                if tag == "summary":
                    self.assertTrue(pilot.workflow.step())  # Initial acknowledgement.
                    self.assertTrue(pilot._thread_job())
            # Drain only the queued quote computation before the actual delivery.
            with pilot.workflow_store.connect(write=True) as db:
                answer = db.execute("SELECT * FROM jobs WHERE kind='project_answer' AND state='queued'").fetchone()
                pilot.workflow._project_job(db, answer, json.loads(answer["payload"]))
                db.execute("UPDATE jobs SET state='done' WHERE id=?", (answer["id"],))
                self.assertIn("已解除", pilot.thread_sync.command(db, "解绑线程", "remove"))
                project = db.execute("SELECT * FROM projects WHERE owner=?", (OWNER,)).fetchone()
                pilot.thread_sync.command(db, "绑定 " + FIRST, "again", project)
            before = len(run.outgoing)
            run.prove(port, "first-share", mid="second-proof")
            delivered = run.outgoing[before:]
            self.assertIn("已绑定", delivered[-1])
            self.assertNotRegex("".join(delivered), "待撤销的文字|背景|打开原线程")
            with pilot.workflow_store.connect() as db:
                blocked = [json.loads(row[0]) for row in db.execute(
                    "SELECT payload FROM jobs WHERE kind='send' AND state='blocked'")]
            self.assertEqual(len(blocked), 2)
            self.assertTrue(any("thread_minutes_scope" in row for row in blocked))
            self.assertTrue(any("quote_scope" in row for row in blocked))
            self.assertIn("未找到", run.chat(port, "Atlas: 查看原文 撤销"))

    def test_pending_summary_does_not_switch_to_new_binding(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.prove(port, "first-share")
            # Empty discussions now answer immediately. Queue an actual summary before rebinding.
            run.event(port, message("original", "上一轮文字", START+1, thread="first-share"))
            pilot = run.pilot.primary
            with pilot.workflow_store.connect(write=True) as db:
                project = db.execute("SELECT * FROM projects WHERE owner=?", (OWNER,)).fetchone()
                self.assertIn("正在整理", pilot.thread_sync.command(db, "线程纪要", "queued", project))
                pilot.thread_sync.command(db, "解绑线程", "unlink", project)
                pilot.thread_sync.command(db, "绑定 " + FIRST, "rebind", project)
            for msg, kind in ((message("again", "绑定", START, thread="first-share"), MENTION),
                              (message("new", "新一轮文字", START+1, thread="first-share"), REPLY)):
                pilot.receive_group_event(kind, START+2, {"group_id": GROUP, "message": msg})
            self.assertTrue(pilot._thread_job())
            self.assertFalse(run.model.inputs)

    def test_private_review_then_new_replies_and_minutes_only(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Demo AI")
            self.assertIn("@Aparecium 绑定", run.chat(port, "Demo AI: 绑定 " + FIRST))
            run.prove(port, "opaque")
            self.assertIn("回复「确认」", run.outgoing[-1])
            self.assertIn(FIRST, run.outgoing[-1])
            self.assertIn("Demo AI", run.outgoing[-1])
            self.assertEqual(run.recipients[-1], OWNER)
            run.event(port, message("early", "样例提前", START, thread="opaque"))
            run.now += 3
            self.assertIn("已绑定", run.chat(port, "确认"))
            self.assertEqual(run.rows()[0]["since"], run.now + 1)
            run.event(port, message("same-second", "样例同秒", run.now, thread="opaque"))
            run.event(port, message("late", "样例延迟", START+1, thread="opaque"))
            run.event(port, message("wrong", "样例错群", run.now+1, thread="opaque"), group="another")
            run.event(port, message("right", "样例正确", run.now+1, thread="opaque"))
            self.assertNotIn("已绑定", run.chat(port, "确认"))
            run.prove(port, "opaque")
            run.chat(port, "Demo AI：线程纪要")
            self.assertEqual(run.model.inputs, [["样例正确"]])
            self.assertIn("样例正确", run.chat(port, "Demo AI：查看原文 样例"))
            self.assertEqual(len(run.rows()), 1)
            self.assertEqual(run.reads, [])

    def test_mention_choices_are_user_scoped_and_cannot_be_guessed(self):
        run = self.runbot
        with run.team() as port:
            for user in (MEMBER, OWNER):
                run.chat(port, "新建项目 Atlas", employee=user)
                run.chat(port, "Atlas: 绑定 " + FIRST, employee=user)
            run.chat(port, "Atlas: 绑定 " + SECOND)
            run.prove(port, "opaque", signature="", expected=401)
            run.prove(port, "opaque", employee="stranger")
            run.chat(port, "确认绑定 1")
            self.assertEqual([r["state"] for r in run.rows()], ["pending", "pending"])
            run.prove(port, "opaque")
            self.assertIn("确认绑定 序号", run.outgoing[-1])
            run.chat(port, "确认绑定 1", employee=MEMBER)
            self.assertEqual(run.rows(MEMBER)[0]["state"], "pending")
            for cmd in ("确认", "2", "确认绑定 999"):
                run.chat(port, cmd)
                self.assertEqual([r["state"] for r in run.rows()], ["pending", "pending"])
            self.assertIn("已绑定", run.chat(port, "确认绑定 2"))
            run.chat(port, "确认绑定 1")
            self.assertEqual([r["state"] for r in run.rows()], ["pending", "active"])
            run.chat(port, "解绑线程 2")
            run.prove(port, "opaque")  # Replayed mention must not pair with the remaining slot.
            run.chat(port, "确认绑定 1")
            self.assertEqual(run.rows()[0]["state"], "pending")

    def test_unrelated_turn_rename_expiry_and_undelivered_review(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.prove(port, "opaque")
            run.chat(port, "/help")
            self.assertIn("线程状态", run.chat(port, "确认"))
            run.chat(port, "线程状态")
            run.chat(port, "项目改名 Atlas：Beta")
            self.assertIn("线程状态", run.chat(port, "确认绑定 1"))
            self.assertIn("Beta", run.chat(port, "线程状态"))
            run.now += 601
            self.assertIn("线程状态", run.chat(port, "确认绑定 1"))
            run.chat(port, "线程状态")
            with run.pilot.workflow_store.connect(write=True) as db:
                db.execute("UPDATE jobs SET state='blocked' WHERE job_key IN (SELECT prompt_key FROM project_thread_review)")
            self.assertIn("线程状态", run.chat(port, "确认"))
            self.assertEqual(run.rows()[0]["state"], "pending")
            self.assertIn("回复「确认」", run.chat(port, "Beta: 线程纪要"))
            self.assertIn("已绑定", run.chat(port, "确认"))

    def test_ambiguous_routes_and_revocation_prevent_stale_confirmation(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.prove(port, "A")
            run.prove(port, "B")
            self.assertIn("无法区分", run.chat(port, "确认绑定 1"))
            self.assertEqual(run.rows()[0]["state"], "pending")
            run.submit(port, REMOVED, {"group_id": GROUP})
            run.chat(port, "确认绑定 1")
            self.assertEqual(run.rows()[0]["state"], "pending")
            run.now += 1
            run.prove(port, "C")
            run.chat(port, "解绑线程 1")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.prove(port, "C")
            run.chat(port, "确认绑定 2")
            self.assertEqual(run.rows()[0]["state"], "pending")
            run.prove(port, "D")
            run.prove(port, "E")
            run.prove(port, "E", FIRST, mid="explicit")
            self.assertEqual(run.rows()[0]["callback_thread_id"], "E")
            self.assertEqual(run.rows()[0]["state"], "active")

    def _old_prompt(self, *, status="done", duplicate=False):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            with run.pilot.workflow_store.connect(write=True) as db:
                db.execute("DELETE FROM settings WHERE name='thread_review_migrated'")
                db.execute("DROP TABLE project_thread_review")
                for i in range(2 if duplicate else 1):
                    mid = "old-" + str(i)
                    db.execute("INSERT INTO project_thread_proof VALUES(?,?,?,?)", (OWNER, GROUP, "callback"+str(i), mid))
                    db.execute("INSERT INTO jobs(job_key,kind,state,payload) VALUES(?,'send',?,'{}')",
                               ("thread-prompt:" + mid, status))

    def test_upgrade_explicit_confirmation_without_second_mention(self):
        self._old_prompt()
        run = self.runbot
        with run.team() as port:
            self.assertEqual(run.rows()[0]["state"], "pending")
            self.assertIn("已绑定", run.chat(port, "确认绑定 1"))
            self.assertEqual(run.rows()[0]["callback_thread_id"], "callback0")
            self.assertEqual(run.rows()[0]["thread_id"], "first-share")
            run.chat(port, "解绑线程 1")
            run.chat(port, "Atlas: 绑定 " + FIRST)
        with run.team() as port:
            run.chat(port, "确认绑定 2")
            self.assertEqual(run.rows()[0]["state"], "pending")

    def test_upgrade_short_confirmation_needs_a_new_delivered_question(self):
        self._old_prompt()
        run = self.runbot
        with run.team() as port:
            self.assertIn("线程状态", run.chat(port, "确认"))
            self.assertIn("回复「确认」", run.chat(port, "线程状态"))
        with run.team() as port:
            self.assertIn("已绑定", run.chat(port, "确认"))
            run.event(port, message("after", "升级样例", START+2, thread="callback0"))
            self.assertIn("升级样例", run.chat(port, "Atlas: 查看原文 样例"))

    def test_upgrade_ambiguous_or_failed_old_prompts_cannot_activate(self):
        for status, duplicate in (("blocked", False), ("done", True)):
            with self.subTest(status=status, duplicate=duplicate), tempfile.TemporaryDirectory() as root:
                self.runbot = run = Replay(Path(root))
                self._old_prompt(status=status, duplicate=duplicate)
                with run.team() as port:
                    self.assertNotIn("回复「确认」", run.chat(port, "线程状态"))
                    run.chat(port, "确认绑定 1")
                    self.assertEqual(run.rows()[0]["state"], "pending")

    def test_zoom_confirmation_and_thread_confirmation_stay_separate(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            with run.pilot.workflow_store.connect(write=True) as db:
                project = db.execute("SELECT id FROM projects").fetchone()[0]
                db.execute("INSERT INTO join_confirmation VALUES(?,?,?,?,?,?,?,?,?)",
                           (OWNER, OWNER, project, "Atlas", "fixture", "https://zoom.us/j/10000000001",
                            "确认代听 Atlas 0001", run.now+60, "registered"))
            run.prove(port, "opaque")
            self.assertIn("回复「确认绑定」", run.outgoing[-1])
            run.chat(port, "确认")
            self.assertEqual(run.rows()[0]["state"], "pending")
            self.assertIn("已绑定", run.chat(port, "确认绑定"))
            with run.pilot.workflow_store.connect() as db:
                self.assertFalse(db.execute("SELECT 1 FROM meetings").fetchone())
                self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind='dispatch'").fetchone())

    def test_expired_proof_and_later_registration_cannot_inherit_a_choice(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.prove(port, "opaque")
            run.chat(port, "Atlas: 绑定 " + SECOND)
            run.chat(port, "确认绑定 2")
            self.assertEqual([r["state"] for r in run.rows()], ["pending", "pending"])
            run.now += 7*86400+1
            self.assertNotIn("回复「确认」", run.chat(port, "线程状态"))
            run.chat(port, "确认绑定 1")
            self.assertEqual([r["state"] for r in run.rows()], ["pending", "pending"])

    def test_status_recovery_keeps_legacy_route_and_rejects_unrelated_thread(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Old")
            run.chat(port, "Old: 绑定 " + ROOT_LINK)
            run.event(port, message("old", "原讨论", START+1, thread="old-callback"), group="old-group")
            before = run.rows()[0]
            run.chat(port, "新建项目 New")
            run.chat(port, "New: 绑定 " + SECOND)
            run.prove(port, "new-callback")
            self.assertIn("回复「确认」", run.chat(port, "线程状态"))
            self.assertIn("已绑定", run.chat(port, "确认"))
            self.assertEqual(run.rows()[0], before)
            run.event(port, message("new", "新讨论", START+2, thread="new-callback"))
            self.assertIn("未找到", run.chat(port, "Old: 查看原文 新讨论"))
            self.assertIn("新讨论", run.chat(port, "New: 查看原文 新讨论"))
            self.assertEqual(run.reads, [])

    def test_unseen_pre_removal_mention_arriving_after_restart_is_not_new_access(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.now += 5
            run.submit(port, REMOVED, {"group_id": GROUP})
        with run.team() as port:
            run.now += 2
            for offset in (1, 5):
                stale = message("late-" + str(offset), "@Aparecium 绑定", START+offset, thread="opaque")
                run.event(port, stale, kind=MENTION)
                run.chat(port, "确认绑定 1")
                self.assertEqual(run.rows()[0]["state"], "pending")
            run.prove(port, "opaque", mid="fresh")
            self.assertIn("已绑定", run.chat(port, "确认"))

    def test_delayed_removal_compares_to_mention_instead_of_later_private_reply(self):
        run = self.runbot
        with run.team() as port:
            run.chat(port, "新建项目 Atlas")
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.prove(port, "opaque")
            run.now += 8
            run.chat(port, "确认")
            self.assertEqual(run.rows()[0]["state"], "active")
            run.now = START + 3  # Removal happened between mention and DM but arrived last.
            run.submit(port, REMOVED, {"group_id": GROUP})
            self.assertEqual(run.rows(), [])
            run.now = START + 10
            run.chat(port, "Atlas: 绑定 " + FIRST)
            run.prove(port, "opaque", mid="after-rejoin")
            self.assertIn("已绑定", run.chat(port, "确认"))
            run.now = START + 3
            run.submit(port, REMOVED, {"group_id": GROUP})
            self.assertEqual(run.rows()[0]["state"], "active")
