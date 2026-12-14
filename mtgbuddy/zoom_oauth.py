"""User-authorized Zoom local-recording tokens."""
import base64
import fcntl
import hmac
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlencode, urlsplit

from .storage import encode


SCOPES = {"meeting:read:local_recording_token", "meeting_token:read:local_recording"}
DEFAULT_CREDENTIALS = Path(".local/zoom-oauth/credentials.json")


class ZoomError(Exception):
    def __init__(self, reason, *, unauthorized=False):
        super().__init__(reason)
        self.unauthorized = unauthorized


def request(host, method, path, headers, body=None):
    connection = HTTPSConnection(host, timeout=8)
    try:
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        raw = response.read(65_537)
        try:
            data = json.loads(raw) if len(raw) <= 65_536 else None
        except (ValueError, RecursionError):
            data = None
        return response.status, data
    except (OSError, HTTPException) as error:
        raise ZoomError("zoom_transport_error") from error
    finally:
        connection.close()


def token_field(data, key):
    token = data.get(key)
    if not isinstance(token, str) or not token or len(token) > 16_384 or not token.isascii() or any(
        char.isspace() for char in token
    ):
        raise ZoomError("invalid_zoom_token_response")
    return token


class ZoomOAuth:
    def __init__(self, client_id, client_secret, credentials, transport=request):
        if not client_id or not client_secret or not client_id.isascii() or not client_secret.isascii():
            raise ValueError("Zoom OAuth client ID and client secret are required")
        self.client_id = client_id
        self._authorization = "Basic " + base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        self.credentials = Path(credentials)
        self.transport = transport

    @classmethod
    def from_env(cls, credentials):
        return cls(os.environ.get("ZOOM_OAUTH_CLIENT_ID", ""),
                   os.environ.get("ZOOM_OAUTH_CLIENT_SECRET", ""), credentials)

    @contextmanager
    def _locked(self, *, create=False):
        folder = self.credentials.parent
        if create:
            folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            info = folder.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ZoomError("zoom_credentials_directory_not_private")
            lock_path = self.credentials.with_name(self.credentials.name + ".lock")
            with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                yield
        except OSError as error:
            raise ZoomError("zoom_credentials_unavailable", unauthorized=True) from error

    def _read(self):
        try:
            with os.fdopen(os.open(self.credentials, os.O_RDONLY | os.O_NOFOLLOW)) as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ZoomError("zoom_credentials_file_not_private")
                data = json.loads(source.read(65_537))
            if not isinstance(data, dict) or data.get("client_id") != self.client_id:
                raise ZoomError("zoom_credentials_client_mismatch", unauthorized=True)
            return data
        except (OSError, ValueError, RecursionError) as error:
            raise ZoomError("zoom_credentials_unavailable", unauthorized=True) from error

    def _save(self, body):
        temp = tempfile.NamedTemporaryFile(dir=self.credentials.parent, delete=False)
        try:
            with temp:
                temp.write(encode(body).encode())
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp.name, self.credentials)
        finally:
            Path(temp.name).unlink(missing_ok=True)

    def _exchange(self, fields, *, previous_scope=""):
        status, data = self.transport("zoom.us", "POST", "/oauth/token", {
            "Authorization": self._authorization,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }, urlencode(fields).encode())
        if status != 200:
            raise ZoomError(f"zoom_oauth_http_{status}", unauthorized=status in (400, 401, 403))
        if not isinstance(data, dict) or type(data.get("expires_in")) is not int or data["expires_in"] <= 0:
            raise ZoomError("invalid_zoom_oauth_response")
        scope = data.get("scope", previous_scope)
        if not isinstance(scope, str) or not SCOPES.intersection(scope.split()):
            raise ZoomError("zoom_local_recording_scope_missing", unauthorized=True)
        result = {
            "client_id": self.client_id,
            "scope": scope,
            "expires_at": time.time() + data["expires_in"],
            "access_token": token_field(data, "access_token"),
            "refresh_token": token_field(data, "refresh_token"),
        }
        self._save(result)
        return result["access_token"]

    def authorize(self, code, redirect_uri):
        with self._locked(create=True):
            self._exchange({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri})

    def access_token(self, *, rejected=""):
        with self._locked():
            previous = self._read()
            token = token_field(previous, "access_token")
            scope = previous.get("scope")
            if not isinstance(scope, str) or not SCOPES.intersection(scope.split()):
                raise ZoomError("zoom_local_recording_scope_missing", unauthorized=True)
            expires_at = previous.get("expires_at")
            if not isinstance(expires_at, (float, int)):
                raise ZoomError("invalid_zoom_credentials")
            if token != rejected and time.time() + 30 < expires_at:
                return token
            return self._exchange({
                "grant_type": "refresh_token", "refresh_token": token_field(previous, "refresh_token"),
            }, previous_scope=scope)

    def join_token(self, meeting_id):
        if not isinstance(meeting_id, str) or not re.fullmatch(r"[0-9]{9,11}", meeting_id):
            raise ValueError("invalid Zoom meeting ID")
        path = f"/v2/meetings/{meeting_id}/jointoken/local_recording?bypass_waiting_room=false"
        access = self.access_token()
        status, data = self._join_request(path, access)
        if status == 401:
            access = self.access_token(rejected=access)
            status, data = self._join_request(path, access)
        if status != 200:
            raise ZoomError(f"zoom_recording_token_http_{status}", unauthorized=status in (400, 401, 403, 404))
        if not isinstance(data, dict) or type(data.get("expire_in")) is not int or data["expire_in"] <= 0:
            raise ZoomError("invalid_zoom_recording_token_response")
        return token_field(data, "token"), time.time() + min(120, data["expire_in"])

    def _join_request(self, path, access):
        return self.transport("api.zoom.us", "GET", path, {
            "Authorization": f"Bearer {access}", "Accept": "application/json",
        })


def authorize_for_local_use(oauth, redirect_uri, port, *, seconds=600):
    redirect = urlsplit(redirect_uri)
    local_http = redirect.scheme == "http" and redirect.hostname in ("127.0.0.1", "localhost")
    if (
        (redirect.scheme != "https" and not local_http) or not redirect.hostname
        or redirect.username or redirect.password or redirect.query or redirect.fragment
        or not redirect.path.strip("/") or (local_http and redirect.port != port)
    ):
        raise ValueError("use the Zoom app's exact redirect URL; local HTTP must match the listener port")
    state = token_urlsafe(24)
    authorized = False
    used = False

    class AuthorizationHandler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def send_result(self, status, message):
            body = message.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            nonlocal authorized, used
            try:
                incoming = urlsplit(self.path)
                query = parse_qs(incoming.query, strict_parsing=True, max_num_fields=8)
                received_state, = query.get("state", [])
                if incoming.path != redirect.path or used or not hmac.compare_digest(
                    received_state.encode(), state.encode()
                ):
                    raise ValueError
                code, = query["code"]
                if not code or len(code) > 4096:
                    raise ValueError
            except (ValueError, KeyError):
                self.send_result(400, "Zoom 授权回调无效。")
                return
            used = True
            try:
                oauth.authorize(code, redirect_uri)
            except ZoomError as error:
                self.send_result(502, f"Zoom 授权未完成（{error}）。")
                return
            authorized = True
            self.send_result(200, "Zoom 录制授权已交给本机。可以关闭本页。")

    with HTTPServer(("127.0.0.1", port), AuthorizationHandler) as server:
        server.timeout = 0.5
        url = "https://zoom.us/oauth/authorize?" + urlencode({
            "response_type": "code", "client_id": oauth.client_id, "redirect_uri": redirect_uri,
            "state": state,
        })
        print(f"请在 Zoom 批准该应用的本地录制权限\n{url}", flush=True)
        deadline = time.monotonic() + seconds
        while not used and time.monotonic() < deadline:
            server.handle_request()
    if not authorized:
        raise ZoomError("zoom_user_authorization_incomplete", unauthorized=True)
