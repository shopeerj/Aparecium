# mtgbuddy 项目开发守则

本项目采用 Lumos 作为开发哲学和质量标准。开发环境提供相邻的 `Lumos` 工作区时，开始设计或改动前读取合并版 [lumos.md](../Lumos/lumos.md)，并按工作内容执行专题检查项。下列项目规则适用于所有开发环境。

| 规范 | 来源 |
| --- | --- |
| 开发哲学 | [development-philosophy.md](../Lumos/skills/development-philosophy.md) |
| 质量关卡 | [quality-gates.md](../Lumos/skills/quality-gates.md) |
| 犯错模式防御 | [error-patterns.md](../Lumos/skills/error-patterns.md) |
| 外部 API 集成 | [api-integration.md](../Lumos/skills/api-integration.md) |
| 文档同步 | [document-sync.md](../Lumos/skills/document-sync.md) |

## 在会议代听项目中执行

- 从目标团队的实际场景和可核验的运行记录出发。查证接口、计费和业务规则。重大功能先用 thinking 文档写清问题、方案和行动清单，对齐后进入实施。
- 将复杂链路拆成输入输出明确、可独立验证和恢复的阶段。配置与业务逻辑分离，计时、费用和判定 trace 放在 Harness 层。新配置省略时保持原有行为。字段或状态变更要追到命令入口、阶段交接和纪要投递等最终消费方。
- 明确决策权。身份、授权、状态推进和格式校验交给代码，纪要归纳等开放式判断交给模型，付费或不可逆动作由人确认。判定记录带上结果、理由和相关成本。
- 新接入外部 API 先核对官方文档，明确失败分类、重试和降级。测试用 mock 阻断真实 API。先干跑并检查结果，经授权后再进行付费调用，逐次持久化费用。
- 改代码前检查 Git 分支，在开发分支工作。修改链路时同步调用方、测试 mock 和验收标准。提交前完成文档同步、测试和全链路自检。

交接文档中的试点结论以记录日期为准。技术栈、存储结构和运行行为以源码、配置及可核验的运行记录为准。Lumos 的视频生成案例用于理解工程原则，具体阈值和领域规则按会议代听场景验证后采用。
