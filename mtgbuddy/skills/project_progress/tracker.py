"""Persist sourced project statements and derive the current view."""
import json
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ...storage import encode, trace
from ..meeting_notes import _source_span, detail_text, redact
from . import _HISTORY_QUERY, _OTHER_LINK, _ZOOM_LINK, workspace_counts


KINDS = ("decision", "position", "confirmation", "proposal", "risk", "task", "task_update")
SECTION_TITLES = {
    "decisions": "结论与分歧", "risks": "风险记录", "tasks": "待办", "history": "历史安排",
}
STATUSES = ("待执行", "进行中", "已完成", "受阻", "待确认")
_FINAL = re.compile(r"我.{0,10}(?:与|和|同).{1,32}(?:确认|达成一致)|(?:双方|各方).{0,16}(?:确认|达成一致)")
_UNCERTAIN = re.compile(
    r"(?:还没|未)(?:和[^，。]{1,12})?(?:正式|最终|共同)?确认|未达成一致|尚待确认|拟确认|希望确认|只是建议|确认一下"
)
_TENTATIVE = re.compile(r"^(?:备选[：:]|我建议|我们建议|建议|可以考虑|计划提议)")
_FILE_DECISION = re.compile(r"已确认|正式确认|发布决定|最终决定|双方(?:已)?确认|已达成一致|以本版为准")
_REPLACES = re.compile(r"改为|调整为|取代|替代|取消原|以本版为准")
_INCOMPLETE = re.compile(r"还没|尚未|未(?:通过|完成|验收)|待(?:完成|验收|验证)|第一轮|部分完成")
_SCHEDULE = re.compile(r"发布|灰度|上线")
_STAGE = re.compile(r"首批|首期|第[一二三四五六七八九十\d]+(?:批|期|轮)|[一二三四五六七八九十\d]+期")
_TIMING_SUFFIX = re.compile(r"(?:发布|上线)?(?:安排|时间|排期|计划|窗口|日期)$")
_RELEASE_TIME = re.compile(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日(?:\(周[一二三四五六日天]\)|周[一二三四五六日天])?(\d{1,2}):(\d{2})")
_GENERIC_TIMING = set(
    head + tail for head in ("发布", "上线", "灰度", "灰度发布", "灰度上线")
    for tail in ("安排", "时间", "排期", "计划", "窗口", "日期")
)
_LOCAL = ZoneInfo("Asia/Shanghai")


def _fold(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def _text(raw):
    return redact([{"text": raw, "speaker": ""}])[0]["text"]


def _timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _format_time(value):
    if not value:
        return "时间待核对"
    date = _timestamp(value).astimezone(_LOCAL)
    return f"{date.month} 月 {date.day} 日 {date:%H:%M}"


def _at(entry):
    label = _format_time(entry["at"])
    return label if not entry.get("end_time_only") else f"会议结束 {label}"


def _source(entry):
    anchor = f" · {entry['anchor']}" if entry["anchor"] else ""
    if entry["kind"] == "thread":
        # Old snapshots may contain an account-wide slot. Keep only the edit marker.
        anchor = " · 已编辑" if entry["anchor"].endswith("已编辑") else ""
        sent = _timestamp(entry["at"]).astimezone(_LOCAL)
        return f"{sent:%Y-%m-%d %H:%M:%S}（北京时间） · {detail_text(entry['speaker'])} · SeaTalk 线程{anchor}"
    if entry["kind"] == "group":
        sent = _timestamp(entry["at"]).astimezone(_LOCAL)
        return f"{sent:%Y-%m-%d %H:%M:%S}（北京时间） · {detail_text(entry['speaker'])} · {detail_text(entry['title'])}{anchor}"
    if entry["kind"] in ("doc", "sheet", "pdf"):
        when = f"{entry.get('time_label', '文件更新')} {_at(entry)}" if entry["at"] else "文件更新时间待核对"
        location = detail_text(entry["title"] + anchor)
        author = detail_text(entry["speaker"]) if entry["speaker"] else "作者待核对"
        return f"{location} · {when} · {author}"
    return f"{_at(entry)} · {detail_text(entry['speaker'])} · {detail_text(entry['title'])}{anchor}"


def _citation(item):
    entry = item["origin"]
    citation = f"  - {_source(entry)}"
    quote = f"「{detail_text(item['quote'])}」"
    if entry.get("url"):
        if entry["kind"] == "thread":
            if entry.get("thread_root_link"):
                label = "打开原线程"
            else:
                label = "原消息（当前内容）" if entry.get("historical") else "原消息"
        elif entry["kind"] == "group":
            label = "打开原群聊"
        else:
            label = "当前文件" if entry.get("historical") else "原文件"
        return f"{citation}\n    {quote}\n    {label}　{entry['url']}"
    if entry["kind"] == "pdf":
        return f"{citation}\n    {quote}"
    return citation + quote


def _order(item):
    source = item["origin"]
    when = _timestamp(source["at"]) or datetime.min.replace(tzinfo=timezone.utc)
    return when, source["offset"], item["source_key"], item["version"]


def _value_key(raw):
    value = _fold(raw)
    times = _RELEASE_TIME.findall(value)
    if len(times) == 1:
        year, month, day, hour, minute = times[0]
        return (year, int(month), int(day), int(hour), int(minute))
    return re.sub(r"(?<=日)(?:\(周[一二三四五六日天]\)|周[一二三四五六日天])", "", value)


def _validate(result, evidence, quality, *, thread_digest=False):
    if not isinstance(result, list) or len(result) > 100:
        raise ValueError("invalid project statements")
    checked = []
    for raw in result:
        kind, topic, text = raw["kind"], raw["topic"], raw["text"]
        ref, quote = raw["source"], raw["quote"]
        owner, due, status, value = (raw.get(field) for field in ("owner", "due", "status", "value"))
        allowed = (*KINDS, "info", "context") if thread_digest and evidence.get(ref, {}).get("kind") == "thread" else KINDS
        if kind not in allowed or not all(isinstance(v, str) and v.strip() for v in (topic, text, quote)):
            raise ValueError("invalid project statement")
        if len(topic) > 80 or len(text) > 400 or ref not in evidence:
            raise ValueError("invalid project evidence")
        origin = evidence[ref]
        if quote not in origin["text"]:
            span = _source_span(quote, origin["text"]) if origin["kind"] == "meeting" else None
            if not span:
                raise ValueError("invalid project evidence")
            quote = span
        speaker_name = origin["speaker"].split(" · ", 1)[0]
        if origin["kind"] == "meeting" and owner == speaker_name and re.fullmatch(r"发言人\s*\d+|发言者待核对", speaker_name):
            owner = None
        self_assignment = origin["kind"] == "meeting" and owner == speaker_name and re.search(r"我来|我负责|由我", quote)
        for field in (None if self_assignment else owner, due, value):
            if field is not None and (not isinstance(field, str) or not field.strip() or _fold(field) not in _fold(quote)):
                raise ValueError("unsupported metadata in project statement")
        if status is not None and status not in STATUSES:
            raise ValueError("invalid project action status")
        if status == "已完成" and _INCOMPLETE.search(quote):
            status, text = "进行中", quote
        if kind in ("decision", "position", "confirmation") and not value:
            raise ValueError("decision or position needs a value from the quote")
        if kind == "confirmation" and (
            origin["kind"] != "note" or not _FINAL.search(quote) or _UNCERTAIN.search(quote)
        ):
            kind, text = "proposal", quote
        elif kind == "decision" and origin["kind"] == "note":
            # A private observation can become a decision through the explicit confirmation rule.
            kind, text = "proposal", quote
        elif kind == "decision" and _TENTATIVE.search(quote):
            kind, text = "proposal", quote
        elif kind == "decision" and _UNCERTAIN.search(quote):
            kind, text = "position", quote
        elif kind == "decision" and origin["kind"] in ("doc", "sheet", "pdf", "thread"):
            if _TENTATIVE.search(origin["text"]):
                kind, text = "proposal", quote
            elif not _FILE_DECISION.search(quote) or _UNCERTAIN.search(origin["text"]):
                kind, text = "position", quote
        if (quality != "reviewed" or origin.get("pending")) and kind in (
            "decision", "position", "task", "task_update"
        ):
            kind = "proposal"
        checked.append({"kind": kind, "topic": topic.strip(), "text": text.strip(), "source": ref, "quote": quote,
                        "owner": owner, "due": due, "status": status, "value": value})
    return checked


class ProjectTracker:
    def __init__(self, store, model, *, owner_label="RJ"):
        self.store = store
        self.model = model
        self.owner_label = owner_label

    def index_note(self, db, event_id, owner):
        row = db.execute(
            """SELECT m.*, p.name FROM project_materials AS m JOIN projects AS p ON p.id=m.project_id
               WHERE m.event_id=? AND m.kind='note' AND p.owner=?""", (event_id, owner),
        ).fetchone()
        if not row:
            raise PermissionError("note is outside the project scope")
        # A quoted meeting invitation stays local. Keep its credentials out of model evidence.
        content = _OTHER_LINK.sub(lambda m: "[Zoom 链接]" if _ZOOM_LINK.match(m[0]) else m[0], row["content"])
        evidence = {"1": {"title": "私聊备注", "kind": "note", "speaker": self.owner_label,
                          "at": row["received_at"], "anchor": "", "offset": 0, "text": _text(content)}}
        english = bool(re.match(r"(?:note[:：]|don['’]t join,|(?:just )?save this as a note\b)", content, re.I))
        return self._index(db, row["project_id"], row["name"], f"note:{event_id}", 1, evidence, "reviewed",
                           accepted="Note saved." if english else "已记录这条备注。", english=english)

    def index_meeting(self, db, meeting, version, owner, *, retry=False, run=None):
        project = self._project(db, meeting["project_id"], owner)
        # A late indexing job must not overwrite a newer published edition.
        if meeting["note_revision"] != version or not meeting["notes"]:
            return None
        note = self.store.load(meeting["notes"])
        transcript = self.store.load(note["transcript"])
        started = _timestamp(transcript.get("recording_started_at"))
        evidence = {}
        pending = {ref["segment_id"] for item in note["items"] if item.get("pending")
                   for ref in [item, *item.get("support", [])]}
        pending.update(issue["segment_id"] for issue in note.get("review_findings", [])
                       if issue["kind"] == "uncertain")
        for index, segment in enumerate(transcript["segments"], 1):
            seconds = segment["start_ms"] // 1000
            at = (started + timedelta(milliseconds=segment["start_ms"])).isoformat() if started else meeting["ended_at"]
            evidence[str(index)] = {"title": note["title"] or "Zoom 会议纪要", "kind": "meeting",
                                    "speaker": segment["speaker"], "at": at, "offset": segment["start_ms"],
                                    "end_time_only": not started and bool(at),
                                    "anchor": f"录制 {seconds // 60:02}:{seconds % 60:02}", "text": segment["text"]}
            if pending and segment["id"] in pending:
                evidence[str(index)]["pending"] = True
                evidence[str(index)]["title"] += " · 待确认"
        quality = "partial" if note.get("limited_recording") else note["quality"]
        if quality != "reviewed":
            for entry in evidence.values():
                entry["title"] += " · " + ("片段纪要" if quality == "partial" else "待复核纪要")
        source_key = f"meeting:{meeting['id']}"
        if retry:
            if not meeting["closed"] or meeting["sender"] != owner or meeting["chat"] != owner:
                raise PermissionError("archive retry requires the original private chat")
            failed = db.execute(
                """SELECT evidence FROM project_sources WHERE project_id=? AND source_key=? AND version=?
                   AND state='failed' AND fingerprint IS NULL""", (project["id"], source_key, version),
            ).fetchone()
            if not failed or json.loads(failed["evidence"]) != evidence:
                return None
        timed_out = self._index(db, project["id"], project["name"], source_key, version, evidence, quality,
                                accepted="", meeting_id=meeting["id"], retry_meeting=retry, run=run)
        row = db.execute("SELECT state,statements FROM project_sources WHERE project_id=? AND source_key=? AND version=?",
                         (project["id"], source_key, version)).fetchone()
        topics = {item["topic"] for item in json.loads(row["statements"])}
        decisions = _decisions(self._statements(db, project["id"]))
        conflict = any(topic in topics and _conflict(positions) for topic, (_, positions) in decisions.items())
        result = {"project": project["name"], "indexed": row["state"] == "indexed", "conflict": conflict}
        if timed_out and not retry:
            result["retry_timeout"] = True
        return result

    def save_archive(self, db, meeting, archive):
        note = self.store.load(meeting["notes"])
        note["archive"] = archive
        saved = self.store.save(meeting["id"], "notes-v2", note)
        db.execute("UPDATE meetings SET notes=? WHERE id=?", (saved, meeting["id"]))

    @staticmethod
    def _project(db, project_id, owner):
        row = db.execute("SELECT id, name FROM projects WHERE id=? AND owner=?", (project_id, owner)).fetchone()
        if not row:
            raise PermissionError("query is outside the project scope")
        return row

    @staticmethod
    def _statements(db, project_id):
        result = []
        for row in _available_sources(db, project_id):
            evidence = json.loads(row["evidence"])
            for item in json.loads(row["statements"]):
                result.append({**item, "origin": evidence[item["source"]],
                               "source_key": row["source_key"], "version": row["version"]})
        return sorted(result, key=_order)

    def _index(self, db, project_id, name, source_key, version, evidence, quality, *, accepted, meeting_id=None,
               fingerprint=None, english=False, retry_meeting=False, run=None):
        if not retry_meeting and db.execute(
            "SELECT 1 FROM project_sources WHERE project_id=? AND source_key=? AND version=?",
            (project_id, source_key, version),
        ).fetchone():
            return None
        prior = self._statements(db, project_id)
        topics = list(dict.fromkeys(item["topic"] for item in prior))
        try:
            model_evidence = {ref: {key: value for key, value in entry.items() if key != "url"}
                              for ref, entry in evidence.items()}
            retry = {"attempt": [project_id, source_key, version]} if fingerprint is not None else {}
            if retry_meeting:
                retry = {"attempt": ["meeting-archive-retry", project_id, source_key, version]}
            interpret = run or self.model.interpret_project
            statements = _validate(interpret(model_evidence, topics, **retry), evidence, quality)
            state, outcome, reason = "indexed", "pass", "project_evidence_checked"
        except TimeoutError as error:
            statements = []
            reason = "project_codex_timeout" if str(error) == "codex_timeout" else "project_interpretation_unavailable"
            state, outcome = "failed", "warn"
        except (KeyError, TypeError, ValueError):
            statements = []
            state, outcome, reason = "failed", "warn", "project_invalid_evidence"
        if retry_meeting:
            if state == "indexed":
                updated = db.execute(
                    """UPDATE project_sources SET state='indexed',statements=?
                       WHERE project_id=? AND source_key=? AND version=? AND state='failed'""",
                    (encode(statements), project_id, source_key, version),
                )
                if updated.rowcount != 1:
                    raise ValueError("archive changed during retry")
                reason = "project_archive_recovered"
        else:
            db.execute(
                """INSERT INTO project_sources(project_id,source_key,version,state,evidence,statements,fingerprint)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (project_id, source_key, version, state, encode(evidence), encode(statements), fingerprint),
            )
        trace(db, meeting_id, "project_index", outcome, reason, model=self.model.model,
              cost=getattr(self.model, "cost", None))
        heading = f"**{detail_text(name)}｜{'Project archive' if english else '项目归档'}**"
        if state == "failed":
            if meeting_id is not None:
                return reason == "project_codex_timeout"
            if english:
                return f"{heading}\n\nNote saved. I couldn't update project progress yet."
            return f"{heading}\n\n原文已保留，暂时无法整理到项目进展。"
        earlier = _decisions(prior)
        if fingerprint is not None:
            db.execute("DELETE FROM project_unavailable_files WHERE project_id=? AND source_key=?",
                       (project_id, source_key))
        current = _decisions(self._statements(db, project_id))
        lines = [heading, accepted]
        for topic, (decision, positions) in current.items():
            old_decision, old_positions = earlier.get(topic, (None, []))
            if _conflict(positions) and _positions_key(positions) != _positions_key(old_positions):
                lines.append(f"Conflicting sources for {detail_text(topic)}. Confirmation needed." if english
                             else f"「{detail_text(topic)}」出现不同口径，最终结论待确认。")
                trace(db, meeting_id, "project_decision", "warn", "unresolved_incompatible_positions")
            elif decision and decision != old_decision:
                lines.append(detail_text(decision["text"]))
                if decision["kind"] == "confirmation":
                    lines.append("Earlier decisions are available in the project history." if english
                                 else f"依据 {self.owner_label} 的确认记录。原安排保留在项目历史。")
                trace(db, meeting_id, "project_decision", "pass",
                      "explicit_owner_confirmation" if decision["kind"] == "confirmation" else "source_decision")
        if meeting_id is not None:
            return None
        for statement in statements:
            if statement["kind"] in ("risk", "proposal", "task_update"):
                label = statement["kind"].replace("_", " ").title() if english else _KIND_LABEL[statement["kind"]]
                lines.append(f"{label}　{detail_text(_display(statement))}")
        return "\n\n".join(lines)

    def project_view(self, db, project_id, owner, sections):
        self._project(db, project_id, owner)
        records = self._statements(db, project_id)
        if not records:
            return "目前没有可核对的项目进展。可以先添加会议纪要或备注。"
        render = {
            "decisions": lambda: "\n\n".join(_decision_lines(_decisions(records))) or "暂无可核对的决定。",
            "risks": lambda: "\n\n".join(_citation(r) for r in records if r["kind"] == "risk") or "暂无风险记录。",
            "tasks": lambda: _tasks(records),
            "history": lambda: _history(records),
        }
        return "\n\n".join(f"**{SECTION_TITLES[key]}**\n{render[key]()}" for key in sections)

    def answer(self, db, project_id, question, owner, *, workspace=False, thread_keys=(),
               cited_threads=None, group_id=None, plan=None, compact=False):
        project = self._project(db, project_id, owner)
        section = plan["section"] if plan else None
        en = bool(plan and plan["locale"] == "en")
        records = self._statements(db, project_id)
        failed = db.execute(
            """SELECT COUNT(*) FROM project_sources AS s WHERE s.project_id=? AND s.state='failed'
               AND s.fingerprint IS NULL
               AND s.version=(SELECT MAX(v.version) FROM project_sources AS v WHERE
                              v.project_id=s.project_id AND v.source_key=s.source_key)""", (project_id,),
        ).fetchone()[0]
        heading = f"**{detail_text(project['name'])}｜{'Project update' if en else '项目进展'}**"
        workspace_scope = ""
        if workspace:
            files = sum(row["fingerprint"] is not None for row in _available_sources(db, project_id))
            total, tried, failures = workspace_counts(db, project_id)
            workspace_scope = f"可用文件 {files} 份，待处理 {total - tried} 份，最近一次读取或整理失败 {failures} 份。"
        if (section in ("quote", "historical_quote") if plan else "原话" in question or "原文" in question):
            group = db.execute(
                """SELECT binding_key FROM project_group_binding WHERE owner=? AND project_id=? AND group_id=?
                   AND state IN ('active','paused')""", (owner, project_id, group_id),
            ).fetchone() if group_id else None
            history = (workspace or bool(thread_keys) or bool(group)) and (
                section == "historical_quote" if plan else "历史原文" in question)
            prefixes = tuple(f"seatalk-thread:{key}:" for key in thread_keys)
            if group:
                prefixes += (f"seatalk-group:{group['binding_key']}:",)
            entries = _material_quotes(db, project_id, history=history, workspace=workspace, chat_prefixes=prefixes)
            matches = entries if history else _quote_sources(
                db, project_id, records, entries, plan["term"] if plan else _quote_term(question))
            label = "历史原文" if history else "原文"
            if en:
                label = "Earlier sources" if history else "Source quotes"
            return f"**{detail_text(project['name'])}｜{label}**\n\n" + _quote_answer(
                matches, question, term=plan["term"] if plan else None, en=en, cited_threads=cited_threads)
        find_tasks = bool(re.search(r"待办|负责人|谁负责", question))
        find_progress = ("进展" in question or "上线" in question or "变化" in question or not find_tasks)
        if plan:
            find_tasks = section in ("tasks", "progress_tasks")
            find_progress = section in ("progress", "progress_tasks")
        if compact and find_progress and (plan or not _HISTORY_QUERY.fullmatch(question)):
            from .progress_brief import render
            active = db.execute("SELECT COUNT(*) FROM meetings WHERE project_id=? AND closed=0", (project_id,)).fetchone()[0]
            notices = []
            if failed:
                notices.append(f"Pending sources · {failed}" if en else f"有 {failed} 份材料尚未整理。")
            if active:
                notices.append(f"Meetings in progress · {active}" if en else f"还有 {active} 场会议正在处理。")
            if workspace and (total > tried or failures):
                notices.append(f"Pending files · {total - tried}, failed · {failures}" if en else workspace_scope)
            if not records:
                empty = "No verified project evidence yet." if en else "目前没有可核对的项目进展。"
                return heading + "\n\n" + empty + " ".join(notices)
            return render(self.store, db, dict(project, owner=owner), records, en=en,
                          include_tasks=find_tasks, notices=notices)
        if not records:
            if en:
                return heading + "\n\nNo verified project evidence yet." + (f" Pending sources · {failed}" if failed else "")
            suffix = f" 有 {failed} 份材料待整理。" if failed else ""
            return f"{heading}\n\n目前没有可核对的项目进展。{suffix}" + (f"\n\n{workspace_scope}" if workspace else "")
        if plan and en:
            lines = [heading]
            if section == "history":
                return heading + "\n\n**Previous decisions**\n" + _history(records, en=True)
            if section in ("progress", "progress_tasks"):
                lines.extend(_progress(records, en=True))
                if section == "progress":
                    lines.extend(_latest_actions(records, en=True))
            if section in ("tasks", "progress_tasks"):
                lines.append("**Open tasks**\n" + _tasks(records, en=True))
            if failed:
                lines.append(f"Sources awaiting review · {failed}")
            return "\n\n".join(lines)
        if (section == "history" if plan else _HISTORY_QUERY.fullmatch(question)):
            return f"**{detail_text(project['name'])}｜历史安排**\n\n" + _history(records)
        lines = [heading]
        if find_progress:
            lines.extend(_progress(records))
            if not find_tasks:
                lines.extend(_latest_actions(records))
        if find_tasks:
            lines.append("**待办**\n" + _tasks(records))
        meeting_count = len({item["source_key"] for item in records if item["origin"]["kind"] == "meeting"})
        note_count = len({item["source_key"] for item in records if item["origin"]["kind"] == "note"})
        scope = (f"依据 {meeting_count} 场会议、{note_count} 条私聊备注。"
                 if meeting_count or note_count or not workspace else "")
        active = db.execute("SELECT COUNT(*) FROM meetings WHERE project_id=? AND closed=0", (project_id,)).fetchone()[0]
        if active:
            scope += f" 另有 {active} 场会议正在处理。"
        if failed:
            scope += f" 有 {failed} 份材料待整理。"
        if workspace:
            scope = "\n".join(filter(None, (scope, workspace_scope)))
        lines.append(scope)
        return "\n\n".join(lines)


_KIND_LABEL = {"risk": "风险", "proposal": "建议", "task_update": "待办进展"}


def _available_sources(db, project_id, *, history=False):
    return db.execute(
        """SELECT s.* FROM project_sources AS s WHERE s.project_id=? AND s.state='indexed'
           AND NOT EXISTS (SELECT 1 FROM project_unavailable_files AS f
                           WHERE f.project_id=s.project_id AND f.source_key=s.source_key)
           AND (s.version = (SELECT MAX(v.version) FROM project_sources AS v
                             WHERE v.project_id=s.project_id AND v.source_key=s.source_key AND v.state='indexed')) != ?
           ORDER BY s.version DESC, s.source_key""",
        (project_id, int(history)),
    )


def _material_quotes(db, project_id, *, history, workspace, chat_prefixes):
    if not workspace and not chat_prefixes:
        return
    threads = defaultdict(list)
    groups = {}
    for row in _available_sources(db, project_id, history=history):
        if workspace and row["fingerprint"] is not None:
            yield from _raw_quotes(row, history)
        elif chat_prefixes and row["source_key"].startswith(chat_prefixes):
            message_id = row["source_key"].rsplit(":", 1)[-1]
            identity = (message_id, row["version"]) if history else message_id
            for item in _raw_quotes(row, history):
                if item["origin"]["kind"] == "thread":
                    item["thread_key"] = row["source_key"].split(":", 2)[1]
                    threads[identity].append((row["version"], item))
                else:
                    groups[identity] = (row["version"], item)
    distinct = []
    for identity, entries in threads.items():
        # Keep separate discussions with colliding message IDs. A newer group edit still wins.
        if identity in groups and groups[identity][0] > max(version for version, _ in entries):
            continue
        groups.pop(identity, None)
        distinct.extend(item for _, item in entries)
    distinct.extend(item for _, item in groups.values())
    yield from sorted(distinct, key=lambda item: item["origin"]["at"], reverse=True)


def _raw_quotes(row, history):
    for entry in json.loads(row["evidence"]).values():
        yield {"origin": {**entry, "historical": history},
               "quote": entry["text"], "topic": entry["title"], "text": entry["text"]}


def _decisions(records):
    grouped = defaultdict(list)
    decisions = [record for record in records if record["kind"] in ("decision", "confirmation", "position")]
    anchors = {
        record["topic"] for record in decisions if record["kind"] == "decision"
        and _SCHEDULE.search(record["topic"])
        and isinstance(_value_key(record["value"]), tuple)
    }
    # A generic release-time alias can refer to one established milestone.
    # Keep aliases separate when the project has multiple scheduled milestones.
    anchor = next(iter(anchors)) if len(anchors) == 1 else None
    for record in decisions:
        topic = record["topic"]
        if anchor and _same_schedule(anchor, record):
            topic = anchor
        grouped[topic].append(record)
    result = {}
    for topic, items in grouped.items():
        confirmed, candidates = None, []
        for item in items:
            unconfirmed_override = (
                confirmed and item["origin"].get("kind") in ("doc", "sheet", "pdf", "thread")
                and _value_key(item["value"]) != _value_key(confirmed["value"])
                and not _REPLACES.search(item["quote"])
            )
            if item["kind"] == "position" or unconfirmed_override:
                candidates.append(item)
            else:
                confirmed = item
        current = [item for item in candidates if (
            not confirmed or not item["origin"]["at"] or _order(item) > _order(confirmed)
        )]
        by_speaker = {
            (item["source_key"] if item["origin"]["speaker"] in ("", "发言者待核对") else item["origin"]["speaker"]): item
            for item in current
        }
        positions = sorted(by_speaker.values(), key=_order)
        if confirmed and not any(_value_key(item["value"]) == _value_key(confirmed["value"]) for item in positions):
            positions.insert(0, confirmed)
        result[topic] = confirmed, positions
    return result


def _same_schedule(anchor, record):
    topic = _fold(record["topic"])
    if not isinstance(_value_key(record["value"]), tuple):
        return False
    if _TIMING_SUFFIX.sub("", topic) == _TIMING_SUFFIX.sub("", _fold(anchor)):
        return True
    if topic not in _GENERIC_TIMING:
        return False
    stated_stage = _STAGE.search(record["quote"])
    if not stated_stage:
        return True
    anchor_stage = _STAGE.search(anchor)
    if not anchor_stage:
        return False
    normalize_stage = {"首批": "第一批", "首期": "第一期"}
    return normalize_stage.get(stated_stage[0], stated_stage[0]) == normalize_stage.get(anchor_stage[0], anchor_stage[0])


def _conflict(positions):
    return len({_value_key(item["value"]) for item in positions}) > 1


def _positions_key(positions):
    return {(item["origin"]["speaker"], _value_key(item["value"])) for item in positions}


def _display(record):
    return record["quote"] if record["kind"] in ("proposal", "risk") else record["text"]


def _history(records, *, en=False):
    current = [decision for decision, _ in _decisions(records).values() if decision]
    earlier = [item for item in records if item["kind"] in ("decision", "confirmation") and item not in current]
    if not earlier:
        return "No superseded decisions found." if en else "当前材料中没有被后续决定取代的已确认安排。"
    return "\n\n".join(f"- {detail_text(item['text'])}\n{_citation(item)}" for item in reversed(earlier))


def _decision_lines(decisions, *, en=False):
    lines = []
    pending = " · Unresolved" if en else "待确认"
    previous = "Previously confirmed" if en else "此前确认的安排"
    confirmed = "Confirmed" if en else "已确认"
    for topic, (decision, positions) in decisions.items():
        if _conflict(positions):
            lines.append(f"**{detail_text(topic)}{pending}**\n" + "\n".join(_citation(item) for item in positions))
            if decision and decision not in positions:
                lines.append(f"**{previous}**　{detail_text(decision['text'])}\n{_citation(decision)}")
        elif decision:
            lines.append(f"**{confirmed}**　{detail_text(decision['text'])}\n{_citation(decision)}")
        elif positions:
            lines.append(f"**{detail_text(topic)}{pending}**\n" + "\n".join(_citation(item) for item in positions))
    return lines


def _progress(records, *, en=False):
    decisions = _decisions(records)
    lines = _decision_lines(decisions, en=en)
    extras = []
    for record in records:
        if record["kind"] == "proposal":
            decision, _ = decisions.get(record["topic"], (None, []))
            if not decision and _fold(record["topic"]) in _GENERIC_TIMING and len(decisions) == 1:
                (decision, _), = decisions.values()
            if decision and _order(record) <= _order(decision):
                continue
        if record["kind"] in ("risk", "proposal"):
            heading = "风险记录" if record["kind"] == "risk" else "备选建议"
            if en:
                heading = "Risk" if record["kind"] == "risk" else "Proposal"
            lines.append(f"**{heading}**　{detail_text(_display(record))}\n{_citation(record)}")
            extras.append((record, lines[-1]))
    if len("\n\n".join(lines)) > 1100:
        # Rank whole topics so a disputed decision is never split between views.
        groups = []
        for topic, (decision, positions) in decisions.items():
            if not positions and not decision:
                continue
            at = max(_order(r) for r in (positions or [decision]))
            block = "\n".join(_decision_lines({topic: (decision, positions)}, en=en))
            groups.append((3 if _conflict(positions) else 2, at, block))
        groups.extend((1, _order(record), block) for record, block in extras)
        visible = []
        for _, _, block in sorted(groups, reverse=True):
            if visible and (len(visible) >= 5 or sum(map(len, visible)) + len(block) > 1050):
                break
            visible.append(block)
        if omitted := len(groups) - len(visible):
            visible.append(f"{omitted} more topics. Search the source with a keyword." if en else
                           f"另有 {omitted} 条未展开。发「项目名：查看原文 关键词」查细节。")
        return visible
    return lines or ["No confirmed project decisions yet." if en else "目前没有已确认的项目决定。"]


def _latest_actions(records, *, en=False):
    """Surface task-only meetings without treating assignments as decisions."""
    latest = next((r for r in reversed(records) if r["origin"]["kind"] == "meeting"), None)
    if not latest:
        return []
    meeting = [r for r in records if r["source_key"] == latest["source_key"]]
    if any(r["kind"] not in ("task", "task_update") for r in meeting):
        return []
    # Later updates from other materials supersede these actions.
    current = {r["topic"]: r for r in records if r["kind"] in ("task", "task_update")}
    actions = [r for r in meeting if current[r["topic"]] is r]
    if not actions:
        return []
    title = "Actions from the latest meeting" if en else "最近会议的行动项"
    lines = [f"**{title}**"]
    for item in actions:
        status = item["status"] or "待确认"
        if en:
            status = {"待执行": "Open", "进行中": "In progress", "受阻": "Blocked",
                      "已完成": "Completed"}.get(status, "Unconfirmed")
        lines.append(f"- {detail_text(item['text'])} · {status}\n{_citation(item)}")
    return ["\n".join(lines)]


def _tasks(records, *, en=False):
    grouped = defaultdict(list)
    for item in records:
        if item["kind"] in ("task", "task_update"):
            grouped[item["topic"]].append(item)
    lines = []
    for topic, items in grouped.items():
        latest = items[-1]
        status_item = next((item for item in reversed(items) if item["status"]), latest)
        status = status_item["status"] or "待确认"
        if status == "已完成":
            continue
        assigned = next((item for item in reversed(items) if item["owner"]), None)
        dated = next((item for item in reversed(items) if item["due"]), None)
        owner = detail_text(assigned["owner"]) if assigned else "负责人待确认"
        due = detail_text(dated["due"]) if dated else "截止时间待确认"
        if en:
            owner = owner if assigned else "Owner unspecified"
            due = due if dated else "No deadline stated"
            status = {"待执行": "Open", "进行中": "In progress", "受阻": "Blocked"}.get(status, "Unconfirmed")
        details = f"\n  {detail_text(latest['text'])}" if latest["text"] != topic else ""
        citations = list(dict.fromkeys(_citation(item) for item in (assigned, dated, status_item, latest) if item))
        lines.append(f"- **{detail_text(topic)}** · {owner} · {due} · {status}{details}\n" + "\n".join(citations))
    return "\n".join(lines) or ("No open tasks found in the available records." if en else "已归档材料中暂无未完成的待办。")


def _quote_sources(db, project_id, records, entries, term):
    """Indexed citations first. A keyword can also find non-summary speech."""
    seen = set()
    for item in records:
        if item["origin"]["kind"] in ("meeting", "note"):
            if term and term in item["quote"]:
                seen.add((item["source_key"], item["source"]))
            yield item
    yield from entries
    if not term:
        return
    for row in _available_sources(db, project_id):
        if not row["source_key"].startswith("meeting:"):
            continue
        for ref, origin in json.loads(row["evidence"]).items():
            if (origin["kind"] == "meeting" and term in origin["text"]
                    and (row["source_key"], ref) not in seen):
                yield {"origin": origin, "quote": origin["text"], "topic": "", "text": ""}


def _quote_term(question):
    return re.sub(r"查看历史原文|查看原文|查原文|看看|原话是什么|的原话|原话|[，。？?!：:]", "", question).strip()


def _quote_answer(records, question, *, term=None, en=False, cited_threads=None):
    query = _quote_term(question)
    if term is not None:
        query = term
    lines = []
    for item in records:
        if query and all(query not in item[field] for field in ("topic", "quote", "text")):
            continue
        quote = item["quote"]
        if len(quote) > 180:
            at = max(0, quote.find(query) - 50)
            quote = ("…" if at else "") + quote[at:at + 180] + ("…" if len(quote) > at + 180 else "")
        citation = _citation({**item, "quote": quote})
        if citation not in lines:
            if cited_threads is not None and "thread_key" in item and len(lines) < 6:
                cited_threads.add(item["thread_key"])
            lines.append(citation)
            if len(lines) == 7:
                return "\n".join(lines[:6]) + ("\n\nMore matches available. Try a narrower keyword."
                                               if en else "\n\n还有匹配内容，可以加上更具体的关键词。")
    return "\n".join(lines) or ("No matching quotes found." if en else "当前材料中未找到对应原话。")
