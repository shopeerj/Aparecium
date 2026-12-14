import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy.dry_run import chat_event, workflow_for
from mtgbuddy.skills.project_progress.materials import MaterialError, WorkspaceReader
from mtgbuddy.skills.project_progress.tracker import _validate
from mtgbuddy.workspace_replay import AtlasWorkspace, AtlasWorkspaceModel, DOC, RELEASE, SHEET, select_version


class WorkspaceVersionsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        guard = patch.object(socket.socket, "connect", side_effect=AssertionError("network prohibited in test"))
        guard.start()
        self.addCleanup(guard.stop)
        self.path = Path(temporary.name)
        self.fixture = AtlasWorkspace(self.path)
        self.model = AtlasWorkspaceModel()
        self.workflow = self.open()
        self.step_number = 0
        self.chat("新建项目 Atlas")

    def open(self):
        return workflow_for(self.path, projects=True, tracking_model=self.model,
                            workspace_reader=self.fixture.reader)

    def chat(self, command):
        before = len(self.workflow.services.receipts("send"))
        self.step_number += 1
        self.workflow.store.accept("seatalk", chat_event(f"chat-{self.step_number}", command))
        self.workflow.drain()
        return "\n".join(item["text"] for item in self.workflow.services.receipts("send")[before:])

    def test_revoked_source_is_excluded_until_reauthorized(self):
        self.assertIn("已导入", self.chat(f"Atlas：{DOC}"))
        select_version(self.path, 2)
        self.assertIn("已更新", self.chat(f"Atlas：{DOC}"))
        self.assertIn(RELEASE[1], self.chat("Atlas 查看历史原文 首批灰度改为"))
        with patch.object(self.fixture.reader, "read", side_effect=MaterialError("文件不可访问", reason="inaccessible")):
            self.assertIn("文件不可访问", self.chat(f"Atlas：{DOC}"))
        self.assertIn("可用文件 0 份", self.chat("Atlas 最新进展？"))
        self.assertNotIn(RELEASE[2], self.chat("Atlas 查看原文 首批灰度改为"))
        self.assertNotIn(RELEASE[1], self.chat("Atlas 查看历史原文 首批灰度改为"))
        self.assertIn("内容未变", self.chat(f"Atlas：{DOC}"))
        self.assertIn(RELEASE[2], self.chat("Atlas 最新进展？"))

    def test_failed_new_version_recovers_without_replacing_current_early(self):
        self.assertIn("已导入", self.chat(f"Atlas：{DOC}"))
        select_version(self.path, 2)
        with patch.object(self.model, "interpret_project", side_effect=TimeoutError("model unavailable")):
            self.assertIn("重发同一链接重试", self.chat(f"Atlas：{DOC}"))
        live = self.chat("Atlas 最新进展？")
        self.assertIn(RELEASE[1], live)
        self.assertNotIn(RELEASE[2], live)
        self.assertIn("读取或整理失败 1 份", live)
        self.workflow = self.open()
        self.assertIn("已更新", self.chat(f"Atlas：{DOC}?usp=sharing"))
        self.assertIn(RELEASE[2], self.chat("Atlas 最新进展？"))
        self.assertIn(RELEASE[1], self.chat("Atlas 查看历史原文 首批灰度改为"))
        with self.workflow.store.connect() as db:
            self.assertEqual([row["state"] for row in db.execute("SELECT state FROM project_sources ORDER BY version")],
                             ["indexed", "failed", "indexed"])

    def test_document_excerpt_cannot_hide_that_a_date_is_tentative(self):
        quote = f"正式确认首批灰度为 {RELEASE[1]}"
        suggested = {"kind": "decision", "topic": "首批灰度时间", "text": quote, "source": "1",
                     "quote": quote, "value": RELEASE[1]}
        evidence = {"1": {"text": f"各方尚未{quote}。", "kind": "doc", "speaker": ""}}
        self.assertEqual(_validate([suggested], evidence, "reviewed")[0]["kind"], "position")

    def test_live_allowlist_rejects_other_files_and_tabs_before_api_access(self):
        reader = WorkspaceReader(self.fixture.reader.token, self.fixture.fetch, versioned=True, allowed_links=(DOC, SHEET))
        with patch.object(reader, "fetch", wraps=reader.fetch) as fetch:
            for denied in (DOC.replace("AtlasFixtureDoc", "OtherDoc"), SHEET.replace("gid=4", "gid=7")):
                with self.subTest(denied=denied), self.assertRaisesRegex(MaterialError, "不在本次联调指定"):
                    reader.read(denied)
            fetch.assert_not_called()
        self.assertEqual(reader.read(f"{DOC}?usp=sharing")["url"], DOC)
        self.assertEqual(reader.read(SHEET)["url"], SHEET)
