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
# 1. 创建 venv 并安装运行依赖 + Windows UIA 依赖
python -m venv .venv
.\.venv\Scripts\pip.exe install fastapi "uvicorn[standard]" pydantic httpx websockets PyYAML python-dotenv uiautomation

# 2. 登录 Windows 微信客户端，并启动 WeFlow（5031/5032）或 chatlog（5030）
# 3. 准备 .env（参考 .env.example），填写 BRIDGE_API_TOKEN、TYPESAFE_API_KEY、MY_WXID、WINDOWS_SENDER_TOKEN
```

---

## 3. 启动 Windows 栈

```powershell
# 环境体检
.\scripts\win_stack.ps1 doctor

# 启动 windows_sender (5034) 与 bridge_core (18790)
.\scripts\win_stack.ps1 start
.\scripts\win_stack.ps1 status
```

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
