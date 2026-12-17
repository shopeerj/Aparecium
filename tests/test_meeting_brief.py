import tempfile
import unittest
from pathlib import Path

from mtgbuddy.skills.meeting_notes.review import assess
from mtgbuddy.skills.meeting_notes import pages, brief_issues, prepare_draft
from mtgbuddy.skills.project_progress.tracker import ProjectTracker, _progress, _validate
from mtgbuddy.storage import Store, encode


class MeetingBriefTests(unittest.TestCase):
    @staticmethod
    def statement(quote, ref="1"):
        return {"source": ref, "quote": quote, "kind": "decision", "topic": "验收",
                "value": "周五", "text": "周五启动验收"}

    def test_review_is_item_scoped_and_evidence_errors_win(self):
        from mtgbuddy.codex_notes import ISSUE_SCHEMA
        finding = dict(kind="detail", segment_id="T0001", quote="周五", item=1, field="due", reason="示例")
        self.assertEqual(set(finding), set(ISSUE_SCHEMA["properties"]))
        draft = {"items": [dict(text="周五启动", kind="decision"), dict(text="已确认验收", kind="decision")]}
        segments = [dict(id="T0001", text="周五启动")]
        result = assess([finding], segments, draft)
        self.assertFalse(result.pending or result.blocking)
        yellow = dict(finding, kind="uncertain")
        result = assess([yellow, yellow, finding], segments, draft)
        note = dict(draft, quality="reviewed", format="brief")
        result.apply(note)
        for size in (1400, 130):
            body = "".join(pages(note, size))
            self.assertEqual(body.count("时间待确认"), 1)
            self.assertNotIn("待复核", body)
            self.assertNotIn("示例", body)
            self.assertLess(body.index("已确认验收"), body.index("周五启动"))
        self.assertTrue(assess([finding], segments, draft, ["校验失败"]).blocking)
        for change in (dict(item=False), dict(item=0), dict(item=3), dict(segment_id="T0002"),
                       dict(quote="周四"), dict(kind="pass"), dict(reason=""), dict(override=True)):
            self.assertTrue(assess([dict(yellow, **change)], segments, draft).blocking)
        for bad in (None, {}, [None], ["旧版意见"], [finding] * 65):
            self.assertTrue(assess(bad, segments, draft).blocking)
        result = assess([yellow, dict(finding, kind="incorrect")], segments, draft)
        note = dict(draft)
        result.apply(note)
        self.assertEqual(note["items"], draft["items"][1:])
        self.assertNotIn("pending", draft["items"][0])

    def test_pending_evidence_cannot_promote_decisions_or_tasks(self):
        source = dict(kind="meeting", speaker="小林", text="周五验收")
        evidence = {"1": dict(source, pending=True), "2": source}
        values = [self.statement("周五验收", str(i)) for i in (1, 2)]
        values.append(dict(values[0], kind="task", status="已完成"))
        self.assertEqual([x["kind"] for x in _validate(values, evidence, "reviewed")],
                         ["proposal", "decision", "proposal"])

    def test_context_precedes_decisions_and_steps_in_both_layouts(self):
        note = dict(format="brief", title="试用安排", quality="reviewed", items=[
            dict(kind="action", text="发布使用指南"),
            dict(kind="context", text="新用户试用导出工具，需厘清登录与下载权限。"),
            dict(kind="decision", text="登录需账号，下载需单独授权。")])
        for size in (1400, 180):
            text = "".join(pages(note, size))
            self.assertLess(text.index("新用户"), text.index("登录需账号"))
            self.assertLess(text.index("登录需账号"), text.index("发布使用指南"))
            self.assertEqual(text.count("新用户"), 1)
        self.assertTrue(brief_issues({"items": note["items"] * 2}))

    def test_only_unique_contiguous_han_spacing_in_meetings(self):
        raw = self.statement("周五验收")
        for quality, expected in (("reviewed", "decision"), ("needs_review", "proposal"), ("partial", "proposal")):
            entry = {"kind": "meeting", "speaker": "测试", "text": "确认周 五验收。"}
            checked, = _validate([raw], {"1": entry}, quality)
            self.assertEqual((checked["quote"], checked["kind"]), ("周 五验收", expected))
        self.assertEqual(raw["quote"], "周五验收")
        for kind in ("doc", "pdf", "sheet", "note", "thread"):
            with self.assertRaises(ValueError):
                _validate([raw], {"1": dict(entry, kind=kind)}, "reviewed")
        for source, quote in (("周 五验收，周 五验收", "周五验收"), ("周五 1 0 点", "周五 10 点"),
                              ("周五 Go Live", "周五 GoLive"), ("周五验收", "周五上线"),
                              ("周五，验收", "周五验收")):
            with self.subTest(source=source), self.assertRaises(ValueError):
                _validate([self.statement(quote)], {"1": dict(entry, text=source), "2": dict(entry, text=quote)},
                          "reviewed")
        with self.assertRaises(ValueError):
            _validate([dict(raw, owner="某人")], {"1": entry}, "reviewed")

    def test_brief_exposes_conditions_without_placeholders_or_losing_warnings(self):
        note = dict(format="brief", quality="reviewed", title="试点上线",
                    items=[dict(kind="action", text="提交验收记录", owner="小明", due="周五", depends_on="测试完成"),
                           dict(kind="decision", text="仅开放一组用户")],
                    archive=dict(project="Atlas", indexed=True, conflict=True))
        body, = pages(note)
        self.assertLess(body.index("关键结论"), body.index("下一步"))
        self.assertIn("**\n\n项目　Atlas", body)
        for token in ("小明", "周五", "测试完成", "存在分歧", "查看原文"):
            self.assertIn(token, body)
        for token in ("会议背景", "转录中未见", "待确认问题", "预计完成时间", "负责人待确认"):
            self.assertNotIn(token, body)
        warning, = pages(dict(note, limited_recording=True, quality="needs_review"))
        self.assertIn("仅整理已录制片段", warning)
        self.assertIn("待复核", warning)
        self.assertTrue(brief_issues({"items": note["items"] * 4}))
        self.assertTrue(brief_issues({"items": [{"text": "长" * 321}]}))

    def test_retry_hint_matches_mode_without_rewriting_notes(self):
        for layout in ("brief", "full", "empty"):
            note = dict(format=layout, quality="needs_review", title="试点",
                        items=[] if layout == "empty" else [dict(kind="decision", text="保留「重试纪要」原话")])
            task = "\n".join(pages(note, task_mode=True))
            self.assertIn("「/重试纪要」", task)
            self.assertNotIn("「/重试纪要」", "\n".join(pages(note)))
            if note["items"]:
                self.assertIn("保留「重试纪要」原话", task)

    def test_a_brief_requires_real_supplementary_quotes(self):
        segments = [{"id": "T0001", "text": "周五验收。"}, {"id": "T0002", "text": "只开 放试点组。"}]
        raw = dict(kind="decision", text="周五仅验收试点组", quote="周五验收", segment_id="T0001",
                   owner=None, due=None, depends_on=None)

        def check(support):
            return prepare_draft({"title": "试点", "items": [dict(raw, support=support)]}, segments)

        good = dict(quote="只开放试点组", segment_id="T0002")
        draft, _, issues = check([good])
        self.assertFalse(issues)
        self.assertEqual(draft["items"][0]["support"][0]["quote"], "只开 放试点组")
        self.assertEqual(good["quote"], "只开放试点组")
        for support in ([dict(good, segment_id="T0001")], [dict(good, quote="全面开放")],
                        [good] * 7, ["bad"], [dict(good, extra="ignored")], 1, None):
            draft, _, issues = check(support)
            self.assertFalse(draft["items"])
            self.assertTrue(issues)

    def test_long_progress_prioritizes_conflicts_keeps_both_sides(self):
        origin = dict(kind="meeting", title="上线会", at="2026-12-12T01:00:00+00:00",
                      speaker="甲", offset=0, anchor="录制 01:00")
        def row(i, kind, quote, speaker):
            return dict(kind=kind, text=quote, topic="开关" if kind == "position" else str(i), value=quote,
                        source_key="meeting:1", version=1, quote=quote, origin=dict(origin, offset=i, speaker=speaker))
        records = [row(0, "position", "周四", "甲"), row(1, "position", "周五", "乙")]
        records.extend(row(i, "proposal", str(i) + "补充信息" * 15, "乙") for i in range(2, 35))
        output = "\n".join(_progress(records))
        for marker in ("待确认", "周四", "周五", "34补充", "未展开"):
            self.assertIn(marker, output)
        self.assertLess(len(output), 1200)

    def test_quote_search_reaches_unsummarized_speech_only_in_current_project_and_version(self):
        with tempfile.TemporaryDirectory() as path:
            store = Store(Path(path) / "test.sqlite3")
            tracker = ProjectTracker(store, None)
            with store.connect(write=True) as db:
                for project, version, words in (("one", 1, "旧稿"), ("two", 1, "其他项目"), ("one", 2, "细节")):
                    db.execute("INSERT OR IGNORE INTO projects(id,owner,name,name_key) VALUES(?,?,?,?)",
                               (project, "owner", project, project))
                    origin = dict(kind="meeting", title="验收会", at="2026-12-12T01:00:00+00:00", speaker="小明",
                                  offset=0, anchor="录制 00:00", text="周五验收")
                    evidence = {"1": origin, "2": dict(origin, text="补充材料" + words, offset=1234)}
                    checked = _validate([self.statement("周五验收")], evidence, "reviewed")
                    db.execute("""INSERT INTO project_sources(project_id,source_key,version,state,evidence,statements)
                                  VALUES(?, 'meeting:1', ?, 'indexed', ?, ?)""",
                               (project, version, encode(evidence), encode(checked)))
                result = tracker.answer(db, "one", "查看原文 补充材料", "owner")
                self.assertIn("补充材料细节", result)
                self.assertNotIn("其他项目", result)
                self.assertNotIn("旧稿", result)
                self.assertNotIn("补充材料", tracker.answer(db, "one", "查看原文", "owner"))
                with self.assertRaises(PermissionError):
                    tracker.answer(db, "one", "查看原文 补充材料", "foreign")
