# Windows 部署与启动手册（个人微信 Bridge + Hermes）

本文档提供 **Windows 10/11** 从零部署、配置、启动与排查 `wchat-hermes-plugins` 的完整步骤。  
Windows 方案的所有自研代码均在当前仓库内，**不依赖 macOS 第三方仓库**：写端内置 `windows_sender`（`5034`），读端推荐直接使用内置的 **`wxexport_reader`**（`5035`，基于 PyPI `wxexport`），同时保留对接 WeFlow-Lite（`5031/5032`）与 Go `chatlog`（`5030`）的可选支持。

---

## 1. 架构与端口一览

Windows 端读写职责清晰分离：

| 组件 | 默认端口 | 所在位置 | 职责 |
| --- | --- | --- | --- |
| **`wxexport_reader`**（推荐读端） | `5035`（HTTP） | 本仓库内置（基于 `wxexport`） | 从运行中微信 4.2.x 提取密钥并只读解密本地库（含 WAL 合并），提供本地 HTTP 接口 |
| **Windows 版 WeFlow-Lite**（可选读端） | `5031`（HTTP） / 可选 `5032`（WS） | 外部独立 Windows 安装包（`.exe`） | 解密本地微信库并暴露本地 API（仅开 `5031` 时自动 HTTP 轮询兜底） |
| **Go `chatlog`**（备选读端） | `5030` | 外部独立程序（需已有归档或社区 Fork） | 解密本地微信库并提供 HTTP 轮询接口 |
| **`windows_sender`**（写端） | `5034` | 本仓库内置 | Win32 锁屏/RDP 检测 + UIAutomation 操控官方微信发消息 |
| **`Bridge Core`**（桥接核心） | `18790` | 本仓库内置 | 白名单、防串群、串行发送队列、回声 ACK、事件总线 |
| **Hermes `weixin-bridge` 插件** | — | 本仓库内置 | 接入 Hermes Gateway + TypeSafe AI 群聊意图门控 + 3 个只读工具 |

> **重要边界**：只安装并登录官方微信 PC 客户端时，`windows_sender` 可以发消息，但官方微信本身不暴露消息读取接口；**必须启动 `wxexport_reader`（推荐）、WeFlow-Lite 或 `chatlog` 读端之一**，群消息才能推送到 Hermes。

---

## 2. 环境前置与代码准备

### 2.1 基础软件要求
- Windows 10 / 11 x64（需处于**登录亮屏的交互桌面会话**，避免锁屏或断开 RDP）
- 官方微信 PC 客户端（已实测适配 **4.2.x**），并已登录测试账号
- Python 3.10+（推荐同时安装 `uv`）与 Git（`wxexport` 需 Python 3.10+）
- 已安装 Hermes Agent（本机 Windows Hermes，或准备通过内网隧道远程接入的 Mac/Linux Hermes）

### 2.2 克隆仓库并安装独立依赖

推荐在插件仓库内建独立 `.venv`，不污染 Hermes 自身运行环境：

```powershell
git clone git@github.com:learn1001/wchat-hermes-plugins.git
cd wchat-hermes-plugins

# 推荐方式（uv）：包含 windows_sender + wxexport_reader（内置 wxexport 读端）
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[windows-wxexport]"

# 若仅使用外部 WeFlow-Lite / chatlog 读端，可只装写端依赖：
# uv pip install --python .venv\Scripts\python.exe -e ".[windows]"
```

---

## 3. 部署并启动消息读端（三选一，必选）

### 方案 A（推荐 · 微信 4.2.x 零外部 GUI）：内置 `wxexport_reader`（HTTP `5035`）

当本机微信为 4.2.x（或 WeFlow-Lite 出现 `LITE_RUNTIME_STARTUP_TIMEOUT` 握手超时）时，直接使用仓库内置的 **`wxexport_reader`**（基于 PyPI `wxexport >= 0.2.5`）：

1. 已通过上一步 `.[windows-wxexport]` 安装 `wxexport`（或单独运行 `pip install wxexport`）。
2. 保持微信 PC 客户端登录并运行；`wxexport_reader` 会自动发现微信数据目录，也可在 `.env` 中通过 `WXEXPORT_WECHAT_ROOT`（如 `E:\xwechat_files`）和 `WXEXPORT_ACCOUNT` 显式指定。
3. 密钥与解密缓存仅写入当前用户本地目录 `%LOCALAPPDATA%\Hermes\wxexport-reader\`，原始微信数据库严格只读打开、绝不修改；每次查询前自动检测并合并 WAL 增量。
4. 仅监听 `127.0.0.1:5035`，启动时由 `.\scripts\win_stack.ps1 start -ReadBackend wxexport` 自动拉起，也可单独执行 `.\.venv\Scripts\python.exe -m wxexport_reader` 调试。

### 方案 B（可选桌面软件）：Windows 版 WeFlow-Lite（HTTP `5031` / 可选 WS `5032`）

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

### 方案 C（备选，仅限已有归档 / 社区 Fork）：Go `chatlog`（HTTP `5030`）

> 原 `sjzar/chatlog` 仓库已被作者下线；仅当本地已有历史 `chatlog.exe` 二进制或兼容当前微信版本的社区 Fork 时使用此方案，否则请优先使用上方 **方案 A（`wxexport_reader`）** 或 **方案 B（WeFlow-Lite）**。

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

# 当前微信账号信息（用于自发回声识别与群内动态昵称匹配；4.x 目录名带 _xxxx 后缀或填主体 wxid 均可自动互认）
MY_WXID=wxid_your_account_id
WEIXIN_BRIDGE_BOT_NAME=Hermes助手

# Windows 读端配置（wxexport | weflow | chatlog）
WCHAT_WINDOWS_READ_BACKEND=wxexport
WXEXPORT_HTTP_URL=http://127.0.0.1:5035
# 可选：显式指定微信数据目录与账号目录（留空则自动探测；例如 E:\xwechat_files 与 wxid_xxxx_c3f4）
WXEXPORT_WECHAT_ROOT=
WXEXPORT_ACCOUNT=
WXEXPORT_POLL_INTERVAL_MS=800
# 可选：解密缓存目录，默认 %LOCALAPPDATA%\Hermes\wxexport-reader\（原始微信数据库严格只读不修改）
# WXEXPORT_CACHE_DIR=
# 可选：设为 true 可在停止 wxexport_reader 时自动清理临时明文库缓存（绝不删除原始微信数据）
# WXEXPORT_CLEANUP_ON_STOP=false
# 若改用 WeFlow-Lite 且开启了 API Token，请填写（未开启可留空）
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
# 1. 确保微信 PC 客户端已登录并保持运行

# 2. 环境、依赖与端口体检
.\scripts\win_stack.ps1 doctor

# 3. 启动 wxexport_reader (5035)、windows_sender (5034) 与 Bridge Core (18790)
.\scripts\win_stack.ps1 start -ReadBackend wxexport
# 若使用 WeFlow-Lite 读端：
# .\scripts\win_stack.ps1 start -ReadBackend weflow
# 若使用 chatlog 读端：
# .\scripts\win_stack.ps1 start -ReadBackend chatlog
# 如需自动拉起自定义路径的 WeFlow-Lite / chatlog：
# .\scripts\win_stack.ps1 start -ReadBackend weflow -WeFlowExe "C:\Path\To\WeFlow-Lite.exe"
# .\scripts\win_stack.ps1 start -ReadBackend chatlog -ChatlogExe "C:\Path\To\chatlog.exe"

# 4. 检查各服务健康状态
.\scripts\win_stack.ps1 status
```

预期状态：
- `http://127.0.0.1:5035/health`（`wxexport` 模式）返回 `status: "ok"` 且 `database_ready: true`；
- `http://127.0.0.1:5034/health` 返回 `status: "ok"`，`desktop_locked: false`，`wechat_running: true`；
- `http://127.0.0.1:18790/v1/health` 返回 `status: "ok"` 且 **`online: true`**（若 `online: false` 表示读端尚未就绪，可查看 `5035/health` 的 `error_code` / `detail`）。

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
# 停止 Windows 栈（bridge_core / windows_sender / wxexport_reader / chatlog）
.\scripts\win_stack.ps1 stop

# 更新代码后重启
git pull origin main
uv pip install --python .venv\Scripts\python.exe -e ".[windows-wxexport]"
.\scripts\win_stack.ps1 stop
.\scripts\win_stack.ps1 start -ReadBackend wxexport
.\scripts\win_stack.ps1 install-hermes-plugin   # 若插件代码有更新，重新同步后重启 Hermes Gateway
```

运行日志位于 `logs\stack\`（`wxexport_reader.out.log` / `wxexport_reader.err.log` / `windows_sender.out.log` / `windows_sender.err.log` / `bridge_core.out.log` / `bridge_core.err.log`），审计日志位于 `logs\audit\`。

### 常见故障排查表

| 现象 / 错误 | 原因 | 处理方式 |
| --- | --- | --- |
| `5035/health` 返回 `degraded`（`KEY_CAPTURE_FAILED` / `DATA_DIR_NOT_FOUND` / `ACCOUNT_SELECTION_ERROR` / `WAL_CORRUPT_OR_BUSY`） | 微信未登录、数据目录非默认位置、多账号未指定或数据库迁移/WAL 异常 | 确认微信 4.2.x 已登录运行（必要时以管理员权限运行终端），并在 `.env` 中显式设置 `WXEXPORT_WECHAT_ROOT` 与 `WXEXPORT_ACCOUNT` 后重启栈 |
| `win_stack.ps1 doctor` 提示未检测到 `WeFlow-Lite.exe` / WeFlow-Lite `LITE_RUNTIME_STARTUP_TIMEOUT` | WeFlow-Lite 需独立安装或在本机运行时超时 | 优先改用内置 `wxexport_reader`：`uv pip install -e ".[windows-wxexport]"` 并执行 `.\scripts\win_stack.ps1 start -ReadBackend wxexport` |
| `18790/v1/health` 返回 `online: false`，日志出现 `WinError 1225` | 读端（`wxexport_reader` `5035`、WeFlow-Lite `5031/5032` 或 `chatlog` `5030`）未启动或端口不一致 | 先检查 `.\scripts\win_stack.ps1 status` 确认目标读端已就绪，再执行 `.\scripts\win_stack.ps1 stop && .\scripts\win_stack.ps1 start -ReadBackend wxexport` |
| WeFlow 开启了 API 但返回 `401` | WeFlow API 启用了 Access Token | 将 WeFlow 的 Token 写入 `.env` 的 `WEFLOW_API_TOKEN` 后重启栈 |
| 发送返回 `409 DESKTOP_LOCKED` | 锁屏（`Win+L`）或 RDP 窗口最小化/断开导致无交互桌面 | 关闭自动锁屏，保持物理显示器、虚拟显示器或前台活跃交互会话 |
| 发送返回 `422 WINDOW_TITLE_MISMATCH` | 切群后微信窗口内未找到 `expected_window_title` | 检查 `config/sessions.yaml` 的 `search_target` 与 `expected_window_title` 是否与群名一致，且无重名群 |
| UIA 无法聚焦微信或输入无反应 | 权限隔离（UIPI）：微信以管理员运行而 `windows_sender` 为普通权限 | 确保微信客户端与 `windows_sender` 以相同权限级别运行 |
| 群里 `@` 机器人没有触发快速放行 | 读端未返回 `isSelf` 且 `.env` 的 `MY_WXID` 与群成员 ID 不一致 | 核对 `.env` 中 `MY_WXID` 与读端（`5035/api/v1/chatroom` 或 WeFlow）返回的群成员 wxid 一致，查看 Hermes 日志是否有 `resolved group nickname` |
| 本机存在异常系统代理（如 `:1`） | 系统代理环境变量畸形 | 本地端均已内置 `trust_env=False` 与 WS `proxy=None`；如仍需强制关闭 TypeSafe 代理，可在 `.env` 增加 `TYPESAFE_TRUST_ENV=false` |
| 多 profile 下插件连错 Bridge 地址 | 配置写进了系统全局环境而非目标 profile | 将 `WEIXIN_BRIDGE_URL`/`TOKEN`/`TYPESAFE_API_KEY` 写入各自 profile 的 `.env` 或 `config.yaml`，不要依赖进程全局环境变量 |
