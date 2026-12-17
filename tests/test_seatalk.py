import http.client
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy.seatalk import ACK, CALLBACK_PATH, SeaTalkClient, SeaTalkConfig, SeaTalkHandler, SeaTalkSmoke
from mtgbuddy.storage import encode
from mtgbuddy.webhooks import running_server


APP = SeaTalkConfig("fixture-app", "fixture-owner", "fixture-app-secret", "fixture-signing-secret")


def test_message(event_id="ev-1", *, employee_code=APP.employee_code,
                 app_id=APP.app_id, command="/mtgbuddy ping test-01"):
    return {
        "event_type": "message_from_bot_subscriber", "event_id": event_id, "app_id": app_id,
        "timestamp": 1796774400, "event": {
            "employee_code": employee_code, "message": {"tag": "text", "text": {"content": command}},
        },
    }


class SeaTalkSmokeTests(unittest.TestCase):
    def setUp(self):
        original_connect = socket.socket.connect

        def loopback_only(sock, address):
            if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1"}:
                raise AssertionError("test blocked an external network call")
            return original_connect(sock, address)

        guard = patch.object(socket.socket, "connect", loopback_only)
        guard.start()
        self.addCleanup(guard.stop)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "live.sqlite3"
        self.calls = []

        def provider(path, payload, token=""):
            self.calls.append((path, payload, token))
            if path == "/auth/app_access_token":
                return 200, {"code": 0, "app_access_token": "fixture-token", "expire": 7200}
            return 200, {"code": 0}

        self.service = SeaTalkSmoke(self.path, APP, SeaTalkClient(APP, provider))
        server = running_server(self.service, background=False, handler=SeaTalkHandler)
        self.port = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)

    def post(self, event, *, sign=True, route=CALLBACK_PATH):
        body = encode(event).encode()
        headers = {"Content-Type": "application/json"}
        if sign:
            headers["Signature"] = APP.callback_signature(body)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("POST", route, body, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_challenge_and_deduplicated_private_round_trip(self):
        challenge = {
            "app_id": APP.app_id, "event_type": "event_verification", "event_id": "verify",
            "event": {"seatalk_challenge": "fixture-challenge"},
        }
        self.assertEqual(
            self.post(challenge, sign=False), (200, {"seatalk_challenge": "fixture-challenge"})
        )
        self.assertEqual(self.post(test_message()), (200, ACK))
        self.assertEqual(self.post(test_message()), (200, ACK))
        self.assertTrue(self.service.step())
        self.assertFalse(self.service.step())
        self.assertEqual([call[0] for call in self.calls], [
            "/auth/app_access_token", "/messaging/v2/single_chat",
        ])
        _, payload, token = self.calls[-1]
        self.assertEqual(token, "fixture-token")
        self.assertEqual(payload["employee_code"], APP.employee_code)
        self.assertEqual(payload["message"]["text"]["content"], "已收到你的消息，私聊连接正常。")

    def test_ignores_non_owner_non_test_commands_and_non_private_events(self):
        self.assertEqual(self.post(test_message(), sign=False)[0], 401)
        self.assertEqual(self.post(test_message(app_id="different"))[0], 403)
        self.assertEqual(self.post(test_message(employee_code="another")), (200, ACK))
        self.assertEqual(self.post(test_message(command="unrelated private text")), (200, ACK))
        group = {**test_message(), "event_type": "new_mentioned_message_received_from_group_chat"}
        self.assertEqual(self.post(group), (200, ACK))
        self.assertEqual(self.post(test_message(), route="/webhooks/recall")[0], 404)
        self.assertFalse(self.service.step())
        self.assertEqual(self.calls, [])
        with self.service.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_private_thread_reply_contract_survives_token_refresh(self):
        requests = []

        def provider(path, payload, token=""):
            if path == "/auth/app_access_token":
                return 200, {"code": 0, "app_access_token": "fixture", "expire": 300}
            self.assertEqual(path, "/messaging/v2/single_chat")
            requests.append(payload)
            return 200, {"code": 100 if len(requests) == 1 else 0}

        client = SeaTalkClient(APP, transport=provider)
        client.reply(APP.employee_code, "result", thread_id="original", card_title="unused")
        expected = {"employee_code": APP.employee_code, "message": {
            "tag": "text", "thread_id": "original", "text": {"format": 1, "content": "result"}}}
        self.assertEqual(requests, [expected, expected])

    def test_token_expiry_retries_once_after_explicit_rejection(self):
        sent = []
        tokens = iter(("expired", "fresh"))

        def provider(path, payload, token=""):
            if path == "/auth/app_access_token":
                return 200, {"code": 0, "app_access_token": next(tokens), "expire": 7200}
            sent.append(token)
            return 200, {"code": 100 if token == "expired" else 0}

        self.service.client = SeaTalkClient(APP, provider)
        self.assertEqual(self.post(test_message()), (200, ACK))
        self.assertTrue(self.service.step())
        self.assertEqual(sent, ["expired", "fresh"])

    def test_uncertain_delivery_is_not_replayed(self):
        sends = []

        def provider(path, payload, token=""):
            if path == "/auth/app_access_token":
                return 200, {"code": 0, "app_access_token": "token", "expire": 7200}
            sends.append(payload)
            raise TimeoutError

        self.service.client = SeaTalkClient(APP, provider)
        self.assertEqual(self.post(test_message()), (200, ACK))
        self.assertTrue(self.service.step())
        restarted = SeaTalkSmoke(self.path, APP, SeaTalkClient(APP, provider))
        self.assertFalse(restarted.step())
        self.assertEqual(self.post(test_message()), (200, ACK))
        self.assertFalse(restarted.step())
        self.assertEqual(len(sends), 1)
        with restarted.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM jobs").fetchone()[0], "uncertain")

    def test_binding_change_blocks_previously_queued_reply(self):
        self.assertEqual(self.post(test_message()), (200, ACK))
        changed = SeaTalkConfig(APP.app_id, "other-owner", APP.app_secret, APP.signing_secret)
        restarted = SeaTalkSmoke(self.path, changed, self.service.client)
        self.assertTrue(restarted.step())
        self.assertEqual(self.calls, [])
        with restarted.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM jobs").fetchone()[0], "blocked")

    def test_first_signed_private_ping_binds_one_owner(self):
        unbound = SeaTalkConfig(APP.app_id, "", APP.app_secret, APP.signing_secret)
        service = SeaTalkSmoke(self.path, unbound, self.service.client)

        def receive(event, signed=True):
            raw = encode(event).encode()
            return service.receive(raw, APP.callback_signature(raw) if signed else "")

        command = f"/mtgbuddy ping {service.pairing_code}"
        self.assertEqual(receive(test_message("unsigned", command=command), signed=False)[0], 401)
        self.assertEqual(receive(test_message("guess")), (200, ACK, False))
        self.assertEqual(receive(test_message("pair", command=command)), (200, ACK, True))
        other = test_message("another", employee_code="another", command=command)
        self.assertEqual(receive(other), (200, ACK, False))
        restarted = SeaTalkSmoke(self.path, unbound, self.service.client)
        self.assertIsNone(restarted.pairing_code)
        self.assertTrue(restarted.step())
        self.assertEqual(self.calls[-1][1]["employee_code"], APP.employee_code)
