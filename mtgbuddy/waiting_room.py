"""Zoom waiting-room notices and explicit retries for shared-credit meetings."""
import time
from datetime import datetime

from .recall import DEFAULT_BOT_NAME, TEAM_WAIT_SECONDS
from .storage import enqueue, trace
from .team_credit import team_dispatch_id

REMINDER_SECONDS = 180
RETRY_WINDOW = 600
COMMANDS = {"重试入会", "重试代听", "retry join"}
WAIT_STATES = {"ready", "joining_call", "in_waiting_room"}
TIMEOUT_CODES = {"timeout_exceeded_waiting_room", "call_ended_by_platform_waiting_room_timeout"}


def epoch(stamp):
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError, OSError, OverflowError):
        return None


def observe(workflow, meeting, changes):
    """Only called on an authoritative, currently waiting snapshot."""
    stamp = time.time()
    arrived = next(c for c in changes if c["code"] == "in_waiting_room")
    start = epoch(arrived.get("created_at") or arrived.get("updated_at"))
    if not start or start > stamp:
        start = stamp
    mid = meeting["id"]
    with workflow.store.connect(write=True) as db:
        current = workflow._meeting(db, mid)
        if not eligible(workflow, current) or current["bot_id"] != meeting["bot_id"]:
            return False
        db.execute("INSERT OR IGNORE INTO meeting_waiting(meeting_id,entered_at) VALUES (?,?)", (mid, start))
        start = db.execute("SELECT entered_at FROM meeting_waiting WHERE meeting_id=?", (mid,)).fetchone()[0]
        if not start or stamp >= start + TEAM_WAIT_SECONDS:
            return False
        later = stamp >= start + REMINDER_SECONDS
        key = f"waiting:{mid}:" + ("reminder" if later else "arrival")
        workflow.wait_snapshot = (key, stamp)
        if later:
            db.execute("UPDATE jobs SET state='blocked' WHERE job_key=? AND state IN ('queued','paused')",
                       (f"waiting:{mid}:arrival",))
        previous = db.execute("SELECT state FROM jobs WHERE job_key=?", (key,)).fetchone()
        if previous and previous[0] != "paused":
            return False
        title = "已在 Zoom 等候室等待 3 分钟或以上" if later else "已进入 Zoom 等候室"
        receipt = workflow.services.lookup(f"dispatch:{mid}") or {}
        name = receipt.get("bot_name") or workflow.services.bot_name or DEFAULT_BOT_NAME
        text = (f"**{title}**\n\n请主持人在「参会者 → 等候室」放行 {name}。"
                "\n\n最多等待 10 分钟，等待期间会消耗团队额度。如需退出，请发「停止代听」。")
        enqueue(db, key, "send", mid, {"chat": meeting["chat"], "text": text,
                                      "wait_until": start + (TEAM_WAIT_SECONDS if later else REMINDER_SECONDS)})
        trace(db, mid, "waiting_room", "pass", "reminder_queued" if later else "arrival_queued", cost=0)
        return True


def eligible(workflow, meeting):
    return bool(workflow.binding.team_credit and meeting and meeting["bot_id"] and not meeting["closed"]
                and not meeting["leave_requested"] and not meeting["problem"] and not meeting["admitted"] and not meeting["recording_id"]
                and not meeting["end_reason"] and meeting["sender"] == workflow.binding.sender
                and meeting["chat"] == workflow.binding.chat)


def notice_guard(workflow, meeting, job, payload):
    now = time.time()
    if not eligible(workflow, meeting) or now >= payload["wait_until"]:
        return "blocked"
    # A queued notice cannot survive a restart without a fresh poll.
    snapshot = workflow.wait_snapshot
    if not snapshot or snapshot[0] != job["job_key"] or not 0 <= now - snapshot[1] < 15:
        return "paused"
    return None


def cancel_notices(db, mid):
    db.execute("""UPDATE jobs SET state='blocked' WHERE meeting_id=? AND kind='send'
                  AND job_key IN (?,?) AND state IN ('queued','paused')""",
               (mid, f"waiting:{mid}:arrival", f"waiting:{mid}:reminder"))


def timeout(db, meeting, event):
    ended = epoch(event.get("ended_at"))
    if not ended or not 0 <= time.time() - ended < RETRY_WINDOW:
        return
    db.execute("""INSERT INTO meeting_waiting(meeting_id,timeout_at) VALUES (?,?)
                  ON CONFLICT(meeting_id) DO UPDATE SET timeout_at=excluded.timeout_at""", (meeting["id"], ended))


def offer_deadline(db, meeting):
    if (not meeting["closed"] or meeting["problem"] != "waiting_room_timeout" or meeting["admitted"]
            or meeting["recording_id"] or not meeting["bot_id"] or meeting["end_reason"]):
        return None
    row = db.execute("SELECT timeout_at FROM meeting_waiting WHERE meeting_id=?", (meeting["id"],)).fetchone()
    if row and row[0] and 0 <= time.time() - row[0] < RETRY_WINDOW:
        return row[0] + RETRY_WINDOW
    return None


def retry(workflow, db, job, event):
    """A private command can retry only its own last confirmed timeout."""
    meeting = db.execute("SELECT * FROM meetings ORDER BY id DESC LIMIT 1").fetchone()

    def refuse(reason, text):
        trace(db, None, "waiting_retry", "warn", reason, cost=0)
        workflow._reply(db, job, event, text)

    invalid = "没有可直接重试的等候室超时记录。需要代听时，请重新发送完整邀请链接。"
    if not (workflow.binding.team_credit and meeting and meeting["sender"] == event["sender"]
            and meeting["chat"] == event["chat"] and meeting["project_id"]):
        return refuse("no_team_scope", invalid)
    if not meeting["closed"]:
        return refuse("active", "已有会议正在处理。发送「会议状态」查看进度。")
    deadline = offer_deadline(db, meeting)
    if not deadline:
        return refuse("no_fresh_timeout", invalid)
    row = db.execute("""SELECT w.offered_at,a.approval_id,a.usage_complete FROM meeting_waiting w
                        JOIN meeting_dispatch_approvals a USING(meeting_id)
                        JOIN projects p ON p.id=? AND p.owner=?
                        WHERE w.meeting_id=?""", (meeting["project_id"], event["sender"], meeting["id"])).fetchone()
    sent = event.get("retry_sent_at")
    if (not row or row["approval_id"] != team_dispatch_id(meeting) or not row["offered_at"]
            or type(sent) is not int or sent < row["offered_at"] or sent > time.time() + 5
            or sent >= deadline):
        return refuse("stale_or_changed", invalid)
    if not row["usage_complete"]:
        return refuse("pending_usage", "上一场还在结算。请稍后再发「重试入会」。")
    if db.execute("""SELECT 1 FROM private_invites JOIN project_pending USING(event_id) WHERE owner=? AND chat=?
                     UNION ALL SELECT 1 FROM join_confirmation WHERE owner=? AND chat=? AND expires>?""",
                  (event["sender"], event["chat"], event["sender"], event["chat"], time.time())).fetchone():
        return refuse("ambiguous", "还有待选项目的邀请。请先处理该邀请，再决定是否重试。")
    if workflow._accept_meeting(db, job, event, meeting["zoom_url"], project_id=meeting["project_id"],
                                retry_until=deadline):
        trace(db, meeting["id"], "waiting_retry", "pass", "explicit_retry_accepted", cost=0)
