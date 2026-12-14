import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from secrets import token_urlsafe
from urllib.parse import parse_qs

from .recall import zoom_invitation
from .seatalk import SeaTalkConfig


def receive_local_credentials(app_id: str, *, seconds: int = 600, trial: bool = False, workspace: bool = False,
                              websocket: bool = False, recall_only: bool = False, team_recall: bool = False):
    """Accept setup credentials exactly once through a separate loopback listener."""
    route = "/" + token_urlsafe(24)
    credentials = None
    recall_field = '<p><label>Recall 东京区 API Key <input type="password" name="recall_key" required></label></p>'
    meeting_fields = recall_field + '<p><label>本场 Zoom 参会链接 <input type="password" name="zoom_url" required></label></p>'
    trial_fields = meeting_fields if trial else ""
    workspace_field = ('<p><label>Google 访问令牌 <input type="password" name="google_token" required></label></p>'
                       if workspace else "")
    signing_field = ("" if websocket else
                     '<p><label>Signing Secret <input type="password" name="signing_secret" required></label></p>')
    instructions = ("App Secret 将保存到 macOS 钥匙串，供 Aparecium 登录后自动启动。"
                    if websocket else "凭据只传给本机测试进程，并保留在进程内存中。")
    title = "Aparecium 本机 Recall 联调" if recall_only else "SeaTalk 本机联调"
    secret_fields = (meeting_fields if recall_only else
                     '<p><label>App Secret <input type="password" name="app_secret" required></label></p>'
                     + signing_field + trial_fields + workspace_field)
    if recall_only:
        instructions = "Key 只交给本机，用于 Aparecium 的这一场 Zoom 测试。"
    if team_recall:
        title = "Aparecium 团队代听"
        instructions = "验证东京区连接后，密钥将保存到这台 Mac 的钥匙串，仅供本机常驻服务使用。"
        secret_fields = recall_field

    class SetupHandler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, format, *args):
            pass

        def _valid_request(self):
            return self.path == route and self.headers.get("Host") == self.server.expected_host

        def _respond(self, status, message):
            payload = message.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if not self._valid_request():
                self._respond(404, "Setup page not found.")
                return
            self._respond(200, f"""<!doctype html><meta charset="utf-8">
<title>{title}</title>
<h1>{title}</h1>
<p>{instructions}</p>
<form method="post" autocomplete="off">
  {secret_fields}
  <button>交给本机进程</button>
</form>""")

        def do_POST(self):
            nonlocal credentials
            origin = self.headers.get("Origin")
            same_origin = origin == f"http://{self.server.expected_host}" or (
                origin in (None, "null") and self.headers.get("Sec-Fetch-Site") == "same-origin"
            )
            if not self._valid_request() or not same_origin:
                self._respond(403, "Setup origin denied.")
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 1 <= length <= 8192:
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode(), strict_parsing=True)
                if team_recall:
                    key, = fields["recall_key"]
                    if not key or not key.isascii() or not key.isprintable() or " " in key:
                        raise ValueError
                    credentials = key
                    self._respond(200, "已交给本机。请查看本机服务的连接检查结果。")
                    return
                if recall_only:
                    key, = fields["recall_key"]
                    invitation, = fields["zoom_url"]
                    if not key or any(char.isspace() for char in key):
                        raise ValueError
                    credentials = key, zoom_invitation(invitation.strip())
                    self._respond(200, "已收到。Aparecium 正在检查东京区连通性。")
                    return
                app_secret, = fields["app_secret"]
                signing_secret, = ("",) if websocket else fields["signing_secret"]
                if not app_secret.strip() or (not websocket and not signing_secret.strip()):
                    raise ValueError
                signing_secret.encode("latin-1")
                config = SeaTalkConfig(app_id, "", app_secret, signing_secret)
                if trial:
                    key, = fields["recall_key"]
                    invitation, = fields["zoom_url"]
                    if not key or any(char.isspace() for char in key):
                        raise ValueError
                    credentials = config, key, zoom_invitation(invitation.strip())
                elif workspace:
                    token, = fields["google_token"]
                    if not token or any(char.isspace() for char in token):
                        raise ValueError
                    credentials = config, token
                else:
                    credentials = config
            except (ValueError, KeyError):
                self._respond(400, "请检查本机联调设置中的必填字段和格式。")
                return
            self._respond(200, "收到。本机联调进程正在启动。")

    with HTTPServer(("127.0.0.1", 0), SetupHandler) as server:
        server.expected_host = f"127.0.0.1:{server.server_port}"
        server.timeout = 0.5
        print(f"本机一次性设置 http://{server.expected_host}{route}", flush=True)
        deadline = time.monotonic() + seconds
        while credentials is None and time.monotonic() < deadline:
            server.handle_request()
    if credentials is None:
        raise ValueError("local setup page expired")
    return credentials
