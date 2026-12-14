import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mtgbuddy.seatalk import GROUP_HISTORY_PATH, SeaTalkHandler
from mtgbuddy.skills.project_progress.groups import GroupSync
from mtgbuddy.storage import encode
from mtgbuddy.thread_replay import GROUP, ROOT_LINK, START, ThreadReplay, message
from mtgbuddy.webhooks import running_server


class GroupSyncTests(unittest.TestCase):
    def test_only_approved_group_is_polled_and_overlap_keeps_one_citation(self):
        with tempfile.TemporaryDirectory() as path:
            run = ThreadReplay(Path(path))
            calls = []
            denied = False
            shared = message("overlap", "同一条灰度消息。", START + 2)

            def history(url, token, limit):
                parsed = urlsplit(url)
                query = parse_qs(parsed.query)
                cursor = query.pop("cursor", [None])[0]
                self.assertEqual((parsed.path, query, token),
                                 (GROUP_HISTORY_PATH, {"group_id": [GROUP], "page_size": ["50"]}, "fixture-token"))
                calls.append(cursor)
                if denied:
                    return 403, b""
                if cursor is None:
                    return 200, encode({"code": 0, "next_cursor": "page+2", "chat_history": [
                        message("group-only", "仅群聊有验收补充。", START + 3), shared,
                    ]}).encode()
                return 200, encode({"code": 0, "next_cursor": "", "chat_history": [
                    message("old", "早于绑定的旧消息。", START - 1),
                ]}).encode()

            run.client.file_transport = history
            group = GroupSync(run.pilot.owner, {"name": "Atlas 讨论群", "group_id": GROUP}, run.client.group_page,
                              clock=lambda: run.now)
            run.pilot.group_sync = run.pilot.workflow.group_sync = group
            with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
                run.chat(port, "新建项目 Atlas")
                run.chat(port, "新建项目 Orion")
                self.assertIn("核对", run.chat(port, "Atlas：绑定群聊 无关群"))
                self.assertFalse(calls)
                run.chat(port, "Atlas：绑定 " + ROOT_LINK)
                run.event(port, shared)
                self.assertIn("获准的群", run.chat(port, "Atlas：绑定群聊 Atlas 讨论群"))
                self.assertEqual(calls, [None])
                run.now += 2
                run.chat(port, "群聊状态")
                self.assertEqual(calls, [None, "page+2"])
                self.assertIn("仅群聊有验收补充", run.chat(port, "Atlas：查看原文 验收补充"))
                self.assertEqual(run.chat(port, "Atlas：查看原文 同一条灰度").count("同一条灰度消息"), 1)
                self.assertIn("未找到", run.chat(port, "Atlas：查看原文 早于绑定"))
                self.assertIn("未找到", run.chat(port, "Orion：查看原文 验收补充"))
                self.assertIn("已暂停", run.chat(port, "暂停群聊同步"))
                run.now += 90
                run.chat(port, "群聊状态")
                self.assertEqual(calls, [None, "page+2"])
                self.assertIn("已继续", run.chat(port, "继续群聊同步"))
                denied = True
                run.now += 2
                run.chat(port, "同步群聊")
                self.assertIn("授权", run.chat(port, "群聊状态"))
                self.assertIn("未找到", run.chat(port, "Atlas：查看原文 验收补充"))
                self.assertIn("同一条灰度消息", run.chat(port, "Atlas：查看原文 同一条灰度"))
