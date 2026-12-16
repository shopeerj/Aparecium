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

    def test_both_dm_forms_and_scoped_controls(self):
        run = self.runbot
        with run.team() as port:
            guide = run.chat(port, "/help")
            self.assertEqual(run.formats[-1], "interactive_message")
            self.assertIn("上传 PDF", guide)
            for term in ("项目名：绑定", "绑定 根消息链接", "线程纪要 2", "解绑线程 2", "再次查看完整指南"):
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
            pilot = run.pilot.primary
            with pilot.workflow_store.connect(write=True) as db:
                project = db.execute("SELECT * FROM projects WHERE owner=?", (OWNER,)).fetchone()
                pilot.thread_sync.command(db, "线程纪要", "queued", project)
                pilot.thread_sync.command(db, "解绑线程", "unlink", project)
                pilot.thread_sync.command(db, "绑定 " + FIRST, "rebind", project)
            for msg, kind in ((message("again", "绑定", START, thread="first-share"), MENTION),
                              (message("new", "新一轮文字", START+1, thread="first-share"), REPLY)):
                pilot.receive_group_event(kind, START+2, {"group_id": GROUP, "message": msg})
            self.assertTrue(pilot._thread_job())
            self.assertFalse(run.model.inputs)
