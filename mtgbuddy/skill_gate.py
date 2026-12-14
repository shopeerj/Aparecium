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
OWNER_ID = 366907015
REPO_ID = 1495729301
CONTEXT = "aparecium/skill-boundary"
PATH = re.compile(rf"({SLUG})/skill\.json".encode("ascii"))
SHA = re.compile(r"[0-9a-f]{40}")


def git(root, *args):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", str(root), *args], timeout=90)


def _snapshot(root, commit):
    """Compare complete root entries (name, mode, type and object ID) outside the Skill tree."""
    protected, skills = [], None
    for line in git(root, "ls-tree", "--full-tree", "-z", commit).split(b"\0")[:-1]:
        meta, name = line.split(b"\t", 1)
        if name != b"team-skills":
            protected.append(line)
            continue
        mode, kind, oid = meta.split()
        if mode != b"040000" or kind != b"tree" or skills is not None:
            raise ValueError("越界的团队目录")
        skills = oid.decode("ascii")
    return protected, skills


def _catalog_at(root, tree, blobs):
    if tree is None:
        return {}
    entries = git(root, "ls-tree", "--full-tree", "-r", "-t", "-l", "-z", tree).split(b"\0")[:-1]
    if not 0 < len(entries) <= 2 * MAX_SKILLS:
        raise ValueError("越界或空的 Skill 目录")
    folders, files = set(), {}
    for entry in entries:
        meta, path = entry.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        if mode == b"040000" and kind == b"tree" and re.fullmatch(SLUG.encode("ascii"), path):
            folders.add(path)
            continue
        match = PATH.fullmatch(path)
        if not match or mode != b"100644" or kind != b"blob" or int(size) > MAX_BYTES:
            raise ValueError(f"越界文件或模式 {path!r}")
        if oid not in blobs:
            blobs[oid] = git(root, "cat-file", "blob", oid.decode("ascii"))
        files[match[1]] = blobs[oid]
    if folders != files.keys() or len(entries) != 2 * len(files):
        raise ValueError("越界目录或重复清单")
    return catalog((slug.decode("ascii"), raw) for slug, raw in files.items())


def inspect_commits(root, base, head):
    """Validate every snapshot, never checking out or executing the submitted tree."""
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ValueError("需要完整提交 SHA")
    history = git(root, "rev-list", "--max-count=101", "--reverse", "--parents", base + ".." + head).splitlines()
    if not 1 <= len(history) <= 100:
        raise ValueError("需要 1 到 100 个提交")
    trusted, original = _snapshot(root, base)
    parent, blobs = base, {}
    for line in history:
        commit, *parents = line.decode("ascii").split()
        if parents != [parent]:
            raise ValueError("请先将开发分支 rebase 到最新 main，保持单线提交")
        protected, skills = _snapshot(root, commit)
        if protected != trusted:
            raise ValueError("越界修改了团队目录之外的 Git 对象")
        views = _catalog_at(root, skills, blobs)
        parent = commit
    if parent != head or skills == original:
        raise ValueError("缺少有效变更")
    return views


def api(path, *args):
    response = subprocess.check_output(["gh", "api", "--hostname", "github.com", path, *args], timeout=45)
    return json.loads(response)


def _owner(user):
    return user and user.get("id") == OWNER_ID and user.get("login") == OWNER


def _official(repo):
    return repo and repo.get("id") == REPO_ID and repo.get("full_name") == REPO


def identity(pr, owner_core):
    base, head = pr["base"], pr["head"]
    if (pr["state"] != "open" or not _official(base["repo"]) or base["ref"] != "main"
            or not SHA.fullmatch(base["sha"]) or not SHA.fullmatch(head["sha"])):
        raise ValueError("仅检查面向官方 main 的开放 PR")
    if owner_core and (not _owner(pr["user"]) or not _official(head["repo"])):
        raise ValueError("核心变更仅限 RJ 本人在官方仓库创建的分支和 PR")
    return base["sha"], head["sha"]


def attestation(number, base, owner_core):
    return f"PR #{number} {'owner-core' if owner_core else 'team-skills'} base {base}"


def check_status(statuses, description):
    # GitHub returns newest first. Never accept an older green result behind a pending or failed one.
    latest = next((s for s in statuses if s["context"].casefold() == CONTEXT), None)
    if (not latest or latest["state"] != "success" or not _owner(latest.get("creator"))
            or latest.get("description") != description):
        raise ValueError("缺少 RJ 对本次 PR 和当前基线的有效检查结果")


def check_rules(rulesets):
    """Require independent, non-bypassable protections alongside the owner-only update rule."""
    required = {"update", "pull_request", "deletion", "non_fast_forward", "required_status_checks"}
    owner = {"actor_type": "User", "actor_id": OWNER_ID, "bypass_mode": "pull_request"}
    for ruleset in rulesets:
        if ruleset["enforcement"] != "active":
            continue
        bypass = ruleset.get("bypass_actors")
        for rule in ruleset["rules"]:
            kind, params = rule["type"], rule.get("parameters", {})
            if bypass != ([owner] if kind == "update" else []):
                continue
            if kind == "pull_request" and not params.get("required_review_thread_resolution"):
                continue
            if kind == "required_status_checks" and (
                    not params.get("strict_required_status_checks_policy")
                    or not any(c["context"] == CONTEXT for c in params["required_status_checks"])):
                continue
            required.discard(kind)
    if required:
        raise ValueError(f"主分支缺少有效保护 {sorted(required)}")


def _preflight(prefix):
    # Look up only rulesets actually applying to main, including their bypass actors.
    rules = api(f"{prefix}/rules/branches/main")
    ids = {rule["ruleset_id"] for rule in rules if rule.get("ruleset_source") == REPO}
    check_rules(api(f"{prefix}/rulesets/{key}") for key in sorted(ids))
    users = api(f"{prefix}/collaborators?per_page=100")
    policy = api(f"{prefix}/actions/permissions/fork-pr-contributor-approval")
    if len(users) != 1 or not _owner(users[0]) or policy["approval_policy"] != "all_external_contributors":
        raise ValueError("上游写入成员或外部工作流审批策略已变化，请先复核")


def check_candidate(data, base, head, tree):
    """Prove exactly which tree GitHub would merge. Only GitHub can authorize the update."""
    threads = data["reviewThreads"]
    if (data["baseRefOid"] != base or data["headRefOid"] != head or data["isDraft"]
            or data["isInMergeQueue"] or data["mergeable"] != "MERGEABLE"
            or data["reviewDecision"] not in (None, "APPROVED")
            or threads["pageInfo"]["hasNextPage"] or any(not row["isResolved"] for row in threads["nodes"])):
        raise ValueError("PR 版本、讨论或审查状态未通过")
    candidate = data["potentialMergeCommit"]
    if (not candidate or candidate["tree"]["oid"] != tree
            or [p["oid"] for p in candidate["parents"]["nodes"]] != [base, head]):
        raise ValueError("GitHub 候选合并树与已审版本不一致")


def _verify_candidate(number, base, head, tree):
    query = """query($number: Int!) {
      repository(owner:"shopeerj",name:"Aparecium") {
        pullRequest(number:$number) {
          baseRefOid headRefOid isDraft isInMergeQueue mergeable reviewDecision
          reviewThreads(first:100) { pageInfo { hasNextPage } nodes { isResolved } }
          potentialMergeCommit { tree { oid } parents(first:3) { nodes { oid } } }
        }
      }
    }"""
    response = api("graphql", "-f", f"query={query}", "-F", f"number={number}")
    check_candidate(response["data"]["repository"]["pullRequest"], base, head, tree)


def _team_review(number, base, head):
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
        return git(tmp, "rev-parse", head + "^{tree}").decode().strip()


def review(number, *, publish=None, verify=None, reviewed_base=None, owner_core=False):
    if not _owner(api("user")):
        raise ValueError("此操作仅由 RJ 在可信环境执行")
    prefix = f"repos/{REPO}"
    path = f"{prefix}/pulls/{number}"
    pr = api(path)
    base, head = identity(pr, owner_core)
    if pr["number"] != number or (publish is not None and verify is not None):
        raise ValueError("PR 编号或检查模式不匹配")
    if publish is not None or verify is not None:
        if (reviewed_base, publish if publish is not None else verify) != (base, head):
            raise ValueError("基线或最新提交已变化，请重新审核")
    expected = head if owner_core else base
    root = Path(__file__).resolve().parents[1]
    if (git(root, "rev-parse", "HEAD").decode().strip() != expected
            or git(root, "status", "--porcelain", "--untracked-files=all")):
        raise ValueError("请使用干净的可信版本。团队审核从最新 main 运行，核心审核从 RJ 已审的提交运行")
    if owner_core:
        print("RJ 核心变更，仅核对身份和提交。请单独审阅代码和回归结果。")
        if git(root, "merge-base", base, head).decode().strip() != base:
            raise ValueError("核心分支需要同步 main")
        tree = git(root, "rev-parse", head + "^{tree}").decode().strip()
    else:
        tree = _team_review(number, base, head)
    print("PR", number, "base", base, "head", head)
    if not (publish or verify):
        return
    _preflight(prefix)
    description = attestation(number, base, owner_core)
    if verify:
        check_status(api(f"{prefix}/commits/{head}/statuses?per_page=100"), description)
        _verify_candidate(number, base, head, tree)
    current = api(path)
    if current["number"] != number or identity(current, owner_core) != (base, head):
        raise ValueError("审核期间有新提交")
    if publish:
        status = api(f"{prefix}/statuses/{head}", "-f", "state=success", "-f", f"context={CONTEXT}",
                     "-f", f"description={description}")
        check_status([status], description)
        print(CONTEXT, "success")
    elif (current["draft"] or current.get("auto_merge") or current.get("mergeable") is not True
          or current.get("mergeable_state") not in ("clean", "blocked")):
        raise ValueError("PR 尚未就绪，或存在未解决的合入限制")
    else:
        # The aggregate state can include the owner-only update rule. Never override a server denial.
        print("候选树和门禁核验通过。GitHub 状态", current["mergeable_state"])
        print("只允许向普通合并接口提交已审 head。若 GitHub 拒绝，停止合入。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--base", help="local base ref, e.g. upstream/main")
    target.add_argument("--pr", type=int, help="RJ review of a GitHub PR")
    parser.add_argument("--owner-core", action="store_true", help="only RJ's own upstream core PR")
    parser.add_argument("--reviewed-base", metavar="BASE_SHA", help="exact main commit reviewed")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--publish", metavar="HEAD_SHA", help="publish a result after review")
    action.add_argument("--verify", metavar="HEAD_SHA", help="read-only final verification before merge")
    args = parser.parse_args()
    try:
        if args.base:
            if args.publish or args.verify or args.reviewed_base or args.owner_core:
                parser.error("--base 只用于离线检查")
            def rev(ref):
                return git(".", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
            inspect_commits(".", rev(args.base), rev("HEAD"))
            if git(".", "status", "--porcelain", "--untracked-files=all"):
                raise ValueError("仍有未提交的文件")
            print("Skill 提交范围和清单校验通过")
        elif args.pr and args.pr > 0:
            review(args.pr, publish=args.publish, verify=args.verify, reviewed_base=args.reviewed_base,
                   owner_core=args.owner_core)
        else:
            parser.error("请提供有效的 PR 编号")
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"检查未通过。{exc}\n")


if __name__ == "__main__":
    main()
