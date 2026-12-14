import base64
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy.dry_run import chat_event, workflow_for
from mtgbuddy.skills.project_progress.materials import WorkspaceReader


class ProjectResearchTests(unittest.TestCase):
    def test_import_explicit_sources_and_query_only_the_selected_project(self):
        requests, prompts = [], []

        def fake_fetch(host, path, token):
            requests.append((host, path))
            self.assertEqual(token, "fake-owner-token")
            key = host.split(".")[0]
            if key == "docs":
                response = {"title": "发布决议", "body": {"content": [
                    {"paragraph": {"elements": [{"textRun": {"content": "已确认周一上午十点上线。"}}]}},
                ]}}
            elif key == "sheets":
                response = ({"values": [["负责人", "待办"], ["项目经理", "周二提交监控清单"]]}
                            if "/values/" in path else {"properties": {"title": "行动清单"}, "sheets": [
                                {"properties": {"sheetId": 4, "title": "计划", "gridProperties": {"rowCount": 10}}},
                            ]})
            elif key == "gmail":
                body = base64.urlsafe_b64encode("数据组会确认支付告警。".encode()).decode().rstrip("=")
                response = {"messages": [{"internalDate": "1796817600000", "payload": {"mimeType": "text/plain",
                            "headers": [{"name": "From", "value": "数据组 <fixture@example.test>"},
                                        {"name": "Subject", "value": "告警确认"}], "body": {"data": body}}}]}
            elif "alt=media" in path:
                return b"%PDF-fixture"
            else:
                response = {"name": "阶段计划.pdf", "mimeType": "application/pdf"}
            return json.dumps(response).encode()

        class Model:
            model = "fixture-project"

            def summarize_project(self, question, evidence):
                prompts.append(evidence)
                self_test.assertIn("进展", question)
                self_test.assertNotIn("第二个项目的保密决定", json.dumps(evidence, ensure_ascii=False))
                matched = {
                    record["title"]: (source, record) for source, record in evidence.items()
                    if record["anchor"] != "计划 · 第 1 行"
                }
                self_test.assertEqual(set(matched), {"发布决议", "行动清单", "告警确认", "阶段计划.pdf"})
                rendered = []
                for title, (source, record) in matched.items():
                    rendered.append({"section": "进展", "text": f"核对了{title}",
                                     "citations": [{"source": source, "quote": record["text"]}]})
                return rendered

        self_test = self
        with tempfile.TemporaryDirectory() as root, patch.object(
            socket.socket, "connect", side_effect=AssertionError("network prohibited in test"),
        ):
            reader = WorkspaceReader("fake-owner-token", fake_fetch, lambda body: ["测试计划仍需核对。"])
            workflow = workflow_for(Path(root), projects=True, material_reader=reader, project_model=Model())

            for i, content in enumerate((
                "新建项目 Atlas",
                "新建项目 Aurora",
                "Aurora：第二个项目的保密决定",
                "Atlas： https://docs.google.com/document/d/DOC123/edit",
                "Atlas： https://docs.google.com/spreadsheets/d/SHEET123/edit#gid=4",
                "Atlas： https://mail.google.com/mail/u/0/#inbox/0123456789abcdef",
                "Atlas： https://drive.google.com/file/d/PDF123/view",
                "Atlas： https://example.test/no-access",
                "Atlas：最新进展？",
            )):
                workflow.store.accept("seatalk", chat_event(f"project-{i}", content))
            workflow.drain()
            messages = [item["text"] for item in workflow.services.receipts("send")]
            self.assertTrue(any("材料未读到" in text for text in messages))
            self.assertIn("Atlas｜项目查询", messages[-1])
            self.assertIn("已确认周一上午十点上线", messages[-1])
            self.assertIn("计划 · 第 2 行", messages[-1])
            self.assertIn("邮件 1", messages[-1])
            self.assertIn("第 1 页", messages[-1])
            self.assertIn("1 份读取失败", messages[-1])
            self.assertNotIn("fixture@example.test", messages[-1])
            self.assertEqual(len(prompts), 1)
            self.assertEqual(len(requests), 6)

    def test_query_rejects_invented_quote(self):
        class Model:
            model = "fixture-project"

            def summarize_project(self, question, evidence):
                return [{"section": "进展", "text": "明天发布",
                         "citations": [{"source": "1", "quote": "原文没有这句话"}]}]

        with tempfile.TemporaryDirectory() as root:
            workflow = workflow_for(Path(root), projects=True, material_reader=object(), project_model=Model())
            for i, content in enumerate(("新建项目 Atlas", "Atlas：仍在讨论发布时间", "Atlas：最新进展？")):
                workflow.store.accept("seatalk", chat_event(f"query-{i}", content))
            workflow.drain()
            messages = [item["text"] for item in workflow.services.receipts("send")]
            self.assertIn("暂时无法生成可核对的答复", messages[-1])
            self.assertNotIn("明天发布", messages[-1])
