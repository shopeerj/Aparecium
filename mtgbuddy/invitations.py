"""Private invitation authority comes from a complete message or one fresh, scoped reply."""
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from .recall import EMBEDDED_PASSWORD, RoomUnavailable, is_personal_room, resolve_zoom_invitation, zoom_invitation
from .skills.meeting_notes import detail_text
from .storage import trace


TTL = 120
ZOOM = re.compile(r"https?://(?:[\w-]+\.)*zoom\.us(?::443)?/(?:j|my)/", re.I)
CONFIRM = re.compile(r"(?:确认代听|confirm join)(?:\s+.*)?", re.I)
NEGATIVE = re.compile(r"不要|不用|别|请勿|暂不|先不|无需|不需要|取消|如果|假如|怎么|如何|举例|示例|为什么|[“”「」\"？?]"
                      r"|\b(?:no|nope|stop|not|never|don't|don’t|why|how|if|example|cancel|without)\b", re.I)
DECLINE = re.compile(r"(?:n|no|nope|stop|don't(?: join)?|don’t(?: join)?|不用了?|不要了?|别|先不|暂不|算了)[.。!！]*", re.I)


def link(text):
    """No extraction, redirect, stripping of punctuation or removal of surrounding prose."""
    if not ZOOM.match(text):
        return None
    try:
        url = zoom_invitation(text)
    except ValueError:
        return None
    if "?" in url and not EMBEDDED_PASSWORD.fullmatch(urlsplit(url).query):
        return None
    return url


# Only the original DM can supply these fields. A classifier can never create a target.
_REQUEST = re.compile(
    r"^(?:(?:请|麻烦)?(?:你)?(?:帮我|帮忙|替我|代我)?(?:去)?(?:代听|参会|代参会|参加|旁听|加入)"
    r"(?:一下|这场|这个)?(?:\s*zoom)?(?:会议|会)?|(?:please\s+)?join(?:\s+(?:this|the))?(?:\s+meeting)?)"
    r"(?=[\s:：]|https://|$)[ \t:：]*", re.I,
)
_NUMBER_LABEL = re.compile(r"(?:zoom[ \t]*)?(?:会议(?:号码?|ID)|meeting[ \t]*id)[：:\s]+", re.I)
_NUMBER_VALUE = re.compile(r"[0-9](?:[ \t-]*[0-9])*")
_LINK_LABEL = re.compile(r"(?:zoom[ \t]*)?(?:参会链接|会议链接|链接|link)[：:\s]+", re.I)
_LINK_VALUE = re.compile(r"https://[^\s，,。；;]+", re.I)
_SEP = re.compile(r"[\s，,。；;]+")
_DESCRIPTION = re.compile(r"[\w \t()（）·-]{1,80}")
_UNSAFE_DETAIL = re.compile(
    r"密码|会议号|不|勿|取消|无需|保存|记录|转发|引用|测试用例|passcode|password|pwd|token|secret"
    r"|[0-9]{9}|\b(?:save|forward|quote|ignore)\b", re.I,
)


@dataclass(frozen=True)
class Invitation:
    """A request to review a target, never authority to join."""
    url: str
    number: str = ""
    described: bool = False

    def target(self, *, shared):
        """Resolve redundant evidence once. Never copy an alias password to a guessed room."""
        target = self.url
        notice = ""
        if self.number:
            if is_personal_room(target):
                if not shared:
                    raise ValueError("请单独发送本场获准的 Zoom 参会链接。")
                try:
                    target = resolve_zoom_invitation(target)
                except RoomUnavailable:
                    if urlsplit(target).query:
                        raise
                    target = numeric_url(self.number)
                    notice = "个人会议室暂时无法核对。本次仅按你提供的会议号申请入会，请核对后再选项目。"
            if urlsplit(target).path != "/j/" + self.number:
                raise ValueError("链接与会议号不一致，未发起代听。请核对后只发正确的完整参会链接。")
        if self.described:
            notice += "只代听本次会议，不会自动参加后续场次。"
        return target, notice


def numeric_url(number):
    if not re.fullmatch(r"[0-9]{9,11}", number):
        raise ValueError("请核对 Zoom 会议号，应为 9 至 11 位数字。也可以发送完整参会链接。")
    return f"https://zoom.us/j/{number}"


def mask_numbers(text):
    return re.sub(_NUMBER_LABEL.pattern + _NUMBER_VALUE.pattern, "[meeting ID]", text, flags=re.I)


def parse(text):
    """Consume the whole unscoped DM as typed fields. No URL extraction from arbitrary prose."""
    if url := link(text):
        return Invitation(url)
    request = _REQUEST.match(text)
    body = text[request.end():].strip() if request else text
    if not (ZOOM.search(body) or _NUMBER_LABEL.match(body)):
        return None
    url = number = ""
    described = labelled = False
    while body:
        if label := _NUMBER_LABEL.match(body):
            if number:
                raise ValueError("检测到多个会议号。请核对后只发一场会议的完整参会链接。")
            value = _NUMBER_VALUE.match(body, label.end())
            number = re.sub(r"[ \t-]", "", value[0]) if value else ""
            numeric_url(number)
        else:
            label = _LINK_LABEL.match(body)
            value = _LINK_VALUE.match(body, label.end() if label else 0)
            if not value:
                # A description can only trail an explicit request and an actual link.
                if (request and url and _DESCRIPTION.fullmatch(body)
                        and not NEGATIVE.search(body) and not _UNSAFE_DETAIL.search(body)):
                    described = True
                    break
                return None
            if url or not link(value[0]):
                raise ValueError("请只发一条有效的 Zoom 参会链接。有密码时请保留邀请中的 pwd 参数。")
            url = value[0]
        labelled |= bool(label)
        if value.end() == len(body):
            break
        separator = _SEP.match(body, value.end())
        if not separator:
            return None
        body = body[separator.end():]
    if not request and not labelled:
        return None
    return Invitation(url or numeric_url(number), number, described)


def review_hint(text):
    """Keep model failures on the invitation path without extracting or echoing secrets."""
    if not ZOOM.search(text):
        return None
    if re.search(r"[\u3400-\u9fff]", text):
        return "已识别 Zoom 链接，但没有确认代听意图，未执行任何操作。请单独发一条参会链接后选择项目。仅需保存可发「备注：链接」。发送 /help 查看指南。"
    return ("I found a Zoom link. Nothing was changed. Send one link by itself and choose a project to join. "
            "Use “Note:” to save it instead. Type /help for the guide.")


def safe_name(name):
    return not NEGATIVE.search(name) and not DECLINE.fullmatch(name.strip())


def direct(text, projects):
    if link(text):
        return None, text
    prefix = re.fullmatch(r"([^:：\r\n]+)[：:][ \t]*(\S+)", text)
    if prefix and link(prefix[2]) and safe_name(prefix[1]):
        for project in projects:
            if prefix[1].strip().casefold() == project["name"].casefold():
                return project["id"], prefix[2]
    return None, None


def bind_offer(db, key):
    # Called in the transaction creating this prompt. Failed or unsent prompts
    # must never be enough to authorize an invitation via a guessed number.
    db.execute("UPDATE private_invites SET offer_key=? WHERE offer_key='preparing'", (key,))


def take_choice(db, binding):
    # A side question keeps the invitation but invalidates its one-turn shortcut.
    row = db.execute(
        """SELECT i.* FROM private_invites i JOIN project_pending p ON p.event_id=i.event_id
           JOIN project_chat_context c ON c.pending_id=p.id
           WHERE p.owner=? AND p.chat=? AND c.owner=p.owner AND c.chat=p.chat""",
        (binding.sender, binding.chat),
    ).fetchone()
    if row:
        if row["policy"] != policy(binding):
            db.execute("DELETE FROM private_invites WHERE event_id=?", (row["event_id"],))
            return None
        db.execute("UPDATE private_invites SET offered_at=NULL,offer_key=NULL WHERE event_id=?", (row["event_id"],))
        if row["offered_at"] is not None and 0 <= time.time() - row["offered_at"] <= TTL and db.execute(
                "SELECT 1 FROM jobs WHERE job_key=? AND kind='send' AND state='done'", (row["offer_key"],)
        ).fetchone():
            return row
    return None


def policy(binding):
    if binding.team_credit:
        return "shared"
    if binding.recall_approval:
        return "approval:" + binding.recall_approval.id
    return "registered"


def prompt(db, binding, event, project, text, english, *, task=None):
    # Require exactly one locally verified resource and an explicit project.
    urls = re.findall(r"https?://\S+", text, re.I)
    url = link(urls[0]) if len(urls) == 1 else None
    if (not project or not url or _NUMBER_LABEL.search(text) or NEGATIVE.search(event["text"].replace(url, ""))
            or "\n" in event["text"] or "\r" in event["text"]):
        return None
    if task:
        from . import private_tasks
        workflow, job = task
        url, error = workflow._meeting_target(db, url)
        return error or private_tasks.propose(workflow, db, job, event, project, url, english)
    label = detail_text(project["name"])
    tail = urlsplit(url).path.rstrip("/").split("/")[-1][-4:]
    phrase = ("Confirm join " if english else "确认代听 ") + project["name"] + " " + tail
    # Two different URLs can share a suffix. Don't recycle a recent prompt.
    db.execute("DELETE FROM recent_join_prompts WHERE expires<=?", (time.time(),))
    if not db.execute("INSERT OR IGNORE INTO recent_join_prompts VALUES(?,?,?,?)",
                      (binding.sender, binding.chat, phrase.casefold(), time.time() + TTL)).rowcount:
        return None
    db.execute(
        "INSERT OR REPLACE INTO join_confirmation VALUES(?,?,?,?,?,?,?,?,?)",
        (binding.sender, binding.chat, project["id"], project["name"], event["id"], url,
         phrase, time.time() + TTL, policy(binding)),
    )
    trace(db, None, "join_confirmation", "pass", "explicit_confirmation_required", cost=0)
    phrase = detail_text(phrase)
    if english:
        cost = " This uses the team's Recall balance." if binding.team_credit else ""
        return (f"Join the Zoom meeting ending in {tail} for {label}?{cost}\n\n"
                f"Reply “{phrase}” within 2 minutes or “Cancel”. I haven't joined yet.")
    cost = "代听会使用团队共享额度。" if binding.team_credit else ""
    return (f"要为「{label}」加入尾号为 {tail} 的 Zoom 会议吗？{cost}\n\n"
            f"请在 2 分钟内回复「{phrase}」，或回复「取消」。目前尚未发起代听。")


def take_confirmation(db, binding, text, *, selecting=False):
    keys = binding.sender, binding.chat
    row = db.execute("SELECT * FROM join_confirmation WHERE owner=? AND chat=?", keys).fetchone()
    if row:
        db.execute("DELETE FROM join_confirmation WHERE owner=? AND chat=?", keys)
        if text.casefold() in ("cancel", "取消", "取消这条"):
            return "Invitation cancelled." if text.isascii() else "已取消本次代听邀请。"
        if text.isdecimal():
            return ("No meeting started. Resend the invitation to try again." if row["phrase"].startswith("Confirm")
                    else "没有发起代听。请重新发送邀请后按提示确认。")
        if text.casefold() == row["phrase"].casefold() and (
            0 < row["expires"] - time.time() <= TTL and row["policy"] == policy(binding)
            and db.execute("SELECT 1 FROM jobs WHERE kind='send' AND state='done' AND job_key IN (?,?)",
                           ("reply:intent:" + row["event_id"], "reply:seatalk:" + row["event_id"])).fetchone()
            and link(row["url"]) and db.execute(
                "SELECT 1 FROM projects WHERE id=? AND owner=? AND name=?",
                (row["project_id"], binding.sender, row["project_name"]),
            ).fetchone()
        ):
            return row
    if (row or selecting) and DECLINE.fullmatch(text):
        if selecting:
            return ("No meeting started. Send “取消这条” to discard the invitation."
                    if text.isascii() else "没有发起代听。发「取消这条」可移除这条邀请。")
        return "Invitation cancelled." if text.isascii() else "已取消本次代听邀请。"
    if CONFIRM.fullmatch(text) or text.casefold() in ("yes", "ok", "cancel", "确认", "好的", "取消"):
        return ("No action taken. Please resend the invitation or choose a project from the current list."
                if text.isascii() else "未发起新操作。请重新发送邀请，或按当前列表选择项目。")
    return None
