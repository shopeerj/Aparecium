"""Route authenticated SeaTalk chats to independent project workflows."""
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from threading import Lock

from .project_pilot import ProjectPilot
from .seatalk import ACK, SeaTalkSmoke
from .skills.project_progress.threads import EVENTS as THREAD_EVENTS
from .storage import trace


MEMBER_DIRECTORY = "private-users"
EMPLOYEE_CODE = re.compile(r"[A-Za-z0-9_-]{1,128}")
EMPLOYEE_EMAIL = re.compile(r"[A-Za-z0-9._+%-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def load_private_users(path):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError
        users = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(users, list) or any(
            not isinstance(user, str) or len(user) > 254 or
            not (EMPLOYEE_CODE.fullmatch(user) or EMPLOYEE_EMAIL.fullmatch(user)) for user in users
        ):
            raise ValueError
        users = tuple(user.lower() if "@" in user else user for user in users)
        if len(set(users)) != len(users):
            raise ValueError
        return users
    except (OSError, ValueError, RecursionError):
        raise ValueError("员工名单须是本机本人可读的 JSON 文件，列出不重复的员工邮箱或 SeaTalk employee_code。") from None


def private_member_bindings(db, app_id, private_users):
    emails = {user for user in private_users if "@" in user}
    if not emails or not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='seatalk_private_members'"
    ).fetchone():
        return {}
    return {employee: email for employee, email in db.execute(
        "SELECT employee_code,email FROM seatalk_private_members WHERE app_id=?", (app_id,)
    ) if email in emails}


def _member_state(state_dir, employee_code):
    return state_dir / MEMBER_DIRECTORY / hashlib.sha256(employee_code.encode()).hexdigest()


def _private_directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("员工状态目录须由本人独占。")
    return path


@contextmanager
def resident_lock(state_dir):
    """Serialize resident workers sharing the same local project directory."""
    import fcntl

    lock = state_dir / "resident.lock"
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as run:
        try:
            fcntl.flock(run, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("此项目目录已有 Aparecium 常驻进程。") from None
        yield


def check_private_dispatch(state_dir, owner, private_users, approval, *, shared=False):
    if shared and approval:
        raise ValueError("团队代听与单场授权不能同时使用。")
    recipient = (approval.employee_code or owner) if approval else owner
    if recipient != owner and recipient not in private_users:
        raise ValueError("这场派会授权的员工不在私聊名单中。")
    target = state_dir if recipient == owner else _member_state(state_dir, recipient)
    root = state_dir / MEMBER_DIRECTORY
    allowed = {state_dir, *(_member_state(state_dir, employee) for employee in private_users)}
    directories = [state_dir]
    if root.exists() or root.is_symlink():
        directories.extend(_private_directory(path) for path in _private_directory(root).iterdir()
                           if re.fullmatch(r"[0-9a-f]{64}", path.name))
    for directory in directories:
        store = directory / "workflow.sqlite3"
        if not store.is_file():
            continue
        with closing(sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            saved = db.execute("""SELECT a.approval_id, m.zoom_url, m.id, m.closed, m.bot_id
                FROM meeting_dispatch_approvals a JOIN meetings m ON m.id=a.meeting_id
                WHERE a.approval_id=? OR a.usage_complete=0""", (approval.id if approval else "",)).fetchall()
        for identifier, url, meeting_id, closed, bot_id in saved:
            if shared and identifier.startswith("team:") and directory in allowed:
                continue
            if approval and identifier == approval.id:
                if directory != target or approval.url != url:
                    raise ValueError("已登记的派会授权与原账号或会议链接不一致。")
            elif not closed or bot_id or _unresolved_dispatch(directory, meeting_id):
                raise ValueError("有一场代听尚未结清。请保留原派会授权，等待会议与用量处理完成。")
    return recipient


def _unresolved_dispatch(directory, meeting_id):
    receipts = directory / "provider.sqlite3"
    if not receipts.is_file():
        return False
    with closing(sqlite3.connect(receipts.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT 1 FROM live_receipts WHERE operation=? AND state IN ('started','uncertain')",
                          (f"dispatch:{meeting_id}",)).fetchone() is not None


class TeamPilot(SeaTalkSmoke):
    def __init__(self, inbox_path, state_dir, config, codex_executable, *, private_users=(), client=None,
                 model=None, recall=None, recall_approval=None, team_credit=None, **owner_options):
        if (recall_approval is not None) + (team_credit is not None) != int(recall is not None):
            raise ValueError("派会需要 Recall 连接，并选择单场授权或团队额度。")
        if private_users and owner_options.get("sample_meetings"):
            raise ValueError("名单试点与样例派会须使用各自的项目目录。")
        super().__init__(inbox_path, config, client=client)
        self.member_emails = frozenset(user for user in private_users if "@" in user)
        with self.store.connect(write=bool(self.member_emails or recall)) as db:
            existing = db.execute("SELECT employee_code FROM seatalk_owner WHERE app_id=?",
                                  (config.app_id,)).fetchone()
            if self.member_emails:
                db.execute("""CREATE TABLE IF NOT EXISTS seatalk_private_members (
                    app_id TEXT NOT NULL, employee_code TEXT NOT NULL, email TEXT NOT NULL,
                    PRIMARY KEY (app_id, employee_code), UNIQUE (app_id, email)
                )""")
            self.member_bindings = private_member_bindings(db, config.app_id, private_users)
            self.dispatch_names = {}
            if recall:
                db.execute("""CREATE TABLE IF NOT EXISTS seatalk_dispatch_names (
                    app_id TEXT NOT NULL, employee_code TEXT NOT NULL, local_part TEXT NOT NULL,
                    PRIMARY KEY (app_id, employee_code))""")
                self.dispatch_names = dict(db.execute(
                    "SELECT employee_code,local_part FROM seatalk_dispatch_names WHERE app_id=?", (config.app_id,)))
        if not existing or (config.employee_code and config.employee_code != existing[0]):
            raise ValueError("Aparecium 缺少已验证的私聊归属。")
        owner = existing[0]
        self.explicit_members = frozenset((owner, *(user for user in private_users if "@" not in user)))
        recipients = self.explicit_members | self.member_bindings.keys()
        self.team_credit = team_credit
        self.team_recall = recall if team_credit else None
        recipient = check_private_dispatch(state_dir, owner, recipients - {owner}, recall_approval,
                                           shared=team_credit is not None)
        self.primary = ProjectPilot(inbox_path, state_dir, config, codex_executable, client=self.client, model=model,
                                    recall=recall if recipient == owner else None,
                                    recall_approval=recall_approval if recipient == owner else None,
                                    team_credit=team_credit, **owner_options)
        self.workflow_store = self.primary.workflow_store
        self.state_dir = state_dir
        self.codex_executable = codex_executable
        self.member_model = model
        self.private_tasks = owner_options.get("private_tasks", False)
        self.private_intent = owner_options.get("private_intent", False)
        self.multi_thread = owner_options.get("multi_thread", False)
        self.member_pdf_uploads = owner_options.get("pdf_uploads")
        self.members_lock = Lock()
        self.pilots = {owner: self.primary}
        for employee in sorted(recipients - {owner}):
            self.pilots[employee] = self._member_pilot(
                employee, recall=recall if recipient == employee else None,
                recall_approval=recall_approval if recipient == employee else None,
            )
        self.turns = deque(self.pilots.values())
        for employee, pilot in self.pilots.items():
            self._set_dispatch_name(pilot, self.member_bindings.get(employee))

    def _set_dispatch_name(self, pilot, email):
        if not pilot.recall_poller:
            return
        employee = pilot.owner
        local = self.dispatch_names.get(employee)
        if isinstance(email, str) and len(email) <= 254 and EMPLOYEE_EMAIL.fullmatch(email):
            verified = email.partition("@")[0].lower()
            if len(verified) <= 64 and verified != local:
                local = verified
                with self.store.connect(write=True) as db:
                    db.execute("INSERT OR REPLACE INTO seatalk_dispatch_names VALUES (?,?,?)",
                               (self.config.app_id, employee, local))
                self.dispatch_names[employee] = local
        if local:
            # Older thread evidence used "我" for this verified owner. Never use a custom Zoom name.
            pilot.thread_username = local
            pilot.workflow.services.bot_name = f"{local}'s Aparecium Bot"

    def _member_pilot(self, employee, *, recall=None, recall_approval=None):
        directory = _member_state(self.state_dir, employee)
        _private_directory(directory.parent, create=True)
        _private_directory(directory, create=True)
        member_config = replace(self.config, employee_code=employee)
        inbox = directory / "inbox.sqlite3"
        member = SeaTalkSmoke(inbox, member_config, client=self.client)
        with member.store.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO seatalk_owner VALUES (?, ?)", (self.config.app_id, employee))
        return ProjectPilot(inbox, directory, member_config, self.codex_executable, client=self.client,
                            model=self.member_model, pdf_uploads=self.member_pdf_uploads,
                            private_intent=self.private_intent, private_tasks=self.private_tasks,
                            multi_thread=self.multi_thread,
                            recall=self.team_recall if self.team_credit else recall,
                            recall_approval=recall_approval, team_credit=self.team_credit)

    def receive_authenticated_event(self, envelope):
        if (isinstance(envelope, dict) and envelope.get("app_id") == self.config.app_id
                and isinstance(envelope.get("event"), dict)):
            kind = envelope.get("event_type")
            event = envelope["event"]
            employee = event.get("employee_code")
            if (kind in ("user_enter_chatroom_with_bot", "message_from_bot_subscriber")
                    and isinstance(employee, str)):
                try:
                    if employee not in self.explicit_members and not self._admit_member(
                            envelope.get("event_id"), employee, event.get("email")):
                        return 200, ACK, False
                    self._set_dispatch_name(self.pilots[employee], event.get("email"))
                except (OSError, sqlite3.OperationalError):
                    return 503, {"error": "temporarily unavailable"}, False
        return super().receive_authenticated_event(envelope)

    def _admit_member(self, event_id, employee, email):
        if (not EMPLOYEE_CODE.fullmatch(employee) or not isinstance(email, str) or not email.isascii()
                or not isinstance(event_id, str) or not 1 <= len(event_id) <= 128):
            return False
        email = email.lower()
        if email not in self.member_emails:
            return False
        with self.members_lock:
            if employee in self.pilots:
                return self.member_bindings.get(employee) == email
            with self.store.connect(write=True) as db:
                keys = (self.config.app_id, employee, email)
                inserted = db.execute("INSERT OR IGNORE INTO seatalk_private_members VALUES (?,?,?)", keys)
                if inserted.rowcount:
                    trace(db, None, "seatalk_member", "pass", "private_email_bound_to_employee_code")
                elif not db.execute("SELECT 1 FROM seatalk_private_members WHERE app_id=? AND employee_code=? AND email=?",
                                    keys).fetchone():
                    return False
            pilot = self._member_pilot(employee)
            self.member_bindings[employee] = email
            self.pilots[employee] = pilot
            self.turns.append(pilot)
            return True

    def receive_enter(self, event_id, employee_code):
        pilot = self.pilots.get(employee_code)
        return pilot.receive_enter(event_id, employee_code) if pilot else (200, ACK, False)

    def receive_command(self, event_id, employee_code, content, *, sent_at=None, thread_id=None):
        pilot = self.pilots.get(employee_code)
        if not pilot:
            return 200, ACK, False
        return pilot.receive_command(event_id, employee_code, content, sent_at=sent_at, thread_id=thread_id)

    def receive_file(self, event_id, employee_code, file, *, thread_id=None):
        pilot = self.pilots.get(employee_code)
        return pilot.receive_file(event_id, employee_code, file, thread_id=thread_id) if pilot else (200, ACK, False)

    def receive_group_event(self, kind, timestamp, event):
        if kind not in THREAD_EVENTS:
            return None
        # Signed sender metadata only. Do not admit users, query a directory or use Zoom aliases.
        message = event.get("message")
        sender = message.get("sender") if isinstance(message, dict) else None
        code = sender.get("employee_code") if isinstance(sender, dict) else None
        with self.members_lock:
            pilots = list(self.pilots.values())
            if isinstance(code, str) and code in self.pilots and not any(
                    sender.get(field) for field in ("username", "name", "email")):
                email = self.member_bindings.get(code)
                local = email.partition("@")[0] if email else self.dispatch_names.get(code)
                if local:
                    event = dict(event, message=dict(message, sender=dict(sender, username=local)))
        if not self.multi_thread:
            return self.primary.receive_group_event(kind, timestamp, event)
        # A group event never admits a new member. Each existing user checks their own routes.
        handled = accepted = retry = False
        for pilot in pilots:
            result = pilot.receive_group_event(kind, timestamp, event)
            if result is not None:
                handled = True
                retry |= result[0] == 503
                accepted |= result[2]
        if retry:
            return 503, {"error": "temporarily unavailable"}, accepted
        return (200, ACK, accepted) if handled else None

    def run_workers(self, stop, wake):
        """Bound parallelism across owners, serialize state transitions within each owner."""
        running = {}

        def advance(pilot):
            for _ in range(8):
                if stop.is_set() or not pilot.step():
                    return
            wake.set()

        with ThreadPoolExecutor(2, "notes") as notes, ThreadPoolExecutor(4, "private") as private:
            while not stop.is_set():
                wake.wait(0.25)
                wake.clear()
                with self.members_lock:
                    pilots = tuple(self.pilots.values())
                for pilot in pilots:
                    if pilot in running:
                        if not running[pilot].done():
                            continue
                        running.pop(pilot).result()
                    pilot.workflow.notes_pool = notes
                    running[pilot] = private.submit(advance, pilot)

    def step(self):
        with self.members_lock:
            count = len(self.turns)
        for _ in range(count):
            with self.members_lock:
                pilot = self.turns[0]
                self.turns.rotate(-1)
            if pilot.step():
                return True
        return False
