import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mtgbuddy.codex_notes import CodexNotes
from mtgbuddy.live_receipts import LiveReceipts
from mtgbuddy.project_pilot import ProjectPilot
from mtgbuddy.project_replay import FixtureProjectModel
from mtgbuddy.seatalk import SeaTalkConfig, SeaTalkSmoke
from mtgbuddy.storage import Store, encode


class ArchiveRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.sent = []
        app = SeaTalkConfig("fixture", "owner", "fixture", "fixture")
        inbox = root / "inbox.db"
        client = SimpleNamespace(reply=lambda owner, text, **kw: self.sent.append(text))
        with SeaTalkSmoke(inbox, app, client=client).store.connect(write=True) as db:
            db.execute("INSERT INTO seatalk_owner VALUES (?,?)", (app.app_id, app.employee_code))
        self.calls = 0
        self.failures = 1
        self.receipts = LiveReceipts(Store(root / "receipts.db"))
        self.model = CodexNotes(self.receipts, "fixture", self.run_model)

        def new():
            return ProjectPilot(inbox, root / "state", app, "unused", sample_meetings=True,
                                client=client, model=self.model)

        self.new = new
        self.pilot = new()
        self.store = self.pilot.workflow_store
        self.pilot.receive_command("create", "owner", "新建项目 Atlas")
        self.pilot.receive_command("meeting", "owner", "Atlas：样例会议一")

    def run_model(self, cmd, *, input, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise subprocess.TimeoutExpired(cmd, 180)
        data = json.loads(input.splitlines()[-1])
        items = FixtureProjectModel().interpret_project(data["evidence"], [])
        Path(cmd[cmd.index("--output-last-message") + 1]).write_text(encode({"items": items}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def drain(self, stop_before_retry=False):
        for _ in range(60):
            if stop_before_retry:
                with self.store.connect() as db:
                    if db.execute("SELECT 1 FROM jobs WHERE job_key LIKE 'archive-retry:%'").fetchone():
                        return
            if not self.pilot.step():
                self.assertFalse(stop_before_retry)
                return
        self.fail("unexpected loop")

    def test_restart_retry_queries_and_no_second_delivery(self):
        self.drain(True)
        self.assertEqual(self.calls, 1)
        before = self.sent[:]
        self.assertIn("项目进展暂未更新", before[-1])
        self.pilot = self.new()
        self.drain()
        self.assertEqual(self.calls, 2)
        self.assertEqual(before, self.sent)
        with self.store.connect(write=True) as db:
            meeting = db.execute("SELECT * FROM meetings").fetchone()
            self.assertTrue(self.store.load(meeting["notes"])["archive"]["indexed"])
            self.assertEqual([r[0] for r in db.execute("SELECT state FROM project_sources")], ["indexed"])
            tracker = self.pilot.workflow.project_tracker
            with self.assertRaises(PermissionError):
                tracker.index_meeting(db, meeting, 1, "other", retry=True)
            self.assertIsNone(tracker.index_meeting(db, meeting, 1, "owner", retry=True))
        self.pilot.receive_command("progress", "owner", "Atlas：最新进展和待办？")
        self.drain()
        self.assertIn("支付验收", self.sent[-1])
        self.pilot.receive_command("source", "owner", "Atlas：查看原文 首批灰度")
        self.drain()
        self.assertIn("录制 12:00", self.sent[-1])
        self.assertEqual(self.calls, 2)

    def test_retry_receipt_survives_topic_drift_and_is_scoped_to_evidence(self):
        self.failures = 0
        attempt = ["meeting-archive-retry", "p", "meeting:1", 1]
        for topic in ("before", "after"):
            self.model.interpret_project({"1": {"text": "sample"}}, [topic], attempt=attempt)
        self.assertEqual(self.calls, 1)
        self.model.interpret_project({"1": {"text": "different"}}, ["after"], attempt=attempt)
        self.model.interpret_project({"1": {"text": "sample"}}, ["after"], attempt=attempt[:-1] + [2])
        self.assertEqual(self.calls, 3)

    def test_second_timeout_stops_and_replay_preserves_reason(self):
        self.failures = 2
        self.drain()
        self.pilot = self.new()
        self.drain()
        self.assertEqual(self.calls, 2)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM project_sources").fetchone()[0], "failed")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM trace WHERE reason='project_codex_timeout'").fetchone()[0], 2)
        with self.receipts.store.connect() as db:
            keys = [r[0] for r in db.execute("SELECT operation FROM live_receipts")]
        self.assertEqual(len(set(keys)), 2)
        for key in keys:
            with self.assertRaisesRegex(TimeoutError, "codex_timeout"):
                self.receipts.perform(key, self.model.model, self.fail)

    def test_wrong_revision_and_modified_evidence_are_rejected(self):
        self.drain(True)
        with self.store.connect(write=True) as db:
            m = db.execute("SELECT * FROM meetings").fetchone()
            tracker = self.pilot.workflow.project_tracker
            self.assertIsNone(tracker.index_meeting(db, m, 2, "owner", retry=True))
            with self.assertRaises(PermissionError):
                tracker.index_meeting(db, m, 1, "other", retry=True)
            db.execute("UPDATE project_sources SET evidence='{}'")
        self.drain()
        self.assertEqual(self.calls, 1)

    def test_invalid_evidence_never_retried(self):
        with patch.object(self.model, "interpret_project", return_value=[{}]) as request:
            self.drain()
            request.assert_called_once()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT reason FROM trace WHERE stage='project_index'").fetchone()[0],
                             "project_invalid_evidence")

    def test_only_actions_appear_in_progress_without_duplicate_or_stale_assignment(self):
        with patch.object(self.model, "interpret_project",
                          side_effect=lambda ev, topics: [FixtureProjectModel().interpret_project(ev, topics)[-1]]):
            self.drain()
        self.pilot.receive_command("query", "owner", "Atlas：最新进展？")
        self.drain()
        self.assertIn("最近会议的行动项", self.sent[-1])
        self.assertIn("录制 14:00", self.sent[-1])
        self.pilot.receive_command("both", "owner", "Atlas：最新进展和待办？")
        self.drain()
        self.assertEqual(self.sent[-1].count("录制 14:00"), 1)
        from mtgbuddy.skills.project_progress.tracker import _latest_actions
        with self.store.connect() as db:
            project = db.execute("SELECT id FROM projects").fetchone()[0]
            records = self.pilot.workflow.project_tracker._statements(db, project)
            updated = dict(records[0], source_key="note:later", origin={"kind": "note"}, status="已完成")
            self.assertFalse(_latest_actions([*records, updated]))

    def test_concurrent_topic_change_does_not_restart_initial_call(self):
        self._check_topic_change(restart=False)

    def test_restart_after_timeout_with_new_topic_uses_original_receipt(self):
        self._check_topic_change(restart=True)

    def _check_topic_change(self, *, restart):
        self.failures = 2
        changed = False
        with ThreadPoolExecutor(1) as pool:
            self.pilot.workflow.notes_pool = pool
            for _ in range(12):
                # Stop at submission even if the synthetic worker has already completed.
                # Draining through a fast future can otherwise skip the intended race.
                for _ in range(60):
                    if not self.pilot.step() or self.pilot.workflow.notes_pending:
                        break
                pending = self.pilot.workflow.notes_pending
                if not pending:
                    break
                pending[1].exception(timeout=2)
                if self.calls == 1 and not changed:
                    # A second source appears after the timeout receipt but before the worker resumes.
                    with self.store.connect(write=True) as db:
                        project = db.execute("SELECT id FROM projects").fetchone()[0]
                        evidence = {"1": {"kind": "note", "at": "2026-12-09T14:20:00+08:00", "offset": 0,
                                          "text": "小林说第一轮已跑完，退款用例还没验。"}}
                        items = FixtureProjectModel().interpret_project(evidence, [])
                        self.assertTrue(items)
                        db.execute("""INSERT INTO project_sources(project_id,source_key,version,state,evidence,statements)
                                      VALUES (?, 'note:later', 1, 'indexed', ?, ?)""",
                                   (project, encode(evidence), encode(items)))
                    changed = True
                    if restart:
                        self.pilot = self.new()
                        self.pilot.workflow.notes_pool = pool
        self.assertTrue(changed)
        self.assertEqual(self.calls, 2)
        self.assertEqual(sum("｜会议纪要" in text for text in self.sent), 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM project_sources WHERE source_key LIKE 'meeting:%'").fetchone()[0],
                             "failed")

    def test_background_timeout_and_retry(self):
        workflow = self.pilot.workflow
        with ThreadPoolExecutor(1) as pool:
            workflow.notes_pool = pool
            for _ in range(10):
                self.drain()
                if not workflow.notes_pending:
                    break
                workflow.notes_pending[1].exception(timeout=2)
        self.assertEqual(self.calls, 2)
        self.assertIsNone(workflow.notes_pending)
        self.assertEqual(sum("｜会议纪要" in text for text in self.sent), 1)
