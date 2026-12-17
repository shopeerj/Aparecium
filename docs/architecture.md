# Aparecium 系统地图

面向 RJ 团队的 SeaTalk 私聊助手。把会议、备注和获准的材料整理到个人项目中，通过时间、发言者和原文核对结论。多人共用一个 Bot，每人的项目和私聊仍然隔离。

```mermaid
flowchart TD
    S[SeaTalk 事件] --> T[TeamPilot 验证账号和私聊]
    T --> P[个人 ProjectPilot]
    P --> W[MeetingWorkflow 作业队列]
    W -->|确定性命令| H
    W -->|自然语言，可选| I[意图与语言判断]
    I -->|咨询或安全降级| H
    I -->|已核对的查询类型| Q
    W -->|纯邀请加明确归属，或有效确认| A[授权与额度]
    A --> R[Recall 入会与转录]
    R --> N[生成与复核纪要]
    N --> K[项目证据和版本]
    W -->|备注 / PDF / 受限同步| K
    K -->|归档结果| D[会议结果一次回传]
    W -->|普通项目问题| Q[查询与原文]
    W -->|已注册命令| V[团队 Skill 组合只读栏目]
    F[team-skills 数据清单] --> V
    F --> H[使用指南]
    K --> Q
    K --> V
    Q --> C[原发起人私聊]
    V --> C
    H --> C
    D --> C
```

## 按问题找代码

| 问题 | 从这里开始 | 必须保留的行为 |
| --- | --- | --- |
| 谁可以使用 | `seatalk_socket.py`、`seatalk.py`、`team_pilot.py` | 服务范围和成员身份由可信事件及本机配置决定，个人内容按账号隔离 |
| 怎样处理能力咨询 | `private_guidance.py`、`private_intent.py`、`meeting.py` | 独立的常见中英文能力与代听咨询直接回当前账号可用的指南，按账号和私聊记录语言。显式备注和原文查询优先，问候不能代替项目选择或触发派会 |
| 私聊任务与派会确认 | `private_tasks.py`、`meeting.py`、`seatalk.py` | `--private-tasks` 按本人私聊绑定根消息、项目、确认时限和派会名。子任务沿用原线程，外部事件按会议找到派会任务。 |
| 怎么判断自然语言 | `private_intent.py`、`codex_notes.py` | `--private-intent` 开启后在工作流写事务外分类，检查结构、原文片段、请求时限和上下文。模型没有执行工具，查询类型直接传到检索层 |
| 怎么防止误派会 | `invitations.py`、`meeting.py` | 只按原始私聊解析单条邀请。选项目必须对应已投递的项目列表，带说明的邀请必须有当前目标的有效确认。最终派会再次验证本人、项目和授权 |
| 消息怎样进入项目 | `project_pilot.py`、`meeting.py`、`skills/project_progress/__init__.py` | 项目有独立 ID。待选队列、连续录入及已绑定项目不混用 |
| 怎样同步多条讨论 | `team_pilot.py`、`skills/project_progress/thread_registry.py`、`thread_confirmation.py`、`threads.py`、`thread_minutes.py` | `--multi-thread` 按已验证用户和根链接登记。本人提及与分享链接不一致时，由本人在私聊核对。生效后按群和回调线程收录。原文按所属项目查询，纪要和控制命令定位单条绑定，发送前复核 |
| 谁决定派会 | `team_credit.py`、`recall_runtime.py`、`recall.py` | 先核对配置、额度与回执，保留 Zoom 主持人准入及录制控制 |
| 纪要和项目原话 | [简版设计](meeting-brief-thinking.md) | 新版摘要由独立复核把关。项目引文可严格还原汉字间空格，关键词可查当前版本未摘录的发言。 |
| 如何生成纪要 | `codex_notes.py`、[会议规范](../mtgbuddy/skills/meeting_notes/SKILL.md) | 常驻模式使用公司 Codex CLI 的 `gpt-6.2-sol`。生成、复核和修订分开。每版只主动交付一次 |
| 结论怎样变化 | [项目规范](../mtgbuddy/skills/project_progress/SKILL.md)、`skills/project_progress/tracker.py` | 最新可用证据、冲突并列、确认后更新、旧结论和引文可追溯 |
| 怎样恢复 | `storage.py`、`live_receipts.py` | SQLite 作业、判定记录、外部操作回执及本机文件分开。结果不确定时先查回执 |
| 怎样增加团队命令 | `team_skills.py`、`skill_check.py`、`skill_gate.py` | 团队只提交清单。主程序验证、路由、查询、渲染和回传 |

表中的代码路径均相对 [mtgbuddy](../mtgbuddy/)。常驻入口为 `python3 -m mtgbuddy project-seatalk`。本机运维和模拟回放见 [README](../README.md)。贡献者只使用模拟回放。

## 三种 Skill 的边界

- **业务扩展**位于 `team-skills/`，唯一团队可写区域。加载时核对文件、格式、命令与栏目。已启用项目跟踪的私聊从同一份清单生成 `/help` 和命令。按当前账号与完整项目名取证，不走自由输入的写入分支。配置有误时停用团队扩展，保留原有主流程并记录原因。
- **内置能力**位于 `mtgbuddy/skills/`，由 RJ 维护。它们含可信 Python 代码以及会议和项目业务约束。材料包括明确授权的来源。群聊暂停，Google 与 Confluence 真实接入暂缓。指定线程同步依赖单独绑定。Gmail 和基于项目知识的可视化不属于当前团队可选栏目。
- **Codex 开发指引**位于 `.agents/skills/`，同样受保护。它帮助贡献者生成清单和验证结果，不参与线上推理。

## 最短验收路径

从 [贡献指南](../CONTRIBUTING.md) 运行模拟项目。若想理解原有链路，`python3 -m mtgbuddy dry-run` 回放会议，`python3 -m mtgbuddy project-dry-run` 回放冲突确认。以 [项目验收](../tests/test_project_tracking.py)、[新增命令验收](../tests/test_team_skills.py) 和 [越界拦截](../tests/test_skill_gate.py) 为证据核对实现。所有示例使用模拟数据。
