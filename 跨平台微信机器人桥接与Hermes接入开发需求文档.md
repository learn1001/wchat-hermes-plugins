# 跨平台微信桥接与 Hermes / MCP 接入开发需求（讨论稿）

## 项目目标

以统一的 **Bridge Core** 为核心底座，构建跨平台个人微信读写桥接层；**一期优先通过独立 Hermes Platform Plugin 接入 Hermes**，补齐微信官方 iLink 无法覆盖的普通个人微信群消息接收、历史查询与安全发送能力。待 Bridge Core 接口与安全护栏稳定后，再依次扩展 Windows 适配、**WeChat MCP Server**（支持 Claude Code、Codex、OpenClaw 等兼容 MCP 的 Agent 接入）以及 Linux 容器化独立部署。

不重新开发 Agent 框架、机器人管理或 Hermes 已有的消息平台。微信官方 iLink 插件（`weixin`）继续保留并与本方案独立共存。

## 技术架构与职责边界

### 整体架构

```mermaid
flowchart TD
    H["Hermes Agent"] <--> P["一期：独立 Hermes Platform Plugin（含内置查询工具）"]
    P <--> G["群消息意图门控（@直通 / typesafe API）"]
    A["三期：Claude Code / Codex / OpenClaw 等"] <--> M["三期：WeChat MCP Server（stdio / Streamable HTTP）"]
    G <--> C["统一 Bridge Core（消息模型 / 安全护栏 / 发送状态机）"]
    M <--> C
    C <--> E["三期：Webhook / WebSocket 事件推送"]
    E --> A
    C <--> MAC["Phase 0-1：macOS 读写适配"]
    C <--> WIN["Phase 2：Windows 读写适配"]
    C <--> LINUX["Phase 4：Linux 读写适配"]
```

- **单通路默认原则（防重复响应）**：Hermes 默认仅通过 **Platform Plugin**（含插件内注册的查询工具）接入微信桥接；一期不开发也不挂载 MCP。三期开放 MCP 后，若 Hermes 同时挂载 MCP，需禁用 MCP 写工具或按场景严格二选一，避免“平台回复一次 + 工具调用再发一次”。
- **群消息意图门控（前置过滤）**：群消息在送入 Hermes 触发回答前，先经过意图门控；门控仅决定是否触发智能体回答，**不拦截群消息的上下文缓存与审计日志留存**：
  - **群聊 `@` 智能体**：必定回答（短路直通，不受 `typesafe` API 延迟或故障阻塞）。
  - **群聊未 `@` 智能体**：极度克制，调用 `typesafe` API 结合当前消息与近期群聊上下文做结构化意图判定；仅当明确判定需要智能体回答（达到高置信度阈值）时才转发给 Hermes。
  - **异常降级（Fail-Closed）**：`typesafe` API 超时、报错或响应异常时，未 `@` 消息一律静默不触发回答，避免误打扰群聊。
  - **私聊消息**：不走群意图门控，按原有白名单策略直接路由。
- **平台适配层**：按操作系统（`macOS → Windows → Linux`）屏蔽底层读写差异，向 Bridge Core 提供统一的会话读取、实时事件流与出站发送原语。
- **Bridge Core**：统一会话与消息模型、去重、物理安全护栏、串行发送队列与发送确认状态机，是跨平台与多上层协议复用的核心。
- **Hermes Platform Plugin**：在 `~/.hermes/plugins/` 中独立注册新平台（如 `weixin_bridge`），无需修改 Hermes 核心源码，自动复用 Hermes 会话隔离、记忆、`require_mention`、长消息分块与 Cron 投递，并通过 `ctx.register_tool` 暴露微信查询工具。
- **MCP Server & 事件接口（三期）**：在 Bridge Core 之上薄封装标准 MCP 工具（支持本地 `stdio` 与远程 `Streamable HTTP`）及 Webhook/WebSocket 主动事件推送，供外部 Agent 使用。

### 职责切分（Bridge Core vs Hermes / 上层 Agent）

避免在桥接层与 Hermes 之间重复实现会话、授权和触发逻辑，二者职责严格分层：

| 层级 | 负责能力 | 明确不负责 |
|---|---|---|
| **Bridge Core（底层物理护栏）** | 统一消息/会话结构；**会话白名单**（未加白绝不读写/发送）；**显式 `session_id ↔ 检索目标` 映射与发送前窗口标题校验**（防串群）；全局串行发送队列；基于读端回流的**发送确认状态机**（`pending → confirmed / unknown / failed`，结果不确定不重发）；防自发消息回环；紧急暂停开关（Kill Switch）；发送与操作审计日志 | 多轮记忆、LLM 上下文拼接、Agent 路由、群内 `@` 意图理解与业务交互策略 |
| **Hermes / 上层 Agent（含 Plugin 入站门控）** | 会话与记忆隔离；群消息前置意图判定（`@` 必答直通 + 未 `@` 调 `typesafe` API 极度克制门控 + 近期群上下文窗口维护 + fail-closed 降级与判定日志）；用户/群权限配置；输出确认或人工审批交互；长消息分块与 Cron 投递；通过插件工具按需查询群历史与成员 | 底层数据库解密、UI 窗口焦点调度、发送重试防重、桌面防串群物理校验 |

### `typesafe`（TypeSafe AI System One）意图门控接入设计

采用 **TypeSafe AI System One** 结构化判决接口（而非通用生成式大模型）作为未 `@` 群消息的前置路由门控：

- **接口与鉴权**：
  - **Endpoint**：`POST https://api.typesafe.ai/v1/systemone`
  - **Auth**：`Authorization: Bearer $TYPESAFE_API_KEY`（运行时从本地 `wchat/.env` 读取，严禁硬编码或写入文档/代码仓库）
  - **Model**：`jev-latest`（或 SDK 默认值）
  - **SDK / 调用方式**：Hermes Platform Plugin（Python）可直接集成官方 `typesafe-sdk`（[typesafe-sdk-python](https://github.com/typesafe-ai/typesafe-sdk-python)）或直接发起 HTTP REST 请求；Node.js / TS 侧可选 `@typesafe-ai/sdk`（[typesafe-sdk-js](https://github.com/typesafe-ai/typesafe-sdk-js)）。
- **输入（`state`）与判决算子（`questions`）**：
  - **`state`**：传入机器人身份（昵称、群昵称与别名列表）、当前群名称、近期 N 条群聊上下文（建议默认 5–10 条）以及当前待判定消息与发送者。
  - **`questions`**：单次请求组合 `choice` 与 `noul` 两种结构化原语：
    - `intent_action`（`choice`）：区分 `reply_required`（明确在问机器人或明确请求机器人处理）、`human_to_human`（群成员之间对话）、`chitchat_or_ambiguous`（普通闲聊或指向不明）、`ignore`（无关通知/表情/无意义刷屏）。
    - `should_reply`（`noul`）：输出 `0.0`–`1.0` 的校准概率，衡量“当前消息是否明确需要机器人介入回答”。
- **克制放行与降级规则**：
  - **群聊 `@` 智能体**：短路直通，必定回答，不经过 `typesafe` API。
  - **群聊未 `@` 智能体**：仅当 `intent_action.choice == "reply_required"` 且 `should_reply.noul >= 阈值`（建议默认 `0.85`，按群可配）且分类置信度达标时才转发给 Hermes；其余一律静默不触发。
  - **超时与异常处理（Fail-Closed）**：设置短超时（如 2–3 秒），超时、网络错误或响应异常时一律判定为不触发，并记录判定原因与耗时到审计日志。

## 分阶段开发路线与验收标准

### Phase 0：macOS 基线验证

- 构建并实测 [weflow-api-cli-public](https://github.com/GHSaiMo/weflow-api-cli-public) 与 [WeChatBridge-public](https://github.com/GHSaiMo/WeChatBridge-public)。
- 核实关键前提与缺失项：微信 v4 `DECRYPT_KEY` 获取方式、无内置 `dylib` 时纯 JS 解密 + 轮询模式的延迟与 CPU/I/O 开销、源码许可证边界、辅助功能/录屏权限要求，以及发送前通过 AX 核对当前聊天窗口标题的可行性。
- **验收标准（Exit Criteria）**：在测试环境跑通“读会话/历史 + 实时推送 + 文本发送 + 自发消息回流识别”最小闭环，输出实测延迟、能力边界与限制核实清单。

### Phase 1：Bridge Core MVP + Hermes Platform Plugin（暂不做 MCP）

- 实现最小可用的 **Bridge Core**（含白名单、显式会话映射、串行发送队列、发送确认状态机、Kill Switch 与审计日志）及 macOS 适配器。
- 开发独立的 **Hermes Platform Plugin**，实现群消息入站前置意图门控（`@` 直通 + 未 `@` 调 `typesafe` API 克制判定），并通过插件内 `ctx.register_tool` 补齐群历史、联系人、群成员等只读查询能力；保留并隔离官方 `weixin` 插件。
- **验收标准（Exit Criteria）**：合成数据及状态机单测通过；在测试群连续收发 20 条消息零串群、零自发回环；测试群中 `@` 智能体的消息必触发回复，未 `@` 普通闲聊零误触发，意图明确指向智能体的未 `@` 消息可正确触发；模拟 `typesafe` API 超时/报错时未 `@` 消息静默不回复、`@` 消息仍正常回复；人为制造发送超时/断流时状态机进入 `unknown` 且不自动重发；官方 `weixin` iLink 插件功能与配置不受影响。

### Phase 2：Windows 本地客户端适配

- 实现 Windows 读写适配器并接入同一套 **Bridge Core**，验证锁屏、息屏、客户端重启、断线重连及微信版本差异对读写的影响。
- **验收标准（Exit Criteria）**：不修改 Hermes Platform Plugin 业务代码，在 Windows 环境跑通与 Phase 1 同等的读写闭环、防串群与防重发验收项。

### Phase 3：WeChat MCP Server 与外部事件开放

- 基于稳定的 Bridge Core 薄封装 **WeChat MCP Server**（支持 `stdio` 与 `Streamable HTTP`）及 Webhook/WebSocket 事件订阅、断线补推。
- 明确 `send_text` 与 `send_file` 显式拆分、调用鉴权、目录白名单及与 Hermes 插件共存时的防重规则。
- **验收标准（Exit Criteria）**：至少完成 Hermes（或 Claude Code / Codex / OpenClaw）通过 MCP + 事件接口接入并完整跑通收发与查询测试。

### Phase 4：Linux 容器化独立部署

- 探索基于 Docker + 虚拟桌面（无物理显示器）的官方微信客户端容器化运行、数据持久化、远程扫码/登录与异常人工接管，接入 Bridge Core 适配器接口。
- **验收标准（Exit Criteria）**：Linux 服务脱离 Mac/Windows 桌面独立稳定运行，支持远程重登恢复并兼容统一 Bridge Core 接口。

## 平台实现思路

### macOS：先搭建原作者方案（Phase 0-1）

| 参考项目 | 职责 |
|---|---|
| [weflow-api-cli-public](https://github.com/GHSaiMo/weflow-api-cli-public) | 查询会话、联系人、历史消息及实时事件推送（HTTP 5031、WebSocket 5032） |
| [WeChatBridge-public](https://github.com/GHSaiMo/WeChatBridge-public) | 消息发送、文件、语音及发送确认框架（HTTP 5033） |

优先验证两个原项目的构建、运行及读写闭环，再抽象统一接口接入 Bridge Core，暂不重写底层。已识别的前置风险与边界需在实际验证中逐项确认：

- **运行环境与防抢焦点**：发送链路依赖 macOS UI 自动化与辅助功能权限，需桌面保持登录/亮屏且避免人工抢焦点；锁屏状态下的发送行为需实测限制。
- **防串群硬约束**：读端使用稳定 ID（`wxid_xxx` / `xxx@chatroom`），而 `WeChatBridge` 基于搜索框名称粘贴并回车切群；重名、改名或搜索排序变动极易导致发错群，必须在 Bridge Core 强制建立 `session_id ↔ 唯一检索目标` 显式白名单映射并做发送前窗口标题校验。
- **缺失资源与许可边界**：`weflow-api-cli-public` 公开版不包含第三方 `dylib` 动态库（高性能模式需自备合规资源），且仓库无独立 `LICENSE` 文件，需核实原项目及数据读取许可。

### Windows：本地客户端适配（Phase 2）

| 参考项目 | 参考方向 |
|---|---|
| [WeBridge](https://github.com/benbaobaoshigemi/WeBridge) | WeFlow 读取、独立发送、MCP 封装 |
| [WeFlow](https://github.com/hicccc77/WeFlow) | 聊天数据接口 |
| [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica) | 桌面兼容性及发送确认 |
| [chatlog](https://pkg.go.dev/github.com/wuyuejin/chatlog) | 查询及事件接口 |

Windows 客户端和读写适配器在 Windows 原生环境运行，待 Bridge Core 与 MCP 就绪后可通过远程方式接入。需重点验证锁屏/RDP 断开、断线重连、客户端版本变化以及与 macOS 一致的防串群校验机制。

### Linux：容器化独立部署（Phase 4）

| 参考项目 | 参考方向 |
|---|---|
| [linuxserver/docker-weixin](https://github.com/linuxserver/docker-weixin) | 官方客户端容器化及远程管理 |
| [wechat-selkies](https://github.com/nickrunning/wechat-selkies) | 虚拟桌面、数据持久化、人工接管 |
| [wx-cli-again](https://github.com/jackwener/wx-cli-again) | 消息数据查询接口 |
| [wechat-bridge-linux](https://github.com/djasdh/wechat-bridge-linux) | Linux 读写桥接架构 |
| [weixin-group-ai-bot](https://github.com/CharRic/weixin-group-ai-bot) | 群事件、上下文及回复确认 |

探索 Docker 独立部署、无需物理显示器、远程登录与异常接管恢复，使生产运行和读写能力不依赖 Mac 或 Windows 桌面长期在线。

以上项目均为待验证技术参考，不代表已经支持全部微信功能或可直接用于生产。

## 能力规划（分优先级）

| 优先级 | 能力域 | 具体需求与边界约束 |
|---|---|---|
| **P0（首期 MVP）** | 账号与状态 | 在线状态、当前登录账号与平台能力查询 |
| **P0（首期 MVP）** | 会话与历史读取 | 白名单会话列表、联系人查询、历史消息分页读取 |
| **P0（首期 MVP）** | 实时推送与识别 | 实时新消息监听、消息去重、基础字段识别（来源、发送者、群 ID） |
| **P0（首期 MVP）** | 群消息意图门控 | 群消息入站 Hermes 前做触发门控：`@` 智能体必答直通；未 `@` 时调用 `typesafe` API 结合近期群上下文极度克制判定；支持 fail-closed 降级与判定原因审计日志 |
| **P0（首期 MVP）** | 安全文本发送 | 群/私聊纯文本发送、**显式会话映射与窗口标题防串群校验**、全局串行发送队列 |
| **P0（首期 MVP）** | 发送状态机与护栏 | 基于读端回流的发送确认（结果不确定不重发）、会话白名单、防自发回环、紧急暂停（Kill Switch）与审计日志 |
| **P1（增强迭代）** | 高级查询 | 关键词消息搜索、独立群成员与群昵称查询 |
| **P1（增强迭代）** | 常规多媒体 | 图片、普通文件的读取与发送；**必须显式拆分文本发送与文件发送接口，禁止路径隐式嗅探**，并限制允许发送的目录白名单 |
| **P1（增强迭代）** | 富文本解析与补偿 | 撤回/引用消息结构化识别（读端）、断线增量补偿与事件重放 |
| **P2（远期 / 受限项）** | 高成本或受限能力 | 语音条发送（依赖虚拟声卡/TTS）；原图窗口自动恢复导出；**原生引用回复与真 `@某人` 群内高亮通知（桌面剪贴板/UI 自动化受限，按各端实际能力 best-effort）**；多账号与多 Agent 协同；MCP 远程鉴权与多租户隔离 |

接口名称、参数细节暂不锁定。真实微信读写需确认平台许可和数据授权；开发与回归测试默认优先使用合成数据及预览/Dry-Run 模式，严防消息误发与会话串扰。

## 待讨论事项

- **`typesafe` 门控调优参数与 `@` 匹配规则**：接口地址（`https://api.typesafe.ai/v1/systemone`）与鉴权方式（`Bearer $TYPESAFE_API_KEY`，密钥已存本地 `wchat/.env`）已明确；待通过实测拍板默认上下文窗口条数（建议 5–10 条）、`should_reply` / `confidence` 放行阈值（建议 `0.85` 起步）、未 `@` 触发的防刷屏冷却时间，以及桌面端识别 `@` 提及的群昵称/别名匹配规则。
- **输出与审批策略**：默认自动发送、高风险群人工二次确认，还是按会话配置审批策略。
- **首期多媒体范围**：Phase 1 是否仅包含纯文本收发，图片与文件放到 P1，还是首期就需要支持收图/发文件。
- **多账号与多 Agent 协同**：是否需要支持同一台机器多账号或三期多个外部 Agent 共用同一账号时的路由与防重复响应机制。
- **Windows / Linux 底层选型**：Phase 2（Windows）与 Phase 4（Linux）具体采用哪套开源方案作为底座及容器运维管理方式。

## 官方资料

- [Hermes 微信接入](https://hermesagent.com/docs/user-guide/messaging/weixin)
- [Hermes 平台插件开发](https://hermesagent.com/docs/developer-guide/adding-platform-adapters)
- [Hermes MCP 接入](https://hermesagent.com/docs/user-guide/features/mcp)
- [Hermes Webhook](https://hermesagent.com/docs/user-guide/messaging/webhooks)
- [MCP 官方规范](https://modelcontextprotocol.io/specification)
- [TypeSafe AI Quickstart](https://docs.typesafe.ai/introduction/quickstart)
- [TypeSafe Python SDK (typesafe-sdk-python)](https://github.com/typesafe-ai/typesafe-sdk-python)
- [TypeSafe JS/TS SDK (typesafe-sdk-js)](https://github.com/typesafe-ai/typesafe-sdk-js)
