import tempfile
import unittest
from pathlib import Path

from mtgbuddy.seatalk import SeaTalkHandler
from mtgbuddy.thread_replay import START, ROOT_LINK, ThreadReplay, message
from mtgbuddy.webhooks import running_server


class MinutesModel:
    model = "fixture-thread-minutes"
    cost = 0

    def __init__(self):
        self.calls = []

    def interpret_project(self, evidence, topics, *, attempt):
        self.calls.append(evidence)
        items = []
        for ref, entry in evidence.items():
            text = entry["text"]
            if "周五" in text:
                items.append({"kind": "position", "topic": "灰度排期", "text": text,
                              "source": ref, "quote": text, "value": "周五"})
            elif "周二" in text:
                items.append({"kind": "position", "topic": "灰度排期", "text": text,
                              "source": ref, "quote": text, "value": "周二"})
            elif "验收" in text:
                items.append({"kind": "task", "topic": "支付验收", "text": text, "source": ref,
                              "quote": text, "owner": "小林", "status": "进行中"})
            elif "收到" in text:
                items.append({"kind": "task", "topic": "同步测试", "text": text, "source": ref,
                              "quote": text, "status": "进行中"})
        return items


class ThreadMinutesTests(unittest.TestCase):
    def test_five_sources_same_minute_keep_their_own_author(self):
        from unittest.mock import Mock
        from mtgbuddy.skills.project_progress.thread_minutes import summarize
        model = Mock()
        authors = ["Alex", "Chris", "Sam", "Lee", "Pat"]
        rows, items = [], []
        for i, author in enumerate(authors, 1):
            entry = dict(kind="thread", title="指南", at="2026-01-01T00:01:00Z", speaker=author, offset=0,
                         text=f"演示资料 {i}", url=ROOT_LINK, thread_root_link=True)
            rows.append((str(i), 1, entry))
            items.append(dict(source=str(i), kind="info", text=entry["text"], quote=entry["text"], topic="指南"))
        model.interpret_project.return_value = list(reversed(items))
        text, = summarize(model, ("key", "Atlas", rows, 5, 1, "active"), "fixture")
        for i, author in enumerate(authors, 1):
            self.assertIn(f"{author} · 08:01　演示资料 {i}", text)
        self.assertNotIn("缺少作者信息", text)

    def test_matching_sender_can_repair_legacy_author_once(self):
        with tempfile.TemporaryDirectory() as path:
            run = ThreadReplay(Path(path), thread_read=False)
            run.pilot.workflow.project_tracker.model = MinutesModel()
            with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
                run.chat(port, "新建项目 Atlas")
                run.chat(port, "Atlas：绑定 " + ROOT_LINK)
                msg = message("first", "周五灰度。", START + 1, employee="writer")
                run.event(port, msg)
                self.assertIn("缺少作者信息", run.chat(port, "Atlas：线程纪要"))
                msg["sender"]["username"] = "Wrong"
                run.event(port, msg, group="another")
                run.event(port, dict(msg, text={"plain_text": "其他内容"}))
                run.event(port, dict(msg, thread_id="other"))
                self.assertIn("缺少作者信息", run.chat(port, "Atlas：线程纪要"))
                msg["sender"]["username"] = "Alex"
                run.event(port, msg)
                msg["sender"]["username"] = "Wrong"
                run.event(port, msg)
                text = run.chat(port, "Atlas：线程纪要")
                self.assertIn("Alex · ", text)
                self.assertNotRegex(text, "Wrong|缺少作者信息")
                self.assertIn("Alex", run.chat(port, "Atlas：查看原文 周五"))
                self.assertEqual(run.count_sources(), 1)
                self.assertFalse(run.reads)

    def test_team_sender_resolution_never_enrolls_members_or_uses_meeting_aliases(self):
        from threading import Lock
        from unittest.mock import Mock
        from mtgbuddy.team_pilot import TeamPilot
        from mtgbuddy.skills.project_progress.threads import REPLY
        pilot = Mock()
        pilot.receive_group_event.return_value = (200, {}, True)
        team = Mock(members_lock=Lock(), multi_thread=True, pilots={"active": pilot},
                    member_bindings={"active": "alex.test@example.org"},
                    dispatch_names={"old": "stale", "active": "other"})
        event = {"message": message("first", "@Casey 周五灰度。", START + 1, employee="active")}
        def resolve():
            TeamPilot.receive_group_event(team, REPLY, START + 2, event)
            return pilot.receive_group_event.call_args.args[-1]["message"]["sender"]
        self.assertEqual(resolve()["username"], "alex.test")
        self.assertNotIn("username", event["message"]["sender"])
        event["message"]["sender"]["name"] = "Direct"
        self.assertNotIn("username", resolve())
        event["message"]["sender"] = {"employee_code": "old"}
        self.assertNotIn("username", resolve())
        self.assertEqual(list(team.pilots), ["active"])

    def test_authors_come_from_the_source_not_mentions_or_assignees(self):
        from unittest.mock import Mock
        from mtgbuddy.skills.project_progress.thread_minutes import summarize
        from mtgbuddy.skills.project_progress.threads import _speaker

        sender = dict(employee_code="abc", email="alex.test@example.org")
        self.assertEqual(_speaker(sender, "abc"), "alex.test")
        self.assertEqual(_speaker(dict(sender, username="Alex"), "other"), "Alex")
        self.assertEqual(_speaker(dict(sender, name="A\\nB"), "other"), "alex.test")
        self.assertEqual(_speaker({"email": "bad@address"}, "other"), "发言者待核对")
        entry = dict(kind="thread", title="材料", at="2026-01-01T00:01:00Z", speaker="alex.test",
                     text="@Sam 建议分享指南。", url=ROOT_LINK, thread_root_link=True, offset=0)
        rows = [("a", 1, entry), ("b", 1, dict(entry, speaker="Casey")),
                ("c", 1, dict(entry, speaker="发言者待核对", text="可查看资料。"))]
        model = Mock()
        item = dict(source="1", kind="proposal", text="有发言者建议分享指南。", quote=entry["text"], topic="指南")
        model.interpret_project.return_value = [item, dict(item, source="2"),
            dict(source="3", kind="info", text="同事可以查看资料。", quote="可查看资料。", topic="资料")]
        text, = summarize(model, ("key", "Atlas", rows, 3, 1, "active"), "fixture")
        self.assertIn("alex.test · 08:01", text)
        self.assertIn("Casey · 08:01", text)
        self.assertNotRegex(text, "同事|发言者|Sam|@|example.org")

    def test_discussion_is_distilled_without_repeating_quotes_or_links(self):
        from unittest.mock import Mock
        from mtgbuddy.skills.project_progress.thread_minutes import summarize
        from mtgbuddy.skills.project_progress.tracker import _validate
        quote = "@Example You can ask for a demo later."
        entry = dict(kind="thread", title="素材", at="2026-01-01T00:01:00Z", speaker="我", text=quote,
                     url=ROOT_LINK, thread_root_link=True, offset=0)
        saved = ("key", "Atlas", [("a", 1, entry), ("b", 1, entry)], 3, 1, "paused")
        item = dict(source="1", kind="info", text="可以预约演示。", quote=quote, topic="演示")
        model = Mock()
        model.interpret_project.return_value = [item, dict(item, source="2")]
        text, = summarize(model, saved, "fixture")
        self.assertIn("同步已暂停", text)
        self.assertIn("最近 2/3", text)
        self.assertEqual(text.count("可以预约演示"), 1)
        self.assertEqual(text.count(ROOT_LINK), 1)
        self.assertNotRegex(text, "Example|待办|下一步|发言者待核对")
        with self.assertRaises(ValueError):
            _validate([item], {"1": entry}, "reviewed")
        for bad in (dict(item, source="3"), dict(item, quote="别的线程")):
            model.interpret_project.return_value = [bad]
            with self.assertRaises(ValueError):
                summarize(model, saved, "fixture")

    def test_minutes_use_only_selected_thread_and_show_disagreement_and_task_evidence(self):
        with tempfile.TemporaryDirectory() as path:
            run = ThreadReplay(Path(path))
            model = MinutesModel()
            run.pilot.workflow.project_tracker.model = model
            with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
                run.chat(port, "新建项目 Atlas")
                run.chat(port, "新建项目 Orion")
                run.chat(port, "Atlas：绑定 " + ROOT_LINK)
                run.event(port, message("product", "产品侧口径是周五灰度。", START + 1))
                delivery = message("delivery", "发布侧口径是周二灰度。", START + 2, employee="release")
                delivery["sender"]["email"] = "delivery.test@example.org"
                run.event(port, delivery)
                run.pilot.thread_username = "owner.test"
                run.event(port, message("qa", "小林负责支付验收，进行中。", START + 3))
                run.event(port, message("ack", "普通测试回复已收到。", START + 4))
                run.event(port, message("foreign", "范围外项结论。", START + 4, thread="another"))
                self.assertIn("还没有已绑定", run.chat(port, "Orion：线程纪要"))
                self.assertFalse(model.calls)
                summary = run.chat(port, "Atlas：线程纪要")
                self.assertIn("Atlas｜线程纪要", summary)
                self.assertIn("4 条消息", summary)
                self.assertIn("owner.test · ", summary)
                self.assertIn("delivery.test · ", summary)
                self.assertNotIn("@example.org", summary)
                self.assertNotIn("@example.org", str(model.calls))
                self.assertNotIn("发言者待核对", summary)
                self.assertIn("查看原文 关键词", summary)
                self.assertNotIn("会议背景", summary)
                self.assertIn("**待确认**", summary)
                self.assertIn("灰度排期", summary)
                self.assertIn("产品侧口径是周五灰度。", summary)
                self.assertIn("发布侧口径是周二灰度。", summary)
                self.assertIn("小林负责支付验收，进行中。", summary)
                self.assertNotIn("截止时间待确认", summary)
                self.assertEqual(summary.count("周五灰度"), 1)
                self.assertNotIn("同步测试", summary)
                self.assertEqual(len(model.calls), 1)
                self.assertTrue(all("url" not in entry for entry in model.calls[0].values()))
                self.assertNotIn("范围外项", summary)
                self.assertNotIn("灰度排期", run.chat(port, "Atlas：最新进展？"))
                self.assertIn("已解除", run.chat(port, "解绑线程"))
                self.assertIn("还没有已绑定", run.chat(port, "Atlas：线程纪要"))
                self.assertEqual(len(model.calls), 1)
