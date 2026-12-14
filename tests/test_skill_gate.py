import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mtgbuddy import skill_gate as gate


class SkillBoundary(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scope = patch.dict("os.environ", {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
        self.scope.start()
        self.addCleanup(self.scope.stop)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.filemode", "true")
        self.protected = self.root / "core.py"
        self.protected.write_text("trusted")
        self.base = self.commit()
        self.file = self.root / "team-skills" / "demo" / "skill.json"
        self.file.parent.mkdir(parents=True)
        self.file.write_text(json.dumps({"version": 1, "command": "回看决定", "sections": ["history"]}))

    def git(self, *args):
        return gate.git(self.root, *args).decode().strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def inspect(self):
        return gate.inspect_commits(self.root, self.base, self.commit())

    def test_add_change_delete(self):
        self.assertIn("/回看决定", self.inspect())
        self.base = self.git("rev-parse", "HEAD")
        self.file.write_text(self.file.read_text().replace("history", "tasks"))
        self.assertEqual(("tasks",), self.inspect()["/回看决定"].sections)
        self.base = self.git("rev-parse", "HEAD")
        self.file.unlink()
        self.assertEqual({}, self.inspect())

    def test_hidden_core_change_later_reverted(self):
        self.protected.write_text("changed")
        self.commit()
        self.protected.write_text("trusted")
        with self.assertRaisesRegex(ValueError, "越界"):
            self.inspect()

    def test_move_core_to_allowed_path(self):
        self.protected.replace(self.file)
        with self.assertRaisesRegex(ValueError, "越界"):
            self.inspect()

    def test_mixed_pr_cannot_edit_checks(self):
        (self.root / ".github").mkdir()
        (self.root / ".github" / "CODEOWNERS").write_text("* @another")
        with self.assertRaisesRegex(ValueError, "越界"):
            self.inspect()

    def test_runner_and_manifest_are_never_executed(self):
        (self.file.parent / "test.py").write_text("raise AssertionError()")
        with self.assertRaisesRegex(ValueError, "越界"):
            self.inspect()

    def test_symlink_and_executable(self):
        self.file.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "越界"):
            self.inspect()
        self.base = self.git("rev-parse", "HEAD")
        self.file.unlink()
        self.file.symlink_to("../../core.py")
        with self.assertRaisesRegex(ValueError, "越界"):
            self.inspect()

    def test_invalid_manifest_in_git_tree(self):
        self.file.write_text('{"exec":"disallowed"}')
        with self.assertRaisesRegex(ValueError, "仅支持"):
            self.inspect()

    def test_pr_identity_cannot_be_claimed_or_swapped(self):
        pr = {"state": "open", "user": {"login": "member"},
              "base": {"repo": {"full_name": gate.REPO}, "ref": "main", "sha": "1" * 40},
              "head": {"repo": {"full_name": "member/Aparecium"}, "sha": "2" * 40}}
        self.assertEqual(("1" * 40, "2" * 40), gate.identity(pr, False))
        with self.assertRaises(ValueError):
            gate.identity(pr, True)
        pr["user"]["login"] = gate.OWNER
        with self.assertRaises(ValueError):
            gate.identity(pr, True)
        pr["head"]["repo"]["full_name"] = gate.REPO
        self.assertEqual(("1" * 40, "2" * 40), gate.identity(pr, True))
        with patch.object(gate, "api", side_effect=[{"login": gate.OWNER}, pr]) as api:
            with self.assertRaisesRegex(ValueError, "最新提交"):
                gate.review(42, publish="3" * 40, owner_core=True)
            self.assertEqual(2, api.call_count)
        pr["base"]["ref"] = "other"
        with self.assertRaises(ValueError):
            gate.identity(pr, True)
