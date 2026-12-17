"""Recall dispatch receipts and polling shared by standalone and resident meetings."""
import time
from datetime import datetime, timezone

from . import waiting_room
from .live_receipts import ProviderFailure
from .recall import (
    DEFAULT_BOT_NAME, PROCESSING_SECONDS, RecallError, bot_seconds, end_reason, provider_id,
    recording_seconds, transcript_segments,
)
from .seatalk import SeaTalkError
from .team_credit import BOT_RATE, TEXT_RATE, UNITS_PER_CENT
from .webhooks import AUTO_RECORDING_CHECK_FAILED, EMPTY_TRANSCRIPT, validate_event
from .zoom_oauth import ZoomError


POLL_INTERVAL = 5


class RecallServices:
    def __init__(self, receipts, recall, seatalk, owner, zoom_recording=None, *, host_approval=False,
                 shop_agent_recording=False, team_credit=None):
        self.receipts = receipts
        self.team_credit = team_credit
        # Each private workflow owns this name, even when its Recall client is shared.
        self.bot_name = None
        self.recall = recall
        self.seatalk = seatalk
        self.owner = owner
        self.zoom_recording = zoom_recording
        self.host_approval = host_approval
        self.shop_agent_recording = shop_agent_recording

    def lookup(self, key):
        return self.receipts.lookup(key)

    def dispatch_attempted(self, key):
        return self.receipts.recorded(key)

    def perform(self, key, kind, payload):
        provider = "seatalk" if kind == "send" else "recall"
        return self.receipts.perform(key, provider, lambda: self._request(kind, payload))

    def _request(self, kind, payload):
        try:
            if kind == "send":
                if payload["chat"] != self.owner:
                    raise ProviderFailure("recipient_binding_changed")
                options = {"thread_id": payload["dm_thread"]} if payload.get("dm_thread") else {}
                mid = self.seatalk.reply(self.owner, payload["text"], card_title=payload.get("card_title"), **options)
                return {"accepted": True, **({"message_id": mid} if mid else {})}, None
            if kind == "dispatch":
                token_url = None
                if self.zoom_recording is not None:
                    try:
                        token_url = self.zoom_recording.prepare(payload["meeting_id"], payload["zoom_url"])
                    except ZoomError as error:
                        problem = "zoom_recording_not_authorized" if error.unauthorized else "zoom_recording_unavailable"
                        return {"problem": problem}, None
                limits = {}
                if name := payload.get("bot_name") or self.bot_name:
                    limits["bot_name"] = name
                if self.team_credit:
                    seconds, problem = self.team_credit.quote(payload["zoom_url"], reserve_id=payload["team_dispatch"])
                    if problem:
                        return {"problem": problem}, {"billing": "not_dispatched", "reason": problem}
                    limits["credit_limit_seconds"] = seconds
                bot_id = self.recall.create(payload["zoom_url"], join_token_url=token_url, **limits,
                                            host_approval=self.host_approval,
                                            shop_agent_recording=self.shop_agent_recording)
                result = {"bot_id": bot_id}
                if self.team_credit:
                    result["bot_name"] = limits.get("bot_name", DEFAULT_BOT_NAME)
                return result, {"billing": "awaiting_recording_duration",
                                "credit_limit_seconds": limits.get("credit_limit_seconds")}
            if kind == "leave":
                self.recall.leave(payload["bot_id"])
                return {"accepted": True}, None
            if kind == "request_recording":
                self.recall.request_recording_permission(payload["bot_id"])
                return {"accepted": True}, None
            if kind == "start_recording":
                self.recall.start_recording(payload["bot_id"])
                return {"accepted": True}, None
        except SeaTalkError as error:
            raise ProviderFailure(str(error), uncertain=error.uncertain) from None
        except RecallError as error:
            # An invalid response might be from a request that already created a bot.
            rejected = str(error) in ("http_400", "http_401", "http_402", "http_403", "http_404", "http_422", "http_429")
            if kind == "dispatch" and rejected:
                if self.team_credit:
                    self.team_credit.reject(payload["team_dispatch"], str(error))
                reason = "credit_exhausted" if str(error) == "http_402" else "recall_dispatch_rejected"
                return {"problem": reason}, {"billing": "not_dispatched", "reason": str(error)}
            raise ProviderFailure(str(error), uncertain=not rejected) from None
        raise ValueError("invalid Recall workflow operation")


class RecallPoller:
    def __init__(self, workflow, receipts, recall, *, trial_deadline=None, host_session_limit=None,
                 host_approval=False, shop_agent_recording=False, zoom_recording=None):
        self.workflow = workflow
        self.workflow_store = workflow.store
        self.receipts = receipts
        self.recall = recall
        self.trial_deadline = trial_deadline
        self.host_session_limit = host_session_limit
        self.host_approval = host_approval
        self.shop_agent_recording = shop_agent_recording
        self.zoom_recording = zoom_recording
        self.next_poll = 0.0
        self.last_warning = None

    def step(self):
        if time.monotonic() < self.next_poll:
            return False
        self.next_poll = time.monotonic() + POLL_INTERVAL
        with self.workflow_store.connect() as db:
            if self.trial_deadline is not None:
                meeting = db.execute("SELECT * FROM meetings WHERE bot_id IS NOT NULL").fetchone()
            else:
                meeting = db.execute("""SELECT m.* FROM meetings m
                    JOIN meeting_dispatch_approvals a ON a.meeting_id=m.id
                    WHERE m.bot_id IS NOT NULL AND a.usage_complete=0
                    ORDER BY m.closed, m.id LIMIT 1""").fetchone()
            if not meeting:
                return False
            metering_only = meeting["closed"] or self.workflow._transcript(db, meeting) is not None
            last_activity = None
            if self.trial_deadline is None and (metering_only or meeting["end_reason"]):
                last_activity = db.execute("SELECT MAX(recorded_at) FROM trace WHERE meeting_id=?",
                                           (meeting["id"],)).fetchone()[0]

        bot_id = meeting["bot_id"]
        usage_key = f"recall:usage:{bot_id}"
        if metering_only and self.receipts.recorded(usage_key):
            return self._finish_usage(meeting)
        current = datetime.now(timezone.utc)
        elapsed = (current - datetime.fromisoformat(meeting["created_at"])).total_seconds()
        if self.trial_deadline is not None:
            deadline_passed = elapsed > self.trial_deadline
        else:
            # The processing deadline starts after the call ends, never during a recording.
            ended = meeting["ended_at"] or last_activity
            ended_at = datetime.fromisoformat(ended.replace("Z", "+00:00")) if ended else None
            deadline_passed = bool(ended_at and (current - ended_at).total_seconds() > PROCESSING_SECONDS)
        if deadline_passed and self.trial_deadline is not None:
            return self._expire(meeting, metering_only)
        try:
            bot = self.recall.retrieve(bot_id)
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(meeting["created_at"])).total_seconds()
            queued = self._poll_bot(meeting, bot, metering_only=metering_only, elapsed=elapsed)
            if metering_only and self.receipts.recorded(usage_key):
                return self._finish_usage(meeting)
            if deadline_passed and not queued:
                return self._expire(meeting, metering_only)
            return queued
        except (RecallError, KeyError, ValueError, TypeError, AttributeError) as error:
            self._warn(str(error) if isinstance(error, RecallError) else "invalid_recall_status")
            self.next_poll = time.monotonic() + 20
            return False

    def _expire(self, meeting, metering_only):
        bot_id = meeting["bot_id"]
        if metering_only:
            self.receipts.record(f"recall:usage:{bot_id}", "recall", {"billing": "usage_unavailable"})
            return self._finish_usage(meeting)
        self._warn("recall_poll_deadline")
        if meeting["recording_id"]:
            return self._emit(bot_id, "transcript_failed", recording_id=meeting["recording_id"])
        return self._emit(bot_id, "fatal")

    def _finish_usage(self, meeting):
        if self.trial_deadline is not None:
            return False
        with self.workflow_store.connect(write=True) as db:
            credit = self.workflow.binding.team_credit
            if credit:
                identifier = db.execute("SELECT approval_id FROM meeting_dispatch_approvals WHERE meeting_id=?",
                                        (meeting["id"],)).fetchone()[0]
                credit.settle(identifier, self.receipts.usage(f"recall:usage:{meeting['bot_id']}"))
            db.execute("UPDATE meeting_dispatch_approvals SET usage_complete=1 WHERE meeting_id=?", (meeting["id"],))
        return True

    def _emit(self, bot_id, kind, **payload):
        event = validate_event("recall", {
            "id": f"poll:{bot_id}:{kind}", "bot_id": bot_id, "type": kind, **payload,
        })
        return self.workflow_store.accept("recall", event)

    def _warn(self, reason):
        if reason != self.last_warning:
            self.receipts.warning("recall_poll", reason)
            self.last_warning = reason

    def _poll_bot(self, meeting, bot, *, metering_only, elapsed):
        bot_id = meeting["bot_id"]
        changes = bot["status_changes"]
        if not isinstance(changes, list) or not all(isinstance(change, dict) for change in changes):
            raise RecallError("invalid_status_history")
        states = {change.get("code") for change in changes}
        recordings = bot.get("recordings") or []
        if not isinstance(recordings, list) or len(recordings) > 1:
            self._warn("unexpected_recording_count")
            return False if metering_only else self._emit(bot_id, "fatal")
        recording = recordings[0] if recordings else {}
        if not isinstance(recording, dict):
            raise RecallError("invalid_recording")
        runtime = bot_seconds(changes)
        transcript_time = recording_seconds(recording)
        if not recording and "in_call_recording" not in states:
            transcript_time = 0
        if runtime is not None and transcript_time is not None:
            self.receipts.record(f"recall:usage:{bot_id}", "recall", {
                "bot_active_seconds": runtime, "transcription_seconds_estimate": transcript_time,
                "usd_estimate": round((runtime * BOT_RATE + transcript_time * TEXT_RATE) / (100 * UNITS_PER_CENT), 6),
                "billing": "public_metered_estimate_actual_workspace_charge_unavailable",
            })

        if metering_only:
            return False

        if waiting_room.eligible(self.workflow, meeting):
            if ("in_waiting_room" in states and states <= waiting_room.WAIT_STATES
                    and not recordings):
                return waiting_room.observe(self.workflow, meeting, changes)
            self.workflow.wait_snapshot = None

        if "fatal" in states:
            fatal_codes = {change.get("sub_code") for change in changes if change.get("code") == "fatal"}
            if "meeting_requires_sign_in" in fatal_codes:
                return self._emit(bot_id, "fatal", reason="meeting_requires_sign_in")
            if self.zoom_recording is not None and fatal_codes.intersection({"zoom_token_expired", "zoom_invalid_join_token"}):
                return self._emit(bot_id, "fatal", reason="zoom_recording_token_rejected")
            return self._emit(bot_id, "fatal")
        captured = "in_call_recording" in states
        ended = "call_ended" in states
        if self.host_approval or self.shop_agent_recording:
            if "recording_permission_denied" in states:
                return self._emit(bot_id, "permission_denied", reason="permission_denied",
                                  stop_capture=not ended)
            if not ended and self.host_session_limit is not None and elapsed >= self.host_session_limit:
                return self._emit(bot_id, "permission_denied", reason="trial_time_limit", stop_capture=True)
            if ended and not captured and not meeting["leave_requested"]:
                ended_with = {change.get("sub_code") for change in changes if change.get("code") == "call_ended"}
                if (len(ended_with) == 1 and ended_with <= waiting_room.TIMEOUT_CODES
                        and states <= waiting_room.WAIT_STATES | {"call_ended", "done"}
                        and not recordings
                        and not meeting["admitted"] and not meeting["recording_id"]):
                    end = next(c for c in changes if c.get("code") == "call_ended")
                    queued = self._emit(bot_id, "permission_denied", reason="waiting_room_timeout",
                                        ended_at=end.get("created_at") or end.get("updated_at"))
                    # A fast reply should not collide with the previous bot's own hold.
                    if self.workflow.binding.team_credit and runtime is not None:
                        self._finish_usage(meeting)
                    return queued
                elif "timeout_exceeded_in_call_not_recording" in ended_with:
                    reason = "recording_not_started_timeout"
                else:
                    reason = "recording_not_started"
                return self._emit(bot_id, "permission_denied", reason=reason)
            if captured and self.host_approval and (
                "recording_permission_allowed" not in states
                or self.receipts.state(f"start_recording:{bot_id}") in (None, "rejected")
            ):
                return self._emit(bot_id, "permission_denied", reason="recording_approval_unverified",
                                  stop_capture=not ended)
        if captured and self.zoom_recording is not None and not self.zoom_recording.issued(meeting["id"]):
            return self._emit(bot_id, "permission_denied", reason=AUTO_RECORDING_CHECK_FAILED,
                              stop_capture=not ended)
        if not captured and "recording_permission_denied" in states:
            return self._emit(bot_id, "permission_denied")
        queued = False
        if not meeting["admitted"] and states.intersection({"in_call_not_recording", "in_call_recording"}):
            queued = self._emit(bot_id, "admitted")

        if not ended:
            if meeting["leave_requested"]:
                return queued
            if self.host_approval and not captured and "in_call_not_recording" in states:
                return self._poll_host_approval(bot_id, "recording_permission_allowed" in states) or queued
            if captured and recording and not meeting["recording_id"]:
                queued = self._emit(bot_id, "recording_allowed", recording_id=provider_id(recording.get("id"))) or queued
            return queued
        end_events = [change for change in changes if change.get("code") == "call_ended"]
        reasons = {end_reason(change.get("sub_code")) for change in end_events}
        reason = reasons.pop() if len(reasons) == 1 else "ended_unknown"
        requested = (meeting["leave_requested"] and reason == "user_left"
                     and self.receipts.state(f"leave:{meeting['id']}") in {"done", "started", "uncertain"})
        if reason == "user_left" and not requested:
            reason = "ended_unknown"
        if meeting["leave_requested"] and not captured and (requested or reason == "host_ended"):
            return self._emit(bot_id, "permission_denied", reason="left_before_recording") or queued
        if meeting["end_reason"] and meeting["end_reason"] != reason:
            self._warn("conflicting_end_reason")
            return self._emit(bot_id, "fatal") or queued
        if not meeting["end_reason"]:
            end = end_events[0]
            queued = self._emit(bot_id, "call_ended", reason=reason,
                                ended_at=end.get("created_at") or end.get("updated_at")) or queued
        if reason != "host_ended" and not requested:
            return queued
        if not captured:
            return self._emit(bot_id, "permission_denied") or queued
        if not recording:
            return queued
        recording_id = provider_id(recording.get("id"))
        if meeting["recording_id"] and meeting["recording_id"] != recording_id:
            self._warn("different_provider_recording")
            return self._emit(bot_id, "fatal") or queued
        if not meeting["recording_id"]:
            queued = self._emit(bot_id, "recording_allowed", recording_id=recording_id) or queued
        transcript = (recording.get("media_shortcuts") or {}).get("transcript") or {}
        status = (transcript.get("status") or {}).get("code")
        if status in ("failed", "deleted", "fatal"):
            return self._emit(bot_id, "transcript_failed", recording_id=recording_id) or queued
        if status != "done":
            return queued
        if transcript.get("recording_id") and provider_id(transcript["recording_id"]) != recording_id:
            self._warn("different_transcript_recording")
            return self._emit(bot_id, "transcript_failed", recording_id=recording_id) or queued
        transcript_id = provider_id(transcript.get("id"))
        url = (transcript.get("data") or {}).get("download_url")
        if not url:
            return queued
        payload = self.recall.transcript(url)
        try:
            segments = transcript_segments(payload)
        except RecallError as error:
            empty = str(error) == "empty_final_transcript"
            self._warn("final_transcript_empty" if empty else "final_transcript_invalid")
            details = {"reason": EMPTY_TRANSCRIPT} if empty else {}
            return self._emit(bot_id, "transcript_failed", recording_id=recording_id, **details) or queued
        return self._emit(bot_id, "transcript_ready", recording_id=recording_id,
                          transcript_id=transcript_id, segments=segments,
                          recording_started_at=recording.get("started_at")) or queued

    def _poll_host_approval(self, bot_id, approved):
        request = self.receipts.state(f"request_recording:{bot_id}")
        if approved and request is None:
            return self._emit(bot_id, "permission_denied", reason="recording_approval_unverified", stop_capture=True)
        if request is None:
            request = self._recording_action(bot_id, "request_recording")
        if request == "rejected":
            return self._emit(bot_id, "permission_denied", reason="recording_request_rejected", stop_capture=True)
        if not approved:
            return request == "done" and self._emit(bot_id, "recording_requested")
        if self._recording_action(bot_id, "start_recording") == "rejected":
            return self._emit(bot_id, "permission_denied", reason="recording_start_rejected", stop_capture=True)
        return False

    def _recording_action(self, bot_id, kind):
        operation = f"{kind}:{bot_id}"
        if self.receipts.state(operation) is None:
            try:
                self.workflow.services.perform(operation, kind, {"bot_id": bot_id})
            except TimeoutError:
                # The provider may have accepted the request. Only its status can reconcile this.
                pass
        return self.receipts.state(operation)
