"""Use the live private-chat entry point for one approved Zoom test."""
import json
from datetime import datetime, timezone
from secrets import token_urlsafe

from .codex_notes import CodexNotes
from .live_receipts import LiveReceipts
from .meeting import Binding, MeetingWorkflow, PRIVATE_SHORTCUTS
from .recall import (
    CAPTURE_SECONDS, HOST_APPROVAL_CAPTURE_SECONDS, HOST_APPROVAL_WAITING_ROOM_SECONDS,
    PROCESSING_SECONDS, is_personal_room, provider_id, resolve_zoom_invitation, transcript_segments,
)
from .recall_runtime import RecallPoller, RecallServices
from .seatalk import ACK, SeaTalkSmoke
from .skills.project_progress.research import ProjectResearch
from .skills.project_progress.tracker import ProjectTracker
from .storage import EventConflict, Store, trace
from .webhooks import validate_event
from .zoom_recording import JOIN_WINDOW_SECONDS, ZoomRecordingCallbacks


START_COMMAND = "/会议 开始联调"


class LiveTrial(SeaTalkSmoke):
    def __init__(self, inbox_path, state_dir, config, url, recall, codex_executable,
                 *, client=None, notes=None, recording_oauth=None, host_approval=False, shop_agent_recording=False,
                 material_reader=None, project_tracking=False):
        if sum((host_approval, shop_agent_recording, recording_oauth is not None)) > 1:
            raise ValueError("only one Zoom recording mode is allowed")
        self.bounded_host_trial = host_approval or shop_agent_recording
        if recall.recording_limit_seconds is None or recall.recording_limit_seconds > CAPTURE_SECONDS:
            raise ValueError(f"the single-meeting trial requires a recording limit of up to {CAPTURE_SECONDS} seconds")
        if host_approval and recall.recording_limit_seconds > HOST_APPROVAL_CAPTURE_SECONDS:
            raise ValueError(f"host approval trial recording cannot exceed {HOST_APPROVAL_CAPTURE_SECONDS} seconds")
        super().__init__(inbox_path, config, client=client)
        self.url = resolve_zoom_invitation(url)
        self.recall = recall
        self.host_approval = host_approval
        self.host_session_limit = (
            HOST_APPROVAL_WAITING_ROOM_SECONDS + recall.approval_wait_seconds + recall.recording_limit_seconds
        )
        self.meeting_deadline = JOIN_WINDOW_SECONDS + recall.recording_limit_seconds + PROCESSING_SECONDS
        with self.store.connect() as db:
            self.owner = self._owner(db)
        if not self.owner:
            raise ValueError("trial requires the previously verified SeaTalk owner binding")
        self.workflow_store = Store(state_dir / "workflow.sqlite3", automatic_notes=True)
        self.receipts = LiveReceipts(Store(state_dir / "provider.sqlite3"))
        model = CodexNotes(self.receipts, codex_executable)
        research = ProjectResearch(self.workflow_store, material_reader, model) if material_reader else None
        tracker = ProjectTracker(self.workflow_store, model) if project_tracking else None
        self.zoom_recording = None
        if recording_oauth is not None:
            self.zoom_recording = ZoomRecordingCallbacks.from_env(
                self.receipts.store, recording_oauth, self._recording_active,
            )
        self.workflow = MeetingWorkflow(
            self.workflow_store,
            RecallServices(self.receipts, recall, self.client, self.owner, self.zoom_recording,
                          host_approval=host_approval, shop_agent_recording=shop_agent_recording),
            Binding(self.owner, self.owner, frozenset((self.url,)), single_meeting=True,
                    automatic_recording=self.zoom_recording is not None, host_approval=host_approval,
                    shop_agent_recording=shop_agent_recording, automatic_note_delivery=True),
            notes if notes is not None else model, projects=research is not None or tracker is not None,
            project_research=research, project_tracker=tracker,
        )
        with self.workflow_store.connect(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS trial_identity (id INTEGER PRIMARY KEY CHECK (id=1), token TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO trial_identity VALUES (1, ?)", (token_urlsafe(18),))
            self.trial_id = db.execute("SELECT token FROM trial_identity WHERE id=1").fetchone()[0]
            prior = db.execute("SELECT zoom_url,sender,chat FROM meetings LIMIT 1").fetchone()
            if prior and (prior["zoom_url"], prior["sender"], prior["chat"]) != (self.url, self.owner, self.owner):
                raise ValueError("this trial state belongs to a different link or owner")
            for setting, enabled in (("automatic_recording", self.zoom_recording is not None),
                                     ("host_approval_recording", host_approval),
                                     ("shop_agent_recording", shop_agent_recording)):
                previous = db.execute("SELECT value FROM settings WHERE name=?", (setting,)).fetchone()
                if prior and bool(previous and previous["value"]) != enabled:
                    raise ValueError("an accepted trial must resume with its original recording mode")
                db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (setting, int(enabled)))
        self.poller = RecallPoller(self.workflow, self.receipts, recall, trial_deadline=self.meeting_deadline,
                                   host_session_limit=self.host_session_limit if self.bounded_host_trial else None,
                                   host_approval=host_approval, shop_agent_recording=shop_agent_recording,
                                   zoom_recording=self.zoom_recording)

    def _recording_active(self, meeting_id):
        with self.workflow_store.connect() as db:
            return db.execute(
                """SELECT 1 FROM meetings WHERE id=? AND sender=? AND chat=? AND zoom_url=?
                   AND closed=0 AND leave_requested=0 AND end_reason IS NULL AND problem IS NULL""",
                (meeting_id, self.owner, self.owner, self.url),
            ).fetchone() is not None

    def recover_limited_recording(self, confirmed_host_end):
        """Deliver an approved trial excerpt after separately observing the host end the call."""
        ended_at = datetime.fromisoformat(confirmed_host_end.replace("Z", "+00:00"))
        if ended_at.tzinfo is None or ended_at > datetime.now(timezone.utc):
            raise ValueError("provide a verified meeting end time with timezone")
        with self.workflow_store.connect() as db:
            meeting = db.execute("SELECT * FROM meetings").fetchone()
        if not meeting or not meeting["admitted"] or not meeting["recording_id"]:
            raise ValueError("the trial must have a previously identified recording")
        if meeting["limited_recording"]:
            self.workflow.drain()
            return
        if (not meeting["closed"] or meeting["problem"] not in {"ended_unknown", "recording_limit_reached"}
                or meeting["notes"]):
            raise ValueError("only a stopped trial with no notes can be recovered after verifying the recording limit")
        bot = self.recall.retrieve(meeting["bot_id"])
        ends = [c.get("sub_code") for c in bot["status_changes"] if c.get("code") == "call_ended"]
        recordings = bot.get("recordings") or []
        if (ends != ["timeout_exceeded_in_call_recording"] or len(recordings) != 1
                or recordings[0].get("id") != meeting["recording_id"]):
            raise ValueError("Recall did not confirm that the identified recording reached its configured limit")
        recording = recordings[0]
        completed_at = datetime.fromisoformat(recording["completed_at"].replace("Z", "+00:00"))
        if completed_at > ended_at:
            raise ValueError("the verified host end precedes the recording limit")
        transcript = (recording.get("media_shortcuts") or {}).get("transcript") or {}
        if (transcript.get("status") or {}).get("code") != "done":
            raise ValueError("the final transcript is not ready")
        if transcript.get("recording_id", recording["id"]) != recording["id"]:
            raise ValueError("the final transcript belongs to another recording")
        segments = transcript_segments(self.recall.transcript((transcript.get("data") or {}).get("download_url")))
        event = validate_event("recall", {
            "id": "operator-confirmed-limited-recording", "bot_id": meeting["bot_id"], "type": "transcript_ready",
            "recording_id": recording["id"], "transcript_id": provider_id(transcript.get("id")), "segments": segments,
            "recording_started_at": recording.get("started_at"),
        })
        with self.workflow_store.connect(write=True) as db:
            changed = db.execute(
                """UPDATE meetings SET closed=0,problem=NULL,end_reason='host_ended',ended_at=?,limited_recording=1
                   WHERE id=? AND closed=1 AND problem IN ('ended_unknown', 'recording_limit_reached')
                         AND notes IS NULL AND limited_recording=0""",
                (ended_at.astimezone(timezone.utc).isoformat(), meeting["id"]),
            ).rowcount
            if changed:
                self.workflow._save_transcript(db, meeting["id"], event)
                trace(db, meeting["id"], "limited_recording", "pass", "host_end_verified_after_capture_limit")
                self.workflow._advance(db, meeting["id"])
        self.workflow.drain()

    def reissue_incomplete_notes(self, expected_revision=1):
        """Reprocess a flagged note from an existing completed trial without dispatching."""
        with self.workflow_store.connect(write=True) as db:
            meeting = db.execute(
                "SELECT * FROM meetings WHERE sender=? AND chat=? AND zoom_url=?",
                (self.owner, self.owner, self.url),
            ).fetchone()
            if meeting and meeting["note_revision"] > expected_revision:
                return
            if (not meeting or meeting["limited_recording"] or meeting["note_revision"] != expected_revision
                    or not self.workflow.can_reissue_notes(db, meeting)):
                raise ValueError("reissue requires the identified draft flagged for review and its final transcript")
            self.workflow.reissue_notes(db, meeting)

    def receive_command(self, event_id, employee_code, content, *, sent_at=None, thread_id=None):
        if employee_code != self.owner or not isinstance(content, str):
            return 200, ACK, False
        command = content.strip()
        dispatch = command in (self.url, START_COMMAND)
        if not dispatch and not is_personal_room(command) and not (
            self.workflow.project_research or self.workflow.project_tracker
            or command in ("/会议", "/help") or command.startswith("/会议 ")
            or command in PRIVATE_SHORTCUTS
        ):
            return 200, ACK, False
        if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128:
            return 400, {"error": "missing event ID"}, False
        if len(command) > 4096:
            return 400, {"error": "invalid command size"}, False
        try:
            queued = self.store.accept("trial_inbox", {
                "id": event_id, "app_id": self.config.app_id, "employee_code": employee_code,
                "trial_id": self.trial_id, "text": "" if dispatch else command,
            })
        except EventConflict:
            return 409, {"error": "conflicting event ID"}, False
        return 200, ACK, queued

    def receive_enter(self, event_id, employee_code):
        return self.welcome_once(event_id, employee_code)

    def step(self):
        if super().step() or self._relay() or self.workflow.step():
            return True
        return self.poller.step()

    def _relay(self):
        # Commit intake before the workflow runs. Callback ACKs do not wait for a model.
        with self.store.connect(write=True) as db:
            job = db.execute(
                "SELECT id,payload FROM jobs WHERE kind='trial_inbox' AND state='queued' ORDER BY id LIMIT 1"
            ).fetchone()
            if not job:
                return False
            event = json.loads(job["payload"])
            if (event.get("trial_id"), event["app_id"], event["employee_code"]) == (
                self.trial_id, self.config.app_id, self.owner,
            ):
                self.workflow_store.accept("seatalk", {
                    "id": event["id"], "sender": self.owner, "chat": self.owner,
                    "chat_type": "private", "text": event["text"] or self.url,
                })
                state = "done"
            else:
                trace(db, None, "seatalk_binding", "warn", "trial_recipient_changed")
                state = "blocked"
            db.execute("UPDATE jobs SET state=? WHERE id=?", (state, job["id"]))
        return True
