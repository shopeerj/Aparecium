"""Route a private user's commands and signed events to one verified thread at a time."""
import hashlib
import re
import time

from ...seatalk import RESOURCE_ID
from ...storage import enqueue
from ..meeting_notes import detail_text
from . import _THREAD_CONTROL, _THREAD_MINUTES, thread_confirmation, thread_minutes
from .threads import (
    MENTION, REMOVED, ThreadSync, _BIND, _MENTION_BIND, _binding, _epoch, _link,
    _message_body, _mentioned, _source_prefix, _withdraw_offers, thread_root,
)


_CONFIRM = re.compile(r"\s*(?:@\s*Aparecium\s+)?绑定(?:线程)?\s+(https?://\S+)\s*", re.I)
_STATE = {"pending": "待确认", "active": "同步中", "paused": "已暂停"}
_GUIDE = (
    "同步 SeaTalk 线程",
    "- **私聊绑定**　发「项目名：绑定 根消息链接」或「绑定 根消息链接」再选项目。可重复添加。\n"
    "- **确认同步**　在目标线程发「@Aparecium 绑定」，回私聊核对链接并回复「确认」。已提及可发「线程状态」继续确认，多条时按提示发「确认绑定 2」。\n"
    "- **线程内发起**　发「@Aparecium 绑定到 项目名」或「@Aparecium 绑定」再回私聊选项目。\n"
    "- **总结**　发「线程状态」查序号，再发「项目名：线程纪要 2」。只有一条时可省略序号。仅整理同步后收到的文字回复，不含绑定指令。\n"
    "- **管理**　发「暂停线程同步 2」「继续线程同步 2」或「解绑线程 2」。",
)


def _removal_key(group):
    # Event order is not guaranteed. Keep only the last removal time for this group.
    return "thread_removed:" + hashlib.sha256(group.encode()).hexdigest()


class ThreadRegistry:
    multi = True
    guide = _GUIDE
    is_binding = staticmethod(ThreadSync.is_binding)

    def __init__(self, owner, legacy=None):
        self.owner = owner
        self.legacy = legacy
        self.thread_id = legacy.thread_id if legacy else None  # Old queued jobs only.
        self.reader = legacy.reader if legacy else None
        self.clock = time.time

    @staticmethod
    def manages(command):
        return bool(_THREAD_CONTROL.fullmatch(command))

    @staticmethod
    def binding_error(command):
        match = _BIND.fullmatch(command)
        if match:
            try:
                thread_root(match[1] or "")
            except ValueError as error:
                return str(error)
        return None

    def existing_status(self, db, link):
        root = thread_root(link)
        row = _binding(db, self.owner, root)
        if not row:
            return None
        if row["state"] == "pending":
            return self._sync(root)._pending_text(row["name"])
        return self._list([row], "**该线程已登记**")

    def cancel(self, db, command):
        match = _BIND.fullmatch(command)
        if match and not self.binding_error(command):
            root = thread_root(match[1])
            db.execute("DELETE FROM project_thread_offer WHERE owner=? AND thread_id=?", (self.owner, root))

    def _sync(self, root, row=None, route=None):
        if self.legacy and root == self.thread_id:
            return self.legacy
        if row and row["callback_thread_id"]:
            route = (row["group_id"], row["callback_thread_id"])
        mapping = {"shared_root_id": root, "group_id": route[0], "thread_id": route[1]} if route else None
        # The operator's read permission belongs to the legacy root only.
        return ThreadSync(self.owner, _link(root), clock=self.clock, callback_route=mapping, dynamic=True)

    def _rows(self, db, project=None):
        return db.execute(
            """SELECT b.*,p.name FROM project_thread_binding b
               JOIN projects p ON p.id=b.project_id AND p.owner=b.owner
               WHERE b.owner=? AND (? IS NULL OR b.project_id=?) ORDER BY b.slot""",
            (self.owner, project, project),
        ).fetchall()

    def _list(self, rows, heading):
        if not rows:
            return "没有匹配的线程。发「线程状态」查看已有绑定，或发「绑定 根消息链接」新增。"
        lines = [heading]
        for row in rows:
            label = f"{row['slot']}. {detail_text(row['name'])} · {_STATE[row['state']]}"
            if row["mention_only"]:
                label += " · 在线程内绑定"
            else:
                label += "\n" + _link(row["thread_id"])
            lines.append(label)
        return "\n\n".join(lines)

    def command(self, db, command, event_id, project=None):
        if self.is_binding(command):
            error = self.binding_error(command)
            if error:
                return error
            root = thread_root(_BIND.fullmatch(command)[1])
            return self._sync(root).command(db, command, event_id, project)

        control = _THREAD_CONTROL.fullmatch(command)
        minutes = _THREAD_MINUTES.fullmatch(command)
        if not control and not minutes:
            return None
        rows = self._rows(db, project["id"] if project else None)
        action, selector = (control[1], control[2]) if control else ("线程纪要", minutes[1])
        if selector:
            if re.fullmatch(r"[0-9]{1,12}", selector):
                rows = [r for r in rows if r["slot"] == int(selector)]
            else:
                try:
                    root = thread_root(selector)
                except ValueError as error:
                    return str(error)
                rows = [r for r in rows if r["thread_id"] == root]
        if action == "线程状态":
            question = thread_confirmation.prompt(self, db, "reply:seatalk:" + event_id,
                                                  slots={r["slot"] for r in rows}, listed=True)
            return self._list(rows, "**线程状态**") + ("\n\n" + question if question else "")
        if len(rows) != 1:
            return self._list(rows, f"请选择一条线程，在「{action}」后加空格和下方序号。")
        row = rows[0]
        if minutes:
            if not project or row["state"] == "pending":
                question = thread_confirmation.prompt(self, db, "reply:seatalk:" + event_id, slots={row["slot"]})
                return question or "该线程尚未确认同步。请在目标线程发「@Aparecium 绑定」，再按私聊提示确认。"
            if not db.execute(
                """SELECT 1 FROM project_sources WHERE project_id=? AND state='indexed'
                   AND instr(source_key, ?)=1 LIMIT 1""", (project["id"], _source_prefix(row)),
            ).fetchone():
                thread_minutes.record(db, None, False, "pass", "thread_has_no_messages")
                return thread_minutes.empty_reply(row["name"], row["since"], row["state"], row["slot"])
            enqueue(db, f"thread-minutes:{event_id}", "project_thread_minutes", payload={
                "chat": self.owner, "project_id": project["id"], "thread_id": row["thread_id"],
                "binding_key": row["binding_key"],
            })
            return f"正在整理「{detail_text(row['name'])}」第 {row['slot']} 条线程的讨论。"
        return self._sync(row["thread_id"], row).command(db, action, event_id, project)

    def refresh(self, store, payload):
        if self.legacy:
            return self.legacy.refresh(store, payload)
        return "没有可补同步的指定线程。"

    def relevant(self, db, kind, event):
        """Skip unrelated users before taking a workflow writer lock. Recheck inside receive."""
        if kind == REMOVED or (self.legacy and self.legacy.matches_event(event)):
            return True
        msg = event.get("message")
        if not _message_body(msg):
            return False
        if msg["sender"].get("employee_code") == self.owner and (kind == MENTION or _mentioned(msg)):
            return True
        group, callback = event.get("group_id"), msg.get("thread_id")
        return (isinstance(group, str) and isinstance(callback, str) and db.execute(
            """SELECT 1 FROM project_thread_binding
               WHERE owner=? AND group_id=? AND callback_thread_id=? AND state='active'""",
            (self.owner, group, callback),
        ).fetchone() is not None)

    def receive(self, db, kind, timestamp, event):
        group = event.get("group_id")
        if not isinstance(group, str) or not RESOURCE_ID.fullmatch(group):
            return False
        if kind == REMOVED:
            if not _epoch(timestamp):
                return False
            db.execute("""INSERT INTO settings(name,value) VALUES(?,?)
                          ON CONFLICT(name) DO UPDATE SET value=MAX(value,excluded.value)""",
                       (_removal_key(group), timestamp))
            changed = False
            for row in self._rows(db):
                if row["group_id"] == group:
                    sync = self._sync(row["thread_id"], row)
                    changed |= sync.receive(db, kind, timestamp, event)
            _withdraw_offers(db, self.owner, group, timestamp)
            return changed

        msg = event.get("message")
        body = _message_body(msg)
        if not body:
            return False
        callback, mid, sent = msg.get("thread_id"), msg.get("message_id"), msg.get("message_sent_time")
        if (not _epoch(sent) or not all(isinstance(v, str) and RESOURCE_ID.fullmatch(v)
                                       for v in (callback, mid)) or mid == callback):
            return False
        if db.execute("SELECT 1 FROM settings WHERE name=? AND value>=?", (_removal_key(group), sent)).fetchone():
            return False
        tagged = kind == MENTION or _mentioned(msg)
        proof = _CONFIRM.fullmatch(body) if tagged else None
        mention = _MENTION_BIND.fullmatch(body) if tagged else None
        if (proof or mention) and msg["sender"].get("employee_code") != self.owner:
            return False

        # Consume each authenticated confirmation once, even across unlink, restart and redelivery.
        if (proof or mention) and not db.execute(
            "INSERT OR IGNORE INTO project_thread_proof VALUES(?,?,?,?)",
            (self.owner, group, callback, mid),
        ).rowcount:
            return False

        # One callback pair cannot activate a different pending share (including the legacy route).
        if self.legacy and self.legacy.matches_event(event):
            return self.legacy.receive(db, kind, timestamp, event) if not proof else False
        row = db.execute(
            """SELECT * FROM project_thread_binding WHERE owner=? AND group_id=? AND callback_thread_id=?""",
            (self.owner, group, callback),
        ).fetchone()
        if row:
            if proof:
                enqueue(db, f"thread-conflict:{mid}", "send", payload={
                    "chat": self.owner,
                    "text": f"这条讨论已绑定。发「线程状态 {row['slot']}」核对归属。其他线程的绑定保持不变。",
                })
                return True
            if row["thread_id"] == self.thread_id:
                return False
            return self._sync(row["thread_id"], row).receive(db, kind, timestamp, event)
        if not proof and not mention:
            return False

        root = callback
        if proof:
            try:
                root = thread_root(proof[1])
            except ValueError:
                return False
        if self.legacy and (root == self.thread_id or callback in (self.thread_id, self.legacy.callback_thread_id)):
            return False
        pending = _binding(db, self.owner, root)
        if pending and (pending["state"] != "pending" or sent < pending["since"]):
            return False
        if proof:
            if not pending or db.execute(
                """SELECT 1 FROM project_thread_binding WHERE owner=? AND thread_id=? AND thread_id<>?
                   UNION ALL SELECT 1 FROM project_thread_offer WHERE owner=? AND thread_id=?""",
                (self.owner, callback, root, self.owner, callback),
            ).fetchone():
                return False
            # Delegate all state transitions to the same per-thread verifier.
            event = {**event, "message": {**msg, "text": {**msg["text"], "plain_text": "绑定"}}}
        elif not pending and not mention[1] and db.execute(
            "SELECT 1 FROM project_thread_binding WHERE owner=? AND state='pending'", (self.owner,),
        ).fetchone():
            return thread_confirmation.request(self, db, group, callback, mid, sent)
        sync = self._sync(root, route=(group, callback))
        return sync.receive(db, kind, timestamp, event)
