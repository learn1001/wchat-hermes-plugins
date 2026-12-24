# Windows 部署与启动手册（个人微信 Bridge + Hermes）

本文档提供 **Windows 10/11** 从零部署、配置、启动与排查 `wchat-hermes-plugins` 的完整步骤。  
Windows 方案的所有自研代码均在当前仓库内，**不依赖 macOS 第三方仓库**，也不再需要拉起多个辅助服务进程：**`Bridge Core`（`127.0.0.1:18790`）在单一进程内同时托管 `wxexport` 读端（基于 PyPI `wxexport`）与 `Win32/UIA` 写端**，并在微信进程（`Weixin.exe`）尚未启动或中途重启时自动进入持续等待、上线即自恢复。

---

## 1. 架构与端口一览

Windows 端采用**单进程内嵌架构**（仅需启动 `Bridge Core` 一个服务进程）：

| 组件 | 默认端口 | 所在位置 | 职责 |
| --- | --- | --- | --- |
| **`Bridge Core`**（单进程核心） | `18790` | 本仓库内置 | 同进程内嵌 **`wxexport` 读端**（进程存活监测、本地只读消息解析与 WAL 增量同步）+ **`Win32/UIA` 写端**（文本与图片/文件 `CF_HDROP` 发送、独立窗口直发、`AttachThreadInput` 前景复核、空闲等待与焦点/剪贴板恢复）+ 白名单、串行队列、回声 ACK 与事件总线 |
| **Hermes `weixin-bridge` 插件** | — | 本仓库内置 | 接入 Hermes Gateway（支持文本、图片与文档附件发送）+ TypeSafe AI 群聊意图门控 + 3 个只读工具 |

> **微信生命周期自动等待**：可以先启动 `Bridge Core` 和 Hermes，再打开登录微信。微信未启动时 `Bridge Core` 不会退出也不会刷报错，`/v1/health` 返回 `state: "waiting_for_wechat"`；一旦检测到 `Weixin.exe` 启动并登录完成，自动完成本地只读数据源初始化，并补跑会话绑定解析、基线游标锚定、群昵称刷新与独立窗口自动准备。

---

## 2. 环境前置与代码准备

### 2.1 基础软件要求
- Windows 10 / 11 x64（需处于**登录亮屏的交互桌面会话**，避免锁屏或断开 RDP）
- 官方微信 PC 客户端（已实测适配 **4.2.x**）
- Python 3.10+（推荐同时安装 `uv`）与 Git（`wxexport` 需 Python 3.10+）
- 已安装 Hermes Agent（本机 Windows Hermes，或准备通过内网隧道远程接入的 Mac/Linux Hermes）

### 2.2 克隆仓库并安装独立依赖

推荐在插件仓库内建独立 `.venv`，不污染 Hermes 自身运行环境：

```powershell
git clone git@github.com:learn1001/wchat-hermes-plugins.git
cd wchat-hermes-plugins

# 一次性安装 Bridge Core + 内嵌 wxexport 读端 + Win32/UIA 写端依赖
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[windows-wxexport]"
```

---

## 3. 内嵌微信 4.x 读端说明

Windows 端由 `Bridge Core` 直接在进程内托管 `wxexport`（基于 PyPI `wxexport >= 0.2.5`），无需单独启动任何读端进程：

1. 启动 `Bridge Core` 后，若 `Weixin.exe` 尚未运行，后台每隔 `2.5s`（可通过 `WINDOWS_WAIT_WECHAT_INTERVAL_MS` 调整）静默等待，不占资源、不刷错误日志；
2. 检测到微信运行并登录后，自动发现本地微信数据目录（也可在 `.env` 中通过 `WXEXPORT_WECHAT_ROOT` 如 `E:\xwechat_files` 和 `WXEXPORT_ACCOUNT` 显式指定）；
3. 本地工作缓存仅存放在当前用户目录 `%LOCALAPPDATA%\Hermes\wxexport-reader\` 下，对原始微信数据目录严格保持只读、绝不修改；每次轮询自动检测并同步 WAL 增量更新；
4. 若微信中途关闭、重启或切换账号，自动退回 `waiting_for_wechat` 并在微信重新登录后自动重建连接恢复。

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

# Windows 单进程内嵌配置（Bridge Core 同进程托管 wxexport 读端 + Win32/UIA 写端，无需额外进程）
# 可选：显式指定微信数据目录与账号目录（留空则自动探测；例如 E:\xwechat_files 与 wxid_xxxx_c3f4）
WXEXPORT_WECHAT_ROOT=
WXEXPORT_ACCOUNT=
WXEXPORT_POLL_INTERVAL_MS=800
WINDOWS_WAIT_WECHAT_INTERVAL_MS=2500
# 可选：本地读端缓存目录，默认 %LOCALAPPDATA%\Hermes\wxexport-reader\（原始微信数据严格只读不修改）
# WXEXPORT_CACHE_DIR=
# 可选：设为 true 可在停止 Bridge Core 时自动清理临时本地缓存（绝不删除原始微信数据）
# WXEXPORT_CLEANUP_ON_STOP=false
# 发送低干扰配置
WINDOWS_SENDER_AUTO_PREPARE=true
WINDOWS_SENDER_DETACHED_ONLY=false
WINDOWS_SENDER_IDLE_THRESHOLD_MS=1200
WINDOWS_SENDER_IDLE_WAIT_MAX_MS=6000
WINDOWS_SENDER_RESTORE_FOCUS=true
WINDOWS_SENDER_RESTORE_CLIPBOARD=true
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

## 6. 标准启动顺序与一键启停/重启脚本

Windows 端已将两个进程拆分为独立脚本并提供统一一键总控：
- **`scripts\win_bridge.ps1`**：单独管理 **Bridge Core**（`127.0.0.1:18790`，`start` / `stop` / `restart` / `status`）
- **`scripts\win_hermes.ps1`**：单独管理 **Hermes Gateway**（`start` / `stop` / `restart` / `status`，支持 `-Profile <name>`）
- **`scripts\win_stack.ps1`**：一键总控脚本（按序启停/重启全部服务，也可指定 `bridge` 或 `hermes`）
- **`scripts\win_control.bat`**：可直接双击打开控制面板，或在 CMD/PowerShell 中传参一键执行（自动绕过 PowerShell ExecutionPolicy）

按以下顺序启动即可（**无需强制先开微信**：即使先启 Bridge Core 和 Hermes、后再登录微信，Bridge Core 也会持续静默等待并在微信上线后自动恢复）：

```powershell
# 1. 环境、依赖与端口体检
.\scripts\win_stack.ps1 doctor

# 2. 一键启动全部服务（先启动 Bridge Core 等待健康，再启动 Hermes Gateway）
.\scripts\win_stack.ps1 start
# 多 profile 可指定：.\scripts\win_stack.ps1 start -Profile work

# 3. 检查全部服务状态
.\scripts\win_stack.ps1 status

# 4. 单独启动 / 停止 / 重启某个进程
.\scripts\win_bridge.ps1 restart                # 仅重启 Bridge Core（等价 .\scripts\win_stack.ps1 restart bridge）
.\scripts\win_hermes.ps1 restart                # 仅重启 Hermes Gateway（等价 .\scripts\win_stack.ps1 restart hermes）
.\scripts\win_stack.ps1 restart                 # 一键重启全部（先停 Hermes 再停 Bridge，再顺序拉起）
.\scripts\win_stack.ps1 stop                    # 一键停止全部
```

预期状态（`http://127.0.0.1:18790/v1/health`）：
- **微信已登录运行**：返回 `status: "ok"`、`online: true`、`state: "ready"`、`wechat_running: true`；
- **微信尚未启动或未登录**：返回 `status: "ok"`、`online: false`、`state: "waiting_for_wechat"`、`wechat_running: false`，后台自动每 `2.5s` 检测一次，微信上线后自动切换为 `ready`。

验证群发现（直接向 Bridge Core 查询）与手动发消息（确认发消息与回声 ACK 正常）：

```powershell
.\scripts\win_stack.ps1 discover-groups
.\scripts\win_stack.ps1 test-send "你的群@chatroom" "Windows Bridge 连通测试"
```

### 自定义 Hermes 启动路径 / 远程接入说明

若本机使用自定义目录或源码开发环境运行 Hermes，可在 `.env` 中按需补充（仅由 `win_hermes.ps1` 读取，不会覆盖 Hermes profile 自身的插件凭据）：

```dotenv
HERMES_PROFILE=
HERMES_HOME=D:\work\hermes\hermes-dev-data
HERMES_RUNTIME_DIR=D:\work\hermes\hermes-dev-data\tools
HERMES_PYTHON=D:\work\hermes\hermes-agent\.venv\Scripts\python.exe
HERMES_PYTHONPATH=D:\work\hermes\hermes-agent
```

若让 **Mac / Linux 上的 Hermes 远程接入 Windows Bridge Core**：
- Windows 端只需单独运行 Bridge Core：`.\scripts\win_bridge.ps1 start`（或 `.\scripts\win_stack.ps1 start bridge`）；
- 通过 SSH 端口转发（例如 `ssh -L 18790:127.0.0.1:18790 user@win-host`）或 Tailscale / WireGuard 内网隧道暴露 `18790`（不要直接裸露公网），并将远端 Hermes `.env` 中的 `WEIXIN_BRIDGE_URL` 与 `WEIXIN_BRIDGE_TOKEN` 对齐。

---

## 7. 群聊功能与安全护栏验收

> **全自动低干扰模式（免手动操作 + 独立窗口优先）**：
> - `Bridge Core` 检测到微信上线就绪后，会在进程内自动执行独立窗口准备（默认开启 `WINDOWS_SENDER_AUTO_PREPARE=true`），定位 `config/sessions.yaml` 中允许发送（`allow_send: true`）的群，通过侧边栏定位 + 双击/右键「独立窗口显示」将其弹出为独立聊天窗口，并在完成后自动切回你原本的前景窗口。
> - 后续发送按三级路由自动执行：**① 独立聊天窗口直发（免 `Ctrl+F`、免 OCR） → ② 主窗口当前已在该群时直接聚焦输入框发送（免 `Ctrl+F`） → ③ 仅当前会话不一致时才执行 `Ctrl+F` 搜索**；且每次发送前都会等待键鼠短暂停顿（`WINDOWS_SENDER_IDLE_THRESHOLD_MS=1200`）、发送后自动恢复原前景窗口焦点、鼠标位置和剪贴板文本。
> - 若希望彻底禁用 `Ctrl+F` 回退，可在 `.env` 中设 `WINDOWS_SENDER_DETACHED_ONLY=true`。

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
# 一键停止 / 重启全部服务（Bridge Core + Hermes Gateway）
.\scripts\win_stack.ps1 stop
.\scripts\win_stack.ps1 restart

# 或按服务分开停止 / 重启
.\scripts\win_bridge.ps1 restart
.\scripts\win_hermes.ps1 restart

# 更新代码后重启
git pull origin main
uv pip install --python .venv\Scripts\python.exe -e ".[windows-wxexport]"
.\scripts\win_stack.ps1 install-hermes-plugin   # 若插件代码有更新，重新同步插件
.\scripts\win_stack.ps1 restart
```

运行日志位于 `logs\stack\`（`bridge_core.out.log` / `bridge_core.err.log`、`hermes_gateway.out.log` / `hermes_gateway.err.log`），审计日志位于 `logs\audit\`。

### 常见故障排查表

| 现象 / 错误 | 原因 | 处理方式 |
| --- | --- | --- |
| `18790/v1/health` 返回 `online: false`、`state: "waiting_for_wechat"` | 微信（`Weixin.exe`）尚未启动或未扫码登录 | 正常等待态，直接启动并登录微信即可自动转为 `ready`（无需重启 Bridge Core） |
| `18790/v1/health` 返回 `state: "degraded"`（`DATA_DIR_NOT_FOUND` / `ACCOUNT_SELECTION_ERROR` / `WAL_CORRUPT_OR_BUSY` / 初始化异常） | 数据目录非默认位置、多账号未指定、权限不足或本地库状态异常 | 确认微信 4.2.x 已登录运行（必要时与微信保持一致的终端权限），并在 `.env` 中显式设置 `WXEXPORT_WECHAT_ROOT` 与 `WXEXPORT_ACCOUNT` 后重启 `.\scripts\win_stack.ps1 stop && .\scripts\win_stack.ps1 start` |
| 发送返回 `409 DESKTOP_LOCKED` | 锁屏（`Win+L`）或 RDP 窗口最小化/断开导致无交互桌面 | 关闭自动锁屏，保持物理显示器、虚拟显示器或前台活跃交互会话 |
| 发送返回 `503 WECHAT_FOREGROUND_FAILED` 或 `422 WECHAT_NOT_FOREGROUND` | 权限隔离（UIPI）或窗口焦点抢占失败 | 确保微信客户端与 `Bridge Core` 以相同权限级别运行，避免在高权限窗口活跃时发送 |
| 发送返回 `422 WINDOW_TITLE_MISMATCH` / `422 WINDOW_TITLE_UNVERIFIABLE` | 切群后微信窗口标题栏与 `expected_window_title` 不一致，或微信 4.2 自绘界面无法通过窗口标题栏本地 OCR 校验 | 1) 确认 `config/sessions.yaml` 的 `search_target`/`expected_window_title` 与群名完全一致且无重名群；2) 保持微信窗口位于前台或已弹出独立聊天窗口；3) 若本机精简系统缺失中文 WinRT OCR 语言包，可额外安装 `pip install rapidocr-onnxruntime`；**不要在生产环境长期开启 `WINDOWS_SENDER_ALLOW_UNVERIFIED`** |
| 群里 `@` 机器人没有触发快速放行 | 读端未返回 `isSelf` 且 `.env` 的 `MY_WXID` 与群成员 ID 不一致 | 核对 `.env` 中 `MY_WXID` 与 `GET /v1/sessions/<id>/members` 返回的群成员 wxid 一致，查看 Hermes 日志是否有 `resolved group nickname` |
| 本机存在异常系统代理（如 `:1`） | 系统代理环境变量畸形 | 本地端均已内置 `trust_env=False` 与 WS `proxy=None`；如仍需强制关闭 TypeSafe 代理，可在 `.env` 增加 `TYPESAFE_TRUST_ENV=false` |
| 多 profile 下插件连错 Bridge 地址 | 配置写进了系统全局环境而非目标 profile | 将 `WEIXIN_BRIDGE_URL`/`TOKEN`/`TYPESAFE_API_KEY` 写入各自 profile 的 `.env` 或 `config.yaml`，不要依赖进程全局环境变量 |
