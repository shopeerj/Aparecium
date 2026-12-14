import json
import threading
import unittest
from types import SimpleNamespace

from mtgbuddy.seatalk import SeaTalkConfig
from mtgbuddy.seatalk_socket import ConnectionRejected, receive_session


class FixtureConnection:
    def __init__(self, frames, actions):
        self.frames = iter(frames)
        self.actions = actions

    def recv(self):
        return json.dumps(next(self.frames))

    def send(self, raw):
        self.actions.append(json.loads(raw)["cmd"])

    def settimeout(self, seconds):
        pass


class SeaTalkSocketTests(unittest.TestCase):
    def test_ack_follows_dispatch_over_registered_connection(self):
        stop, wake = threading.Event(), threading.Event()
        actions = []

        def dispatch(event):
            self.assertEqual(event["event_type"], "new_message_received_from_thread")
            actions.append("persist")
            stop.set()
            return 200, {}, True

        workflow = SimpleNamespace(config=SeaTalkConfig("test", "", "fixture", ""),
                                   receive_authenticated_event=dispatch)
        frames = [{"cmd": "register", "code": 0, "header": {"token": "fixture-token"}},
                  {"cmd": "event", "header": {"callback_id": "test-event"},
                   "data": {"event_type": "new_message_received_from_thread"}}]
        receive_session(FixtureConnection(frames, actions), workflow, TimeoutError, stop, wake)
        self.assertEqual(actions, ["register", "persist", "ack"])
        self.assertTrue(wake.is_set())

    def test_rejected_registration_cannot_dispatch(self):
        actions = []
        workflow = SimpleNamespace(config=SeaTalkConfig("test", "", "fixture", ""))
        with self.assertRaises(ConnectionRejected):
            receive_session(FixtureConnection([{"cmd": "register", "code": 403}], actions),
                            workflow, TimeoutError, threading.Event(), threading.Event())
        self.assertEqual(actions, ["register"])
