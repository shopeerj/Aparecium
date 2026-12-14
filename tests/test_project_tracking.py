import tempfile
import unittest
from pathlib import Path

from mtgbuddy.dry_run import BINDING, ZOOM_URL, chat_event, workflow_for
from mtgbuddy.project_replay import replay_project
from mtgbuddy.skills.project_progress.tracker import _conflict, _decisions, _validate


class ProjectTrackingTests(unittest.TestCase):
    def test_repeated_invitation_and_queued_notes_advance_one_selection_at_a_time(self):
        with tempfile.TemporaryDirectory() as root:
            workflow = workflow_for(Path(root), projects=True)

            def chat(event_id, text):
                workflow.store.accept("seatalk", chat_event(event_id, text))
                workflow.drain()
                return workflow.services.receipts("send")[-1]["text"]

            chat("create", "「新建项目 Atlas」")
            chat("note", "「第一条备注」")
            self.assertIn("第一条备注", chat("invite", ZOOM_URL))
            self.assertIn("已在等待", chat("repeat", ZOOM_URL))
            self.assertIn("Zoom 会议邀请", chat("pick-note", "1"))
            chat("pick-meeting", "1")
            self.assertEqual(len(workflow.services.receipts("dispatch")), 1)
            self.assertIn("仍在处理", chat("resend", ZOOM_URL))
            self.assertIn("没有待选项目", chat("extra-number", "1"))
            chat("third", "跳过这个")
            chat("fourth", "最后一条")
            self.assertIn("最后一条", chat("cancel", "「取消这条」"))
            chat("pick-last", "1")
            with workflow.store.connect() as db:
                self.assertEqual([row[0] for row in db.execute("SELECT content FROM project_materials ORDER BY rowid")],
                                 ["「第一条备注」", "最后一条"])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM project_pending").fetchone()[0], 0)

    def test_old_duplicate_invites_are_consumed_together_without_touching_a_note(self):
        with tempfile.TemporaryDirectory() as root:
            workflow = workflow_for(Path(root), projects=True)
            for event_id, text in (("new", "新建项目 Atlas"), ("invite", ZOOM_URL)):
                workflow.store.accept("seatalk", chat_event(event_id, text))
                workflow.drain()
            with workflow.store.connect(write=True) as db:
                for event_id, content in (("duplicate", ZOOM_URL), ("note", "保留这条")):
                    db.execute("INSERT INTO project_pending(owner,chat,event_id,content) VALUES(?,?,?,?)",
                               (BINDING.sender, BINDING.chat, event_id, content))
            workflow.store.accept("seatalk", chat_event("scoped", f"Atlas：{ZOOM_URL}"))
            workflow.drain()
            self.assertEqual(len(workflow.services.receipts("dispatch")), 1)
            with workflow.store.connect() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT content FROM project_pending")], ["保留这条"])
            workflow.store.accept("seatalk", chat_event("next", "1"))
            workflow.drain()
            with workflow.store.connect() as db:
                self.assertEqual(db.execute("SELECT content FROM project_materials").fetchone()[0], "保留这条")

    def test_first_batch_http_replay(self):
        with tempfile.TemporaryDirectory() as root:
            replies = replay_project(Path(root))
        self.assertTrue(any("出现不同口径" in item["text"] for item in replies))

    def test_numbered_choice_survives_rename_and_restart_and_keyword_can_be_ambiguous(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            workflow = workflow_for(path, projects=True)

            def chat(event_id, text):
                workflow.store.accept("seatalk", chat_event(event_id, text))
                workflow.drain()
                return workflow.services.receipts("send")[-1]["text"]

            chat("create-a", "新建项目 Atlas 应用")
            chat("create-b", "新建项目 Atlas 结算")
            chat("create-c", "新建项目 Orion 风险")
            self.assertIn("1. Atlas 应用", chat("unscoped", "第一条还没有项目"))
            ambiguous = chat("ambiguous", "Atlas")
            self.assertIn("找到多个匹配项目", ambiguous)
            self.assertIn("2. Atlas 结算", ambiguous)
            self.assertNotIn("Orion", ambiguous)
            chat("rename", "项目改名 Atlas 应用：Zulu 应用")
            workflow = workflow_for(path, projects=True)
            self.assertIn("Zulu 应用", chat("number", "１"))
            self.assertIn("这条消息归哪个项目", chat("next-unscoped", "第二条也要选项目"))
            self.assertIn("Atlas 结算", chat("full-name", "Atlas 结算"))
            chat("third-unscoped", "第三条也要选项目")
            self.assertIn("Orion 风险", chat("keyword", "风险"))
            with workflow.store.connect() as db:
                rows = db.execute(
                    """SELECT content,name FROM project_materials JOIN projects ON projects.id=project_id
                       ORDER BY event_id"""
                ).fetchall()
                self.assertEqual([tuple(row) for row in rows], [
                    ("第二条也要选项目", "Atlas 结算"), ("第三条也要选项目", "Orion 风险"),
                    ("第一条还没有项目", "Zulu 应用"),
                ])

    def test_continuous_intake_does_not_override_explicit_scope(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            workflow = workflow_for(path, projects=True)

            def chat(event_id, text):
                workflow.store.accept("seatalk", chat_event(event_id, text))
                workflow.drain()
                return workflow.services.receipts("send")[-1]["text"]

            chat("create-a", "新建项目 Atlas")
            chat("create-b", "新建项目 Orion")
            chat("start", "接下来发的都归Atlas")
            workflow = workflow_for(path, projects=True)
            self.assertIn("Orion", chat("named", "Orion：直接指向 Orion 的一条备注"))
            self.assertIn("Atlas", chat("next", "继续提交一条"))
            self.assertIn("这条消息归哪个项目", chat("query", "最新进展？"))
            chat("cancel-query", "取消这条")
            chat("stop", "结束录入")
            self.assertIn("接下来发的都归 项目名", chat("none", "现在没有默认项目"))
            with workflow.store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM project_materials").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM project_pending").fetchone()[0], 1)

    def test_tentative_confirmation_and_partial_task_are_downgraded(self):
        proposal = "我建议周二上线，双方还没确认。"
        incomplete = "第一轮已完成，退款用例还没验。"
        evidence = {"1": {"text": proposal, "kind": "note", "speaker": "RJ"},
                    "2": {"text": incomplete, "kind": "note", "speaker": "RJ"}}
        result = _validate([
            {"kind": "confirmation", "topic": "首批灰度时间", "text": "周二上线",
             "source": "1", "quote": proposal, "value": "周二"},
            {"kind": "task_update", "topic": "提交验收结果", "text": "已完成",
             "source": "2", "quote": incomplete, "status": "已完成"},
        ], evidence, "reviewed")
        self.assertEqual(result[0]["kind"], "proposal")
        self.assertEqual(result[0]["text"], proposal)
        self.assertEqual(result[1]["status"], "进行中")
        self.assertEqual(result[1]["text"], incomplete)

    def test_model_schedule_alias_and_full_sentence_share_the_same_decision(self):
        first = "12 月 11 日（周五）10:00"
        second = "12 月 15 日（周二）10:00"

        def statement(kind, topic, value, quote, speaker, day):
            return {"kind": kind, "topic": topic, "value": value, "quote": quote,
                    "source_key": str(day), "version": 1,
                    "origin": {"at": f"2026-12-{day:02}T06:00:00+00:00", "speaker": speaker, "offset": 0}}

        initial = statement("decision", "首批灰度安排", f"首批灰度定在 {first}，开放 10%。",
                            f"首批灰度定在 {first}，开放 10%。", "产品负责人", 7)
        product = statement("position", "发布安排", first, f"产品侧仍按 {first} 准备。", "产品负责人", 9)
        release = statement("position", "发布安排", second, f"发布侧目前排在 {second}。", "发布负责人", 9)
        confirmed = statement("confirmation", "首批灰度发布时间", second, f"双方确认，首批灰度改为 {second}。", "RJ", 10)
        (decision, positions), = _decisions([initial, product, release]).values()
        self.assertIs(decision, initial)
        self.assertEqual(positions, [product, release])
        self.assertTrue(_conflict(positions))
        (decision, positions), = _decisions([initial, product, release, confirmed]).values()
        self.assertIs(decision, confirmed)
        self.assertFalse(_conflict(positions))
        later_stage = statement("position", "发布安排", second, f"第二批发布定于 {second}。", "发布负责人", 11)
        self.assertEqual(len(_decisions([initial, later_stage])), 2)
