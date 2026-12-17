import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

from . import invitations, private_intent, private_tasks, team_skills, waiting_room
from .private_guidance import Advice, PrivateGuidance
from .recall import RecallApproval, RoomUnavailable, is_personal_room, resolve_zoom_invitation, zoom_invitation
from .skills import meeting_notes, project_progress
from .skills.project_progress import thread_confirmation, thread_minutes
from .skills.meeting_notes.review import assess
from .skills.meeting_notes import FixtureNotes, detail_text, pages, prepare_draft, private_text, redact
from .skills.project_progress import SelectedMeeting, route as route_project
from .skills.project_progress.groups import GUIDE_SECTION as GROUP_GUIDE
from .storage import Store, encode, enqueue, now, trace
from .team_credit import PROBLEMS as TEAM_PROBLEMS, TeamCredit, team_dispatch_id, team_invite
from .webhooks import AUTO_RECORDING_CHECK_FAILED, EMPTY_TRANSCRIPT


PRIVATE_GUIDE_TITLE = "Aparecium 使用指南"


class _NotesPending(Exception):
    """Yield this user's worker while a bounded background task computes a draft."""


PRIVATE_SHORTCUTS = {
    "会议状态": "/会议 状态", "查看纪要": "/会议 纪要", "停止代听": "/会议 退会",
    "授权纪要": "/会议 授权纪要", "重试纪要": "/会议 重试纪要", "重新生成纪要": "/会议 重试纪要",
}


@dataclass(frozen=True)
class Binding:
    sender: str
    chat: str
    zoom_urls: frozenset[str]
    single_meeting: bool = False
    automatic_recording: bool = False
    host_approval: bool = False
    shop_agent_recording: bool = False
    automatic_note_delivery: bool = False
    sample_capture: bool = False
    recall_approval: Optional[RecallApproval] = None
    team_credit: Optional[TeamCredit] = None


def number(meeting_id: int) -> str:
    return f"M{meeting_id:04d}"


def note_job_key(stage, meeting, step):
    revision = meeting["note_revision"]
    scope = str(meeting["id"]) if revision == 1 else f"{meeting['id']}:revision-{revision}"
    return f"{stage}:{scope}:{step}"


class MeetingWorkflow:
    def __init__(self, store: Store, services, binding: Binding, notes=None, *, projects=False, project_research=None,
                 project_tracker=None, workspace_import=None, thread_sync=None, group_sync=None, show_meeting_help=False,
                 intent_model=None, task_mode=False):
        self.task_mode = task_mode
        if task_mode:
            private_tasks.setup(store)
        self.store = store
        self.services = services
        self.binding = binding
        self.notes = notes if notes is not None else FixtureNotes()
        self.project_research = project_research
        self.project_tracker = project_tracker
        self.intent_model = intent_model
        self.wait_snapshot = None
        self.notes_pool = None
        self.notes_pending = None
        self.workspace_import = workspace_import
        self.thread_sync = thread_sync
        self.group_sync = group_sync
        self.skills = (meeting_notes, project_progress) if projects else (meeting_notes,)
        sections = []
        can_meet = not binding.sample_capture and (bool(binding.zoom_urls) or show_meeting_help)
        pdf = bool(projects and workspace_import and workspace_import.download_pdf)
        workspace = bool(projects and workspace_import and workspace_import.reader)
        if can_meet:
            sections.append(meeting_notes.guide_section(projects=projects, resident=show_meeting_help,
                                                       shared=binding.team_credit is not None))
        if projects:
            sections.append(project_progress.intake_guide(
                pdf=pdf, workspace=workspace, samples=binding.sample_capture,
            ))
        if self.project_research or self.project_tracker:
            sections.append(project_progress.QUERY_GUIDE)
        self.team_views = {}
        if projects and self.project_tracker:
            try:
                self.team_views = team_skills.load_views()
            except (ValueError, OSError):
                with store.connect(write=True) as db:
                    trace(db, None, "team_skill", "fail", "invalid_catalog", cost=0)
            if self.team_views:
                sections.append(team_skills.guide(self.team_views))
        if self.thread_sync:
            title, body = self.thread_sync.guide
            if self.thread_sync.reader:
                body += ("\n- **补同步**　「补同步线程 序号」" if self.thread_sync.multi else
                         "\n- **补同步**　发「补同步线程」可补读同步范围内可见的消息。")
            sections.append((title, body))
        if self.group_sync:
            sections.append(GROUP_GUIDE)
        meeting_tip = "发获准的 Zoom 链接，主持人允许录制后，我会代听并整理纪要。"
        if binding.team_credit:
            meeting_tip = "发 Zoom 链接，再选项目。主持人允许录制后，我会代听并整理纪要。"
        elif show_meeting_help:
            meeting_tip = "先登记本场代听授权，再发 Zoom 链接。我会在会后发回纪要。"
        if task_mode:
            meeting_tip = "发 Zoom 链接后选项目，在任务线程发「/确认代听」。主持人放行并允许录制后开始代听。"
        self.guidance = PrivateGuidance(
            meeting=meeting_tip if can_meet else None, projects=projects, pdf=pdf, workspace=workspace,
            queries=bool(project_research or project_tracker),
            thread="multi" if thread_sync and thread_sync.multi else bool(thread_sync),
            group=bool(group_sync), views=self.team_views,
        )
        if self.team_views and sum(len(body) + len(title) + 12 for title, body in sections) > 900:
            sections = [(title, "命令后加项目名\n" + " ".join(self.team_views))
                        if title == "项目快捷查询" else
                        (title, re.sub(r"(?m)^- ", "", body)) for title, body in sections]
        self.guide = "\n\n".join([
            f"**{PRIVATE_GUIDE_TITLE}**",
            *(["**第一次使用**\n发「新建项目 Atlas」或「我的项目」。请替换示例名 Atlas。"]
              if projects else []),
            *(f"{n:02}　**{title}**\n{body}" for n, (title, body) in enumerate(sections, 1)),
            "发送「/help」可以再次查看完整指南。",
        ])

        if task_mode:
            self.guide = private_tasks.guide(self)
            for key, (title, tip) in self.guidance.tips.items():
                self.guidance.tips[key] = (title, private_tasks.instructions(tip))

    def step(self) -> bool:
        if private_intent.process(self):
            return True
        computing = self.notes_pending is not None and not self.notes_pending[1].done()
        with self.store.connect(write=True) as db:
            job = db.execute(
                """SELECT * FROM jobs WHERE state='queued'
                   AND (? OR kind!='project_read')
                   AND (? OR kind!='project_file_index')
                   AND (? OR kind!='project_answer')
                   AND (? OR kind!='project_index')
                   AND (NOT ? OR (kind NOT IN ('generate','review')
                                   AND NOT (kind='project_index' AND meeting_id IS NOT NULL)))
                   AND kind NOT IN ('project_thread_refresh','project_thread_minutes','private_intent')
                   ORDER BY CASE WHEN kind IN ('seatalk','recall') THEN -1
                                 WHEN id=? THEN 0
                                 WHEN kind='project_file_index' THEN 2
                                 WHEN kind IN ('project_read','project_index') THEN 3
                                 WHEN kind='project_answer' THEN 4 ELSE 1 END, id LIMIT 1""",
                (self.project_research is not None or self.workspace_import is not None, self.workspace_import is not None,
                 self.project_research is not None or self.project_tracker is not None,
                 self.project_tracker is not None, computing,
                 self.notes_pending[0][0] if self.notes_pending else None),
            ).fetchone()
            if not job:
                return False
            handlers = {
                "seatalk": self._command,
                "recall": self._recall_event,
                "dispatch": self._dispatch,
                "leave": self._leave,
                "generate": self._generate,
                "review": self._review,
                "send": self._send,
                "project_read": self._project_job,
                "project_file_index": self._project_job,
                "project_answer": self._project_job,
                "project_index": self._project_job,
            }
            started = time.monotonic_ns()
            try:
                before = private_tasks.watermark(db) if self.task_mode else None
                state = handlers[job["kind"]](db, job, json.loads(job["payload"])) or "done"
                if self.task_mode:
                    private_tasks.inherit(db, job, before)
            except _NotesPending:
                # The durable job stays queued. Re-check permission, revision and
                # transcript on resume, including after a process restart.
                return True
            if self.notes_pending and self.notes_pending[0][0] == job["id"]:
                self.notes_pending = None
            duration_ms = (time.monotonic_ns() - started) // 1_000_000
            db.execute(
                "UPDATE jobs SET state=?, duration_ms=? WHERE id=?", (state, duration_ms, job["id"])
            )
        return True

    def drain(self):
        while self.step():
            pass

    @staticmethod
    def _meeting(db, meeting_id):
        return db.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()

    @staticmethod
    def _transcript(db, meeting):
        return db.execute(
            "SELECT * FROM transcripts WHERE meeting_id=? AND recording_id=? AND artifact IS NOT NULL",
            (meeting["id"], meeting["recording_id"]),
        ).fetchone()

    def _authorized(self, db, meeting):
        if self.binding.automatic_note_delivery:
            return True
        automatic = db.execute(
            "SELECT value FROM settings WHERE name='automatic_notes'"
        ).fetchone()[0]
        return bool(meeting["authorized"] or automatic)

    def _render_notes(self, meeting):
        note = self.store.load(meeting["notes"])
        segments = self.store.load(note["transcript"])["segments"]
        return pages(note, segments=segments, ended_at=note.get("ended_at") or meeting["ended_at"],
                     task_mode=self.task_mode)

    def _queue_note(self, db, meeting, *, replace_queued=False):
        rendered = self._render_notes(meeting)
        text = rendered[0]
        key = note_job_key("notes", meeting, 1)
        payload = {"text": text, "chat": meeting["chat"], "note_page": 1,
                   "page_count": len(rendered), "layout_version": 3}
        if text.startswith("**") and "**\n\n" in text:
            payload["card_title"] = text[2:].split("**\n\n", 1)[0]
        enqueue(db, key, "send", meeting["id"], payload)
        if replace_queued:
            db.execute("UPDATE jobs SET payload=? WHERE job_key=? AND state IN ('queued','paused')",
                       (encode(payload), key))

    @staticmethod
    def _can_summarize(meeting):
        return meeting["end_reason"] == "host_ended" or (
            meeting["end_reason"] == "user_left" and meeting["leave_requested"] and meeting["limited_recording"]
        )

    def _advance(self, db, meeting_id):
        meeting = self._meeting(db, meeting_id)
        if meeting["closed"] or not self._can_summarize(meeting):
            return
        if not meeting["admitted"] or not self._transcript(db, meeting):
            return
        if not self._authorized(db, meeting):
            trace(db, meeting_id, "note_authorization", "warn", "awaiting_grant")
            return
        if meeting["notes"]:
            if (self.project_tracker and meeting["project_id"]
                    and "archive" not in self.store.load(meeting["notes"])):
                version = meeting["note_revision"]
                enqueue(db, f"project-meeting:{meeting_id}:{version}", "project_index", meeting_id,
                        {"chat": meeting["chat"], "version": version})
            else:
                self._queue_note(db, meeting)
        elif meeting["candidate"]:
            enqueue(db, note_job_key("review", meeting, meeting["attempt"]), "review", meeting_id)
        else:
            enqueue(db, note_job_key("generate", meeting, meeting["attempt"]), "generate", meeting_id)

    def _thread_keys(self, db, project_id):
        sync = self.thread_sync
        if not sync:
            return []
        return [row[0] for row in db.execute(
            """SELECT binding_key FROM project_thread_binding WHERE owner=? AND project_id=?
               AND state IN ('active','paused') AND (? OR thread_id=?) ORDER BY binding_key""",
            (self.binding.sender, project_id, sync.multi, sync.thread_id),
        )]

    def _reply(self, db, job, event, text, meeting_id=None, *, card_title=None, quote_scope=None):
        payload = {"chat": event["chat"], "text": text}
        if quote_scope:
            payload["quote_scope"] = quote_scope
        if card_title:
            payload["card_title"] = card_title
        if text.startswith(("**SeaTalk 线程列表**", "**线程状态**", "请选择一条线程，")) and len(text) > 1400:
            pages = [""]
            for block in text.split("\n\n"):
                if len(pages[-1]) + len(block) + 2 > 1400:
                    pages.append("")
                pages[-1] = (pages[-1] + "\n\n" + block).strip()
            for i, page in enumerate(pages):
                # Confirmation requires delivery of the last page containing the question.
                key = f"reply:{job['job_key']}" if i == len(pages)-1 else f"thread-list:{job['id']}:{i}"
                enqueue(db, key, "send", meeting_id, dict(payload, text=page))
            return
        enqueue(db, f"reply:{job['job_key']}", "send", meeting_id, payload)
        invitations.bind_offer(db, f"reply:{job['job_key']}")

    def _advise(self, db, job, event, advice):
        trace(db, None, "private_guidance", "pass", advice.intent, cost=0)
        text = private_tasks.instructions(advice.text) if self.task_mode else advice.text
        self._reply(db, job, event, text, card_title=advice.title)

    def _command(self, db, job, event):
        if (
            event["chat_type"] != "private"
            or (event["sender"], event["chat"]) != (self.binding.sender, self.binding.chat)
        ):
            trace(db, None, "seatalk_binding", "fail", "unbound_sender_or_chat")
            return
        if self.task_mode:
            event = private_tasks.prepare(self, db, job, event, PRIVATE_SHORTCUTS)
            if event is None:
                return
        if (not event.get("pdf") and "thread_project" not in event
                and event["text"].strip().casefold() in waiting_room.COMMANDS):
            return waiting_room.retry(self, db, job, event)
        ticket = invitations.take_choice(db, self.binding)
        if (self.thread_sync and self.thread_sync.multi and not event.get("pdf")
                and "thread_project" not in event and job["job_key"] == "seatalk:" + event["id"]):
            task = private_tasks.task_for(db, job) if self.task_mode and event.get("dm_thread") else None
            answer = thread_confirmation.answer(self.thread_sync, db, job, event["text"].strip(), dm_task=task)
            if answer is not None:
                self._reply(db, job, event, answer)
                return
        confirmation = None if self.task_mode else invitations.take_confirmation(
            db, self.binding, event["text"].strip(), selecting=bool(ticket))
        if confirmation is not None:
            if isinstance(confirmation, str):
                self._reply(db, job, event, confirmation)
            else:
                self._accept_meeting(db, job, event, confirmation["url"], project_id=confirmation["project_id"])
            return
        if upload := event.get("pdf"):
            if not self.workspace_import or not self.workspace_import.download_pdf:
                trace(db, None, "project_material", "warn", "pdf_uploads_disabled")
                return
            db.execute("INSERT INTO project_uploads VALUES (?, ?, ?)", (event["id"], upload["filename"], upload["path"]))

        text = event["text"].strip()
        command = PRIVATE_SHORTCUTS.get(text, text)
        if project_progress not in self.skills and (
            command in self.binding.zoom_urls or (self.binding.single_meeting and is_personal_room(command))
        ):
            self._accept_meeting(db, job, event, command)
            return
        if command in ("/help", "/会议", "/会议 帮助"):
            if self.intent_model and private_intent.language(db, event) == "en":
                guide = private_tasks.guide(self, True) if self.task_mode else private_intent.english_guide(self)
                self._reply(db, job, event, guide, card_title="Aparecium guide")
                return
            self._reply(db, job, event, self.guide, card_title=PRIVATE_GUIDE_TITLE)
            return
        if self.team_views and command.startswith("/") and not upload:
            name, *arguments = command.split(maxsplit=1)
            if name in self.team_views:
                reply = team_skills.answer(db, self.project_tracker, self.binding.sender,
                                           self.team_views[name], arguments[0] if arguments else "")
                self._reply(db, job, event, reply)
                return
        if self.thread_sync and self.thread_sync.manages(command):
            self._reply(db, job, event, self.thread_sync.command(db, command, event["id"]))
            return
        if self.group_sync and self.group_sync.manages(command):
            self._reply(db, job, event, self.group_sync.command(db, command))
            return
        if self.binding.automatic_note_delivery and re.match(r"/会议\s+(授权纪要|关闭自动纪要)(?:\s|$)", command):
            self._reply(db, job, event, "代听完成后，纪要会自动整理并发回这段私聊。")
            return
        if command == "/会议 关闭自动纪要":
            db.execute("UPDATE settings SET value=0 WHERE name='automatic_notes'")
            trace(db, None, "note_authorization", "pass", "automatic_notes_disabled")
            self._reply(db, job, event, "已关闭常驻纪要授权。单场授权仍有效。")
            return

        match = re.fullmatch(
            r"/会议\s+(状态|纪要|退会|授权纪要|重试纪要)(?:\s+[Mm]?(\d{1,12})(?:\s+(\d{1,9}))?"
            r"|\s+第\s*(\d{1,9})\s*页)?", command,
        )
        if not match or ((match[3] or match[4]) and match[1] != "纪要"):
            if project_progress in self.skills and not command.startswith("/"):
                try:
                    invitation = None if upload or event.get("thread_project") else invitations.parse(text)
                except ValueError as error:
                    trace(db, None, "zoom_intake", "warn", "invalid_fields", cost=0)
                    self._reply(db, job, event, str(error))
                    return
                if not invitation and not event.get("management") and private_intent.intercept(self, db, job, event):
                    return
                result = route_project(db, event, command, self.binding.zoom_urls,
                                       check_meeting=self._meeting_target,
                                       research_enabled=self.project_research is not None,
                                       tracking_enabled=self.project_tracker is not None,
                                       workspace_import=self.workspace_import, thread_sync=self.thread_sync,
                                       group_sync=self.group_sync, guidance=self.guidance, ticket=ticket,
                                       dispatch_policy=invitations.policy(self.binding), invitation=invitation)
                if isinstance(result, Advice):
                    self._advise(db, job, event, result)
                    return
                if isinstance(result, SelectedMeeting):
                    self._accept_meeting(db, job, event, result.url, project_id=result.project_id,
                                         created_project=result.created_project)
                elif result is not None:
                    self._reply(db, job, event, result)
                project_progress.next_choice(db, event)
                return
            advice = self.guidance.reply(command)
            if advice:
                self._advise(db, job, event, advice)
            else:
                self._reply(db, job, event, "请发一条获准的 Zoom 参会链接，或输入 /help 查看用法。")
            return
        action, raw_id, legacy_page, page_text = match.groups()
        if self.task_mode and event.get("dm_thread"):
            task = private_tasks.task_for(db, job)
            meeting = db.execute("""SELECT m.* FROM meetings m JOIN jobs j ON j.job_key='dispatch:'||m.id
                                    JOIN dm_jobs d ON j.id=d.job WHERE d.task=? ORDER BY m.id DESC LIMIT 1""",
                                 (task,)).fetchone()
            if raw_id and meeting and int(raw_id) != meeting["id"]:
                meeting = None
        elif raw_id:
            meeting = self._meeting(db, int(raw_id))
        else:
            meeting = db.execute(
                "SELECT * FROM meetings WHERE sender=? AND chat=? ORDER BY id DESC LIMIT 1",
                (event["sender"], event["chat"]),
            ).fetchone()
        if not meeting or (meeting["sender"], meeting["chat"]) != (event["sender"], event["chat"]):
            self._reply(db, job, event, "这段私聊里还找不到对应的会议。")
            return
        meeting_id = meeting["id"]
        if action == "重试纪要":
            if self.can_reissue_notes(db, meeting):
                self.reissue_notes(db, meeting)
            else:
                self._reply(db, job, event, self._status(db, meeting) + "。", meeting_id)
            return
        if action == "状态":
            text = f"**会议状态**\n\n{self._status(db, meeting)}。"
        elif action == "纪要":
            if not meeting["notes"] or (not meeting["closed"] and not self._authorized(db, meeting)):
                text = self._status(db, meeting) + "。"
            else:
                rendered = self._render_notes(meeting)
                page = int(legacy_page or page_text or 1)
                text = rendered[page - 1] if 1 <= page <= len(rendered) else f"这份纪要共 {len(rendered)} 页。"
        elif action == "授权纪要":
            if meeting["closed"]:
                text = self._status(db, meeting) + "。"
            else:
                db.execute("UPDATE meetings SET authorized=1 WHERE id=?", (meeting_id,))
                trace(db, meeting_id, "note_authorization", "pass", "per_meeting_grant")
                text = "已允许生成这场会议的纪要。"
        else:
            if meeting["closed"] or meeting["end_reason"]:
                text = "当前没有正在代听的会议。"
            elif meeting["leave_requested"]:
                text = self._status(db, meeting) + "。"
            elif meeting["bot_id"] and self.binding.automatic_note_delivery and not self.binding.sample_capture:
                db.execute("UPDATE meetings SET leave_requested=1 WHERE id=?", (meeting_id,))
                waiting_room.cancel_notices(db, meeting_id)
                enqueue(db, f"leave:{meeting_id}", "leave", meeting_id)
                trace(db, meeting_id, "leave", "pass", "private_leave_requested", cost=0)
                return
            else:
                self._close(db, meeting_id, "user_left")
                if meeting["bot_id"]:
                    enqueue(db, f"leave:{meeting_id}", "leave", meeting_id)
                    text = "已请求退出这场会议，并停止整理纪要。"
                else:
                    text = "已取消这场会议的代听。"
        self._reply(db, job, event, text, meeting_id)
        if action == "授权纪要":
            self._advance(db, meeting_id)

    def _project_job(self, db, job, payload):
        quote_scope = None
        if payload["chat"] != self.binding.chat:
            trace(db, None, "project_research", "fail", "recipient_binding_changed")
            return "blocked"
        try:
            if job["kind"] == "project_read":
                if self.workspace_import:
                    text = self.workspace_import.read(db, payload["event_id"], self.binding.sender, self.binding.chat)
                else:
                    text = self.project_research.read(db, payload["event_id"], self.binding.sender)
            elif job["kind"] == "project_file_index":
                text = self.workspace_import.index(db, payload["event_id"], self.binding.sender)
            elif job["kind"] == "project_index":
                if job["meeting_id"] is not None:
                    meeting = self._meeting(db, job["meeting_id"])
                    if (meeting["note_revision"] != payload["version"] or not meeting["notes"]
                            or meeting["sender"] != self.binding.sender or meeting["chat"] != self.binding.chat):
                        return
                    retry = payload.get("archive_retry", False)
                    if (retry or "archive_topics" in payload) and payload.get("project_id") != meeting["project_id"]:
                        return "blocked"
                    if retry and (not meeting["closed"] or not self._authorized(db, meeting)
                                  or not db.execute("SELECT 1 FROM jobs WHERE job_key=? AND state='done'",
                                                    (note_job_key("notes", meeting, 1),)).fetchone()):
                        return "blocked"

                    def interpret(evidence, topics, **kwargs):
                        # Freeze hints before submitting. Concurrent notes must not turn a
                        # completed call into a different request on resume or restart.
                        if "archive_topics" not in payload:
                            payload.update(project_id=meeting["project_id"], archive_topics=topics)
                            db.execute("UPDATE jobs SET payload=? WHERE id=?", (encode(payload), job["id"]))
                            raise _NotesPending
                        return self._notes_call(job, self.project_tracker.model.interpret_project,
                                                evidence, payload["archive_topics"], **kwargs)

                    archive = self.project_tracker.index_meeting(db, meeting, payload["version"], self.binding.sender,
                                                                 retry=retry, run=interpret)
                    if retry:
                        if not archive or not archive["indexed"]:
                            return "blocked"
                        self.project_tracker.save_archive(db, meeting, archive)
                    elif not meeting["closed"]:
                        self.project_tracker.save_archive(db, meeting, archive)
                        self._queue_note(db, self._meeting(db, meeting["id"]))
                    # Old post-delivery jobs can still finish indexing without a second private reply.
                    return
                else:
                    text = self.project_tracker.index_note(db, payload["event_id"], self.binding.sender)
            else:
                scope = (db, payload["project_id"], payload["question"], self.binding.sender)
                if payload.get("plan") and (not self.project_tracker or not (self.intent_model or self.task_mode)):
                    text = "This query has expired. /help · 请重新提问。"
                elif self.project_tracker:
                    keys = self._thread_keys(db, payload["project_id"])
                    cited_threads = set()
                    text = self.project_tracker.answer(*scope, workspace=self.workspace_import is not None,
                                                       thread_keys=keys, cited_threads=cited_threads,
                                                       group_id=self.group_sync.group_id if self.group_sync else None,
                                                       plan=payload.get("plan"), compact=self.task_mode)
                    if cited_threads:
                        quote_scope = {"project_id": payload["project_id"], "keys": sorted(cited_threads)}
                else:
                    text = self.project_research.answer(*scope)
        except PermissionError:
            trace(db, None, "project_research", "fail", "project_scope_changed")
            return "blocked"
        if text:
            self._reply(db, job, payload, text, quote_scope=quote_scope)

    def _meeting_target(self, db, url):
        """Resolve the public alias before queuing a project choice or dispatching."""
        if self.binding.team_credit and url:
            try:
                url = team_invite(url)
            except RoomUnavailable as error:
                trace(db, None, "zoom_personal_room", "warn", "lookup_unavailable", cost=0)
                return url, str(error)
            except ValueError as error:
                trace(db, None, "dispatch_approval", "fail", "invalid_team_invitation")
                return url, str(error)
            return url, self._meeting_blocker(db, url)
        if not is_personal_room(url) or not (self.binding.recall_approval or self.binding.single_meeting):
            return url, self._meeting_blocker(db, url)
        if len(self.binding.zoom_urls) != 1:
            return url, "请先登记本场会议的完整参会链接。"
        approved, = self.binding.zoom_urls
        problem = self._meeting_blocker(db, approved)
        if problem:
            return url, problem
        try:
            destination = urlsplit(resolve_zoom_invitation(url))
        except ValueError as error:
            trace(db, None, "zoom_personal_room", "warn", "personal_room_unresolved")
            return url, str(error)
        registered = urlsplit(approved)
        if destination.path != registered.path:
            trace(db, None, "zoom_personal_room", "fail", "personal_room_not_approved")
            return url, "这个个人会议室与本场登记的会议号不一致。请核对会议邀请后再试。"
        if destination.query and destination.query not in registered.query.split("&"):
            trace(db, None, "zoom_personal_room", "fail", "personal_room_passcode_mismatch")
            return url, "个人会议室的密码与登记的邀请不一致。请用最新的完整参会链接重新登记。"
        trace(db, None, "zoom_personal_room", "pass", "personal_room_matches_approved_meeting")
        return approved, self._meeting_blocker(db, approved)

    def _meeting_blocker(self, db, url):
        if not url:
            trace(db, None, "project_selection", "fail", "multiple_zoom_invitations")
            return "一次只能安排一场代听。请单独发送这场会议的 Zoom 参会链接。"
        if not self.binding.team_credit and url not in self.binding.zoom_urls:
            try:
                invite = urlsplit(zoom_invitation(url))
            except ValueError:
                trace(db, None, "project_selection", "fail", "unsupported_zoom_invitation")
                return "无法识别这条 Zoom 链接。请从会议邀请中复制完整参会链接。"
            trace(db, None, "project_selection", "fail", "zoom_invite_not_in_trial")
            if invite.path.startswith("/my/"):
                return ("已识别 Zoom 个人会议室链接。本场尚未登记代听授权，请联系 Aparecium 管理员登记。"
                        "如果会议有密码，登记时请使用含密码的 /j/ 完整邀请链接。")
            return "这场会议尚未登记代听授权。请联系 Aparecium 管理员登记本场会议，完成后再发一次参会链接。"
        if self.binding.single_meeting and db.execute("SELECT 1 FROM meetings LIMIT 1").fetchone():
            return "这次测试已安排过代听。发送「会议状态」可查看进度。"
        active = db.execute("SELECT id FROM meetings WHERE closed=0").fetchone()
        if active:
            return "上一场会议仍在处理，请等结束后再发新的会议邀请。"
        if self.binding.team_credit:
            _, reason = self.binding.team_credit.quote(url)
            if reason:
                trace(db, None, "dispatch_approval", "fail", reason)
                return TEAM_PROBLEMS[reason] + "。"
        approval = self.binding.recall_approval
        if approval is not None:
            used = db.execute("SELECT 1 FROM meeting_dispatch_approvals WHERE approval_id=?", (approval.id,)).fetchone()
            if used or not approval.allows(url):
                trace(db, None, "dispatch_approval", "fail", "approval_already_used" if used else "approval_expired_or_wrong_link")
                return "这场会议需要重新登记代听授权。确认后可重新发送本场 Zoom 链接。"
        return None

    def _accept_meeting(self, db, job, event, url, *, project_id=None, created_project=False, retry_until=None,
                        confirmed_until=None):
        original = url
        url, problem = self._meeting_target(db, url)
        if project_id and url:
            # A scoped resend also resolves the original unscoped invitation.
            db.execute("DELETE FROM project_pending WHERE owner=? AND chat=? AND content IN (?,?)",
                       (event["sender"], event["chat"], original, url))
        if problem:
            if created_project:
                project = db.execute("SELECT name FROM projects WHERE id=?", (project_id,)).fetchone()
                problem = f"已创建「{detail_text(project['name'])}」。\n\n{problem}"
            self._reply(db, job, event, problem)
            return False
        if self.task_mode and not self.binding.sample_capture and retry_until is None and confirmed_until is None:
            project = db.execute("SELECT * FROM projects WHERE id=? AND owner=?",
                                 (project_id, event["sender"])).fetchone()
            english = private_intent.language(db, event) == "en"
            self._reply(db, job, event, private_tasks.propose(self, db, job, event, project, url, english))
            return False
        approval = self.binding.recall_approval
        meeting_id = db.execute(
            "INSERT INTO meetings(sender, chat, zoom_url, created_at, project_id) VALUES (?, ?, ?, ?, ?)",
            (event["sender"], event["chat"], url, now(), project_id),
        ).lastrowid
        if approval is not None or self.binding.team_credit:
            identifier = approval.id if approval else team_dispatch_id(self._meeting(db, meeting_id))
            db.execute("INSERT INTO meeting_dispatch_approvals(approval_id, meeting_id) VALUES (?,?)",
                       (identifier, meeting_id))
            trace(db, meeting_id, "dispatch_approval", "pass",
                  "one_meeting_approval_reserved" if approval else "allowlisted_private_request")
        trace(db, meeting_id, "accepted", "pass", "configured_private_chat_and_zoom")
        if self.binding.sample_capture:
            detail = "我会整理样例转录，将纪要发回这里并归入项目。"
        elif self.binding.automatic_recording:
            detail = "正在核对 Zoom 自动录制授权。若进入等候室，请主持人放行。"
        elif self.binding.host_approval:
            detail = "请主持人在等候室放行。我入会后会向主持人申请录制。"
        elif self.binding.shop_agent_recording:
            detail = "请主持人在等候室放行。获准录制后，我会静音代听。"
            if self.binding.team_credit:
                seconds, _ = self.binding.team_credit.quote(url)
                detail += f"按当前团队额度，本场预计最多可录制 {seconds // 60} 分钟。"
        else:
            detail = "请主持人放行并允许转录。"
        if project_id:
            project = db.execute("SELECT name FROM projects WHERE id=?", (project_id,)).fetchone()
            label = "已创建项目" if created_project else "项目"
            detail = f"{label}　{detail_text(project['name'])}\n\n{detail}"
            trace(db, meeting_id, "project_selection", "pass", "project_confirmed")
        heading = "已收到样例会议" if self.binding.sample_capture else "已收到这场会议的邀请"
        self._reply(db, job, event, f"**{heading}**\n\n{detail}", meeting_id)
        enqueue(db, f"dispatch:{meeting_id}", "dispatch", meeting_id,
                {"verified_request": team_dispatch_id(self._meeting(db, meeting_id)),
                 **({"retry_until": retry_until} if retry_until is not None else {}),
                 **({"confirmed_until": confirmed_until,
                     "bot_name": private_tasks.dispatch_name(self, db)} if self.task_mode else {})})
        return True

    def _receipt(self, db, job, kind, payload):
        key = job["job_key"]
        saved = self.services.lookup(key)
        if saved is not None:
            trace(db, job["meeting_id"], kind, "pass", "recovered_provider_receipt")
            return saved
        try:
            return self.services.perform(key, kind, payload)
        except TimeoutError:
            saved = self.services.lookup(key)
            trace(
                db, job["meeting_id"], kind, "pass" if saved else "warn",
                "reconciled_after_timeout" if saved else "provider_result_unknown",
            )
            return saved

    def _dispatch(self, db, job, payload):
        meeting = self._meeting(db, job["meeting_id"])
        if meeting["closed"] or meeting["bot_id"]:
            return
        approval_id = db.execute("SELECT approval_id FROM meeting_dispatch_approvals WHERE meeting_id=?",
                                 (meeting["id"],)).fetchone()
        approval = self.binding.recall_approval
        credit = self.binding.team_credit
        identifier = approval_id["approval_id"] if approval_id else None
        if self.services.lookup(job["job_key"]) is None:
            valid = (payload.get("verified_request") == team_dispatch_id(meeting)
                     and meeting["sender"] == self.binding.sender and meeting["chat"] == self.binding.chat
                     and (not meeting["project_id"] or db.execute(
                         "SELECT 1 FROM projects WHERE id=? AND owner=?", (meeting["project_id"], self.binding.sender),
                     ).fetchone()))
            if payload.get("confirmed_until") is not None:
                valid = valid and time.time() < payload["confirmed_until"]
            if "retry_until" in payload:
                valid = valid and credit and time.time() < payload["retry_until"]
            if credit:
                valid = valid and identifier == team_dispatch_id(meeting) and meeting["project_id"]
            elif identifier or approval:
                valid = valid and approval and identifier == approval.id and approval.allows(meeting["zoom_url"])
            else:
                valid = valid and meeting["zoom_url"] in self.binding.zoom_urls
            if not valid:
                if self.services.dispatch_attempted(job["job_key"]):
                    db.execute("UPDATE meetings SET problem='dispatch_unknown' WHERE id=?", (meeting["id"],))
                    trace(db, meeting["id"], "dispatch", "warn", "prior_attempt_needs_reconciliation")
                    return "blocked"
                trace(db, meeting["id"], "dispatch_approval", "fail", "approval_not_valid_at_dispatch")
                if "retry_until" in payload or payload.get("confirmed_until") is not None:
                    db.execute("UPDATE meeting_dispatch_approvals SET usage_complete=1 WHERE meeting_id=?",
                               (meeting["id"],))
                    self._close(db, meeting["id"], "retry_expired" if "retry_until" in payload else "dispatch_approval_expired")
                else:
                    self._close(db, meeting["id"], "dispatch_approval_expired")
                self._notify_recording_block(db, meeting["id"])
                return
        result = self._receipt(db, job, "dispatch", {
            "meeting_id": meeting["id"], "zoom_url": meeting["zoom_url"], "muted": True,
            **({"team_dispatch": identifier} if credit else {}),
            **({"bot_name": payload["bot_name"]} if payload.get("bot_name") else {}),
        })
        if result is None:
            db.execute("UPDATE meetings SET problem='dispatch_unknown' WHERE id=?", (meeting["id"],))
            return "blocked"
        if result.get("problem") in {"zoom_recording_not_authorized", "zoom_recording_unavailable",
                                      "recall_dispatch_rejected", *TEAM_PROBLEMS}:
            db.execute("UPDATE meeting_dispatch_approvals SET usage_complete=1 WHERE meeting_id=?", (meeting["id"],))
            self._close(db, meeting["id"], result["problem"])
            self._notify_recording_block(db, meeting["id"])
            return
        db.execute("UPDATE meetings SET bot_id=? WHERE id=?", (result["bot_id"], meeting["id"]))
        trace(db, meeting["id"], "dispatch", "pass", "muted_bot_dispatched")

    def _leave(self, db, job, payload):
        meeting = self._meeting(db, job["meeting_id"])
        mid = meeting["id"]
        if (meeting["sender"], meeting["chat"]) != (self.binding.sender, self.binding.chat):
            trace(db, mid, "leave", "fail", "recipient_binding_changed")
            return "blocked"
        if meeting["leave_requested"] and meeting["end_reason"]:
            return
        if self._receipt(db, job, "leave", {"bot_id": meeting["bot_id"]}) is None:
            trace(db, mid, "leave", "warn", "leave_not_confirmed")
            if meeting["leave_requested"]:
                enqueue(db, f"leave-warning:{mid}", "send", mid, {
                    "chat": meeting["chat"], "text": "暂未确认退出，代听可能仍在继续。请主持人在 Zoom 中核对 Bot 是否还在会中。",
                })
            return "blocked"
        trace(db, mid, "leave", "pass", "leave_request_accepted")
        if meeting["leave_requested"] and not meeting["closed"]:
            enqueue(db, f"leave-accepted:{mid}", "send", mid, {
                "chat": meeting["chat"], "text": "已请求退出会议。退出后，如有可用发言，我会把截至退出时的纪要发回这里。",
            })

    @staticmethod
    def _close(db, meeting_id, reason):
        db.execute(
            "UPDATE meetings SET closed=1, problem=? WHERE id=?",
            (reason, meeting_id),
        )
        waiting_room.cancel_notices(db, meeting_id)
        trace(db, meeting_id, "meeting_closed", "warn", reason)

    def _recall_event(self, db, job, event):
        meeting = db.execute("SELECT * FROM meetings WHERE bot_id=?", (event["bot_id"],)).fetchone()
        if not meeting:
            trace(db, None, "recall_event", "warn", "unrecognized_bot")
            return
        meeting_id = meeting["id"]
        if meeting["closed"]:
            trace(db, meeting_id, "recall_event", "warn", "meeting_already_closed")
            return

        kind = event["type"]
        if kind in {"admitted", "recording_allowed", "call_ended"}:
            waiting_room.cancel_notices(db, meeting_id)
        if kind == "admitted":
            db.execute("UPDATE meetings SET admitted=1 WHERE id=?", (meeting_id,))
        elif kind == "recording_requested":
            if self.binding.host_approval and not meeting["leave_requested"]:
                enqueue(db, f"recording-requested:{meeting_id}", "send", meeting_id, {
                    "chat": meeting["chat"], "text": "已入会并向主持人申请录制。请主持人在 Zoom 中选择「允许」。",
                })
        elif kind == "recording_allowed":
            recording_id = event["recording_id"]
            if meeting["recording_id"] and meeting["recording_id"] != recording_id:
                trace(db, meeting_id, "recording", "warn", "different_recording")
                return
            db.execute("UPDATE meetings SET recording_id=? WHERE id=?", (recording_id, meeting_id))
            host_trial = self.binding.host_approval or self.binding.shop_agent_recording
            if (host_trial and not meeting["recording_id"] and not meeting["end_reason"]
                    and not meeting["leave_requested"]):
                enqueue(db, f"recording-started:{meeting_id}", "send", meeting_id, {
                    "chat": meeting["chat"], "text": "已开始录制，正在静音代听。",
                })
            failed = db.execute(
                "SELECT 1 FROM transcripts WHERE meeting_id=? AND recording_id=? AND artifact IS NULL",
                (meeting_id, recording_id),
            ).fetchone()
            if failed:
                self._close(db, meeting_id, "transcript_failed")
                self._notify_recording_block(db, meeting_id)
                return
        elif kind == "call_ended":
            reason = event["reason"]
            if meeting["end_reason"] and meeting["end_reason"] != reason:
                self._close(db, meeting_id, "conflicting_end_reason")
                return
            db.execute("UPDATE meetings SET end_reason=?, ended_at=COALESCE(ended_at, ?) WHERE id=?",
                       (reason, event.get("ended_at"), meeting_id))
            if reason == "user_left" and meeting["leave_requested"] and db.execute(
                "SELECT 1 FROM jobs WHERE job_key=? AND kind='leave' AND state IN ('done','blocked')",
                (f"leave:{meeting_id}",),
            ).fetchone():
                db.execute("UPDATE meetings SET limited_recording=1 WHERE id=?", (meeting_id,))
                trace(db, meeting_id, "leave", "pass", "confirmed_early_exit", cost=0)
            elif reason != "host_ended":
                self._close(db, meeting_id, reason)
                if reason == "recording_limit_reached" or meeting["leave_requested"]:
                    self._notify_recording_block(db, meeting_id)
                return
        elif kind == "transcript_ready":
            self._save_transcript(db, meeting_id, event)
        elif kind == "transcript_failed":
            db.execute(
                "INSERT OR IGNORE INTO transcripts(meeting_id, recording_id) VALUES (?, ?)",
                (meeting_id, event["recording_id"]),
            )
            if meeting["recording_id"] == event["recording_id"] and not self._transcript(db, meeting):
                self._close(db, meeting_id, event.get("reason", kind))
                self._notify_recording_block(db, meeting_id)
                return
        else:
            if (kind == "permission_denied" and event.get("reason") == "waiting_room_timeout"
                    and waiting_room.eligible(self, meeting)):
                waiting_room.timeout(db, meeting, event)
            self._close(db, meeting_id, event.get("reason", kind))
            if kind == "permission_denied" and event.get("stop_capture"):
                enqueue(db, f"leave:{meeting_id}", "leave", meeting_id)
            trial_mode = self.binding.automatic_recording or self.binding.host_approval or self.binding.shop_agent_recording
            if (trial_mode or meeting["leave_requested"]) and kind in {"fatal", "permission_denied"}:
                self._notify_recording_block(db, meeting_id)
            return

        trace(db, meeting_id, kind, "pass", "meeting_event_processed")
        self._advance(db, meeting_id)

    def _save_transcript(self, db, meeting_id, event):
        transcript = {
            "meeting": number(meeting_id), "recording_id": event["recording_id"],
            "transcript_id": event["transcript_id"], "segments": redact(event["segments"]),
        }
        if event.get("recording_started_at"):
            transcript["recording_started_at"] = event["recording_started_at"]
        previous = db.execute(
            "SELECT artifact FROM transcripts WHERE meeting_id=? AND recording_id=?",
            (meeting_id, event["recording_id"]),
        ).fetchone()
        if previous and previous["artifact"]:
            if self.store.load(previous["artifact"]) != transcript:
                trace(db, meeting_id, "transcript", "warn", "different_final_transcript")
            return
        artifact = self.store.save(meeting_id, "transcript", transcript)
        db.execute(
            """INSERT INTO transcripts VALUES (?, ?, ?, ?)
               ON CONFLICT(meeting_id, recording_id) DO UPDATE SET
                   transcript_id=excluded.transcript_id, artifact=excluded.artifact""",
            (meeting_id, event["recording_id"], event["transcript_id"], artifact),
        )

    def _prepare_model(self, db, job):
        meeting = self._meeting(db, job["meeting_id"])
        if meeting["closed"]:
            return None, "done"
        if not self._authorized(db, meeting):
            trace(db, meeting["id"], job["kind"], "warn", "awaiting_grant")
            return None, "paused"
        return meeting, None

    def can_reissue_notes(self, db, meeting):
        return bool(
            meeting["admitted"] and self._can_summarize(meeting)
            and self._authorized(db, meeting) and self._transcript(db, meeting)
            and ((meeting["closed"] and meeting["quality"] == "needs_review" and meeting["notes"])
                 or meeting["problem"] == "model_unavailable")
        )

    def reissue_notes(self, db, meeting, *, candidate=None):
        if ((meeting["sender"], meeting["chat"]) != (self.binding.sender, self.binding.chat)
                or not self.can_reissue_notes(db, meeting)):
            raise ValueError("此会议当前不可重新整理。")
        issues = self.store.load(meeting["notes"])["review_issues"] if meeting["notes"] else []
        feedback = [*issues, f"第 {meeting['note_revision'] + 1} 版重新校对，沿用原会议转录。"]
        prepared = None
        if candidate is not None:
            # A corrected draft uses the same evidence and independent review as automatic generation.
            artifact = self._transcript(db, meeting)["artifact"]
            draft, changes, rejected = prepare_draft(candidate, self.store.load(artifact)["segments"])
            if rejected or changes:
                raise ValueError("补发稿仍有未核实的引文或字段。")
            prepared = self.store.save(meeting["id"], "candidate-corrected", {
                "meeting": number(meeting["id"]), **draft, "transcript": artifact,
            })
            trace(db, meeting["id"], "evidence_check", "pass", "corrected_candidate_verified")
        db.execute(
            """UPDATE meetings SET closed=0, notes=NULL, quality=NULL, candidate=?, problem=NULL,
               attempt=1, feedback=?, note_revision=note_revision+1 WHERE id=?""",
            (prepared, encode(feedback), meeting["id"]),
        )
        trace(db, meeting["id"], "note_reissue", "pass", "reprocessed_flagged_note_from_final_transcript")
        self._advance(db, meeting["id"])

    def _notes_call(self, job, method, *args, **kwargs):
        if self.notes_pool is None:
            return method(*args, **kwargs)
        signature = (job["id"], hashlib.sha256(encode([args, kwargs]).encode()).digest())
        if self.notes_pending is None or self.notes_pending[0] != signature:
            self.notes_pending = signature, self.notes_pool.submit(method, *args, **kwargs)
            raise _NotesPending
        return self.notes_pending[1].result()

    def _generate(self, db, job, payload):
        meeting, state = self._prepare_model(db, job)
        if state:
            return state
        transcript = self._transcript(db, meeting)
        segments = self.store.load(transcript["artifact"])["segments"]
        try:
            feedback = json.loads(meeting["feedback"] or "[]")
            revision = {}
            if feedback and isinstance(feedback[-1], dict) and "previous_draft" in feedback[-1]:
                revision = feedback.pop()
            raw = self._notes_call(job, self.notes.generate, segments, feedback, **revision)
            draft, changes, issues = prepare_draft(raw, segments)
            if getattr(self.notes, "brief", False):
                issues.extend(meeting_notes.brief_issues(draft))
        except TimeoutError:
            self._model_blocked(db, job)
            return "blocked"
        except (KeyError, TypeError, ValueError) as error:
            detail = str(error) if isinstance(error, ValueError) else "字段缺失或类型错误"
            issues = [f"纪要校验失败（{detail}）。请复查引用和状态字段。"]
            trace(db, meeting["id"], "generate", "fail", "invalid_candidate", model=self.notes.model, cost=self.notes.cost)
            self._revise_or_publish(db, meeting, transcript, {"title": "", "items": []}, issues)
            return
        for change in changes:
            trace(db, meeting["id"], "evidence_check", "pass" if change == "quote_spacing_restored" else "warn", change)
        if issues:
            trace(db, meeting["id"], "evidence_check", "warn", "unverified_items_excluded")
            if not draft["items"]:
                self._revise_or_publish(db, meeting, transcript, draft, issues)
                return
        artifact = self.store.save(meeting["id"], f"candidate-{meeting['attempt']}", {
            "meeting": number(meeting["id"]), "title": draft["title"], "items": draft["items"],
            "transcript": transcript["artifact"], "evidence_issues": issues,
        })
        db.execute("UPDATE meetings SET candidate=? WHERE id=?", (artifact, meeting["id"]))
        trace(db, meeting["id"], "generate", "pass", "grounded_candidate_saved", model=self.notes.model, cost=self.notes.cost)
        self._advance(db, meeting["id"])

    def _review(self, db, job, payload):
        meeting, state = self._prepare_model(db, job)
        if state:
            return state
        transcript = self._transcript(db, meeting)
        segments = self.store.load(transcript["artifact"])["segments"]
        candidate = self.store.load(meeting["candidate"])
        draft = {"title": candidate.get("title", ""), "items": candidate["items"]}
        try:
            result = self._notes_call(job, self.notes.review, segments, draft)
            assessment = assess(result, segments, draft, candidate.get("evidence_issues", []))
            issues = assessment.blocking
        except TimeoutError:
            self._model_blocked(db, job)
            return "blocked"
        trace(
            db, meeting["id"], "review", "warn" if issues else "pass",
            "needs_correction" if issues else "item_pending" if assessment.pending else "review_passed",
            model=self.notes.model, cost=self.notes.cost,
        )
        self._revise_or_publish(db, meeting, transcript, draft, issues, assessment)

    def _model_blocked(self, db, job):
        meeting_id = job["meeting_id"]
        trace(db, meeting_id, job["kind"], "warn", "model_result_unavailable", model=self.notes.model)
        db.execute("UPDATE meetings SET problem='model_unavailable' WHERE id=?", (meeting_id,))

    def _notify_recording_block(self, db, meeting_id):
        meeting = self._meeting(db, meeting_id)
        payload = {"chat": meeting["chat"], "text": self._status(db, meeting) + "。"}
        if self.binding.team_credit and waiting_room.offer_deadline(db, meeting):
            payload["retry_offer"] = True
        enqueue(db, f"recording-block:{meeting_id}", "send", meeting_id, payload)

    def _revise_or_publish(self, db, meeting, transcript, draft, issues, assessment=None):
        meeting_id = meeting["id"]
        if issues and meeting["attempt"] == 1:
            # Keep the corrections requested on a manual retry through its review cycle.
            previous = json.loads(meeting["feedback"] or "[]")
            if draft["items"] and getattr(self.notes, "brief", False):
                issues = [*issues, {"previous_draft": draft}]
            db.execute(
                "UPDATE meetings SET attempt=2, candidate=NULL, feedback=? WHERE id=?",
                (encode([*previous, *issues]), meeting_id),
            )
        else:
            quality = "needs_review" if issues else "reviewed"
            note = {
                "schema_version": 2, "meeting": number(meeting_id), "quality": quality,
                "title": draft["title"], "ended_at": meeting["ended_at"], "items": draft["items"],
                "limited_recording": bool(meeting["limited_recording"]),
                "transcript": transcript["artifact"], "review_issues": issues,
            }
            if meeting["end_reason"] == "user_left":
                note["early_exit"] = True
            if assessment:
                assessment.apply(note)
            if getattr(self.notes, "brief", False):
                note["format"] = "brief"
            if meeting["project_id"]:
                note["project_id"] = meeting["project_id"]
            if meeting["note_revision"] > 1:
                note["note_revision"] = meeting["note_revision"]
            artifact = self.store.save(meeting_id, "notes-v2", note)
            db.execute("UPDATE meetings SET notes=?, quality=? WHERE id=?", (artifact, quality, meeting_id))
            trace(db, meeting_id, "note_saved", "warn" if issues else "pass", quality)
        self._advance(db, meeting_id)

    def _send(self, db, job, payload):
        if job["job_key"].startswith("reply:project-meeting:"):
            # A legacy archive digest queued before an upgrade is not a second set of minutes.
            trace(db, job["meeting_id"], "delivery", "pass", "legacy_meeting_digest_suppressed")
            return
        meeting_id = job["meeting_id"]
        meeting = self._meeting(db, meeting_id) if meeting_id is not None else None
        if payload["chat"] != self.binding.chat or (
            meeting and (meeting["sender"], meeting["chat"]) != (self.binding.sender, self.binding.chat)
        ):
            trace(db, meeting_id, "delivery", "fail", "recipient_binding_changed")
            return "blocked"
        if (meeting and (meeting["closed"] or meeting["end_reason"])
                and job["job_key"].startswith(("leave-accepted:", "leave-warning:"))):
            return "blocked"
        if (meeting and meeting["leave_requested"]
                and job["job_key"].startswith(("recording-started:", "recording-requested:"))):
            return "blocked"
        if "wait_until" in payload:
            rejected = waiting_room.notice_guard(self, meeting, job, payload)
            if rejected:
                return rejected
        if payload.get("retry_offer"):
            if db.execute("SELECT 1 FROM meetings WHERE id>?", (meeting_id,)).fetchone():
                return "blocked"
            if self.binding.team_credit and waiting_room.offer_deadline(db, meeting):
                payload["text"] += ("\n\n如果会议仍在进行，请先确认主持人可以放行。超时后 10 分钟内发送「重试入会」，"
                                    "我会沿用原会议和项目，再申请一次入会。等待期间会消耗团队额度。")
            else:
                payload.pop("retry_offer")
                payload["text"] += "\n\n如需再次代听，请重新发送完整邀请链接。"
        if payload.get("pending_event") and not db.execute(
            "SELECT 1 FROM project_pending WHERE event_id=? AND owner=? AND chat=?",
            (payload["pending_event"], self.binding.sender, self.binding.chat),
        ).fetchone():
            return
        quote = payload.get("quote_scope")
        if quote and not set(quote["keys"]).issubset(self._thread_keys(db, quote["project_id"])):
            trace(db, None, "seatalk_thread", "warn", "thread_quote_scope_changed")
            return "blocked"
        scope = payload.get("thread_minutes_scope")
        if scope:
            sync = self.thread_sync
            root = scope.get("thread_id", sync.thread_id if sync else None)
            if (not sync or not (sync.multi or root == sync.thread_id)
                    or not thread_minutes.still_available(db, self.binding.sender, scope["project_id"], root,
                                                          scope["binding_key"], scope["versions"])):
                trace(db, None, "thread_minutes", "warn", "thread_digest_delivery_scope_changed")
                return "blocked"
        if payload.get("note_page"):
            if meeting["closed"]:
                return
            if not self._authorized(db, meeting):
                trace(db, meeting_id, "delivery", "warn", "awaiting_grant")
                return "paused"
            if (payload.get("layout_version") != 3 and payload["note_page"] == 1 and meeting["notes"]
                    and self.services.lookup(job["job_key"]) is None):
                self._queue_note(db, meeting, replace_queued=True)
                payload = json.loads(db.execute("SELECT payload FROM jobs WHERE id=?", (job["id"],)).fetchone()[0])
            if payload["note_page"] > 1 and self.services.lookup(
                note_job_key("notes", meeting, payload["note_page"] - 1)
            ) is None:
                return "blocked"
        message = payload["text"]
        if (payload.get("card_title") == PRIVATE_GUIDE_TITLE or message.startswith(PRIVATE_GUIDE_TITLE)
                or (message.startswith("会议代听（") and "<编号>" in message)):
            message = self.guide
            payload = {**payload, "card_title": PRIVATE_GUIDE_TITLE}
        payload = {**payload, "text": private_text(message) or "发送 /help 可查看用法。"}
        if self.task_mode:
            payload = private_tasks.delivery(self, db, job, payload)
            if payload is None:
                return "blocked"
        sent = self._receipt(db, job, "send", payload)
        if sent and self.task_mode:
            private_tasks.offered(db, job, payload)
        if sent is None:
            trace(db, meeting_id, "delivery", "warn", "result_unknown")
            if payload.get("note_page"):
                db.execute("UPDATE meetings SET problem='delivery_unknown' WHERE id=?", (meeting_id,))
            return "blocked"
        if payload.get("retry_offer"):
            db.execute("UPDATE meeting_waiting SET offered_at=? WHERE meeting_id=?", (int(time.time()), meeting_id))
        if payload.get("note_page") and (payload.get("layout_version") == 3
                                        or payload["note_page"] == payload["page_count"]):
            db.execute("UPDATE meetings SET closed=1 WHERE id=?", (meeting_id,))
            trace(db, meeting_id, "delivery", "pass", "delivered_to_origin_chat")
            if self.project_tracker and meeting["project_id"]:
                version = meeting["note_revision"]
                archive = self.store.load(meeting["notes"]).get("archive")
                if archive is None:
                    enqueue(db, f"project-meeting:{meeting_id}:{version}", "project_index", meeting_id,
                            {"chat": meeting["chat"], "version": version})
                elif archive.get("retry_timeout"):
                    enqueue(db, f"archive-retry:{meeting_id}:{version}", "project_index", meeting_id,
                            {"chat": meeting["chat"], "version": version, "archive_retry": True,
                             "project_id": meeting["project_id"]})

    def _status(self, db, meeting):
        if meeting["leave_requested"] and not meeting["end_reason"] and not meeting["closed"]:
            if db.execute("SELECT 1 FROM jobs WHERE job_key=? AND state='blocked'",
                          (f"leave:{meeting['id']}",)).fetchone():
                return "暂未确认退出，代听可能仍在继续。请主持人在 Zoom 中核对 Bot 是否还在会中"
            return "已请求退出，正在等待 Zoom 确认。如有可用发言，退出后会自动整理纪要"
        if meeting["problem"] == "user_left":
            if not meeting["bot_id"]:
                return "已取消这场会议的代听"
            confirmed = db.execute("SELECT 1 FROM trace WHERE meeting_id=? AND stage='leave' AND outcome='pass'",
                                   (meeting["id"],)).fetchone()
            return "已退出这场会议" if confirmed else "已请求退出会议，等待 Zoom 确认"
        prefix = "/" if self.task_mode else ""
        problems = {
            **TEAM_PROBLEMS,
            "removed": "主持人已将我移出会议",
            "permission_denied": "这场会议未允许录制，无法生成纪要", "fatal": "这场会议未能完成代听",
            "meeting_requires_sign_in": "Zoom 要求登录，我未能加入这场会议",
            "ended_unknown": "未能确认退会原因，无法整理纪要",
            "recording_limit_reached": "已达到本场录制时长上限，我已退出会议，未生成完整纪要",
            "conflicting_end_reason": "会议结束信息存在冲突，需要核对",
            "transcript_failed": "未能取得完整的会议转录，暂时无法提供纪要",
            EMPTY_TRANSCRIPT: "录制已结束，但转录服务没有返回有效发言，无法生成纪要",
            "dispatch_unknown": "还无法确认是否成功安排代听",
            "recall_dispatch_rejected": "Recall 拒绝了派会请求。请核对会议链接和 Recall 配置",
            "dispatch_approval_expired": "派会前本场联调授权已失效，需要重新确认后再发起代听",
            "delivery_unknown": f"无法确认纪要是否送达，你可以发送「{prefix}查看纪要」",
            "model_unavailable": f"会议转录已保存。发送「{prefix}重试纪要」可以重新整理",
            "zoom_recording_not_authorized": "Zoom 未授权本场自动录制，因此本场未安排代听。请核对主持人的授权和录制设置",
            "zoom_recording_unavailable": "暂时无法核对 Zoom 的录制权限，因此本场未安排代听",
            "zoom_recording_token_rejected": "Zoom 未确认本场录制权限，已停止代听",
            "recording_approval_unverified": "无法核实主持人已批准录制，未生成纪要",
            "recording_request_rejected": "Zoom 未受理录制申请，请主持人核对本场是否允许申请录制",
            "recording_start_rejected": "主持人已批准，但录制未能开始，未生成纪要",
            "recording_not_started": "本场录制未能开始，未取得转录",
            "recording_not_started_timeout": "入会后等待录制开始超时，未取得转录",
            "retry_expired": "重试已失效，请重新发送本场完整邀请链接",
            "waiting_room_timeout": "在等候室等待主持人放行超时，已退出本场代听",
            "left_before_recording": "已退出会议。退出前没有开始录制，无法生成纪要",
            "trial_time_limit": "代听已到本次测试时限，未生成纪要",
            AUTO_RECORDING_CHECK_FAILED: "无法确认本场自动录制权限，已停止整理纪要",
        }
        if meeting["problem"]:
            return problems.get(meeting["problem"], "这场会议的代听结果仍需核对")
        if meeting["closed"] and meeting["notes"]:
            if meeting["quality"] == "needs_review":
                return "已回传待复核稿"
            return "已回传截至退出时的纪要" if meeting["end_reason"] == "user_left" else "纪要已回传"
        if self._can_summarize(meeting):
            if not meeting["admitted"] or not self._transcript(db, meeting):
                if meeting["end_reason"] == "user_left":
                    return "已提前退出，正在等待退出前的转录"
                return "主持人已结束会议，正在等待可用于整理纪要的转录"
            if not self._authorized(db, meeting):
                return "等待授权生成纪要"
            return "纪要已整理，正在发送" if meeting["notes"] else "正在整理并核对纪要"
        if meeting["admitted"]:
            if self.binding.host_approval and not meeting["recording_id"]:
                return "已入会，正在等待主持人批准录制或确认录制开始"
            return "静音代听中" if meeting["recording_id"] else "已入会，等待转录许可"
        return "正在等待主持人放行" if meeting["bot_id"] else "正在安排加入会议"
