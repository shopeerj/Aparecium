# Aparecium

Aparecium 是运行在本机的 SeaTalk 会议助手。它支持 Zoom 代听、纪要回传、项目归档，以及按项目查询进展、待办和原话。Python 模块名为 `mtgbuddy`。

## 团队从这里开始

把仓库链接交给 Codex，描述你希望在私聊里看到什么。先读 [AGENTS.md](AGENTS.md)、[系统地图](docs/architecture.md) 和 [贡献指南](CONTRIBUTING.md)。仓库内附 [Codex 开发指引](.agents/skills/aparecium-skill/SKILL.md)，无需配置真实账号即可离线验证。

团队只可增删改查 `team-skills/<slug>/skill.json`，通过本人的 Fork 提草稿 PR，由 RJ [审核和决定合入](docs/maintainer.md)。内置 Python、鉴权、部署和审核机制仅由 RJ 维护。[设计取舍](docs/skill-boundary.md)

```sh
python3 -m mtgbuddy.skill_check
python3 -m mtgbuddy.skill_check --demo 项目简报
```

在启用项目跟踪的私聊，发送 `/help` 查看当前可用的项目快捷查询。例如 `/项目简报 Atlas` 按设定顺序展示结论和分歧、风险及待办，并保留原文出处。示例清单如已删除，可用第一条命令查看当前清单。

## 跑通模拟会议

在项目目录用 Python 3.9 或更新版本运行回放和测试。会议回放使用本机模拟服务。

```sh
python3 -m mtgbuddy dry-run
python3 -m unittest discover -s tests -v
```

回放派发两场使用同一试点链接的模拟会议。第一场在最终转录先到、派会回执丢失和投递前重启的条件下完成，复核修订后自动投递。第二场将证据中的听不清片段标为待复核并投递。输出包含原模拟私聊的回执、纪要和分页查询结果。

每次回放写入新的 `.local/dry-runs/run-*` 目录，控制台最后一行给出路径。 `workflow.sqlite3` 保存会议、作业时延和判定记录，`provider.sqlite3` 保存模拟服务的回执，`workflow-artifacts/` 保存带校验值的脱敏转录、候选稿和交付纪要。模型日志显示 `fixture-notes`，模拟费用为 0。

## 手动发送模拟事件

```sh
python3 -m mtgbuddy serve
```

服务默认绑定本机端口 `8765`。另开终端，在项目目录发送一条模拟私聊邀请和一条状态查询。

```sh
python3 - <<'PY'
from mtgbuddy.dry_run import ZOOM_URL, chat_event, submit

submit(8765, "seatalk", chat_event("manual-invite", ZOOM_URL))
submit(8765, "seatalk", chat_event("manual-status", "会议状态"))
PY
```

回执保存在 `.local/server/provider.sqlite3`。再次演练可用 `--state-dir` 指向一个新目录。已持久化的工作在重新启动后续跑。 `/health` 响应显示模拟服务状态。模拟回放也覆盖单场授权和关闭常驻授权的历史分支。实际私聊默认生成纪要，发送 `/help` 随时查看由当前已启用 Skill 汇总的指南。

## B 第一批本机验收

运行已确认的「Atlas 支付灰度」私聊样例。回放使用同一 Zoom 链接的两场模拟会议和三条个人备注，全部通过本机签名模拟回调。

```sh
python3 -m mtgbuddy project-dry-run
```

回放核对新建项目、编号选择、重启恢复与连续录入。个人建议保留为备选，第二场的分歧在当次归档时提示，后续查询并列时间、角色和原话。发起人在私聊写明双方确认后更新项目进展，待办期限和负责人可追溯。终端会显示整个私聊，亦保存为 `.local/project-dry-runs/run-*/private-chat.md`。本次回放使用模拟模型，费用为 0。

发送不带项目的材料时，可回复编号、项目全名或唯一关键词。Bot 也会提示「接下来发的都归 项目名」。只有收到这条明确指令才连续录入。可用「结束录入」关闭，也可以在个别消息里另写项目。编号用于当前待归属消息，选定后沿用原素材。

### 在 SeaTalk 私聊体验样例

使用现有的 SeaTalk 本人绑定，通过一次性本机设置页注入应用凭据。样例模式使用单独的本机目录，只受理「样例会议一」与「样例会议二」，会议部分由模拟转录驱动，项目归属和纪要合并成一条私聊结果。

```sh
python3 -m mtgbuddy project-seatalk --sample-meetings \
  --state-dir .local/project-seatalk-samples \
  --configure-app '<App ID>'
```

### 项目路由与 Workspace 读取原型

```sh
python3 -m mtgbuddy serve --projects --state-dir .local/project-replay
```

该入口用于手动验证本机项目路由和材料计数。已绑定本人私聊的单场真实会议联调服务可以在 `trial` 中显式传入 `--projects`，走第一批的登记与查询路径，由公司 Codex `gpt-6.2-sol` 抽取证据。

较早的 Workspace 读取原型保留在单场服务的 `--workspace-materials` 模式下，和第一批模式分开。该原型通过进程环境提供获准的 Google Workspace 只读访问令牌 `MTGBUDDY_GOOGLE_ACCESS_TOKEN`，令牌只交给 Google 的指定 API。

发送「项目名：材料链接」可读取 Google Doc、Google Sheets 页签、带可用线程标识的 Gmail 链接及可提取文字的 Drive PDF。发送「项目名：最新进展？」或「项目名：有哪些待办？」可查询已读取材料、项目纪要和备注。答复会给出原话、材料位置和能够核实的时间与作者，并区分待处理和读取失败。每条查询最多使用最近 36 条证据。SeaTalk 附件和指定线程使用下述项目联调入口。

PDF 读取使用 `pypdf`。常驻服务使用自己的 `.local/seatalk-live-venv`，独立材料联调可用 `.local/project-venv`。首次读取与查询用合成 PDF 验收，真实读取仅在本人发送附件并明确项目归属后进行。

## B 第二批材料接入

用下列命令回放 Atlas 样例。回放按 Docs、Sheets、PDF 顺序导入三份材料，再刷新第二版，核对当前进展、待办、原文定位及旧版留存。PDF 样例走实际本机文本提取。

```sh
.local/project-venv/bin/python -m mtgbuddy workspace-dry-run
```

Aparecium 私聊发「项目名：链接」即可导入。Sheets 使用指定页签的链接。再发同一个链接，或发送「项目名：刷新材料 链接」，可读取新版。用「项目名：查看历史原文 关键词」读取已归档的原话，链接打开当前文件。普通进展与待办只引用当前可用版本，文件访问被明确拒绝后暂停引用该文件和历史版本。

读取真实公司文件时，使用独立的本人联调目录，以相同 Python 环境启动 `project-seatalk --workspace-materials`。对每条获准链接传入一次 `--workspace-allow-link`，未列出的文件或 Sheets 页签会在调用 Google 之前拒绝。通过 `--configure-app` 的一次性本机设置页填入获准的 Google 访问令牌，也可用进程环境中的 `MTGBUDDY_GOOGLE_ACCESS_TOKEN`。Google 授权须覆盖指定测试文件和所需 API。隔离目录内按原链接导入与刷新，测试文件由用户修改。当前验收使用样例 Google 响应，真实 Google OAuth 和公司文件访问待授权验证。

本人 PDF 联调可用 `project-seatalk --pdf-uploads '测试文件.pdf'` 启用获准附件。用 SeaTalk 私聊输入框的文件选择器上传 PDF，收到归属提示后选项目。将同名 PDF 上传到同一项目可刷新，并继续查询旧版原话。Bot 下载 SeaTalk 签名事件中的附件，引用文件名、上传时间和页码。

真实 Google Docs、Sheets 和 Confluence 接入暂缓。

## B 第三批 SeaTalk 指定线程

```sh
python3 -m mtgbuddy thread-dry-run
```

回放用本机 HTTP 接收模拟签名事件，以 Atlas 和 Orion 验证两种绑定入口、项目归属、增量去重、原文定位和重启恢复。也核对其他群或线程、冒用身份、暂停期间的消息、移出后原文失效，以及只读补同步的版本更新。回放使用合成消息和模拟 SeaTalk API。

### 每个账号和项目绑定多条线程

在 `project-seatalk` 中添加 `--multi-thread` 启用。常驻服务升级时保留原有 `--thread-sync` 和 `--thread-route`，另加新开关。未添加开关时沿用单线程模式。首次启动会在本机事务中迁移旧绑定、暂停状态和待选项目请求，保留原文索引。上线前做好本机备份。停用新功能时在新版程序去掉开关，避免旧版程序按每人一行操作升级后的数据库。

同一个项目可重复添加线程。每位已验证用户各自确认来源，私聊名单中的邮箱成员请先在私聊发一次 `/help`。同一人只能把一条讨论归入一个项目，换项目须先解绑。

| 目标 | 私聊示例 |
| --- | --- |
| 为已有项目绑定 | `/Atlas：绑定 根消息链接` |
| 先发链接再选项目 | `/绑定 根消息链接`，回复项目编号、全名、唯一关键词或 `/新建项目 Atlas` |
| 看该项目所有线程、状态和根链接 | `Atlas：线程列表` 或 `/线程列表 Atlas` |
| 看讨论摘要 | `Atlas：线程纪要`。多条时按列表选择，例如 `Atlas：线程纪要 2` |
| 查原话 | `Atlas：查看原文 关键词` |
| 暂停、恢复或解绑 | `/Atlas：暂停线程同步`、`/Atlas：继续线程同步`、`/Atlas：解绑线程`。多条时在末尾加项目内序号 |

把「根消息链接」换成 SeaTalk 根消息的真实分享链接。在目标线程中发「@Aparecium 绑定」。分享标识与回调一致时直接开始同步。如果私聊提示核对，请对照项目和链接，在 10 分钟内按提示确认。

**之前已经提及过 Bot**　私聊发「/Atlas：线程状态」，或查询该线程的纪要，按提示确认即可。多条待选时发「/确认绑定 2」，数字换成当前项目显示的选项。新提及在 7 天内可重新核对，旧版缺少提及时间时从登记时算起。若存在多个无法区分的讨论，或没有可核验的记录，请在线程中发「@Aparecium 绑定 根消息链接」。

也可直接在线程内发「@Aparecium 绑定到 Atlas」，或发「@Aparecium 绑定」再回私聊选项目。收到确认后，普通文字回复自动同步。仅在线程内提及、没有根消息分享链接时，列表会说明缺少链接。

每个项目独立编号。单条不显示序号，多条时按项目内的选项选择。解绑后的号码不再使用。曾在多个项目登记过线程时，用序号操作须带项目名，即使后来只剩一个项目。通过链接登记的线程也可用原链接代替序号。新增线程仅接收确认后的事件。私聊确认时从下一秒开始收录，以免误收同秒内更早的回复。原线程的补读权限不会扩展到新线程或其他用户。离群或解绑将停用对应来源的引用，已排队的结果在发送前复核授权。

离线多线程验收使用 `python3 -B -m unittest discover -s tests -p 'test_multi_thread.py' -v`。详见[方案与验收](docs/multi-thread-thinking.md)。

### 兼容单线程配置

已获准联调的单条线程通过 `project-seatalk --thread-sync '<线程根消息分享链接>'` 指定。私聊发「绑定 线程分享链接」，或在指定线程里发「@Aparecium 绑定」，再在私聊选择项目。已知道项目时，可在私聊发「项目名：绑定 线程分享链接」，也可在线程发「@Aparecium 绑定到 项目名」。项目名唯一匹配时直接绑定。SeaTalk 会推送 Bot 曾被提及的线程的新消息；首次使用可在该线程提及一次。收到同步确认后可发「项目名：查看原文 关键词」，核对时间、原话和原消息链接。

在真实租户中，SeaTalk 分享链接的消息标识可能与应用回调的线程标识不同。用同一条已授权的实测回复核对两种标识后，可将核准映射保存到本机，并在启动时使用 `--thread-route`。该配置同时校验根消息、回调群和回调线程。能核对原消息分享链接时使用该链接，否则引用原线程和发言时间。

发「线程状态」「暂停线程同步」「继续线程同步」「解绑线程」管理绑定。离开群组或解除绑定后，先前同步的该来源退出项目原文查询。历史补同步需要额外的单线程读取权限，获准后可用 `--thread-read` 启用「补同步线程」。每次最多读取两页，包含平台可见、且在本轮启用之后的新增消息和已知编辑。平台最多提供最近七天的回复。当前线程原文可查，项目进展与待办继续使用已校验的项目陈述。 [SeaTalk 线程事件](https://open.seatalk.io/docs/new_message_received_from_thread) · [单线程接口](https://open.seatalk.io/docs/Get-Thread-by-Thread-ID)

### 本机常驻

项目服务支持 `project-seatalk --websocket --app-id '<App ID>'`。同一入口用 `--configure-app` 可通过一次性本机设置页验证 App Secret，并存入 macOS 钥匙串。此模式依赖 `websocket-client`，钥匙串助手用系统 Swift 编译。

```sh
python3 -m venv .local/seatalk-live-venv
mkdir -p .local/bin
.local/seatalk-live-venv/bin/python -m pip install 'websocket-client==1.9.0'
.local/seatalk-live-venv/bin/python -m pip install 'pypdf==6.21.4'
/usr/bin/swiftc -O mtgbuddy/seatalk_keychain.swift -o .local/bin/mtgbuddy-seatalk-keychain
```

连接 SeaTalk 后，在开放平台验证并保存 WebSocket 投递方式。已核准的单线程使用相同的 `--thread-sync` 和 `--thread-route`。本机 Aparecium 登录服务名为 `com.mtgbuddy.aparecium`，配置在用户的 `~/Library/LaunchAgents`，运行日志在试点本机目录。服务随用户登录启动、进程退出后重连。Mac 休眠、关机或断网时实时接收暂停。 [SeaTalk WebSocket 回调](https://open.seatalk.io/docs/WebSocket-Event-Callback)

常驻入口通过 `--pdf-uploads` 接收本人私聊的 PDF。使用 SeaTalk 原生文件按钮发送附件，再指定项目。在同一项目上传同名文件会建立新版本，可用「项目名：查看历史原文 关键词」查到旧版页码和原话。只需限定测试文件时，可以给 `--pdf-uploads` 指定文件名。

### 团队代听

启用 `--team-recall` 后，原绑定账号和私聊白名单成员共用同一份 Recall 东京区预付额度。成员在 Aparecium 私聊直接发 Zoom 链接，按提示选项目或新建项目。也可发「已有项目名：Zoom 链接」。主持人按 Zoom 提示放行和允许录制。发「会议状态」看进度，发「停止代听」提前退出。确认退会后，若已有获准录制的有效转录，自动发回截至退出时的片段纪要。项目保留原文，片段中的决策和待办仅作建议。未开始录制或没有可用发言时说明原因。详见[提前退会设计](docs/early-leave-thinking.md)。

SeaTalk WebSocket 将私聊投递到本机。服务核验发件人、项目、链接和余额，再调用 [Recall 派会 API](https://docs.recall.ai/reference/bot_create)。Recall 提供静音参会和流式转录。主持人结束会议后，本机通过已登录的 Codex CLI 显式指定 `gpt-6.2-sol`，分别生成纪要、复核并提取项目进展。结果回到发起人的私聊和该账号选定的项目。项目原话从本机证据记录中查询。

Zoom 参会名称取自经 SeaTalk 验证的发起人邮箱。例如 `alex.lee@example.com` 派出的 Bot 显示为 `alex.lee's Aparecium Bot`。每个私聊独立保留名称，已绑定员工重启后仍可沿用。没有可信邮箱时使用通用名称。项目名、消息正文和会议室所有者不会改变参会名称。

**首次设置**　在 [东京区账单页](https://ap-northeast-1.recall.ai/dashboard/billing/payment-method) 核对按量余额、未结算用量和自动充值状态。仅使用现有余额时应保持自动充值关闭。为本机常驻服务准备独立的东京区密钥。在已配置好 WebSocket 启动项的机器上，按已获批的余额设置一次本机额度。下面用 100 美分示例。

```sh
/usr/bin/swiftc -D RECALL mtgbuddy/seatalk_keychain.swift -o .local/bin/mtgbuddy-recall-keychain
./scripts/aparecium setup-recall --initial-cents 100
```

将密钥填入终端打印的一次性本机设置页。只读验证成功后，密钥保存在独立的 macOS 钥匙串条目中。若已建立账本，重试或更换密钥使用 `./scripts/aparecium setup-recall`，省略初始额度。在 LaunchAgent 的 `ProgramArguments` 追加 `--team-recall` 后执行 `./scripts/aparecium restart`。服务启动前检查凭据和本机账本。日常重启、轮换密钥、后续充值均不会自动增加团队额度。单场授权、模拟会议和团队模式互斥。

**等候室与重试**　团队代听进入 Zoom 等候室时会私聊发起人，等满 3 分钟还未被放行时再提醒一次。最多等待 10 分钟。只有确认等候室超时退出才提示重试。确认主持人可以放行后，原发起人可在超时后 10 分钟内私聊「重试入会」或 `retry join`。沿用最近一场的会议链接和原项目，重新检查额度，不自动派会。若上一场用量尚未确认，请稍后重试。过期请重发邀请。详见[设计与验收](docs/waiting-room-thinking.md)。

**余额与并发**　每人同时处理一场会议。同一数字会议号在用量结算前只派一个 Bot。发起时跨成员原子预留费用，按可用额度动态缩短录制时长，单场最多 4 小时，另按 720 秒 Bot 运行预留候场、入会和收尾费用（含等候室 600 秒），按实际用量结算。可用额不足以覆盖这部分及至少 1 分钟录制时暂停新派会。明确拒绝会释放预留，余额不足的 402 响应会暂停全部新派会。请求结果不明或缺少用量时保留预留，先核对服务商记录再处理。服务重启后继续跟踪已派出的 Bot。

本机账本 `team-credit.sqlite3` 用 [按秒计费规则](https://docs.recall.ai/docs/calculating-usage) 和 [公开单价](https://www.recall.ai/pricing) 对 Bot 运行及转录分别按每小时 US$0.50 和 US$0.15 估算。它无法覆盖其他应用支出、额外处理时间或结算差异。Recall [允许余额降至零后在途录制继续](https://docs.recall.ai/docs/billing-faq)，实际余额以平台为准。服务没有自动购买额度的逻辑。

### 单场联调

需要独立限额测试时，在 LaunchAgent 参数中配置 `--recall-profile`，指向本人专用的 `0600` JSON。文件包含 `approval_id`、`zoom_url`、带时区的 `dispatch_before` 和 `api_key`，测试确需限制录制时间时才填 `recording_limit_seconds`。每个 `approval_id` 仅可登记一次派会，服务在发起 Recall 调用前复查有效期。保留同一工作区凭据到转录与费用估算登记完毕。

短会联调时，以 Aparecium 私聊的「已开始录制」作为发言信号。达到配置的录制上限后，Bot 自动退出并在原私聊提示结果。完整纪要与项目自动归档要求主持人正常结束会议和同一次录制的有效转录。 [Recall 自动离会参数](https://docs.recall.ai/docs/automatic-leaving-behavior)

### 启动、关闭和重启

在本项目目录运行以下命令。

```sh
./scripts/aparecium status
./scripts/aparecium start
./scripts/aparecium stop
./scripts/aparecium restart
```

`start` 和 `restart` 会检查本机目录、运行时、钥匙串、已验证的私聊及核准的线程配置，等 WebSocket 接通后返回。`stop` 停止服务并关闭登录自启动。`start` 会恢复。App Secret 轮换后仍通过一次性本机设置页更新钥匙串。

私聊发「项目名：线程纪要」，可整理该项目已同步的线程文字。正文按需展示已确认的结论、待确认的分歧、下一步、风险、建议和资料。每条标明北京时间，底部保留可用的原线程入口和按关键词查原话的方式。

### 开放给指定员工

在 SeaTalk 后台的 **Service Scope → Whitelist Employee** 添加员工。**Data Scope** 决定应用能读取谁的员工资料，可以和使用范围分别设置。

LaunchAgent 的 `--private-users` 指向本机名单的绝对路径，例如 `.local/aparecium-private-users.json` 对应的绝对路径。名单是权限为 `0600` 的 JSON 文件，内容可填写公司邮箱或 SeaTalk `employee_code`。例如 `["name@example.com"]` 额外允许一位员工，`[]` 只服务原绑定账号。保存后运行 `./scripts/aparecium restart`。应用按 SeaTalk 私聊事件验证邮箱，首次匹配后绑定该员工编号。 [SeaTalk 私聊事件](https://open.seatalk.io/docs/event_message_received_from_bot_subscriber)

成员在同一个 Bot 的各自私聊中使用 `/help`、项目、备注、PDF 和纪要功能。每个账号保留独立的项目、材料、查询和回传记录。原绑定账号继续使用原有数据和已配置的数据来源。移除员工并重启后，该账号的队列暂停处理。

可直接复制「新建项目 Atlas」创建项目。连续发来多条材料时，按提示逐条选择项目，发「取消这条」可跳过当前消息。

代听支持带数字会议号的 Zoom 邀请和 `https://example.zoom.us/my/个人名称` 形式的个人会议室链接。Aparecium 只读取 Zoom 返回的第一跳地址，核对会议号后派会。若会议设有密码，请发含 `pwd` 的完整邀请，因为个人链接可能不附带密码。 [Zoom 个人会议室](https://support.zoom.com/hc/en/article?id=zm_kb&sysparm_article=KB0068443) · [Recall 参会密码说明](https://docs.recall.ai/docs/zoom-faq)

团队模式沿用私聊名单，无需逐场登记。若使用单场测试模式，可在 `--recall-profile` 中增加 `employee_code` 指定发起人。省略时默认归原绑定账号。等会议结束并登记用量后再切换模式或移除正在代听的员工。

### 群聊绑定（暂停）

只有在 SeaTalk 批准 **Get Chat History** 后，才为指定群配置 `--group-profile`。配置文件包含 `group_id`、`name` 和可选群分享链接 `url`。私聊发送「项目名：绑定群聊」可绑定获准的群，从绑定时起增量读取文字消息。「群聊状态」显示同步状态。「查看原文」可按关键词核对。线程与群同时收录同一条消息时，查询合并引用。 [SeaTalk 群聊历史接口](https://open.seatalk.io/docs/get-chat-history)

## 实会接入关卡

### SeaTalk 私聊收发验证

真实验证入口使用由 SeaTalk 应用提供的 `SEATALK_APP_ID`、`SEATALK_APP_SECRET`、`SEATALK_SIGNING_SECRET` 和你的 `SEATALK_EMPLOYEE_CODE`。在本机进程环境注入这些值，并通过获准的固定 HTTPS 入口将 `/webhooks/seatalk` 转发到本机端口 `8766`。应用订阅 Bot 私聊消息事件。 [SeaTalk 官方回调适配器](https://github.com/seatalk-io/cs-bot/tree/main/cs_bot/adapters/sop_bot) · [SeaTalk 官方 API 客户端](https://github.com/seatalk-io/cs-bot/blob/main/cs_bot/libs/seatalk_openapi/client.py)

```sh
python3 -m mtgbuddy seatalk
```

首次联调也可以运行 `python3 -m mtgbuddy seatalk --configure-app <App ID>`。终端给出仅本机访问的一次性设置页，凭据保留在进程内存。服务打印首次私聊绑定用的测试命令，验签成功后将发件人绑定到该应用。

在已绑定账号的 Bot 私聊发送 `/mtgbuddy ping test-01`。预期收到私聊连接正常的回执。应用先确认回调挑战，再验证私聊签名和发件人。重复事件复用本地受理结果，发送结果不明确时留存状态供核对。真实验证回执和处理记录写入 `.local/seatalk-live/workflow.sqlite3`。

### 单场真实会议联调

经授权后，用已经绑定的 Aparecium App ID 启动单场服务。

```sh
python3 -m mtgbuddy trial --state-dir .local/trial-01 --recording-limit-seconds 180 --configure-app '<App ID>'
```

一次性本机设置页接收 SeaTalk 凭据、Recall 东京区 API Key 和获准的测试 Zoom 参会链接。服务复用 `.local/seatalk-live` 的本人绑定。将获准的 HTTPS 回调转发到 `127.0.0.1:8766/webhooks/seatalk`。测试会议开始后，从本人私聊发送获准的 Zoom 链接或 `/会议 开始联调`。主持人放行 Bot，按 Zoom 的权限提示操作，在发言完成后选择「结束所有人的会议」。每个试跑目录仅派会一次，可发「会议状态」核对进度。

单场联调按 Bot ID 轮询 Recall。以上命令把本场试跑的录制上限设为 3 分钟，原版方式的试跑默认上限为 60 秒。Recall 转录保留 24 小时。用获准的非敏感发言素材，在主持人结束会议后读取该录制的最终转录，经公司 Codex `gpt-6.2-sol` 生成和复核，将纪要发回原私聊。处理状态、派会和投递回执、模型用量及费用估算保存在该次试跑目录。结果不明时用同一目录核对，避免重复派会或投递。

正式录制调用默认省略 `in_call_recording_timeout`，录制正常持续到会议结束，也支持私聊「停止代听」。单场测试入口始终注入显式录制上限。正式长会入口需独立实会验收。 [Recall 自动离会参数](https://docs.recall.ai/reference/bot_create.md)

### 入会后录制

派会时启用 Recall 流式转录，关闭混合视频保存，并使用 Recall 默认的录制触发条件。会议由 Zoom 控制候场与录制权限。 [Recall 派会参数](https://docs.recall.ai/reference/bot_create.md) · [Recall 录制控制](https://docs.recall.ai/docs/recording-control)

当纪要标记待复核，或最终转录已保存但模型生成失败，原私聊可发送「重试纪要」。服务使用已保存的转录，仅返回一次整理结果。重试不会再次派会，历史版本和投递回执保留在本机。

### 逐场请求录制诊断

```sh
python3 -m mtgbuddy trial --state-dir .local/trial-host-approval-01 \
  --request-recording-permission --recording-limit-seconds 60 --configure-app '<App ID>'
```

该选项以 `recording_config: null` 派会。Bot 确认已入会后发送一次申请，收到批准事件才启动录制。候场最多 60 秒，入会后默认等待 45 秒，录制最多 60 秒。请求或启动应答不明时读取同一个 Bot 的状态，避免重复申请或重新开始录制。通过本机模拟验证批准、拒绝、超时和重启恢复。 [Recall 录制申请](https://docs.recall.ai/reference/bot_request_recording_permission_create) · [Recall 录制控制](https://docs.recall.ai/docs/recording-control)

### Zoom OAuth 预授权

使用获准的用户级 Zoom OAuth App，授予主持人本地录制令牌权限 `meeting:read:local_recording_token`。通过本机密钥管理提供 `ZOOM_OAUTH_CLIENT_ID` 和 `ZOOM_OAUTH_CLIENT_SECRET`。用应用已登记的回调地址启动一次授权，回调转发给本机端口 `8767`。授权后凭据保存在权限为 `0600` 的本机文件 `.local/zoom-oauth/credentials.json`，访问令牌自动续期。

```sh
python3 -m mtgbuddy zoom-authorize --redirect-uri '<Zoom 已登记回调 URL>'
```

使用批准的 HTTPS 入口，将 `/webhooks/recall/zoom-recording/` 前缀转发到本机试跑服务。通过进程环境提供 `RECALL_RECORDING_CALLBACK_ORIGIN` 和 `RECALL_WORKSPACE_VERIFICATION_SECRET`。

```sh
python3 -m mtgbuddy trial --state-dir .local/trial-auto-01 --recording-limit-seconds 180 \
  --automatic-recording --configure-app '<App ID>'
```

在本人私聊派发后，服务先核对主持人的 Zoom 录制授权。授权通过时才创建 Recall Bot。Recall 获取录制令牌的请求须验签并属于该场活动任务。会议的密码、候场、入会身份和录制告知仍由 Zoom 执行。自动录制已通过本机模拟验收，真实验收需公司 OAuth App、主持人授权和获准回调。 [Zoom 录制令牌](https://developers.zoom.us/docs/api/meetings/) · [Recall 签名回调](https://docs.recall.ai/docs/authenticating-requests-from-recallai)

### 私聊开场与指南

发送「你可以做什么」查看当前账号已启用的能力与示例。发「帮我代听」查看操作提示。想保存疑问句或链接时，发「项目名：备注：原话」。明确标为备注的 Zoom 邀请只作为文字保存，交给模型前会隐藏参会链接。查原文时，关键词中的操作指令只用于检索。

**可选的私聊任务模式**　仅维护者在没有进行中会议、待选邀请和排队任务时，为 `project-seatalk` 添加 `--private-tasks`。移除参数可恢复原交互。本节替代下面旧模式的派会和管理用法，支持与 `--private-intent` 一起启用。先在独立试用账号验证 [SeaTalk 私聊根消息和线程回复](https://open.seatalk.io/docs/messaging_send-message-to-bot-user_)。

- 问「我有哪些项目？」或发 `/我的项目` 查看自己的完整列表。可直接问「Atlas：最新进展？」或「Atlas：有哪些待办？」。查看列表不会选择正在等待归属的材料或会议。
- 「Atlas：最新进展？」优先显示冲突、已确认的变化、未完成行动和风险。最新会议中尚未核实的讨论单列，不算已定事项。「Atlas：最新进展和待办？」最多列出五项待办。用「Atlas：有哪些待办？」看完整待办，用「Atlas：查看原文 关键词」按原文语言查证。进展使用已归档的项目说法，已同步的线程文字可另查线程纪要。
- 线程纪要每条先标作者和时间。依次采用原消息的用户名、显示名、邮箱前缀，回调仅有员工标识时可匹配本应用已核验的在用账号。旧消息没有可靠身份时仅标时间并说明原因。收到同一绑定、同一消息、时间、版本和正文均相符的已认证事件时可补缺失作者。不会额外读取聊天历史、使用 Zoom 别名或根据被提及者推测。
- 主窗口每个新业务任务一张标题卡。项目管理、备注、PDF、原文与进展查询、团队快捷查询、线程绑定和摘要、Zoom 都使用任务线程。点进卡片查看后续指引和结果。继续同一任务请在线程回复，发起新任务回主窗口。欢迎语和主窗口的 `/help` 直接展示。平台未返回有效根消息时，普通结果可退回私聊，派会确认不会放行。
- 私聊发送 `/改名 Luna`，查看用 `/参会名`，重置用 `/恢复默认名`。仅改变本人今后派出的 Zoom 参会名，保留 Bot 标识。SeaTalk 应用名称不变。
- `/新建项目 Atlas` 后发送 Zoom 邀请，也可直接发链接选项目。打开「会议代听」任务线程，核对项目、会议尾号、参会名与费用提示，在 2 分钟内发 `/确认代听` 或 `/取消`。每条线程只处理一场邀请。未收到根消息标识时不会派会。等候室超时后在原线程发 `/重试入会` 即明确确认重试。
- 原会议任务线程发 `/停止代听` 提前退出，有可用转录时自动回传片段纪要。待复核时可发 `/重试纪要` 重新整理。
- 同一条线程内可发 `/会议状态`、`/停止代听`、`/查看纪要`。私聊主窗口的会议命令默认针对最近一场。选项目时发编号、全名或 `/取消这条`。备注、PDF 和自然语言问题仍可直接发送。群内提及沿用原验证流程，私聊发 `/Atlas：绑定 线程链接`、`/线程状态` 或 `/确认绑定 2`，以 `/help` 为准。
- 仅将已验证的私聊根消息作为回复目标。模型无权派会。私聊任务和项目资料来源线程分别保存。详见[任务模式设计](docs/private-tasks-thinking.md)。

**邀请和咨询**　需要派会时，可直接发「完整项目名：单条 Zoom 链接」。只发链接时请按提示回复编号、项目全名或明确新建项目，连续录入也需要选。关键词只筛选候选项目，核对后回复编号才会派会。插入咨询会保留原邀请并使旧快捷选择失效，按新提示选择即可。重复发送同一条邀请会刷新选项，也能恢复旧版缺少确认记录的邀请。另一场邀请不会覆盖原邀请，换会请先发「取消这条」。

**补全邀请**　共享额度模式支持「会议号：数字」和「代听会议」加单条 Zoom 链接，也可把链接和会议号分行发在同一条消息里。会议号为 9 至 11 位，可以用空格或短横线分组。个人会议室遇到暂时性连接故障会有限重试。仍无法解析时可补发会议号，确认卡会显示实际目标。链接自带密码时请发含密码的完整数字链接，不会把密码移到另一条链接上。链接与号码冲突时停止处理。

**确认范围**　带说明的邀请不会直接派会。看到项目列表后核对会议号，再按提示选择。项目不存在时按提示明确新建。会议描述只用于区分本次请求，不创建周期任务。已有项目的混合文字请求如收到完整确认语，请在两分钟内原样回复，单独的 `yes` 或 `1` 不能替代确认语。模型超时不会触发派会。

**可选的模型识别**　维护者在 `project-seatalk` 启动参数中加入 `--private-intent` 后，已授权私聊会用公司 Codex 辨别普通消息的意图与语言。启用前请告知使用者，原先仅在本地判断的部分私聊文字会传给公司模型。系统替换链接和匹配到的项目名，拦截常见凭据格式。请勿在对话中填写密钥。关闭开关后保留邀请保护，恢复原本地指引。

开启后，单独问「你可以帮我做什么」或 `What can u do for me?` 会直接收到当前账号可用的能力介绍，无需等待模型。`/help` 沿用最近识别的中英文，英文概览只显示功能，完整指南保留可复制的实际命令。

试用 `Atlas: what are the open action items?` 或「Atlas 的 ETA 变了吗？」。模型识别普通文字最多等待 8 秒，含 Zoom 邀请的混合消息保留 3 秒限制。等待超时只回用法，不执行操作。原始项目内容和引文保留原文。法语、西语和印尼语仅含简短能力介绍。会议纪要、线程结果和其他业务状态尚未全面本地化。

离线运行 `python3 -B -m unittest discover -s tests -p 'test_private*.py' -v`。其中 [34 个合成用例](tests/private_intent_cases.json) 使用模拟分类器核查回复、项目队列和派会回执。详见[设计与验收](docs/private-intent-thinking.md)。

平台启用 `user_enter_chatroom_with_bot` 后，本人首次进入私聊会收到一次欢迎语。常驻服务与单场联调共用本机欢迎记录，重进私聊或重启服务不会重复发送。 [SeaTalk 私聊进入事件](https://open.seatalk.io/docs/user_enter_chatroom_with_bot)

在 Aparecium 私聊发送 `/help` 查看分组指南。先创建或选择项目，再按代听、材料、查询、线程等任务找到示例。用实际项目名替换 Atlas。常驻指南按派会模式说明团队共享额度或单场登记流程。查看和重试已有纪要可在单场 Recall 配置清理后继续使用。PDF、外部链接、线程、群聊和团队 Skill 的说明随对应能力启用。

纪要复核按影响处理。省略不影响理解的细节不会提示。局部不确定会在对应条目旁标「待确认」，相关发言不直接成为已确认决定或待办。事实错误、遗漏关键条件、证据冲突和校验失败会触发一次自动修订。仍未解决时保留「待复核」和「重试纪要」，隐藏查实有误或矛盾的陈述。

新生成的私聊纪要优先展示关键结论、待确认事项和下一步。摘要正文目标为四到五项，最多六项，正文以 240 字为目标，必要时保留关键条件，项目名、负责人和时间等字段另计。查最近一场发「查看纪要」，查细节发「项目名：查看原文 关键词」。历史长纪要仍可用 `/会议 纪要 第2页` 翻页。超长进展答复优先展示近期分歧和决定，按完整事项收起其他内容。详见[简版设计](docs/meeting-brief-thinking.md)。

引文只允许在同一段转录中唯一匹配时还原汉字之间的空格。缺乏原文支持的负责人、时间、依赖和相关方逐项清除。无法核对的条目交给模型修订，不影响其他条目保留。内部会议编号、证据段号及复核记录均保留在本机。
