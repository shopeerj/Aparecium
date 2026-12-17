import hashlib
import hmac
import json
import os
import re
import ssl
import time
from dataclasses import dataclass, field
from http.client import HTTPSConnection, HTTPException
from pathlib import Path
from secrets import token_urlsafe
from threading import Lock
from urllib.parse import urlencode, urlsplit

from .storage import EventConflict, Store, encode, enqueue, trace
from .webhooks import JsonHandler
from .zoom_recording import CALLBACK_PREFIX


CALLBACK_PATH = "/webhooks/seatalk"
OPENAPI_HOST = "openapi.seatalk.io"
PING = re.compile(r"/mtgbuddy\s+ping\s+([A-Za-z0-9_-]{6,40})", re.ASCII)
FILE_PATH = re.compile(r"/messaging/v2/file/[A-Za-z0-9_-]{1,512}", re.ASCII)
THREAD_PATH = "/messaging/v2/group_chat/get_thread_by_thread_id"
GROUP_HISTORY_PATH = "/messaging/v2/group_chat/history"
RESOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,160}", re.ASCII)
ACK = {"code": 0, "error": "", "data": None}
WELCOME = (
    "**你好，我是 Aparecium**\n\n"
    "把获准代听的 Zoom 链接发给我。我会静音参会，并在会后把纪要发回这里。\n\n"
    "输入 **/help** 查看使用指南。"
)


@dataclass(frozen=True)
class SeaTalkConfig:
    app_id: str
    employee_code: str
    app_secret: str = field(repr=False)
    signing_secret: str = field(repr=False)

    @classmethod
    def from_env(cls):
        keys = (
            "SEATALK_APP_ID", "SEATALK_EMPLOYEE_CODE", "SEATALK_APP_SECRET",
            "SEATALK_SIGNING_SECRET",
        )
        values = [os.environ.get(key, "") for key in keys]
        missing = [key for key, value in zip(keys, values) if not value.strip()]
        if missing:
            raise ValueError(f"missing SeaTalk configuration: {', '.join(missing)}")
        try:
            values[-1].encode("latin-1")
        except UnicodeError:
            raise ValueError("invalid SeaTalk signing secret encoding") from None
        return cls(*values)

    def callback_signature(self, raw: bytes) -> str:
        return hashlib.sha256(raw + self.signing_secret.encode("latin-1")).hexdigest()


class SeaTalkError(Exception):
    def __init__(self, reason: str, *, uncertain: bool = False):
        super().__init__(reason)
        self.uncertain = uncertain


def post_json(path: str, payload: dict, token: str = "") -> tuple[int, dict]:
    connection = HTTPSConnection(OPENAPI_HOST, timeout=10, context=ssl.create_default_context())
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        connection.request("POST", path, encode(payload).encode(), headers)
        response = connection.getresponse()
        raw = response.read(262_145)
        if len(raw) > 262_144 or response.status != 200:
            return response.status, {}
        try:
            data = json.loads(raw)
        except ValueError:
            return response.status, {}
        return response.status, data if isinstance(data, dict) else {}
    finally:
        connection.close()


def attachment_path(url):
    if isinstance(url, str):
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        if (parsed.scheme, parsed.netloc) == ("https", OPENAPI_HOST) and not parsed.query and not parsed.fragment:
            if FILE_PATH.fullmatch(parsed.path):
                return parsed.path
    return None


def get_file(path, token, limit):
    connection = HTTPSConnection(OPENAPI_HOST, timeout=12, context=ssl.create_default_context())
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        return response.status, response.read(limit + 1) if response.status == 200 else b""
    finally:
        connection.close()


class SeaTalkClient:
    def __init__(self, config: SeaTalkConfig, transport=post_json, *, file_transport=get_file):
        self.config = config
        self.transport = transport
        self.file_transport = file_transport
        self.token = ""
        self.expires_at = 0.0
        self.token_lock = Lock()

    def _access_token(self, *, force=False) -> str:
        with self.token_lock:
            return self._refresh_token(force)

    def _refresh_token(self, force) -> str:
        if not force and self.token and time.monotonic() < self.expires_at:
            return self.token
        try:
            status, body = self.transport("/auth/app_access_token", {
                "app_id": self.config.app_id, "app_secret": self.config.app_secret,
            })
        except (OSError, HTTPException) as error:
            raise SeaTalkError("token_transport_error") from error
        token, duration = body.get("app_access_token"), body.get("expire")
        if (
            status != 200 or type(body.get("code")) is not int or body["code"] != 0
            or not isinstance(token, str) or not token
            or type(duration) is not int or duration <= 0
        ):
            raise SeaTalkError("token_rejected_or_invalid")
        self.token = token
        self.expires_at = time.monotonic() + max(0, duration - 10)
        return token

    def _send(self, employee_code: str, message: dict, token: str, thread_id=None) -> tuple[int, dict]:
        try:
            return self.transport("/messaging/v2/single_chat", {
                "employee_code": employee_code,
                # SeaTalk single_chat treats thread_id as a sibling of tag and text.
                "message": {**message, "thread_id": thread_id} if thread_id else message,
            }, token)
        except (OSError, HTTPException) as error:
            raise SeaTalkError("send_transport_error", uncertain=True) from error

    def download_file(self, path, limit):
        if not isinstance(path, str) or not FILE_PATH.fullmatch(path):
            raise SeaTalkError("invalid_file_path")
        status = 0
        for attempt in range(2):
            try:
                status, body = self.file_transport(path, self._access_token(force=status == 401), limit)
            except (OSError, HTTPException):
                status = 503
            if status == 200:
                if len(body) > limit:
                    raise SeaTalkError("file_too_large")
                return body
            if status != 401 and not 500 <= status < 600:
                break
            if not attempt and status != 401:
                time.sleep(0.25)
        raise SeaTalkError(f"file_download_http_{status}")

    def thread_page(self, group_id, thread_id, cursor=None):
        if not all(isinstance(value, str) and RESOURCE_ID.fullmatch(value) for value in (group_id, thread_id)):
            raise SeaTalkError("invalid_thread_scope")
        return self._chat_page(THREAD_PATH, {"group_id": group_id, "thread_id": thread_id}, cursor,
                               "thread_messages", "thread")

    def group_page(self, group_id, cursor=None):
        if not isinstance(group_id, str) or not RESOURCE_ID.fullmatch(group_id):
            raise SeaTalkError("invalid_group_scope")
        return self._chat_page(GROUP_HISTORY_PATH, {"group_id": group_id}, cursor, "chat_history", "group")

    def _chat_page(self, endpoint, params, cursor, field, scope):
        params["page_size"] = 50
        if cursor:
            if not isinstance(cursor, str) or len(cursor) > 4096:
                raise SeaTalkError(f"invalid_{scope}_cursor")
            params["cursor"] = cursor
        path = endpoint + "?" + urlencode(params)
        limit = 4 * 1024 * 1024
        refresh_token = False
        for attempt in range(2):
            try:
                status, raw = self.file_transport(path, self._access_token(force=refresh_token), limit)
            except (OSError, HTTPException):
                status, raw = 503, b""
            body = None
            if status == 200 and len(raw) <= limit:
                try:
                    body = json.loads(raw)
                except (ValueError, RecursionError):
                    pass
            code = body.get("code") if isinstance(body, dict) else None
            if status == 200 and type(code) is int and code == 0:
                messages, following = body.get(field), body.get("next_cursor") or None
                if (isinstance(messages, list) and len(messages) <= params["page_size"]
                        and (following is None or isinstance(following, str) and len(following) <= 4096)):
                    return messages, following
                raise SeaTalkError(f"invalid_{scope}_response")
            refresh_token = status == 401 or code == 100
            if attempt == 0 and (refresh_token or 500 <= status < 600):
                continue
            if refresh_token or status == 403:
                raise SeaTalkError(f"{scope}_access_denied")
            raise SeaTalkError(f"{scope}_read_failed")

    def reply(self, employee_code: str, text: str, *, card_title=None, thread_id=None):
        if card_title and not thread_id:
            description = text.partition("\n\n")[2]
            if 0 < len(description) <= 1000:
                card = {"tag": "interactive_message", "interactive_message": {"elements": [
                    {"element_type": "title", "title": {"text": card_title}},
                    {"element_type": "description", "description": {"format": 1, "text": description}},
                ]}}
                try:
                    return self._deliver(employee_code, card)
                except SeaTalkError as error:
                    if error.uncertain or not str(error).startswith("send_rejected_"):
                        raise
        return self._deliver(employee_code, {"tag": "text", "text": {"format": 1, "content": text}}, thread_id)

    def _deliver(self, employee_code: str, message: dict, thread_id=None):
        status, body = self._send(employee_code, message, self._access_token(), thread_id)
        if status == 200 and type(body.get("code")) is int and body["code"] == 100:
            status, body = self._send(employee_code, message, self._access_token(force=True), thread_id)
        code = body.get("code")
        if status == 200 and type(code) is int:
            if code == 0:
                value = body.get("message_id")
                return value if isinstance(value, str) and 0 < len(value) <= 256 else None
            raise SeaTalkError(f"send_rejected_code_{code}")
        if 400 <= status < 500:
            raise SeaTalkError(f"send_rejected_http_{status}")
        raise SeaTalkError("send_response_uncertain", uncertain=True)


class SeaTalkSmoke:
    """Receive only an explicit test command and reply to the configured user."""

    def __init__(self, path: Path, config: SeaTalkConfig, client=None):
        self.store = Store(path)
        self.config = config
        self.client = client if client is not None else SeaTalkClient(config)
        with self.store.connect(write=True) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS seatalk_owner (
                    app_id TEXT PRIMARY KEY, employee_code TEXT NOT NULL
                )"""
            )
            db.execute("""CREATE TABLE IF NOT EXISTS seatalk_welcomed (
                app_id TEXT NOT NULL, employee_code TEXT NOT NULL, PRIMARY KEY(app_id, employee_code)
            )""")
            self.pairing_code = None if self._owner(db) else token_urlsafe(18)

    def _owner(self, db):
        if self.config.employee_code:
            return self.config.employee_code
        row = db.execute(
            "SELECT employee_code FROM seatalk_owner WHERE app_id=?", (self.config.app_id,)
        ).fetchone()
        return row["employee_code"] if row else None

    def _validate_owner(self, employee_code: str, nonce: str) -> bool:
        with self.store.connect(write=True) as db:
            owner = self._owner(db)
            if owner is not None:
                return employee_code == owner
            if not self.pairing_code or not hmac.compare_digest(nonce, self.pairing_code):
                return False
            db.execute(
                "INSERT INTO seatalk_owner VALUES (?, ?)", (self.config.app_id, employee_code)
            )
            trace(db, None, "seatalk_binding", "pass", "owner_bound_from_signed_test")
            return True

    def receive(self, raw: bytes, supplied: str) -> tuple[int, dict, bool]:
        if not self.config.signing_secret:
            return 403, {"error": "HTTP callbacks are disabled"}, False
        try:
            envelope = json.loads(raw)
            if not isinstance(envelope, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return 400, {"error": "invalid callback body"}, False
        event = envelope.get("event")
        if envelope.get("app_id") != self.config.app_id:
            return 403, {"error": "unrecognized app"}, False
        if not isinstance(event, dict):
            return 400, {"error": "invalid event"}, False
        kind = envelope.get("event_type")
        valid_signature = hmac.compare_digest(
            self.config.callback_signature(raw).encode(), supplied.lower().encode()
        )
        if kind == "event_verification":
            challenge = event.get("seatalk_challenge")
            if supplied and not valid_signature:
                return 401, {"error": "invalid signature"}, False
            if not isinstance(challenge, str) or not 1 <= len(challenge) <= 1024:
                return 400, {"error": "invalid challenge"}, False
            with self.store.connect(write=True) as db:
                trace(db, None, "seatalk_challenge", "pass", "challenge_echoed")
            return 200, {"seatalk_challenge": challenge}, False
        if not valid_signature:
            return 401, {"error": "invalid signature"}, False
        return self.receive_authenticated_event(envelope)

    def receive_authenticated_event(self, envelope):
        """Dispatch an event after HTTP signature or WebSocket session authentication."""
        if not isinstance(envelope, dict) or envelope.get("app_id") != self.config.app_id:
            return 403, {"error": "unrecognized app"}, False
        event = envelope.get("event")
        if not isinstance(event, dict):
            return 400, {"error": "invalid event"}, False
        kind = envelope.get("event_type")
        group_result = self.receive_group_event(kind, envelope.get("timestamp"), event)
        if group_result is not None:
            return group_result
        employee_code = event.get("employee_code")
        if not isinstance(employee_code, str) or not 1 <= len(employee_code) <= 128:
            return 200, ACK, False
        if kind == "user_enter_chatroom_with_bot":
            return self.receive_enter(envelope.get("event_id"), employee_code)
        if kind != "message_from_bot_subscriber":
            return 200, ACK, False
        message = event.get("message")
        thread_id = message.get("thread_id") if isinstance(message, dict) else None
        if thread_id is not None and (not isinstance(thread_id, str) or len(thread_id) > 256):
            return 200, ACK, False
        if isinstance(message, dict) and message.get("tag") == "file":
            return self.receive_file(envelope.get("event_id"), employee_code, message.get("file"), thread_id=thread_id)
        if not isinstance(message, dict) or message.get("tag") != "text":
            return 200, ACK, False
        text = message.get("text")
        content = text.get("content") if isinstance(text, dict) else None
        # A forwarded or quoted payload is not a fresh private command.
        if any(obj.get(key) for obj in (event, message, text or {}) if isinstance(obj, dict)
               for key in ("quoted_message", "quote_message", "quoted_message_id", "quote",
                           "is_forwarded", "forwarded", "forward_from")):
            return 200, ACK, False
        match = PING.fullmatch(content.strip()) if isinstance(content, str) else None
        if not match:
            sent = message.get("message_sent_time", envelope.get("timestamp"))
            return self.receive_command(envelope.get("event_id"), employee_code, content, sent_at=sent, thread_id=thread_id)
        event_id = envelope.get("event_id")
        if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128:
            return 400, {"error": "missing event ID"}, False
        if not self._validate_owner(employee_code, match[1]):
            return 200, ACK, False
        try:
            accepted = self.store.accept("seatalk_live", {
                "id": event_id, "app_id": self.config.app_id,
                "employee_code": employee_code, "nonce": match[1],
            })
        except EventConflict:
            return 409, {"error": "conflicting event ID"}, False
        return 200, ACK, accepted

    def receive_command(self, event_id, employee_code, content, *, sent_at=None, thread_id=None):
        return 200, ACK, False

    def receive_group_event(self, kind, timestamp, event):
        return None

    def receive_file(self, event_id, employee_code, file, *, thread_id=None):
        return 200, ACK, False

    def receive_enter(self, event_id, employee_code):
        return 200, ACK, False

    def welcome_once(self, event_id, employee_code, text=WELCOME):
        if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128:
            return 400, {"error": "missing event ID"}, False
        with self.store.connect(write=True) as db:
            if employee_code != self._owner(db):
                return 200, ACK, False
            accepted = db.execute("INSERT OR IGNORE INTO seatalk_welcomed VALUES (?,?)", (
                self.config.app_id, employee_code,
            )).rowcount
            if accepted:
                enqueue(db, f"seatalk-welcome:{event_id}", "seatalk_welcome", payload={
                    "app_id": self.config.app_id, "employee_code": employee_code, "text": text,
                })
        return 200, ACK, bool(accepted)

    def step(self) -> bool:
        with self.store.connect(write=True) as db:
            job = db.execute(
                """SELECT id, kind, payload FROM jobs
                   WHERE kind IN ('seatalk_live', 'seatalk_welcome') AND state='queued' ORDER BY id LIMIT 1"""
            ).fetchone()
            if not job:
                return False
            event = json.loads(job["payload"])
            if (event["app_id"], event["employee_code"]) != (self.config.app_id, self._owner(db)):
                db.execute("UPDATE jobs SET state='blocked' WHERE id=?", (job["id"],))
                trace(db, None, "seatalk_dm", "fail", "recipient_binding_changed")
                return True
            db.execute("UPDATE jobs SET state='sending' WHERE id=?", (job["id"],))

        started = time.monotonic_ns()
        try:
            text = event.get("text", WELCOME) if job["kind"] == "seatalk_welcome" else "已收到你的消息，私聊连接正常。"
            self.client.reply(event["employee_code"], text)
            state, outcome, reason = "done", "pass", "single_chat_accepted"
        except SeaTalkError as error:
            state = "uncertain" if error.uncertain else "blocked"
            outcome, reason = ("warn" if error.uncertain else "fail"), str(error)
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE jobs SET state=?, duration_ms=? WHERE id=?",
                (state, (time.monotonic_ns() - started) // 1_000_000, job["id"]),
            )
            trace(db, None, "seatalk_dm", outcome, reason)
        return True


class SeaTalkHandler(JsonHandler):
    timeout = 5

    def do_GET(self):
        if self.path == "/health":
            failed = self.server.worker_failed.is_set()
            self._respond(
                503 if failed else 200,
                {"status": "worker_failed" if failed else "ok", "mode": "seatalk-live"},
            )
        elif self.path.startswith(CALLBACK_PREFIX) and getattr(self.server.workflow, "zoom_recording", None):
            if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
                self._respond(400, {"error": "unexpected callback body"})
                return
            status, token = self.server.workflow.zoom_recording.fetch(self.path, self.headers)
            if status != 200:
                self._respond(status, {"error": "recording token unavailable"})
                return
            body = token.encode("ascii")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._respond(404, {"error": "unknown route"})

    def do_POST(self):
        if self.path != CALLBACK_PATH:
            self._respond(404, {"error": "unknown route"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= 128_000:
            self._respond(400, {"error": "invalid callback body size"})
            return
        status, body, queued = self.server.workflow.receive(
            self.rfile.read(length), self.headers.get("Signature", "")
        )
        if queued:
            self.server.work_available.set()
        self._respond(status, body)
