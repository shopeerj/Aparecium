"""Confirm project scope before using meeting, material or query skills."""
import hashlib
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import uuid4

from ... import invitations
from ...storage import encode, enqueue, now, trace
from ..meeting_notes import detail_text
from .materials import MaterialError, material_link


_INTAKE_HINT = "要连续录入，可以说「接下来发的都归 项目名」。"
QUERY_GUIDE = (
    "查进展、待办和原话",
    "- 进展「Atlas：最新进展？」\n"
    "- 待办「Atlas：有哪些待办？」\n"
    "- **查原文**　「Atlas：查看原文 关键词」",
)


def intake_guide(*, pdf, workspace, samples):
    steps = [
        "「Atlas：备注内容」，或发材料后按编号、全名、唯一关键词选项目。",
    ]
    if pdf:
        steps.append("- 上传 PDF　文件按钮 → 选 PDF → 选项目。同名重传更新。")
    if workspace:
        steps.append("- 「Atlas：链接」导入获准的 Docs、Sheets 页签或 Drive 文字 PDF。重发刷新。")
    if pdf or workspace:
        steps.append("- 查旧版「Atlas：查看历史原文 关键词」")
    if samples:
        steps.append("- 导入样例纪要「样例会议一」或「样例会议二」，再选项目。")
    steps += ["- 连续添加「接下来发的都归 Atlas」→「结束录入」",
              "- 跳过待选消息「取消这条」"]
    return "项目与材料", "\n".join(steps)


_NAME = re.compile(r"[^:\r\n\t]{1,40}")
_ZOOM_LINK = re.compile(r"https?://(?:[\w-]+\.)*zoom\.us(?::443)?/(?:j|my)/", re.IGNORECASE)
_OTHER_LINK = re.compile(r"https?://[^\s，。；〕»」]+", re.IGNORECASE)
_NOTE = re.compile(r"^(?:(?:备注|补充|记录一下|记一下|帮我记下|帮我记录|帮我记一下)[：:\s]|note[：:]|"
                   r"(?:don['’]t join,\s*)?(?:just )?save this as a note\b)", re.I)
_DIRECT_QUERY = re.compile(r"^(?:查看项目材料|最新进展|查看进展|查待办|有哪些待办|看看待办|查原文|查看原文|查看历史原文)")
_QUERY = re.compile(r"(?:[？?]|有什么进展|还有哪些待办|负责人是谁|什么时候上线|原话是什么)$")
_HISTORY_QUERY = re.compile(
    r"^(?:(?:查看|看看|查询)(?:项目历史|历史安排|历史决定)|"
    r"(?:之前|此前|原来|最初)(?:的)?(?:安排|计划|决定|结论)(?:是什么|是怎样的|怎么定的))"
    r"[？?。]?$"
)
_THREAD_MINUTES = re.compile(r"^(?:线程纪要|(?:查看|生成|整理)线程纪要|总结(?:当前|这条)?线程)(?:\s+(\S+))?[？?。]?$")
_THREAD_LIST = re.compile(
    r"(?:(?:查看|列出)?(?:已绑定的?|绑定的?|所有|全部)?线程列表|"
    r"(?:已绑定|绑定了|已绑定了)?(?:哪些|有哪些|哪几条)线程|(?:查看|列出)(?:所有|已绑定的?)线程)[？?。]?"
)
_THREAD_CONTROL = re.compile(r"(线程列表|线程状态|暂停线程同步|继续线程同步|解绑线程|补同步线程)(?:\s+(\S+))?")
_THREAD_BIND = re.compile(r"绑定(?:线程)?(?:\s*[：:+＋]?\s*(https?://\S+))?")
_GROUP_BIND = re.compile(r"绑定群聊(?:\s+(.+))?")


_READ_REQUEST = re.compile(
    r"^(?:(?:请|麻烦)?(?:你)?(?:帮我|给我)?(?:查一下|查查|查看|查询|看看|看一下|查|看))?"
    r"(?:我的|目前的|最近的|最新的|当前的)?(?:项目)?(?:进展|待办|原文|原话)(?:有哪些|是什么|怎么样|如何)?[吧呢吗。？?]?$"
)


def _is_query(text):
    if _NOTE.match(text):
        return False
    return (_DIRECT_QUERY.match(text) or _QUERY.search(text) or _HISTORY_QUERY.fullmatch(text)
            or _THREAD_MINUTES.fullmatch(text) or _READ_REQUEST.fullmatch(text))


@dataclass(frozen=True)
class SelectedMeeting:
    project_id: str
    url: str
    created_project: bool = False


def _key(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


def _name(text):
    return text.strip().strip("「」『』“”\"").strip()


def _project_command(text):
    # A copied guide command can include its delimiters. Keep literal notes intact.
    if len(text) >= 2 and text[0] + text[-1] in ("「」", "『』", "“”", '""'):
        inner = text[1:-1].strip()
        if (inner in ("取消这条", "结束录入", "我的项目", "查看项目")
                or re.match(r"^(?:新建项目|选择项目)(?:\s|[：:]|$)|^接下来发的都归", inner)):
            return inner
    return text


def _meeting_request(content, zoom_urls):
    if _NOTE.match(content) or _DIRECT_QUERY.match(content):
        return None
    if content in zoom_urls:
        return content
    return invitations.link(content)


def _pending_label(db, pending):
    upload = db.execute("SELECT filename FROM project_uploads WHERE event_id=?", (pending["event_id"],)).fetchone()
    if upload:
        return f"PDF「{detail_text(upload['filename'])}」"
    content = pending["content"]
    if _meeting_request(content, ()) is not None:
        return "Zoom 会议邀请"
    if _OTHER_LINK.search(content):
        return "含链接的消息"
    preview = " ".join(content.split())
    return f"「{detail_text(preview[:36])}{'…' if len(preview) > 36 else ''}」"


def _project(db, owner, name):
    return db.execute(
        "SELECT id, name FROM projects WHERE owner=? AND name_key=?", (owner, _key(name)),
    ).fetchone()


def _matches(projects, target):
    target = _key(_name(target))
    if not target:
        return []
    exact = [project for project in projects if project["name_key"] == target]
    return exact or [project for project in projects if target in project["name_key"]]


def _choices(db, owner, chat, projects, pending=None, *, message="", english=False, proposed=None):
    shown = projects[:20]
    if pending:
        db.execute(
            """INSERT INTO project_chat_context(owner,chat,pending_id,choices) VALUES (?, ?, ?, ?)
               ON CONFLICT(owner,chat) DO UPDATE SET pending_id=excluded.pending_id, choices=excluded.choices""",
            (owner, chat, pending["id"], encode([project["id"] for project in shown])),
        )
    if english:
        options = "\n".join(f"{n}. {detail_text(p['name'])}" for n, p in enumerate(shown, 1))
        return ("**Which project?**\n\n" + options + "\n\nReply with a number or project name, "
                "or create a project with “新建项目 Atlas”. Use “取消这条” to skip.")
    heading = "**这条消息归哪个项目？**" if pending else "**你的项目**"
    lines = [heading]
    invite = pending and db.execute(
        "SELECT * FROM private_invites WHERE event_id=? AND url=?", (pending["event_id"], pending["content"]),
    ).fetchone()
    if invite:
        db.execute("UPDATE private_invites SET offered_at=?,offer_key='preparing' WHERE event_id=?",
                   (time.time(), pending["event_id"]))
        target = urlsplit(invite["url"]).path.split("/")[-1]
        lines[0] = "**这场会议归哪个项目？**"
        lines.append(f"Zoom 会议号　{target}")
        if invite["notice"]:
            lines.append(invite["notice"])
        lines.append("选定项目后会发起代听并使用可用额度。请在 2 分钟内选择。")
    if message:
        lines.append(message)
    if shown:
        lines.append("\n".join(
            f"{index}. {detail_text(project['name'])}" for index, project in enumerate(shown, 1)
        ))
        if pending:
            hint = "回复编号或项目全名即可代听。关键词仅用于筛选项目。" if invite else "回复编号、项目全名或唯一关键词。"
            lines.append(hint + (
                f"列表展示前 {len(shown)} 个项目，其余项目可用名字选择。" if len(projects) > len(shown) else ""
            ))
    if proposed:
        name = detail_text(proposed)
        lines.append(f"没有找到「{name}」。如需创建并代听，请回复「新建项目 {name}」。")
    elif invite and not shown:
        lines.append("还没有项目。请发送「新建项目 项目名」创建并代听。")
    else:
        lines.append("请发送「新建项目 项目名」。" if not shown else "也可以发送「新建项目 项目名」。")
    if pending:
        lines.append("发「取消这条」可跳过当前消息。")
    if not invite or (shown and not proposed):
        lines.append(_INTAKE_HINT)
    return "\n\n".join(lines)


def next_choice(db, event):
    """Show the new head once after consuming a selection, including cancellation."""
    owner, chat = event["sender"], event["chat"]
    pending = db.execute(
        """SELECT p.* FROM project_pending p JOIN project_chat_context c
           ON c.owner=p.owner AND c.chat=p.chat
           WHERE p.owner=? AND p.chat=? AND c.pending_id IS NULL ORDER BY p.id LIMIT 1""", (owner, chat),
    ).fetchone()
    if not pending:
        return
    projects = db.execute("SELECT id,name FROM projects WHERE owner=? ORDER BY name_key", (owner,)).fetchall()
    message = _choices(db, owner, chat, projects, pending, message=f"请为下一条消息选择项目。\n{_pending_label(db, pending)}")
    enqueue(db, f"next-choice:{event['id']}", "send", payload={
        "chat": chat, "text": message, "pending_event": pending["event_id"],
    })
    invitations.bind_offer(db, f"next-choice:{event['id']}")


def _scoped_input(text, projects):
    """Return an explicit project selector and the content it refers to."""
    if (_NOTE.match(text) or _DIRECT_QUERY.match(text) or _THREAD_BIND.fullmatch(text)
            or _THREAD_CONTROL.fullmatch(text) or _THREAD_MINUTES.fullmatch(text)):
        return None, text
    explicit = re.fullmatch(r"(?:记到|记在|加到)\s*(.+?)[。；，：:]\s*(.+)", text, re.DOTALL)
    if explicit:
        return explicit[1], explicit[2]
    prefix = re.fullmatch(r"([^:：]+)[:：]\s*(.+)", text, re.DOTALL)
    if prefix and (_matches(projects, prefix[1]) or _THREAD_BIND.fullmatch(prefix[2])
                   or _THREAD_LIST.fullmatch(prefix[2]) or _THREAD_CONTROL.fullmatch(prefix[2]) or _THREAD_MINUTES.fullmatch(prefix[2])):
        return prefix[1], prefix[2]
    parts = text.split(None, 1)
    if len(parts) == 2:
        # Prefer the full name when it contains spaces, then allow a unique keyword.
        for project in sorted(projects, key=lambda row: len(row["name"]), reverse=True):
            name = project["name"]
            if _key(text[:len(name)]) == project["name_key"] and text[len(name):len(name) + 1].isspace():
                return name, text[len(name):].strip()
        if _matches(projects, parts[0]):
            return parts[0], parts[1]
    return None, text


def current_pending(db, event):
    return db.execute(
        "SELECT * FROM project_pending WHERE owner=? AND chat=? ORDER BY id LIMIT 1",
        (event["sender"], event["chat"]),
    ).fetchone()


def unmatched_choice(db, event, pending, projects, text):
    """Stay in a delivered invitation's project picker. Never create a project from a guess."""
    if (not pending or not invitations.link(pending["content"]) or _matches(projects, text)
            or not invitations.safe_name(text) or _is_query(text) or text.isdecimal()
            or not re.fullmatch(r"[\w][\w .()（）-]{0,39}", text)):
        return None
    if not db.execute("SELECT 1 FROM private_invites WHERE event_id=?", (pending["event_id"],)).fetchone():
        return "旧邀请缺少确认记录。请重发本场 Zoom 邀请，再选择或新建项目。"
    return _choices(db, event["sender"], event["chat"], projects, pending, proposed=text)


def _offer_meeting(db, event, request, projects, pending, check_meeting, policy, received_at):
    """Only normalized requests enter the queue. Every choice still needs a delivered offer."""
    owner, chat = event["sender"], event["chat"]
    try:
        target, notice = request.target(shared=policy == "shared")
    except ValueError as error:
        trace(db, None, "zoom_intake", "warn", "target_unverified", cost=0)
        return str(error)
    target, problem = check_meeting(db, target)
    if problem:
        if target:
            db.execute("DELETE FROM project_pending WHERE owner=? AND chat=? AND content=?", (owner, chat, target))
        return problem
    if notice:
        trace(db, None, "zoom_intake", "pass", "target_review_required", cost=0)
    # An exact resend is fresh evidence, even for a pre-upgrade row without a choice ticket.
    rows = db.execute(
        "SELECT * FROM project_pending WHERE owner=? AND chat=? ORDER BY id", (owner, chat),
    ).fetchall()
    previous = next((row for row in rows if invitations.link(row["content"])), None)
    if previous and previous["content"] != target:
        trace(db, None, "zoom_intake", "warn", "different_pending_meeting", cost=0)
        if previous["id"] != pending["id"]:
            return "已有另一场邀请排在待处理消息中。没有发起新的代听。请先处理当前消息，再发新邀请。"
        return ("上一场邀请还在等待选项目，尚未派会。要改听新会议，请先发「取消这条」，再发新邀请。"
                "要保留上一场，请重发它的链接。")

    message = ""
    if previous:
        event_id = previous["event_id"]
        message = "这场会议已在等待选择项目。\n"
    else:
        event_id = event["id"]
        db.execute("INSERT INTO project_pending(event_id,owner,chat,content,received_at) VALUES(?,?,?,?,?)",
                   (event_id, owner, chat, target, received_at))
    db.execute("INSERT OR REPLACE INTO private_invites(event_id,url,policy,notice) VALUES(?,?,?,?)",
               (event_id, target, policy, notice))
    trace(db, None, "zoom_intake", "pass", "offer_refreshed" if previous else "awaiting_project", cost=0)
    if pending and pending["event_id"] != event_id:
        message += f"请先为以下消息选择项目。\n{_pending_label(db, pending)}"
    if not pending:
        pending = db.execute("SELECT * FROM project_pending WHERE event_id=?", (event_id,)).fetchone()
    return _choices(db, owner, chat, projects, pending, message=message.strip())


def route(db, event, text, zoom_urls, *, check_meeting, research_enabled=False, tracking_enabled=False, workspace_import=None,
          thread_sync=None, group_sync=None, guidance=None, ticket=None, dispatch_policy="registered", invitation=None):
    text = _project_command(text)
    owner, chat = event["sender"], event["chat"]
    projects = db.execute(
        "SELECT id, name, name_key FROM projects WHERE owner=? ORDER BY name_key", (owner,),
    ).fetchall()
    by_id = {project["id"]: project for project in projects}
    pending = current_pending(db, event)
    context = db.execute(
        "SELECT * FROM project_chat_context WHERE owner=? AND chat=?", (owner, chat),
    ).fetchone()
    received_at = event.get("occurred_at") or now()

    if invitation is not None:
        return _offer_meeting(db, event, invitation, projects, pending, check_meeting, dispatch_policy, received_at)

    def choices(candidates=projects, *, message=""):
        return _choices(db, owner, chat, candidates, pending, message=message)

    def use(project, content, event_id, waiting=None, *, explicit_choice=False):
        query = None
        if waiting:
            saved = db.execute("SELECT plan FROM pending_query WHERE event_id=?", (event_id,)).fetchone()
            query = json.loads(saved["plan"]) if saved else None
        if not query and invitations.ZOOM.search(content) and not (
                _NOTE.match(content) or _DIRECT_QUERY.match(content)):
            if waiting:
                registered = db.execute("SELECT 1 FROM private_invites WHERE event_id=?", (event_id,)).fetchone()
                if not registered:
                    trace(db, None, "dispatch_approval", "fail", "legacy_invite_requires_resend")
                    return "旧邀请不能直接代听。请发「取消这条」，然后重新发送单条 Zoom 链接。"
                if (not ticket or (ticket["event_id"], ticket["url"]) != (event_id, content)
                        or event["text"].strip() != text or _name(text) != text
                        or re.search(r"[?？\r\n]", text)):
                    return choices(message="这场会议尚未发起。请重新核对项目后再选择。")
                if not explicit_choice:
                    return choices([project], message="尚未发起代听。请核对下方项目后回复编号。")
            elif invitations.direct(event["text"].strip(), projects) != (project["id"], content):
                return "没有发起代听。请用完整项目名和单条 Zoom 链接。"
        return _use(
            db, project, content, event_id, zoom_urls,
            pending_id=waiting["id"] if waiting else None,
            received_at=(waiting["received_at"] or received_at) if waiting else received_at,
            research_chat=chat if research_enabled else None, tracking_chat=chat if tracking_enabled else None,
            workspace_import=workspace_import, thread_sync=thread_sync, group_sync=group_sync, owner=owner,
            plan=query,
        )

    if text in ("我的项目", "查看项目"):
        return choices()
    if text == "取消这条":
        if not pending:
            return "当前没有待选项目的消息。"
        if thread_sync and thread_sync.multi:
            thread_sync.cancel(db, pending["content"])
        db.execute("DELETE FROM project_pending WHERE id=?", (pending["id"],))
        trace(db, None, "project_selection", "pass", "pending_cancelled")
        return "已取消最早一条待选项目的消息。"
    if text in ("结束录入", "结束连续录入", "停止连续录入"):
        db.execute("UPDATE project_chat_context SET active_project=NULL WHERE owner=? AND chat=?", (owner, chat))
        trace(db, None, "project_selection", "pass", "continuous_intake_ended")
        return "已结束连续录入。之后可在消息里写明项目，或发完再选择。"

    continuous = re.fullmatch(r"(?:接下来发的都归(?:到)?|切换录入到)\s*(.+)", text)
    if continuous:
        matches = _matches(projects, continuous[1].rstrip("。！"))
        if len(matches) != 1:
            return choices(matches or projects, message="请用完整项目名开启连续录入。")
        project = matches[0]
        db.execute(
            """INSERT INTO project_chat_context(owner,chat,active_project) VALUES (?, ?, ?)
               ON CONFLICT(owner,chat) DO UPDATE SET active_project=excluded.active_project""",
            (owner, chat, project["id"]),
        )
        trace(db, None, "project_selection", "pass", "continuous_intake_started")
        return (f"接下来未写项目的材料会归入「{detail_text(project['name'])}」。"
                "可以说「结束录入」，或指定另一个项目。")

    rename = re.fullmatch(r"项目改名\s+([^：:]+)[：:]\s*(.+)", text)
    if rename:
        previous, name = (_name(value) for value in rename.groups())
        project = _project(db, owner, previous)
        if not project:
            return "找不到要改名的项目。发送「查看项目」可核对名称。"
        conflicting = _project(db, owner, name)
        if not _NAME.fullmatch(_key(name)) or (conflicting and conflicting["id"] != project["id"]):
            return "请使用 1 至 40 个字且未被使用的项目名，项目名内请省略冒号。"
        db.execute("UPDATE projects SET name=?, name_key=? WHERE id=?", (name, _key(name), project["id"]))
        trace(db, None, "project_selection", "pass", "project_renamed")
        return f"项目已改名为「{detail_text(name)}」。"

    create = re.fullmatch(r"新建项目(?:\s*[：:]\s*|\s+)(.+)", text) or re.fullmatch(r"新建\s*「([^」]+)」(?:，?这场归它[。]?)?", text)
    if create:
        name = _name(create[1])
        if not _NAME.fullmatch(_key(name)):
            return "请使用 1 至 40 个字的项目名，项目名内请省略冒号。"
        if _project(db, owner, name):
            if pending:
                return choices(message=f"「{detail_text(name)}」已存在。请确认这条消息的归属。")
            return f"「{detail_text(name)}」已存在。可直接发「{detail_text(name)}：内容」。"
        db.execute("INSERT INTO projects VALUES (?, ?, ?, ?)", (uuid4().hex, owner, name, _key(name)))
        project = _project(db, owner, name)
        trace(db, None, "project_selection", "pass", "project_created")
        if pending:
            # The supported 新建「项目」，这场归它。 syntax quotes only the name.
            result = use(project, pending["content"], pending["event_id"], pending,
                         explicit_choice=invitations.safe_name(name))
            if isinstance(result, SelectedMeeting):
                return SelectedMeeting(result.project_id, result.url, created_project=True)
            return f"已创建「{detail_text(name)}」。" + (f"\n\n{result}" if result else "")
        return f"已创建「{detail_text(name)}」。可以直接发材料，再选择归属。\n\n{_INTAKE_HINT}"
    if text in ("新建项目", "选择项目"):
        return f"请在「{text}」后写上项目名称。"

    selection = re.fullmatch(r"选择项目(?:\s*[：:]\s*|\s+)(.+)", text)
    target = _name(selection[1]) if selection else text
    number = re.fullmatch(r"#?([0-9]{1,4})", _key(_name(target)))
    if number and not pending and (selection or not context or not context["active_project"]):
        return "当前没有待选项目的消息。请直接发送材料或会议邀请。"
    if pending and number:
        snapshot = json.loads(context["choices"]) if context and context["pending_id"] == pending["id"] else []
        index = int(number[1]) - 1
        project = by_id.get(snapshot[index]) if 0 <= index < len(snapshot) else None
        if not project:
            return choices(message="这个编号没有对应当前这条消息，请按下方列表选择。")
        return use(project, pending["content"], pending["event_id"], pending, explicit_choice=True)

    # Prefer explicit inline scope over treating the next message as a selection.
    scope, content = _scoped_input(text, projects)
    thread_project = event.get("thread_project")
    if thread_sync and thread_project and thread_sync.is_binding(text):
        scope, content = thread_project, text
    if not thread_sync and (_THREAD_BIND.fullmatch(content) or _THREAD_CONTROL.fullmatch(content)):
        return "当前私聊尚未启用线程同步。"
    if thread_sync and (error := thread_sync.binding_error(content)):
        return error
    if thread_sync and (bind := _THREAD_BIND.fullmatch(content)):
        thread_project = scope
        if link := bind[1]:
            if not scope and thread_sync.multi and (status := thread_sync.existing_status(db, link)):
                return status
            content = f"绑定 {link}"
        if not scope and pending and db.execute(
            "SELECT 1 FROM project_pending WHERE owner=? AND chat=? AND content=?", (owner, chat, content),
        ).fetchone():
            return choices(message="已收到这条绑定请求。请先为当前消息选择项目。")
    if _THREAD_LIST.fullmatch(content) and thread_sync and thread_sync.multi:
        matches = _matches(projects, scope) if scope else []
        if scope and len(matches) != 1:
            return "请用完整项目名查看线程列表。"
        return thread_sync.directory(db, matches[0] if scope else None)
    if scope and _THREAD_CONTROL.fullmatch(content) and len(_matches(projects, scope)) != 1:
        return "请核对项目全名。发送「线程状态」可查看已绑定的项目和线程。"
    if not group_sync and _GROUP_BIND.fullmatch(content):
        return "当前私聊尚未启用群聊绑定。"
    # Preserve literal notes, file uploads and the current numbered selection across side questions.
    if (guidance and not selection and not event.get("pdf") and not event.get("thread_project")
            and content not in zoom_urls and not _NOTE.match(content) and not _DIRECT_QUERY.match(content)
            and not _THREAD_CONTROL.fullmatch(content) and not _THREAD_BIND.fullmatch(content)
            and not _HISTORY_QUERY.fullmatch(content) and not _THREAD_MINUTES.fullmatch(content)):
        advice = guidance.reply(content, scoped=scope is not None)
        if advice:
            return advice
    if pending and (scope is None or _matches(projects, target)):
        matches = _matches(projects, target)
        if len(matches) > 1:
            return choices(matches, message="找到多个匹配项目，请回复编号或全名。")
        if len(matches) == 1:
            return use(matches[0], pending["content"], pending["event_id"], pending,
                       explicit_choice=(_key(target) == matches[0]["name_key"] and invitations.safe_name(target)))
    if selection:
        return choices(message="当前没有这项选择。可用「项目名：内容」直接提交。")
    if scope is not None:
        matches = _matches(projects, scope)
        if len(matches) == 1:
            return use(matches[0], content, event["id"])
    elif (context and context["active_project"] in by_id and not _is_query(content)
          and not _meeting_request(content, zoom_urls)
          and not (thread_sync and thread_sync.is_binding(content)) and not _GROUP_BIND.fullmatch(content)):
        return use(by_id[context["active_project"]], content, event["id"])

    invitation = _meeting_request(content, zoom_urls)
    if invitation is not None and invitations.ZOOM.search(content):
        return "没有发起代听。请单独发送 Zoom 链接，或写完整项目名和链接。"
    if invitation is not None:
        invitation, problem = check_meeting(db, invitation)
        if problem:
            return problem
        content = invitation
    db.execute(
        "INSERT INTO project_pending(event_id,owner,chat,content,received_at) VALUES (?, ?, ?, ?, ?)",
        (event["id"], owner, chat, content, received_at),
    )
    trace(db, None, "project_selection", "warn", "awaiting_project")
    if pending:
        return choices(message=f"新消息已暂存。请先为以下消息选择项目。\n{_pending_label(db, pending)}")
    pending = db.execute("SELECT * FROM project_pending WHERE event_id=?", (event["id"],)).fetchone()
    candidates = _matches(projects, scope) if scope else projects
    if invitation in zoom_urls and not _ZOOM_LINK.match(invitation):
        message = "收到样例会议。选定项目后，我会整理纪要。"
    elif invitation is not None:
        message = "收到 Zoom 会议邀请。选定项目后，我会申请入会。"
    elif thread_sync and thread_sync.is_binding(content):
        message = "请为这个 SeaTalk 线程选择归属项目。"
        if thread_project:
            message = (f"「{detail_text(thread_project)}」匹配到多个项目，请选择归属。" if candidates else
                       f"没有找到「{detail_text(thread_project)}」，可选择已有项目或新建项目。")
    elif _GROUP_BIND.fullmatch(content):
        message = "请为本轮获准读取的 SeaTalk 群选择项目。"
    elif event.get("pdf"):
        message = f"收到 PDF「{detail_text(event['pdf']['filename'])}」。选定项目后，我会读取并归档。"
    else:
        message = "已暂存这条消息。选定项目后，我会继续处理。"
    return choices(candidates or projects, message=message)


def _use(db, project, content, event_id, zoom_urls, *, pending_id=None, received_at,
         research_chat=None, tracking_chat=None, workspace_import=None, thread_sync=None, group_sync=None, owner=None,
         plan=None):
    if pending_id is not None:
        db.execute("DELETE FROM project_pending WHERE id=?", (pending_id,))
    if plan:
        if plan["section"] == "note":
            return store_note(db, project, content, event_id, received_at, tracking_chat)
        enqueue(db, f"project-answer:{event_id}", "project_answer", payload={
            "project_id": project["id"], "chat": tracking_chat, "question": content, "plan": plan,
        })
        return None
    if _THREAD_BIND.fullmatch(content) and not thread_sync:
        return "当前私聊尚未启用线程同步。"
    if thread_sync and owner == thread_sync.owner:
        minutes = _THREAD_MINUTES.fullmatch(content)
        if not thread_sync.multi and ((_THREAD_CONTROL.fullmatch(content) and not thread_sync.manages(content))
                                      or (minutes and minutes[1])):
            return "当前仅开放指定线程，请省略序号或链接。"
        response = thread_sync.command(db, content, event_id, project=project)
        if response is not None:
            return response
    if _GROUP_BIND.fullmatch(content) or (group_sync and group_sync.manages(content)):
        return group_sync.command(db, content, project=project) if group_sync else "当前私聊尚未启用群聊绑定。"
    invitation = _meeting_request(content, zoom_urls)
    if invitation is not None:
        return SelectedMeeting(project["id"], invitation)
    name = detail_text(project["name"])
    trace(db, None, "project_selection", "pass", "project_confirmed")
    if _THREAD_MINUTES.fullmatch(content):
        if not thread_sync or not tracking_chat:
            return "当前私聊尚未启用线程纪要。"
        enqueue(db, f"thread-minutes:{event_id}", "project_thread_minutes",
                payload={"project_id": project["id"], "chat": tracking_chat})
        return f"正在整理「{name}」已同步的线程消息。"
    upload = None
    if workspace_import and workspace_import.download_pdf:
        upload = db.execute("SELECT filename FROM project_uploads WHERE event_id=?", (event_id,)).fetchone()
    link = not (_NOTE.match(content) or _DIRECT_QUERY.match(content)) and _OTHER_LINK.search(content)
    if workspace_import and (upload or content.startswith("刷新材料") or link):
        try:
            if upload:
                source = "seatalk-pdf:" + hashlib.sha256(_key(upload["filename"]).encode()).hexdigest()
            elif workspace_import.reader:
                _, _, source, _ = material_link(content, versioned=True)
            else:
                raise MaterialError("本次可通过私聊文件按钮上传 PDF。")
        except MaterialError as error:
            trace(db, None, "project_material", "warn", "unsupported_material_link")
            return str(error)
        db.execute(
            "INSERT INTO project_materials VALUES (?, ?, 'link', ?, ?)",
            (event_id, project["id"], source, received_at),
        )
        enqueue(db, f"project-read:{event_id}", "project_read", payload={"event_id": event_id, "chat": tracking_chat})
        trace(db, None, "project_material", "pass", "pdf_upload_registered" if upload else "workspace_link_registered")
        kind = "PDF 附件" if upload else "材料链接"
        return f"已收到「{name}」的{kind}。读取后会在这里告诉你结果。"
    if _is_query(content):
        if (tracking_chat or research_chat) and content != "查看项目材料":
            enqueue(db, f"project-answer:{event_id}", "project_answer", payload={
                "project_id": project["id"], "chat": tracking_chat or research_chat, "question": content,
            })
            return f"正在核对「{name}」的项目材料。"
        return _material_counts(db, project["id"], name, workspace=workspace_import is not None)
    if not link:
        return store_note(db, project, content, event_id, received_at, tracking_chat)
    db.execute(
        "INSERT INTO project_materials VALUES (?, ?, 'link', ?, ?)",
        (event_id, project["id"], content, received_at),
    )
    trace(db, None, "project_material", "pass", "link_registered")
    if research_chat:
        enqueue(db, f"project-read:{event_id}", "project_read", payload={"event_id": event_id, "chat": research_chat})
    return f"已为「{name}」登记材料链接，等待读取原文。"


def store_note(db, project, content, event_id, received_at, tracking_chat):
    name = detail_text(project["name"])
    db.execute("INSERT INTO project_materials VALUES (?, ?, 'note', ?, ?)",
               (event_id, project["id"], content, received_at))
    trace(db, None, "project_material", "pass", "note_recorded")
    if tracking_chat:
        enqueue(db, f"project-note:{event_id}", "project_index", payload={"event_id": event_id, "chat": tracking_chat})
        return None
    return f"已将这条文字记录到「{name}」。"


def workspace_counts(db, project_id):
    return db.execute(
        """SELECT COUNT(*), COUNT(r.state), COUNT(CASE WHEN r.state='failed' THEN 1 END)
           FROM project_materials AS m LEFT JOIN project_material_reads AS r ON r.event_id=m.event_id
           WHERE m.project_id=? AND m.kind='link' AND m.rowid=(
               SELECT MAX(v.rowid) FROM project_materials AS v
               WHERE v.project_id=m.project_id AND v.kind='link' AND v.content=m.content)""",
        (project_id,),
    ).fetchone()


def _material_counts(db, project_id, name, *, workspace=False):
    materials = dict(db.execute(
        "SELECT kind, COUNT(*) FROM project_materials WHERE project_id=? GROUP BY kind", (project_id,),
    ))
    minutes = db.execute("SELECT COUNT(notes) FROM meetings WHERE project_id=?", (project_id,)).fetchone()[0]
    base = f"**{name}｜项目材料**\n\n已记录 {materials.get('note', 0)} 条文字、{minutes} 份纪要，"
    if workspace:
        total, tried, failures = workspace_counts(db, project_id)
        return base + f"最近读取成功 {tried - failures} 份，待处理 {total - tried} 份，读取失败 {failures} 份。"
    counts = dict(db.execute(
        """SELECT r.state, COUNT(*) FROM project_material_reads AS r JOIN project_materials AS m
           ON m.event_id=r.event_id WHERE m.project_id=? GROUP BY r.state""", (project_id,),
    ))
    waiting = materials.get("link", 0) - sum(counts.values())
    if counts:
        return base + f"已读取 {counts.get('read', 0)} 份，待处理 {waiting} 份，读取失败 {counts.get('failed', 0)} 份。"
    return base + f"另有 {waiting} 条链接待读取。"
