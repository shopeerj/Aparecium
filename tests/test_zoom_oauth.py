import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from mtgbuddy.zoom_oauth import ZoomError, ZoomOAuth


SCOPE = "meeting:read:local_recording_token"


class ZoomOAuthTests(unittest.TestCase):
    def setUp(self):
        guard = patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden"))
        guard.start()
        self.addCleanup(guard.stop)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "protected" / "zoom.json"
        self.calls = []
        self.granted_scope = SCOPE
        self.oauth = ZoomOAuth("fixture-client", "fixture-secret", self.path, self.transport)

    def transport(self, host, method, path, headers, body=None):
        if host == "zoom.us":
            self.assertEqual((method, path), ("POST", "/oauth/token"))
            self.assertTrue(headers["Authorization"].startswith("Basic "))
            params = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            self.calls.append(params)
            suffix = "rotated" if params["grant_type"] == "refresh_token" else "initial"
            return 200, {"access_token": f"access-{suffix}", "refresh_token": f"refresh-{suffix}",
                         "scope": self.granted_scope, "expires_in": 3600}
        self.assertEqual((host, method), ("api.zoom.us", "GET"))
        self.assertEqual(path, "/v2/meetings/12345678901/jointoken/local_recording?bypass_waiting_room=false")
        self.assertEqual(headers["Authorization"], "Bearer access-rotated")
        return 200, {"token": "one-meeting-token", "expire_in": 120}

    def test_owner_oauth_renews_and_saves_rotated_refresh_token(self):
        callback = "http://localhost:8767/oauth/zoom"
        with patch("mtgbuddy.zoom_oauth.time.time", return_value=10000):
            self.oauth.authorize("fixture-authorization-code", callback)
        with patch("mtgbuddy.zoom_oauth.time.time", return_value=14000):
            self.assertEqual(self.oauth.join_token("12345678901"), ("one-meeting-token", 14120))
        self.assertEqual(self.calls, [
            {"grant_type": "authorization_code", "code": "fixture-authorization-code", "redirect_uri": callback},
            {"grant_type": "refresh_token", "refresh_token": "refresh-initial"},
        ])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.path.read_text())["refresh_token"], "refresh-rotated")

    def test_unrelated_scope_never_creates_credential_file(self):
        self.granted_scope = "user:read:user"
        with self.assertRaisesRegex(ZoomError, "zoom_local_recording_scope_missing"):
            self.oauth.authorize("fixture-authorization-code", "http://localhost:8767/oauth/zoom")
        self.assertFalse(self.path.exists())
