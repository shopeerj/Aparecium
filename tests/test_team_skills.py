import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy import team_skills
from mtgbuddy.dry_run import BINDING, ZOOM_URL, chat_event, workflow_for
from mtgbuddy.project_replay import FixtureProjectModel, _CONFIRM, _PLAN, _PRODUCT, _RELEASE
from mtgbuddy.skill_check import sample_project
from mtgbuddy.skills.project_progress.tracker import SECTION_TITLES


def manifest(**values):
    return json.dumps({"version": 1, "command": "发布复盘", "sections": ["tasks", "decisions", "risks", "history"],
                       **values}).encode()


class TeamSkills(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "team-skills" / "release-review"
        self.folder.mkdir(parents=True)
        self.path = self.folder / "skill.json"
        self.path.write_bytes(manifest())

    def test_repository_manifests_with_actual_guide_and_private_delivery(self):
        catalog = team_skills.load_views()
        workflow = sample_project(self.root / "mock")
        self.assertEqual(catalog, workflow.team_views)
        for command, view in catalog.items():
            self.assertIn(command + " 项目名", workflow.guide)
            result = self.chat(workflow, view.slug + "-view", command + " Atlas")
            positions = [result.index("**" + SECTION_TITLES[k] + "**") for k in view.sections]
            self.assertEqual(sorted(positions), positions)

    def chat(self, workflow, key, text, **extra):
        before = len(workflow.services.receipts("send"))
        workflow.store.accept("seatalk", chat_event(key, text, **extra))
        workflow.drain()
        message, = workflow.services.receipts("send")[before:]
        self.assertEqual(BINDING.chat, message["chat"])
        return message["text"]

    def test_private_read_only_conflict_then_confirmation_and_pending_choice(self):
        with patch.object(team_skills, "ROOT", self.folder.parent):
            workflow = sample_project(self.root / "mock")
        self.assertIn("/发布复盘 项目名", self.chat(workflow, "help", "/help"))
        self.chat(workflow, "pending", "暂时保留这个备注")
        with workflow.store.connect(write=True) as db:
            db.execute("INSERT INTO projects VALUES('other', 'other', 'OtherProject', 'otherproject')")
            with self.assertRaises(PermissionError):
                workflow.project_tracker.project_view(db, "other", BINDING.sender, ["tasks"])
        with patch.object(FixtureProjectModel, "interpret_project", side_effect=AssertionError("unexpected model call")):
            reply = self.chat(workflow, "query", "/发布复盘 atlas")
            for part in ("待确认", _PRODUCT, _RELEASE, "陈晨", "周宁", "前提是支付验收通过", "小林", "周五晚的值班覆盖"):
                self.assertIn(part, reply)
            self.assertLess(reply.index("**待办**"), reply.index("**结论与分歧**"))
            self.assertIn("完整项目名", self.chat(workflow, "usage", "/发布复盘"))
            for n, text in enumerate(("OtherProject", "At", ZOOM_URL, "新建项目 Secret")):
                self.assertIn("未找到", self.chat(workflow, "invalid-" + str(n), "/发布复盘 " + text))
        sent = len(workflow.services.receipts("send"))
        for i, overrides in enumerate(({"sender": "other"}, {"chat": "other"}, {"chat_type": "group"})):
            workflow.store.accept("seatalk", chat_event(f"wrong-{i}", "/发布复盘 Atlas", **overrides))
        workflow.drain()
        self.assertEqual(sent, len(workflow.services.receipts("send")))
        self.assertEqual(2, len(workflow.services.receipts("dispatch")))
        with workflow.store.connect() as db:
            self.assertEqual(["暂时保留这个备注"], [row[0] for row in db.execute("SELECT content FROM project_pending")])
            self.assertEqual(2, db.execute("SELECT count(*) FROM projects").fetchone()[0])
            self.assertEqual(3, db.execute("SELECT count(*) FROM project_sources").fetchone()[0])
            self.assertEqual(1, db.execute("SELECT count(*) FROM trace WHERE stage='team_skill' AND outcome='pass' AND cost=0").fetchone()[0])
        self.chat(workflow, "cancel", "取消这条")
        self.chat(workflow, "confirm", "Atlas：" + _CONFIRM, occurred_at="2026-12-10T15:00:00+08:00")
        current, prior = self.chat(workflow, "check", "/发布复盘 Atlas").split("**历史安排**")
        self.assertIn(_CONFIRM, current)
        self.assertNotIn(_RELEASE, current)
        self.assertIn(_PLAN, prior)

    def test_add_update_remove_and_disabled_or_invalid_catalog(self):
        def start():
            return workflow_for(self.root / "run", projects=True, tracking_model=FixtureProjectModel())

        with patch.object(team_skills, "ROOT", self.folder.parent):
            self.assertNotIn("/发布复盘", workflow_for(self.root / "simple", projects=True).guide)
            workflow = start()
            self.chat(workflow, "create", "新建项目 Empty")
            self.assertIn("没有可核对", self.chat(workflow, "query", "/发布复盘 Empty"))
            self.path.write_bytes(manifest(command="风险一览", sections=["risks"]))
            self.assertIn("/风险一览", start().guide)
            self.assertNotIn("/发布复盘", start().guide)
            self.path.write_bytes(b"{}")
            self.assertEqual({}, start().team_views)
            self.path.unlink()
            self.assertEqual({}, start().team_views)
            self.path.symlink_to(self.root / "nonexistent")
            with self.assertRaises(ValueError):
                team_skills.load_views()
            self.path.unlink()
            (self.folder / "run.py").write_text('raise AssertionError()')
            with self.assertRaises(ValueError):
                team_skills.load_views()

    def test_no_code_links_reserved_words_or_ambiguous_data(self):
        invalid = [manifest(version=True), manifest(version=1.0), manifest(command="会议"), manifest(command="help"),
                   manifest(command="上线\n通知"), manifest(command="技能"), manifest(url="https://example.invalid"),
                   manifest(prompt="send"), manifest(sections=["tasks", "tasks"]), manifest(sections=[]),
                   manifest(sections=[{}]), manifest(sections=["dispatch"]), b"\xff", b"[" * 1800,
                   b'{"version":1,"version":1,' + manifest()[1:], manifest() + b" " * 2048]
        for raw in invalid:
            with self.subTest(raw=raw[:70]), self.assertRaises(ValueError):
                team_skills.parse_view("sample", raw)
        with self.assertRaises(ValueError):
            team_skills.catalog([("alpha", manifest()), ("beta", manifest())])
