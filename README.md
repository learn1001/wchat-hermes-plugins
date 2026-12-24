# wchat-hermes-plugins

跨平台个人微信桥接服务与 **Hermes Agent** 独立平台插件（`weixin_bridge`），聚焦腾讯官方 iLink Bot API 暂未覆盖的**个人微信群聊与私聊消息收发**，并通过 **TypeSafe AI System One** 实现克制的群聊意图门控。

> 本插件设计为**与 Hermes 官方 `weixin`（iLink）插件独立并行共存**，无需修改 `hermes-agent` 核心代码。

---

## 核心特性

- **独立 Hermes 平台插件（`weixin-bridge`）**
  - 实现标准 `BasePlatformAdapter`，以 `weixin_bridge` 平台名称注册到 Hermes Gateway，不与官方 `weixin` 插件冲突；支持**文本、图片（本地文件/URL）与文档附件**原生发送。
  - 注册 3 个作用域限定在 `weixin_bridge` 的只读辅助工具：
    - `weixin_bridge_list_sessions`：列出会话白名单与可读写状态
    - `weixin_bridge_get_messages`：拉取最近消息历史
    - `weixin_bridge_get_group_members`：查询群成员元数据
- **TypeSafe AI System One 群聊意图门控**
  - `@` 机器人消息：识别文本提及（含 `\u2005` 微信 `@` 分隔符）或 `group_aliases` 别名，**快速放行必答**。
  - 非 `@` 消息：**极度克制**——携带最近 10 条群内对话环形缓冲上下文调用 `POST https://api.typesafe.ai/v1/systemone`（模型 `jev-latest`），需同时满足 `intent_threshold`（默认 `0.80`）与 `intent_confidence_min`（默认 `0.80`），并受非 `@` 15 秒冷却限制；API 超时或异常采用 **Fail-Closed 静默丢弃**。
- **本地 Bridge Core（FastAPI + SQLite WAL，默认 `127.0.0.1:18790`）**
  - **重启边界不重放**：通过 SQLite WAL 持久化消息游标、去重键与事件序列，消除上游在重启首条新消息时重放边界消息的问题。
  - **全局串行发消息队列 & 状态机**：`PENDING -> SENDING -> AWAITING_ACK -> CONFIRMED / UNKNOWN / FAILED`，通过读端回声确认完成 ACK；**`UNKNOWN` 状态绝不自动重试**，防止UI发送不确定时重复发消息。
  - **强安全护栏**：会话级 `allow_read` / `allow_send` 白名单、全局唯一 `search_target`、发送前窗口标题校验（`expected_window_title`）、紧急 Kill Switch（`POST /v1/admin/kill-switch`）与密钥脱敏审计日志。
- **跨平台驱动解耦**
  - 统一驱动接口支持 `synthetic`（测试）、`macos`、`windows`、`linux`。
  - **Windows / Linux 端均零依赖 macOS 第三方仓库**：发送服务（`windows_sender` / `linux_sender`）与本地 4.x 读端（`wxexport_reader` / `linux_reader`）均内置于本仓库中。

---

## 整体架构

```mermaid
flowchart LR
    WC["个人微信客户端<br/>(macOS / Windows / Linux)"]
    READ["本地读端<br/>macOS: weflow-api-cli (5031/5032)<br/>Windows: 内嵌 wxexport（同进程）<br/>Linux: linux_reader (5037)"]
    WRITE["本地写端<br/>macOS: WeChatBridge (5033)<br/>Windows: 内嵌 Win32/UIA（同进程）<br/>Linux: linux_sender (5036)"]
    BC["Bridge Core (127.0.0.1:18790)<br/>SQLite WAL · 串行发送队列 · 白名单 · 审计脱敏"]
    IG["TypeSafe AI System One<br/>非 @ 意图门控 + 10条上下文"]
    HP["Hermes Platform Plugin<br/>(weixin_bridge)"]
    HA["Hermes Agent"]

    WC -->|"本地只读消息同步"| READ
    READ -->|"标准化事件/回声确认"| BC
    BC -->|"唯一目标校验 + UI 发送"| WRITE
    WRITE -->|"AX / UIA 模拟输入"| WC
    BC <-->|"REST + WebSocket"| HP
    HP <-->|"POST /v1/systemone"| IG
    HP <-->|"MessageEvent / channel_context"| HA
```

---

## 平台支持与路线图

| 阶段 | 内容 | 状态 | 说明 |
| --- | --- | --- | --- |
| **Phase 0** | macOS 基线验证 | 已完成 | 验证 `WeChatBridge` 与 `weflow-api-cli` 本地读写链路与合成测试 |
| **Phase 1** | Bridge Core + TypeSafe Gate + Hermes Plugin | 已完成 | 完成核心桥接、群聊门控、Hermes 插件及单测/集成测试 |
| **Phase 2** | Windows 单进程客户端适配 | 代码已完成 | `Bridge Core` 同进程内嵌 `wxexport`（微信 4.2.x 只读解析 + 微信进程未启动持续等待/重启自恢复状态机）与 `Win32/UIA` 写端（独立窗口优先 + `AttachThreadInput` 前景复核），Windows 端只需启动单一 `Bridge Core` 进程 |
| **Phase 3** | WeChat MCP Server | 规划中 | 基于 Bridge Core 封装标准 MCP Server 与通用 Webhook/WS 适配 |
| **Phase 4** | Linux 桌面与容器化部署 | 代码已完成 | 内置 `linux_sender`（X11 进程归属校验 + 独立窗口直发 + Header OCR）、`linux_reader`（复用 4.x `PlainSQLiteReader`，支持本地目录/外部适配命令/本地只读数据源）、`LinuxDriver`、`scripts/linux_stack.sh` 与 `docker/docker-compose.linux.yml` |

---

## 目录结构

```text
.
├── bridge_core/                        # Bridge Core 服务（FastAPI + SQLite WAL + Guard + SendQueue）
│   ├── drivers/
│   │   ├── base.py                     # 驱动抽象接口
│   │   ├── _weflow_common.py           # WeFlow ChatLab 消息标准化公共解析
│   │   ├── synthetic.py                # 合成测试驱动
│   │   ├── macos.py                    # macOS 驱动（weflow-api-cli + WeChatBridge）
│   │   ├── windows.py                  # Windows 单进程内嵌驱动（同进程托管 wxexport + Win32/UIA）
│   │   └── linux.py                    # Linux 驱动（linux_reader / chatlog + linux_sender）
│   ├── app.py                          # REST + WebSocket API 入口
│   ├── audit.py                        # 敏感信息脱敏审计日志
│   ├── config.py                       # YAML + Env 配置加载
│   ├── event_bus.py                    # WebSocket 事件广播总线
│   ├── guard.py                        # 白名单 / 唯一 search_target / Kill Switch 校验
│   ├── models.py                       # 核心数据模型与状态枚举
│   ├── send_queue.py                   # 全局串行发送队列与 ACK 状态机
│   └── store.py                        # SQLite WAL 游标、去重、投递记录存储
├── windows_sender/                     # Windows 内嵌写端模块（由 Bridge Core 同进程调用）
│   ├── backend.py                      # 锁屏/RDP检测、独立窗口直发、AttachThreadInput 前景复核与 UIA 发送
│   └── executor.py                     # 串行 UI 准备与三级路由发送执行器
├── wxexport_reader/                    # Windows 内嵌读端模块（由 Bridge Core 同进程调用，适配微信 4.2.x）
│   ├── parser.py                       # 本地 SQLite / ext_buffer protobuf 解析与消息标准化（Linux 复用）
│   └── backend.py                      # Weixin.exe 进程存活等待、本地只读缓存、WAL 增量同步与重启自恢复
├── linux_sender/                       # Linux X11 自包含写端服务（xdotool + xprop + xclip + OCR）
│   ├── backend.py                      # X11 锁屏检测、进程归属校验、独立窗口直发与焦点/剪贴板恢复
│   └── server.py                       # HTTP 服务（127.0.0.1:5036，GET /health, POST /prepare, POST /send）
├── linux_reader/                       # Linux 本地只读 HTTP 读端（复用 4.x PlainSQLiteReader）
│   ├── backend.py                      # 本地目录 / 外部同步命令 / WAL 增量刷新
│   └── server.py                       # 回环 HTTP 服务（127.0.0.1:5037，兼容 chatlog 契约）
├── docker/
│   └── docker-compose.linux.yml        # linuxserver/weixin 容器化部署模板（Selkies Web 远程扫码）
├── hermes_plugin/weixin_bridge/        # Hermes Agent 独立平台插件
│   ├── plugin.yaml                     # 插件清单与声明工具/环境变量
│   ├── adapter.py                      # WeixinBridgeAdapter(BasePlatformAdapter) 与 register(ctx)
│   ├── bridge_client.py                # Bridge Core REST/WS 客户端
│   ├── intent_gate.py                  # @ 快速放行 + 10条上下文环形缓冲 + TypeSafe 门控
│   └── tools.py                        # 3 个只读上下文工具
├── config/
│   ├── bridge.yaml                     # 默认配置（synthetic / macos）
│   ├── bridge.windows.yaml             # Windows 驱动配置示例
│   └── sessions.yaml                   # 会话白名单、群别名与意图门控阈值配置
├── scripts/
│   ├── build_macos_wechatbridge.sh     # 编译 macOS WeChatBridge（含 /health 与窗口标题校验补丁）
│   ├── install_hermes_plugin.sh        # 安装软链插件至 HERMES_HOME/plugins/weixin-bridge
│   ├── mac_stack.sh                    # macOS 一键启停与诊断脚本
│   ├── win_bridge.ps1                  # Windows Bridge Core 独立启停/重启脚本
│   ├── win_hermes.ps1                  # Windows Hermes Gateway 独立启停/重启脚本
│   ├── win_stack.ps1                   # Windows 一键总控脚本（支持 all / bridge / hermes 启停与重启）
│   └── win_control.bat                 # Windows 双击 / CMD 一键控制面板
├── tests/
│   ├── unit/                           # Bridge Core / 意图门控 / 插件 / Windows 驱动与发送端单测
│   └── integration/                    # macOS WeFlow + Bridge Core 端到端集成测试
├── docs/
│   ├── macos-hermes-testing.md         # macOS 真机联调手册
│   └── windows-hermes-testing.md       # Windows 真机联调手册
├── 跨平台微信机器人桥接与Hermes接入开发需求文档.md
└── 跨平台微信桥接与Hermes接入开发设计文档.md
```

---

## 快速开始

### 1. 环境准备与密钥配置

建议使用 Python 3.9+ 虚拟环境安装依赖：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
# Windows 真机完整依赖（单进程 Bridge Core 内嵌 wxexport 读端 + Win32/UIA 写端，推荐微信 4.2.x）：
# pip install -e ".[dev,windows-wxexport]"
```

复制环境变量模板并设置严格权限（**严禁将任何真实密钥提交到 Git 或写入配置文件**）：

```bash
cp .env.example .env
chmod 600 .env
```

`.env` 中关键变量说明：

- `BRIDGE_API_TOKEN` / `WEIXIN_BRIDGE_TOKEN`：Bridge Core 与 Hermes 插件共享的鉴权 Token（建议 32 字节随机十六进制字符串，两者保持一致）
- `WEIXIN_BRIDGE_URL`：Bridge Core 地址，默认 `http://127.0.0.1:18790`
- `TYPESAFE_API_KEY`：TypeSafe AI System One API Key（未配置时仅 `@` 消息会放行，非 `@` 消息静默丢弃）
- `WEIXIN_BRIDGE_HOME_CHANNEL`：可选默认通知/定时任务目标 `session_id`

### 2. 配置会话白名单 (`config/sessions.yaml`)

仅在 `config/sessions.yaml` 中显式启用 `allow_read: true` / `allow_send: true` 的会话才会读取或发送消息；群聊建议设置准确的 `search_target`、`expected_window_title` 与 `group_aliases`：

```yaml
sessions:
  - session_id: "1234567890@chatroom"
    chat_type: "group"
    display_name: "测试群名称"
    search_target: "测试群名称"
    expected_window_title: "测试群名称"
    allow_read: true
    allow_send: true
    intent_gate_enabled: true
    intent_threshold: 0.80
    intent_confidence_min: 0.80
    group_aliases: ["Hermes助手", "小赫"]
```

### 3. 安装 Hermes 插件

```bash
./scripts/install_hermes_plugin.sh                 # 默认 profile
# ./scripts/install_hermes_plugin.sh --profile <name>  # 多 profile 模式
hermes plugins validate
```

插件会软链到 `$HERMES_HOME/plugins/weixin-bridge`（或 `$HERMES_HOME/profiles/<name>/plugins/weixin-bridge`），并与官方 `weixin` 插件互不干扰。

> 多 profile 模式下，插件会通过 Hermes 作用域配置接口读取当前 profile 自己的 `.env` 与 `config.yaml`，不会串读启动进程环境变量。

### 4. macOS 端启动与联调

macOS 联调需配合辅助功能（Accessibility）权限、WeFlow 读端及 `WeChatBridge` 写端：

```bash
./scripts/mac_stack.sh doctor          # 检查环境、权限与配置
./scripts/mac_stack.sh build           # 编译 WeChatBridge（首次）
./scripts/mac_stack.sh start           # 启动桥接栈
./scripts/mac_stack.sh discover-groups # 发现群聊 session_id
./scripts/mac_stack.sh test-send       # 验证白名单群消息发送
./scripts/mac_stack.sh hermes          # 启动 Hermes Gateway 联调
./scripts/mac_stack.sh stop            # 停止本地栈
```

详细步骤请参阅 [docs/macos-hermes-testing.md](docs/macos-hermes-testing.md)。

### 5. Windows 端启动与联调（单进程模式）

Windows 相关代码**全部位于本仓库内，零依赖 macOS 第三方仓库**，且读写两端均已内嵌进单一 **`Bridge Core` 进程（`127.0.0.1:18790`）**：
- **内嵌读端（`wxexport`）**：同进程监测 `Weixin.exe` 存活并以只读方式同步微信 4.2.x 本地消息与 WAL 增量；**微信尚未启动或重启时自动持续静默等待（`state: "waiting_for_wechat"`），上线即自动恢复**。
- **内嵌写端（`Win32/UIA`）**：同进程执行锁屏检测、独立聊天窗口自动准备与直发、`AttachThreadInput` 前景复核、句柄钉死以及焦点/剪贴板自动恢复。

PowerShell 一键管理命令（支持双击 `scripts\win_control.bat` 交互菜单，或按服务分开启停/重启）：

```powershell
.\scripts\win_stack.ps1 doctor
.\scripts\win_stack.ps1 start                  # 一键启动全部（Bridge Core -> Hermes Gateway）
.\scripts\win_stack.ps1 restart                # 一键重启全部
.\scripts\win_stack.ps1 stop                   # 一键停止全部（Hermes Gateway -> Bridge Core）
.\scripts\win_stack.ps1 status                 # 查看两个服务状态

# 也可按进程独立控制（或直接调用 scripts\win_bridge.ps1 / scripts\win_hermes.ps1）：
.\scripts\win_stack.ps1 restart bridge         # 仅重启 Bridge Core (127.0.0.1:18790)
.\scripts\win_stack.ps1 restart hermes         # 仅重启 Hermes Gateway（多 profile 加 -Profile <name>）

.\scripts\win_stack.ps1 discover-groups
.\scripts\win_stack.ps1 test-send "你的群@chatroom" "测试消息"
.\scripts\win_stack.ps1 install-hermes-plugin  # 多 profile 可加 -Profile <name>
```

详细步骤请参阅 [docs/windows-hermes-testing.md](docs/windows-hermes-testing.md)（Windows 单进程部署、启动顺序与排障手册）。

### 6. Linux 端启动与联调（Phase 4）

支持原生 Linux X11 桌面与 `lscr.io/linuxserver/weixin` Docker 容器（内置 Selkies Web 远程扫码登录），详细步骤请参阅 [docs/linux-hermes-testing.md](docs/linux-hermes-testing.md)。

---

## 安全护栏与风控原则

1. **白名单默认拒绝**：未配置在 `config/sessions.yaml` 或未开启 `allow_read` / `allow_send` 的会话一律拒绝读取和发送。
2. **防串群与误发送校验**：
   - 启动/加载配置时强制检查激活会话 `search_target` 全局唯一；
   - 发送前校验微信主窗口当前标题/聊天树包含 `expected_window_title`，不一致则立即中止并返回 `WINDOW_TITLE_MISMATCH`；
   - Windows 端在系统锁屏或远程桌面断开时返回 `409 DESKTOP_LOCKED` 拒绝操作 UI。
3. **`UNKNOWN` 状态不重试**：UI 发送已触发但超过 15 秒未在读端收到回声确认时，标记为 `UNKNOWN`（`retryable=False`），绝不自动重发。
4. **紧急停机开关（Kill Switch）**：随时可通过 `POST /v1/admin/kill-switch` 立即熔断全部出站发送（状态持久化在 SQLite，重启后仍保持熔断）。
5. **零明文密钥与审计脱敏**：审计日志与异常上报自动脱敏 `apikey_*`、`Bearer`、`X-Bridge-Token` 等凭据；非 `synthetic` 驱动下未配置 `BRIDGE_API_TOKEN` 默认拒绝启动（Fail-Closed）。
6. **TypeSafe 意图门控数据隐私提示**：群聊启用 `intent_gate_enabled: true` 且配置了 `TYPESAFE_API_KEY` 时，未被 `@` 的实质性群消息及最近最多 10 条群内上下文会发送至第三方接口 `https://api.typesafe.ai/v1/systemone` 进行意图判定。对于高度敏感或涉密群聊，请在 `config/sessions.yaml` 中为该群设置 `intent_gate_enabled: false`（或不配置 `TYPESAFE_API_KEY`，此时仅显式 `@` 消息放行）。

---

## 测试验证

```bash
.venv/bin/pytest -v
```

当前测试覆盖 Bridge Core 状态机、游标防重放、白名单护栏、TypeSafe 意图门控、Hermes 插件注册、Windows 单进程内嵌读写驱动与微信进程等待恢复、Linux X11 读写栈以及 macOS 合成 `weflow-api-cli` 端到端链路。

---

## 详细文档

- [macOS + Hermes 真机联调手册](docs/macos-hermes-testing.md)
- [Windows 单进程部署与启动手册](docs/windows-hermes-testing.md)
- [Linux 桌面与容器化部署手册](docs/linux-hermes-testing.md)
- [跨平台微信机器人桥接与Hermes接入开发需求文档](跨平台微信机器人桥接与Hermes接入开发需求文档.md)
- [跨平台微信桥接与Hermes接入开发设计文档](跨平台微信桥接与Hermes接入开发设计文档.md)
