"""Run project tracking in the already verified owner's real SeaTalk chat."""
import json
import sqlite3
import time

from . import waiting_room
from .codex_notes import CodexNotes
from .live_receipts import LiveReceipts, ProviderFailure
from .meeting import Binding, MeetingWorkflow
from .project_replay import SAMPLE_MEETINGS, sample_events
from .recall_runtime import RecallPoller, RecallServices
from .seatalk import ACK, SeaTalkError, SeaTalkSmoke, attachment_path
from .skills.project_progress import thread_confirmation, thread_minutes
from .skills.project_progress.thread_registry import ThreadRegistry
from .skills.project_progress.groups import GroupSync
from .skills.project_progress.threads import EVENTS as THREAD_EVENTS, MENTION, REMOVED, ThreadSync
from .skills.project_progress.tracker import ProjectTracker
from .skills.project_progress.workspace import WorkspaceImport
from . import private_tasks as tasks
from .storage import EventConflict, Store, enqueue, trace
from .webhooks import validate_event


class ProjectReplies:
    def __init__(self, client, owner, receipts, samples):
        self.client = client
        self.owner = owner
        self.receipts = receipts
        self.samples = samples

    def lookup(self, operation):
        return self.receipts.lookup(operation)

    def dispatch_attempted(self, operation):
        return self.receipts.recorded(operation)

    def perform(self, operation, kind, data):
        if kind == "dispatch" and data["zoom_url"] in self.samples:
            return self.receipts.perform(
                operation, "fixture", lambda: ({"bot_id": f"project-sample-{data['meeting_id']}"}, None),
            )
        if kind == "leave" and data["bot_id"].startswith("project-sample-"):
            return self.receipts.perform(operation, "fixture", lambda: ({"accepted": True}, None))
        if kind != "send" or data["chat"] != self.owner:
            raise ValueError("operation outside the project pilot")
        return self.receipts.perform(operation, "seatalk", lambda: self._send(data))

    def _send(self, data):
        try:
            options = {"thread_id": data["dm_thread"]} if data.get("dm_thread") else {}
            mid = self.client.reply(self.owner, data["text"], card_title=data.get("card_title"), **options)
        except SeaTalkError as error:
            raise ProviderFailure(str(error), uncertain=error.uncertain) from None
        return {"accepted": True, **({"message_id": mid} if mid else {})}, None


class ProjectPilot(SeaTalkSmoke):
    def __init__(self, inbox_path, state_dir, config, codex_executable, *, sample_meetings=False,
                 client=None, model=None, workspace_reader=None, pdf_uploads=None, thread_link=None, thread_read=False,
                 thread_route=None, multi_thread=False, group_profile=None, recall=None, recall_approval=None, team_credit=None,
                 private_intent=False, private_tasks=False):
        self.private_tasks = private_tasks
        self.thread_username = None
        if ((recall_approval is not None) + (team_credit is not None) != int(recall is not None)
                or (recall and sample_meetings)):
            raise ValueError("real Recall requires one dispatch policy and no sample meetings")
        super().__init__(inbox_path, config, client=client)
        with self.store.connect() as db:
            binding = db.execute("SELECT employee_code FROM seatalk_owner WHERE app_id=?",
                                 (config.app_id,)).fetchone()
        if not binding or (config.employee_code and config.employee_code != binding["employee_code"]):
            raise ValueError("project pilot requires the previously verified SeaTalk owner binding")
        self.owner = binding["employee_code"]
        if recall_approval and recall_approval.employee_code not in ("", self.owner):
            raise ValueError("Recall approval belongs to a different private chat")
        self.samples = frozenset(SAMPLE_MEETINGS) if sample_meetings else frozenset()
        self.pdf_uploads = None if pdf_uploads is None else frozenset(pdf_uploads)
        self.workflow_store = Store(state_dir / "workflow.sqlite3", automatic_notes=True)
        with self.workflow_store.connect(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS project_pilot_identity (
                       id INTEGER PRIMARY KEY CHECK (id=1), app_id TEXT NOT NULL, owner TEXT NOT NULL,
                       sample_meetings INTEGER NOT NULL)""")
            identity = (config.app_id, self.owner, int(sample_meetings))
            db.execute("INSERT OR IGNORE INTO project_pilot_identity VALUES (1, ?, ?, ?)", identity)
            row = db.execute("SELECT app_id,owner,sample_meetings FROM project_pilot_identity WHERE id=1").fetchone()
            if tuple(row) != identity:
                raise ValueError("project pilot directory belongs to a different binding or sample mode")
        receipts = LiveReceipts(Store(state_dir / "provider.sqlite3"))
        tracker = ProjectTracker(self.workflow_store, model if model is not None else CodexNotes(receipts, codex_executable))
        download = self.client.download_file if self.pdf_uploads is not None else None
        workspace = WorkspaceImport(workspace_reader, tracker, download_pdf=download) if workspace_reader or download else None
        self.thread_sync = ThreadSync(
            self.owner, thread_link, reader=self.client.thread_page if thread_read else None, callback_route=thread_route,
        ) if thread_link else None
        if multi_thread:
            self.thread_sync = ThreadRegistry(self.owner, self.thread_sync)
            with self.workflow_store.connect(write=True) as db:
                thread_confirmation.recover(db, self.owner)
        self.group_sync = GroupSync(self.owner, group_profile, self.client.group_page) if group_profile is not None else None
        self.workspace = str(state_dir.resolve())
        services = (RecallServices(receipts, recall, self.client, self.owner, shop_agent_recording=True,
                                   team_credit=team_credit)
                    if recall else ProjectReplies(self.client, self.owner, receipts, self.samples))
        capture_links = frozenset((recall_approval.url,)) if recall_approval else self.samples
        self.workflow = MeetingWorkflow(
            self.workflow_store, services,
            Binding(self.owner, self.owner, capture_links, automatic_note_delivery=True, sample_capture=sample_meetings,
                    shop_agent_recording=recall is not None, recall_approval=recall_approval, team_credit=team_credit),
            tracker.model if not sample_meetings else None,
            projects=True, project_tracker=tracker, workspace_import=workspace, thread_sync=self.thread_sync,
            group_sync=self.group_sync, show_meeting_help=not sample_meetings,
            intent_model=tracker.model if private_intent else None, task_mode=private_tasks,
        )
        self.recall_poller = RecallPoller(self.workflow, receipts, recall, shop_agent_recording=True) if recall else None

    def receive_enter(self, event_id, employee_code):
        if employee_code != self.owner:
            return 200, ACK, False
        activities = []
        if self.workflow.binding.team_credit:
            activities.append("直接发 Zoom 链接，再选一个项目。我会静音代听，会后把纪要发回这里。")
        elif not self.samples:
            activities.append("发来获准代听的 Zoom 链接，我会在会后把纪要发回这里。")
        if self.private_tasks:
            activities = ["发送 Zoom 链接、选择项目，再到任务线程发送「/确认代听」。管理指令以 / 开头。"]
        activities.append("把项目材料或备注发给我，随时可以查进展和待办。")
        if self.pdf_uploads is not None:
            activities.append("点击私聊的文件按钮，也可以上传 PDF。")
        text = "**你好，我是 Aparecium**\n\n" + "".join(activities) + "\n\n发送 **/help** 查看使用指南。"
        return self.welcome_once(event_id, employee_code, text)

    def receive_group_event(self, kind, timestamp, event):
        if kind not in THREAD_EVENTS or (not self.thread_sync and not (self.group_sync and kind == REMOVED)):
            return None
        message = event.get("message")
        if kind != REMOVED and not self.thread_sync.multi and not self.thread_sync.matches_event(event):
            if kind == MENTION and self.thread_sync.accepts_notice(message) and message["sender"].get("employee_code") == self.owner:
                with self.workflow_store.connect(write=True) as db:
                    trace(db, None, "seatalk_thread", "warn", "owner_mention_outside_authorized_thread")
            return 200, ACK, False
        try:
            if self.thread_sync and self.thread_sync.multi:
                with self.workflow_store.connect() as db:
                    if not self.thread_sync.relevant(db, kind, event):
                        return 200, ACK, False
            with self.workflow_store.connect(write=True) as db:
                accepted = self.thread_sync.receive(db, kind, timestamp, event) if self.thread_sync else False
                if kind == REMOVED and self.group_sync:
                    revoked = self.group_sync.removed(db, event.get("group_id"), timestamp)
                    accepted = accepted or revoked
        except sqlite3.OperationalError as error:
            if not str(error).startswith(("database is locked", "database table is locked", "database schema is locked")):
                raise
            return 503, {"error": "temporarily unavailable"}, False
        return 200, ACK, accepted

    def receive_command(self, event_id, employee_code, content, *, sent_at=None, thread_id=None):
        if employee_code != self.owner or not isinstance(content, str) or not content.strip():
            return 200, ACK, False
        if len(content) > 4096:
            return 400, {"error": "invalid private message"}, False
        extra = {"dm_thread": thread_id} if self.private_tasks and thread_id else {}
        if (self.private_tasks or content.strip().casefold() in waiting_room.COMMANDS) and type(sent_at) is int:
            if 10**12 <= sent_at < 10**13:
                sent_at //= 1000
            return self._queue_input(event_id, employee_code, text=content, retry_sent_at=sent_at, **extra)
        return self._queue_input(event_id, employee_code, text=content, **extra)

    def receive_file(self, event_id, employee_code, file, *, thread_id=None):
        if employee_code != self.owner or self.pdf_uploads is None or not isinstance(file, dict):
            return 200, ACK, False
        name = file.get("filename")
        path = attachment_path(file.get("content"))
        if (
            not isinstance(name, str) or not 1 <= len(name) <= 100 or not name.lower().endswith(".pdf")
            or any(character in name for character in "/\\\r\n\x00") or not path
            or (self.pdf_uploads and name not in self.pdf_uploads)
        ):
            return 200, ACK, False
        return self._queue_input(event_id, employee_code, text="", pdf={"filename": name, "path": path},
                                 **({"dm_thread": thread_id} if self.private_tasks and thread_id else {}))

    def _queue_input(self, event_id, employee_code, **content):
        if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128:
            return 400, {"error": "invalid private message"}, False
        try:
            accepted = self.store.accept("project_pilot_inbox", {
                "id": event_id, "app_id": self.config.app_id, "employee_code": employee_code,
                "workspace": self.workspace, **content,
            })
        except EventConflict:
            return 409, {"error": "conflicting event ID"}, False
        return 200, ACK, accepted

    def _relay(self):
        with self.store.connect(write=True) as db:
            job = db.execute(
                "SELECT id,payload FROM jobs WHERE kind='project_pilot_inbox' AND state='queued' ORDER BY id LIMIT 1"
            ).fetchone()
            if not job:
                return False
            event = json.loads(job["payload"])
            if (event["app_id"], event["employee_code"], event["workspace"]) == (
                self.config.app_id, self.owner, self.workspace,
            ):
                extra = {k: event[k] for k in ("pdf", "retry_sent_at", "dm_thread") if k in event}
                self.workflow_store.accept("seatalk", {
                    "id": event["id"], "sender": self.owner, "chat": self.owner, "chat_type": "private",
                    "text": event["text"], **extra,
                })
                state = "done"
            else:
                trace(db, None, "seatalk_binding", "warn", "project_binding_changed")
                state = "blocked"
            db.execute("UPDATE jobs SET state=? WHERE id=?", (state, job["id"]))
        return True

    def step(self):
        if super().step() or self._relay() or self.workflow.step():
            return True
        if self.recall_poller and self.recall_poller.step():
            return True
        if self.thread_sync and self._thread_job():
            return True
        if self.group_sync and self.group_sync.poll(self.workflow_store):
            return True
        if not self.samples:
            return False
        with self.workflow_store.connect() as db:
            meeting = db.execute(
                "SELECT bot_id,zoom_url FROM meetings WHERE closed=0 AND bot_id IS NOT NULL",
            ).fetchone()
        if not meeting or meeting["zoom_url"] not in self.samples:
            return False
        results = [self.workflow_store.accept("recall", validate_event("recall", event))
                   for event in sample_events(meeting["bot_id"], meeting["zoom_url"])]
        return any(results)

    def _thread_job(self):
        with self.workflow_store.connect() as db:
            job = db.execute(
                """SELECT * FROM jobs WHERE kind IN ('project_thread_refresh','project_thread_minutes') AND state='queued'
                   ORDER BY id LIMIT 1"""
            ).fetchone()
        if not job:
            return False
        started = time.monotonic_ns()
        payload = json.loads(job["payload"])
        if payload["chat"] != self.owner:
            with self.workflow_store.connect(write=True) as db:
                db.execute("UPDATE jobs SET state='blocked' WHERE id=?", (job["id"],))
            return True
        if job["kind"] == "project_thread_minutes":
            self._finish_thread_minutes(job, payload, started)
            return True
        text = self.thread_sync.refresh(self.workflow_store, payload)
        with self.workflow_store.connect(write=True) as db:
            duration = (time.monotonic_ns() - started) // 1_000_000
            db.execute("UPDATE jobs SET state='done', duration_ms=? WHERE id=?", (duration, job["id"]))
            before = tasks.watermark(db)
            enqueue(db, f"reply:{job['job_key']}", "send", payload={"chat": self.owner, "text": text})
            if self.private_tasks:
                tasks.inherit(db, job, before)
        return True

    def _finish_thread_minutes(self, job, request, started):
        project_id = request["project_id"]
        root = request.get("thread_id", self.thread_sync.thread_id)
        scope = (self.owner, project_id, root)
        tracker = self.workflow.project_tracker
        with self.workflow_store.connect() as db:
            allowed = self.thread_sync.multi or root == self.thread_sync.thread_id
            saved = thread_minutes.snapshot(db, *scope, owner_name=self.thread_username) if allowed else None
            if saved and request.get("binding_key", saved[0]) != saved[0]:
                saved = None
        used_model = bool(saved and saved[2])
        if not saved:
            messages = ["这个项目还没有已绑定的 SeaTalk 线程。"]
            outcome, reason = "warn", "thread_scope_missing"
        else:
            try:
                messages = thread_minutes.summarize(tracker.model, saved, job["job_key"])
                outcome, reason = "pass", "thread_digest_checked" if used_model else "thread_has_no_messages"
            except (TimeoutError, KeyError, TypeError, ValueError):
                messages = ["纪要暂未生成。原文仍可查看，也可以重新发送「线程纪要」。"]
                outcome, reason = "warn", "thread_digest_unavailable"
        with self.workflow_store.connect(write=True) as db:
            versions = [(key, version) for key, version, _ in saved[2]] if saved else []
            if saved and not thread_minutes.still_available(db, *scope, saved[0], versions):
                messages = ["整理期间线程授权或消息版本发生变化。请按当前材料重新发起线程纪要。"]
                outcome, reason = "warn", "thread_digest_scope_changed"
            thread_minutes.record(db, tracker, used_model, outcome, reason)
            duration = (time.monotonic_ns() - started) // 1_000_000
            db.execute("UPDATE jobs SET state='done', duration_ms=? WHERE id=?", (duration, job["id"]))
            before = tasks.watermark(db)
            for index, text in enumerate(messages, 1):
                payload = {"chat": self.owner, "text": text}
                if used_model and outcome == "pass":
                    payload["thread_minutes_scope"] = {
                        "project_id": project_id, "thread_id": root, "binding_key": saved[0], "versions": versions,
                    }
                enqueue(db, f"reply:{job['job_key']}:{index}", "send", payload=payload)
            if self.private_tasks:
                tasks.inherit(db, job, before)
