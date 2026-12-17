import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .review import LABELS as REVIEW_LABELS


def guide_section(*, projects, resident, shared=False):
    invite = "发已获准的 Zoom 参会链接" + ("，再选项目。" if projects else "。")
    if shared:
        invite = "发 Zoom 链接或「会议号：数字」→ 选项目。支持个人会议室，带密码请发完整链接。"
    elif resident:
        invite = "每场需先登记代听授权，再发 Zoom 链接。支持个人会议室链接。"
    lines = [
        invite,
        "主持人放行并允许录制后代听，会后自动整理纪要，私聊回传" + ("并归档。" if projects else "。"),
        "- 查进度「会议状态」 · 退出「停止代听」" + ("，有转录时发片段纪要。" if resident or shared else ""),
        "- 看结果「查看纪要」 · 翻页「/会议 纪要 第2页」",
        "- 「待确认」看对应条目。「待复核」可发「重试纪要」。",
    ]
    if shared:
        lines += ["等候消耗团队共享额度。进入时和第 3 分钟提醒，最多等 10 分钟。"
                  "超时后 10 分钟内可发「重试入会」。"]
    return "会议代听与纪要", "\n".join(lines)


TITLES = {
    "context": "背景",
    "background": "会议背景",
    "decision": "关键结论",
    "proposal": "备选方案",
    "question": "待确认问题",
    "action": "行动项",
}
LABELS = {
    "背景": "background",
    "决定": "decision",
    "备选": "proposal",
    "待确认": "question",
    "行动": "action",
}
ACTION_STATES = ("已认领", "待执行", "已指派待确认", "会上计划", "有条件执行", "已完成", "待确认")
PROPOSAL_STATES = ("备选方案", "建议", "预期目标", "有条件计划", "已采纳", "已取消")
_DISPLAY_SECTIONS = (
    ("会议背景", {"context", "background"}), ("关键结论", {"decision", "proposal"}),
    ("待确认问题", {"question"}), ("行动项", {"action"}),
)
_INTERNAL_REFERENCE = re.compile(
    r"[\[【]\s*[MTSFR][0-9]+\s*[\]】]|(?<![A-Za-z0-9])(?:M[0-9]{4,}|[TSFR]0[0-9]{3,})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_ANONYMOUS_SPEAKER = re.compile(
    r"(?:(?:unknown(?: speaker)?|speaker|participant|attendee|发言人|发言者|说话人|参与者|参会者|未知)"
    r"[\s#_\-]*(?:\d+|[A-Z]|待确认|未知)?|待核)", re.IGNORECASE,
)
_HAN_SPACING = re.compile(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])")


def private_text(text: str) -> str:
    """Keep storage identifiers out of private messages, including queued legacy text."""
    cleaned = _INTERNAL_REFERENCE.sub("", text)
    cleaned = re.sub(r"(?m)^\s*·\s*", "", cleaned)
    cleaned = re.sub(r"[ \t]+([。！？，：])", r"\1", cleaned)
    cleaned = re.sub(r"(?m)^会议[ \t]+纪要", "会议纪要", cleaned)
    return "\n".join(line.rstrip() for line in cleaned.strip().splitlines())


def detail_text(value: str) -> str:
    text = _HAN_SPACING.sub("", " ".join(private_text(value).splitlines()))
    return re.sub(r"[\\\x60*_\[\]<>#]", lambda match: "\\" + match[0], text)


def redact(segments: list[dict]) -> list[dict]:
    def clean(text):
        text = re.sub(r"\[脱敏:[^\]]*\]", "[已脱敏]", text)
        return re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[已脱敏]", text)

    return [
        {**segment, "speaker": clean(segment["speaker"]), "text": clean(segment["text"])}
        for segment in segments
    ]


class FixtureNotes:
    """Deterministic responses for labeled, synthetic transcript fixtures."""

    model = "fixture-notes"
    cost = 0

    def generate(self, segments: list[dict], feedback: list[str]) -> dict:
        items = []
        for segment in segments:
            label, separator, content = segment["text"].partition("：")
            if not separator or label not in LABELS:
                continue
            if label == "决定" and "[修订样例]" in content and not feedback:
                continue
            pieces = content.split("｜") if label in ("行动", "待确认") else [content]
            fields = dict(
                part.split("=", 1) for part in pieces[1:] if "=" in part
            )
            status = None
            if label == "行动":
                status = fields.get("状态")
            elif label == "备选":
                status = "备选方案"
            items.append(
                {
                    "kind": LABELS[label],
                    "text": pieces[0].replace("[修订样例]", "").strip(),
                    "owner": fields.get("负责人"),
                    "due": fields.get("截止"),
                    "depends_on": fields.get("依赖"),
                    "related": fields.get("相关方"),
                    "status": status,
                    "segment_id": segment["id"],
                    "quote": segment["text"],
                }
            )
        title = next((item["text"] for item in items if item["kind"] == "background"), "")
        return {"title": title, "items": items}

    def review(self, segments: list[dict], draft: dict) -> list[str]:
        items = draft["items"]
        cited = {item["segment_id"] for item in items}
        issues = []
        for segment in segments:
            text = segment["text"]
            if text.startswith(("决定：", "行动：")) and segment["id"] not in cited:
                issues.append(f"关键内容遗漏 {segment['id']}")
            if "[听不清]" in text or "[口径冲突]" in text:
                issues.append(f"证据需要人工核对 {segment['id']}")
        if not items:
            issues.append("未提取到可交付的纪要条目")
        return issues


def validate(items: list[dict], segments: list[dict]):
    if not isinstance(items, list):
        raise ValueError("expected a list of meeting note items")
    sources = {segment["id"]: segment["text"] for segment in segments}
    required = ("kind", "text", "segment_id", "quote")
    optional = ("owner", "due", "depends_on")
    for item in items:
        if not isinstance(item, dict) or not set(required + optional) <= item.keys() <= set(
            required + optional + ("related", "status", "support")
        ):
            raise ValueError("invalid meeting note item fields")
        if any(not isinstance(item[key], str) or not item[key].strip() for key in required):
            raise ValueError("invalid meeting note item text")
        evidence_fields = optional + ("related",)
        if any(item.get(key) is not None and not isinstance(item[key], str) for key in evidence_fields):
            raise ValueError("invalid action metadata")
        quote = item["quote"]
        original = sources.get(item["segment_id"], "")
        if item["kind"] not in TITLES or quote not in original:
            raise ValueError("invalid meeting note or evidence")
        support = item.get("support", [])
        if not isinstance(support, list) or len(support) > 6:
            raise ValueError("invalid supplementary evidence")
        for entry in support:
            if (not isinstance(entry, dict) or set(entry) != {"segment_id", "quote"}
                    or not isinstance(entry["quote"], str) or not entry["quote"].strip()
                    or not isinstance(entry["segment_id"], str)
                    or entry["quote"] not in sources.get(entry["segment_id"], "")):
                raise ValueError("unsupported supplementary evidence")
        spaced = _HAN_SPACING.sub("", original)
        if any(item.get(key) and _HAN_SPACING.sub("", item[key]) not in spaced for key in evidence_fields):
            raise ValueError("unsupported action metadata")
        if item.get("status") is not None and item["status"] not in {
            "action": ACTION_STATES, "proposal": PROPOSAL_STATES, "question": ("待确认",),
        }.get(item["kind"], ()):
            raise ValueError("invalid item status")


def validate_draft(draft: dict, segments: list[dict]):
    if not isinstance(draft, dict) or not isinstance(draft.get("title"), str) or len(draft["title"]) > 80:
        raise ValueError("invalid meeting topic")
    validate(draft.get("items"), segments)


def _source_span(quote, original):
    """Recover only a unique, contiguous span in the cited segment. Never merge digits or Latin words."""
    if not isinstance(quote, str) or not quote.strip():
        return None
    if quote in original:
        return quote
    needle = _HAN_SPACING.sub("", quote)
    compact = _HAN_SPACING.sub("", original)
    index = compact.find(needle)
    if index < 0 or compact.find(needle, index + 1) >= 0:
        return None
    omitted = {i for gap in _HAN_SPACING.finditer(original) for i in range(*gap.span())}
    offsets = [i for i in range(len(original)) if i not in omitted]
    return original[offsets[index]:offsets[index + len(needle) - 1] + 1]


def prepare_draft(raw, segments):
    """Clean metadata locally and keep only evidence-backed items for independent review."""
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raise ValueError("invalid meeting note format")
    sources = {segment["id"]: segment["text"] for segment in segments}
    kept, changes, issues = [], [], []
    for number, original_item in enumerate(raw["items"], 1):
        try:
            if not isinstance(original_item, dict):
                raise ValueError("invalid meeting note item fields")
            item = dict(original_item)
            original = sources[item["segment_id"]]
            span = _source_span(item["quote"], original)
            if not span:
                raise ValueError("invalid meeting note or evidence")
            if span != item["quote"]:
                changes.append("quote_spacing_restored")
                item["quote"] = span
            if "support" in item:
                if not isinstance(item["support"], list) or len(item["support"]) > 6:
                    raise ValueError("invalid supplementary evidence")
                restored = []
                for link in item["support"]:
                    source = sources[link["segment_id"]]
                    cited = _source_span(link["quote"], source)
                    if not cited:
                        raise ValueError("invalid supplementary quote")
                    if cited != link["quote"]:
                        changes.append("quote_spacing_restored")
                    restored.append(dict(link, quote=cited))
                item["support"] = restored
            for key in ("owner", "due", "depends_on", "related"):
                value = item.get(key)
                if value is None:
                    continue
                if _source_span(value, original) is not None:
                    continue
                changes.append("unsupported_" + key + "_removed")
                item[key] = None
                # A copied, ungrounded field must not survive in the visible description.
                if isinstance(value, str) and value.strip() and value in item["text"]:
                    if key == "due" and item["text"].startswith(value):
                        item["text"] = item["text"][len(value):].lstrip(" ，、：,")
                    if value in item["text"]:
                        raise ValueError("unsupported metadata in body")
            validate([item], segments)
            kept.append(item)
        except (ValueError, TypeError, KeyError):
            issues.append(f"第 {number} 条缺少可验证的逐字引用或字段，请依据原转录重新核对该项。")
    draft = {"title": raw.get("title"), "items": kept}
    validate_draft(draft, segments)
    if not kept and not issues:
        issues.append("未提取到有原文支持的纪要条目。")
    return normalize_draft(draft), changes, issues


def normalize_draft(draft):
    """Normalize readability fields while leaving transcript quotes intact."""
    for item in draft["items"]:
        for field in ("owner", "due", "depends_on", "related"):
            if isinstance(item.get(field), str):
                item[field] = _HAN_SPACING.sub("", item[field])
    return draft


def brief_issues(draft):
    items = draft["items"]
    if sum(i.get("kind") == "context" for i in items) > 1:
        return ["将讨论背景合并为一句。"]
    if len(items) > 6 or sum(len(i["text"]) for i in items) > 320:
        return ["合并同类信息，压缩为至多六条、正文合计不超过二百四十字。"]
    return []


def _section(item):
    return "question" if item.get("pending") and item["kind"] == "decision" else item["kind"]


def _mark(item, text):
    fields = item.get("pending", ())
    if not fields:
        return text
    labels = "、".join(REVIEW_LABELS[k] for k in fields if k != "content") or "待确认"
    return f"【{labels}】{text}"


def _brief(note, title, ended_at, retry):
    header = [title]
    archive = note.get("archive")
    if archive:
        header.append("项目　" + detail_text(archive["project"]))
    if ended_at:
        end = datetime.fromisoformat(ended_at.replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Shanghai"))
        label = "代听截止 " if note.get("early_exit") else "结束时间 "
        header.append(label + end.strftime("%m/%d %H:%M（北京时间）"))
    if note.get("early_exit"):
        header.append("仅整理代听期间的发言，未覆盖后续讨论。")
    elif note.get("limited_recording"):
        header.append("仅整理已录制片段。")
    if note["quality"] != "reviewed":
        header.append(f"**待复核**　请结合原话核对，或发送「{retry}」。")
    if archive and not archive["indexed"]:
        header.append("原文已保存，项目进展暂未更新。")
    sections = [("背景", ("context",)), ("关键结论", ("decision",)), ("待确认", ("question",)),
                ("下一步", ("action",)), ("讨论方案", ("proposal",)), ("现状与限制", ("background",))]
    blocks = []
    for heading, kinds in sections:
        lines = []
        for item in note["items"]:
            if _section(item) not in kinds:
                continue
            text = detail_text(item["text"])
            if item["kind"] == "action":
                status = item.get("status")
                owner = detail_text(item.get("owner") or "")
                due = detail_text(item.get("due") or "")
                if owner:
                    text = f"{owner}　{text}"
                if due:
                    text += f"（{due}）"
                if item.get("depends_on"):
                    text += "，前提是" + detail_text(item["depends_on"])
                if status and status != "待执行":
                    text = f"{status} · {text}"
            elif item["kind"] == "proposal" and item.get("status"):
                text = f"{item['status']} · {text}"
            elif item["kind"] == "question" and item.get("owner"):
                text += "（" + detail_text(item["owner"]) + " 跟进）"
            text = _mark(item, text)
            if text and text not in lines:
                lines.append(text)
        if heading == "待确认" and archive and archive["conflict"]:
            lines.append("与项目已有记录存在分歧，请查「最新进展」核对原话。")
        if lines:
            blocks.append("**" + heading + "**\n" + "\n".join("- " + line for line in lines))
    if archive and archive["indexed"]:
        blocks.append("查原话请发「" + detail_text(archive["project"]) + "：查看原文 关键词」。")
    return "\n\n".join(part for part in [title, "\n".join(header[1:]), *blocks] if part)


def pages(note: dict, target_chars: int = 1400, *, segments=(), ended_at=None, task_mode=False) -> list[str]:
    retry = "/重试纪要" if task_mode else "重试纪要"
    early = note.get("early_exit")
    scope = "**覆盖范围**　仅整理代听期间的发言，未覆盖后续讨论。" if early else ""
    if note["quality"] == "needs_review" and not note["items"]:
        return ["**会议纪要待复核**\n\n" + (scope + "\n\n" if early else "") +
                "本场转录已保存，纪要暂时未通过核对。\n\n"
                f"发送「{retry}」，我会用本场转录重新整理。"]
    topic = detail_text(note.get("title", "")).removesuffix("会议纪要").strip(" ｜|-—")
    title = f"**{topic}｜会议纪要**" if topic else "**Zoom 会议纪要**"
    if note.get("format") == "brief":
        brief = _brief(note, title, ended_at, retry)
        if len(brief) <= min(target_chars, 1000):
            return [brief]
    lines = [title, ""]
    archive = note.get("archive")
    if archive:
        name = detail_text(archive["project"])
        lines.append(f"项目　{name}" if archive["indexed"] else f"项目　{name}（原文已保存，项目进展暂未更新）")
    if early:
        lines.append(scope)
    elif note.get("limited_recording"):
        lines.append("**覆盖范围**　仅整理已录制片段。")
    if ended_at:
        end = datetime.fromisoformat(ended_at.replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Shanghai"))
        label = "代听截止" if early else "结束时间"
        lines.append(f"{label} {end:%Y-%m-%d %H:%M}（北京时间）")
    speakers = dict.fromkeys(
        detail_text(name) for segment in segments
        if (name := private_text(segment["speaker"])) and not _ANONYMOUS_SPEAKER.fullmatch(name)
    )
    lines.append("可识别发言者 " + ("、".join(speakers) or "待确认"))
    if note["quality"] == "needs_review":
        lines.extend(("", f"**待复核**　部分内容仍需结合原话核对。发送「{retry}」可重新整理。"))
    blocks = []
    for index, (heading, kinds) in enumerate(_DISPLAY_SECTIONS, 1):
        group = []
        for item in note["items"]:
            if _section(item) not in kinds:
                continue
            item_text = detail_text(item["text"])
            if item["kind"] == "proposal":
                status = item.get("status") if item.get("status") in PROPOSAL_STATES else "方案"
                item_text = f"{status}｜{item_text}"
            if item["kind"] == "action":
                owner = detail_text(item.get("owner") or "") or "待确认"
                due = detail_text(item.get("due") or "") or "待确认"
                status = item.get("status") if item.get("status") in ACTION_STATES else "待确认"
                item_text += f"\n   负责人 {owner} ｜ 预计完成时间 {due} ｜ 状态 {status}"
                if dependency := detail_text(item.get("depends_on") or ""):
                    item_text += f" ｜ 依赖 {dependency}"
            if item["kind"] == "question":
                owner = detail_text(item.get("owner") or "")
                related = detail_text(item.get("related") or "")
                details = [f"{label} {value}" for label, value in (("跟进人", owner), ("相关方", related)) if value]
                if details:
                    item_text += "\n   " + " ｜ ".join(details)
            item_text = _mark(item, item_text)
            if item_text not in group:
                group.append(item_text)
        if heading == "待确认问题" and archive and archive["conflict"]:
            group.append("本次讨论与项目已有记录出现不同口径。可在项目中查看「最新进展」核对各方原话。")
        if index != 1:
            group = [f"{n}. {text}" for n, text in enumerate(group, 1)]
        empty = "目前可核对的信息不足。" if note["quality"] == "needs_review" else "转录中未见明确事项。"
        blocks.append(f"\n**{index:02}｜{heading}**\n{group[0] if group else empty}")
        blocks.extend(group[1:])
    source = f"本场 Zoom 转录，共 {len(segments)} 段发言" if segments else "本场 Zoom 转录"
    blocks.append(f"\n**来源**　{source}。")

    result = ["\n".join(lines)]
    for block in blocks:
        if len(result[-1]) + len(block) + 1 > target_chars and len(result[-1]) > len(title):
            result.append(title + ("\n" + scope if early else ""))
        result[-1] += "\n" + block
    if len(result) == 1:
        return result
    output = []
    for index, text in enumerate(result, 1):
        hint = f"　发送「/会议 纪要 第{index+1}页」继续查看。" if index < len(result) else ""
        output.append(f"{text}\n\n第 {index} 页，共 {len(result)} 页{hint}")
    return output
