import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .storage import encode


class SimulatedServices:
    """Durable local receipts stand in for provider side effects."""

    def dispatch_attempted(self, key):
        return self.lookup(key) is not None

    def __init__(self, path: Path, *, lose_receipt_for=()):
        self.path = path
        self.lose_receipt_for = set(lose_receipt_for)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS receipts (
                    seq INTEGER PRIMARY KEY,
                    operation TEXT UNIQUE NOT NULL,
                    kind TEXT NOT NULL,
                    data TEXT NOT NULL
                )"""
            )

    def lookup(self, operation: str):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT data FROM receipts WHERE operation=?", (operation,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def perform(self, operation: str, kind: str, data: dict) -> dict:
        if kind == "dispatch":
            data = {**data, "bot_id": f"fixture-bot-{data['meeting_id']:04d}"}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO receipts(operation, kind, data) VALUES (?, ?, ?)",
                (operation, kind, encode(data)),
            )
        if operation in self.lose_receipt_for:
            self.lose_receipt_for.remove(operation)
            raise TimeoutError("simulated provider accepted operation before timeout")
        return self.lookup(operation)

    def receipts(self, kind: str) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                "SELECT operation, data FROM receipts WHERE kind=? ORDER BY seq", (kind,)
            ).fetchall()
        return [{"operation": key, **json.loads(data)} for key, data in rows]
