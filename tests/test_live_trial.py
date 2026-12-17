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

from mtgbuddy.recall import (
    CAPTURE_SECONDS, HOST, RecallApproval, RecallClient, RecallError, load_recall_profile, resolve_zoom_invitation,
)
from mtgbuddy.project_pilot import ProjectPilot
from mtgbuddy.project_replay import FixtureProjectModel
from mtgbuddy.seatalk import ACK, SeaTalkClient, SeaTalkConfig
from mtgbuddy.skills.meeting_notes import prepare_draft, validate_draft
from mtgbuddy.storage import encode
from mtgbuddy.team_pilot import TeamPilot, load_private_users, resident_lock
from mtgbuddy.team_credit import TeamCredit, DEFAULT_RECORDING_SECONDS, OVERHEAD
from mtgbuddy.trial import LiveTrial, START_COMMAND
from mtgbuddy.zoom_oauth import ZoomError


BOT_ID = "f3315245-159a-48c1-8be0-94513979d0b9"
RECORDING_ID = "314c9a44-032b-438b-b451-7b5b1e1b44c3"
TRANSCRIPT_ID = "df3172c4-d22c-4c7c-900f-295d03e9ac80"
URL = "https://zoom.us/j/12345678901?pwd=fixture"
ROOM = "https://example.zoom.us/my/meeting.example"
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
        self.recipients = []
        self.allowed_recipients = {APP.employee_code}
        self.message_tags = []
        self.model_calls = []
        self.status = "host_ended"
        self.create_failed = False
        self.send_failed = False
        self.recording_limit = CAPTURE_SECONDS
        self.expected_zoom_url = URL
        self.dispatched_names = []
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
            self.assertEqual(payload["meeting_url"], self.expected_zoom_url)
            self.dispatched_names.append(payload["bot_name"])
            self.leave_config = payload["automatic_leave"]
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
        self.assertIn(body["employee_code"], self.allowed_recipients)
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
        self.recipients.append(body["employee_code"])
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

    def send(self, event_id, content=URL, *, owner=APP.employee_code, signed=True, sent=None, thread=None):
        raw = encode({
            **({"timestamp": sent} if sent is not None else {}),
            "app_id": APP.app_id, "event_type": "message_from_bot_subscriber", "event_id": event_id,
            "event": {"employee_code": owner, "message": {"tag": "text", "text": {"content": content},
                                                          **({"thread_id": thread} if thread else {})}},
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

    def test_local_review_warnings_do_not_trigger_retry(self):
        issue = dict(item=1, field="scope", reason="内部意见", segment_id="T0001", quote="试点今天开始")
        with patch.object(self.service.workflow.notes, "review", return_value=[
            dict(issue, kind="detail"), dict(issue, kind="uncertain")
        ]) as review:
            self.send("once", START_COMMAND)
            self.drain()
        self.assertEqual(review.call_count, 1)
        self.assertIn("范围待确认", self.messages[-1])
        self.assertNotRegex(self.messages[-1], "待复核|关键结论|内部意见|T0001")

    def test_blocking_review_revises_once_and_never_sends_disputed_fact(self):
        issue = dict(kind="incorrect", item=1, field="scope", reason="范围有误",
                     segment_id="T0001", quote="试点今天开始")
        with patch.object(self.service.workflow.notes, "review", return_value=[issue]) as review:
            self.send("once", START_COMMAND)
            self.drain()
        self.assertEqual(review.call_count, 2)
        self.assertEqual(sum("待复核" in msg for msg in self.messages), 1)
        self.assertNotIn("试点今天开始", self.messages[-1])
        self.assertIn("重试纪要", self.messages[-1])

    def test_correction_replaces_review_of_previous_draft(self):
        issue = dict(kind="conflict", item=1, field="due", reason="日期冲突",
                     segment_id="T0001", quote="试点今天开始")
        with patch.object(self.service.workflow.notes, "review", side_effect=[[issue], []]):
            self.send("once", START_COMMAND)
            self.drain()
        self.assertEqual(sum("｜会议纪要" in msg for msg in self.messages), 1)
        self.assertNotIn("待复核", self.messages[-1])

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
        self.assertIn("关键结论", self.messages[-1])
        for heading in ("会议背景", "待确认问题", "行动项", "转录中未见明确事项"):
            self.assertNotIn(heading, self.messages[-1])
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
        self.assertIn("｜会议纪要", self.messages[-1])
        self.assertIn("试点今天开始", self.messages[-1])
        self.assertEqual(sum(method == "POST" and path == "/api/v1/bot/" for _, method, path in self.calls), 1)
        self.assertEqual(sum("｜会议纪要" in message for message in self.messages), 1)

    def test_owner_can_retry_flagged_notes_from_private_chat(self):
        with patch.object(self.service.workflow.notes, "generate", return_value={"invalid": True}):
            self.send("invite")
            self.drain()
        self.assertIn("发送「重试纪要」", self.messages[-1])
        self.assertFalse(self.send("foreign-retry", "重试纪要", owner="someone-else")[2])
        before = len(self.messages)
        self.assertTrue(self.send("retry", "重试纪要")[2])
        self.assertFalse(self.send("retry", "重试纪要")[2])
        self.drain()
        self.assertEqual(len(self.messages) - before, 1)
        self.assertIn("｜会议纪要", self.messages[-1])
        self.assertEqual(self.model_calls, ["items", "issues"])
        self.assertEqual(sum(method == "POST" and path == "/api/v1/bot/" for _, method, path in self.calls), 1)

    def test_exact_quote_recovery_and_unverified_fields_are_independent(self):
        segment = {"id": "T0001", "text": "数 据 到 齐 后 核 对。下 午 同 步。金额 1 2 元。复 查，复 查。"}
        item = {"kind": "action", "text": "下周一核对数据", "segment_id": segment["id"],
                "quote": "数据到齐后核对", "owner": "小林", "due": "下周一", "depends_on": "数据到齐", "status": "待执行"}
        draft, changes, issues = prepare_draft({"title": "数据核对", "items": [item]}, [segment])
        self.assertFalse(issues)
        validate_draft(draft, [segment])
        cleaned, = draft["items"]
        self.assertIsNone(cleaned["due"])
        self.assertIsNone(cleaned["owner"])
        self.assertEqual(cleaned["text"], "核对数据")
        self.assertEqual(cleaned["quote"], "数 据 到 齐 后 核 对")
        self.assertEqual(cleaned["depends_on"], "数据到齐")
        self.assertIn("quote_spacing_restored", changes)
        self.assertEqual(item["due"], "下周一")
        bad = [dict(item, quote=q) for q in ("金额 12 元", "复查", "无此内容", "下午同步！")]
        bad.append(dict(item, segment_id="unknown"))
        draft, _, issues = prepare_draft({"title": "数据核对", "items": [item, *bad]}, [segment])
        self.assertEqual(len(issues), len(bad))
        self.assertEqual(draft["items"], [cleaned])

    def test_single_card_after_revision_and_failed_project_interpretation(self):
        self.service = self.new_team((), credit=TeamCredit(self.root / "team", initial_cents=471))
        worker = self.service.primary
        self.send("create", "新建项目 Atlas")
        self.drain()
        self.status = "waiting_room"
        self.send("invite", "Atlas：" + URL)
        self.drain()
        before = len(self.messages)
        good = {"kind":"action", "text":"核对试点", "quote":"试 点 今 天 开 始", "segment_id":"T0001",
                "owner": None, "due": "周五", "depends_on":None, "status":"待执行"}
        draft = {"title": "试点", "items": [good]}
        with patch.object(worker.workflow.notes, "generate", side_effect=[
                {"title":"试点", "items":[good, dict(good,quote="捏造的发言")]}, draft]), \
             patch.object(worker.workflow.notes, "review", return_value=[]), \
             patch.object(worker.workflow.project_tracker.model, "interpret_project", side_effect=TimeoutError):
            self.status = "host_ended"
            worker.recall_poller.next_poll = 0
            self.drain()
        results = [msg for msg in self.messages[before:] if "已开始录制" not in msg]
        self.assertEqual(len(results),1)
        text, = results
        self.assertEqual(self.message_tags[-1],"interactive_message")
        self.assertNotIn("预计完成时间 待确认", text)
        for part in ("下一步", "核对试点", "项目进展暂未更新", "项目　Atlas"):
            self.assertIn(part,text)
        for part in ("项目归档", "捏造的发言", "周五", "待复核"):
            self.assertNotIn(part,text)
        self.service = self.new_team((), credit=TeamCredit(self.root / "team"))
        self.drain()
        self.assertEqual(sum("｜会议纪要" in msg for msg in self.messages),1)

    def test_empty_note_has_only_one_retry_result_without_archive_echo(self):
        self.service = self.new_team((), credit=TeamCredit(self.root / "team", initial_cents=471))
        worker = self.service.primary
        self.send("create", "新建项目 Atlas")
        self.drain()
        worker.recall_poller.next_poll = 0
        with patch.object(worker.workflow.notes, "generate", return_value={"invalid":True}):
            self.send("invite", "Atlas：" + URL)
            self.drain()
        self.assertEqual(sum("待复核" in msg for msg in self.messages),1)
        self.assertFalse(any("项目归档" in msg or "建议　" in msg for msg in self.messages))
        before = len(self.messages)
        self.send("retry", "重试纪要")
        self.drain()
        self.assertEqual(len(self.messages)-before,1)
        self.assertIn("关键结论",self.messages[-1])
        self.assertIn("项目　Atlas",self.messages[-1])
        with worker.workflow_store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM project_sources WHERE state='indexed'").fetchone()[0],2)

    def test_long_notes_push_only_first_page_and_remainder_is_still_queryable(self):
        items = [{"kind": "decision", "text": f"第 {n} 项" + "试点" * 60, "segment_id": "T0001",
                  "quote": "试点今天开始", "owner": None, "due": None, "depends_on": None}
                 for n in range(18)]
        with patch.object(self.service.workflow.notes, "generate", return_value={"title": "试点", "items": items}):
            self.send("one")
            self.drain()
        self.assertEqual(sum("｜会议纪要" in message for message in self.messages), 1)
        self.assertIn("第2页", self.messages[-1])
        self.send("more", "/会议 纪要 第2页")
        self.drain()
        self.assertIn("第 2 页", self.messages[-1])
        self.assertIn("第 17 项", self.messages[-1])

    def test_verified_correction_enters_review_and_delivers_only_to_requester(self):
        credit = TeamCredit(self.root / "team", initial_cents=471)
        self.service = self.new_team(("second",), credit=credit)
        worker = self.service.pilots["second"]
        self.send("start", "新建项目 Atlas", owner="second")
        self.send("invite", "Atlas：" + URL, owner="second")
        with patch.object(worker.workflow.notes, "generate", return_value={"invalid": True}):
            self.drain()
        record = {"kind": "decision", "text": "试点今天开始", "segment_id": "T0001",
                  "quote": "试点今天开始", "owner": None, "due": None, "depends_on": None}
        candidate = {"title": "试点安排", "items": [record]}
        before = len(self.messages)
        with worker.workflow_store.connect(write=True) as db:
            meeting = db.execute("SELECT * FROM meetings").fetchone()
            with self.assertRaises(ValueError):
                self.service.primary.workflow.reissue_notes(db, meeting, candidate=candidate)
            with self.assertRaises(ValueError):
                worker.workflow.reissue_notes(db, meeting, candidate=dict(candidate, items=[dict(record, due="周五")]))
            worker.workflow.reissue_notes(db, meeting, candidate=candidate)
        self.service = self.new_team(("second",), credit=credit)
        self.drain()
        self.assertEqual(self.model_calls, ["issues"])
        self.assertEqual(self.recipients[before:], ["second"])
        self.assertIn("试点安排｜会议纪要", self.messages[-1])
        self.assertNotIn("待复核", self.messages[-1])
        self.assertEqual(len(self.dispatched_names), 1)
        with worker.workflow_store.connect() as db:
            result = db.execute("SELECT note_revision,closed,quality FROM meetings").fetchone()
            self.assertEqual(tuple(result), (2, 1, "reviewed"))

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
        self.assertIn("项目　Atlas", self.messages[-1])
        self.assertIn("灰度方案会", self.messages[-1])
        self.assertFalse(any("项目归档" in message for message in self.messages))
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
        self.stub_resident_model(service)
        return service

    def stub_resident_model(self, service):
        service.workflow.notes.run = self.codex

        def project_model(evidence, topics, *, attempt=None):
            return [{"kind": "decision", "topic": "试点启动", "text": "试点今天开始", "source": ref,
                     "quote": "试点今天开始", "value": "今天开始"}
                    for ref, source in evidence.items() if "试点今天开始" in source["text"]]

        service.workflow.project_tracker.model.interpret_project = project_model

    def task_team(self, **options):
        directory = self.root / "team"
        credit = TeamCredit(directory, initial_cents=None if (directory / "team-credit.sqlite3").exists() else 471)
        self.service = self.new_team(("second",), credit=credit, private_tasks=True, **options)
        self.status = "waiting_room"
        self.recording_limit = credit.quote(URL)[0]
        self.targets = []

        def transport(path, body, token=""):
            status, result = self.seatalk(path, body, token)
            if "message" in body:
                self.assertNotIn("thread_id", body)
                self.targets.append(body["message"].get("thread_id"))
                if body["message"]["tag"] == "interactive_message":
                    result["message_id"] = f"root-{len(self.messages)}"
            return status, result

        self.service.client.transport = transport

    def task_message(self, text, root=None, *, owner=APP.employee_code, sent=None):
        event_id = f"task-{len(self.messages)}"
        self.send(event_id, text, owner=owner, sent=int(time.time()) if sent is None else sent, thread=root)
        self.drain()
        return self.targets[-1]

    def test_private_progress_and_original_share_one_task_without_intent_service(self):
        self.task_team(private_intent=False)
        workflow = self.service.primary.workflow
        self.task_message("/新建项目 Atlas")
        def interpret(evidence, topics, *, attempt=None):
            return [dict(kind="proposal", topic="试点", source=ref, text="建议周五开展试点。", quote=entry["text"])
                    for ref, entry in evidence.items()]
        with patch.object(workflow.project_tracker.model, "interpret_project", side_effect=interpret):
            self.task_message("Atlas：备注：周五可以开始试点")
        root = self.task_message("Atlas：最新进展？")
        self.assertTrue(root)
        self.assertIn("建议周五开展试点", self.messages[-1])
        self.assertNotIn("周五可以开始试点", self.messages[-1])
        self.assertEqual(root, self.task_message("Atlas：查看原文 周五", root))
        self.assertIn("周五可以开始试点", self.messages[-1])

    def test_directory_and_scoped_reads_do_not_depend_on_intent_or_change_a_pending_choice(self):
        self.task_team(private_intent=True, multi_thread=True)
        workflow = self.service.primary.workflow
        self.task_message("/新建项目 Other", owner="second")
        with patch.object(workflow.intent_model, "classify_private", side_effect=TimeoutError) as classify:
            self.task_message("我有哪些项目")
            self.assertIn("还没有项目", self.messages[-1])
            self.assertIn("/新建项目 项目名", self.messages[-1])
            self.task_message("/新建项目 Atlas AI Flow")
            self.task_message("/新建项目 Atlas Mobile")
            invitation = self.task_message(URL)
            for text in ("我有哪些项目", "/我的项目", "当前有哪些项目？", "What projects do I have?"):
                start = len(self.targets)
                root = self.task_message(text)
                self.assertTrue(root)
                self.assertNotEqual(invitation, root)
                self.assertEqual(self.targets[start:], [None, root])
                self.assertIn("1. Atlas AI Flow", self.messages[-1])
                self.assertIn("2. Atlas Mobile", self.messages[-1])
                self.assertNotIn("Other", self.messages[-1])
                self.assertNotIn("项目材料", self.messages[-2])
            self.task_message("Atlas：最新进展？")
            self.assertIn("多个项目", self.messages[-1])
            for question in ("latest progress?", "最新进展和待办？", "有哪些待办？", "最新进展？"):
                root = self.task_message("Atlas AI Flow：" + question)
                self.assertNotEqual(invitation, root)
                self.assertIn("Atlas AI Flow｜", self.messages[-1])
                self.assertNotIn("暂时没能识别", self.messages[-1])
            classify.assert_not_called()
            with workflow.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM project_pending").fetchone()[0], 1)
                self.assertFalse(db.execute("SELECT 1 FROM project_materials").fetchone())
            self.assertEqual(invitation, self.task_message("1", invitation))
            self.assertIn("/确认代听", self.messages[-1])
            self.assertFalse(self.dispatched_names)

    def test_directory_classification_has_no_write_authority_and_pages_stay_in_one_task(self):
        self.task_team(private_intent=True)
        workflow = self.service.primary.workflow
        for i in range(36):
            self.task_message(f"/新建项目 Atlas {i:02}")
        result = dict(intent="directory", purpose="ask", topic="project", section="none", locale="en", term="")
        with patch.object(workflow.intent_model, "classify_private", return_value=result):
            root = self.task_message("Could you bring up my list of workstreams?")
            self.assertTrue(root)
            self.assertEqual(self.targets[-3:], [None, root, root])
            self.assertIn("My projects", self.messages[-3])
            self.assertIn("36. Atlas 35", self.messages[-1])
            self.assertFalse(self.dispatched_names)
        with workflow.store.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM project_materials").fetchone())

    def test_task_non_meeting_requests_have_one_card_and_stay_scoped(self):
        self.task_team(multi_thread=True)
        roots = set()
        for text in ("/新建项目 Atlas", "Atlas：备注：试点今天开始", "Atlas：最新进展？",
                     "Atlas：查看原文 试点", "Atlas：有哪些待办？", "/线程状态", "/项目简报 Atlas"):
            if text.startswith("/项目简报") and "/项目简报" not in self.service.primary.workflow.team_views:
                continue
            n = len(self.targets)
            root = self.task_message(text)
            self.assertTrue(root, text)
            self.assertNotIn(root, roots)
            roots.add(root)
            self.assertEqual(self.targets[n], None)
            self.assertEqual(set(self.targets[n+1:]), {root}, text)
        self.assertEqual(root, self.task_message("Atlas：最新进展？", root))
        self.assertIsNone(self.task_message("/help"))
        self.assertEqual(self.message_tags[-1], "interactive_message")
        self.assertIn("先从这里开始", self.messages[-1])

    def test_task_pdf_selection_and_read_receipt_keep_same_root(self):
        self.task_team(file_transport=lambda *args: (200, b"%PDF-bad"))
        self.task_message("/新建项目 Atlas")
        self.service.primary.receive_file("pdf-task", APP.employee_code, {
            "filename": "atlas.pdf", "content": "https://openapi.seatalk.io/messaging/v2/file/file123"})
        self.drain()
        root = self.targets[-1]
        self.assertTrue(root)
        self.assertIn("PDF 导入", self.messages[-2])
        n = len(self.targets)
        self.task_message("1", root)
        self.assertEqual(set(self.targets[n:]), {root})

    def test_scoped_thread_directory_is_local_and_keeps_pending_invitation(self):
        from mtgbuddy.skills.project_progress.threads import _link
        self.task_team(private_intent=True, multi_thread=True)
        workflow = self.service.primary.workflow
        self.task_message("/新建项目 Other")
        self.task_message("/新建项目 Atlas Demo")
        self.task_message("/Other：绑定 " + _link("unrelated"))
        link = _link("first_topic")
        self.task_message("/Atlas Demo：绑定 " + link)
        invitation = self.task_message(URL)
        with patch.object(workflow.intent_model, "classify_private", side_effect=AssertionError("read only")) as classify:
            for query in ("Atlas Demo：线程列表", "Atlas Demo：绑定了哪些线程？", "/线程列表 Atlas Demo",
                          "/Atlas Demo：线程列表"):
                root = self.task_message(query)
                self.assertNotIn(root, (None, invitation))
                self.assertIn(link, self.messages[-1])
                self.assertNotRegex(self.messages[-1], r"unrelated|\d+\. |线程纪要 \d+")
            self.task_message("Missing：线程列表")
            self.assertNotIn(link, self.messages[-1])
            classify.assert_not_called()
        with workflow.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM project_pending").fetchone()[0], 1)
        self.assertFalse(self.dispatched_names)
        self.task_message("/help")
        self.assertIn("线程列表", self.messages[-1])
        self.assertNotIn("线程纪要 2", self.messages[-1])

    def test_many_thread_links_are_delivered_once_in_same_task(self):
        from mtgbuddy.skills.project_progress.threads import _link
        self.task_team(multi_thread=True)
        self.task_message("/新建项目 Atlas")
        links = [_link(str(i) + "z"*115) for i in range(13)]
        for link in links:
            self.task_message("/Atlas：绑定 " + link)
        start = len(self.targets)
        root = self.task_message("Atlas：线程列表")
        self.assertGreater(len(self.targets)-start, 2)
        self.assertEqual(set(self.targets[start+1:]), {root})
        pages = self.messages[start+1:]
        self.assertTrue(all(len(page) <= 1400 for page in pages))
        for link in links:
            self.assertEqual("".join(pages).count(link), 1)

    def test_task_late_binding_callback_and_minutes_return_to_their_own_cards(self):
        from mtgbuddy.thread_replay import message, MENTION, REPLY
        self.task_team(multi_thread=True)
        self.task_message("/新建项目 Atlas")
        task = self.task_message("/Atlas：绑定 https://link.seatalk.io/message/open?message_id=sample123")
        other = self.task_message("Atlas：最新进展？")
        now = int(time.time())
        def callback(kind, mid, text, sent):
            event = {"group_id": "fixture", "message": message(
                mid, text, sent, thread="callback123", employee=APP.employee_code)}
            self.assertTrue(self.service.primary.receive_group_event(kind, sent, event)[2])
            self.drain()
        callback(MENTION, "mention1", "绑定", now)
        self.assertEqual(task, self.targets[-1])
        self.assertIn("/确认", self.messages[-1])
        self.task_message("/确认绑定 1", other)
        self.assertIn("原任务线程", self.messages[-1])
        self.assertEqual(task, self.task_message("/确认绑定 1", task))
        callback(REPLY, "reply1", "试点今天开始", now+3)
        n = len(self.targets)
        digest = self.task_message("Atlas：线程纪要")
        self.assertNotIn(digest, (None, task, other))
        self.assertEqual(set(self.targets[n+1:]), {digest})
        self.assertIn("｜线程纪要", self.messages[-1])

    def test_task_confirm_only_in_original_thread_by_owner_and_once(self):
        self.task_team()
        self.task_message("/改名 Luna")
        self.assertIn("Luna", self.messages[-1])
        other = self.task_message("/新建项目 Atlas")
        root = self.task_message("Atlas：" + URL)
        self.assertTrue(root)
        self.assertIn("会议代听｜Atlas", self.messages[-2])
        self.assertIn("/确认代听", self.messages[-1])
        self.assertNotIn("fixture", "".join(self.messages))
        for value, target, owner in [("确认代听", root, APP.employee_code),
                                     ("/确认代听", None, APP.employee_code),
                                     ("/确认代听", other, APP.employee_code),
                                     ("/确认代听", root, "second")]:
            self.task_message(value, target, owner=owner)
        self.task_message("/确认代听", root, sent=int(time.time()) - 240)
        self.assertEqual([], self.dispatched_names)
        self.service.primary.recall_poller.next_poll = 0
        self.assertEqual(root, self.task_message("/确认代听", root))
        self.assertIn("等候室", self.messages[-1])
        self.task_message("/确认代听", root)
        self.assertEqual(["Luna · Bot"], self.dispatched_names)
        self.task_message("/停止代听", other)
        self.assertNotIn("leave_call", self.recording_actions())
        self.task_message("停止代听", root)
        self.assertNotIn("leave_call", self.recording_actions())
        self.status = "host_ended"
        self.service.primary.recall_poller.next_poll = 0
        self.drain()
        self.assertTrue(any("｜会议纪要" in m and t == root for m, t in zip(self.messages, self.targets)))

    def test_task_project_selection_requires_an_extra_confirmation(self):
        self.task_team()
        root = self.task_message(URL)
        self.assertIn("/新建项目", self.messages[-1])
        self.assertEqual(root, self.task_message("/新建项目 Atlas", root))
        self.assertIn("/确认代听", self.messages[-1])
        self.task_message("/取消", root)
        self.task_message("/确认代听", root)
        self.assertEqual([], self.dispatched_names)

    def test_task_model_may_propose_but_cannot_dispatch_or_edit_commands(self):
        self.task_team(private_intent=True, multi_thread=True)
        self.task_message("/新建项目 Atlas")
        workflow = self.service.primary.workflow
        result = dict(intent="join", purpose="request", topic="meeting", section="none", locale="en", term="")
        with patch.object(workflow.intent_model, "classify_private", return_value=result) as model:
            self.task_message("Atlas：绑定 https://link.seatalk.io/message/open?message_id=fixturethread123")
            self.task_message("「新建项目 B」")
            self.task_message("/unknown")
            self.task_message("改名 Orbit")
            model.assert_not_called()
            root = self.task_message("Atlas: please join " + URL)
            model.assert_called_once()
            self.assertIn("/confirm", self.messages[-1])
            self.assertFalse(self.dispatched_names)
            self.task_message("/改名 Cloud")
            self.task_message("/confirm", root)
            self.assertFalse(self.dispatched_names)
        with workflow.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone()[0], 1)
            self.assertFalse(db.execute("SELECT 1 FROM project_thread_binding").fetchone())

    def test_task_retry_is_explicit_and_confined_to_its_original_meeting(self):
        self.task_team()
        other = self.task_message("/新建项目 Atlas")
        root = self.task_message("Atlas：" + URL)
        poller = self.service.primary.recall_poller
        poller.next_poll = 0
        self.task_message("/确认代听", root)
        self.wait_result(poller, int(time.time()))
        self.assertIn("/重试入会", self.messages[-1])
        self.assertEqual(root, self.targets[-1])
        self.task_message("/重试入会", other)
        self.task_message("重试入会", root)
        self.assertEqual(len(self.dispatched_names), 1)
        with patch.object(poller.recall, "create", return_value="f3315245-159a-48c1-8be0-94513979d0ba") as create:
            self.task_message("/重试入会", root)
            create.assert_called_once()
        self.assertEqual(root, self.targets[-1])

    def test_task_expired_and_missing_timestamp_cannot_join(self):
        self.task_team()
        self.task_message("/新建项目 Atlas")
        root = self.task_message("Atlas：" + URL)
        self.send("missing", "/确认代听", thread=root)
        self.drain()
        with patch("time.time", return_value=time.time()+121):
            self.task_message("/确认代听", root)
        self.assertFalse(self.dispatched_names)

    def test_task_binding_and_query_keep_user_input_separate(self):
        self.task_team(multi_thread=True)
        self.task_message("/新建项目 Atlas")
        link = "https://link.seatalk.io/message/open?message_id=fixturethread123"
        self.task_message("/Atlas：绑定 " + link)
        with self.service.workflow_store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM project_thread_binding").fetchone()[0], "pending")
        def interpret(evidence, topics, *, attempt=None):
            return [{"kind": "proposal", "topic": "操作反馈", "source": ref,
                     "quote": source["text"], "text": "记录操作反馈"} for ref, source in evidence.items()]

        with patch.object(self.service.primary.workflow.project_tracker.model, "interpret_project", interpret):
            self.task_message("Atlas：备注：记录「停止代听」的反馈")
        root = self.task_message("Atlas：查看原文 停止代听")
        self.assertTrue(root)
        self.assertIn("「停止代听」", self.messages[-1])
        self.assertNotIn("「/停止代听」", self.messages[-1])

    def test_task_settings_are_scoped_and_persistent(self):
        self.task_team()
        self.task_message("新建项目 Atlas")
        self.task_message("/我的项目")
        self.assertNotIn("Atlas", self.messages[-1])
        self.task_message("/改名 明月")
        self.task_message("/参会名", owner="second")
        self.assertNotIn("明月", self.messages[-1])
        self.task_message("/改名 False\nHost")
        self.task_team()
        self.task_message("/参会名")
        self.assertIn("明月", self.messages[-1])
        self.task_message("/恢复默认名")
        self.assertNotIn("明月", self.messages[-1])
        self.task_message("/help")
        self.assertIn("/改名", self.messages[-1])
        self.assertIn("/确认代听", self.messages[-1])
        self.assertIn("片段纪要", self.messages[-1])
        self.assertIn("/重试纪要", self.messages[-1])

    def test_task_missing_receipt_never_guesses_a_thread(self):
        self.task_team()
        self.task_message("/新建项目 Atlas")
        self.service.client.transport = self.seatalk
        self.send("no-root", "Atlas：" + URL)
        self.drain()
        self.assertIn("无法创建任务线程", self.messages[-1])
        self.send("guess", "/确认代听", thread="unknown-root", sent=int(time.time()))
        self.drain()
        self.assertEqual([], self.dispatched_names)

    def new_team(self, users, *, approval=None, file_transport=None, model=None, credit=None, **options):
        with self.service.store.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO seatalk_owner VALUES (?, ?)", (APP.app_id, APP.employee_code))
        self.allowed_recipients = {APP.employee_code, *users}
        self.recording_limit = credit.max_seconds if credit else 120
        self.shop_agent_recording = True
        pilot = TeamPilot(
            self.root / "inbox.sqlite3", self.root / "team", APP, "/fixture/codex", private_users=users,
            client=SeaTalkClient(APP, self.seatalk, file_transport=file_transport), model=model, pdf_uploads=(),
            recall=(RecallClient("recall-fixture", self.recall, recording_limit_seconds=None if credit else 120)
                    if approval or credit else None),
            recall_approval=approval, team_credit=credit, **options,
        )
        if credit:
            for member in pilot.pilots.values():
                self.stub_resident_model(member)
        if approval:
            self.stub_resident_model(pilot.pilots[approval.employee_code or APP.employee_code])
        return pilot

    @patch("mtgbuddy.recall.HTTPSConnection")
    def test_signed_member_review_survives_room_and_intent_outages(self, connection):
        employee = "employee-two"
        credit = TeamCredit(self.root / "team", initial_cents=471)
        self.service = self.new_team((employee,), credit=credit)
        member = self.service.pilots[employee]
        member.workflow.intent_model = member.workflow.project_tracker.model
        connection.return_value.request.side_effect = TimeoutError()
        self.expected_zoom_url = "https://zoom.us/j/12345678901"
        self.status = "waiting_room"
        number = "会议号：123 4567 8901"
        invite = f"代听会议：\nZoom 链接：{ROOM}\n{number}"
        with patch.object(member.workflow.intent_model, "classify_private", side_effect=TimeoutError) as classify:
            for i, (text, expected) in enumerate(((ROOM, "会议号"), (number, "归哪个项目"),
                                                  (invite, "仅按"), ("Demo Launch项目", "新建项目 Demo Launch项目"))):
                self.send(f"intake-{i}", text, owner=employee)
                self.drain()
                self.assertIn(expected, self.messages[-1])
                self.assertFalse(self.calls)
            self.send("wrong-owner", "1")
            self.drain()
            self.assertFalse(self.calls)
            for _ in range(2):
                self.send("confirm-create", "新建项目 Demo Launch项目", owner=employee)
                self.drain()
            self.assertEqual([p for _, method, p in self.calls if method == "POST"], ["/api/v1/bot/"])
            self.assertEqual(self.recipients[-1], employee)
            self.assertEqual(credit.quote(self.expected_zoom_url)[1], "room_in_use")
            classify.assert_not_called()

    @patch("mtgbuddy.recall.HTTPSConnection")
    def test_shared_credit_private_invite_selection_restart_and_archive(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 302
        response.getheader.return_value = URL
        credit = TeamCredit(self.root / "team", initial_cents=471)
        employee = "employee-two"
        self.service = self.new_team((employee,), credit=credit)
        self.assertFalse(self.send("outsider-invite", URL, owner="outsider")[2])
        self.send("member-help", "/help", owner=employee)
        self.drain()
        self.assertIn("团队共享额度", self.messages[-1])
        for part in ("进入时", "3 分钟", "10 分钟", "重试入会"):
            self.assertIn(part, self.messages[-1])
        self.assertNotIn("登记", self.messages[-1])
        for who in (APP.employee_code, employee):
            self.send("create-" + who, "新建项目 Atlas", owner=who)
        self.drain()
        self.send("first-personal", ROOM, owner=employee)
        self.drain()
        self.assertIn("选定项目", self.messages[-1])
        self.send("duplicate-link", URL, owner=employee)
        self.drain()
        self.assertIn("已在等待", self.messages[-1])
        self.assertFalse(self.calls)
        self.status = "waiting_room"
        self.send("select", "1", owner=employee)
        self.drain()
        self.assertEqual(connection.call_count, 1)
        self.assertEqual(credit.quote(URL)[1], "room_in_use")
        self.send("same-room", "Atlas：https://example.zoom.us/j/12345678901")
        self.drain()
        self.assertIn("不会重复加入", self.messages[-1])
        self.assertNotIn(employee, self.messages[-1])
        with self.assertRaisesRegex(ValueError, "尚未结清"):
            self.new_team((), credit=credit)
        self.service = self.new_team((employee,), credit=TeamCredit(self.root / "team"))
        self.status = "host_ended"
        self.drain()
        member = self.service.pilots[employee]
        member.recall_poller.next_poll = 0
        self.drain()
        self.assertEqual(credit.quote(URL), (DEFAULT_RECORDING_SECONDS, None))
        self.send("member-quote", "Atlas：查看原文 试点今天开始", owner=employee)
        self.drain()
        self.assertIn("录制 00:00", self.messages[-1])
        self.assertEqual(self.recipients[-1], employee)
        self.assertEqual([who for who, text in zip(self.recipients, self.messages) if "｜会议纪要" in text], [employee])
        self.assertFalse(any("pwd=" in text for text in self.messages))
        self.assertEqual([p for _, method, p in self.calls if method == "POST"], ["/api/v1/bot/"])
        with credit._connect() as db:
            self.assertEqual(tuple(db.execute("SELECT spent,reason FROM dispatch").fetchone()),
                             (120 * 50 + 90 * 15, "metered"))

    def test_new_email_member_can_dispatch_but_not_repeat_after_network_failure(self):
        credit = TeamCredit(self.root / "team", initial_cents=471)
        employee = "member-two"
        email = "member@example.test"
        self.service = self.new_team((email,), credit=credit)
        self.allowed_recipients.add(employee)
        def deliver(key, text, address=email):
            raw = encode({"app_id": APP.app_id, "event_type": "message_from_bot_subscriber", "event_id": key,
                          "event": {"employee_code": employee, "email": address,
                                    "message": {"tag": "text", "text": {"content": text}}}}).encode()
            return self.service.receive(raw, APP.callback_signature(raw))
        self.assertFalse(deliver("deny", URL, "intruder@example.test")[2])
        self.assertTrue(deliver("start", "新建项目 Atlas")[2])
        self.drain()
        self.create_failed = True
        self.assertTrue(deliver("invite", f"Atlas：{URL}")[2])
        self.drain()
        self.assertFalse(deliver("invite", f"Atlas：{URL}")[2])
        self.service = self.new_team((email,), credit=TeamCredit(self.root / "team"))
        self.allowed_recipients.add(employee)
        deliver("repeat", URL)
        self.drain()
        self.assertEqual(credit.quote(URL)[1], "room_in_use")
        self.assertEqual([p for _, method, p in self.calls if method == "POST"], ["/api/v1/bot/"])
        self.assertEqual(self.dispatched_names, ["member's Aparecium Bot"])

    def test_dispatch_name_uses_authenticated_email_per_private_chat_even_after_restart(self):
        credit = TeamCredit(self.root / "team", initial_cents=471)
        self.service = self.new_team(("alex.lee@example.test",), credit=credit)
        self.allowed_recipients.add("employee-two")
        def send_identity(who, email, event):
            raw = encode({"app_id":APP.app_id, "event_type":"message_from_bot_subscriber", "event_id":event,
                          "event":{"employee_code":who,"email":email,
                                   "message":{"tag":"text","text":{"content":"新建项目 Atlas"}}}}).encode()
            return self.service.receive(raw, APP.callback_signature(raw))[2]
        self.assertTrue(send_identity(APP.employee_code, "owner.demo@example.test", "a"))
        self.assertTrue(send_identity("employee-two", "alex.lee@example.test", "b"))
        self.assertFalse(send_identity("employee-two", "other@example.test", "spoof"))
        self.drain()
        self.service = self.new_team(("alex.lee@example.test",), credit=TeamCredit(self.root / "team"))
        self.allowed_recipients.add("employee-two")
        self.status = "waiting_room"
        self.send("owner-zoom", "Atlas：" + URL)
        self.drain()
        second_url = URL.replace("12345678901", "9876543210")
        self.recording_limit, _ = credit.quote(second_url)
        self.expected_zoom_url = second_url
        self.service.receive_authenticated_event({"app_id":APP.app_id,"event_type":"message_from_bot_subscriber",
            "event_id":"member-zoom","event":{"employee_code":"employee-two","email":"alex.lee@example.test",
            "message":{"tag":"text","text":{"content":"Atlas："+second_url}}}})
        self.drain()
        self.assertEqual(self.dispatched_names, ["owner.demo's Aparecium Bot", "alex.lee's Aparecium Bot"])

    def test_shared_credit_refusal_stops_everyone_and_never_queues_unpaid_invites(self):
        credit = TeamCredit(self.root / "team", initial_cents=471)
        self.service = self.new_team(("second",), credit=credit)
        self.send("a", "新建项目 Atlas")
        self.drain()
        for index, link in enumerate((URL + "&zak=hidden", URL.replace("https:", "http:"), URL + " " + ROOM)):
            self.send(f"bad-{index}", "Atlas：" + link)
            self.drain()
        self.assertFalse(self.calls)
        with patch.object(self.service.team_recall, "create", side_effect=RecallError("http_402")) as create:
            self.send("dispatch", f"Atlas：{URL}")
            self.drain()
            create.assert_called_once()
            self.assertIn("团队代听额度不足", self.messages[-1])
        self.service = self.new_team(("second",), credit=TeamCredit(self.root / "team"))
        self.send("again", URL, owner="second")
        self.drain()
        self.assertIn("团队代听额度不足", self.messages[-1])
        with self.service.pilots["second"].workflow_store.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM project_pending").fetchone())
        self.assertFalse(self.calls)

    def test_prepaid_holds_never_double_spend_or_reset_on_restart(self):
        credit = TeamCredit(self.root, initial_cents=471)
        second = URL.replace("12345678901", "22222222222")
        third = URL.replace("12345678901", "33333333333")
        seconds, reason = credit.quote(URL, reserve_id="a")
        self.assertIsNone(reason)
        self.assertEqual(seconds, DEFAULT_RECORDING_SECONDS)
        credit = TeamCredit(self.root)
        later, reason = credit.quote(second, reserve_id="b")
        self.assertIsNone(reason)
        self.assertGreater(later, 0)
        self.assertLess(later, seconds)
        self.assertLessEqual((seconds + later) * 65 + 2 * OVERHEAD * 50, 471 * 3600)
        self.assertEqual(credit.quote(third)[1], "credit_reserved")
        credit.settle("a", {})
        self.assertEqual(credit.quote(third)[1], "credit_reserved")
        credit.reject("b", "http_400")
        self.assertEqual(credit.quote(third), (later, None))
        credit.settle("a", {"bot_active_seconds": 60, "transcription_seconds_estimate": 55})
        self.assertEqual(credit.quote(third), (seconds, None))
        with self.assertRaises(FileExistsError):
            TeamCredit(self.root, initial_cents=471)

    def start_wait(self, cents=471):
        credit = TeamCredit(self.root / "team", initial_cents=cents)
        self.service = self.new_team(("second",), credit=credit)
        self.status = "waiting_room"
        self.send("project", "新建项目 Atlas")
        self.drain()
        poller = self.service.primary.recall_poller
        poller.next_poll = 0
        self.recording_limit = credit.quote(URL)[0]
        self.send("invite", "Atlas：" + URL)
        self.drain()
        self.assertEqual(self.leave_config["waiting_room_timeout"], 600)
        self.assertEqual(self.leave_config["noone_joined_timeout"], 60)
        self.assertIn("已进入 Zoom 等候室", self.messages[-1])
        return poller

    def wait_result(self, poller, now, *, done=True, extra=(), reason="timeout_exceeded_waiting_room"):
        def stamp(offset):
            return datetime.fromtimestamp(now + offset, timezone.utc).isoformat()

        changes = [{"code": "joining_call", "created_at": stamp(-606)},
                   {"code": "in_waiting_room", "created_at": stamp(-601)}, *extra,
                   {"code": "call_ended", "sub_code": reason, "created_at": stamp(-1)}]
        if done:
            changes.append({"code": "done", "created_at": stamp(0)})
        poller.next_poll = 0
        with patch.object(poller.recall, "retrieve", return_value={
                "id": BOT_ID, "status_changes": changes, "recordings": []}):
            self.drain()

    def exit_snapshot(self, poller, *, reason="bot_received_leave_call", processing=False):
        self.status = "host_processing" if processing else "host_ended"
        data = poller.recall.retrieve(BOT_ID)
        for change in data["status_changes"]:
            if change["code"] == "call_ended":
                change["sub_code"] = reason
                change["created_at"] = datetime.now(timezone.utc).isoformat()
        return data

    def poll_snapshot(self, poller, data):
        poller.next_poll = 0
        with patch.object(poller.recall, "retrieve", return_value=data):
            self.drain()

    def test_early_exit_restarts_and_delivers_one_partial_to_origin(self):
        p = self.start_wait()
        data = self.exit_snapshot(p, processing=True)
        self.poll_snapshot(p, dict(data, status_changes=[{"code": "in_call_recording"}]))
        self.send("other", "停止代听", owner="second")
        self.drain()
        self.assertEqual(self.recording_actions(), [])
        self.send("stop", "停止代听")
        self.send("duplicate", "停止代听")
        self.drain()
        self.assertEqual(self.recording_actions(), ["leave_call"])
        self.poll_snapshot(p, data)
        self.assertFalse(self.model_calls)
        self.send("check", "会议状态")
        self.drain()
        self.assertIn("已提前退出", self.messages[-1])
        self.service = self.new_team(("second",), credit=TeamCredit(self.root / "team"))
        p = self.service.primary.recall_poller
        final = self.exit_snapshot(p)
        self.poll_snapshot(p, final)
        self.poll_snapshot(p, final)
        self.assertEqual(self.recording_actions(), ["leave_call"])
        cards = [(who, msg) for who, msg in zip(self.recipients, self.messages) if "｜会议纪要" in msg]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0][0], APP.employee_code)
        self.assertIn("代听截止", cards[0][1])
        self.assertIn("未覆盖后续讨论", cards[0][1])
        self.assertNotIn("结束时间", cards[0][1])
        self.assertEqual(self.model_calls, ["items", "issues"])
        with p.workflow_store.connect() as db:
            row = db.execute("SELECT end_reason,limited_recording,closed,usage_complete FROM meetings m "
                             "JOIN meeting_dispatch_approvals a ON a.meeting_id=m.id").fetchone()
            self.assertEqual(tuple(row), ("user_left", 1, 1, 1))
            checked = json.loads(db.execute("SELECT statements FROM project_sources").fetchone()[0])
            self.assertEqual([item["kind"] for item in checked], ["proposal"])
        self.send("quote", "Atlas：查看原文 试点今天开始")
        self.drain()
        self.assertIn("试点今天开始", self.messages[-1])
        self.send("read", "查看纪要")
        self.drain()
        self.assertIn("代听截止", self.messages[-1])

    def test_early_exit_before_admission_no_retry_or_notes(self):
        p = self.start_wait()
        self.send("stop", "停止代听")
        self.drain()
        self.poll_snapshot(p, {"status_changes": [{"code": "in_waiting_room"},
                           {"code": "call_ended", "sub_code": "bot_received_leave_call"}]})
        self.assertIn("没有开始录制", self.messages[-1])
        self.assertNotIn("重试入会", self.messages[-1])
        self.assertFalse(self.model_calls)

    def test_exit_without_private_request_cannot_access_transcript(self):
        p = self.start_wait()
        self.poll_snapshot(p, self.exit_snapshot(p))
        self.assertFalse(self.model_calls)
        self.assertFalse(any("transcript?" in path for _, _, path in self.calls))
        with p.workflow_store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0], 0)

    def test_host_end_wins_exit_race_and_keeps_full_notes(self):
        p = self.start_wait()
        self.send("stop", "停止代听")
        self.drain()
        self.poll_snapshot(p, self.exit_snapshot(p, reason="call_ended_by_host"))
        self.assertIn("结束时间", self.messages[-1])
        self.assertNotIn("代听截止", self.messages[-1])
        self.assertEqual(sum("｜会议纪要" in msg for msg in self.messages), 1)

    def test_exit_cannot_override_permission_denial(self):
        p = self.start_wait()
        self.send("stop", "停止代听")
        self.drain()
        data = self.exit_snapshot(p)
        data["status_changes"].insert(1, {"code": "recording_permission_denied"})
        self.poll_snapshot(p, data)
        self.assertFalse(self.model_calls)
        self.assertIn("未允许录制", self.messages[-1])

    def test_exit_uncertain_response_needs_provider_confirmation(self):
        p = self.start_wait()
        with patch.object(p.recall, "leave", side_effect=RecallError("transport_error", transient=True)) as leave:
            self.send("stop", "停止代听")
            self.drain()
            self.assertIn("暂未确认退出", self.messages[-1])
            self.send("stop-again", "停止代听")
            self.drain()
            leave.assert_called_once()
            self.assertFalse(self.model_calls)
        self.poll_snapshot(p, self.exit_snapshot(p, reason="bot_left_call"))
        self.assertIn("代听截止", self.messages[-1])

    def test_exit_mismatched_recording_no_partial(self):
        p = self.start_wait()
        self.send("stop", "停止代听")
        self.drain()
        snapshot = self.exit_snapshot(p)
        snapshot["recordings"][0]["media_shortcuts"]["transcript"]["recording_id"] = BOT_ID
        self.poll_snapshot(p, snapshot)
        self.assertFalse(self.model_calls)
        self.assertIn("未能取得", self.messages[-1])

    def test_exit_rejected_does_not_authorize_a_separate_departure(self):
        p = self.start_wait()
        with patch.object(p.recall, "leave", side_effect=RecallError("http_403")):
            self.send("stop", "停止代听")
            self.drain()
        self.assertIn("暂未确认退出", self.messages[-1])
        self.poll_snapshot(p, self.exit_snapshot(p))
        self.assertFalse(self.model_calls)
        self.assertIn("未能确认退会原因", self.messages[-1])

    def test_early_exit_empty_transcript_only_reports_reason(self):
        p = self.start_wait()
        self.send("stop", "停止代听")
        self.drain()
        final = self.exit_snapshot(p)
        self.status = "empty_transcript"
        self.poll_snapshot(p, final)
        self.assertIn("没有返回有效发言", self.messages[-1])
        self.assertFalse(self.model_calls)
        with p.workflow_store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM project_sources").fetchone()[0], 0)

    def test_reissue_early_exit_notes_keeps_partial_scope(self):
        p = self.start_wait()
        self.send("stop", "停止代听")
        self.drain()
        with patch.object(p.workflow.notes, "generate", return_value={"invalid": True}):
            self.poll_snapshot(p, self.exit_snapshot(p))
        self.assertIn("未覆盖后续讨论", self.messages[-1])
        self.assertIn("重试纪要", self.messages[-1])
        self.send("retry", "重试纪要")
        self.drain()
        self.assertIn("代听截止", self.messages[-1])
        self.assertEqual(len(self.dispatched_names), 1)
        self.assertEqual(self.recording_actions(), ["leave_call"])

    def test_wait_reminders_follow_clock_once_across_restart(self):
        now = int(time.time())
        with patch("time.time", return_value=now):
            self.start_wait()
        for delta in (1, 179, 180, 181, 599, 600):
            with patch("time.time", return_value=now + delta):
                self.service = self.new_team(("second",), credit=TeamCredit(self.root / "team"))
                self.drain()
            self.assertEqual(sum("已进入 Zoom 等候室" in m for m in self.messages), 1)
            self.assertEqual(sum("等待 3 分钟" in m for m in self.messages), int(delta >= 180))
        self.assertFalse(any("重试入会" in m for m in self.messages))
        self.assertEqual(len(self.dispatched_names), 1)
        self.assertTrue(all(who == APP.employee_code for who in self.recipients))

    def test_restart_drops_queued_reminder_if_admitted(self):
        poller = self.start_wait()
        with patch("time.time", return_value=time.time() + 190):
            poller.next_poll = 0
            self.assertTrue(poller.step())
            self.service = self.new_team(("second",), credit=TeamCredit(self.root / "team"))
            self.status = "awaiting_permission"
            self.drain()
            self.status = "waiting_room"  # stale snapshot after admission
            self.service.primary.recall_poller.next_poll = 0
            self.drain()
        self.assertFalse(any("等待 3 分钟" in msg for msg in self.messages))

    def test_wait_timeout_explicit_retry_private_project_and_idempotency(self):
        poller = self.start_wait()
        now = int(time.time())
        self.wait_result(poller, now)
        self.assertIn("重试入会", self.messages[-1])
        self.assertEqual(len(self.dispatched_names), 1)
        with self.service.team_credit._connect() as db:
            self.assertEqual(db.execute("SELECT spent FROM dispatch").fetchone()[0], 606 * 50)
        self.service = self.new_team(("second",), credit=TeamCredit(self.root / "team"))
        self.drain()
        sent = int(time.time()) + 1
        self.send("cross", "重试入会", owner="second", sent=sent)
        self.send("old", "重试入会", sent=now - 5)
        self.send("missing", "重试入会")
        self.send("future", "重试入会", sent=sent + 60)
        self.assertFalse(self.send("unsigned", "重试入会", sent=sent, signed=False)[2])
        self.drain()
        self.assertEqual(len(self.dispatched_names), 1)
        poller = self.service.primary.recall_poller
        with patch.object(poller.recall, "create", return_value="f3315245-159a-48c1-8be0-94513979d0ba") as create:
            self.assertTrue(self.send("retry", "重试入会", sent=sent)[2])
            self.assertFalse(self.send("retry", "重试入会", sent=sent)[2])
            self.send("again", "retry join", sent=sent)
            self.drain()
            create.assert_called_once()
            self.assertEqual(create.call_args.args[0], URL)
        with poller.workflow_store.connect() as db:
            rows = db.execute("SELECT project_id,zoom_url,sender FROM meetings ORDER BY id").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(rows[0]["project_id"])
            self.assertEqual(tuple(rows[0]), tuple(rows[1]))
        self.assertFalse(any("pwd=" in msg for msg in self.messages))

    def test_retry_checks_settlement_and_remaining_credit(self):
        poller = self.start_wait(cents=13)
        now = int(time.time())
        self.wait_result(poller, now, done=False)
        self.send("early", "重试入会", sent=now + 1)
        self.drain()
        self.assertIn("结算", self.messages[-1])
        self.wait_result(poller, now)
        self.send("poor", "重试入会", sent=now + 1)
        self.drain()
        self.assertIn("额度不足", self.messages[-1])
        self.assertEqual(len(self.dispatched_names), 1)

    def test_retry_expires_even_after_accept_before_dispatch(self):
        poller = self.start_wait()
        now = int(time.time())
        self.wait_result(poller, now)
        self.send("retry", "重试入会", sent=now + 1)
        self.assertTrue(self.service.primary._relay())
        self.assertTrue(poller.workflow.step())
        with patch("time.time", return_value=now + 600):
            self.drain()
        self.assertEqual(len(self.dispatched_names), 1)
        self.assertIn("重试已失效", self.messages[-1])

    def test_no_retry_from_conflicting_history(self):
        poller = self.start_wait()
        self.wait_result(poller, int(time.time()), extra=[{"code": "in_call_not_recording"}])
        self.assertNotIn("重试入会", self.messages[-1])
        self.send("retry", "重试入会", sent=int(time.time()))
        self.drain()
        self.assertEqual(len(self.dispatched_names), 1)

    def test_wait_stop_cancels_queued_notice_and_late_timeout(self):
        poller = self.start_wait()
        with patch("time.time", return_value=time.time() + 190):
            poller.next_poll = 0
            self.assertTrue(poller.step())
            self.send("stop", "停止代听")
            self.drain()
            self.wait_result(poller, int(time.time()))
        self.assertFalse(any("等待 3 分钟" in msg or "重试入会" in msg for msg in self.messages))
        self.assertIn("leave_call", self.recording_actions())
        self.send("retry", "重试入会", sent=int(time.time()))
        self.drain()
        self.assertEqual(len(self.dispatched_names), 1)

    def test_pending_new_invite_blocks_retry_without_consuming_choice(self):
        poller = self.start_wait()
        now = int(time.time())
        self.wait_result(poller, now, reason="call_ended_by_platform_waiting_room_timeout")
        self.assertIn("重试入会", self.messages[-1])
        self.send("other", URL.replace("12345678901", "9876543210"))
        self.drain()
        self.send("retry", "重试入会", sent=now + 1)
        self.drain()
        self.assertIn("待选项目", self.messages[-1])
        with poller.workflow_store.connect() as db:
            self.assertIsNotNone(db.execute("SELECT offered_at FROM private_invites").fetchone()[0])
        self.assertEqual(len(self.dispatched_names), 1)

    def test_delayed_first_poll_uses_provider_entry_and_skips_arrival(self):
        credit = TeamCredit(self.root / "team", initial_cents=471)
        self.service = self.new_team((), credit=credit)
        self.send("project", "新建项目 Atlas")
        self.drain()
        poller = self.service.primary.recall_poller
        poller.next_poll = 0
        entered = datetime.now(timezone.utc) - timedelta(seconds=185)
        snapshot = {"id": BOT_ID, "status_changes": [
            {"code": "joining_call"}, {"code": "in_waiting_room", "created_at": entered.isoformat()}]}
        with patch.object(poller.recall, "retrieve", return_value=snapshot):
            self.send("join", "Atlas：" + URL)
            self.drain()
        self.assertIn("等待 3 分钟", self.messages[-1])
        self.assertNotIn("已进入 Zoom 等候室", "".join(self.messages))
        self.wait_result(poller, int(time.time()) - 601)
        self.assertIn("超时", self.messages[-1])
        self.assertNotIn("重试入会", self.messages[-1])
        self.send("retry", "重试入会", sent=int(time.time()))
        self.drain()
        self.assertEqual(len(self.dispatched_names), 1)

    def test_retry_refuses_changed_target_and_unverified_offer(self):
        poller = self.start_wait()
        now = int(time.time())
        self.wait_result(poller, now)
        with poller.workflow_store.connect(write=True) as db:
            db.execute("UPDATE meeting_waiting SET offered_at=NULL")
        self.send("no-receipt", "重试入会", sent=now + 1)
        self.drain()
        self.assertIn("没有可直接重试", self.messages[-1])
        with poller.workflow_store.connect(write=True) as db:
            db.execute("UPDATE meeting_waiting SET offered_at=?", (now,))
            db.execute("UPDATE meetings SET zoom_url=?", (URL.replace("fixture", "changed"),))
        self.send("changed", "重试入会", sent=now + 1)
        self.drain()
        self.assertIn("没有可直接重试", self.messages[-1])
        self.assertEqual(len(self.dispatched_names), 1)

    def test_team_plain_number_first_project_and_last_prepaid_minutes(self):
        # Thirteen cents cover the overhead and just over two minutes of recording.
        credit = TeamCredit(self.root / "team", initial_cents=13)
        self.service = self.new_team(("second",), credit=credit)
        numeric = "https://example.zoom.us/j/1234567890"
        self.send("invite-first", numeric, owner="second")
        self.drain()
        self.assertIn("新建项目", self.messages[-1])
        self.assertFalse(self.calls)
        self.status = "waiting_room"
        self.recording_limit = (13 * 3600 - OVERHEAD * 50) // 65
        self.expected_zoom_url = numeric
        self.send("choose-new", "新建项目 2030 Atlas 演练", owner="second")
        self.drain()
        self.assertTrue(any("最多可录制 2 分钟" in msg for msg in self.messages))
        self.assertEqual([p for _, method, p in self.calls if method == "POST"], ["/api/v1/bot/"])
        self.send("parallel-no-room", URL)
        self.drain()
        self.assertIn("预留", self.messages[-1])
        self.service = self.new_team(("second",), credit=TeamCredit(self.root / "team"))
        self.status = "host_ended"
        self.drain()
        member = self.service.pilots["second"]
        member.recall_poller.next_poll = 0
        self.drain()
        self.send("next", numeric, owner="second")
        self.drain()
        self.assertIn("额度不足", self.messages[-1])
        self.send("retained-notes", "查看纪要", owner="second")
        self.drain()
        self.assertIn("｜会议纪要", self.messages[-1])
        self.assertEqual(self.recipients[-1], "second")
        self.assertEqual([p for _, method, p in self.calls if method == "POST"], ["/api/v1/bot/"])

    def test_team_private_chats_isolate_projects_pdf_quotes_and_pending_work(self):
        employee = "employee-two"
        fetched = []

        def get_file(path, token, limit):
            self.assertEqual(token, "fixture")
            fetched.append(path)
            return 200, fixture_pdf("member document evidence") if find_spec("pypdf") else b"%PDF-example"

        with self.service.store.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO seatalk_owner VALUES (?, ?)", (APP.app_id, APP.employee_code))
        self.service = ProjectPilot(self.root / "inbox.sqlite3", self.root / "team", APP, "/fixture/codex",
                                    client=SeaTalkClient(APP, self.seatalk), model=FixtureProjectModel())
        self.send("existing-owner-project", "新建项目 Atlas")
        self.drain()
        with self.service.workflow_store.connect() as db:
            prior_owner_project = db.execute("SELECT id FROM projects WHERE name='Atlas'").fetchone()["id"]
        self.service = self.new_team((employee,), file_transport=get_file, model=FixtureProjectModel())

        def send_file(event_id, user):
            envelope = {"app_id": APP.app_id, "event_type": "message_from_bot_subscriber", "event_id": event_id,
                        "event": {"employee_code": user, "message": {"tag": "file", "file": {
                            "filename": "approved.pdf",
                            "content": f"https://openapi.seatalk.io/messaging/v2/file/{event_id}",
                        }}}}
            raw = encode(envelope).encode()
            return self.service.receive(raw, APP.callback_signature(raw))

        for who in (APP.employee_code, employee):
            welcome = {"app_id": APP.app_id, "event_type": "user_enter_chatroom_with_bot", "event_id": "first-enter",
                       "event": {"employee_code": who}}
            self.assertTrue(self.service.receive_authenticated_event(welcome)[2])
            self.assertFalse(self.service.receive_authenticated_event(welcome)[2])
            self.assertTrue(self.send("create-project", "新建项目 Atlas", owner=who)[2])
            self.assertTrue(self.send("guide", "/help", owner=who)[2])
        self.assertFalse(self.send("unknown", "/help", owner="outsider")[2])
        self.assertEqual(self.send("forged", "新建项目 Vault", owner=employee, signed=False)[0], 401)
        self.assertFalse(send_file("foreign-file", "outsider")[2])
        self.drain()
        self.assertEqual(set(self.recipients), {APP.employee_code, employee})
        for who in (APP.employee_code, employee):
            delivered = [text for recipient, text in zip(self.recipients, self.messages) if recipient == who]
            self.assertEqual(sum("你好，我是 Aparecium" in text for text in delivered), 1)
            self.assertTrue(any("会议代听与纪要" in text for text in delivered))

        self.send("owner-note", "Atlas：我担心周五晚的值班覆盖不够")
        parser = nullcontext() if find_spec("pypdf") else patch(
            "mtgbuddy.skills.project_progress.materials._pdf_pages", return_value=[None, "member document evidence"])
        with parser:
            self.assertTrue(send_file("member-file", employee)[2])
            self.assertFalse(send_file("member-file", employee)[2])
            self.drain()
            self.assertFalse(fetched)
            self.send("pick-project", "Atlas", owner=employee)
            self.drain()
        self.assertEqual(fetched, ["/messaging/v2/file/member-file"])
        for who, query, expected in (
            (employee, "document evidence", "第 2 页"),
            (APP.employee_code, "document evidence", "未找到"),
            (employee, "值班覆盖", "未找到"),
            (APP.employee_code, "值班覆盖", "我担心周五晚的值班覆盖不够"),
        ):
            self.send(f"lookup-{who}-{query}", f"Atlas：查看原文 {query}", owner=who)
            self.drain()
            self.assertEqual(self.recipients[-1], who)
            self.assertIn(expected, self.messages[-1])
        first = self.service.primary.workflow_store
        second = self.service.pilots[employee].workflow_store
        self.assertNotEqual(first.path, second.path)
        with first.connect() as one, second.connect() as two:
            query = "SELECT id,owner FROM projects WHERE name='Atlas'"
            owner_project, member_project = one.execute(query).fetchone(), two.execute(query).fetchone()
            self.assertEqual(owner_project["id"], prior_owner_project)
            self.assertNotEqual(owner_project["id"], member_project["id"])
            self.assertEqual(member_project["owner"], employee)

        self.send("pending-help", "/help", owner=employee)
        self.service = self.new_team((), model=FixtureProjectModel())
        before = len(self.messages)
        self.assertFalse(self.send("removed", "/help", owner=employee)[2])
        self.drain()
        self.assertEqual(len(self.messages), before)
        self.send("owner-still-active", "Atlas：查看原文 值班覆盖")
        self.drain()
        self.assertIn("我担心周五晚的值班覆盖不够", self.messages[-1])
        self.assertFalse(self.calls)

    def test_member_repeating_personal_zoom_and_quoted_create_never_archives_a_command(self):
        employee = "employee-two"
        email = "member@example.test"
        self.service = self.new_team((email,), model=FixtureProjectModel())
        self.allowed_recipients.add(employee)

        def chat(text):
            before = len(self.messages)
            raw = encode({
                "event_id": f"member-{before}", "app_id": APP.app_id, "event_type": "message_from_bot_subscriber",
                "event": {"employee_code": employee, "email": email,
                          "message": {"tag": "text", "text": {"content": text}}},
            }).encode()
            self.assertTrue(self.service.receive(raw, APP.callback_signature(raw))[2])
            self.drain()
            self.assertEqual(self.recipients[before:], [employee])
            self.assertNotIn("归哪个项目", self.messages[-1])
            return self.messages[-1]

        self.assertIn("尚未登记代听授权", chat(ROOM))
        self.assertIn("已创建", chat("「新建项目 2030 Atlas 演练」"))
        self.assertIn("已存在", chat("新建项目 2030 Atlas 演练"))
        self.assertIn("个人会议室", chat(ROOM))
        self.assertIn("没有待选项目", chat("1"))
        self.assertIn("个人会议室", chat(ROOM))
        self.assertIn("尚未登记代听授权", chat(URL))
        self.assertIn("尚未登记代听授权", chat(f"2030 Atlas 演练：{URL}"))
        with self.service.pilots[employee].workflow_store.connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT name FROM projects")], ["2030 Atlas 演练"])
            for table in ("project_pending", "project_materials", "project_sources", "meetings"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertFalse(self.calls)

    @patch("mtgbuddy.recall.HTTPSConnection")
    def test_personal_room_accepts_only_a_direct_zoom_redirect_and_preserves_password(self, connection):
        http = connection.return_value
        response = http.getresponse.return_value
        response.status = 302
        response.getheader.return_value = "/j/12345678901?_x_zm_rtaid=t&_x_zm_rhtaid=u"
        profile = self.root / "room.json"
        until = datetime.now(timezone.utc) + timedelta(minutes=10)
        profile.write_text(encode({"approval_id": "room", "zoom_url": ROOM + "?pwd=fixture",
                                   "dispatch_before": until.isoformat(), "api_key": "fixture"}))
        profile.chmod(0o600)
        approval, _ = load_recall_profile(profile)
        self.assertEqual(approval.url, "https://example.zoom.us/j/12345678901?pwd=fixture")
        http.request.assert_called_once_with("GET", "/my/meeting.example", headers={"Accept": "text/html"})
        self.assertEqual(resolve_zoom_invitation(URL), URL)
        for invalid in ("http://zoom.us/my/meeting", "https://zoom.us.invalid/my/meeting",
                        "https://elsewhere.test@zoom.us/my/meeting", "https://zoom.us:8443/my/meeting",
                        ROOM + "/extra", ROOM + "?zak=other", ROOM + "#x", ROOM + "\n"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                resolve_zoom_invitation(invalid)
        self.assertEqual(connection.call_count, 1)
        for location in ("/signin", "/my/another.alias", "http://zoom.us/j/12345678901",
                         "https://zoom.us.invalid/j/12345678901", "//example.test/j/12345678901",
                         "/j/12345678901?zak=token", "/j/12345678901?pwd=different"):
            with self.subTest(location=location), self.assertRaises(ValueError):
                response.getheader.return_value = location
                resolve_zoom_invitation(ROOM + "?pwd=fixture")
        response.status = 200
        with self.assertRaisesRegex(ValueError, "未返回会议号"):
            resolve_zoom_invitation(ROOM)
        response.status = 503
        with self.assertRaisesRegex(ValueError, "稍后重试"):
            resolve_zoom_invitation(ROOM)

    @patch("mtgbuddy.recall.HTTPSConnection")
    def test_standalone_trial_resolves_personal_link_before_recall(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 302
        response.getheader.return_value = "https://example.zoom.us/j/12345678901"
        self.assertTrue(self.send("personal-trial", ROOM)[2])
        self.drain()
        self.assertEqual([path for _, method, path in self.calls if method == "POST"], ["/api/v1/bot/"])
        with self.service.workflow_store.connect() as db:
            self.assertEqual(db.execute("SELECT zoom_url FROM meetings").fetchone()[0], URL)

    @patch("mtgbuddy.recall.HTTPSConnection")
    def test_personal_room_matches_authorized_employee_and_dispatches_once(self, connection):
        employee = "employee-two"
        until = datetime.now(timezone.utc) + timedelta(minutes=10)
        approval = RecallApproval("personal-room", URL, until, employee)
        self.service = self.new_team((employee,), approval=approval)
        response = connection.return_value.getresponse.return_value
        response.status = 302
        response.getheader.return_value = "https://example.zoom.us/j/12345678901?_x_zm_rtaid=a&_x_zm_rhtaid=b"
        self.send("wrong-employee", ROOM)
        self.drain()
        self.assertIn("尚未登记", self.messages[-1])
        connection.assert_not_called()
        self.send("create", "「新建项目 Atlas」", owner=employee)
        self.send("personal", ROOM, owner=employee)
        self.drain()
        self.assertIn("1. Atlas", self.messages[-1])
        self.send("repeat-numeric", URL, owner=employee)
        self.drain()
        self.assertIn("已在等待", self.messages[-1])
        self.assertNotIn("pwd=", self.messages[-1])
        self.assertFalse(self.calls)
        self.service = self.new_team((employee,), approval=approval)
        self.send("choose", "1", owner=employee)
        self.drain()
        self.assertEqual(connection.call_count, 1)
        self.assertEqual([path for _, method, path in self.calls if method == "POST"], ["/api/v1/bot/"])
        self.assertTrue(any("｜会议纪要" in message for message in self.messages))
        self.assertEqual(self.recipients[-1], employee)
        with self.service.pilots[employee].workflow_store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT zoom_url,closed,quality FROM meetings").fetchone()),
                             (URL, 1, "reviewed"))
            self.assertEqual(db.execute("SELECT count(*) FROM project_pending").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM project_sources").fetchone()[0], 1)
        self.send("spent", ROOM, owner=employee)
        self.drain()
        self.assertIn("重新登记", self.messages[-1])
        self.assertEqual(connection.call_count, 1)

    @patch("mtgbuddy.recall.HTTPSConnection")
    def test_personal_room_failures_do_not_consume_approval_or_queue_work(self, connection):
        until = datetime.now(timezone.utc) + timedelta(minutes=10)
        approval = RecallApproval("personal-room", URL, until)
        self.service = self.new_resident(approval)
        self.send("create", "新建项目 Atlas")
        self.drain()
        response = connection.return_value.getresponse.return_value
        response.status = 302
        response.getheader.return_value = "/j/23456789012"
        self.send("mismatch", "Atlas：" + ROOM)
        self.drain()
        self.assertIn("会议号不一致", self.messages[-1])
        response.getheader.return_value = "/j/12345678901?pwd=wrong"
        self.send("mismatched-pwd", ROOM)
        self.drain()
        self.assertIn("密码与登记", self.messages[-1])
        connection.return_value.request.side_effect = TimeoutError()
        self.send("timeout", ROOM)
        self.drain()
        self.assertIn("稍后重试", self.messages[-1])
        with self.service.workflow_store.connect() as db:
            for table in ("meetings", "meeting_dispatch_approvals", "project_materials", "project_pending"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertFalse(self.calls)
        self.service = self.new_resident(RecallApproval("expired", URL, datetime.now(timezone.utc) - timedelta(seconds=1)))
        connection.reset_mock()
        self.send("expired", ROOM)
        self.drain()
        self.assertIn("重新登记", self.messages[-1])
        connection.assert_not_called()

    def test_team_dispatch_stays_with_the_authorized_employee_across_restart(self):
        employee = "employee-two"
        until = datetime.now(timezone.utc) + timedelta(minutes=10)
        profile = self.root / "recall-profile.json"
        profile.write_text(encode({"approval_id": "team-approval", "zoom_url": URL, "dispatch_before": until.isoformat(),
                                   "employee_code": employee, "api_key": "fixture", "recording_limit_seconds": 120}))
        profile.chmod(0o600)
        approval, configured_client = load_recall_profile(profile)
        self.assertEqual(approval.employee_code, employee)
        self.assertEqual(configured_client.recording_limit_seconds, 120)
        self.service = self.new_team((employee,), approval=approval)
        for who in (APP.employee_code, employee):
            self.send(f"project-{who}", "新建项目 Atlas", owner=who)
        self.drain()
        self.send("owner-cannot-use-member-link", f"Atlas：{URL}")
        self.drain()
        self.assertIn("尚未登记代听授权", self.messages[-1])
        self.assertFalse(self.calls)
        self.status = "waiting_room"
        self.send("member-dispatch", f"Atlas：{URL}", owner=employee)
        self.drain()
        with self.assertRaisesRegex(ValueError, "尚未结清"):
            self.new_team(())
        with self.assertRaisesRegex(ValueError, "原账号或会议链接"):
            self.new_team((employee,), approval=RecallApproval(approval.id, URL, until))
        self.service = self.new_team((employee,), approval=approval)
        self.status = "host_ended"
        self.drain()
        delivered = [recipient for recipient, text in zip(self.recipients, self.messages)
                     if "｜会议纪要" in text or "已归档" in text]
        self.assertEqual(delivered, [employee])
        member = self.service.pilots[employee]
        with self.service.primary.workflow_store.connect() as db, member.workflow_store.connect() as other:
            self.assertFalse(db.execute("SELECT 1 FROM meetings").fetchone())
            self.assertEqual(tuple(other.execute("SELECT sender,chat,closed,quality FROM meetings").fetchone()),
                             (employee, employee, 1, "reviewed"))
            self.assertEqual(other.execute("SELECT count(*) FROM project_sources WHERE state='indexed'").fetchone()[0], 1)
        self.assertTrue(member.recall_poller.receipts.recorded(f"recall:usage:{BOT_ID}"))
        self.send("member-quote", "Atlas：查看原文 试点今天开始", owner=employee)
        self.drain()
        self.assertEqual(self.recipients[-1], employee)
        self.assertIn("录制 00:00", self.messages[-1])
        self.send("owner-quote", "Atlas：查看原文 试点今天开始")
        self.drain()
        self.assertIn("未找到", self.messages[-1])
        self.assertEqual([path for _, method, path in self.calls if method == "POST"], ["/api/v1/bot/"])

    def test_team_binds_approved_email_from_authenticated_private_events(self):
        email = "member@example.test"
        other_email = "second@example.test"
        employee = "employee-two"
        other_employee = "employee-three"
        roster = (email, other_email)
        self.service = self.new_team(roster, model=FixtureProjectModel())

        def deliver(event_id, who, address=None, *, kind="message_from_bot_subscriber", signed=True, app=APP.app_id):
            raw = encode({
                "app_id": app, "event_id": event_id, "event_type": kind,
                "event": {"employee_code": who, "email": address,
                          "message": {"tag": "text", "text": {"content": "/help"}}},
            }).encode()
            return self.service.receive(raw, APP.callback_signature(raw) if signed else "")

        self.assertEqual(deliver("forged", employee, email, signed=False)[0], 401)
        self.assertEqual(deliver("other-app", employee, email, app="other-app")[0], 403)
        self.assertFalse(deliver("group", employee, email, kind="new_mentioned_message_from_group_chat")[2])
        self.assertFalse(deliver("unlisted", employee, "outsider@example.test")[2])
        self.assertFalse(deliver("missing-email", employee)[2])
        self.assertEqual(set(self.service.pilots), {APP.employee_code})

        self.allowed_recipients.update((employee, other_employee))
        self.assertTrue(deliver("enter", employee, email.upper(), kind="user_enter_chatroom_with_bot")[2])
        self.assertFalse(deliver("reenter", employee, email, kind="user_enter_chatroom_with_bot")[2])
        self.assertFalse(deliver("different-code", "outsider", email)[2])
        self.assertFalse(deliver("different-email", employee, other_email)[2])
        self.assertTrue(deliver("first-help", other_employee, other_email)[2])
        self.assertTrue(deliver("help", employee, email)[2])
        self.assertFalse(deliver("help", employee, email)[2])
        self.drain()
        self.assertEqual(self.recipients.count(employee), 2)
        self.assertEqual(self.recipients.count(other_employee), 1)
        self.assertEqual(sum("你好，我是 Aparecium" in message for message in self.messages), 1)
        self.assertEqual(sum("会议代听与纪要" in message for message in self.messages), 2)

        self.service = self.new_team((email,), model=FixtureProjectModel())
        self.allowed_recipients.add(employee)
        self.assertEqual(set(self.service.pilots), {APP.employee_code, employee})
        self.assertFalse(deliver("removed", other_employee, other_email)[2])
        self.assertFalse(deliver("reuse-email", other_employee, email)[2])
        self.assertFalse(deliver("missing-again", employee)[2])
        self.assertTrue(deliver("after-restart", employee, email)[2])
        self.drain()
        self.assertEqual(self.recipients[-1], employee)
        self.assertFalse(self.calls)

    def test_team_roster_permissions_and_single_resident_worker(self):
        roster = self.root / "private-users.json"
        roster.write_text('["employee-two"]', encoding="utf-8")
        roster.chmod(0o600)
        self.assertEqual(load_private_users(roster), ("employee-two",))
        with resident_lock(self.root):
            with self.assertRaisesRegex(ValueError, "已有 Aparecium"):
                with resident_lock(self.root):
                    self.fail("two resident workers share a project directory")
        with resident_lock(self.root):
            self.assertTrue(roster.is_file())
        roster.chmod(0o644)
        with self.assertRaises(ValueError):
            load_private_users(roster)
        roster.chmod(0o600)
        roster.write_text('["employee-two", "employee-two"]', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_private_users(roster)
        roster.write_text('["EMPLOYEE@example.test", "employee-two"]', encoding="utf-8")
        self.assertEqual(load_private_users(roster), ("employee@example.test", "employee-two"))
        roster.write_text('["EMPLOYEE@example.test", "employee@example.test"]', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_private_users(roster)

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
        self.assertIn("项目　Atlas", self.messages[-1])
        self.assertNotIn("项目归档", "\n".join(self.messages))
        self.send("source", "Atlas：查看原文 试点今天开始")
        self.drain()
        self.assertIn("试点今天开始", self.messages[-1])
        self.assertIn("119:58", self.messages[-1])
        self.send("duplicate-invite", f"Atlas：{URL}")
        self.drain()
        self.assertIn("需要重新登记代听授权", self.messages[-1])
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
        before = len(self.messages)
        self.send("retry-without-profile", "重试纪要")
        self.drain()
        self.assertEqual(len(self.messages) - before, 1)
        self.assertIn("｜会议纪要", self.messages[-1])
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
        self.assertIn("个人会议室链接", guide)
        self.assertIn("查看纪要", guide)
        self.assertIn("上传 PDF", guide)
        self.assertIn("查进展、待办和原话", guide)
        self.assertLess(guide.index("会议代听与纪要"), guide.index("项目与材料"))
        self.assertEqual(sum("你好，我是 Aparecium" in text for text in self.messages), 1)
        self.send("invite-without-profile", f"Atlas：{URL}")
        self.drain()
        self.assertIn("尚未登记代听授权", self.messages[-1])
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
