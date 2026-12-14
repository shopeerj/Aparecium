import base64
import hmac
import json
import socket
import subprocess
import tempfile
import time
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from mtgbuddy.recall import CAPTURE_SECONDS, HOST, RecallApproval, RecallClient, RecallError
from mtgbuddy.project_pilot import ProjectPilot
from mtgbuddy.project_replay import FixtureProjectModel
from mtgbuddy.seatalk import ACK, SeaTalkClient, SeaTalkConfig
from mtgbuddy.storage import encode
from mtgbuddy.trial import LiveTrial, START_COMMAND
from mtgbuddy.zoom_oauth import ZoomError


BOT_ID = "f3315245-159a-48c1-8be0-94513979d0b9"
RECORDING_ID = "314c9a44-032b-438b-b451-7b5b1e1b44c3"
TRANSCRIPT_ID = "df3172c4-d22c-4c7c-900f-295d03e9ac80"
URL = "https://zoom.us/j/12345678901?pwd=fixture"
DOWNLOAD = "https://recallai-example.s3.ap-northeast-1.amazonaws.com/transcript?signature=fixture"
APP = SeaTalkConfig("trial-app", "trial-owner", "app-fixture", "sign-fixture")
SIGNING_KEY = b"recall-signing-fixture-key"
CALLBACK_CONFIG = {
    "RECALL_RECORDING_CALLBACK_ORIGIN": "https://recording.example.invalid",
    "RECALL_WORKSPACE_VERIFICATION_SECRET": "whsec_" + base64.b64encode(SIGNING_KEY).decode(),
}


def fixture_pdf(text):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    page = writer.add_blank_page(width=300, height=300)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode("ascii"))
    page.replace_contents(content)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def recall_headers(message_id, *, timestamp=None):
    when = str(int(time.time()) if timestamp is None else timestamp)
    signature = base64.b64encode(hmac.digest(SIGNING_KEY, f"{message_id}.{when}.".encode(), "sha256")).decode()
    return {"Webhook-Id": message_id, "Webhook-Timestamp": when, "Webhook-Signature": f"v1,{signature}"}


class LiveTrialTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        guard = patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden"))
        guard.start()
        self.addCleanup(guard.stop)
        self.root = Path(self.directory.name)
        self.calls = []
        self.messages = []
        self.message_tags = []
        self.model_calls = []
        self.status = "host_ended"
        self.create_failed = False
        self.send_failed = False
        self.recording_limit = CAPTURE_SECONDS
        self.resident_completed_at = datetime.now(timezone.utc)
        self.approval_wait = 45
        self.recording_oauth = None
        self.host_approval = False
        self.shop_agent_recording = False
        self.start_failed = False
        self.callback_path = None
        self.skip_recording_callback = False
        self.service = self.new_service()

    def new_service(self, trial="trial", *, material_reader=None, project_tracking=False):
        with patch.dict("os.environ", CALLBACK_CONFIG):
            service = LiveTrial(
                self.root / "inbox.sqlite3", self.root / trial, APP, URL,
                RecallClient("recall-fixture", self.recall, recording_limit_seconds=self.recording_limit,
                             approval_wait_seconds=self.approval_wait),
                "/fixture/codex", client=SeaTalkClient(APP, self.seatalk), recording_oauth=self.recording_oauth,
                host_approval=self.host_approval, shop_agent_recording=self.shop_agent_recording,
                material_reader=material_reader, project_tracking=project_tracking,
            )
        service.workflow.notes.run = self.codex
        return service

    def recall(self, host, method, path, payload, headers, limit):
        self.calls.append((host, method, path))
        if host != HOST:
            self.assertNotIn("Authorization", headers)
            self.assertEqual(path, "/transcript?signature=fixture")
            if self.status == "empty_transcript":
                return []
            return [{
                "participant": {"id": 42, "name": "Private Person", "email": "name@example.test"},
                "words": [
                    {"text": "决定：试点今天开始", "start_timestamp": {"relative": 7198 if self.recording_limit is None else 0.25}},
                    {"text": "联系 name@example.test", "start_timestamp": {"relative": 7199 if self.recording_limit is None else 1}},
                ],
            }]
        self.assertEqual(headers["Authorization"], "Token recall-fixture")
        if method == "POST":
            if path == f"/api/v1/bot/{BOT_ID}/leave_call/":
                return None
            if path == f"/api/v1/bot/{BOT_ID}/request_recording_permission/":
                self.assertTrue(self.host_approval)
                self.assertIsNone(payload)
                return None
            if path == f"/api/v1/bot/{BOT_ID}/start_recording/":
                self.assertTrue(self.host_approval)
                self.assertEqual(payload["start_recording_on"], "call_join")
                self.assertIn("recallai_streaming", payload["transcript"]["provider"])
                self.assertIsNone(payload["video_mixed_mp4"])
                if self.start_failed:
                    raise RecallError("transport_error", transient=True)
                return None
            self.assertEqual(path, "/api/v1/bot/")
            self.assertEqual(payload["meeting_url"], URL)
            if self.recording_limit is None:
                self.assertNotIn("in_call_recording_timeout", payload["automatic_leave"])
            else:
                self.assertEqual(payload["automatic_leave"]["in_call_recording_timeout"], self.recording_limit)
            if self.host_approval:
                self.assertIsNone(payload["recording_config"])
                self.assertEqual(payload["automatic_leave"]["waiting_room_timeout"], 60)
                self.assertEqual(payload["automatic_leave"]["in_call_not_recording_timeout"], self.approval_wait)
                self.assertEqual(payload["automatic_leave"]["recording_permission_denied_timeout"], self.approval_wait)
                self.assertNotIn("join_at", payload)
            elif self.shop_agent_recording:
                self.assertNotIn("start_recording_on", payload["recording_config"])
                self.assertIsNone(payload["recording_config"]["video_mixed_mp4"])
                self.assertNotIn("zoom", payload)
            else:
                self.assertEqual(payload["recording_config"]["start_recording_on"], "call_join")
                self.assertIsNone(payload["recording_config"]["video_mixed_mp4"])
            self.assertNotIn("output_media", payload)
            if self.recording_oauth is not None and not self.skip_recording_callback:
                callback = urlsplit(payload["zoom"]["join_token_url"])
                self.assertEqual(callback.netloc, "recording.example.invalid")
                self.callback_path = callback.path
                fetch = self.service.zoom_recording.fetch
                self.assertEqual(fetch(callback.path, {}), (401, ""))
                stale = recall_headers("stale", timestamp=int(time.time()) - 301)
                self.assertEqual(fetch(callback.path, stale), (401, ""))
                signed = recall_headers("legitimate")
                self.assertEqual(fetch(callback.path, signed), (200, "test-signed-recording-token"))
                self.assertEqual(fetch(callback.path, signed), (409, ""))
            if self.recording_oauth is None:
                self.assertNotIn("zoom", payload)
            if self.create_failed:
                raise RecallError("transport_error", transient=True)
            return {"id": BOT_ID}
        self.assertEqual(path, f"/api/v1/bot/{BOT_ID}/")
        if self.status in ("waiting_room", "awaiting_permission", "approved"):
            changes = [{"code": "in_waiting_room"}]
            if self.status != "waiting_room":
                changes.append({"code": "in_call_not_recording"})
            if self.status == "approved":
                changes.append({"code": "recording_permission_allowed"})
            return {"id": BOT_ID, "status_changes": changes, "recordings": []}
        if self.status == "still_recording":
            return {"id": BOT_ID, "status_changes": [{"code": "in_call_recording"}], "recordings": []}
        if self.status == "sign_in_required":
            return {"id": BOT_ID, "status_changes": [
                {"code": "fatal", "sub_code": "meeting_requires_sign_in"},
            ], "recordings": []}
        if self.status == "denied":
            return {"id": BOT_ID, "status_changes": [
                {"code": "in_call_not_recording"}, {"code": "recording_permission_denied"},
            ], "recordings": []}
        if self.status == "waiting_room_timeout":
            return {"id": BOT_ID, "status_changes": [
                {"code": "in_waiting_room"},
                {"code": "call_ended", "sub_code": "timeout_exceeded_waiting_room"},
                {"code": "done"},
            ], "recordings": []}
        if self.status == "removed":
            return {"id": BOT_ID, "status_changes": [
                {"code": "in_call_recording"},
                {"code": "call_ended", "sub_code": "bot_kicked_from_call"},
            ], "recordings": []}
        end_at = self.resident_completed_at.isoformat() if self.recording_limit is None else "2026-12-09T08:11:30Z"
        started_at = ((self.resident_completed_at - timedelta(hours=2)).isoformat() if self.recording_limit is None
                      else "2026-12-09T08:10:30Z" if self.host_approval else "2026-12-09T08:10:00Z")
        end_code = "timeout_exceeded_in_call_recording" if self.status == "recording_limit" else "call_ended_by_host"
        return {
            "id": BOT_ID, "status_changes": [
                {"code": "joining_call", "created_at": started_at if self.recording_limit is None else "2026-12-09T08:09:35Z"},
                *([{"code": "recording_permission_allowed"}] if self.host_approval else []),
                {"code": "in_call_recording"},
                {"code": "call_ended", "sub_code": end_code, "created_at": end_at},
                {"code": "done", "created_at": end_at if self.recording_limit is None else "2026-12-09T08:11:35Z"},
            ],
            "recordings": [{
                "id": RECORDING_ID,
                "started_at": started_at,
                "completed_at": end_at,
                "media_shortcuts": {"transcript": {
                    "id": TRANSCRIPT_ID, "recording_id": RECORDING_ID,
                    "status": {"code": "processing" if self.status == "host_processing" else "done"},
                    "data": {"download_url": DOWNLOAD},
                }},
            }],
        }

    def seatalk(self, path, body, token=""):
        if path == "/auth/app_access_token":
            return 200, {"code": 0, "app_access_token": "fixture", "expire": 120}
        self.assertEqual(path, "/messaging/v2/single_chat")
        self.assertEqual(body["employee_code"], APP.employee_code)
        self.assertEqual(token, "fixture")
        tagged = body["message"]
        self.message_tags.append(tagged["tag"])
        if tagged["tag"] == "interactive_message":
            heading, description = tagged["interactive_message"]["elements"]
            self.assertEqual((heading["element_type"], description["element_type"]), ("title", "description"))
            self.assertEqual(description["description"]["format"], 1)
            message = heading["title"]["text"] + "\n\n" + description["description"]["text"]
        else:
            self.assertEqual(tagged["text"]["format"], 1)
            message = tagged["text"]["content"]
        self.messages.append(message)
        if self.send_failed and "｜会议纪要" in message:
            raise TimeoutError
        return 200, {"code": 0}

    def codex(self, argv, *, input, cwd, **kwargs):
        self.assertIn("gpt-6.2-sol", argv)
        self.assertIn("--ephemeral", argv)
        self.assertIn("shell_tool", argv)
        self.assertIn("--ignore-user-config", argv)
        self.assertNotIn("RECALL_API_KEY", kwargs["env"])
        self.assertNotIn("name@example.test", input)
        self.assertNotIn("Private Person", input)
        self.assertNotIn("fixture-sign", input)
        fields = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())["required"]
        stage = "issues" if fields == ["issues"] else "items"
        self.model_calls.append(stage)
        payload = {"issues": []} if stage == "issues" else {"title": "试点启动安排", "items": [{
            "kind": "decision", "text": "试点今天开始", "segment_id": "T0001",
            "quote": "试点今天开始", "owner": None, "due": None, "depends_on": None, "related": None, "status": None,
        }]}
        Path(argv[argv.index("--output-last-message") + 1]).write_text(encode(payload))
        return subprocess.CompletedProcess(argv, 0, encode({
            "type": "turn.completed", "usage": {"input_tokens": 250, "output_tokens": 60},
        }) + "\n", "")

    def send(self, event_id, content=URL, *, owner=APP.employee_code, signed=True):
        raw = encode({
            "app_id": APP.app_id, "event_type": "message_from_bot_subscriber", "event_id": event_id,
            "event": {"employee_code": owner, "message": {"tag": "text", "text": {"content": content}}},
        }).encode()
        return self.service.receive(raw, APP.callback_signature(raw) if signed else "")

    def drain(self):
        for _ in range(30):
            if not self.service.step():
                return
        self.fail("trial did not drain")

    def poll(self, state):
        self.status = state
        self.service.poller.next_poll = 0
        self.drain()

    def new_host_approval_trial(self, status="waiting_room"):
        self.host_approval = True
        self.recording_limit = 60
        self.status = status
        self.service = self.new_service()
        self.send("start", START_COMMAND)
        self.drain()

    def recording_actions(self):
        return [path.rsplit("/", 2)[-2] for _, method, path in self.calls if method == "POST" and BOT_ID in path]

    def test_live_adapters_return_grounded_notes_and_record_usage_after_host_ends(self):
        self.recording_limit = 180
        self.service = self.new_service()
        self.assertEqual(self.send("foreign", owner="someone-else"), (200, ACK, False))
        self.assertEqual(self.send("unsigned", signed=False)[0], 401)
        self.assertEqual(self.send("different", "https://zoom.us/j/12345678902"), (200, ACK, False))
        self.assertEqual(self.send("first", START_COMMAND), (200, ACK, True))
        self.assertEqual(self.send("first", START_COMMAND), (200, ACK, False))
        self.drain()
        self.assertEqual(self.model_calls, ["items", "issues"])
        self.assertIn("已收到这场会议的邀请", self.messages[0])
        self.assertIn("试点启动安排｜会议纪要", self.messages[1])
        self.assertIn("试点今天开始", self.messages[1])
        self.assertIn("16:11（北京时间）", self.messages[1])
        self.assertNotRegex("\n".join(self.messages), r"(?:M|T)\d{4}")
        with self.service.receipts.store.connect() as db:
            usage = [json.loads(row[0]) for row in db.execute(
                "SELECT usage FROM live_receipts WHERE usage IS NOT NULL"
            )]
        self.assertIn(250, [row.get("input_tokens") for row in usage])
        estimate = next(row for row in usage if "bot_active_seconds" in row)
        self.assertEqual(estimate["bot_active_seconds"], 120)
        self.assertEqual(estimate["transcription_seconds_estimate"], 90)
        self.assertAlmostEqual(estimate["usd_estimate"], 0.020417)
        self.service = self.new_service()
        self.send("second")
        self.drain()
        self.assertIn("已安排过代听", self.messages[-1])
        self.assertEqual(sum(call[1] == "POST" for call in self.calls), 1)

    def test_no_model_or_download_after_denial_or_removal(self):
        for reason in ("denied", "removed"):
            with self.subTest(reason=reason):
                self.root = self.root / reason
                self.status = reason
                self.service = self.new_service()
                self.send(reason)
                self.drain()
                with self.service.workflow_store.connect() as db:
                    state = db.execute("SELECT closed,problem FROM meetings").fetchone()
                self.assertEqual(tuple(state), (1, "permission_denied" if reason == "denied" else "removed"))
        self.assertFalse(self.model_calls)
        self.assertTrue(all(call[0] == HOST for call in self.calls))

    def test_uncertain_dispatch_is_not_retried_after_restart(self):
        self.create_failed = True
        self.send("start")
        self.drain()
        self.service = self.new_service()
        self.send("again")
        self.drain()
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.model_calls)
        with self.service.receipts.store.connect() as db:
            row = db.execute("SELECT state,failure FROM live_receipts WHERE operation='dispatch:1'").fetchone()
            self.assertEqual(tuple(row), ("uncertain", "transport_error"))

    def test_reports_zoom_sign_in_requirement_to_owner(self):
        self.status = "sign_in_required"
        self.send("start")
        self.drain()
        self.send("status", "会议状态")
        self.drain()
        self.assertIn("Zoom 要求登录，我未能加入这场会议", self.messages[-1])
        self.assertFalse(self.model_calls)

    def test_uncertain_notes_delivery_is_not_replayed(self):
        self.send_failed = True
        self.send("start")
        self.drain()
        self.service = self.new_service()
        self.send("status", "/会议 状态 M0001")
        self.drain()
        self.assertEqual(sum("试点启动安排｜会议纪要" in message for message in self.messages), 1)
        self.assertIn("无法确认纪要是否送达", self.messages[-1])

    def test_queued_dispatch_cannot_be_used_by_a_new_trial(self):
        self.assertEqual(self.send("old-start", START_COMMAND), (200, ACK, True))
        self.service = self.new_service("new-trial")
        self.drain()
        self.assertFalse(self.calls)
        self.assertFalse(self.messages)

    def test_automatic_recording_is_bound_before_dispatch_and_ends_with_meeting(self):
        zoom_requests = []

        def token(meeting):
            zoom_requests.append(meeting)
            return "test-signed-recording-token", time.time() + 120

        self.recording_oauth = SimpleNamespace(join_token=token)
        self.service = self.new_service()
        self.send("auto-start")
        self.drain()
        self.assertEqual(zoom_requests, ["12345678901"])
        self.assertIn("核对 Zoom 自动录制授权", self.messages[0])
        self.assertIn("试点启动安排｜会议纪要", self.messages[-1])
        self.assertEqual(self.service.zoom_recording.fetch(self.callback_path, recall_headers("late")), (403, ""))
        self.recording_oauth = None
        with self.assertRaisesRegex(ValueError, "original recording mode"):
            self.new_service()

    def test_host_controls_when_recording_starts_and_notes_go_to_the_original_chat(self):
        self.new_host_approval_trial()
        self.assertIn("我入会后会向主持人申请录制", self.messages[0])
        self.assertEqual(self.recording_actions(), [])
        self.poll("awaiting_permission")
        self.assertEqual(self.recording_actions(), ["request_recording_permission"])
        self.assertIn("请主持人在 Zoom 中选择「允许」", self.messages[-1])

        self.service = self.new_service()
        self.poll("awaiting_permission")
        self.assertEqual(self.recording_actions(), ["request_recording_permission"])
        self.assertFalse(self.model_calls)
        self.poll("approved")
        self.poll("approved")
        self.assertEqual(self.recording_actions(), ["request_recording_permission", "start_recording"])
        self.assertFalse(self.model_calls)
        self.poll("host_ended")
        self.assertEqual(self.model_calls, ["items", "issues"])
        self.assertIn("试点启动安排｜会议纪要", self.messages[-1])
        for heading in ("会议背景", "关键结论", "待确认问题", "行动项"):
            self.assertIn(heading, self.messages[-1])
        self.assertNotRegex("\n".join(self.messages), r"(?:M|T)\d{4}")
        self.assertEqual(sum("向主持人申请录制。请主持人" in message for message in self.messages), 1)

    def test_host_denial_ends_the_trial_without_recording_or_notes(self):
        self.new_host_approval_trial("awaiting_permission")
        self.poll("denied")
        self.assertEqual(self.recording_actions(), ["request_recording_permission", "leave_call"])
        self.assertFalse(self.model_calls)
        self.assertIn("未允许录制", self.messages[-1])

    def test_waiting_room_timeout_explains_why_the_bot_never_requested_recording(self):
        self.new_host_approval_trial()
        self.poll("waiting_room_timeout")
        self.assertEqual(self.recording_actions(), [])
        self.assertFalse(self.model_calls)
        self.assertIn("在等候室等待主持人放行超时", self.messages[-1])

    def test_unverified_recording_stops_before_the_model(self):
        self.new_host_approval_trial("awaiting_permission")
        self.poll("still_recording")
        self.assertEqual(self.recording_actions(), ["request_recording_permission", "leave_call"])
        self.assertFalse(self.model_calls)
        self.assertIn("无法核实主持人已批准录制", self.messages[-1])

    def test_host_approval_trial_stops_at_session_limit(self):
        self.new_host_approval_trial("awaiting_permission")
        with self.service.workflow_store.connect(write=True) as db:
            started = datetime.now(timezone.utc) - timedelta(seconds=self.service.host_session_limit + 1)
            db.execute("UPDATE meetings SET created_at=?", (started.isoformat(),))
        self.poll("approved")
        self.assertEqual(self.recording_actions(), ["request_recording_permission", "leave_call"])
        self.assertIn("已到本次测试时限", self.messages[-1])

    def test_extended_trial_leaves_extra_time_to_check_the_zoom_prompt(self):
        self.approval_wait = 120
        self.new_host_approval_trial("awaiting_permission")
        self.assertEqual(self.service.host_session_limit, 240)
        self.assertEqual(self.recording_actions(), ["request_recording_permission"])

    def test_shop_agent_recording_config_uses_recall_default_without_extra_calls(self):
        self.recording_limit = 60
        self.shop_agent_recording = True
        self.status = "awaiting_permission"
        self.service = self.new_service()
        self.send("start", START_COMMAND)
        self.drain()
        self.assertEqual(self.recording_actions(), [])
        self.assertFalse(self.model_calls)
        self.poll("host_ended")
        self.assertEqual(self.recording_actions(), [])
        self.assertIn("试点启动安排｜会议纪要", self.messages[-1])

    def test_uncertain_start_uses_later_recall_state_without_retrying(self):
        self.new_host_approval_trial("awaiting_permission")
        self.start_failed = True
        self.poll("approved")
        self.service = self.new_service()
        self.poll("approved")
        self.assertEqual(self.recording_actions(), ["request_recording_permission", "start_recording"])
        self.poll("host_ended")
        self.assertIn("试点启动安排｜会议纪要", self.messages[-1])

    def test_zoom_preflight_denial_stops_before_paid_dispatch(self):
        def no_access(meeting):
            raise ZoomError("rejected", unauthorized=True)

        self.recording_oauth = SimpleNamespace(join_token=no_access)
        self.service = self.new_service()
        self.send("auto-start")
        self.drain()
        self.assertFalse(self.calls)
        self.assertFalse(self.model_calls)
        self.assertIn("Zoom 未授权本场自动录制", self.messages[-1])

    def test_recording_without_verified_callback_stops_capture_and_model(self):
        self.recording_oauth = SimpleNamespace(join_token=lambda meeting: ("unused", time.time() + 120))
        self.skip_recording_callback = True
        self.status = "still_recording"
        self.service = self.new_service()
        self.send("auto-start")
        self.drain()
        self.assertTrue(any(path.endswith("/leave_call/") for _, _, path in self.calls))
        self.assertFalse(self.model_calls)
        self.assertIn("无法确认本场自动录制权限", self.messages[-1])

    def test_private_welcome_once_and_repeatable_help(self):
        def enter(event_id, owner=APP.employee_code):
            raw = encode({"app_id": APP.app_id, "event_type": "user_enter_chatroom_with_bot", "event_id": event_id,
                          "event": {"employee_code": owner}}).encode()
            return self.service.receive(raw, APP.callback_signature(raw))

        self.assertEqual(enter("foreign", "someone-else"), (200, ACK, False))
        self.assertEqual(enter("first"), (200, ACK, True))
        self.assertEqual(enter("reenter"), (200, ACK, False))
        self.send("help-1", "/help")
        self.drain()
        self.service = self.new_service("another-trial")
        self.assertEqual(enter("reenter-after-restart"), (200, ACK, False))
        self.send("help-2", "/help")
        self.drain()
        self.assertEqual(sum("你好，我是 Aparecium" in text for text in self.messages), 1)
        self.assertEqual(sum("Aparecium 使用指南" in text for text in self.messages), 2)
        for guide in self.messages[1:]:
            self.assertIn("自动整理纪要", guide)
            self.assertIn("发送「/help」可以再次查看完整指南", guide)
            self.assertNotIn("授权纪要", guide)
            self.assertNotIn("关闭自动纪要", guide)
            self.assertNotIn("**项目与材料**", guide)
        self.assertEqual(self.message_tags, ["text", "interactive_message", "interactive_message"])
        self.assertFalse(self.calls)

    def test_obsolete_note_commands_do_not_disable_automatic_delivery(self):
        self.send("old-command", "/会议 关闭自动纪要")
        self.send("invite")
        self.drain()
        self.assertIn("纪要会自动整理", self.messages[0])
        self.assertEqual(self.model_calls, ["items", "issues"])
        self.assertIn("试点启动安排｜会议纪要", self.messages[-1])

    def test_reissue_from_final_transcript_does_not_dispatch_again(self):
        with patch.object(self.service.workflow.notes, "generate", return_value={"invalid": True}):
            self.send("invite")
            self.drain()
        self.assertIn("待复核", self.messages[-1])
        self.service.reissue_incomplete_notes()
        self.service.reissue_incomplete_notes()
        self.drain()
        self.assertEqual(self.model_calls, ["items", "issues"])
        self.assertIn("补发完整纪要", self.messages[-1])
        self.assertIn("试点今天开始", self.messages[-1])
        self.assertEqual(sum(method == "POST" and path == "/api/v1/bot/" for _, method, path in self.calls), 1)
        self.assertEqual(sum("补发完整纪要" in message for message in self.messages), 1)

    def test_owner_can_retry_flagged_notes_from_private_chat(self):
        with patch.object(self.service.workflow.notes, "generate", return_value={"invalid": True}):
            self.send("invite")
            self.drain()
        self.assertIn("发送「重试纪要」", self.messages[-1])
        self.assertFalse(self.send("foreign-retry", "重试纪要", owner="someone-else")[2])
        self.assertTrue(self.send("retry", "重试纪要")[2])
        self.assertFalse(self.send("retry", "重试纪要")[2])
        self.drain()
        self.assertIn("已开始用本场转录", self.messages[-2])
        self.assertIn("补发完整纪要", self.messages[-1])
        self.assertEqual(self.model_calls, ["items", "issues"])
        self.assertEqual(sum(method == "POST" and path == "/api/v1/bot/" for _, method, path in self.calls), 1)

    def test_material_intake_stays_in_the_bound_private_chat(self):
        reader = SimpleNamespace(read=lambda text: {
            "kind": "doc", "title": "发布说明", "url": text,
            "entries": [{"anchor": "段落 1", "text": "下周一发布", "author": None, "source_at": None}],
        })
        self.service = self.new_service(material_reader=reader)
        self.assertFalse(self.send("foreign-project", "新建项目 别人的项目", owner="someone-else")[2])
        self.assertTrue(self.send("owner-project", "新建项目 Atlas")[2])
        self.assertTrue(self.send("owner-material", "Atlas：https://docs.google.com/document/d/DOC123/edit")[2])
        self.assertTrue(self.send("owner-status", "Atlas：查看项目材料")[2])
        self.drain()
        self.assertTrue(any("发布说明" in message for message in self.messages))
        self.assertFalse(self.calls)
        self.assertFalse(self.model_calls)

    def test_project_note_uses_scoped_codex_path_with_mock_transport(self):
        service = self.service = self.new_service(project_tracking=True)
        calls = []
        note = "我刚和陈晨、周宁确认，周二上线。"

        def interpret(argv, *, input, cwd, **kwargs):
            self.assertIn("gpt-6.2-sol", argv)
            self.assertNotIn(APP.app_secret, input)
            self.assertIn(note, input)
            calls.append(input)
            item = {"kind": "confirmation", "topic": "上线时间", "text": "周二上线。",
                    "source": "1", "quote": note, "value": "周二上线", "owner": None, "due": None, "status": None}
            target = Path(argv[argv.index("--output-last-message") + 1])
            target.write_text(encode({"items": [item]}), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")

        service.workflow.project_tracker.model.run = interpret
        self.assertFalse(self.send("foreign", "新建项目 Atlas", owner="someone-else")[2])
        self.assertTrue(self.send("new-project", "新建项目 Atlas")[2])
        self.assertTrue(self.send("confirm-note", f"Atlas：{note}")[2])
        self.assertTrue(self.send("query", "Atlas 最新进展？")[2])
        self.drain()
        self.assertIn("**已确认**　周二上线", self.messages[-1])
        self.assertIn(note, self.messages[-1])
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.calls)

    def test_capture_has_no_duration_cap_unless_a_trial_sets_one(self):
        def create(host, method, path, payload, headers, limit):
            self.assertNotIn("in_call_recording_timeout", payload["automatic_leave"])
            self.assertNotIn("start_recording_on", payload["recording_config"])
            return {"id": BOT_ID}

        uncapped = RecallClient("recall-fixture", create)
        self.assertEqual(uncapped.create(URL, shop_agent_recording=True), BOT_ID)
        with self.assertRaisesRegex(ValueError, "trial requires a recording limit"):
            LiveTrial(self.root / "inbox.sqlite3", self.root / "uncapped", APP, URL, uncapped, "/fixture/codex")

    def test_project_pilot_sample_uses_only_verified_private_sender(self):
        with self.service.store.connect(write=True) as db:
            db.execute("INSERT INTO seatalk_owner VALUES (?, ?)", (APP.app_id, APP.employee_code))
        self.service = ProjectPilot(
            self.root / "inbox.sqlite3", self.root / "project", APP, "/fixture/codex",
            client=SeaTalkClient(APP, self.seatalk), sample_meetings=True, model=FixtureProjectModel(),
        )
        self.assertFalse(self.send("foreign", "样例会议一", owner="someone-else")[2])
        self.assertEqual(self.send("unsigned", "样例会议一", signed=False)[0], 401)
        self.assertTrue(self.send("sample", "样例会议一")[2])
        self.assertTrue(self.send("scope", "新建项目 Atlas")[2])
        self.drain()
        self.assertTrue(any("样例转录" in message for message in self.messages))
        self.assertTrue(any("已归档" in message and "灰度方案会" in message for message in self.messages))
        self.assertFalse(self.calls)
        with self.service.workflow_store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM project_sources WHERE state='indexed'").fetchone()[0], 1)
        self.send("sample-help", "/help")
        self.drain()
        self.assertIn("导入样例纪要", self.messages[-1])
        self.assertNotIn("会议代听与纪要", self.messages[-1])

    def new_resident(self, approval, *, recording_limit=None):
        with self.service.store.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO seatalk_owner VALUES (?, ?)", (APP.app_id, APP.employee_code))
        self.recording_limit = recording_limit
        self.shop_agent_recording = True
        service = ProjectPilot(
            self.root / "inbox.sqlite3", self.root / "resident", APP, "/fixture/codex",
            client=SeaTalkClient(APP, self.seatalk), pdf_uploads=(),
            recall=(RecallClient("recall-fixture", self.recall, recording_limit_seconds=recording_limit)
                    if approval else None),
            recall_approval=approval,
        )
        service.workflow.notes.run = self.codex

        def project_model(evidence, topics, *, attempt=None):
            return [{"kind": "decision", "topic": "试点启动", "text": "试点今天开始", "source": ref,
                     "quote": "试点今天开始", "value": "今天开始"}
                    for ref, source in evidence.items() if "试点今天开始" in source["text"]]

        service.workflow.project_tracker.model.interpret_project = project_model
        return service

    def test_resident_records_until_host_ends_and_archives_to_selected_project(self):
        current = datetime.now(timezone.utc)
        approval = RecallApproval("one-real-meeting", URL, current + timedelta(minutes=10))
        self.service = self.new_resident(approval)
        self.status = "waiting_room"
        self.send("wrong-sender", URL, owner="someone-else")
        self.send("invite", URL)
        self.drain()
        self.assertIn("新建项目", self.messages[-1])
        self.assertFalse(self.calls)
        self.send("project", "新建项目 Atlas")
        self.drain()
        with self.service.workflow_store.connect(write=True) as db:
            db.execute("UPDATE meetings SET created_at=?", ((current - timedelta(hours=2)).isoformat(),))
        self.service = self.new_resident(approval)
        self.status = "still_recording"
        self.drain()
        self.assertFalse(self.model_calls)
        self.assertEqual([path for _, method, path in self.calls if method == "POST"], ["/api/v1/bot/"])
        with self.service.workflow_store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT closed,admitted FROM meetings").fetchone()), (0, 1))
        self.status = "host_processing"
        self.service.recall_poller.next_poll = 0
        self.drain()
        self.assertFalse(self.model_calls)
        self.status = "host_ended"
        self.service.recall_poller.next_poll = 0
        self.drain()
        self.assertTrue(any("｜会议纪要" in text and "试点今天开始" in text for text in self.messages))
        self.assertTrue(any("已归档" in text and "Atlas" in text for text in self.messages))
        self.send("source", "Atlas：查看原文 试点今天开始")
        self.drain()
        self.assertIn("试点今天开始", self.messages[-1])
        self.assertIn("119:58", self.messages[-1])
        self.send("duplicate-invite", f"Atlas：{URL}")
        self.drain()
        self.assertIn("需要新的联调授权", self.messages[-1])
        self.assertEqual([path for _, method, path in self.calls if method == "POST"], ["/api/v1/bot/"])
        with self.service.workflow_store.connect() as db:
            result = db.execute("SELECT m.closed,m.end_reason,m.quality,p.name FROM meetings m "
                                "JOIN projects p ON m.project_id=p.id").fetchone()
            self.assertEqual(tuple(result), (1, "host_ended", "reviewed", "Atlas"))
        self.assertTrue(self.service.recall_poller.receipts.recorded(f"recall:usage:{BOT_ID}"))

        # Reopening a reviewed fixture reproduces the ordinary post-meeting retry path.
        with self.service.workflow_store.connect(write=True) as db:
            db.execute("UPDATE meetings SET quality='needs_review'")
        self.service = self.new_resident(None)
        self.send("retry-without-profile", "重试纪要")
        self.drain()
        self.assertTrue(any("已开始用本场转录重新整理纪要" in text for text in self.messages))
        self.assertEqual(self.model_calls.count("items"), 2)
        with self.service.workflow_store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT closed,quality,note_revision FROM meetings").fetchone()),
                             (1, "reviewed", 2))
        self.assertEqual([path for _, method, path in self.calls if method == "POST"], ["/api/v1/bot/"])

    def test_resident_empty_final_transcript_notifies_without_creating_project_evidence(self):
        expiry = datetime.now(timezone.utc) + timedelta(minutes=10)
        self.service = self.new_resident(RecallApproval("empty-test", URL, expiry))
        self.status = "empty_transcript"
        self.send("invite", URL)
        self.drain()
        self.send("scope", "新建项目 Atlas")
        self.service.recall_poller.next_poll = 0
        self.drain()
        self.assertIn("转录服务没有返回有效发言", self.messages[-1])
        self.assertFalse(self.model_calls)
        with self.service.workflow_store.connect() as db:
            meeting = db.execute("SELECT closed,end_reason,problem FROM meetings").fetchone()
            self.assertEqual(tuple(meeting), (1, "host_ended", "transcript_empty"))
            self.assertEqual(db.execute("SELECT count(*) FROM project_sources").fetchone()[0], 0)

    def test_resident_recording_limit_notifies_once_without_archiving_complete_minutes(self):
        expiry = datetime.now(timezone.utc) + timedelta(minutes=10)
        self.service = self.new_resident(RecallApproval("bounded-test", URL, expiry), recording_limit=120)
        self.status = "recording_limit"
        self.send("invite", URL)
        self.drain()
        self.send("scope", "新建项目 Atlas")
        self.service.recall_poller.next_poll = 0
        self.drain()
        self.service.recall_poller.next_poll = 0
        self.drain()
        self.assertEqual(sum("已达到本场录制时长上限" in message for message in self.messages), 1)
        self.assertIn("未生成完整纪要", self.messages[-1])
        self.assertFalse(self.model_calls)
        self.assertFalse(any(host != HOST for host, _, _ in self.calls))
        with self.service.workflow_store.connect() as db:
            meeting = db.execute("SELECT closed,end_reason,problem FROM meetings").fetchone()
            self.assertEqual(tuple(meeting), (1, "recording_limit_reached", "recording_limit_reached"))
            self.assertEqual(db.execute("SELECT count(*) FROM project_sources").fetchone()[0], 0)
        self.assertTrue(self.service.recall_poller.receipts.recorded(f"recall:usage:{BOT_ID}"))

    def test_resident_rechecks_approval_at_dispatch_and_welcomes_once(self):
        current = datetime.now(timezone.utc)
        approved = RecallApproval("expiry-test", URL, current + timedelta(minutes=10))
        self.service = self.new_resident(approved)

        def enter(event_id, owner=APP.employee_code):
            return self.service.receive_authenticated_event({"event_type": "user_enter_chatroom_with_bot",
                       "app_id": APP.app_id, "event_id": event_id, "event": {"employee_code": owner}})

        self.assertEqual(enter("foreign", "someone-else"), (200, ACK, False))
        self.assertEqual(enter("enter-first"), (200, ACK, True))
        self.drain()
        self.assertIn("上传 PDF", self.messages[-1])
        self.assertIn("/help", self.messages[-1])
        self.send("invite", URL)
        self.drain()
        self.send("scope", "新建项目 Atlas")
        self.assertTrue(self.service.step())  # Relay the verified private message.
        self.assertTrue(self.service.step())  # Reserve the approval before dispatch.
        expired = RecallApproval(approved.id, URL, current - timedelta(seconds=1))
        self.service = self.new_resident(expired)
        self.assertEqual(enter("after-restart"), (200, ACK, False))
        self.drain()
        self.assertFalse(self.calls)
        self.assertIn("派会前本场联调授权已失效", self.messages[-1])
        self.service = self.new_resident(None)
        self.send("guide", "/help")
        self.drain()
        guide = self.messages[-1]
        self.assertEqual(self.message_tags[-1], "interactive_message")
        self.assertIn("会议代听与纪要", guide)
        self.assertIn("每场需先登记代听授权", guide)
        self.assertIn("查看纪要", guide)
        self.assertIn("上传 PDF", guide)
        self.assertIn("查进展、待办和原话", guide)
        self.assertLess(guide.index("会议代听与纪要"), guide.index("项目与材料"))
        self.assertEqual(sum("你好，我是 Aparecium" in text for text in self.messages), 1)
        self.send("invite-without-profile", f"Atlas：{URL}")
        self.drain()
        self.assertIn("请发一条已获准联调的 Zoom 邀请", self.messages[-1])
        self.assertFalse(self.calls)

    def test_private_pdf_upload_waits_for_project_and_keeps_previous_version(self):
        with self.service.store.connect(write=True) as db:
            db.execute("INSERT INTO seatalk_owner VALUES (?, ?)", (APP.app_id, APP.employee_code))
        fetched = []
        real_pdf = find_spec("pypdf") is not None

        def get_file(path, token, limit):
            self.assertEqual(token, "fixture")
            self.assertGreater(limit, 100)
            fetched.append(path)
            version = path.rsplit("/", 1)[1]
            return 200, fixture_pdf(f"test {version}") if real_pdf else b"%PDF-" + version.encode()

        self.service = ProjectPilot(
            self.root / "inbox.sqlite3", self.root / "project", APP, "/fixture/codex",
            client=SeaTalkClient(APP, self.seatalk, file_transport=get_file), model=FixtureProjectModel(),
            pdf_uploads=("approved.pdf",),
        )

        def upload(event, file_id, *, owner=APP.employee_code, host="openapi.seatalk.io", signed=True):
            raw = encode({"app_id": APP.app_id, "event_type": "message_from_bot_subscriber", "event_id": event,
                          "event": {"employee_code": owner, "message": {"tag": "file", "file": {
                              "filename": "approved.pdf", "content": f"https://{host}/messaging/v2/file/{file_id}",
                          }}}}).encode()
            return self.service.receive(raw, APP.callback_signature(raw) if signed else "")

        self.assertFalse(upload("foreign", "original", owner="someone-else")[2])
        self.assertFalse(upload("different-host", "original", host="files.example.test")[2])
        self.assertEqual(upload("unsigned", "original", signed=False)[0], 401)
        parser = nullcontext() if real_pdf else patch("mtgbuddy.skills.project_progress.materials._pdf_pages",
                                                    side_effect=lambda body: [None, "test " + body[5:].decode()])
        with parser:
            self.assertTrue(upload("first-upload", "original")[2])
            self.drain()
            self.assertIn("收到 PDF「approved.pdf」", self.messages[-1])
            self.assertFalse(fetched)
            self.send("scope", "新建项目 Atlas")
            self.drain()
            self.assertIn("已导入「approved.pdf」", self.messages[-1])
            self.assertFalse(upload("first-upload", "original")[2])
            self.send("continuous", "接下来发的都归 Atlas")
            self.assertTrue(upload("second-upload", "updated")[2])
            self.drain()
            self.assertIn("已更新「approved.pdf」", self.messages[-1])
            self.send("current", "Atlas：查看原文 test")
            self.drain()
            self.assertIn("test updated", self.messages[-1])
            self.assertNotIn("test original", self.messages[-1])
            self.send("old", "Atlas：查看历史原文 test")
            self.drain()
            self.assertIn("第 2 页", self.messages[-1])
            self.assertIn("test original", self.messages[-1])
            self.assertNotIn("test updated", self.messages[-1])
        self.assertEqual(fetched, ["/messaging/v2/file/original", "/messaging/v2/file/updated"])
