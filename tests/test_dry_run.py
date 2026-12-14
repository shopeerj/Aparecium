import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy.dry_run import (
    BINDING, ZOOM_URL, chat_event, post, recall_event, replay, submit, transcript_event,
    workflow_for,
)
from mtgbuddy.storage import encode
from mtgbuddy.webhooks import running_server


class DryRunTests(unittest.TestCase):
    def setUp(self):
        original_connect = socket.socket.connect

        def loopback_only(sock, address):
            if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1"}:
                raise AssertionError(f"test blocked a network call to {address!r}")
            return original_connect(sock, address)

        guard = patch.object(socket.socket, "connect", loopback_only)
        guard.start()
        self.addCleanup(guard.stop)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)
        self.workflow = workflow_for(self.path)
        server = running_server(self.workflow, background=False)
        self.port = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)

    def emit(self, kind, event_id, **data):
        submit(self.port, "recall", recall_event(event_id, self.bot, kind, **data))

    def chat(self, event_id, text, **data):
        submit(self.port, "seatalk", chat_event(event_id, text, **data))

    def dispatch(self):
        self.chat("invite", ZOOM_URL)
        self.workflow.drain()
        receipts = self.workflow.services.receipts("dispatch")
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]["muted"])
        self.bot = receipts[0]["bot_id"]

    def sent_notes(self):
        return [
            receipt for receipt in self.workflow.services.receipts("send")
            if receipt.get("note_page")
        ]

    def row(self, statement):
        with self.workflow.store.connect() as db:
            return db.execute(statement).fetchone()

    def test_http_replay_with_two_meetings(self):
        messages, calls, total = replay(self.path / "replay")
        self.assertEqual(calls, 8)
        self.assertEqual(total, 0)
        notes = [message for message in messages if message.get("note_page")]
        self.assertEqual(len(notes), 2)
        self.assertIn("本周保留现有流量配置", notes[0]["text"])
        self.assertNotIn("待复核", notes[0]["text"])
        self.assertIn("待复核", notes[1]["text"])
        self.assertIn("Atlas 第二轮实会复盘", notes[1]["text"])
        self.assertIn("结束时间 2026-12-09 17:34（北京时间）", notes[0]["text"])
        self.assertIn("状态 已认领", notes[0]["text"])
        self.assertIn("相关方 增长组和数据组", notes[0]["text"])
        self.assertIn("备选方案｜下周评估 A 方案", notes[0]["text"])
        self.assertNotIn("（1/1）", notes[0]["text"])
        for message in messages:
            self.assertNotRegex(message["text"], r"\[[TS]\d+\]|M\d{4}|<编号>")

    def test_project_selection_survives_restart_and_scopes_materials_and_meeting(self):
        path = self.path / "projects"
        workflow = workflow_for(path, projects=True, automatic_notes=True)
        with running_server(workflow, background=False) as port:
            submit(port, "seatalk", chat_event("project-help", "/help"))
            workflow.drain()
            self.assertIn("**项目与材料**", workflow.services.receipts("send")[-1]["text"])
            submit(port, "seatalk", chat_event("invite-first", ZOOM_URL))
            submit(port, "seatalk", chat_event("invite-first", ZOOM_URL), expected="duplicate")
            workflow.drain()
            self.assertFalse(workflow.services.receipts("dispatch"))
            self.assertIn("请发送「新建项目 项目名」", workflow.services.receipts("send")[-1]["text"])

        workflow = workflow_for(path, projects=True)
        with running_server(workflow, background=False) as port:
            submit(port, "seatalk", chat_event("foreign-select", "新建项目 Outside", sender="other"))
            submit(port, "seatalk", chat_event("second-request", "本周五灰度上线"))
            workflow.drain()
            self.assertFalse(workflow.services.receipts("dispatch"))
            self.assertIn("选定项目后会发起代听", workflow.services.receipts("send")[-1]["text"])
            submit(port, "seatalk", chat_event("choose-first", "新建项目 Atlas"))
            workflow.drain()
            (dispatch,) = workflow.services.receipts("dispatch")
            bot_id = dispatch["bot_id"]
            submit(port, "seatalk", chat_event("choose-second", "新建项目 Aurora"))
            submit(port, "seatalk", chat_event("direct-link", "Atlas: 说明： https://docs.google.com/document/d/sample"))
            submit(port, "seatalk", chat_event("rename", "项目改名 Atlas：Atlas Next"))
            submit(port, "recall", recall_event("admit", bot_id, "admitted"))
            submit(port, "recall", recall_event("record", bot_id, "recording_allowed", recording_id="recording"))
            submit(port, "recall", transcript_event(bot_id, "recording"))
            submit(port, "recall", recall_event("end", bot_id, "call_ended", reason="host_ended"))
            workflow.drain()
            submit(port, "seatalk", chat_event("query-atlas", "Atlas Next：查看项目材料"))
            submit(port, "seatalk", chat_event("query-aurora", "Aurora：查看项目材料"))
            workflow.drain()

        a, b = workflow.services.receipts("send")[-2:]
        self.assertIn("已记录 0 条文字、1 份纪要，另有 1 条链接待读取", a["text"])
        self.assertIn("已记录 1 条文字、0 份纪要，另有 0 条链接待读取", b["text"])
        with workflow.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM project_pending").fetchone()[0], 0)
            project = db.execute("SELECT id FROM projects WHERE name='Atlas Next'").fetchone()[0]
            material = db.execute("SELECT project_id, content FROM project_materials WHERE kind='link'").fetchone()
            self.assertEqual(tuple(material), (project, "说明： https://docs.google.com/document/d/sample"))
            meeting = db.execute("SELECT project_id, notes FROM meetings").fetchone()
            self.assertEqual(meeting["project_id"], project)
            self.assertEqual(workflow.store.load(meeting["notes"])["project_id"], project)

    def test_signature_dedupe_and_private_sender_binding(self):
        event = chat_event("wrong-signature", ZOOM_URL)
        self.assertEqual(post(self.port, "seatalk", event, signed=False)[0], 401)
        self.chat("wrong-sender", ZOOM_URL, sender="other")
        self.chat("wrong-chat", ZOOM_URL, chat="another")
        self.chat("group", ZOOM_URL, chat_type="group")
        self.chat("unknown-url", "https://zoom.us/j/000")
        self.chat("invite", ZOOM_URL)
        submit(self.port, "seatalk", chat_event("invite", ZOOM_URL), expected="duplicate")
        self.assertEqual(post(self.port, "seatalk", chat_event("invite", "/会议"))[0], 409)
        self.workflow.drain()
        self.assertEqual(self.row("SELECT COUNT(*) FROM meetings")[0], 1)
        self.assertEqual(len(self.workflow.services.receipts("dispatch")), 1)
        self.assertTrue(all(
            entry["chat"] == BINDING.chat for entry in self.workflow.services.receipts("send")
        ))

    def test_requires_host_end_and_matching_final_transcript(self):
        self.dispatch()
        self.chat("grant", "/会议 授权纪要 M0001")
        submit(self.port, "recall", transcript_event("other-bot", "record", topic="其他会议"))
        submit(self.port, "recall", transcript_event(self.bot, "wrong-record", topic="错误录制"))
        self.emit("recording_allowed", "allowed", recording_id="record")
        self.emit("admitted", "admitted")
        submit(self.port, "recall", transcript_event(self.bot, "record"))
        self.workflow.drain()
        self.assertEqual(self.sent_notes(), [])
        self.assertEqual(self.row("SELECT COUNT(*) FROM trace WHERE model IS NOT NULL")[0], 0)
        self.emit("call_ended", "end", reason="host_ended")
        self.workflow.drain()
        texts = [receipt["text"] for receipt in self.sent_notes()]
        self.assertEqual(len(texts), 1)
        self.assertNotIn("错误录制", texts[0])
        note_path = self.row("SELECT notes FROM meetings")[0]
        note = self.workflow.store.load(note_path)
        segments = self.workflow.store.load(note["transcript"])["segments"]
        self.assertEqual(note["meeting"], "M0001")
        self.assertEqual(note["items"][-1]["owner"], "小林")
        self.assertIn("已脱敏", segments[-1]["text"])
        self.assertNotIn("fixture@example.invalid", str(segments))

    def test_active_meeting_blocks_second_invite_and_user_can_leave(self):
        self.dispatch()
        self.chat("second", ZOOM_URL)
        self.chat("leave", "/会议 退会 M0001")
        self.workflow.drain()
        self.assertEqual(len(self.workflow.services.receipts("dispatch")), 1)
        self.assertEqual(len(self.workflow.services.receipts("leave")), 1)
        self.assertEqual(self.row("SELECT problem FROM meetings")[0], "user_left")
        self.emit("call_ended", "late-host-end", reason="host_ended")
        submit(self.port, "recall", transcript_event(self.bot, "record"))
        self.workflow.drain()
        self.assertEqual(self.sent_notes(), [])

    def test_archived_note_and_queued_delivery_use_new_private_view(self):
        self.dispatch()
        self.chat("grant", "授权纪要")
        self.emit("recording_allowed", "allowed", recording_id="record")
        self.emit("admitted", "admitted")
        self.emit("call_ended", "end", reason="host_ended")
        submit(self.port, "recall", transcript_event(self.bot, "record"))
        while not (saved := self.row("SELECT notes FROM meetings")[0]):
            self.assertTrue(self.workflow.step())
        old_note = self.workflow.store.load(saved)
        old_note.pop("title")
        old_note.pop("ended_at")
        old_note["schema_version"] = 1
        old = self.workflow.store.save(1, "notes-v1", old_note)
        with self.workflow.store.connect(write=True) as db:
            db.execute("UPDATE meetings SET notes=? WHERE id=1", (old,))
            db.execute("UPDATE jobs SET payload=? WHERE job_key='notes:1:1'", (
                encode({"chat": BINDING.chat, "note_page": 1, "page_count": 1,
                        "text": "会议 M0001 纪要\n旧样式 [S1]"}),
            ))
        self.workflow.drain()
        self.chat("read", "查看纪要")
        self.workflow.drain()
        sent = self.sent_notes()[0]["text"]
        self.assertEqual(sent, self.workflow.services.receipts("send")[-1]["text"])
        self.assertIn("Zoom 会议纪要", sent)
        self.assertIn("待确认问题", sent)
        self.assertNotIn("结束时间", sent)
        self.assertNotRegex(sent, r"M0001|\[S\d+\]|旧样式")

    def test_removed_bot_and_denied_recording_never_generate_notes(self):
        for index, terminal in enumerate(("removed", "permission_denied"), 1):
            self.chat(f"invite-{index}", ZOOM_URL)
            self.workflow.drain()
            self.bot = self.workflow.services.receipts("dispatch")[-1]["bot_id"]
            self.chat(f"grant-{index}", f"/会议 授权纪要 M{index:04d}")
            self.emit("admitted", f"admitted-{index}")
            self.emit("recording_allowed", f"allowed-{index}", recording_id=f"r{index}")
            if terminal == "removed":
                self.emit("call_ended", f"end-{index}", reason=terminal)
            else:
                self.emit(terminal, f"end-{index}")
            submit(self.port, "recall", transcript_event(self.bot, f"r{index}"))
            self.workflow.drain()
        self.assertEqual(self.sent_notes(), [])
        self.assertEqual(self.row("SELECT COUNT(*) FROM meetings WHERE closed=1")[0], 2)

    def test_transcript_failure_arriving_before_permission(self):
        self.dispatch()
        self.emit("transcript_failed", "failure", recording_id="record")
        self.emit("call_ended", "end", reason="host_ended")
        self.emit("recording_allowed", "allowed", recording_id="record")
        self.workflow.drain()
        self.assertEqual(self.row("SELECT problem FROM meetings")[0], "transcript_failed")
        self.assertEqual(self.sent_notes(), [])

    def test_disabling_automatic_authorization_pauses_queued_work(self):
        self.dispatch()
        with self.workflow.store.connect(write=True) as db:
            db.execute("UPDATE settings SET value=1 WHERE name='automatic_notes'")
        self.emit("admitted", "admitted")
        self.emit("recording_allowed", "allowed", recording_id="record")
        self.emit("call_ended", "end", reason="host_ended")
        submit(self.port, "recall", transcript_event(self.bot, "record"))
        for _ in range(4):
            self.assertTrue(self.workflow.step())
        self.chat("disable", "/会议 关闭自动纪要")
        self.workflow.drain()
        self.assertEqual(self.row("SELECT state FROM jobs WHERE kind='generate'")[0], "paused")
        self.assertEqual(self.sent_notes(), [])
        restarted = workflow_for(self.path, automatic_notes=True)
        with restarted.store.connect() as db:
            self.assertEqual(db.execute("SELECT value FROM settings").fetchone()[0], 0)
        self.chat("allow", "/会议 授权纪要 M0001")
        restarted.drain()
        self.assertEqual(len(self.sent_notes()), 1)

    def test_restart_reconciles_dispatch_after_local_transaction_rolls_back(self):
        self.chat("invite", ZOOM_URL)
        self.assertTrue(self.workflow.step())
        self.assertTrue(self.workflow.step())
        before = self.workflow.services.perform

        def committed_provider_then_interrupted(operation, kind, payload):
            before(operation, kind, payload)
            raise RuntimeError("simulated interruption after provider commit")

        with patch.object(self.workflow.services, "perform", committed_provider_then_interrupted):
            with self.assertRaisesRegex(RuntimeError, "interruption"):
                self.workflow.step()
        self.assertIsNone(self.row("SELECT bot_id FROM meetings")[0])
        resumed = workflow_for(self.path)
        resumed.drain()
        self.assertEqual(len(resumed.services.receipts("dispatch")), 1)
        self.assertIsNotNone(self.row("SELECT bot_id FROM meetings")[0])
        self.assertEqual(
            self.row("SELECT reason FROM trace WHERE reason='recovered_provider_receipt'")[0],
            "recovered_provider_receipt",
        )

    def test_background_worker_processes_signed_http_events(self):
        with running_server(self.workflow) as port:
            submit(port, "seatalk", chat_event("invite", ZOOM_URL))
            deadline = time.monotonic() + 2
            while self.row("SELECT bot_id FROM meetings WHERE bot_id IS NOT NULL") is None:
                if time.monotonic() >= deadline:
                    self.fail("background worker did not dispatch")
                time.sleep(0.01)
        self.assertEqual(len(self.workflow.services.receipts("dispatch")), 1)
