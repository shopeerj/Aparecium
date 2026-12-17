"""Summarize one authorized thread without changing the project decision log."""
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from ...storage import trace
from ..meeting_notes import detail_text
from .tracker import _available_sources, _conflict, _decisions, _order, _timestamp, _validate


_ASSIGNMENT = re.compile(
    r"(?i:\b(?:i will|i'll|assigned to|owner is)\b)|负责|认领|我来|由我|行动项|待办|(?:请|需要|务必|前).{0,15}"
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


def snapshot(db, owner, project_id, thread_id, *, owner_name=None):
    binding = _binding(db, owner, project_id, thread_id)
    if not binding:
        return None
    recent = []
    for row in _sources(db, project_id, binding["binding_key"]):
        message = json.loads(row["evidence"])["message"]
        if owner_name and message.get("speaker") == "我":
            message["speaker"] = owner_name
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
    raw = model.interpret_project(model_input, [], attempt=["thread-minutes", request_id])
    parsed = _validate(raw, evidence, "reviewed", thread_digest=True)
    records = []
    for raw_item, item in zip(raw, parsed):
        if item["kind"] in ("task", "task_update"):
            status = _TASK_STATUS.get(item["status"])
            anchored_status = status is not None and status.search(item["quote"])
            if not _ASSIGNMENT.search(item["quote"]) and not (item["kind"] == "task_update" and anchored_status):
                continue
            if not anchored_status:
                item["status"] = None
        key, version, origin = rows[int(item["source"]) - 1]
        # Keep the summary separate from its verbatim evidence. Never show a downgraded
        # assertion as a fact, even when the model labels it a decision.
        if raw_item["kind"] != item["kind"] or raw_item.get("status") == "已完成" and not item["status"]:
            item["text"] = item["topic"] + "仍需确认"
        records.append({**item, "origin": origin, "source_key": key, "version": version})
    records.sort(key=_order)
    return [_digest(name, rows, total, records, state)]


def _local(entry):
    return _timestamp(entry["at"]).astimezone(ZoneInfo("Asia/Shanghai"))


def _digest(name, rows, total, records, state):
    first, last = _local(rows[0][2]), _local(rows[-1][2])
    same_day = first.date() == last.date()
    start = first.strftime("%m/%d %H:%M" if first.year == last.year else "%Y/%m/%d %H:%M")
    end = last.strftime("%H:%M" if same_day else "%m/%d %H:%M")
    span = start if start.endswith(end) and same_day else f"{start}–{end}"
    scope = f"最近 {len(rows)}/{total} 条" if len(rows) < total else f"{total} 条消息"
    if state == "paused":
        scope += " · 同步已暂停"
    lines = [f"**{detail_text(name)}｜线程纪要**", f"{span}（北京时间） · {scope}"]
    groups = {"背景": [], "已确认": [], "待确认": [], "下一步": [], "风险": [], "讨论建议": [], "资料与说明": []}
    used, seen = [], set()

    def add(section, item, prefix=""):
        def clean_text(value):
            return re.sub(r"https?://\S+|@\S+", "", value, flags=re.I).strip()
        origin = item["origin"]
        author = origin.get("speaker", "")
        if author in ("发言者待核对", "发言者", "同事", "未知") or "@" in author:
            author = ""
        clean = clean_text(item["text"])
        # Do not turn a generic audience or an assignee into the author.
        clean = re.sub(r"^(?:(?:有)?(?:发言者|发言人|同事)|线程)(?=建议|分享|提出|指出|说明|表示|提到)", "", clean)
        clean = re.sub(r"^同事(?=可(?:以|从|将|把|在|通过))", "", clean)
        text = detail_text(clean).strip()
        identity = (section, prefix, text, author)
        if not text or identity in seen:
            return
        seen.add(identity)
        if section == "下一步":
            fields = [detail_text(clean_text(item[k])) for k in ("owner", "due", "status")
                      if item[k] and clean_text(item[k]) and item[k] not in text]
            if fields:
                text += "（" + " · ".join(fields) + "）"
        when = _local(origin).strftime("%H:%M" if same_day else "%m/%d %H:%M")
        source = f"{detail_text(author)} · {when}" if author else when
        groups[section].append(f"- {source}　{prefix}{text}")
        used.append(origin)

    for topic, (decision, positions) in _decisions(records).items():
        if decision and not _conflict(positions):
            add("已确认", decision)
        for item in positions:
            if item is decision and not _conflict(positions):
                continue
            prefix = detail_text(topic) + " · " if _conflict(positions) else ""
            if item is decision:
                prefix += "此前已确认 · "
            add("待确认", item, prefix)
    actions = {}
    for item in records:
        kind = item["kind"]
        if kind in ("task", "task_update"):
            previous = actions.get(item["topic"])
            if previous and kind == "task_update":
                for field in ("owner", "due"):
                    item[field] = item[field] or previous[field]
            actions[item["topic"]] = item
        elif kind in ("risk", "proposal", "info", "context"):
            add({"context": "背景", "risk": "风险", "proposal": "讨论建议", "info": "资料与说明"}[kind], item)
    for item in actions.values():
        add("已确认" if item["status"] == "已完成" else "下一步", item)

    # Never split a disputed topic across a cutoff. Keep the source accessible.
    budget, omitted = 1150, False
    for heading, bullets in groups.items():
        if not bullets:
            continue
        if heading == "待确认" and (sum(map(len, bullets)) > budget or max(map(len, bullets)) > 450):
            lines.append("**待确认**\n多条口径尚未统一，请打开原线程核对。")
            omitted = True
            continue
        shown = []
        for bullet in bullets:
            if len(bullet) > budget or len(bullet) > 450:
                omitted = True
                continue
            shown.append(bullet)
            budget -= len(bullet)
        if shown:
            lines.append(f"**{heading}**\n" + "\n".join(shown))
    if omitted:
        lines.append("部分内容未展开，请查原文。")
    if not used:
        lines.append("暂未找到有原文支持的讨论要点。")
    if any(not e.get("speaker") or e["speaker"] in ("发言者待核对", "发言者", "同事", "未知") for e in used):
        lines.append("仅标时间的消息缺少作者信息，可按时间在原线程核对。")
    sources = [entry for entry in used if re.fullmatch(
        r"https://link\.seatalk\.io/message/open\?message(?:_|%5F)id=[\w%=-]+", entry.get("url") or "", re.ASCII
    )]
    root = next((entry["url"] for entry in sources if entry.get("thread_root_link")), None)
    if root:
        lines.append("打开原线程　" + root)
    elif sources and len({entry["url"] for entry in sources}) == 1:
        lines.append("原消息　" + sources[0]["url"])
    lines.append("查原话请发「" + detail_text(name) + "：查看原文 关键词」。")
    return "\n\n".join(lines)


def record(db, tracker, used_model, outcome, reason):
    model = tracker.model if used_model else None
    trace(db, None, "thread_minutes", outcome, reason,
          model=getattr(model, "model", None), cost=getattr(model, "cost", None))
