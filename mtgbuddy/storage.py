import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


_THREAD_TABLES = {
    "project_thread_binding": """CREATE TABLE IF NOT EXISTS project_thread_binding (
    slot INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(id),
    binding_key TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    group_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('pending', 'active', 'paused')),
    nonce TEXT,
    since INTEGER NOT NULL,
    expires INTEGER,
    bound_at INTEGER,
    binding_message TEXT,
    callback_thread_id TEXT,
    mention_only INTEGER NOT NULL DEFAULT 0,
    UNIQUE(owner, thread_id),
    UNIQUE(owner, group_id, callback_thread_id)
)""",
    "project_thread_offer": """CREATE TABLE IF NOT EXISTS project_thread_offer (
    owner TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    PRIMARY KEY(owner, thread_id)
)""",
}


def number_thread(db, owner, project_id, binding_key):
    # A retired number must never select a different binding after unlink/rebind.
    db.execute("""INSERT INTO project_thread_number
                  SELECT ?,?,?,COALESCE(MAX(local_number),0)+1 FROM project_thread_number
                  WHERE owner=? AND project_id=?""", (owner, project_id, binding_key, owner, project_id))


def _upgrade_threads(db):
    # Keep the original source keys, timestamps and offers in one write transaction.
    for table, ddl in _THREAD_TABLES.items():
        columns = list(db.execute(f"PRAGMA table_info({table})"))
        if [row["name"] for row in columns if row["pk"]] != ["owner"]:
            continue
        names = ",".join(row["name"] for row in columns)
        db.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
        db.execute(ddl)
        db.execute(f"INSERT INTO {table} ({names}) SELECT {names} FROM {table}_legacy")
        db.execute(f"DROP TABLE {table}_legacy")
    missing = db.execute(
        """SELECT b.owner,b.project_id,b.binding_key FROM project_thread_binding b
           LEFT JOIN project_thread_number n USING(owner,project_id,binding_key)
           WHERE n.local_number IS NULL ORDER BY b.slot"""
    ).fetchall()
    for row in missing:
        number_thread(db, *row)
    # Existing prompts offered account-wide numbers. Keep the proof, request a fresh choice.
    if missing:
        db.execute("""UPDATE project_thread_review SET prompt_at=NULL,prompt_key=NULL,short_reply=0
                      WHERE prompt_at IS NOT NULL""")


SCHEMA = ";\n".join(_THREAD_TABLES.values()) + ";\n" + """
CREATE TABLE IF NOT EXISTS project_thread_number (
    owner TEXT NOT NULL, project_id TEXT NOT NULL, binding_key TEXT NOT NULL,
    local_number INTEGER NOT NULL CHECK(local_number>0),
    PRIMARY KEY(owner,project_id,binding_key),
    UNIQUE(owner,project_id,local_number)
);
CREATE TABLE IF NOT EXISTS settings (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    UNIQUE(owner, name_key)
);
CREATE TABLE IF NOT EXISTS project_pending (
    id INTEGER PRIMARY KEY,
    event_id TEXT UNIQUE NOT NULL,
    owner TEXT NOT NULL,
    chat TEXT NOT NULL,
    content TEXT NOT NULL,
    received_at TEXT
);
CREATE TABLE IF NOT EXISTS project_chat_context (
    owner TEXT NOT NULL,
    chat TEXT NOT NULL,
    active_project TEXT REFERENCES projects(id),
    pending_id INTEGER REFERENCES project_pending(id) ON DELETE SET NULL,
    choices TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY(owner, chat)
);
CREATE TABLE IF NOT EXISTS private_invites (
    event_id TEXT PRIMARY KEY REFERENCES project_pending(event_id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    policy TEXT NOT NULL,
    offered_at REAL,
    offer_key TEXT,
    notice TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS recent_join_prompts (
    owner TEXT NOT NULL, chat TEXT NOT NULL, phrase TEXT NOT NULL, expires REAL NOT NULL,
    PRIMARY KEY(owner, chat, phrase)
);
CREATE TABLE IF NOT EXISTS join_confirmation (
    owner TEXT NOT NULL, chat TEXT NOT NULL, project_id TEXT NOT NULL REFERENCES projects(id),
    project_name TEXT NOT NULL, event_id TEXT NOT NULL, url TEXT NOT NULL,
    phrase TEXT NOT NULL, expires REAL NOT NULL, policy TEXT NOT NULL,
    PRIMARY KEY(owner, chat)
);
CREATE TABLE IF NOT EXISTS private_language (
    owner TEXT NOT NULL, chat TEXT NOT NULL, locale TEXT NOT NULL, PRIMARY KEY(owner, chat)
);
CREATE TABLE IF NOT EXISTS pending_query (
    event_id TEXT PRIMARY KEY REFERENCES project_pending(event_id) ON DELETE CASCADE,
    plan TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_materials (
    event_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    kind TEXT NOT NULL CHECK(kind IN ('note', 'link')),
    content TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_material_reads (
    event_id TEXT PRIMARY KEY REFERENCES project_materials(event_id),
    state TEXT NOT NULL CHECK(state IN ('read', 'failed')),
    source TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS project_uploads (
    event_id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    download_path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_sources (
    project_id TEXT NOT NULL REFERENCES projects(id),
    source_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('indexed', 'failed')),
    evidence TEXT NOT NULL,
    statements TEXT NOT NULL,
    fingerprint TEXT,
    PRIMARY KEY(project_id, source_key, version)
);
CREATE TABLE IF NOT EXISTS project_unavailable_files (
    project_id TEXT NOT NULL REFERENCES projects(id),
    source_key TEXT NOT NULL,
    PRIMARY KEY(project_id, source_key)
);
CREATE TABLE IF NOT EXISTS project_thread_proof (
    owner TEXT NOT NULL,
    group_id TEXT NOT NULL,
    callback_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY(owner,group_id,callback_id,message_id)
);
CREATE TABLE IF NOT EXISTS project_thread_review (
    owner TEXT NOT NULL,
    group_id TEXT NOT NULL,
    callback_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    binding_key TEXT NOT NULL,
    project_id TEXT NOT NULL,
    short_reply INTEGER NOT NULL DEFAULT 0,
    prompt_name TEXT,
    prompt_key TEXT,
    prompt_at INTEGER,
    PRIMARY KEY(owner,group_id,callback_id,binding_key),
    FOREIGN KEY(owner,group_id,callback_id,message_id)
        REFERENCES project_thread_proof(owner,group_id,callback_id,message_id)
);
CREATE TABLE IF NOT EXISTS project_group_binding (
    owner TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    binding_key TEXT NOT NULL,
    group_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active', 'paused', 'revoked')),
    bound_at INTEGER NOT NULL,
    since INTEGER NOT NULL,
    checkpoint INTEGER NOT NULL,
    newest INTEGER NOT NULL,
    cursor TEXT,
    next_poll INTEGER NOT NULL,
    last_poll INTEGER,
    notice TEXT
);
CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY,
    sender TEXT NOT NULL,
    chat TEXT NOT NULL,
    zoom_url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    bot_id TEXT UNIQUE,
    admitted INTEGER NOT NULL DEFAULT 0,
    recording_id TEXT,
    end_reason TEXT,
    ended_at TEXT,
    limited_recording INTEGER NOT NULL DEFAULT 0,
    leave_requested INTEGER NOT NULL DEFAULT 0,
    project_id TEXT REFERENCES projects(id),
    authorized INTEGER NOT NULL DEFAULT 0,
    attempt INTEGER NOT NULL DEFAULT 1,
    feedback TEXT,
    candidate TEXT,
    notes TEXT,
    note_revision INTEGER NOT NULL DEFAULT 1,
    quality TEXT,
    closed INTEGER NOT NULL DEFAULT 0,
    problem TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_meeting ON meetings(closed) WHERE closed=0;
CREATE TABLE IF NOT EXISTS meeting_dispatch_approvals (
    approval_id TEXT PRIMARY KEY,
    meeting_id INTEGER NOT NULL UNIQUE REFERENCES meetings(id),
    usage_complete INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meeting_waiting (
    meeting_id INTEGER PRIMARY KEY REFERENCES meetings(id),
    entered_at REAL,
    timeout_at REAL,
    offered_at INTEGER
);
CREATE TABLE IF NOT EXISTS transcripts (
    meeting_id INTEGER REFERENCES meetings(id),
    recording_id TEXT NOT NULL,
    transcript_id TEXT,
    artifact TEXT,
    CHECK ((transcript_id IS NULL) = (artifact IS NULL)),
    PRIMARY KEY(meeting_id, recording_id)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    job_key TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,
    meeting_id INTEGER REFERENCES meetings(id),
    payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, id);
CREATE TABLE IF NOT EXISTS trace (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    meeting_id INTEGER REFERENCES meetings(id),
    stage TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL,
    model TEXT,
    cost INTEGER
);
"""


class EventConflict(ValueError):
    pass


class Store:
    def __init__(self, path: Path, automatic_notes: bool = False):
        self.path = path
        self.artifacts = path.with_name(f"{path.stem}-artifacts")
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        with self.connect(write=True) as db:
            _upgrade_threads(db)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(meetings)")}
            if "ended_at" not in columns:
                db.execute("ALTER TABLE meetings ADD COLUMN ended_at TEXT")
            if "leave_requested" not in columns:
                db.execute("ALTER TABLE meetings ADD COLUMN leave_requested INTEGER NOT NULL DEFAULT 0")
            if "limited_recording" not in columns:
                db.execute("ALTER TABLE meetings ADD COLUMN limited_recording INTEGER NOT NULL DEFAULT 0")
            if "project_id" not in columns:
                db.execute("ALTER TABLE meetings ADD COLUMN project_id TEXT REFERENCES projects(id)")
            if "note_revision" not in columns:
                db.execute("ALTER TABLE meetings ADD COLUMN note_revision INTEGER NOT NULL DEFAULT 1")
            if not any(row["name"] == "notice" for row in db.execute("PRAGMA table_info(private_invites)")):
                db.execute("ALTER TABLE private_invites ADD COLUMN notice TEXT NOT NULL DEFAULT ''")
            pending_columns = {column["name"] for column in db.execute("PRAGMA table_info(project_pending)")}
            if "received_at" not in pending_columns:
                db.execute("ALTER TABLE project_pending ADD COLUMN received_at TEXT")
            source_columns = {column["name"] for column in db.execute("PRAGMA table_info(project_sources)")}
            if "fingerprint" not in source_columns:
                db.execute("ALTER TABLE project_sources ADD COLUMN fingerprint TEXT")
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES ('automatic_notes', ?)",
                (int(automatic_notes),),
            )

    @contextmanager
    def connect(self, *, write: bool = False):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def accept(self, source: str, event: dict) -> bool:
        key = f"{source}:{event['id']}"
        with self.connect(write=True) as db:
            previous = db.execute("SELECT payload FROM jobs WHERE job_key=?", (key,)).fetchone()
            if previous:
                if previous["payload"] != encode(event):
                    raise EventConflict("event ID already used for a different payload")
                return False
            enqueue(db, key, source, payload=event)
            return True

    def save(self, meeting_id: int, stage: str, data: dict) -> str:
        body = encode(data).encode()
        digest = hashlib.sha256(body).hexdigest()
        relative = f"M{meeting_id:04d}/{stage}-{digest}.json"
        path = self.artifacts / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
            try:
                with temporary:
                    temporary.write(body)
                    temporary.flush()
                    os.fsync(temporary.fileno())
                os.replace(temporary.name, path)
            finally:
                Path(temporary.name).unlink(missing_ok=True)
        return relative

    def load(self, relative: str) -> dict:
        path = self.artifacts / relative
        body = path.read_bytes()
        if path.stem.rsplit("-", 1)[-1] != hashlib.sha256(body).hexdigest():
            raise ValueError("artifact checksum mismatch")
        return json.loads(body)


def enqueue(db, key: str, kind: str, meeting_id=None, payload=None):
    db.execute(
        """INSERT INTO jobs(job_key, kind, meeting_id, payload) VALUES (?, ?, ?, ?)
           ON CONFLICT(job_key) DO UPDATE SET state='queued' WHERE jobs.state='paused'""",
        (key, kind, meeting_id, encode(payload or {})),
    )


def trace(db, meeting_id, stage, outcome, reason, *, model=None, cost=None):
    db.execute(
        """INSERT INTO trace(recorded_at, meeting_id, stage, outcome, reason, model, cost)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (now(), meeting_id, stage, outcome, reason, model, cost),
    )
