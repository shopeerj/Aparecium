"""Summarize one authorized thread without changing the project decision log."""
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from ...storage import trace
from ..meeting_notes import detail_text
from .tracker import _available_sources, _format_time, _order, _progress, _tasks, _validate


_ASSIGNMENT = re.compile(
    r"负责|认领|我来|由我|行动项|待办|(?:请|需要|务必|前).{0,15}"
    r"(?:完成|提交|核对|修复|安排|验证|更新|协调|对齐|补齐|提供|评估)"
)
_TASK_STATUS = {
    "待执行": re.compile(r"尚未开始|待执行|排期后开始"),
    "进行中": re.compile(r"进行中|正在|已完成.{0,10}(?:第一轮|部分)"),
    "已完成": re.compile(r"已完成|已.{0,10}(?:通过验收|提交完毕)|已经完成"),
    "受阻": re.compile(r"受阻|卡在|阻塞|受限"),
    "待确认": re.compile(r"待确认|还没确定|尚未确认"),
}

def _binding(db, owner, project_id, thread_id):
    return db.execute(
        """SELECT b.binding_key,p.name,b.since,b.state FROM project_thread_binding AS b
           JOIN projects AS p ON p.id=b.project_id AND p.owner=b.owner
           WHERE b.owner=? AND b.project_id=? AND b.thread_id=? AND b.state IN ('active','paused')""",
        (owner, project_id, thread_id),
    ).fetchone()


def _sources(db, project_id, binding_key):
    prefix = f"seatalk-thread:{binding_key}:"
    return [row for row in _available_sources(db, project_id) if row["source_key"].startswith(prefix)]


def snapshot(db, owner, project_id, thread_id):
    binding = _binding(db, owner, project_id, thread_id)
    if not binding:
        return None
    recent = []
    for row in _sources(db, project_id, binding["binding_key"]):
        message = json.loads(row["evidence"])["message"]
        recent.append((row["source_key"], row["version"], message))
    recent.sort(key=lambda item: (item[2]["at"], item[0]), reverse=True)
    selected = []
    remaining = 32_000
    for source in recent[:36]:
        size = len(source[2]["text"])
        if size > remaining:
            break
        selected.append(source)
        remaining -= size
    return binding["binding_key"], binding["name"], selected[::-1], len(recent), binding["since"], binding["state"]


def still_available(db, owner, project_id, thread_id, binding_key, versions):
    current = _binding(db, owner, project_id, thread_id)
    if not current or current["binding_key"] != binding_key:
        return False
    latest = {row["source_key"]: row["version"] for row in _sources(db, project_id, binding_key)}
    return all(latest.get(key) == version for key, version in versions)


def empty_reply(name, since, state, slot=None):
    title = f"**{detail_text(name)}｜线程纪要**"
    if state == "paused":
        return f"{title}\n\n同步已暂停，目前没有可整理的文字。恢复同步后，我会接收新回复。"
    start = datetime.fromtimestamp(since, ZoneInfo("Asia/Shanghai"))
    command = f"{detail_text(name)}：线程纪要" + (f" {slot}" if slot else "")
    return (f"{title}\n\n自 {start:%m 月 %d 日 %H:%M:%S}（北京时间）起，我还没收到可整理的文字回复。"
            f"\n\n绑定指令和同步前的讨论不计入纪要。等线程里有新文字回复后，再发「{command}」即可，无需重新绑定。")


def summarize(model, saved, request_id):
    _, name, rows, total, since, state = saved
    if not rows:
        title = f"**{detail_text(name)}｜线程纪要**"
        if total:
            return [f"{title}\n\n最新一条文字超出了单次整理上限。请先查看线程原文。"]
        return [empty_reply(name, since, state)]
    evidence = {str(i): entry for i, (_, _, entry) in enumerate(rows, 1)}
    model_input = {ref: {field: entry[field] for field in ("kind", "title", "at", "speaker", "text")}
                   for ref, entry in evidence.items()}
    parsed = _validate(model.interpret_project(model_input, [], attempt=["thread-minutes", request_id]), evidence, "reviewed")
    records = []
    for item in parsed:
        if item["kind"] in ("task", "task_update"):
            status = _TASK_STATUS.get(item["status"])
            anchored_status = status is not None and status.search(item["quote"])
            if not _ASSIGNMENT.search(item["quote"]) and not (item["kind"] == "task_update" and anchored_status):
                continue
            if not anchored_status:
                item["status"] = None
        key, version, origin = rows[int(item["source"]) - 1]
        records.append({**item, "text": item["topic"], "origin": origin, "source_key": key, "version": version})
    records.sort(key=_order)
    coverage = (
        f"**背景**\n已同步的 {len(rows)} 条文字消息 · "
        f"{_format_time(rows[0][2]['at'])} 至 {_format_time(rows[-1][2]['at'])}（北京时间）"
    )
    if len(rows) < total:
        coverage += f"\n本次使用最近 {len(rows)} 条，当前共有 {total} 条可用消息。"
    if not records:
        return [f"**{detail_text(name)}｜线程纪要**\n\n{coverage}\n\n这段讨论暂无可核对的结论、分歧或行动项。"]
    # Keep message-level citations legible in chat while leaving the full source available.
    for record in records:
        for field in ("text", "quote"):
            if len(record[field]) > 180:
                record[field] = record[field][:180] + "…"
    body = "\n\n".join(["**结论与分歧**", *_progress(records), "**行动项**", _tasks(records)])
    return _private_pages(name, coverage, body)


def _private_pages(name, coverage, text):
    title = f"**{detail_text(name)}｜线程纪要**"
    pages, page = [], [title, "", coverage, ""]
    for line in text.splitlines():
        if len("\n".join(page)) + len(line) > 2800:
            pages.append("\n".join(page).rstrip())
            page = [title, ""]
        page.append(line)
    pages.append("\n".join(page).rstrip())
    return pages


def record(db, tracker, used_model, outcome, reason):
    model = tracker.model if used_model else None
    trace(db, None, "thread_minutes", outcome, reason,
          model=getattr(model, "model", None), cost=getattr(model, "cost", None))
