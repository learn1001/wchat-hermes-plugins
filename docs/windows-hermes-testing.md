# Windows 部署与启动手册（个人微信 Bridge + Hermes）

本文档提供 **Windows 10/11** 从零部署、配置、启动与排查 `wchat-hermes-plugins` 的完整步骤。  
Windows 方案的所有自研代码均在当前仓库内，**不依赖 macOS 第三方仓库**；仅消息读端需对接 Windows 本机运行的 WeFlow 或 Go `chatlog`。

---

## 1. 架构与端口一览

Windows 端读写职责清晰分离：

| 组件 | 默认端口 | 所在位置 | 职责 |
| --- | --- | --- | --- |
| **Windows 版 WeFlow-Lite**（推荐读端） | `5031`（HTTP） / 可选 `5032`（WS） | 外部独立 Windows 安装包（`.exe`） | 解密本地微信库并暴露本地 API（仅开 `5031` 时自动 HTTP 轮询兜底） |
| **Go `chatlog`**（备选读端） | `5030` | 外部独立程序（需已有归档或社区 Fork） | 解密本地微信库并提供 HTTP 轮询接口 |
| **`windows_sender`**（写端） | `5034` | 本仓库内置 | Win32 锁屏/RDP 检测 + UIAutomation 操控官方微信发消息 |
| **`Bridge Core`**（桥接核心） | `18790` | 本仓库内置 | 白名单、防串群、串行发送队列、回声 ACK、事件总线 |
| **Hermes `weixin-bridge` 插件** | — | 本仓库内置 | 接入 Hermes Gateway + TypeSafe AI 群聊意图门控 + 3 个只读工具 |

> **重要边界**：只安装并登录官方微信 PC 客户端时，`windows_sender` 可以发消息，但官方微信本身不暴露消息读取接口；**必须额外启动 WeFlow 或 `chatlog` 读端**，群消息才能实时推送到 Hermes。

---

## 2. 环境前置与代码准备

### 2.1 基础软件要求
- Windows 10 / 11 x64（需处于**登录亮屏的交互桌面会话**，避免锁屏或断开 RDP）
- 官方微信 PC 客户端（推荐 4.x，适配 WeFlow-Lite），并已登录测试账号
- **Windows 版 WeFlow-Lite 桌面安装包**（`WeFlow-Lite-<version>-x64-Setup.exe`，从 GitHub Releases 下载；**注意：WeFlow 不是 `pip` 或 `npm` 包，也不能用 macOS 版 `weflow-api-cli-public`**）
- Python 3.9+（推荐同时安装 `uv`）与 Git
- 已安装 Hermes Agent（本机 Windows Hermes，或准备通过内网隧道远程接入的 Mac/Linux Hermes）

### 2.2 克隆仓库并安装独立依赖

推荐在插件仓库内建独立 `.venv`，不污染 Hermes 自身运行环境：

```powershell
git clone git@github.com:learn1001/wchat-hermes-plugins.git
cd wchat-hermes-plugins

# 推荐方式（uv）
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[windows]"

# 或使用标准 pip
# python -m venv .venv
# .\.venv\Scripts\pip.exe install -e ".[windows]"
```

---

## 3. 部署并启动消息读端（必选，独立桌面软件）

> **重要说明**：`uv pip install -e ".[windows]"` 只会安装 Python 依赖（Bridge Core + `windows_sender`）。消息读端 **WeFlow-Lite 是独立的 Windows 桌面安装程序（`.exe`）**，不是 Python/npm 包，需按下方步骤单独下载安装。

### 方案 A（推荐）：Windows 版 WeFlow-Lite（HTTP `5031` / 可选 WS `5032`）

1. 打开官方 GitHub Releases 页面下载最新的 **Windows x64 安装包**：
   - Releases 页面：`https://github.com/hicccc77/WeFlow/releases`
   - 安装包文件名形如：**`WeFlow-Lite-<version>-x64-Setup.exe`**（例如 `v1.7.0` 对应 `WeFlow-Lite-1.7.0-x64-Setup.exe`，同页提供 `.sha256` 校验文件；可选用 `Get-FileHash .\WeFlow-Lite-1.7.0-x64-Setup.exe -Algorithm SHA256` 核对）。
2. 双击运行 `WeFlow-Lite-<version>-x64-Setup.exe` 完成安装。
   - 默认安装路径通常为 `%LOCALAPPDATA%\Programs\WeFlow-Lite\WeFlow-Lite.exe`（或 `C:\Program Files\WeFlow-Lite\WeFlow-Lite.exe`），`.\scripts\win_stack.ps1` 会自动探测 `WeFlow-Lite.exe` 与旧名 `WeFlow.exe`。
3. 保持电脑版微信处于登录状态，启动 **WeFlow-Lite**，按界面引导连接账号并完成微信本地数据库解密。
4. 在 WeFlow-Lite 设置中开启 **本地 HTTP API 服务**（默认监听 `http://127.0.0.1:5031`）。
5. 若开启了 Access Token，请复制该 Token 备用（下一步写入 `wchat/.env` 的 `WEFLOW_API_TOKEN`）。
6. 兼容说明：
   - 若同时提供 WS `5032`，`WindowsDriver` 优先走 WebSocket 实时推送；
   - 若桌面版仅开放 HTTP `5031`（无 WS `5032`），`WindowsDriver` 默认已开启 `weflow_http_poll_fallback: true`，会自动按 1 秒间隔增量轮询新消息。

### 方案 B（备选，仅限已有归档 / 社区 Fork）：Go `chatlog`（HTTP `5030`）

> 原 `sjzar/chatlog` 仓库已被作者下线；仅当本地已有历史 `chatlog.exe` 二进制或兼容当前微信版本的社区 Fork 时使用此方案，否则请优先使用上方 **方案 A（WeFlow-Lite）**。

1. 将 `chatlog.exe` 放到 `PATH` 中或放到本仓库的 `.build\tools\chatlog.exe`。
2. 在 PowerShell 中提取密钥、解密数据库并启动 HTTP 服务：
   ```powershell
   chatlog key
   chatlog decrypt
   chatlog server   # 默认监听 http://127.0.0.1:5030
   ```
3. 后续在 `.env` 设置 `WCHAT_WINDOWS_READ_BACKEND=chatlog`，或启动时传 `-ReadBackend chatlog`。

---

## 4. 配置 Bridge Core（`.env` 与 `config/sessions.yaml`）

### 4.1 准备 `.env`

```powershell
Copy-Item .env.example .env
```

编辑 `.env`（**严禁将真实密钥提交到 Git**）：

```dotenv
# Bridge Core 与 Hermes 插件共享的鉴权 Token（建议生成 32 字节随机十六进制串，两端保持一致）
BRIDGE_API_TOKEN=replace_with_random_hex
WEIXIN_BRIDGE_URL=http://127.0.0.1:18790
WEIXIN_BRIDGE_TOKEN=replace_with_random_hex

# TypeSafe AI System One API Key（非 @ 群消息意图门控；留空时仅 @ 消息放行）
TYPESAFE_API_KEY=

# 当前微信账号信息（用于自发回声识别与群内动态昵称匹配）
MY_WXID=wxid_your_account_id
WEIXIN_BRIDGE_BOT_NAME=Hermes助手

# Windows 读端配置（weflow 或 chatlog）
WCHAT_WINDOWS_READ_BACKEND=weflow
# 若 WeFlow 开启了 API Token，请填写（未开启可留空）
WEFLOW_API_TOKEN=
# windows_sender 可选本地鉴权 Token（不为空时 Bridge Core 自动携带）
WINDOWS_SENDER_TOKEN=
```

### 4.2 配置群聊白名单（`config/sessions.yaml`）

默认**拒绝所有未加白会话**。编辑 [config/sessions.yaml](../config/sessions.yaml)：

```yaml
sessions:
  - session_id: "机器人测试"          # 若已知真实 ID 可直接填 "1234567890@chatroom"
    chat_type: "group"
    display_name: "机器人测试"        # 与微信中群名称完全一致
    search_target: "机器人测试"       # Ctrl+F 搜索目标（全配置唯一）
    expected_window_title: "机器人测试" # 发送前 UIA 标题核对关键字
    allow_read: true
    allow_send: true
    intent_gate_enabled: true
    intent_threshold: 0.80
    intent_confidence_min: 0.80
    group_aliases: []                 # 可留空；插件会自动从群成员解析本账号的 groupNickname
```

> **群名称自动解析规则**：当 `session_id` 填写的是群名称（不含 `@chatroom`）时，Bridge Core 启动后会向读端查询会话列表；**仅当精确唯一匹配到 1 个 `@chatroom`** 时才自动替换为真实 `session_id` 并重建白名单与订阅列表。若出现重名歧义或读端离线，会拒绝猜测并保留原配置以防串群。

---

## 5. 安装并配置 Hermes 插件

### 5.1 安装插件到 Hermes（支持多 Profile）

```powershell
# 默认 profile（$env:HERMES_HOME 或 %USERPROFILE%\.hermes）
.\scripts\win_stack.ps1 install-hermes-plugin

# 如使用 Hermes 多 profile 模式，指定目标 profile 名称：
# .\scripts\win_stack.ps1 install-hermes-plugin -Profile work
```

验证并启用插件：

```powershell
hermes plugins validate
hermes plugins enable weixin-bridge
```

### 5.2 在 Hermes Profile 中配置连接参数

在对应 Hermes profile 的 `.env`（例如 `%USERPROFILE%\.hermes\.env` 或 `%USERPROFILE%\.hermes\profiles\<name>\.env`）中配置：

```dotenv
WEIXIN_BRIDGE_URL=http://127.0.0.1:18790
WEIXIN_BRIDGE_TOKEN=replace_with_same_bridge_token
TYPESAFE_API_KEY=replace_with_typesafe_api_key

# 准入策略（二选一）：白名单群内允许任意群成员触发，或指定 wxid 列表
WEIXIN_BRIDGE_ALLOW_ALL_USERS=true
# WEIXIN_BRIDGE_ALLOWED_USERS=wxid_alice,wxid_bob
```

也可以直接写在对应 profile 的 `config.yaml` 中（多 profile 模式下严格按当前 profile 作用域隔离读取，不会串读进程环境变量）：

```yaml
platforms:
  weixin_bridge:
    enabled: true
    bridge_url: http://127.0.0.1:18790
    bridge_token: replace_with_same_bridge_token
    typesafe_api_key: replace_with_typesafe_api_key
```

---

## 6. 标准启动顺序与健康验活

按以下顺序启动即可：

```powershell
# 1. 确保微信 PC 客户端已登录，且读端（WeFlow 5031 或 chatlog 5030）已启动

# 2. 环境、依赖与端口体检
.\scripts\win_stack.ps1 doctor

# 3. 启动 windows_sender (5034) 与 Bridge Core (18790)
.\scripts\win_stack.ps1 start
# 若使用 chatlog 读端：
# .\scripts\win_stack.ps1 start -ReadBackend chatlog
# 如需自动拉起自定义路径的 WeFlow-Lite / chatlog：
# .\scripts\win_stack.ps1 start -WeFlowExe "C:\Path\To\WeFlow-Lite.exe"
# .\scripts\win_stack.ps1 start -ReadBackend chatlog -ChatlogExe "C:\Path\To\chatlog.exe"

# 4. 检查各服务健康状态
.\scripts\win_stack.ps1 status
```

预期状态：
- `http://127.0.0.1:5034/health` 返回 `status: "ok"`，`desktop_locked: false`，`wechat_running: true`；
- `http://127.0.0.1:18790/v1/health` 返回 `status: "ok"` 且 **`online: true`**（若 `online: false` 表示读端尚未连上）。

验证群发现与手动发消息（确认发消息与回声 ACK 正常）：

```powershell
.\scripts\win_stack.ps1 discover-groups
.\scripts\win_stack.ps1 test-send "你的群@chatroom" "Windows Bridge 连通测试"
```

### 启动 Hermes Gateway

本机 Windows 直接运行：

```powershell
hermes gateway run
```

若使用自定义数据目录 / 开发环境运行 Hermes：

```powershell
$env:PYTHONPATH = "D:\work\hermes\hermes-agent"
$env:HERMES_HOME = "D:\work\hermes\hermes-dev-data"
$env:HERMES_RUNTIME_DIR = "D:\work\hermes\hermes-dev-data\tools"
hermes gateway run
```

若让 **Mac / Linux 上的 Hermes 远程接入 Windows Bridge Core**：
- 通过 SSH 端口转发（例如 `ssh -L 18790:127.0.0.1:18790 user@win-host`）或 Tailscale / WireGuard 内网隧道暴露 `18790`（不要直接裸露公网），并将远端 Hermes `.env` 中的 `WEIXIN_BRIDGE_URL` 与 `WEIXIN_BRIDGE_TOKEN` 对齐。

---

## 7. 群聊功能与安全护栏验收

1. **普通群友闲聊（未 `@`）**：发 `中午吃什么？` → TypeSafe 门控判定拒绝，**静默不回复**。
2. **未 `@` 但明确向 AI 求助**：发 `小赫，把刚才那个排查命令再发一遍` → TypeSafe 判定 `reply_required` 且分数达到阈值 → **携带最近 10 条群上下文触发 Hermes 回复**。
3. **`@` 机器人（含动态群昵称与 `\u2005` 分隔符）**：直接 `@<本账号在该群的群昵称> 总结一下` → 短路快速放行，无需等待 TypeSafe → **必回复**，且读端收到回声后状态转为 `confirmed`。
4. **安全护栏演练**：
   - 锁屏（`Win+L`）或改错 `expected_window_title`：发送被中止（`409 DESKTOP_LOCKED` / `422 WINDOW_TITLE_MISMATCH`），绝不误粘贴发送；
   - 紧急停机（Kill Switch）：
     ```powershell
     $headers = @{ "X-Bridge-Token" = $env:BRIDGE_API_TOKEN; "Content-Type" = "application/json" }
     Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:18790/v1/admin/kill-switch" -Headers $headers -Body '{"active":true,"reason":"drill"}'
     ```

---

## 8. 日常运维与常见故障排查

### 日常运维命令

```powershell
# 停止 Windows 栈（bridge_core / windows_sender / 由脚本拉起的 chatlog）
.\scripts\win_stack.ps1 stop

# 更新代码后重启
git pull origin main
.\scripts\win_stack.ps1 stop
.\scripts\win_stack.ps1 start
.\scripts\win_stack.ps1 install-hermes-plugin   # 若插件代码有更新，重新同步后重启 Hermes Gateway
```

运行日志位于 `logs\stack\`（`windows_sender.out.log` / `windows_sender.err.log` / `bridge_core.out.log` / `bridge_core.err.log`），审计日志位于 `logs\audit\`。

### 常见故障排查表

| 现象 / 错误 | 原因 | 处理方式 |
| --- | --- | --- |
| `win_stack.ps1 doctor` 提示未检测到 `WeFlow-Lite.exe` / 找不到 WeFlow 安装包 | WeFlow 不是 pip/npm 包，且官方最新版已更名为 `WeFlow-Lite` | 前往 `https://github.com/hicccc77/WeFlow/releases` 下载 `WeFlow-Lite-<version>-x64-Setup.exe` 安装；若装在自定义目录，可在 `.env` 设置 `WEFLOW_EXE` 或传 `-WeFlowExe` |
| `18790/v1/health` 返回 `online: false`，日志出现 `WinError 1225` | 读端（WeFlow-Lite `5031/5032` 或 `chatlog` `5030`）未启动或端口不一致 | 先启动 WeFlow-Lite 并开启本地 API 服务（或运行 `chatlog server`），再执行 `.\scripts\win_stack.ps1 stop && .\scripts\win_stack.ps1 start` |
| WeFlow 开启了 API 但返回 `401` | WeFlow API 启用了 Access Token | 将 WeFlow 的 Token 写入 `.env` 的 `WEFLOW_API_TOKEN` 后重启栈 |
| 发送返回 `409 DESKTOP_LOCKED` | 锁屏（`Win+L`）或 RDP 窗口最小化/断开导致无交互桌面 | 关闭自动锁屏，保持物理显示器、虚拟显示器或前台活跃交互会话 |
| 发送返回 `422 WINDOW_TITLE_MISMATCH` | 切群后微信窗口内未找到 `expected_window_title` | 检查 `config/sessions.yaml` 的 `search_target` 与 `expected_window_title` 是否与群名一致，且无重名群 |
| UIA 无法聚焦微信或输入无反应 | 权限隔离（UIPI）：微信以管理员运行而 `windows_sender` 为普通权限 | 确保微信客户端与 `windows_sender` 以相同权限级别运行 |
| 群里 `@` 机器人没有触发快速放行 | 读端未返回 `isSelf` 且 `.env` 的 `MY_WXID` 与群成员 ID 不一致 | 核对 `.env` 中 `MY_WXID` 与 WeFlow 群成员 `platformId`/`wxid` 一致，查看 Hermes 日志是否有 `resolved group nickname` |
| 本机存在异常系统代理（如 `:1`） | 系统代理环境变量畸形 | 本地端均已内置 `trust_env=False` 与 WS `proxy=None`；如仍需强制关闭 TypeSafe 代理，可在 `.env` 增加 `TYPESAFE_TRUST_ENV=false` |
| 多 profile 下插件连错 Bridge 地址 | 配置写进了系统全局环境而非目标 profile | 将 `WEIXIN_BRIDGE_URL`/`TOKEN`/`TYPESAFE_API_KEY` 写入各自 profile 的 `.env` 或 `config.yaml`，不要依赖进程全局环境变量 |
