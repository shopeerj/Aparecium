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
                run.event(port, message("delivery", "发布侧口径是周二灰度。", START + 2, employee="release"))
                run.event(port, message("qa", "小林负责支付验收，进行中。", START + 3))
                run.event(port, message("ack", "普通测试回复已收到。", START + 4))
                run.event(port, message("foreign", "范围外项结论。", START + 4, thread="another"))
                self.assertIn("还没有已绑定", run.chat(port, "Orion：线程纪要"))
                self.assertFalse(model.calls)
                summary = run.chat(port, "Atlas：线程纪要")
                self.assertIn("Atlas｜线程纪要", summary)
                self.assertIn("**背景**\n已同步的 4 条文字消息", summary)
                self.assertNotIn("会议背景", summary)
                self.assertIn("灰度排期待确认", summary)
                self.assertIn("产品侧口径是周五灰度。", summary)
                self.assertIn("发布侧口径是周二灰度。", summary)
                self.assertIn("小林 · 截止时间待确认 · 进行中", summary)
                self.assertIn("原消息", summary)
                self.assertNotIn("同步测试", summary)
                self.assertEqual(len(model.calls), 1)
                self.assertTrue(all("url" not in entry for entry in model.calls[0].values()))
                self.assertNotIn("范围外项", summary)
                self.assertNotIn("灰度排期待确认", run.chat(port, "Atlas：最新进展？"))
                self.assertIn("已解除", run.chat(port, "解绑线程"))
                self.assertIn("还没有已绑定", run.chat(port, "Atlas：线程纪要"))
                self.assertEqual(len(model.calls), 1)
