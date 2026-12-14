"""Review a Skill PR from RJ's trusted main checkout. No PR code is checked out or run."""
import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path

from .team_skills import MAX_BYTES, MAX_SKILLS, SLUG, catalog

REPO = "shopeerj/Aparecium"
OWNER = REPO.split("/")[0]
CONTEXT = "aparecium/skill-boundary"
PATH = re.compile(rf"team-skills/({SLUG})/skill\.json".encode("ascii"))
SHA = re.compile(r"[0-9a-f]{40}")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], timeout=90)


def inspect_commits(root, base, head):
    """Check complete, linear history and the actual resulting catalog, not a paginated file list."""
    history = git(root, "rev-list", "--max-count=101", "--reverse", "--parents", base + ".." + head).splitlines()
    if not 1 <= len(history) <= 100:
        raise ValueError("需要 1 到 100 个提交")
    parent = base
    for line in history:
        commit, *parents = line.decode("ascii").split()
        if parents != [parent]:
            raise ValueError("请先将开发分支 rebase 到最新 main，保持单线提交")
        delta = git(root, "diff-tree", "-r", "--no-renames", "--no-commit-id", "--no-ext-diff",
                    "--ignore-submodules=none", "--raw", "-z", parent, commit)
        parts = delta.split(b"\0")[:-1]
        if len(parts) % 2:
            raise ValueError("无法解析 Git 变更")
        for meta, path in zip(parts[::2], parts[1::2]):
            old, new, _, _, change = meta.split()
            if (not PATH.fullmatch(path) or change not in (b"A", b"M", b"D")
                    or old not in (b":100644", b":000000") or new not in (b"100644", b"000000")):
                raise ValueError(f"越界文件或模式 {path!r}")
        parent = commit
    if parent != head or not git(root, "diff-tree", "-r", "--name-only", base, head):
        raise ValueError("缺少有效变更")
    data = []
    tree = git(root, "ls-tree", "-r", "-l", "-z", head, "--", "team-skills")
    for record in tree.split(b"\0")[:-1]:
        meta, path = record.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        match = PATH.fullmatch(path)
        if (not match or mode != b"100644" or kind != b"blob" or int(size) > MAX_BYTES or len(data) >= MAX_SKILLS):
            raise ValueError(f"无效的 Skill 文件 {path!r}")
        data.append((match[1].decode("ascii"), git(root, "cat-file", "blob", oid.decode("ascii"))))
    return catalog(data)


def api(path, *args):
    response = subprocess.check_output(["gh", "api", "--hostname", "github.com", path, *args], timeout=45)
    return json.loads(response)


def identity(pr, owner_core):
    base, head = pr["base"], pr["head"]
    if (pr["state"] != "open" or base["repo"]["full_name"] != REPO or base["ref"] != "main"
            or not SHA.fullmatch(base["sha"]) or not SHA.fullmatch(head["sha"])):
        raise ValueError("仅检查面向官方 main 的开放 PR")
    if owner_core and (pr["user"]["login"] != OWNER or (head["repo"] or {}).get("full_name") != REPO):
        raise ValueError("核心变更仅限 RJ 本人在官方仓库创建的分支和 PR")
    return base["sha"], head["sha"]


def review(number, *, publish=None, owner_core=False):
    if api("user")["login"] != OWNER:
        raise ValueError("此操作仅由 RJ 在可信环境执行")
    prefix = f"repos/{REPO}"
    path = f"{prefix}/pulls/{number}"
    base, head = identity(api(path), owner_core)
    if publish and publish != head:
        raise ValueError("最新提交已变化，请重新审核")
    # Only the owner can attest a separately reviewed upstream core commit.
    expected = head if owner_core else base
    root = Path(__file__).resolve().parents[1]
    if (git(root, "rev-parse", "HEAD").decode().strip() != expected
            or git(root, "status", "--porcelain", "--untracked-files=all")):
        raise ValueError("请使用干净的可信版本。团队审核从最新 main 运行，核心审核从 RJ 已审的提交运行")
    if owner_core:
        print("RJ 核心变更，仅核对身份和提交。请单独审阅代码和回归结果。")
        if git(root, "merge-base", base, head).decode().strip() != base:
            raise ValueError("核心分支需要同步 main")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, "init", "-q")
            git(tmp, "fetch", "--quiet", "--no-tags", "--depth=102", f"https://github.com/{REPO}.git",
                "refs/heads/main:refs/check/base", f"refs/pull/{number}/head:refs/check/head")
            for label, expected_sha in (("base", base), ("head", head)):
                if git(tmp, "rev-parse", "refs/check/" + label).decode().strip() != expected_sha:
                    raise ValueError("审核期间有新提交")
            views = inspect_commits(tmp, base, head)
            print("检查通过，合入后的命令和展示顺序")
            for view in views.values():
                print(view.command, view.description)
    print("PR", number, "base", base, "head", head)
    if publish:
        if identity(api(path), owner_core) != (base, head):
            raise ValueError("审核期间有新提交")
        description = "RJ upstream core change" if owner_core else "Skill paths, modes and catalog verified"
        status = api(f"{prefix}/statuses/{head}", "-f", "state=success", "-f", f"context={CONTEXT}",
                     "-f", f"description={description}")
        if status["creator"]["login"] != OWNER or status["state"] != "success" or status["context"] != CONTEXT:
            raise ValueError("请核对 GitHub 状态")
        print(CONTEXT, "success")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--base", help="local base ref, e.g. upstream/main")
    target.add_argument("--pr", type=int, help="RJ review of a GitHub PR")
    parser.add_argument("--owner-core", action="store_true", help="only RJ's own upstream core PR")
    parser.add_argument("--publish", metavar="REVIEWED_HEAD_SHA", help="publish only for the exact reviewed commit")
    args = parser.parse_args()
    try:
        if args.base:
            if args.publish or args.owner_core:
                parser.error("--base 只用于离线检查")
            def rev(ref):
                return git(".", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
            inspect_commits(".", rev(args.base), rev("HEAD"))
            if git(".", "status", "--porcelain", "--untracked-files=all"):
                raise ValueError("仍有未提交的文件")
            print("Skill 提交范围和清单校验通过")
        elif args.pr and args.pr > 0:
            review(args.pr, publish=args.publish, owner_core=args.owner_core)
        else:
            parser.error("请提供有效的 PR 编号")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"检查未通过。{exc}\n")


if __name__ == "__main__":
    main()
