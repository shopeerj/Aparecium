import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy.seatalk import SeaTalkHandler
from mtgbuddy.skills.project_progress.threads import MENTION, REMOVED, ThreadSync, _link, thread_root
from mtgbuddy.thread_replay import GROUP, ROOT, ROOT_LINK, START, ThreadReplay, message, replay_threads
from mtgbuddy.webhooks import running_server


class ThreadSyncTests(unittest.TestCase):
    def test_owner_pilot_replay_uses_signed_seatalk_http_events(self):
        with tempfile.TemporaryDirectory() as path:
            transcript = replay_threads(Path(path))
        self.assertTrue(any("原消息（当前内容）" in text for _, text in transcript))

    def test_scope_is_checked_after_backfill_returns(self):
        with tempfile.TemporaryDirectory() as path:
            run = ThreadReplay(Path(path))
            with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
                run.chat(port, "新建项目 Atlas")
                run.event(port, message("bind", "@Aparecium 绑定", START), kind=MENTION)
                self.assertIn("已绑定「Atlas」", run.chat(port, "Atlas"))
                run.event(port, message("pre", "同步测试。", START + 1))
                self.assertEqual(run.count_sources(), 1)

                def read_during_removal(group, thread, cursor):
                    self.assertEqual((group, thread, cursor), (GROUP, ROOT, None))
                    with run.pilot.workflow_store.connect(write=True) as db:
                        run.pilot.thread_sync.receive(db, REMOVED, START + 1, {"group_id": GROUP})
                    return [message("late", "已撤回授权。", START + 1)], None

                run.pilot.thread_sync.reader = read_during_removal
                self.assertIn("已取消", run.chat(port, "补同步线程"))
                self.assertEqual(run.count_sources(), 1)
                self.assertIn("未找到", run.chat(port, "Atlas：查看原文 同步测试"))

    def test_root_link_must_name_one_message_on_the_official_host(self):
        self.assertEqual(thread_root(ROOT_LINK), ROOT)
        citation = _link("thread_id_")
        self.assertNotIn("_", citation)
        self.assertEqual(thread_root(citation), "thread_id_")
        for link in (
            "https://somewhere.example/message/open?message_id=atlas-thread",
            ROOT_LINK + "&message_id=orion-thread", ROOT_LINK + "%2F..", ROOT_LINK + "#message_id=orion",
        ):
            with self.subTest(link=link), self.assertRaises(ValueError):
                thread_root(link)

    def test_thread_mention_accepts_a_unique_project_and_asks_about_ambiguous_names(self):
        with tempfile.TemporaryDirectory() as path:
            run = ThreadReplay(Path(path))
            with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
                run.chat(port, "新建项目 Atlas 支付")
                run.chat(port, "新建项目 Atlas 发布")
                run.event(port, message("named-missing", "@ Aparecium  绑定到「未创建项目」", START), kind=MENTION)
                self.assertIn("没有找到「未创建项目」", run.outgoing[-1])
                run.event(port, message("named-many", "@ Aparecium  绑定到 Atlas", START), kind=MENTION)
                self.assertIn("匹配到多个项目", run.outgoing[-1])
                run.event(port, message("named-one", "@Aparecium 绑定到 Atlas 支付。", START), kind=MENTION)
                self.assertIn("已绑定「Atlas 支付」", run.outgoing[-1])
                run.event(port, message("named-other", "@Aparecium 绑定到 Atlas 发布", START), kind=MENTION)
                self.assertIn("已登记到「Atlas 支付」", run.outgoing[-1])
                run.event(port, message("actual-text", "灰度验收已完成。", START + 1))
                self.assertIn("灰度验收已完成", run.chat(port, "Atlas 支付：查看原文 灰度"))
                self.assertEqual(run.count_sources(), 1)

    def test_provider_scope_can_use_different_ids_than_the_shared_root(self):
        with tempfile.TemporaryDirectory() as path:
            run = ThreadReplay(Path(path))
            route = {"shared_root_id": ROOT, "group_id": GROUP, "thread_id": "provider-thread"}
            sync = ThreadSync(run.pilot.owner, ROOT_LINK, callback_route=route, clock=lambda: START)
            run.pilot.thread_sync = run.pilot.workflow.thread_sync = sync
            with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
                run.chat(port, "新建项目 Atlas")
                run.chat(port, f"Atlas：绑定 {ROOT_LINK}")
                run.event(port, message("bad-ids", "同一个公开标识，错误的回调标识。", START + 1))
                run.event(port, message("bad-group", "同一个线程标识，错误的群。", START + 1, thread="provider-thread"),
                          group="unapproved-group")
                self.assertEqual(run.count_sources(), 0)
                run.event(port, message("company-msg", "已核对发布计划。", START + 2, thread="provider-thread"))
                answer = run.chat(port, "Atlas：查看原文 发布计划")
                self.assertIn("已核对发布计划", answer)
                self.assertIn("打开原线程", answer)
                self.assertIn(ROOT, answer)
                self.assertNotIn("company-msg", answer)
                self.assertEqual(run.count_sources(), 1)

    def test_private_help_shows_thread_steps_in_card_and_omits_unavailable_features(self):
        with tempfile.TemporaryDirectory() as path:
            run = ThreadReplay(Path(path), thread_read=False)
            with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
                with patch.object(run.client, "transport", wraps=run.post) as transport:
                    guide = run.chat(port, "/help")
                payload = transport.call_args.args[1]["message"]
        self.assertEqual(payload["tag"], "interactive_message")
        for label in ("私聊绑定", "线程内绑定", "首次同步", "查原文", "管理同步"):
            self.assertIn(f"\n- **{label}**", guide)
        self.assertIn("发普通回复即可", guide)
        self.assertIn("再次查看完整指南", guide)
        self.assertIn("线程纪要", guide)
        for unavailable in ("补同步线程", "绑定群聊", "Google Docs"):
            self.assertNotIn(unavailable, guide)
