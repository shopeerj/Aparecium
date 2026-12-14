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

        self.user = {"login": gate.OWNER, "id": gate.OWNER_ID}
        self.repo = {"full_name": gate.REPO, "id": gate.REPO_ID}
        self.head = "2" * 40
        self.pr = {"number": 42, "state": "open", "user": {"login": "member", "id": 15},
                   "base": {"repo": self.repo, "ref": "main", "sha": self.base},
                   "head": {"repo": {"full_name": "member/Aparecium", "id": 8}, "sha": self.head}}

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

    def test_invalid_intermediate_manifest_cannot_be_hidden_by_a_valid_final_one(self):
        valid = self.file.read_bytes()
        self.file.write_text('{"version":1,"extra":"not a view"}')
        self.commit()
        self.file.write_bytes(valid)
        with self.assertRaises(ValueError):
            self.inspect()

    def test_aliases_nested_files_and_workflows_are_protected(self):
        for name in ("team-skills/UpperOnly/skill.json", "team-skills/demo/extra/skill.json",
                     "team-skills/demo/skill.json\n", ".github/workflows/ci.yml",
                     "mtgbuddy/skills/project_progress/skill.json", ".agents/skills/x/SKILL.md"):
            with self.subTest(name=name):
                path = self.root / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(self.file.read_bytes())
                with self.assertRaises(ValueError):
                    self.inspect()
                path.unlink()
                self.base = self.commit()

    def test_official_core_only_from_owner_branch(self):
        with self.assertRaises(ValueError):
            gate.identity(self.pr, True)
        self.pr["user"] = self.user
        with self.assertRaises(ValueError):
            gate.identity(self.pr, True)
        self.pr["head"]["repo"] = dict(self.repo, id=7)
        with self.assertRaises(ValueError):
            gate.identity(self.pr, True)
        self.pr["head"]["repo"] = self.repo
        self.assertEqual((self.base, self.head), gate.identity(self.pr, True))
        self.pr["user"] = dict(self.user, id=23)
        with self.assertRaises(ValueError):
            gate.identity(self.pr, True)
        self.pr["base"]["ref"] = "other"
        with self.assertRaises(ValueError):
            gate.identity(self.pr, False)

    def test_reject_untrusted_caller_stale_head_or_base(self):
        for user, head, base in ((dict(self.user, id=23), self.head, self.base),
                                 (self.user, "3" * 40, self.base), (self.user, self.head, "4" * 40)):
            with self.subTest(user=user, head=head, base=base):
                with patch.object(gate, "api", side_effect=[user, self.pr]) as api:
                    with self.assertRaises(ValueError):
                        gate.review(42, publish=head, reviewed_base=base)
                    self.assertLessEqual(api.call_count, 2)

    def test_only_the_latest_owner_status_for_this_pr_and_base_counts(self):
        description = gate.attestation(42, self.base, False)
        ok = {"state": "success", "creator": self.user, "context": gate.CONTEXT, "description": description}
        gate.check_status([dict(ok, context="different"), ok], description)
        for statuses in ([], [dict(ok, creator=dict(self.user, id=7))], [dict(ok, state="pending"), ok],
                         [dict(ok, description=gate.attestation(41, self.base, False))],
                         [dict(ok, description=gate.attestation(42, self.base, True))],
                         [dict(ok, description=gate.attestation(42, "5" * 40, False))]):
            with self.assertRaises(ValueError):
                gate.check_status(statuses, description)

    def test_rules_fail_closed_when_missing_or_broadened(self):
        checks = {"strict_required_status_checks_policy": True,
                  "required_status_checks": [{"context": gate.CONTEXT}]}
        required = [{"type": "pull_request", "parameters": {"required_review_thread_resolution": True}},
                    {"type": "deletion"}, {"type": "non_fast_forward"},
                    {"type": "required_status_checks", "parameters": checks}]
        owner = {"actor_type": "User", "actor_id": gate.OWNER_ID, "bypass_mode": "pull_request"}
        rules = {"enforcement": "active", "bypass_actors": [], "rules": required}
        update = dict(rules, bypass_actors=[owner], rules=[{"type": "update"}])
        gate.check_rules([rules, update])
        for change in ([rules], [dict(rules, bypass_actors=[owner]), update],
                       [dict(rules, rules=required[:-1]), update],
                       [rules, dict(update, bypass_actors=[dict(owner, bypass_mode="always")])],
                       [rules, dict(update, bypass_actors=[owner, dict(owner, actor_id=9)])]):
            with self.assertRaises(ValueError):
                gate.check_rules(change)
        checks["strict_required_status_checks_policy"] = False
        with self.assertRaises(ValueError):
            gate.check_rules([rules, update])

    def test_review_rechecks_actual_git_objects_and_pins_both_shas(self):
        self.pr.update(draft=False, mergeable=True, mergeable_state="clean")
        self.head = self.pr["head"]["sha"] = self.commit()
        self.git("update-ref", "refs/pull/42/head", self.head)
        self.git("switch", "-q", "--detach", self.base)
        self.git("update-ref", "refs/heads/main", self.base)
        original = gate.git
        status = {"context": gate.CONTEXT, "creator": self.user, "state": "success",
                  "description": gate.attestation(42, self.base, False)}

        def local_only(root, *args):
            if args[0] == "fetch":
                self.assertIn(f"https://github.com/{gate.REPO}.git", args)
                args = tuple(self.root.as_uri() if a.startswith("https:") else a for a in args)
            return original(root, *args)

        changed = dict(self.pr, head=dict(self.pr["head"], sha="5" * 40))
        with patch.object(gate, "__file__", str(self.root / "mtgbuddy" / "skill_gate.py")), \
                patch.object(gate, "git", side_effect=local_only), patch.object(gate, "_preflight"), \
                patch.object(gate, "_verify_candidate") as candidate, \
                patch("builtins.print"):
            with patch.object(gate, "api", side_effect=[self.user, self.pr, changed]) as calls:
                with self.assertRaisesRegex(ValueError, "新提交"):
                    gate.review(42, publish=self.head, reviewed_base=self.base)
                self.assertEqual(calls.call_count, 3)
            with patch.object(gate, "api", side_effect=[self.user, self.pr, self.pr, status]) as calls:
                gate.review(42, publish=self.head, reviewed_base=self.base)
                self.assertEqual(calls.call_args.args[0], f"repos/{gate.REPO}/statuses/{self.head}")
                self.assertIn("description=" + status["description"], calls.call_args.args)
            with patch.object(gate, "api", side_effect=[self.user, self.pr, [status], self.pr]) as calls:
                gate.review(42, verify=self.head, reviewed_base=self.base)
                self.assertTrue(all(len(c.args) == 1 for c in calls.call_args_list))
            candidate.assert_called_once_with(42, self.base, self.head, self.git("rev-parse", self.head + "^{tree}"))
            self.assertFalse(self.file.exists())

    def test_candidate_must_match_reviewed_tree_parents_and_resolved_threads(self):
        parents = [{"oid": self.base}, {"oid": self.head}]
        data = {"isDraft": False, "isInMergeQueue": False, "mergeable": "MERGEABLE", "reviewDecision": None,
                "baseRefOid": self.base, "headRefOid": self.head,
                "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                "potentialMergeCommit": {"tree": {"oid": "tree"}, "parents": {"nodes": parents}}}
        gate.check_candidate(data, self.base, self.head, "tree")
        for change in ({"headRefOid": "other"}, {"isDraft": True}, {"reviewDecision": "CHANGES_REQUESTED"},
                       {"mergeable": "CONFLICTING"}, {"potentialMergeCommit": None},
                       {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": [{"isResolved": False}]}}):
            with self.assertRaises(ValueError):
                gate.check_candidate(dict(data, **change), self.base, self.head, "tree")
        with self.assertRaises(ValueError):
            gate.check_candidate(data, self.base, self.head, "wrong-tree")
        parents.reverse()
        with self.assertRaises(ValueError):
            gate.check_candidate(data, self.base, self.head, "tree")
