"""One owner-approved SeaTalk thread, indexed as attributed project evidence."""
import json
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlsplit

from ...seatalk import RESOURCE_ID, SeaTalkError
from ...storage import encode, enqueue, trace
from ..meeting_notes import detail_text
from . import _THREAD_BIND as _BIND, _matches
from .tracker import _text


MENTION = "new_mentioned_message_received_from_group_chat"
REPLY = "new_message_received_from_thread"
REMOVED = "bot_removed_from_group_chat"
EVENTS = (MENTION, REPLY, REMOVED)
GUIDE_SECTION = (
    "同步指定 SeaTalk 线程",
    "- **私聊绑定**　发「项目名：绑定 线程分享链接」，或发「绑定 线程分享链接」后选项目。\n"
    "- **线程内绑定**　发「@Aparecium 绑定到 项目名」。只发「@Aparecium 绑定」时，按私聊提示选项目。\n"
    "- **首次同步**　线程里没 @ 过我时，先 @ 我一次。开始同步后，发普通回复即可。\n"
    "- **总结讨论**　发「项目名：线程纪要」看结论、分歧和待办，按时间查原话。仅整理同步后收到的文字回复。\n"
    "- **管理同步**　发「线程状态」「暂停线程同步」「继续线程同步」或「解绑线程」。",
)
_CONTROL = {"线程状态", "暂停线程同步", "继续线程同步", "解绑线程", "补同步线程"}
_MENTION_BIND = re.compile(
    r"\s*(?:@\s*Aparecium\s+)?绑定(?:线程)?(?:到\s*([^\r\n]{1,60}?))?[。！]?\s*", re.IGNORECASE,
)
_LEGACY_PROOF = re.compile(r"(?:^|\s)绑定\s+[A-Za-z0-9_-]{12}\s*$")
_LINK = "https://link.seatalk.io/message/open?"
_REPLY_HISTORY = 7 * 86400
_MAX_PAGES = 2


def thread_root(url):
    try:
        parsed = urlsplit(url)
        params = parse_qs(parsed.query, keep_blank_values=True)
    except ValueError:
        raise ValueError("请提供 SeaTalk 线程根消息的分享链接。") from None
    values = params.get("message_id", [])
    if ((parsed.scheme, parsed.netloc, parsed.path) != ("https", "link.seatalk.io", "/message/open")
            or parsed.fragment or len(values) != 1 or not RESOURCE_ID.fullmatch(values[0])):
        raise ValueError("请提供 SeaTalk 线程根消息的分享链接。")
    return values[0]


def _binding(db, owner, thread_id):
    return db.execute(
        """SELECT b.*, p.name FROM project_thread_binding AS b JOIN projects AS p ON p.id=b.project_id
           WHERE b.owner=? AND b.thread_id=? AND p.owner=b.owner""", (owner, thread_id),
    ).fetchone()


def _epoch(value):
    return type(value) is int and 0 < value < 4_102_444_800


def _source_prefix(binding):
    return f"seatalk-thread:{binding['binding_key']}:"


def _retire(db, binding):
    db.execute("DELETE FROM project_thread_review WHERE owner=? AND binding_key=?",
               (binding["owner"], binding["binding_key"]))
    db.execute(
        """INSERT OR IGNORE INTO project_unavailable_files(project_id,source_key)
           SELECT project_id,source_key FROM project_sources WHERE project_id=? AND source_key LIKE ?""",
        (binding["project_id"], _source_prefix(binding) + "%"),
    )
    db.execute("DELETE FROM project_thread_binding WHERE owner=? AND thread_id=?",
               (binding["owner"], binding["thread_id"]))


def _withdraw_offers(db, owner, group, timestamp):
    db.execute("DELETE FROM project_thread_review WHERE owner=? AND group_id=? AND sent_at<=?",
               (owner, group, timestamp))
    for row in db.execute(
        "SELECT message_id FROM project_thread_offer WHERE owner=? AND group_id=? AND sent_at<=?",
        (owner, group, timestamp),
    ):
        job = f"thread-offer:{row['message_id']}"
        db.execute("UPDATE jobs SET state='blocked' WHERE job_key=? AND state='queued'", (job,))
        db.execute("DELETE FROM project_pending WHERE owner=? AND event_id=?", (owner, job))
    db.execute("DELETE FROM project_thread_offer WHERE owner=? AND group_id=? AND sent_at<=?",
               (owner, group, timestamp))


def _link(message_id):
    # SeaTalk's Markdown renderer may interpret underscores in bare URLs as emphasis.
    query = urlencode({"message_id": message_id}).replace("_", "%5F")
    return _LINK + query


class ThreadSync:
    multi = False
    guide = GUIDE_SECTION

    def __init__(self, owner, root_link, *, reader=None, clock=time.time, callback_route=None, dynamic=False):
        self.dynamic = dynamic
        self.owner = owner
        self.thread_id = thread_root(root_link)
        self.reader = reader
        self.clock = clock
        self.callback_group_id = None
        self.callback_thread_id = self.thread_id
        if callback_route is not None:
            if not isinstance(callback_route, dict) or callback_route.get("shared_root_id") != self.thread_id:
                raise ValueError("SeaTalk callback route must match the approved root link")
            group_id, thread_id = callback_route.get("group_id"), callback_route.get("thread_id")
            if not all(isinstance(value, str) and RESOURCE_ID.fullmatch(value) for value in (group_id, thread_id)):
                raise ValueError("invalid SeaTalk callback group or thread ID")
            self.callback_group_id = group_id
            self.callback_thread_id = thread_id

    @staticmethod
    def manages(command):
        return command in _CONTROL

    @staticmethod
    def is_binding(command):
        return _BIND.fullmatch(command) is not None

    def binding_error(self, command):
        binding = _BIND.fullmatch(command)
        if not binding or not binding[1]:
            return None
        try:
            matches = thread_root(binding[1]) == self.thread_id
        except ValueError as error:
            return str(error)
        if not matches:
            return "这条链接与本次获准同步的线程不同。请核对线程根消息。"
        return None

    @staticmethod
    def accepts_notice(message):
        body = _message_body(message)
        return body is not None and _MENTION_BIND.fullmatch(body) is not None

    def matches_event(self, event):
        message = event.get("message")
        return (isinstance(message, dict) and message.get("thread_id") == self.callback_thread_id
                and (self.callback_group_id is None or event.get("group_id") == self.callback_group_id))

    def command(self, db, command, event_id, project=None):
        match = _BIND.fullmatch(command)
        if not match and command not in _CONTROL:
            return None
        binding = _binding(db, self.owner, self.thread_id)
        if match:
            if project is None:
                return "请先指定项目，例如「Atlas：绑定线程」。"
            if binding and binding["state"] != "pending":
                return f"当前线程已归入「{detail_text(binding['name'])}」。更换绑定前请先发送「解绑线程」。"
            error = self.binding_error(command)
            if error:
                return error
            answer = self._begin(db, project, binding)
            if binding is None:
                from ...private_tasks import remember_binding
                remember_binding(db, self.owner, event_id, _binding(db, self.owner, self.thread_id)["binding_key"])
            return answer
        if command == "解绑线程" and not binding:
            self._clear_offer(db)
        if not binding:
            return "当前没有已绑定的 SeaTalk 线程。发送「绑定 线程分享链接」可开始。"
        return self._control(db, command, event_id, project, binding)

    def _begin(self, db, project, binding):
        if binding and binding["project_id"] != project["id"]:
            return f"已为「{detail_text(binding['name'])}」登记。更换项目请先发送「解绑线程」。"
        now = int(self.clock())
        if binding is None:
            db.execute(
                """INSERT INTO project_thread_binding(owner,project_id,binding_key,thread_id,state,since)
                   VALUES (?, ?, ?, ?, 'pending', ?)""",
                (self.owner, project["id"], secrets.token_hex(16), self.thread_id, now),
            )
            binding = _binding(db, self.owner, self.thread_id)
        offer = db.execute(
            "SELECT * FROM project_thread_offer WHERE owner=? AND thread_id=?", (self.owner, self.thread_id),
        ).fetchone()
        if offer:
            if self.dynamic:
                db.execute("UPDATE project_thread_binding SET mention_only=1 WHERE owner=? AND thread_id=?",
                           (self.owner, self.thread_id))
            self._activate(db, offer["group_id"], offer["message_id"], offer["sent_at"],
                           accept_from=max(now, offer["sent_at"]) + 1)
            return self._active_text(binding["name"])
        self._clear_offer(db)
        trace(db, None, "seatalk_thread", "pass", "owner_binding_requested")
        return self._pending_text(project["name"])

    def _pending_text(self, name):
        if self.dynamic:
            return (f"**{detail_text(name)}｜已登记 SeaTalk 线程**\n\n"
                    "在目标线程发「@Aparecium 绑定」，再按私聊提示确认。已提及过我可发「线程状态」继续。\n\n"
                    f"{_link(self.thread_id)}")
        return (f"**{detail_text(name)}｜已登记 SeaTalk 线程**\n\n"
                "SeaTalk 推送该线程的新消息后，我会确认同步已开始。"
                "如果这个线程还没有提及过我，请在其中发送「@Aparecium 绑定」。\n\n"
                f"{_link(self.thread_id)}")

    def _active_text(self, name):
        name = detail_text(name)
        return f"已绑定「{name}」的指定线程，开始同步新消息。\n\n发送「{name}：查看原文 关键词」可核对原消息。"

    def _clear_offer(self, db):
        db.execute("DELETE FROM project_thread_offer WHERE owner=? AND thread_id=?",
                   (self.owner, self.thread_id))
        requests = db.execute("SELECT id,content FROM project_pending WHERE owner=?", (self.owner,))
        db.executemany("DELETE FROM project_pending WHERE id=?", [
            (row["id"],) for row in requests if self.is_binding(row["content"])
            and (not self.dynamic or _BIND.fullmatch(row["content"])[1])
            and not self.binding_error(row["content"])
        ])

    def _control(self, db, command, event_id, project, binding):
        name = detail_text(binding["name"])
        if project is not None and project["id"] != binding["project_id"]:
            return f"当前绑定归入「{name}」。"
        if command == "解绑线程":
            _retire(db, binding)
            self._clear_offer(db)
            trace(db, None, "seatalk_thread", "pass", "owner_unbound")
            return f"已解除「{name}」的线程绑定，并停用该线程在项目中的原文引用。"
        if command == "线程状态":
            if binding["state"] == "pending":
                return self._pending_text(binding["name"])
            state = "正在同步新消息" if binding["state"] == "active" else "同步已暂停，仍可查询已同步原文"
            return f"**{name}｜{state}**\n\n线程根消息\n{_link(binding['thread_id'])}"
        if binding["state"] == "pending":
            return self._pending_text(binding["name"])
        if command == "补同步线程":
            if binding["state"] != "active":
                return "线程同步已暂停。继续同步后可读取本轮启用以来可见的消息。"
            if not self.reader:
                return "当前通过线程事件接收新消息。补同步需要开通单线程读取权限。"
            enqueue(db, f"project-thread-refresh:{event_id}", "project_thread_refresh",
                    payload={"binding_key": binding["binding_key"], "since": binding["since"], "chat": self.owner})
            return "正在补同步指定线程，完成后会在这里告诉你。"
        state = "paused" if command == "暂停线程同步" else "active"
        if binding["state"] != state:
            since = int(self.clock()) + 1 if state == "active" else binding["since"]
            db.execute("UPDATE project_thread_binding SET state=?, since=? WHERE owner=? AND thread_id=?",
                       (state, since, self.owner, self.thread_id))
            trace(db, None, "seatalk_thread", "pass", f"owner_{state}")
        if state == "paused":
            return f"已暂停「{name}」的线程同步。暂停前的原文仍可查询。"
        return f"已继续同步「{name}」的线程，接收恢复后的新消息。"

    def receive(self, db, kind, timestamp, event, *, reply_share_id=None):
        group = event.get("group_id")
        if not isinstance(group, str) or not RESOURCE_ID.fullmatch(group):
            trace(db, None, "seatalk_thread", "warn", "unsupported_group_identifier")
            return False
        if self.callback_group_id is not None and group != self.callback_group_id:
            return False
        binding = _binding(db, self.owner, self.thread_id)
        if kind == REMOVED:
            if not _epoch(timestamp):
                return False
            _withdraw_offers(db, self.owner, group, timestamp)
            if not binding or group != binding["group_id"] or timestamp < binding["bound_at"]:
                return False
            _retire(db, binding)
            trace(db, None, "seatalk_thread", "warn", "bot_removed")
            enqueue(db, f"thread-removed:{binding['binding_key']}", "send",
                    payload={"chat": self.owner, "text": "Aparecium 已离开绑定线程所在的群。已停止同步并停用该来源的原文引用。"})
            return True
        message = event.get("message")
        if not self.matches_event(event):
            return False
        if binding and binding["group_id"] and group != binding["group_id"]:
            return False
        sent, mid = message.get("message_sent_time"), message.get("message_id")
        if (not _epoch(sent) or not isinstance(mid, str) or not RESOURCE_ID.fullmatch(mid)
                or mid in (self.thread_id, self.callback_thread_id)):
            trace(db, None, "seatalk_thread", "warn", "unsupported_message_identity")
            return False
        body = _message_body(message)
        if body is None:
            return False
        sender = message["sender"]
        mention = _MENTION_BIND.fullmatch(body) if kind == MENTION or _mentioned(message) else None
        if mention and sender.get("employee_code") != self.owner:
            return False
        project_hint = mention[1].strip().strip("「」").strip() if mention and mention[1] else None
        if not binding:
            return self._offer(db, group, mid, sent, project_hint) if mention else False
        if project_hint and not self._matches_bound_project(db, binding, project_hint):
            enqueue(db, f"thread-mention:{mid}", "send", payload={
                "chat": self.owner,
                "text": f"这条线程已登记到「{detail_text(binding['name'])}」。要更换项目，请先在私聊发「解绑线程」。",
            })
            return True
        if binding["state"] == "pending" and sent >= binding["since"]:
            if self.dynamic and not mention:
                return False
            self._activate(db, group, mid if mention else None, sent)
            enqueue(db, f"thread-bound:{binding['binding_key']}", "send",
                    payload={"chat": self.owner, "text": self._active_text(binding["name"])})
            if not mention:
                self._index(db, _binding(db, self.owner, self.thread_id), message, reply_share_id=reply_share_id)
            return True
        if binding["state"] == "active" and group == binding["group_id"]:
            return self._index(db, binding, message, reply_share_id=reply_share_id)
        return False

    def _matches_bound_project(self, db, binding, project_hint):
        projects = db.execute("SELECT id,name_key FROM projects WHERE owner=?", (self.owner,)).fetchall()
        matches = _matches(projects, project_hint)
        return len(matches) == 1 and matches[0]["id"] == binding["project_id"]

    def _offer(self, db, group, mid, sent, project_hint):
        key = f"thread-offer:{mid}"
        if db.execute("SELECT 1 FROM jobs WHERE job_key=?", (key,)).fetchone():
            return False
        offer = db.execute("SELECT * FROM project_thread_offer WHERE owner=? AND thread_id=?",
                           (self.owner, self.thread_id)).fetchone()
        if offer:
            if not project_hint or offer["thread_id"] != self.thread_id or offer["group_id"] != group or sent < offer["sent_at"]:
                enqueue(db, key, "send", payload={"chat": self.owner, "text": "已收到绑定请求。请在私聊选择这个线程的项目。"})
                return True
            previous = f"thread-offer:{offer['message_id']}"
            db.execute("UPDATE jobs SET state='blocked' WHERE job_key=? AND state='queued'", (previous,))
            db.execute("DELETE FROM project_pending WHERE owner=? AND event_id=?", (self.owner, previous))
            db.execute("DELETE FROM project_thread_offer WHERE owner=? AND thread_id=?",
                       (self.owner, self.thread_id))
        db.execute("INSERT INTO project_thread_offer VALUES (?, ?, ?, ?, ?)", (self.owner, self.thread_id, group, mid, sent))
        enqueue(db, key, "seatalk", payload={
            "id": key, "sender": self.owner, "chat": self.owner, "chat_type": "private",
            "text": f"绑定 {_link(self.thread_id)}", "thread_project": project_hint,
        })
        trace(db, None, "seatalk_thread", "pass", "owner_mention_received")
        return True

    def _activate(self, db, group, mid, sent, *, accept_from=None):
        # Revocation compares against the proof time, even when a later DM starts intake.
        since = sent if accept_from is None else accept_from
        db.execute("""DELETE FROM project_thread_review WHERE owner=? AND
                      ((group_id=? AND callback_id=?) OR binding_key IN
                       (SELECT binding_key FROM project_thread_binding WHERE owner=? AND thread_id=?))""",
                   (self.owner, group, self.callback_thread_id, self.owner, self.thread_id))
        db.execute(
            """UPDATE project_thread_binding SET group_id=?, state='active', nonce=NULL, expires=NULL,
               bound_at=?, binding_message=?, callback_thread_id=?,
               since=CASE WHEN ? THEN MAX(since, ?) ELSE since END
               WHERE owner=? AND thread_id=?""",
            (group, sent, mid, self.callback_thread_id, self.dynamic, since, self.owner, self.thread_id),
        )
        self._clear_offer(db)
        trace(db, None, "seatalk_thread", "pass", "owner_binding_verified")

    def _index(self, db, binding, message, *, reply_share_id=None):
        if not isinstance(message, dict) or message.get("thread_id") != self.callback_thread_id:
            return False
        mid, sent = message.get("message_id"), message.get("message_sent_time")
        if (not isinstance(mid, str) or not RESOURCE_ID.fullmatch(mid) or mid in (self.thread_id, self.callback_thread_id)
                or mid == binding["binding_message"] or not _epoch(sent) or sent < binding["since"]):
            return False
        body = _message_body(message)
        if (body is None or _MENTION_BIND.fullmatch(body) or _LEGACY_PROOF.search(body)
                or re.fullmatch(r"\s*(?:@\s*Aparecium\s+)?绑定(?:线程)?\s+https?://\S+\s*", body, re.I)):
            return False
        sender, text = message["sender"], message["text"]
        edited = text.get("last_edited_time")
        version = edited if _epoch(edited) and edited > sent else sent
        key = _source_prefix(binding) + mid
        previous = db.execute(
            """SELECT version,state,evidence FROM project_sources WHERE project_id=? AND source_key=?
               ORDER BY version DESC LIMIT 1""", (binding["project_id"], key),
        ).fetchone()
        speaker = _speaker(sender, self.owner)
        if previous and version <= previous["version"]:
            # A verified redelivery may supply missing attribution, never rewrite a message.
            if (version != previous["version"] or previous["state"] != "indexed"
                    or speaker in ("我", "发言者待核对")):
                return False
            evidence = json.loads(previous["evidence"])
            old = evidence["message"]
            if (old.get("speaker") != "发言者待核对" or old.get("kind") != "thread"
                    or old.get("at") != datetime.fromtimestamp(sent, timezone.utc).isoformat()
                    or body != old.get("text") or body != _text(body)):
                return False
            old["speaker"] = speaker
            changed = db.execute(
                """UPDATE project_sources SET evidence=? WHERE project_id=? AND source_key=?
                   AND version=? AND evidence=? AND state='indexed'""",
                (encode(evidence), binding["project_id"], key, version, previous["evidence"]),
            ).rowcount
            if changed:
                trace(db, None, "seatalk_thread", "pass", "message_author_restored")
            return bool(changed)
        if isinstance(reply_share_id, str) and RESOURCE_ID.fullmatch(reply_share_id):
            link_id = reply_share_id
        else:
            link_id = self.thread_id if self.callback_group_id is not None and not binding["mention_only"] else mid
        entry = {
            "kind": "thread", "title": "SeaTalk 线程", "at": datetime.fromtimestamp(sent, timezone.utc).isoformat(),
            "anchor": "已编辑" if edited == version and version > sent else "", "speaker": speaker, "offset": 0,
            "url": "" if binding["mention_only"] and not reply_share_id else _link(link_id), "text": _text(body),
            "thread_root_link": link_id == self.thread_id,
        }
        if self.dynamic:
            entry["anchor"] = f"第 {binding['slot']} 条" + (" · 已编辑" if entry["anchor"] else "")
        db.execute(
            """INSERT INTO project_sources(project_id,source_key,version,state,evidence,statements)
               VALUES (?, ?, ?, 'indexed', ?, '[]')""",
            (binding["project_id"], key, version, encode({"message": entry})),
        )
        trace(db, None, "seatalk_thread", "pass", "message_version_indexed")
        return True

    def _refresh_binding(self, db, payload):
        binding = _binding(db, self.owner, self.thread_id)
        if self.reader and binding and (
            binding["binding_key"], binding["thread_id"], binding["state"], binding["since"], payload["chat"]
        ) == (payload["binding_key"], self.thread_id, "active", payload["since"], self.owner):
            return binding
        return None

    def refresh(self, store, payload):
        cursor, count = None, 0
        for _ in range(_MAX_PAGES):
            with store.connect() as db:
                binding = self._refresh_binding(db, payload)
            if not binding:
                return "线程绑定或同步状态已变更，本次补同步已取消。"
            try:
                messages, cursor = self.reader(binding["group_id"], self.callback_thread_id, cursor)
            except SeaTalkError as error:
                with store.connect(write=True) as db:
                    trace(db, None, "seatalk_thread", "warn", str(error))
                if str(error) == "thread_access_denied":
                    return "SeaTalk 拒绝读取该线程。请核对单线程读取权限和 Bot 的群成员资格。"
                return f"补同步中断，本次已归档 {count} 条新增或更新消息。稍后可再次发送「补同步线程」。"
            with store.connect(write=True) as db:
                binding = self._refresh_binding(db, payload)
                if not binding:
                    return "线程绑定或同步状态已变更，本次补同步已取消。"
                count += sum(self._index(db, binding, message) for message in messages)
            if not cursor:
                break
        with store.connect(write=True) as db:
            trace(db, None, "seatalk_thread", "warn" if cursor else "pass",
                  "thread_more_pages" if cursor else "thread_refresh_complete")
        result = f"补同步完成，本次归档 {count} 条新增或更新消息。"
        if cursor:
            result = f"本次已读取前 {_MAX_PAGES} 页，归档 {count} 条新增或更新消息。仍有未读页。"
        if self.clock() - binding["since"] > _REPLY_HISTORY:
            result += "SeaTalk 只提供最近七天内可见的回复，更早的消息可能有缺口。"
        return result


def _mentioned(message):
    tagged = message["text"].get("mentioned_list")
    return (isinstance(tagged, list) and any(
        isinstance(person, dict) and str(person.get("username", "")).casefold() == "aparecium"
        and not person.get("employee_code") for person in tagged
    ))


def _speaker(sender, owner):
    # Only sender metadata can identify the author. Mentions identify recipients.
    for field in ("username", "name"):
        value = sender.get(field)
        if isinstance(value, str) and re.fullmatch(r"[\w .()（）'·|-]{1,80}", value) and value.strip() not in ("", "我", "发言者待核对"):
            return value.strip()
    email = sender.get("email")
    if isinstance(email, str) and len(email) <= 254:
        match = re.fullmatch(r"([a-zA-Z0-9][a-zA-Z0-9._+-]{0,63})@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", email)
        if match:
            return match[1].lower()
    return "我" if sender.get("employee_code") == owner else "发言者待核对"


def _message_body(message):
    if not isinstance(message, dict) or message.get("tag") != "text":
        return None
    sender, text = message.get("sender"), message.get("text")
    if not isinstance(sender, dict) or sender.get("sender_type", 1) != 1 or not isinstance(text, dict):
        return None
    body = text.get("plain_text")
    if isinstance(body, str) and 0 < len(body) <= 16000 and body.strip():
        return body
    return None
