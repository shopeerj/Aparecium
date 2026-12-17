"""Pair one authenticated thread mention with a DM registration only after the owner's choice."""
import re
import secrets

from ...storage import enqueue, trace
from ..meeting_notes import detail_text
from .threads import _link

# Persist the offered choice even if other registrations disappear before the reply.
_NUMBERED, _BARE_ALLOWED, _EXPLICIT_ONLY = range(3)
WINDOW = 600
RETENTION = 7 * 86400
_CHOICE = re.compile(r"确认绑定(?:线程)?(?:\s+([1-9][0-9]{0,11}))?")
_REVIEW = "请发「线程状态」核对待确认的项目和链接，再按提示回复。"
_EXPLICIT = "有多条讨论无法区分。请在目标线程发「@Aparecium 绑定 根消息链接」，明确要同步哪一条。"


def recover(db, owner):
    """Old proof rows include rejected mentions too. Only the old delivered mismatch prompt is evidence."""
    if not db.execute("INSERT OR IGNORE INTO settings VALUES ('thread_review_migrated',1)").rowcount:
        return
    pending = db.execute("SELECT * FROM project_thread_binding WHERE owner=? AND state='pending'", (owner,)).fetchall()
    if len(pending) != 1:
        return
    # No reliable event timestamps on legacy proofs. Do not resurrect retired registrations.
    proofs = db.execute(
        """SELECT p.*,j.job_key FROM project_thread_proof p
           JOIN jobs j ON j.job_key='thread-prompt:'||p.message_id
           WHERE p.owner=? AND j.kind='send' AND j.state='done'""", (owner,),
    ).fetchall()
    if len(proofs) != 1 or db.execute(
        """SELECT 1 FROM trace WHERE stage='seatalk_thread' AND reason IN ('owner_unbound','bot_removed')
           UNION ALL SELECT 1 FROM project_thread_binding WHERE owner=? AND slot>?""",
        (owner, pending[0]["slot"]),
    ).fetchone():
        return
    p = proofs[0]
    # At least one pending registration existed when that prompt was sent. Exclude any
    # intervening activation that could have consumed a different pending registration.
    if db.execute("SELECT 1 FROM project_thread_binding WHERE owner=? AND bound_at>=?",
                  (owner, pending[0]["since"])).fetchone():
        return
    _save(db, owner, p["group_id"], p["callback_id"], p["message_id"], pending[0]["since"], pending)
    db.execute("""UPDATE project_thread_review SET prompt_key=?,
                  prompt_name=(SELECT name FROM projects WHERE id=project_thread_review.project_id)
                  WHERE owner=?""", (p["job_key"], owner))
    trace(db, None, "seatalk_thread", "pass", "legacy_mention_recovered", cost=0)


def _save(db, owner, group, callback, mid, sent, rows):
    db.executemany(
        """INSERT INTO project_thread_review
           (owner,group_id,callback_id,message_id,sent_at,binding_key,project_id)
           VALUES(?,?,?,?,?,?,?)""",
        [(owner, group, callback, mid, sent, r["binding_key"], r["project_id"]) for r in rows],
    )


def _options(registry, db):
    now = int(registry.clock())
    return db.execute(
        """SELECT b.slot,b.project_id,n.local_number,b.thread_id,b.binding_key,p.name,r.group_id,r.callback_id,r.message_id,
                  r.sent_at,r.prompt_key,r.prompt_at,r.prompt_name,r.short_reply
           FROM project_thread_review r
           JOIN project_thread_proof v USING(owner,group_id,callback_id,message_id)
           JOIN project_thread_binding b ON b.owner=r.owner AND b.binding_key=r.binding_key AND b.project_id=r.project_id
           JOIN project_thread_number n ON n.binding_key=b.binding_key AND n.owner=b.owner AND n.project_id=b.project_id
           JOIN projects p ON p.owner=b.owner AND p.id=b.project_id
           WHERE r.owner=? AND b.state='pending' AND b.since<=r.sent_at AND r.sent_at BETWEEN ? AND ?
             AND b.thread_id IS NOT ? AND b.thread_id<>r.callback_id AND b.thread_id<>r.message_id
           ORDER BY b.slot""",
        (registry.owner, now-RETENTION, now+30, registry.thread_id),
    ).fetchall()


def _ambiguous(rows):
    return len({(r["group_id"], r["callback_id"]) for r in rows}) > 1


def _busy(db, owner):
    return db.execute(
        """SELECT 1 FROM project_pending WHERE owner=? AND chat=?
           UNION ALL SELECT 1 FROM join_confirmation WHERE owner=? AND chat=?""",
        (owner, owner, owner, owner),
    ).fetchone() is not None


def prompt(registry, db, key, *, slots=None, listed=False):
    rows = _options(registry, db)
    visible = [r for r in rows if slots is None or r["slot"] in slots]
    if not visible:
        return ""
    db.execute("UPDATE project_thread_review SET prompt_at=NULL,prompt_key=NULL WHERE owner=?", (registry.owner,))
    if _ambiguous(rows):
        return _EXPLICIT
    if len({r["project_id"] for r in visible}) > 1:
        return "多个项目等待确认。请先发送「/项目名：线程状态」核对对应链接，再确认绑定。"
    mode = _NUMBERED
    if len(visible) == 1:
        mode = _EXPLICIT_ONLY if _busy(db, registry.owner) else _BARE_ALLOWED
    db.executemany(
        """UPDATE project_thread_review SET prompt_at=?,prompt_key=?,prompt_name=?,short_reply=?
           WHERE owner=? AND binding_key=?""",
        [(int(registry.clock()), key, r["name"], mode, registry.owner, r["binding_key"]) for r in visible],
    )
    if len(visible) == 1:
        r = visible[0]
        choice = "确认" if mode == _BARE_ALLOWED else "确认绑定"
        return (f"**要把你提及我的讨论同步到「{detail_text(r['name'])}」吗？**\n\n"
                f"请核对根消息链接。\n{_link(r['thread_id'])}\n\n"
                f"如果是同一条讨论，请在 10 分钟内回复「{choice}」。只同步确认后的新回复。")
    options = "" if listed else "\n\n".join(
        f"{r['local_number']}. {_link(r['thread_id'])}" for r in visible)
    return (f"**请核对「{detail_text(visible[0]['name'])}」的待确认链接**\n\n" + options +
            f"\n\n在 10 分钟内回复「确认绑定 序号」，例如「确认绑定 {visible[0]['local_number']}」。")


def request(registry, db, group, callback, mid, sent):
    rows = [r for r in registry._rows(db) if r["state"] == "pending"
            and r["thread_id"] != registry.thread_id and r["since"] <= sent]
    now = int(registry.clock())
    if not rows or not now-RETENTION <= sent <= now+30:
        return False
    # Another callback may be a different discussion. Never let the most recent one win.
    db.execute("""DELETE FROM project_thread_review WHERE owner=? AND
                  (sent_at<? OR (group_id=? AND callback_id=?))""",
               (registry.owner, now-RETENTION, group, callback))
    _save(db, registry.owner, group, callback, mid, sent, rows)
    key = "thread-review:" + secrets.token_hex(16)
    text = prompt(registry, db, key)
    if not text:
        return False
    enqueue(db, key, "send", payload={"chat": registry.owner, "text": text})
    trace(db, None, "seatalk_thread", "pass", "private_confirmation_requested", cost=0)
    return True


def answer(registry, db, job, text, *, dm_task=None):
    """Called only for an authenticated private message, before Zoom or the model can interpret it."""
    bare = text == "确认"
    choice = _CHOICE.fullmatch(text)
    if not bare and not choice:
        return None
    owner = registry.owner
    rows = _options(registry, db)
    if not rows:
        return None if bare else "没有可确认的线程提及。请发「线程状态」查看绑定进度。"
    if _ambiguous(rows):
        return _EXPLICIT
    if bare and _busy(db, owner):
        return _REVIEW
    rows = [r for r in rows if r["prompt_key"]]
    if len({r["project_id"] for r in rows}) > 1:
        return _REVIEW
    if choice and choice[1]:
        rows = [r for r in rows if r["local_number"] == int(choice[1])]
    if len(rows) != 1:
        return _REVIEW
    row = rows[0]
    delivery = db.execute(
        "SELECT id FROM jobs WHERE job_key=? AND kind='send' AND state='done' AND id<?",
        (row["prompt_key"], job["id"]),
    ).fetchone()
    if not delivery:
        return _REVIEW
    if dm_task is not None and not db.execute(
            "SELECT 1 FROM dm_jobs WHERE job=? AND task=?", (delivery["id"], dm_task)).fetchone():
        return "请回到核对链接的原任务线程确认，或在私聊发「/线程状态」重新核对。"
    now = int(registry.clock())
    if row["prompt_name"] != row["name"] or (bare and row["short_reply"] != _BARE_ALLOWED):
        return _REVIEW
    if row["prompt_at"] is None:
        # A pre-upgrade mismatch warning did not ask for a generic yes.
        if bare or not choice[1] or row["local_number"] != row["slot"] or not row["prompt_key"].startswith("thread-prompt:"):
            return _REVIEW
    elif choice and not choice[1] and row["short_reply"] == _NUMBERED:
        return _REVIEW
    elif not 0 <= now - row["prompt_at"] <= WINDOW:
        return _REVIEW
    if bare and db.execute(
        "SELECT 1 FROM jobs WHERE kind IN ('seatalk','send') AND id>? AND id<?", (delivery[0], job["id"]),
    ).fetchone():
        return _REVIEW
    group, callback = row["group_id"], row["callback_id"]
    if (registry.legacy and callback in (registry.thread_id, registry.legacy.callback_thread_id)) or db.execute(
        """SELECT 1 FROM project_thread_binding WHERE owner=? AND
           (thread_id=? OR (group_id=? AND callback_thread_id=?))
           UNION ALL SELECT 1 FROM project_thread_offer WHERE owner=? AND thread_id=?""",
        (owner, callback, group, callback, owner, callback),
    ).fetchone():
        return "这条讨论已有其他登记。请发「线程状态」核对归属。"
    sync = registry._sync(row["thread_id"], route=(group, callback))
    # The provider only reports whole seconds. Exclude the ambiguous second of the DM.
    sync._activate(db, group, row["message_id"], row["sent_at"], accept_from=max(now, row["sent_at"]) + 1)
    trace(db, None, "seatalk_thread", "pass", "private_confirmation_accepted", cost=0)
    return sync._active_text(row["name"])
