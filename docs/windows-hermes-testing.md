# Windows 本地微信客户端 + Hermes 联调指南（Phase 2）

## 1. 架构概览

Windows 方案保持 `Bridge Core`、`TypeSafe AI` 意图门控与 `Hermes Platform Plugin` 契约不变，仅替换底层读写适配：

- **读端（二选一，配置在 [bridge.windows.yaml](../config/bridge.windows.yaml)）**：
  - `read_backend: "weflow"`（推荐）：对接 Windows 版 [WeFlow](https://github.com/hicccc77/WeFlow) / [WeBridge](https://github.com/benbaobaoshigemi/WeBridge)（`HTTP 5031` + `WS 5032`）。
  - `read_backend: "chatlog"`：对接 [chatlog](https://pkg.go.dev/github.com/wuyuejin/chatlog) HTTP API（`HTTP 5030`），通过 `WindowsDriver` 按白名单会话增量轮询。
- **写端（`windows_sender`，端口 `5034`）**：
  - 独立本地 UIAutomation 微服务（[windows_sender/server.py](../windows_sender/server.py)）。
  - 发送前调用 Win32 `OpenInputDesktop` 校验桌面未锁屏且为交互会话（锁屏/RDP 断开返回 `409 DESKTOP_LOCKED`）。
  - `Ctrl+F` 切群后校验 UIA 窗口树中包含 `expectedWindowTitle`（不匹配返回 `422 WINDOW_TITLE_MISMATCH` 且绝不粘贴回车）。

---

## 2. Windows 原生环境准备

```powershell
# 1. 创建独立 .venv 并安装运行依赖 + Windows UIA 依赖（推荐使用 uv，不污染 Hermes 环境）
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[windows]"
# 若未使用 uv，也可用：
# python -m venv .venv
# .\.venv\Scripts\pip.exe install -e ".[windows]"

# 2. 登录 Windows 微信客户端，并单独准备一个消息读端（二选一，必选）
#    注意：仅安装官方微信客户端时，windows_sender 可以发消息，但官方微信本身不暴露消息读取接口；
#    必须运行 WeFlow 或 Go chatlog 作为本地读端，才能把微信群消息推送到 Hermes。

## 方案 A（推荐）：安装并启动 Windows 版 WeFlow（HTTP 5031 / WS 5032）
1. 从官方仓库下载安装 Windows 版 WeFlow：`https://github.com/hicccc77/WeFlow`
2. 打开 WeFlow 完成本机微信数据库解密与初始化。
3. 在 WeFlow 客户端内打开 **设置 → API 服务 → 启动服务**（默认监听 `http://127.0.0.1:5031`）。
4. 若 WeFlow API 服务开启了 Access Token，请将该 Token 写入 `wchat/.env` 的 `WEFLOW_API_TOKEN`。
5. 说明：若使用的 WeFlow 桌面版仅暴露 HTTP `5031` 而未开启 WS `5032`，`WindowsDriver` 会自动启用 `weflow_http_poll_fallback` 增量轮询接收新消息；若有 `5032` WS 则优先走实时推送。

## 方案 B（纯命令行 / 无 GUI）：安装并启动 Go chatlog（HTTP 5030）
1. 从 `https://github.com/sjzar/chatlog` 下载 `chatlog.exe`（可放到 PATH 或 `.build\tools\chatlog.exe`）。
2. 按序提取密钥、解密数据库并启动本地 HTTP 服务：
   ```powershell
   chatlog key
   chatlog decrypt
   chatlog server   # 默认监听 http://127.0.0.1:5030
   ```
3. 启动 Bridge 时指定 `-ReadBackend chatlog`（或在 `.env` 设置 `WCHAT_WINDOWS_READ_BACKEND=chatlog`）：
   ```powershell
   .\scripts\win_stack.ps1 start -ReadBackend chatlog
   ```

# 3. 准备 wchat/.env（参考 .env.example），填写 BRIDGE_API_TOKEN、TYPESAFE_API_KEY、MY_WXID、WINDOWS_SENDER_TOKEN（以及可选 WEFLOW_API_TOKEN）
```

### 端口一览

| 服务 | 默认端口 | 职责 |
| --- | --- | --- |
| Go `chatlog` | `5030` | 可选读端（HTTP 轮询） |
| Windows 版 `WeFlow` | `5031` / `5032` | 推荐读端（HTTP + WebSocket 实时推送） |
| `windows_sender` | `5034` | 写端（Win32 锁屏检测 + UIA 发送） |
| `Bridge Core` | `18790` | 核心状态机、白名单、串行发送队列 |

### 配置群聊与动态群昵称

1. 如果暂时未查出 `@chatroom` ID，可以先将**精确群名称**同时填入 [config/sessions.yaml](../config/sessions.yaml) 的 `session_id` 和 `display_name`。启动 WeFlow / chatlog 后再重启 `Bridge Core`，启动阶段会自动向读端查询唯一精确匹配的群并将 `session_id` 解析为真实 `@chatroom`（重名歧义时会拒绝猜测并保留原配置）。
2. 插件在刷新群成员时会读取 `/v1/sessions/{session_id}/members`，优先根据 `isSelf: true` 或 `.env` 中的 `MY_WXID` 自动识别当前账号在该群的 `groupNickname`，无需在每个群手动硬编码 `group_aliases`。
3. 即使本机存在异常系统代理环境变量（例如无效端口 `:1`），本地 Bridge Core / Windows 驱动 / `BridgeClient` 均已关闭系统代理读取（`trust_env=False`），TypeSafe 外部请求也会自动兜底回退。

---

## 3. 启动 Windows 栈

```powershell
# 环境、依赖与端口体检
.\scripts\win_stack.ps1 doctor

# 启动 windows_sender (5034) 与 bridge_core (18790)
.\scripts\win_stack.ps1 start
.\scripts\win_stack.ps1 status
```

> **状态说明**：若 `Bridge Core` 健康检查返回 `online: false`，表示读端（WeFlow `5031/5032` 或 chatlog `5030`）尚未接入；`windows_sender (5034)` 与 Hermes `weixin_bridge` 插件连接状态（`connected`）不依赖 `online`，但只有读端上线后群消息才会推送到 Hermes。

如需在 **本机 Windows Hermes** 运行：

```powershell
.\scripts\win_stack.ps1 install-hermes-plugin
hermes plugins enable weixin-bridge
hermes gateway run
```

如需让 **Mac / Linux 上的 Hermes 远程接入 Windows Bridge Core**：
- 建议通过 SSH 端口转发或 Tailscale/WireGuard 内网隧道暴露 `18790`（不要直接裸露公网），并将 Hermes `.env` 中的 `WEIXIN_BRIDGE_URL` 指向 Windows Bridge 地址，配置相同的 `WEIXIN_BRIDGE_TOKEN`。

---

## 4. 锁屏、断线与安全性注意事项

- **禁止在锁屏（`Win+L`）或 RDP 最小化/断开下执行桌面 UI 发送**：`windows_sender` 会自动探测到 `DESKTOP_LOCKED` 并安全中止，由 `Bridge Core` 标记为 `FAILED`（不会误发到其他窗口）。建议测试机关闭自动锁屏并使用物理显示器或虚拟显示器/保持激活的交互会话。
- **权限对齐**：确保 Windows 微信客户端与 `windows_sender` 在相同用户权限级别运行（若微信以管理员运行，请勿用普通权限跑 `windows_sender`，否则 UIPI 会拦截键盘输入）。
