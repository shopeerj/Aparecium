"""A short read-only view of the same versioned project evidence."""
import re
from collections import defaultdict

from ..meeting_notes import detail_text
from .tracker import _conflict, _decisions, _fold, _order, _timestamp, _LOCAL


def _source(item, en, *, who=False):
    entry = item["origin"]
    date = _timestamp(entry["at"])
    when = date.astimezone(_LOCAL).strftime("%m/%d %H:%M") if date else ("Undated" if en else "日期不详")
    if date and entry.get("end_time_only"):
        when = ("Ended " if en else "会议结束 ") + when
    parts = [when]
    speaker = entry.get("speaker", "")
    if who and speaker and not re.fullmatch(r"(?:发言人|说话人|Speaker)?\s*\d+|发言者待核对", speaker, re.I):
        parts.append(detail_text(speaker))
    elif entry["kind"] == "meeting":
        parts.append(("Zoom · " + ("Unknown author" if en else "未署名")) if who else "Zoom")
    elif entry["kind"] == "note":
        parts.append("Note" if en else "备注")
    else:
        parts.append(detail_text(entry.get("anchor") or entry["kind"])[:55])
    return " · ".join(parts)


def _weak(item):
    entry = item["origin"]
    return entry.get("pending") or (entry["kind"] == "meeting" and
                                    entry["title"].endswith((" · 待复核纪要", " · 片段纪要")))


def _short(text, en, limit=110):
    text = " ".join(text.split())
    if not text or len(detail_text(text)) > limit or re.search(r"https?://", text, re.I):
        return ""
    if not en and not re.search(r"[\u3400-\u9fff]", text) and len(text.split()) > 5:
        return ""
    return detail_text(text)


def _discussion(store, db, project, item, en):
    """Recover context for older unreviewed meetings without reclassifying their claims."""
    row = db.execute("""SELECT id,notes FROM meetings WHERE project_id=? AND sender=?
                      AND 'meeting:'||id=? AND note_revision=? AND closed=1""",
                     (project["id"], project["owner"], item["source_key"], item["version"])).fetchone()
    if not row or not row["notes"]:
        return []
    try:
        code = f"M{row['id']:04d}"
        if not re.fullmatch(code + r"/notes[\w-]*-[a-f0-9]{64}\.json", row["notes"]):
            return []
        note = store.load(row["notes"])
        if (note.get("project_id") != project["id"] or note["meeting"] != code
                or not re.fullmatch(code + r"/transcript-[a-f0-9]{64}\.json", note["transcript"])
                or note.get("note_revision", 1) != item["version"]):
            return []
        transcript = store.load(note["transcript"])
        if transcript["meeting"] != note["meeting"]:
            return []
        spans = {s["id"]: s["text"] for s in transcript["segments"]}
        excluded = {issue["segment_id"] for issue in note.get("review_findings", [])
                    if issue["kind"] == "uncertain"}
        excluded.update(ref["segment_id"] for entry in note["items"] if entry.get("pending")
                        for ref in [entry, *entry.get("support", [])])
        points = []
        for field in ("context", "action", "proposal", "question", "background"):
            for entry in note["items"]:
                if entry["kind"] != field or entry.get("pending"):
                    continue
                if not all(ref["segment_id"] not in excluded and ref["quote"]
                           and ref["quote"] in spans.get(ref["segment_id"], "")
                           for ref in [entry, *entry.get("support", [])]):
                    continue
                text = _short(entry["text"], en)
                if text and text not in points:
                    points.append(text)
        return points[:3]
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return []


def render(store, db, project, records, *, en, include_tasks, notices):
    def tr(zh, english):
        return english if en else zh

    name = detail_text(project["name"])
    title = tr("项目进展", "Project update")
    lines = [f"**{name}｜{title}**"]
    seen = set()
    budget, omitted = 1000, False

    def section(label, bullets, limit):
        nonlocal budget, omitted
        shown = []
        for identity, text in bullets:
            if identity in seen:
                continue
            if len(shown) == limit or len(text) + 3 > budget:
                omitted = True
                continue
            budget -= len(text) + 3
            seen.add(identity)
            shown.append("- " + text)
        if shown:
            lines.append(f"**{label}**\n" + "\n".join(shown))

    decisions = _decisions([r for r in records if not _weak(r)])
    confirmed, conflicts, open_questions = [], [], []
    ordered = sorted(decisions.items(), key=lambda pair: max(
        _order(i) for i in (pair[1][1] or [pair[1][0]])), reverse=True)
    for topic, (decision, positions) in ordered:
        if _conflict(positions):
            # Keep a dispute atomic, including dates and speakers. Never choose a side.
            sides = []
            for item in positions:
                value = _short(item["value"], en, 65)
                if not value:
                    sides = []
                    break
                sides.append(f"\n  - {value}　· {_source(item, en, who=True)}")
            block = "".join(sides)
            if not block or len(block) > 270:
                block = tr("　有不同说法，请查原文核对", "　Conflicting accounts. Check the sources.")
            conflicts.append((("conflict", topic), f"**{detail_text(topic)}**{block}"))
        elif decision:
            text = _short(decision["text"], en, 155)
            if not text:
                text = detail_text(topic) + tr("有更新，请查原文核对条件。", " changed. Check the original conditions.")
            confirmed.append((_fold(text), f"{text}　· {_source(decision, en)}"))
        elif positions:
            last = positions[-1]
            text = _short(last["text"], en)
            if text:
                open_questions.append((_fold(text), f"{text}　· {_source(last, en, who=True)}"))

    tasks, risks, proposals = defaultdict(list), [], []
    latest_meeting = next((r for r in reversed(records) if r["origin"]["kind"] == "meeting"), None)
    for item in reversed(records):
        kind, topic = item["kind"], item["topic"]
        if _weak(item):
            continue
        if kind in ("task", "task_update"):
            tasks[topic].append(item)
        elif kind in ("risk", "proposal"):
            if kind == "proposal" and topic in decisions:
                decision, positions = decisions[topic]
                if _conflict(positions) or (decision and _order(item) <= _order(decision)):
                    continue
            text = _short(item["text"], en)
            if not text and kind == "risk":
                text = detail_text(topic) + tr("（请查原文核对风险）", " (see the source for details)")
            if text:
                target = risks if kind == "risk" else proposals
                target.append(((kind, _fold(text)), f"{text}　· {_source(item, en)}"))

    actions, completed = [], []
    for topic, updates in tasks.items():
        latest = updates[0]
        status, owner, due = (next((u[k] for u in updates if u.get(k)), "") for k in ("status", "owner", "due"))
        body = _short(latest["text"], en)
        if owner and re.fullmatch(r"(?:发言人|说话人|Speaker)?\s*\d+|发言者待核对", owner, re.I):
            owner = ""
        subject = detail_text(topic)
        if subject not in body:
            body = (subject + "　" + body).strip()
        if status == "已完成":
            completed.append((_fold(body), f"{body}　· {_source(latest, en)}"))
            continue
        label = {"进行中": "In progress", "受阻": "Blocked", "待执行": "Open", "待确认": "Unconfirmed"}.get(status, "") if en else status
        meta = [detail_text(v) for v in (owner, due, label) if v and len(v) <= 50 and detail_text(v) not in body]
        if not owner:
            meta.append(tr("负责人未注明", "Owner not stated"))
        actions.append((status == "受阻", _order(latest), (("task", topic), " · ".join([body, *meta]))))

    if conflicts:
        section(tr("需要确认", "Conflicting plans"), conflicts, 2)
    section(tr("已确认", "Confirmed"), confirmed, 2)
    section(tr("已完成", "Completed"), completed, 2)
    section(tr("下一步", "Next steps"), [a[2] for a in sorted(actions, reverse=True)], 5 if include_tasks else 3)
    section(tr("风险", "Risks"), risks, 2)
    if not (conflicts or confirmed or actions or completed or risks or proposals or open_questions):
        lines.append(tr("目前还没有可确认的结论或行动项。", "There are no confirmed decisions or actions yet."))
    if latest_meeting and _weak(latest_meeting):
        points = _discussion(store, db, project, latest_meeting, en)
        if points:
            label = tr("最近讨论（待核实）", "Discussion only, unverified") + " · " + _source(latest_meeting, en)
            section(label, [(_fold(t), t) for t in points], 3)
        else:
            notices.append(tr("部分会议内容待核实，未计入结论。", "Unverified meeting content is excluded."))
    section(tr("尚未确认", "Unconfirmed"), open_questions, 2)
    section(tr("讨论建议", "Proposals"), proposals, 2)
    if include_tasks and not actions:
        notices.append(tr("暂无已记录的未完成待办。", "No open tasks on record."))
    if omitted:
        notices.append(tr("仅列出重点，完整表述可查原文。", "Highlights only. Check the sources for details."))
    if notices:
        lines.append(" ".join(notices))
    hint = tr(f"查原话「{name}：查看原文 关键词」", f"Sources · {name}: 查看原文 keyword")
    if len(actions) > (5 if include_tasks else 3):
        hint = tr(f"全部待办「{name}：有哪些待办？」\n", f"All tasks · {name}: open tasks\n") + hint
    return "\n\n".join([*lines, hint])
