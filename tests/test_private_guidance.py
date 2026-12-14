import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy.dry_run import ZOOM_URL, chat_event, workflow_for
from mtgbuddy.project_replay import FixtureProjectModel


class PrivateGuidanceTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.workflow = workflow_for(self.root, projects=True, tracking_model=FixtureProjectModel())
        self.sequence = 0

    def chat(self, text, *, responses=1):
        self.sequence += 1
        before = len(self.workflow.services.receipts("send"))
        self.workflow.store.accept("seatalk", chat_event(str(self.sequence), text))
        self.workflow.drain()
        replies = self.workflow.services.receipts("send")[before:]
        self.assertEqual(len(replies), responses, text)
        return replies[-1]["text"]

    def state(self):
        tables = ("projects", "project_chat_context", "project_pending", "project_materials",
                  "project_sources", "meetings")
        with self.workflow.store.connect() as db:
            return {table: [tuple(r) for r in db.execute("SELECT * FROM " + table)] for table in tables}

    def test_capabilities_with_or_without_projects_and_dynamic_availability(self):
        for question in ("你可以做什么", "你能帮我做什么？", "我想了解你有什么能力", "  你好！", "你支持哪些功能", "what can you do?"):
            with self.subTest(question=question):
                prior = self.state()
                result = self.chat(question)
                self.assertIn("我是 Aparecium", result)
                for term in ("Zoom", "项目名", "待办", "/help"):
                    self.assertIn(term, result)
                for term in ("PDF", "群聊", "线程", "暂存", "归哪个项目"):
                    self.assertNotIn(term, result)
                for command in self.workflow.team_views:
                    self.assertIn(command, self.chat("/help"))
                self.assertEqual(prior, self.state())
            if question == "你可以做什么":
                self.chat("新建项目 Atlas")
        self.workflow = workflow_for(self.root / "meetings")
        result = self.chat("你是谁")
        self.assertIn("Zoom", result)
        self.assertNotIn("项目名", result)
        self.assertNotIn("待办", result)

    def test_pending_selection_survives_side_questions_and_unrelated_requests(self):
        self.chat("新建项目 Atlas")
        self.chat("新建项目 Orion")
        self.assertIn("归哪个项目", self.chat("计划周五发布"))
        before = self.state()
        with patch.object(FixtureProjectModel, "interpret_project", side_effect=AssertionError("unexpected model")):
            for text, expected in (("你可以做什么", "我是 Aparecium"),
                                   ("今天天气怎么样？", "暂时不支持"),
                                   ("帮我生成一张海报", "暂时不支持"),
                                   ("这个是什么意思？", "还没理解"),
                                   ("/unknown", "没有这个命令"),
                                   ("帮我代听", "Zoom"),
                                   ("请帮我整理会议纪要", "Zoom"),
                                   ("可以帮我写份报告吗", "暂时不支持"),
                                   ("怎么查看纪要？", "查看纪要"),
                                   ("怎么新建项目？", "新建项目 Atlas"),
                                   ("支持上传 PDF 吗？", "尚未启用")):
                with self.subTest(text=text):
                    result = self.chat(text)
                    self.assertIn(expected, result)
                    self.assertIn("/help", result)
                    self.assertNotIn("归哪个项目", result)
                    self.assertEqual(before, self.state())
        self.chat("1")
        state = self.state()
        self.assertFalse(state["project_pending"])
        self.assertEqual(len(state["project_materials"]), 1)
        self.assertFalse(self.workflow.services.receipts("dispatch"))

    def test_continuous_input_and_explicit_notes_still_work(self):
        self.chat("新建项目 Atlas")
        self.chat("接下来发的都归 Atlas")
        before = self.state()
        self.chat("你可以做什么")
        self.chat("帮我代听")
        self.chat("明天会下雨吗")
        self.assertEqual(before, self.state())
        for note in ("会议讨论了天气对配送的影响", "备注：你可以做什么？", "补充：风险仍待确认"):
            self.chat(note)
        self.assertEqual(len(self.state()["project_materials"]), 3)
        self.assertIn("没有可核对", self.chat("Atlas：最新进展？", responses=2))
        self.assertIn("没有可核对", self.chat("Atlas 帮我查一下待办", responses=2))
        self.assertIn("结束连续录入", self.chat("结束录入"))
        self.assertIn("归哪个项目", self.chat("有哪些待办？"))

    def test_meeting_links_and_controls_keep_priority(self):
        self.chat("新建项目 Atlas")
        self.assertIn("没有发起代听", self.chat("可以帮我代听吗？ " + ZOOM_URL))
        self.assertFalse(self.state()["project_pending"])
        self.assertIn("归哪个项目", self.chat(ZOOM_URL))
        self.chat("1")
        self.assertEqual(1, len(self.workflow.services.receipts("dispatch")))
        self.assertIn("会议状态", self.chat("会议状态"))
        self.assertNotIn("暂时不支持", self.chat("查看纪要"))
        self.assertIn("使用指南", self.chat("/help"))

    def test_greeting_is_not_a_keyword_for_an_invitation_in_the_queue(self):
        self.chat("新建项目 Weekly Highlights")
        self.chat(ZOOM_URL)
        before = self.state()
        for greeting in ("hi", "Hi!", "你可以做什么。"):
            self.assertIn("我是 Aparecium", self.chat(greeting))
            self.assertEqual(before, self.state())
        self.assertFalse(self.workflow.services.receipts("dispatch"))
        self.assertIn("重新核对", self.chat("选择项目 hi"))
        self.assertFalse(self.workflow.services.receipts("dispatch"))
        self.chat("1")
        self.assertEqual(1, len(self.workflow.services.receipts("dispatch")))

    def test_quoted_request_cannot_dispatch_import_or_pass_a_zoom_password_to_model(self):
        self.chat("新建项目 Atlas")
        invitation = ZOOM_URL + "?pwd=fixture-passcode"
        note = "备注：帮我代听 " + invitation
        self.chat("Atlas：" + note)
        self.chat(note)
        self.chat("1")
        self.assertIn("未发起新的代听", self.chat("不要帮我代听 " + invitation))
        self.assertFalse(self.workflow.services.receipts("dispatch"))
        with self.workflow.store.connect() as db:
            notes = db.execute("SELECT kind, content FROM project_materials").fetchall()
            self.assertEqual([tuple(row) for row in notes], [("note", note)] * 2)
            evidence = [row[0] for row in db.execute("SELECT evidence FROM project_sources")]
            self.assertEqual(2, len(evidence))
            for value in evidence:
                self.assertNotIn("fixture-passcode", value)
                self.assertIn("Zoom 链接", value)

    def test_query_keywords_inside_a_quote_cannot_trigger_help_or_start_a_meeting(self):
        self.chat("新建项目 Atlas")
        for query in ("查看原文 谁可以支持 PDF？", "查原文 线程怎么绑定？", "查看原文 帮我代听 " + ZOOM_URL):
            self.assertIn("原文", self.chat("Atlas：" + query, responses=2))
        self.assertFalse(self.state()["project_materials"])
        self.assertFalse(self.workflow.services.receipts("dispatch"))
        self.assertIn("查看纪要", self.chat("怎么查看会议纪要？"))

    def test_unavailable_action_with_a_project_keyword_does_not_get_archived(self):
        self.chat("新建项目 Atlas")
        self.chat("接下来发的都归 Atlas")
        before = self.state()
        for text in ("帮我发邮件问项目进展", "我想让你帮忙写一封邮件", "帮我查一下今天的天气和项目进度"):
            self.assertIn("暂时不支持", self.chat(text))
        self.assertIn("Zoom", self.chat("能不能帮我做会议纪要"))
        self.assertEqual(before, self.state())
