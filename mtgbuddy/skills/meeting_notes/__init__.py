import re
from datetime import datetime
from zoneinfo import ZoneInfo


def guide_section(*, projects, resident):
    invite = ("发「项目名：Zoom 参会链接」，或直接发链接后选项目。"
              if projects else "发已获准的 Zoom 参会链接。")
    if resident:
        invite += "每场需先登记代听授权。"
    archive = "并归入所选项目" if projects else ""
    return (
        "会议代听与纪要",
        f"- **发起代听**　{invite}\n"
        "- **会中**　主持人放行并允许录制后，我会静音代听。发「会议状态」看进度，发「停止代听」让我退出。\n"
        f"- **会后**　主持人结束会议后，我会自动整理纪要并发回私聊{archive}。\n"
        "- **重看或重试**　发「查看纪要」看最近一场，长纪要可发「/会议 纪要 第2页」。"
        "待复核或生成失败时可发「重试纪要」。",
    )


TITLES = {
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
    ("会议背景", {"background"}), ("关键结论", {"decision", "proposal"}),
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
            required + optional + ("related", "status")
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


def normalize_draft(draft):
    """Normalize readability fields while leaving transcript quotes intact."""
    for item in draft["items"]:
        for field in ("owner", "due", "depends_on", "related"):
            if isinstance(item.get(field), str):
                item[field] = _HAN_SPACING.sub("", item[field])
    return draft


def pages(note: dict, target_chars: int = 1400, *, segments=(), ended_at=None) -> list[str]:
    if note["quality"] == "needs_review" and not note["items"]:
        return ["**会议纪要待复核**\n\n本场转录已保存，纪要暂时未通过核对。\n\n"
                "发送「重试纪要」，我会用本场转录重新整理。"]
    topic = detail_text(note.get("title", "")).removesuffix("会议纪要").strip(" ｜|-—")
    title = f"**{topic}｜会议纪要**" if topic else "**Zoom 会议纪要**"
    lines = [title]
    if note.get("note_revision", 1) > 1:
        update = "补发纪要，仍需核对。"
        if note["quality"] == "reviewed":
            update = "补发片段纪要。" if note.get("limited_recording") else "补发完整纪要。"
        lines.extend(("", f"**更新说明**　{update}", ""))
    if note.get("limited_recording"):
        lines.extend(("", "**覆盖范围**　录制达到测试时限。本纪要仅整理已录制片段。", ""))
    if ended_at:
        end = datetime.fromisoformat(ended_at.replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Shanghai"))
        lines.append(f"结束时间 {end:%Y-%m-%d %H:%M}（北京时间）")
    speakers = dict.fromkeys(
        detail_text(name) for segment in segments
        if (name := private_text(segment["speaker"])) and not _ANONYMOUS_SPEAKER.fullmatch(name)
    )
    lines.append("可识别发言者 " + ("、".join(speakers) or "待确认"))
    if note["quality"] == "needs_review":
        lines.extend(("", "**待复核**　部分内容仍需结合会议原话核对。",
                      "发送「重试纪要」，我会用本场转录重新整理。"))
    blocks = []
    for heading, kinds in _DISPLAY_SECTIONS:
        group = []
        for item in note["items"]:
            if item["kind"] not in kinds:
                continue
            item_text = detail_text(item["text"])
            if item["kind"] == "proposal":
                status = item.get("status") if item.get("status") in PROPOSAL_STATES else "方案"
                item_text = f"{status}｜{item_text}"
            if item["kind"] == "action":
                owner = detail_text(item.get("owner") or "") or "待确认"
                due = detail_text(item.get("due") or "") or "待确认"
                status = item.get("status") if item.get("status") in ACTION_STATES else "待确认"
                item_text += f"\n  负责人 {owner}，预计完成 {due}，状态 {status}"
                if dependency := detail_text(item.get("depends_on") or ""):
                    item_text += f"，依赖 {dependency}"
            if item["kind"] == "question":
                owner = detail_text(item.get("owner") or "")
                related = detail_text(item.get("related") or "")
                details = [f"{label} {value}" for label, value in (("跟进人", owner), ("相关方", related)) if value]
                if details:
                    item_text += "\n  " + "，".join(details)
            group.append(f"- {item_text}")
        empty = "目前可核对的信息不足。" if note["quality"] == "needs_review" else "转录中未见明确事项。"
        blocks.append(f"\n**{heading}**\n\n{group[0] if group else empty}")
        blocks.extend(group[1:])
    source = f"本场 Zoom 转录，共 {len(segments)} 段发言" if segments else "本场 Zoom 转录"
    blocks.append(f"\n**来源**　{source}。")

    result = ["\n".join(lines)]
    for block in blocks:
        if len(result[-1]) + len(block) + 1 > target_chars and len(result[-1]) > len(title):
            result.append(title)
        result[-1] += "\n" + block
    if len(result) == 1:
        return result
    return [f"{text}\n\n第 {index} 页，共 {len(result)} 页" for index, text in enumerate(result, 1)]
