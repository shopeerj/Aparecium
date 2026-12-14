"""Issue meeting-scoped recording tokens in response to signed Recall requests."""
import base64
import hashlib
import hmac
import os
import re
import time
from binascii import Error as Base64Error
from secrets import token_urlsafe
from threading import Lock
from urllib.parse import urlsplit

from .storage import trace
from .zoom_oauth import ZoomError


CALLBACK_PREFIX = "/webhooks/recall/zoom-recording/"
JOIN_WINDOW_SECONDS = 240
SIGNATURE_TOLERANCE_SECONDS = 300


class ZoomRecordingCallbacks:
    def __init__(self, store, zoom, active, base_url, verification_secret):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/")
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("Recall recording callbacks require an approved HTTPS origin")
        if not verification_secret.startswith("whsec_"):
            raise ValueError("invalid Recall workspace verification secret")
        try:
            self._key = base64.b64decode(verification_secret[len("whsec_"):], validate=True)
        except (ValueError, Base64Error):
            raise ValueError("invalid Recall workspace verification secret") from None
        if not self._key:
            raise ValueError("empty Recall workspace verification secret")
        self.store = store
        self.zoom = zoom
        self.active = active
        self.base_url = base_url.rstrip("/")
        self._prepared = {}
        self._lock = Lock()
        with self.store.connect(write=True) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS zoom_recording_grants (
                    digest TEXT PRIMARY KEY, meeting INTEGER UNIQUE NOT NULL,
                    zoom_meeting TEXT NOT NULL, expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS zoom_recording_requests (
                    message_id TEXT PRIMARY KEY, expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS zoom_recording_issued (
                    meeting INTEGER PRIMARY KEY
                );
            """)

    @classmethod
    def from_env(cls, store, zoom, active):
        return cls(store, zoom, active, os.environ.get("RECALL_RECORDING_CALLBACK_ORIGIN", ""),
                   os.environ.get("RECALL_WORKSPACE_VERIFICATION_SECRET", ""))

    def prepare(self, meeting, url):
        zoom_meeting = urlsplit(url).path.rsplit("/", 1)[-1]
        try:
            token, expires_at = self.zoom.join_token(zoom_meeting)
        except ZoomError as error:
            self._trace("fail", str(error))
            raise
        nonce = token_urlsafe(32)
        digest = hashlib.sha256(nonce.encode()).hexdigest()
        with self.store.connect(write=True) as db:
            db.execute(
                """INSERT INTO zoom_recording_grants VALUES (?,?,?,?)
                   ON CONFLICT(meeting) DO UPDATE SET digest=excluded.digest,
                       zoom_meeting=excluded.zoom_meeting, expires_at=excluded.expires_at""",
                (digest, meeting, zoom_meeting, time.time() + JOIN_WINDOW_SECONDS),
            )
        with self._lock:
            self._prepared[digest] = (token, expires_at)
        self._trace("pass", "zoom_pre_authorized")
        return self.base_url + CALLBACK_PREFIX + nonce

    def _authenticate(self, headers):
        message_id = headers.get("Webhook-Id", "")
        submitted = headers.get("Webhook-Timestamp", "")
        sigs = headers.get("Webhook-Signature", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", message_id) or not re.fullmatch(r"[0-9]{1,12}", submitted):
            return None
        if abs(time.time() - int(submitted)) > SIGNATURE_TOLERANCE_SECONDS or len(sigs) > 2048:
            return None
        expected = hmac.digest(self._key, f"{message_id}.{submitted}.".encode(), "sha256")
        for entry in sigs.split():
            version, separator, signature = entry.partition(",")
            if separator and version == "v1":
                try:
                    value = base64.b64decode(signature, validate=True)
                except (ValueError, Base64Error):
                    continue
                if hmac.compare_digest(value, expected):
                    return message_id
        return None

    def fetch(self, path, headers):
        if not path.startswith(CALLBACK_PREFIX):
            return 404, ""
        nonce = path[len(CALLBACK_PREFIX):]
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", nonce):
            return 404, ""
        message_id = self._authenticate(headers)
        if message_id is None:
            return 401, ""
        digest = hashlib.sha256(nonce.encode()).hexdigest()
        current = time.time()
        with self.store.connect(write=True) as db:
            grant = db.execute(
                "SELECT * FROM zoom_recording_grants WHERE digest=? AND expires_at>?",
                (digest, current),
            ).fetchone()
            if not grant:
                return 404, ""
            db.execute("DELETE FROM zoom_recording_requests WHERE expires_at<=?", (current,))
            accepted = db.execute(
                "INSERT OR IGNORE INTO zoom_recording_requests VALUES (?,?)",
                (message_id, current + 2 * SIGNATURE_TOLERANCE_SECONDS),
            ).rowcount
            if not accepted:
                return 409, ""
        if not self.active(grant["meeting"]):
            self._trace("fail", "zoom_recording_grant_no_longer_active")
            return 403, ""
        with self._lock:
            prepared = self._prepared.pop(digest, None)
        try:
            # Avoid handing Recall a token that might expire before the SDK uses it.
            if prepared and prepared[1] > time.time() + 30:
                token = prepared[0]
            else:
                token, _ = self.zoom.join_token(grant["zoom_meeting"])
        except ZoomError as error:
            self._trace("fail", str(error))
            return (403 if error.unauthorized else 503), ""
        if not self.active(grant["meeting"]) or grant["expires_at"] <= time.time():
            return 403, ""
        with self.store.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO zoom_recording_issued VALUES (?)", (grant["meeting"],))
            trace(db, None, "zoom_recording", "pass", "recall_recording_token_issued")
        return 200, token

    def issued(self, meeting):
        with self.store.connect() as db:
            return db.execute("SELECT 1 FROM zoom_recording_issued WHERE meeting=?", (meeting,)).fetchone() is not None

    def _trace(self, outcome, reason):
        with self.store.connect(write=True) as db:
            trace(db, None, "zoom_recording", outcome, reason)
