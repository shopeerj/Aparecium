"""Offline dialogue transitions. No network, paid service, or live private data."""
import ssl
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from mtgbuddy.dry_run import chat_event, workflow_for
from mtgbuddy.team_credit import TeamCredit


NUMBER = "10000000001"
LABEL = "会议号：100 0000 0001"
URL = "https://zoom.us/j/" + NUMBER
ROOM = "https://example.zoom.us/my/sample.room"
OTHER = "https://zoom.us/j/20000000002"
PASSWORD = "?pwd=fixture"


class IntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.credit = TeamCredit(self.root, initial_cents=500)
        for target in ("socket.socket.connect", "subprocess.run"):
            guard = patch(target, side_effect=AssertionError("outside fixture"))
            guard.start()
            self.addCleanup(guard.stop)
        transport = patch("mtgbuddy.recall.HTTPSConnection")
        self.http = transport.start()
        self.addCleanup(transport.stop)
        self.reply = self.http.return_value.getresponse.return_value
        self.reply.status = 302
        self.reply.getheader.return_value = URL
        self.model = Mock(model="offline", cost=0)
        self.model.classify_private.side_effect = TimeoutError
        self.sequence = 0
        self.restart()

    def restart(self):
        self.workflow = workflow_for(self.root, projects=True, intent_model=self.model)
        self.workflow.binding = replace(self.workflow.binding, team_credit=self.credit)

    def chat(self, text):
        self.sequence += 1
        w = self.workflow
        before = len(w.services.receipts("send"))
        w.store.accept("seatalk", chat_event(f"event-{self.sequence}", text))
        w.drain()
        messages = [m["text"] for m in w.services.receipts("send")[before:]]
        self.assertTrue(messages)
        reply = "\n".join(messages)
        self.assertNotIn("pwd=", reply)
        return reply

    def rows(self, table):
        with self.workflow.store.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM " + table)]

    def dispatched(self):
        return [d["zoom_url"] for d in self.workflow.services.receipts("dispatch")]

    def test_input_order_and_field_labels_do_not_change_authority(self):
        for source in (URL, LABEL, "Meeting ID: 100-0000-0001", "代听会议：\nZoom 链接：" + ROOM + "\n" + LABEL,
                       LABEL + "\r\nZoom链接: " + ROOM, ROOM + " " + LABEL, "请帮我参会 " + URL, "please join " + URL,
                       "代我去参会：" + URL + "，每周四的评审会", "Zoom 链接：" + URL + "\n" + LABEL):
            with self.subTest(source=source):
                reply = self.chat(source)
                self.assertIn(NUMBER, reply)
                self.assertIn("归哪个项目", reply)
                self.assertEqual([p["url"] for p in self.rows("private_invites")], [URL])
                self.assertFalse(self.dispatched())
                self.chat("取消这条")
        self.model.classify_private.assert_not_called()

    def test_room_outage_then_number_replay_and_explicit_new_project(self):
        self.http.return_value.request.side_effect = TimeoutError
        self.assertIn("会议号", self.chat(ROOM))
        self.assertEqual(self.http.call_count, 2)
        self.assertFalse(self.rows("project_pending"))
        self.assertIn(NUMBER, self.chat(LABEL))
        self.assertEqual(self.http.call_count, 2)
        reply = self.chat("代听会议：\nzoom链接：" + ROOM + "\n" + LABEL)
        self.assertIn("仅按", reply)
        self.assertEqual(len(self.rows("project_pending")), 1)
        self.restart()
        self.assertIn("新建项目 Demo Launch项目", self.chat("Demo Launch项目"))
        self.assertFalse(self.rows("projects"))
        self.assertFalse(self.dispatched())
        self.assertFalse(self.rows("project_materials"))
        self.chat("新建项目 Demo Launch项目")
        self.assertEqual(self.dispatched(), [URL])
        self.assertEqual(self.rows("projects")[0]["id"], self.rows("meetings")[0]["project_id"])
        self.assertEqual(self.http.call_count, 4)
        self.model.classify_private.assert_not_called()

    def test_same_invite_recovers_missing_pre_upgrade_ticket_and_preserves_password(self):
        self.chat(URL + PASSWORD)
        with self.workflow.store.connect(write=True) as db:
            db.execute("DELETE FROM private_invites")
        self.assertIn("重发", self.chat("Demo Launch项目"))
        self.assertIn("已在等待", self.chat(URL + PASSWORD))
        self.assertEqual(len(self.rows("private_invites")), 1)
        self.assertIn("新建项目 Demo Launch项目", self.chat("Demo Launch项目"))
        self.assertFalse(self.dispatched())
        self.chat("新建项目 Demo Launch项目")
        self.assertEqual(self.dispatched(), [URL + PASSWORD])
        self.model.classify_private.assert_not_called()

    def test_unknown_name_is_a_proposal_instead_of_material(self):
        self.chat(URL)
        for name in ("Project Delta", "Blue Sky", "蓝图", "Demo Launch项目"):
            self.assertIn("新建项目 " + name, self.chat(name))
        self.assertFalse(self.rows("projects"))
        self.assertFalse(self.rows("project_materials"))
        self.assertEqual(len(self.rows("project_pending")), 1)
        self.assertFalse(self.dispatched())
        self.model.classify_private.assert_not_called()

    def test_another_room_does_not_steal_pending_choice(self):
        self.chat("新建项目 Atlas")
        self.chat(URL + PASSWORD)
        request = "代我去参会：" + OTHER + "，每周四的需求评审会"
        self.assertIn("取消这条", self.chat(request))
        self.assertIn("重新核对", self.chat("1"))
        self.assertFalse(self.dispatched())
        self.chat("取消这条")
        self.assertIn("只代听本次", self.chat(request))
        self.assertFalse(self.dispatched())
        self.chat("1")
        self.assertEqual(self.dispatched(), [OTHER])
        self.model.classify_private.assert_not_called()

    def test_verified_redirect_mismatch_and_invalid_alias_never_use_unverified_number(self):
        for location in (OTHER, "/signin", "https://invalid.example/j/" + NUMBER, "/j/" + NUMBER + "?zak=secret"):
            self.reply.getheader.return_value = location
            answer = self.chat("代听会议：\n" + ROOM + "\n" + LABEL)
            self.assertNotIn("归哪个项目", answer)
        self.assertIn("不一致", self.chat(OTHER + "\n" + LABEL))
        self.http.return_value.request.side_effect = TimeoutError
        self.chat("代听会议：\n" + ROOM + PASSWORD + "\n" + LABEL)
        self.http.return_value.request.side_effect = ssl.SSLError()
        self.chat("代听会议：\n" + ROOM + "\n" + LABEL)
        self.assertFalse(self.rows("private_invites"))
        self.assertFalse(self.rows("meetings"))

    def test_retry_does_not_repeat_at_dispatch(self):
        self.chat("新建项目 Atlas")
        self.http.return_value.request.side_effect = [TimeoutError(), None]
        self.reply.getheader.return_value = URL + PASSWORD
        self.assertIn(NUMBER, self.chat(ROOM))
        self.chat("1")
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.dispatched(), [URL + PASSWORD])
        for call in self.http.return_value.request.call_args_list:
            self.assertEqual(call.args, ("GET", "/my/sample.room"))

    def test_untrusted_and_ambiguous_fields_never_create_invites(self):
        self.chat("新建项目 Atlas")
        for text in ("不要代我参会 " + URL, "代听会议：\n" + URL + "\n不要代听", "如果代听 " + URL,
                     "代我去参会：" + URL + "，请取消", "代听会议：" + URL + "，" + OTHER,
                     "代听会议：\n" + LABEL + "\n" + LABEL, "会议号：123", "会议号：100 0000 0001 2 3",
                     "代听会议：\n" + ROOM + "\n密码：fixture", "“" + LABEL + "”", "会议号：" + NUMBER + "？",
                     "代听会议：https://example.zoom.us.invalid/j/" + NUMBER, URL + PASSWORD + "&zak=bad",
                     "代听会议：\n" + URL + "\nhttps://example.invalid", "怎么代听 " + URL):
            with self.subTest(text=text):
                self.chat(text)
                self.assertFalse(self.rows("private_invites"))
                self.assertFalse(self.rows("project_pending"))
                self.assertFalse(self.dispatched())
        self.http.assert_not_called()

    def test_queued_number_is_not_enough_and_expired_choices_need_review(self):
        self.chat("新建项目 Atlas")
        w = self.workflow
        w.store.accept("seatalk", chat_event("queued", LABEL))
        w.store.accept("seatalk", chat_event("guess", "1"))
        w.drain()
        self.assertFalse(self.dispatched())
        with w.store.connect(write=True) as db:
            db.execute("UPDATE private_invites SET offered_at=0")
        self.assertIn("重新核对", self.chat("1"))
        self.assertFalse(self.dispatched())
        self.chat("1")
        self.assertEqual(self.dispatched(), [URL])
