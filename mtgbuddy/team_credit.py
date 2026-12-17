"""One prepaid Recall allowance shared by the authenticated private workflows."""
import hashlib
import sqlite3
from contextlib import closing, contextmanager
from urllib.parse import urlsplit

from .recall import EMBEDDED_PASSWORD, TEAM_WAIT_SECONDS, resolve_zoom_invitation, zoom_url
from .storage import encode, now


# Integer cent-seconds. One bot-second costs 50 units, one transcript-second 15.
BOT_RATE = 50
TEXT_RATE = 15
UNITS_PER_CENT = 3600
OVERHEAD = TEAM_WAIT_SECONDS + 120  # waiting, plus joining, permission and final processing
DEFAULT_RECORDING_SECONDS = 4 * 3600
PROBLEMS = {
    "credit_exhausted": "团队代听额度不足，本场未安排代听。已保存的纪要仍可查看",
    "credit_reserved": "剩余额度已为进行中的会议预留。请等会议结束后重新发送链接",
    "room_in_use": "这场会议已有代听安排，我不会重复加入",
}


def team_invite(value):
    url = resolve_zoom_invitation(value)
    query = urlsplit(url).query
    if query and not EMBEDDED_PASSWORD.fullmatch(query):
        raise ValueError("请发 Zoom 参会链接，只保留会议号和邀请中的 pwd 密码参数。")
    return url


def team_dispatch_id(meeting):
    # Single-use trial IDs cannot contain a colon. Bind the request to its private origin.
    fields = [meeting[field] for field in ("sender", "chat", "id", "created_at", "zoom_url", "project_id")]
    return "team:" + hashlib.sha256(encode(fields).encode()).hexdigest()


class TeamCredit:
    def __init__(self, directory, *, initial_cents=None, max_seconds=DEFAULT_RECORDING_SECONDS):
        if type(max_seconds) is not int or max_seconds <= 0:
            raise ValueError("团队代听时长配置无效。")
        self.max_seconds = max_seconds
        self.path = directory / "team-credit.sqlite3"
        if initial_cents is not None:
            if type(initial_cents) is not int or not 0 < initial_cents <= 10**9:
                raise ValueError("团队额度须为正整数美分。")
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Only explicit first-time setup may create a ledger. Never reset on restart or rotation.
            self.path.touch(mode=0o600, exist_ok=False)
            with self._connect(write=True) as db:
                db.execute("CREATE TABLE allowance (initial INTEGER NOT NULL, stopped INTEGER NOT NULL)")
                db.execute("INSERT INTO allowance VALUES (?,0)", (initial_cents * UNITS_PER_CENT,))
                db.execute("""CREATE TABLE dispatch (
                    id TEXT PRIMARY KEY, room TEXT NOT NULL, reserved INTEGER NOT NULL,
                    spent INTEGER, reason TEXT NOT NULL, updated TEXT NOT NULL)""")
                db.execute("CREATE UNIQUE INDEX active_room ON dispatch(room) WHERE spent IS NULL")
        with self._connect() as db:
            self._available(db)

    @contextmanager
    def _connect(self, *, write=False):
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _available(db):
        initial, stopped = db.execute("SELECT initial, stopped FROM allowance").fetchone()
        spent, held = db.execute("""SELECT COALESCE(SUM(spent),0),
            COALESCE(SUM(CASE WHEN spent IS NULL THEN reserved END),0) FROM dispatch""").fetchone()
        return (0, 0) if stopped else (initial - spent - held, held)

    def quote(self, url, *, reserve_id=None):
        room = hashlib.sha256(urlsplit(zoom_url(url)).path.encode()).hexdigest()
        with self._connect(write=reserve_id is not None) as db:
            if db.execute("SELECT 1 FROM dispatch WHERE room=? AND spent IS NULL", (room,)).fetchone():
                return 0, "room_in_use"
            available, held = self._available(db)
            seconds = min(self.max_seconds, (available - OVERHEAD * BOT_RATE) // (BOT_RATE + TEXT_RATE))
            if seconds < 60:
                enough_later = available + held >= OVERHEAD * BOT_RATE + 60 * (BOT_RATE + TEXT_RATE)
                return 0, "credit_reserved" if held and enough_later else "credit_exhausted"
            if reserve_id is not None:
                amount = seconds * (BOT_RATE + TEXT_RATE) + OVERHEAD * BOT_RATE
                db.execute("INSERT INTO dispatch VALUES (?,?,?,NULL,'reserved',?)", (reserve_id, room, amount, now()))
            return seconds, None

    def reject(self, identifier, reason):
        with self._connect(write=True) as db:
            db.execute("UPDATE dispatch SET spent=0,reason=?,updated=? WHERE id=? AND spent IS NULL",
                       (reason, now(), identifier))
            if reason == "http_402":
                db.execute("UPDATE allowance SET stopped=1")

    def settle(self, identifier, usage):
        runtime = usage.get("bot_active_seconds")
        transcript = usage.get("transcription_seconds_estimate")
        with self._connect(write=True) as db:
            if not all(type(n) is int and n >= 0 for n in (runtime, transcript)):
                # Retain the hold when the provider cannot confirm final use.
                db.execute("UPDATE dispatch SET reason='unconfirmed',updated=? WHERE id=? AND spent IS NULL",
                           (now(), identifier))
                return
            spent = runtime * BOT_RATE + transcript * TEXT_RATE
            db.execute("UPDATE dispatch SET spent=?,reason='metered',updated=? WHERE id=? AND spent IS NULL",
                       (spent, now(), identifier))
