"""Poll one separately approved SeaTalk group and retain sourced project quotes."""
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from ...seatalk import RESOURCE_ID, SeaTalkError
from ...storage import encode, trace
from ..meeting_notes import detail_text
from . import _GROUP_BIND
from .threads import _epoch, _message_body
from .tracker import _text


GUIDE_SECTION = (
    "同步指定 SeaTalk 群聊",
    "- **绑定群聊**　发「项目名：绑定群聊」，关联本轮获准读取的群。\n"
    "- **查群消息**　发「项目名：查看原文 关键词」。\n"
    "- **管理同步**　发「群聊状态」查看进度，也可「同步群聊」「暂停群聊同步」「继续群聊同步」或「解绑群聊」。",
)
_CONTROL = {"群聊状态", "同步群聊", "暂停群聊同步", "继续群聊同步", "解绑群聊"}
_POLL_SECONDS = 60
_OVERLAP_SECONDS = 300
_HISTORY_SECONDS = 7 * 86400


class GroupSync:
    def __init__(self, owner, profile, reader, *, clock=time.time):
        if not isinstance(profile, dict):
            raise ValueError("an approved SeaTalk group profile is required")
        group, name, url = profile.get("group_id"), profile.get("name"), profile.get("url")
        if not isinstance(group, str) or not RESOURCE_ID.fullmatch(group):
            raise ValueError("invalid approved SeaTalk group ID")
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("invalid approved SeaTalk group name")
        if url is not None:
            if not isinstance(url, str) or len(url) > 512 or any(char.isspace() for char in url):
                raise ValueError("invalid SeaTalk group share link")
            parsed = urlsplit(url)
            if (parsed.scheme, parsed.netloc) != ("https", "link.seatalk.io"):
                raise ValueError("invalid SeaTalk group share link")
        self.owner, self.group_id, self.name, self.url = owner, group, name.strip(), url
        self.reader, self.clock = reader, clock

    @staticmethod
    def is_binding(command):
        return _GROUP_BIND.fullmatch(command) is not None

    @staticmethod
    def manages(command):
        return command in _CONTROL

    def _binding(self, db):
        return db.execute(
            """SELECT b.*,p.name FROM project_group_binding AS b JOIN projects AS p ON p.id=b.project_id
               WHERE b.owner=? AND p.owner=b.owner""", (self.owner,),
        ).fetchone()

    def _hide(self, db, binding):
        db.execute(
            """INSERT OR IGNORE INTO project_unavailable_files(project_id,source_key)
               SELECT project_id,source_key FROM project_sources WHERE project_id=? AND source_key LIKE ?""",
            (binding["project_id"], f"seatalk-group:{binding['binding_key']}:%"),
        )

    def _revoke(self, db, binding, reason):
        self._hide(db, binding)
        db.execute("UPDATE project_group_binding SET state='revoked', cursor=NULL WHERE owner=?", (self.owner,))
        trace(db, None, "seatalk_group", "warn", reason)

    def removed(self, db, group_id, timestamp):
        if group_id != self.group_id or not _epoch(timestamp):
            return False
        binding = self._binding(db)
        if (not binding or binding["state"] == "revoked" or binding["group_id"] != group_id
                or timestamp < binding["bound_at"]):
            return False
        self._revoke(db, binding, "bot_removed_from_approved_group")
        return True

    def command(self, db, content, project=None):
        match = _GROUP_BIND.fullmatch(content)
        if not match and content not in _CONTROL:
            return None
        binding = self._binding(db)
        if binding and binding["group_id"] != self.group_id and content != "解绑群聊":
            return "当前还有一条其他群的绑定。请先发「解绑群聊」。"
        if match:
            if match[1] and match[1].strip("「」").strip() != self.name:
                return "请核对本轮获准读取的群名。"
            if binding:
                return f"当前群聊登记在「{detail_text(binding['name'])}」。要更换，请先发「解绑群聊」。"
            now = int(self.clock())
            db.execute(
                """INSERT INTO project_group_binding(owner,project_id,binding_key,group_id,state,bound_at,since,
                   checkpoint,newest,next_poll) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)""",
                (self.owner, project["id"], secrets.token_hex(16), self.group_id, now, now, now, now, now),
            )
            trace(db, None, "seatalk_group", "pass", "owner_bound_approved_group")
            return (f"已将获准的群「{detail_text(self.name)}」绑定到「{detail_text(project['name'])}」。"
                    "从本次绑定开始读取新消息。")
        if not binding:
            return "还没有绑定群聊。发送「项目名：绑定群聊」可开始。"
        return self._control(db, content, project, binding)

    def _control(self, db, command, project, binding):
        name = detail_text(binding["name"])
        if project is not None and project["id"] != binding["project_id"]:
            return f"当前群聊归入「{name}」。"
        if command == "解绑群聊":
            self._hide(db, binding)
            db.execute("DELETE FROM project_group_binding WHERE owner=?", (self.owner,))
            return f"已解除「{name}」的群聊绑定，并停用相应原文引用。"
        if binding["state"] == "revoked":
            return "群聊读取权限已失效。请核对授权后重新绑定。"
        if command == "群聊状态":
            state = "同步已暂停" if binding["state"] == "paused" else "正在读取新消息"
            suffix = f"\n\n{binding['notice']}" if binding["notice"] else ""
            return f"**{name}｜{state}**\n\n绑定群　{detail_text(self.name)}{suffix}"
        if command == "暂停群聊同步":
            db.execute("UPDATE project_group_binding SET state='paused',cursor=NULL WHERE owner=?", (self.owner,))
            return f"已暂停「{name}」的群聊同步，先前的原文仍可查。"
        if command == "继续群聊同步":
            if binding["state"] == "paused":
                now = int(self.clock()) + 1
                db.execute(
                    """UPDATE project_group_binding SET state='active',since=?,checkpoint=?,newest=?,next_poll=?,
                       notice=NULL WHERE owner=?""", (now, now, now, now, self.owner),
                )
            return f"已继续同步「{name}」的群聊，接收恢复后的消息。"
        if binding["state"] != "active":
            return "群聊同步已暂停。发送「继续群聊同步」可恢复。"
        db.execute("UPDATE project_group_binding SET next_poll=? WHERE owner=?", (int(self.clock()), self.owner))
        return "正在读取该群的新消息。可以发送「群聊状态」查看结果。"

    def _current(self, db, before):
        binding = self._binding(db)
        return binding is not None and tuple(binding[key] for key in ("binding_key", "state", "since", "cursor")) == tuple(
            before[key] for key in ("binding_key", "state", "since", "cursor")
        )

    def poll(self, store):
        now = int(self.clock())
        with store.connect() as db:
            before = self._binding(db)
        if not before or before["group_id"] != self.group_id or before["state"] != "active" or now < before["next_poll"]:
            return False
        try:
            messages, cursor = self.reader(self.group_id, before["cursor"])
        except SeaTalkError as error:
            with store.connect(write=True) as db:
                if self._current(db, before):
                    if str(error) == "group_access_denied":
                        self._revoke(db, before, "group_read_access_denied")
                    else:
                        db.execute(
                            "UPDATE project_group_binding SET next_poll=?,cursor=NULL,notice=? WHERE owner=?",
                            (now + _POLL_SECONDS, "最近一次读取暂未完成，将继续尝试。", self.owner),
                        )
                        trace(db, None, "seatalk_group", "warn", "group_read_retry")
            return True
        with store.connect(write=True) as db:
            if self._current(db, before):
                self._apply_page(db, before, messages, cursor, now)
        return True

    def _apply_page(self, db, binding, messages, cursor, now):
        cutoff = max(binding["since"], binding["checkpoint"] - _OVERLAP_SECONDS)
        newest, hit_cutoff = binding["newest"], False
        for message in messages:
            sent = message.get("message_sent_time") if isinstance(message, dict) else None
            if not _epoch(sent) or sent > now + 60:
                continue
            if sent < cutoff:
                hit_cutoff = True
                break
            newest = max(newest, sent)
            self._index(db, binding, message)
        notice = None
        if cursor and not hit_cutoff and cursor != binding["cursor"]:
            db.execute(
                "UPDATE project_group_binding SET cursor=?,newest=?,next_poll=?,notice=? WHERE owner=?",
                (cursor, newest, now + 1, "正在读取同一批的后续消息。", self.owner),
            )
            return
        if cursor and not hit_cutoff:
            notice = "平台游标未推进，将重新检查该批消息。"
            newest = binding["checkpoint"]
        elif now - (binding["last_poll"] or binding["checkpoint"]) > _HISTORY_SECONDS:
            notice = "SeaTalk 仅提供最近七天可见的群消息，之前可能有缺口。"
        db.execute(
            """UPDATE project_group_binding SET cursor=NULL, checkpoint=?, newest=?, next_poll=?, last_poll=?,
               notice=? WHERE owner=?""", (newest, newest, now + _POLL_SECONDS, now, notice, self.owner),
        )
        trace(db, None, "seatalk_group", "pass" if not notice else "warn", "group_page_round_finished")

    def _index(self, db, binding, message):
        body = _message_body(message)
        mid, sent = message.get("message_id"), message["message_sent_time"]
        if body is None or not isinstance(mid, str) or not RESOURCE_ID.fullmatch(mid):
            return
        edited = message["text"].get("last_edited_time")
        version = edited if _epoch(edited) and edited > sent else sent
        key = f"seatalk-group:{binding['binding_key']}:{mid}"
        prior = db.execute(
            "SELECT MAX(version) FROM project_sources WHERE project_id=? AND source_key=?",
            (binding["project_id"], key),
        ).fetchone()[0]
        if prior is not None and prior >= version:
            return
        speaker = message["sender"].get("name")
        if message["sender"].get("employee_code") == self.owner:
            speaker = "RJ"
        elif isinstance(speaker, str) and speaker.strip() and len(speaker) <= 80:
            speaker = _text(speaker.strip())
        else:
            speaker = "发言者待核对"
        entry = {"kind": "group", "title": self.name, "speaker": speaker,
                 "at": datetime.fromtimestamp(sent, timezone.utc).isoformat(), "offset": 0,
                 "anchor": "已编辑" if version > sent else "", "url": self.url, "text": _text(body)}
        db.execute(
            """INSERT INTO project_sources(project_id,source_key,version,state,evidence,statements)
               VALUES (?, ?, ?, 'indexed', ?, '[]')""",
            (binding["project_id"], key, version, encode({"message": entry})),
        )
