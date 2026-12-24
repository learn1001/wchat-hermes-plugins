# Linux 端微信 Bridge + Hermes 部署与联调指南（Phase 4）

本文档介绍如何在 Linux 上运行个人微信 4.x 桥接栈并接入 Hermes Agent，支持两种形态：
1. **原生 Linux X11 桌面**（Ubuntu / Debian / Arch 运行官方 Linux 微信 4.x）
2. **容器化无头部署（推荐独立服务器）**：使用 `lscr.io/linuxserver/weixin`（内置 X11/Selkies Web 远程扫码登录界面）+ 持久化卷

> **无外部仓库依赖**：`linux_sender`、`linux_reader`、`LinuxDriver` 和 `Bridge Core` 全部内置于本仓库中；读端复用与 Windows 4.x 相同的 `PlainSQLiteReader`（支持 `zstd` 与 `chat_room.ext_buffer` protobuf 动态群昵称）。

---

## 1. 整体架构与端口

```text
微信 4.x（Linux X11 或 linuxserver/weixin 容器）
  ├─ 读链路：db_storage/*.db (+WAL) → linux_reader (127.0.0.1:5037) ─┐
  │                                                                   ▼
  │                                                            Bridge Core (127.0.0.1:18790) ◄──► Hermes weixin_bridge
  └─ 写链路：X11 窗口 ◄── linux_sender (127.0.0.1:5036) ◄─────────────┘
             (xdotool + xprop + xclip + Header OCR + 独立窗口直发)
```

| 服务 | 默认监听 | 职责 |
| --- | --- | --- |
| `linux_reader` | `127.0.0.1:5037` | 本地只读 HTTP 读端，兼容 `chatlog` 契约，支持明文镜像、外部解密命令与 `sqlcipher` 密钥三种模式 |
| `linux_sender` | `127.0.0.1:5036` | 本地 X11 写端，含进程归属校验、前景激活复核、WID 钉死、独立窗口自动弹出与优先直发、焦点/剪贴板恢复 |
| `bridge_core` | `127.0.0.1:18790` | 统一 REST/WS、SQLite WAL 游标与去重、白名单、串行发送队列、ACK 状态机、Kill Switch |

---

## 2. 系统依赖安装

### 2.1 X11 自动化与本地 OCR 工具（Debian / Ubuntu）

```bash
sudo apt-get update
sudo apt-get install -y \
  xdotool x11-utils xclip imagemagick \
  tesseract-ocr tesseract-ocr-chi-sim \
  xprintidle sqlcipher
```

> 可选：如需更高中文标题栏 OCR 精度，可在虚拟环境中额外安装 `rapidocr-onnxruntime`（`uv pip install -e ".[linux-ocr]"`）。

### 2.2 Python 虚拟环境

```bash
cd wchat-hermes-plugins
uv venv .venv
uv pip install --python .venv/bin/python -e ".[linux]"
```

---

## 3. 微信客户端部署（二选一）

### 方式 A（推荐 · 服务器独立运行）：Docker `linuxserver/weixin`

```bash
docker compose -f docker/docker-compose.linux.yml up -d
```

1. 在浏览器打开 `http://127.0.0.1:3000`（或经 SSH 端口转发访问 `3000/3001`）进入 Selkies Web 桌面，扫码登录机器人微信号；
2. 持久化微信数据位于 `./data/linux-weixin/Documents/xwechat_files/<wxid>/`；
3. 容器内 X11 `DISPLAY` 默认为 `:1`（可在容器内执行 `python -m linux_sender` 或共享 X11 socket 挂载 `/tmp/.X11-unix`）。

### 方式 B：原生 Linux X11 桌面

1. 安装并登录官方 Linux 微信 4.x（需运行在 X11 会话或 XWayland 下，确认 `echo $DISPLAY` 非空）；
2. 数据目录通常在 `~/Documents/xwechat_files/<wxid>/` 或 `~/.local/share/xwechat_files/<wxid>/`。

---

## 4. 配置 `.env` 与 `sessions.yaml`

复制模板：

```bash
cp .env.example .env
```

关键环境变量：

```dotenv
BRIDGE_API_TOKEN=<随机十六进制密钥>
TYPESAFE_API_KEY=<你的 TypeSafe API Key>
WEIXIN_BRIDGE_URL=http://127.0.0.1:18790
WEIXIN_BRIDGE_TOKEN=<与 BRIDGE_API_TOKEN 相同>
MY_WXID=wxid_your_bot

# Linux 读端（三选一）
WCHAT_LINUX_READ_BACKEND=linux_reader
LINUX_READER_HTTP_URL=http://127.0.0.1:5037
# 模式 1：已有解密明文目录（含 db_storage/message/message_0.db）
LINUX_READER_PLAIN_DIR=
# 模式 2：配置外部解密命令（支持 {src_root} {plain_dir} {keys_file} 占位符）
# 例如调用 extract-wechat-messages-linux / wechat_decrypt_go / wxkit
LINUX_READER_WECHAT_ROOT=
LINUX_READER_DECRYPT_CMD=
# 模式 3：配合 keys.json 使用 sqlcipher CLI 自动按 WAL 变化增量解密（只读源库）
LINUX_READER_KEYS_FILE=

# Linux X11 写端
LINUX_SENDER_URL=http://127.0.0.1:5036
LINUX_SENDER_TOKEN=<随机密钥，建议必填>
LINUX_SENDER_DISPLAY=:0
LINUX_SENDER_AUTO_PREPARE=true
LINUX_SENDER_DETACHED_ONLY=false
LINUX_SENDER_IDLE_THRESHOLD_MS=0
LINUX_SENDER_RESTORE_FOCUS=true
LINUX_SENDER_RESTORE_CLIPBOARD=true
```

> 若使用独立桌面（而非容器无头环境），可将 `LINUX_SENDER_IDLE_THRESHOLD_MS` 设为 `1200`，在检测到你正在操作键鼠时自动暂缓发送。

---

## 5. 体检、启动与联调

```bash
chmod +x scripts/linux_stack.sh

# 1. 环境体检
./scripts/linux_stack.sh doctor

# 2. 启动 linux_reader (5037) + linux_sender (5036) + bridge_core (18790)
./scripts/linux_stack.sh start

# 3. 发现群 @chatroom ID 并写入 config/sessions.yaml
./scripts/linux_stack.sh discover-groups

# 4. 冒烟测试发送（验证独立窗口/标题校验与自回声 confirmed）
./scripts/linux_stack.sh test-send "你的群ID@chatroom" "Linux Bridge 冒烟测试"

# 5. 安装 Hermes 插件并启动网关
./scripts/linux_stack.sh install-hermes-plugin
hermes gateway run
```

---

## 6. 常见排查

| 现象 / 错误 | 原因 | 处理方式 |
| --- | --- | --- |
| `5037/health` 返回 `DATA_DIR_NOT_FOUND` 或 `DECRYPT_OR_KEY_ERROR` | 未配置 `LINUX_READER_PLAIN_DIR` / `LINUX_READER_DECRYPT_CMD` / `LINUX_READER_KEYS_FILE`，或 `message_0.db` 仍为密文 | 确认已导出解密目录或有效 4.x `keys.json` 并安装 `sqlcipher` |
| `5036/health` 返回 `desktop_locked: true` | `DISPLAY` 不可达或锁屏程序处于激活状态 | 检查 `LINUX_SENDER_DISPLAY`（如 `:0` / `:1`）、`xhost +local:` 权限与锁屏状态 |
| 发送返回 `503 WECHAT_FOREGROUND_FAILED` | `xdotool windowactivate` 未能将目标 WID 切到前景 | 检查窗口管理器焦点保护策略（Focus Stealing Prevention），在容器/专用桌面中建议关闭焦点抢占拦截 |
| 发送返回 `422 WINDOW_TITLE_UNVERIFIABLE` | 主窗口模式下缺少截图或 OCR 工具 | 安装 `imagemagick`（`import`）与 `tesseract-ocr` + `tesseract-ocr-chi-sim`（或 `rapidocr-onnxruntime`），或保持目标群在独立窗口中打开 |
