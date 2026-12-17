"""Authenticated private task routing. Group message IDs never confer DM authority."""
import re
import time
from urllib.parse import urlsplit

from . import invitations, private_intent, waiting_room
from .recall import DEFAULT_BOT_NAME
from .skills import project_progress as projects
from .skills.meeting_notes import detail_text
from .storage import trace


def setup(store):
    with store.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS dm_name(
            owner TEXT PRIMARY KEY, name TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS dm_tasks(
            id INTEGER PRIMARY KEY, owner TEXT NOT NULL, chat TEXT NOT NULL, title TEXT NOT NULL,
            root TEXT UNIQUE, created INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS dm_jobs(
            job INTEGER PRIMARY KEY, task INTEGER NOT NULL REFERENCES dm_tasks(id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS dm_bindings(
            binding_key TEXT PRIMARY KEY, task INTEGER NOT NULL REFERENCES dm_tasks(id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS dm_join(
            task INTEGER PRIMARY KEY REFERENCES dm_tasks(id), project TEXT NOT NULL, label TEXT NOT NULL,
            url TEXT NOT NULL, name TEXT NOT NULL, policy TEXT NOT NULL, prompt TEXT UNIQUE,
            expires REAL NOT NULL, offered INTEGER)""")


def task_for(db, job):
    row = db.execute("SELECT task FROM dm_jobs WHERE job=?", (job["id"],)).fetchone()
    if not row and job["meeting_id"]:
        row = db.execute("""SELECT task FROM dm_jobs d JOIN jobs j ON j.id=d.job
                            WHERE j.job_key=?""", (f"dispatch:{job['meeting_id']}",)).fetchone()
    return row[0] if row else None


def watermark(db):
    return db.execute("SELECT COALESCE(MAX(id),0) FROM jobs").fetchone()[0]


def inherit(db, job, before):
    # Only jobs inserted by this handler in its exclusive SQLite write transaction.
    if task := task_for(db, job):
        db.execute("INSERT OR IGNORE INTO dm_jobs SELECT id,? FROM jobs WHERE id>?", (task, before))


def remember_binding(db, owner, event_id, binding_key):
    # Binding callbacks arrive in a later transaction. Scope to this exact
    # registration, never a project name or the most recent invitation.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dm_bindings'").fetchone():
        return
    row = _event_task(db, event_id)
    if row and row["owner"] == row["chat"] == owner:
        db.execute("INSERT OR IGNORE INTO dm_bindings VALUES (?,?)", (binding_key, row["id"]))


def _binding_task(db, job, owner):
    key = job["job_key"]
    if key.startswith("thread-bound:"):
        keys = [key.partition(":")[2]]
    elif key.startswith("thread-review:"):
        keys = [r[0] for r in db.execute(
            "SELECT binding_key FROM project_thread_review WHERE owner=? AND prompt_key=?", (owner, key))]
    else:
        return None
    if len(keys) != 1:
        return None
    row = db.execute("""SELECT d.task FROM dm_bindings d JOIN project_thread_binding b USING(binding_key)
                        JOIN dm_tasks t ON d.task=t.id AND b.owner=t.owner
                        WHERE b.owner=? AND t.chat=? AND d.binding_key=?""", (owner, owner, keys[0])).fetchone()
    return row[0] if row else None


def _event_task(db, event_id):
    return db.execute("""SELECT t.* FROM dm_tasks t JOIN dm_jobs d ON d.task=t.id
                         JOIN jobs j ON j.id=d.job WHERE j.job_key IN (?,?) AND j.kind='seatalk'
                         AND json_extract(j.payload,'$.id')=?""",
                      ("seatalk:" + event_id, event_id, event_id)).fetchone()


def _title(event, text):
    if event.get("pdf"):
        return "PDF 导入"
    if private_intent.quick_help(text):
        return "使用指南" if re.search(r"[\u3400-\u9fff]", text) else "Aparecium guide"
    if re.search(r"(?:^|[：:])\s*(?:备注[：:]|note:)", text, re.I):
        return "项目备注"
    if "查看原文" in text or "查看历史原文" in text:
        return "原文查询"
    if "线程" in text or "绑定" in text:
        return "线程纪要" if "纪要" in text else "线程管理"
    if "查看纪要" in text or "重试纪要" in text or "会议 纪要" in text:
        return "会议纪要"
    if invitations.ZOOM.search(text) or "代听" in text or "会议" in text:
        return "会议代听"
    if text.startswith(("/改名", "/参会名", "/恢复默认名")):
        return "Zoom 参会名"
    if text.startswith("/"):
        return "项目管理" if "项目" in text else "Aparecium 助手"
    if projects._is_query(text) or re.search(r"进展|待办|原文|progress|tasks", text, re.I):
        return "项目查询"
    return "项目材料"


def dispatch_name(workflow, db):
    row = db.execute("SELECT name FROM dm_name WHERE owner=?", (workflow.binding.sender,)).fetchone()
    return row[0] if row else getattr(workflow.services, "bot_name", None) or DEFAULT_BOT_NAME


def _rename(workflow, db, event, text):
    if text == "恢复默认名":
        db.execute("DELETE FROM dm_name WHERE owner=?", (event["sender"],))
    elif text != "参会名":
        match = re.fullmatch(r"改名 +([\w][\w .'-]{0,23})", text)
        if not match or ".." in match[1] or not any(c.isalnum() for c in match[1]):
            return "请输入 /改名 小鹿。名字限 1 至 24 个字，可用中英文、数字、空格、点、短横线和下划线。"
        name = match[1]
        if not re.search(r"\bbot$", name, re.I):
            name += " · Bot"
        db.execute("INSERT OR REPLACE INTO dm_name VALUES(?,?)", (event["sender"], name))
    return (f"你的 Zoom 参会名为「{detail_text(dispatch_name(workflow, db))}」。仅对你下一次及之后派出的 Bot 生效。"
            "\n\n发送「/改名 小鹿」修改，或发「/恢复默认名」。")


def propose(workflow, db, job, event, project, url, english=False):
    task = task_for(db, job)
    if not task or not project or not invitations.link(url):
        return "请在私聊中重新发送完整的 Zoom 参会链接。"
    tail = urlsplit(url).path.rsplit("/", 1)[-1][-4:]
    label = detail_text(project["name"])
    name = dispatch_name(workflow, db)
    db.execute("UPDATE dm_join SET url='' WHERE expires<=?", (time.time(),))
    if not db.execute("""INSERT OR IGNORE INTO dm_join VALUES(?,?,?,?,?,?,?,?,NULL)""",
                      (task, project["id"], project["name"], url, name, invitations.policy(workflow.binding),
                       "reply:" + job["job_key"], time.time()+invitations.TTL)).rowcount:
        return "每条任务线程只处理一场邀请。请在私聊主窗口发送新邀请。"
    trace(db, None, "join_confirmation", "pass", "task_confirmation_required", cost=0)
    if english:
        cost = " This uses the team's Recall balance." if workflow.binding.team_credit else ""
        return (f"**{label} · Zoom …{tail}**\n\nName · {detail_text(name)}.{cost}\n\n"
                "Reply /confirm in this thread within 2 minutes to join, or /cancel. I haven't joined yet.")
    cost = "代听会使用团队共享额度。" if workflow.binding.team_credit else ""
    return (f"**{label}｜Zoom 尾号 {tail}**\n\n参会名　{detail_text(name)}\n{cost}\n\n"
            "尚未派会。请在 2 分钟内在本线程发送「/确认代听」，或发送「/取消」。")


def _confirm(workflow, db, job, event, task, command):
    row = db.execute("SELECT * FROM dm_join WHERE task=?", (task,)).fetchone()
    if not row or not row["url"] or not event.get("dm_thread"):
        return "未发起代听。请在对应的邀请线程内按提示操作。"
    if command in ("取消", "cancel"):
        db.execute("UPDATE dm_join SET expires=0,url='' WHERE task=?", (task,))
        return "已取消代听邀请。"
    sent = event.get("retry_sent_at")
    if not (row["offered"] and type(sent) is int and row["offered"] <= sent <= time.time()+5
            and time.time() < row["expires"] and row["policy"] == invitations.policy(workflow.binding)
            and dispatch_name(workflow, db) == row["name"]
            and db.execute("SELECT 1 FROM jobs WHERE job_key=? AND state='done' AND id<?",
                           (row["prompt"], job["id"])).fetchone()
            and db.execute("SELECT 1 FROM projects WHERE id=? AND name=? AND owner=?",
                           (row["project"], row["label"], event["sender"])).fetchone()):
        return "无法核对本次确认，未发起代听。请在私聊主窗口重新发送邀请。"
    db.execute("UPDATE dm_join SET expires=0,url='' WHERE task=?", (task,))
    workflow._accept_meeting(db, job, event, row["url"], project_id=row["project"],
                             confirmed_until=row["expires"])
    return None


def _management(workflow, command):
    return (command in private_intent._CONTROLS or private_intent._RESERVED.match(command)
            or command.casefold() in waiting_room.COMMANDS
            or re.match(r"^(?:改名|恢复默认名|参会名|确认绑定(?:线程)?|确认代听|confirm join|确认|取消|cancel|confirm)(?:\s|$)", command, re.I)
            or projects._THREAD_CONTROL.fullmatch(command) or projects._GROUP_BIND.fullmatch(command)
            or (workflow.group_sync and workflow.group_sync.manages(command))
            or (workflow.thread_sync and workflow.thread_sync.manages(command)))


def _new_task(db, job, owner, chat, title):
    task = job["id"]
    db.execute("INSERT INTO dm_tasks VALUES(?,?,?,?,NULL,?)", (task, owner, chat, title, int(time.time())))
    db.execute("INSERT INTO dm_jobs VALUES(?,?)", (task, task))
    return task


def prepare(workflow, db, job, event, shortcuts):
    """Return a validated legacy command or handle the request here."""
    if "thread_project" in event:
        _new_task(db, job, event["sender"], event["chat"], "线程绑定")
        return event
    text = event["text"].strip()
    slash = text.startswith("/")
    command = projects._project_command(text[1:] if slash else text)
    choices = private_intent._projects(db, event)
    scope, content = projects._scoped_input(command, choices)
    managed = (command in shortcuts or _management(workflow, command)
               or (scope and _management(workflow, content)))
    owner, chat = event["sender"], event["chat"]
    read = (private_intent.direct_read(text, choices)
            if workflow.project_tracker and not event.get("pdf") else None)

    def reply(message):
        if message:
            workflow._reply(db, job, event, message)

    task = None
    if root := event.get("dm_thread"):
        row = db.execute("SELECT id FROM dm_tasks WHERE root=? AND owner=? AND chat=?", (root, owner, chat)).fetchone()
        if not row:
            return reply("无法核对这条任务线程。请在私聊主窗口重新发起，未执行操作。")
        task = row[0]
    if task:
        db.execute("INSERT INTO dm_jobs VALUES(?,?)", (job["id"], task))
    # Listing is read-only even with a pending material or Zoom confirmation.
    directory = re.fullmatch(r"/线程列表(?:\s+(.+))?", text)
    if not event.get("pdf") and (directory or projects._THREAD_LIST.fullmatch(content)):
        target = directory[1] if directory else scope
        if not task:
            _new_task(db, job, owner, chat, "线程列表")
        if not workflow.thread_sync or not workflow.thread_sync.multi:
            return reply("当前未开启多线程列表。")
        matches = projects._matches(choices, target) if target else []
        if target and len(matches) != 1:
            return reply("请用完整项目名查询，例如「Atlas：线程列表」。发「/我的项目」查看项目名称。")
        result = workflow.thread_sync.directory(db, matches[0] if matches else None)
        return reply(result)
    if read:
        section, locale, selector = read
        matches = projects._matches(choices, selector) if selector else []
        english = locale == "en"
        if not task:
            title = ("My projects" if english else "我的项目") if section == "directory" else (
                "Project query" if english else "项目查询")
            if len(matches) == 1:
                title += "｜" + detail_text(matches[0]["name"])[:40]
            _new_task(db, job, owner, chat, title)
        private_intent._remember_language(db, event, locale)
        trace(db, None, "private_intent", "pass", "local_" + section, cost=0)
        if section == "directory" or not choices:
            return private_intent.send_directory(workflow, db, job, event, choices, english)
        if selector and len(matches) != 1:
            return reply("Please use the full project name. See /我的项目." if english else
                         "有多个项目匹配，请用完整项目名查询。发送「/我的项目」查看列表。")
        plan = {"section": section, "term": "", "locale": locale}
        return reply(private_intent.read_project(db, event, matches[0] if matches else None, plan))
    if managed and not slash:
        return reply("管理操作需要以 / 开头。请在原消息前加上 / 再发送，例如「/我的项目」。尚未执行操作。")
    if slash and not managed and not (text in ("/help", "/会议") or text.startswith("/会议 ")
                                     or text.split()[0] in workflow.team_views):
        return reply("未识别这条指令。输入 /help 查看支持的用法。")
    if text in ("/help", "/会议", "/会议 帮助") and not task:
        return event
    pending = projects.current_pending(db, event)
    if pending and (re.fullmatch(r"#?\d+", projects._key(command))
                    or re.match(r"^(?:选择项目|新建项目|新建\s*「)", command)
                    or command == "取消这条" or projects._matches(choices, command)):
        previous = _event_task(db, pending["event_id"])
        if previous:
            if task and task != previous["id"]:
                return reply("待选项目的消息在另一条任务线程。请回到该线程继续。")
            task = previous["id"]
    if not task:
        title = _title(event, text)
        if scope and len(matches := projects._matches(choices, scope)) == 1:
            title += "｜" + detail_text(matches[0]["name"])[:40]
        elif text.startswith("/新建项目 ") and re.fullmatch(r"[\w .-]{1,40}", text[6:]):
            title += "｜" + detail_text(text[6:])
        if text.split() and text.split()[0] in workflow.team_views:
            title = text.split()[0][1:]
        task = _new_task(db, job, owner, chat, title)
    db.execute("INSERT OR IGNORE INTO dm_jobs VALUES(?,?)", (job["id"], task))
    if slash and command.casefold() in ("确认代听", "confirm", "取消", "cancel"):
        return reply(_confirm(workflow, db, job, event, task, command.casefold()))
    if slash and (command in ("恢复默认名", "参会名") or command.startswith("改名")):
        return reply(_rename(workflow, db, event, command))
    if command.casefold() in waiting_room.COMMANDS:
        if db.execute("SELECT 1 FROM dm_join WHERE expires>?", (time.time(),)).fetchone():
            return reply("还有其他待确认的邀请。请先在对应线程处理，再决定是否重试。")
        latest = db.execute("SELECT * FROM jobs WHERE kind='dispatch' ORDER BY id DESC LIMIT 1").fetchone()
        if not latest or task_for(db, latest) != task:
            return reply("请在原会议超时提醒所在的任务线程内发送「/重试入会」。")
    if slash and re.match(r"^(?:确认代听|confirm|cancel|取消)(?:\s|$)", command, re.I):
        return reply("请直接在邀请线程内发送「/确认代听」或「/取消」，无需附加文字。")
    if managed and slash:
        return {**event, "text": command, "management": True}
    return event


def guide(workflow, english=False):
    if english:
        lines = ["**Aparecium guide**", "**Start here**\nOpen task cards for next steps. "
                 "Use / for commands only.",
                 "**Projects**\nCreate “/新建项目 Atlas” or ask “What projects do I have?”. Reply with the project number or name.",
                 "**Zoom**\nSend the link → pick a project → check the meeting and name. "
                 "Reply /confirm or /cancel in that thread within 2 min. Host admission and recording permission apply.\n"
                 "Name /改名 Luna · View /参会名 · Reset /恢复默认名\n"
                 "Status /会议状态 · Stop /停止代听 for partial notes if transcribed. View /查看纪要 · Retry /重试纪要\n"
                 "Waiting uses credit. Alerts at entry and 3 min. After 10 min, retry with /重试入会 within 10 min.",
                 "**Materials and queries**\nSend “Atlas: Note: update” or ask “What are the open tasks for Atlas?”"]
        if workflow.guidance.tips.get("pdf"):
            lines.append("Attach a PDF here and choose its project.")
        if workflow.thread_sync:
            if not workflow.thread_sync.multi:
                lines.append("**Threads**\nUse /线程状态 to check the configured thread. Ask “Atlas: 线程纪要” for a summary.")
            else:
                lines.append("**Threads**\nSend “/Atlas: 绑定 root-link”. Mention @Aparecium 绑定 there once. "
                         "Check /线程状态. Ask “Atlas: 线程列表” for links or “Atlas: 线程纪要” for a summary. Choose only if prompted.")
    else:
        lines = ["**Aparecium 使用指南**",
                 "**先从这里开始**\n主窗口发起任务 → 打开标题卡 → 在线程里继续。管理指令加 /，材料和问题直接发。\n"
                 "发「/新建项目 Atlas」创建项目。问「我有哪些项目？」或发「/我的项目」查看列表。请替换示例名 Atlas。",
                 "01　**会议代听**\n发 Zoom 链接 → 选项目 → 核对会议和参会名。\n"
                 "2 分钟内在任务线程发「/确认代听」或「/取消」。主持人放行并允许录制后开始代听。\n"
                 "- 改名「/改名 小鹿」 · 查看「/参会名」 · 重置「/恢复默认名」\n"
                 "- 进度「/会议状态」 · 提前退出「/停止代听」，有可用转录时自动发片段纪要。\n"
                 "- 看纪要「/查看纪要」 · 「待确认」核对单条内容，「待复核」可发「/重试纪要」。\n"
                 "等候消耗额度。进入时和第 3 分钟提醒。等满 10 分钟退出后，10 分钟内可在原线程发「/重试入会」。",
                 "02　**添加材料**\n直接发「Atlas：备注内容」，或发材料后回编号或全名选项目。\n"
                 "- 连续录入「/接下来发的都归 Atlas」→「/结束录入」\n- 跳过「/取消这条」"]
        if workflow.guidance.tips.get("pdf"):
            lines[-1] += "\n- 上传 PDF　文件按钮 → 选 PDF → 选项目。同名重传更新。"
        lines.append("03　**查进展和原话**\n看结论、分歧和下一步「Atlas：最新进展？」\n查待办「Atlas：有哪些待办？」\n核对出处「Atlas：查看原文 关键词」")
        if workflow.thread_sync:
            if not workflow.thread_sync.multi:
                lines.append("04　**同步讨论**\n用「/线程状态」查看指定线程。发「Atlas：线程纪要」看摘要。")
            else:
                lines.append("04　**同步讨论**\n① 私聊发「/Atlas：绑定 线程链接」。\n"
                         "② 在目标线程发「@Aparecium 绑定」，已发过可跳过。\n"
                         "③ 在私聊发「/线程状态」，核对链接后按提示确认。\n"
                         "- 看链接「Atlas：线程列表」 · 看摘要「Atlas：线程纪要」\n"
                         "- 同一项目有多条时，再按提示选一条。\n"
                         "- 管理「/Atlas：暂停线程同步」「/Atlas：继续线程同步」「/Atlas：解绑线程」")
    if workflow.guidance.tips.get("workspace"):
        lines.append("Send an approved document link to import or refresh it." if english else
                     "发送已获准的材料链接导入，重发同一链接可刷新。")
    if workflow.team_views:
        commands = sorted(workflow.team_views)
        lines.append(("**Shortcuts** · Add a project name" if english else "**快捷查询**　命令后加项目名")
                     + "\n" + " ".join(commands))
    lines.append("Type /help to view this guide again." if english else "发送 /help 可再次查看指南。")
    return "\n\n".join(lines)


def instructions(text):
    """Adapt only control prompts. Never rewrite a quote, note or model result."""
    if text.startswith("**这场会议归哪个项目？"):
        text = (text.replace("选定项目后会发起代听并使用可用额度。请在 2 分钟内选择。",
                             "请在 2 分钟内选择项目。选好后还需确认代听。")
                .replace("即可代听", "选择项目").replace("创建并代听", "创建并继续"))
    return re.sub(r"([「“])(?=(?:新建项目|取消这条|选择项目|接下来发的都归|结束录入|我的项目|查看项目|"
                  r"会议状态|停止代听|查看纪要|重试纪要|重试入会|retry join|(?:项目名：|Atlas: )?绑定|"
                  r"确认绑定|确认[」”]|线程状态|暂停线程同步|继续线程同步|解除绑定|解绑线程|补同步线程))",
                  r"\1/", text)


def delivery(workflow, db, job, payload):
    if (payload.get("pending_event") or payload.get("retry_offer")
            or job["job_key"].startswith(("thread-review:", "thread-prompt:"))
            or (job["job_key"].startswith("reply:seatalk:") and db.execute(
                "SELECT 1 FROM jobs WHERE job_key=? AND json_extract(payload,'$.text') LIKE '/%'",
                (job["job_key"][6:],)).fetchone() and not any(
                payload.get(key) for key in ("note_page", "thread_minutes_scope", "quote_scope")
            ) and "｜会议纪要" not in payload["text"] and "｜项目" not in payload["text"])
            or payload["text"].startswith(("**这场会议归哪个项目", "**这条消息归哪个项目", "**你的项目",
                                           "**Which project?", "**会议纪要待复核", "**要把你提及我"))):
        payload = {**payload, "text": instructions(payload["text"])}

    task = task_for(db, job)
    if payload.get("pending_event"):
        original = _event_task(db, payload["pending_event"])
        if original:
            task = original["id"]
    if not task and job["job_key"].startswith(("thread-bound:", "thread-review:", "thread-prompt:")):
        task = _binding_task(db, job, workflow.binding.sender)
        if task:
            db.execute("INSERT INTO dm_jobs VALUES(?,?)", (job["id"], task))
        else:
            task = _new_task(db, job, workflow.binding.sender, workflow.binding.chat, "核对线程绑定")
    if not task:
        return payload
    row = db.execute("SELECT * FROM dm_tasks WHERE id=? AND owner=? AND chat=?",
                     (task, workflow.binding.sender, workflow.binding.chat)).fetchone()
    if not row:
        return None
    root = row["root"]
    if root is None:
        title = row["title"]
        receipt = workflow._receipt(db, {"job_key": f"dm-root:{task}", "meeting_id": job["meeting_id"]},
                                    "send", {"chat": row["chat"], "card_title": title,
                                             "text": f"**{title}**\n\n打开本线程查看下一步和处理结果。"})
        root = (receipt or {}).get("message_id")
        if not root or not db.execute("UPDATE OR IGNORE dm_tasks SET root=? WHERE id=?", (root, task)).rowcount:
            trace(db, job["meeting_id"], "private_task", "warn", "missing_root_receipt", cost=0)
            if db.execute("SELECT 1 FROM dm_join WHERE prompt=?", (job["job_key"],)).fetchone():
                return {"chat": row["chat"], "text": "暂时无法创建任务线程，未发起代听。请稍后重发邀请。"}
            return payload
    return {**payload, "dm_thread": root}


def offered(db, job, payload):
    if payload.get("dm_thread"):
        db.execute("UPDATE dm_join SET offered=? WHERE prompt=?", (int(time.time()), job["job_key"]))
