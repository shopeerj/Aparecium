# 给团队贡献者和他们的 Codex

只需仓库和 Python 3.9 以上版本。提交时使用你自己的 GitHub 账号和 Fork。服务配置、私聊白名单与 GitHub 权限彼此独立。请勿索取或使用 RJ 的账号、Token、Keychain 和本机数据库。

## 可以直接交给 Codex 的任务

> 阅读 shopeerj/Aparecium 的 AGENTS.md，按 aparecium-skill 做一个「上线检查」。输入 /上线检查 Atlas 时，先列待办，再列风险和结论。用模拟项目验证，仅从我的 Fork 提草稿 PR。

仅想了解能力时，运行下面第一条命令。第二条用两场模拟会议和一条风险备注预览当前示例。如示例已删除，请从清单选另一个命令。

```sh
python3 -m mtgbuddy.skill_check
python3 -m mtgbuddy.skill_check --demo 项目简报
```

## 一个 Skill 就是一份清单

团队只可更改 `team-skills/<slug>/skill.json`。目录名用小写英文开头，可用数字和单个连字符分词，最多 40 个字符。每个目录只放这一个 UTF-8 普通文件，至多 2 KiB。整个目录最多 12 个命令，方便在私聊指南里浏览。清单不包含代码、提示词、自由模板、链接或额外文件。

例如新增 `team-skills/release-check/skill.json`。模拟验收时，先看到小林和周宁的待办，然后看到值班风险，最后是周五与下周二两种安排及出处。

```json
{
  "version": 1,
  "command": "上线检查",
  "sections": ["tasks", "risks", "decisions"]
}
```

| 栏目 | 结果 |
| --- | --- |
| `decisions` | 已确认结论及未解决的分歧，保留时间、角色和原话 |
| `risks` | 记录过的风险及原文，无法据此推断风险已解决 |
| `tasks` | 未完成的行动项、负责人、期限和出处 |
| `history` | 被后续决定取代的已确认安排 |

`version` 固定为整数 1。命令全局唯一，使用 2 至 10 个汉字，不带斜杠。「会议」和「技能」保留。栏目至少一个，按数组顺序显示，不能重复。私聊用 `/命令 完整项目名`，只能查本人项目。改名后旧命令会失效。删除整个清单即可取消命令，已有记录保留。指南和测试随清单变化。

## 从开发到提 PR

1. 在 GitHub Fork [上游](https://github.com/shopeerj/Aparecium)。克隆自己的 Fork。确认 `origin` 指向自己、`upstream` 指向官方仓库，已有远端时先核实再复用。缺少上游时执行 `git remote add upstream https://github.com/shopeerj/Aparecium.git`。
2. 先 `git fetch upstream main`，再 `git switch -c codex/release-check upstream/main --no-track`。只做受托变更。已有分支先检查工作区，保持基于最新上游的单线历史。不同步时在本人分支整理提交，不向上游强推。
3. 在仓库根目录执行下列示例。删除时将预览替换为检查清单，确认原命令已消失。摘录预览结果即可，无须修改核心测试。

```sh
python3 -m mtgbuddy.skill_check --demo 上线检查
python3 -m unittest discover -s tests -q
git add -- team-skills/release-check/skill.json
git diff --cached --check
git diff --cached
git commit -m "Add release readiness view"
python3 -m mtgbuddy.skill_gate --base upstream/main
```

4. 受托提交 PR 时，先确认 `gh api user --jq .login` 与 Fork 所有人一致。将分支推到本人 Fork。下面命令仅适用于 `origin` 已确认是本人 Fork，且使用 GitHub CLI 的情况。

```sh
git push -u origin codex/release-check
gh pr create --draft --repo shopeerj/Aparecium --base main --head "$(gh api user --jq .login):codex/release-check"
```

PR 说明写清命令、使用场景、输入样例、预期结果、删除或改名影响和测试结果。检查整个分支的每次提交，最多 100 个。中间版本也必须全部是合法清单，不能夹带或先改再还原核心文件。发现基础能力不足时说明具体缺口，交 RJ 另行处理。

提交 PR 后停止。等待 RJ 在可信环境审核。检查尚未运行时 GitHub 会显示等待中，追加提交会需要重新检查。合入后由 RJ 决定何时发布，PR 本身不会更新线上服务。
