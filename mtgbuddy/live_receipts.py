"""Persistent side-effect receipts, separate from the workflow transaction."""
import json
import time

from .storage import encode, now, trace


class LiveReceipts:
    def __init__(self, store):
        self.store = store
        with self.store.connect(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS live_receipts (
                operation TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                state TEXT NOT NULL,
                started_at TEXT NOT NULL,
                duration_ms INTEGER,
                result TEXT,
                failure TEXT,
                usage TEXT
            )""")

    def lookup(self, operation):
        with self.store.connect() as db:
            row = db.execute(
                "SELECT result FROM live_receipts WHERE operation=? AND state='done'",
                (operation,),
            ).fetchone()
        return json.loads(row["result"]) if row else None

    def recorded(self, operation):
        return self.state(operation) is not None

    def usage(self, operation):
        with self.store.connect() as db:
            row = db.execute("SELECT usage FROM live_receipts WHERE operation=? AND state='done'",
                             (operation,)).fetchone()
        return json.loads(row["usage"]) if row and row["usage"] else {}

    def state(self, operation):
        with self.store.connect() as db:
            row = db.execute("SELECT state FROM live_receipts WHERE operation=?", (operation,)).fetchone()
        return row["state"] if row else None

    def perform(self, operation, provider, callback):
        with self.store.connect(write=True) as db:
            prior = db.execute(
                "SELECT state, result, failure FROM live_receipts WHERE operation=?", (operation,),
            ).fetchone()
            if prior:
                if prior["state"] == "done":
                    return json.loads(prior["result"])
                # Preserve a completed local timeout across workflow rollback. Never replay the original call.
                if (operation.startswith("codex:project-interpretation:") and prior["state"] == "uncertain"
                        and prior["failure"] == "codex_timeout"):
                    raise TimeoutError("codex_timeout")
                raise TimeoutError("provider operation needs reconciliation")
            db.execute(
                "INSERT INTO live_receipts(operation,provider,state,started_at) VALUES (?,?,?,?)",
                (operation, provider, "started", now()),
            )
        started = time.monotonic()
        try:
            result, usage = callback()
        except ProviderFailure as error:
            self._finish(operation, "uncertain" if error.uncertain else "rejected", started,
                         failure=error.reason, usage=error.usage)
            raise TimeoutError(error.reason) from None
        self._finish(operation, "done", started, result=result, usage=usage)
        return result

    def _finish(self, operation, state, started, result=None, failure=None, usage=None):
        with self.store.connect(write=True) as db:
            db.execute(
                """UPDATE live_receipts SET state=?,duration_ms=?,result=?,failure=?,usage=?
                   WHERE operation=?""",
                (state, round((time.monotonic() - started) * 1000),
                 None if result is None else encode(result), failure,
                 None if usage is None else encode(usage), operation),
            )

    def record(self, operation, provider, usage):
        with self.store.connect(write=True) as db:
            db.execute(
                """INSERT OR IGNORE INTO live_receipts(operation,provider,state,started_at,usage)
                   VALUES (?,?,?,?,?)""",
                (operation, provider, "done", now(), encode(usage)),
            )

    def warning(self, stage, reason):
        with self.store.connect(write=True) as db:
            trace(db, None, stage, "warn", reason)


class ProviderFailure(Exception):
    def __init__(self, reason, *, uncertain=False, usage=None):
        super().__init__(reason)
        self.reason = reason
        self.uncertain = uncertain
        self.usage = usage
