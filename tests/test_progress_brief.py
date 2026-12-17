"""Offline checks for the private task progress view."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy.dry_run import chat_event
from mtgbuddy.project_replay import _CONFIRM, _REFUND
from mtgbuddy.skill_check import sample_project
from mtgbuddy.storage import encode


class ProgressBriefTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workflow = sample_project(Path(tmp.name))
        self.store = self.workflow.store
        self.tracker = self.workflow.project_tracker
        with self.store.connect() as db:
            self.project = db.execute("SELECT * FROM projects WHERE name='Atlas'").fetchone()

    def answer(self, question="最新进展？", **kwargs):
        with self.store.connect() as db:
            return self.tracker.answer(db, self.project["id"], question, self.project["owner"], compact=True, **kwargs)

    def test_competing_dates_then_confirmation_and_task_update(self):
        before = self.answer()
        for marker in ("需要确认", "周五", "周二", "陈晨 · 产品负责人", "周宁 · 发布负责人", "下一步", "风险"):
            self.assertIn(marker, before)
        self.assertNotIn("**已确认**", before)
        for index, note in enumerate((_CONFIRM, _REFUND)):
            self.store.accept("seatalk", chat_event(f"note-{index}", "Atlas：" + note,
                                                   occurred_at=f"2026-12-11T16:4{index}:00+08:00"))
            self.workflow.drain()
        after = self.answer(plan=dict(locale="zh", section="progress_tasks"))
        for marker in ("已确认", "周二", "10%", "通过支付验收", "退款用例待验证", "小林", "12 月 10 日 18:00"):
            self.assertIn(marker, after)
        self.assertNotIn("需要确认", after)
        self.assertNotIn(_CONFIRM, after)
        self.assertIn(_CONFIRM, self.answer("查看原文 周宁"))
        self.assertIn("Project update", self.answer(plan=dict(locale="en", section="progress")))
        with self.store.connect() as db, self.assertRaises(PermissionError):
            self.tracker.answer(db, self.project["id"], "最新进展？", "someone-else", compact=True)

    def install_unreviewed(self):
        with self.store.connect(write=True) as db:
            row = db.execute("SELECT * FROM meetings WHERE id=2").fetchone()
            note = self.store.load(row["notes"])
            transcript = self.store.load(note["transcript"])
            segments, evidence, statements = [], {}, []
            for i in range(53):
                ref = str(i + 1)
                text = ("Could we share the pilot guide next week?" if not i else
                        f"Apakah kita bisa mencoba skenario alternatif nomor {i}?")
                segments.append(dict(id=f"S{ref}", speaker="发言人 1100", text=text, start_ms=i*1000))
                evidence[ref] = dict(kind="meeting", title="演示 · 待复核纪要", text=text, anchor="录制",
                                     at="2026-12-09T14:18:00+08:00", speaker="发言人 1100", offset=i*1000)
                statements.append(dict(kind="proposal", topic=f"议题{ref}", source=ref, text=text, quote=text))
            transcript["segments"] = segments
            note["transcript"] = self.store.save(2, "transcript", transcript)
            item = dict(kind="proposal", text="会上提议下周分享试用指南。", quote=segments[0]["text"], segment_id="S1")
            note["items"] = [item, item, dict(item, kind="decision", text="已全量上线"),
                             dict(item, kind="action", text="不可靠指派", support=[dict(segment_id="S2", quote="missing")]),
                             dict(item, kind="background", text="有疑问的内容", segment_id="S3", quote=segments[2]["text"])]
            note["quality"] = "unreviewed"
            note["review_findings"] = [dict(kind="uncertain", segment_id="S3")]
            db.execute("UPDATE meetings SET notes=? WHERE id=2", (self.store.save(2, "notes-v2", note),))
            db.execute("DELETE FROM project_sources WHERE source_key!='meeting:2'")
            db.execute("UPDATE project_sources SET evidence=?,statements=?", (encode(evidence), encode(statements)))

    def test_long_unreviewed_discussion_is_not_a_decision_or_assignment(self):
        self.install_unreviewed()
        with patch.object(self.tracker.model, "interpret_project", side_effect=AssertionError("query must stay local")):
            result = self.answer()
            self.assertEqual(result.count("下周分享试用指南"), 1)
            self.assertIn("待核实", result)
            self.assertNotRegex(result, "已全量上线|不可靠指派|有疑问的内容|下一步|发言人|另有|Could|Apakah|已确认")
            self.assertLess(len(result), 250)
            self.assertIn("Could we share", self.answer("查看原文 pilot"))
            self.assertIn("nomor 52", self.answer("查看原文 nomor 52"))
        with self.store.connect(write=True) as db:
            db.execute("UPDATE meetings SET note_revision=2 WHERE id=2")
        self.assertNotIn("试用指南", self.answer())
        with self.store.connect(write=True) as db:
            db.execute("UPDATE meetings SET note_revision=1, sender='someone-else' WHERE id=2")
        self.assertNotIn("试用指南", self.answer())
