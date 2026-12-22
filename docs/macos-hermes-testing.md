# macOS 本机 Hermes 微信群聊联调指南

## 1. 当前已就绪的组件

- **Bridge Core**（`http://127.0.0.1:18790`）：负责白名单准入、游标防重（已修复 `weflow` 重启边界消息重推）、串行发送队列与回流 ACK 状态机。
- **增强版 `WeChatBridge`**（`.build/WeChatBridge`，端口 `5033`）：新增 `/health` 与 `expectedWindowTitle` 发送前 AX 窗口文本核对，不匹配即中止发送（`WINDOW_TITLE_MISMATCH`），不修改 `mac-baseline` 原仓库。
- **Hermes Platform Plugin**（`weixin-bridge`，支持自动探测当前 Hermes Home，已安装至本机活跃 Hermes Home）：独立注册 `weixin_bridge` 平台（与官方 `weixin` iLink 插件共存），集成 `@` 直通 + TypeSafe AI（`POST https://api.typesafe.ai/v1/systemone`）群意图门控与只读查询工具。

> **说明**：当前机器已初始化的 Hermes 环境位于 `/private/tmp/hermes-start-smoke-home`（可通过 `./scripts/mac_stack.sh hermes ...` 自动附带正确的 `HERMES_HOME` 与 `HERMES_RUNTIME_DIR`）；若日后新初始化持久化的 `~/.hermes`，重跑一次 `./scripts/install_hermes_plugin.sh` 并将 `WEIXIN_BRIDGE_URL` / `WEIXIN_BRIDGE_TOKEN` / `TYPESAFE_API_KEY` 写入 `~/.hermes/.env` 即可。

---

## 2. 接入真实微信前的用户侧准备（一次性）

1. **登录微信 Mac 客户端**，并建立或准备一个**专用测试群**（建议只放你自己与测试号）。
2. **配置 `weflow-api-cli-public/.env`**：
   ```bash
   cp ../mac-baseline/weflow-api-cli-public/.env.example ../mac-baseline/weflow-api-cli-public/.env
   ```
   填写 `DB_PATH`（`$HOME/Library/Containers/com.tencent.xWeChat/Data/Documents/xwechat_files`）、`DECRYPT_KEY`（64 位十六进制密钥）和 `MY_WXID`。
3. **同步本机账号信息到 `wchat/.env`**：
   - `MY_WXID`：与 `weflow` 的 `MY_WXID` 一致
   - `WEIXIN_BRIDGE_BOT_NAME`：机器人在微信里的昵称（如 `Hermes助手`）
   - `WEIXIN_BRIDGE_BOT_ALIASES`：逗号分隔别名（如 `小赫,Hermes`）
4. **授予辅助功能权限**：在 **系统设置 → 隐私与安全性 → 辅助功能** 中允许终端 / `.build/WeChatBridge` 控制电脑，确保桌面处于登录亮屏状态。

---

## 3. 启动链路与加白测试群

```bash
# 1. 检查环境
./scripts/mac_stack.sh doctor

# 2. 启动 weflow (5031/5032) + WeChatBridge (5033) + Bridge Core (18790)
./scripts/mac_stack.sh start
./scripts/mac_stack.sh status

# 3. 查出测试群 session_id（xxx@chatroom）
./scripts/mac_stack.sh discover-groups 测试
```

将查到的群添加到 [config/sessions.yaml](../config/sessions.yaml)（确保 `search_target` 和 `expected_window_title` 与微信窗口显示名称一致，且 `allow_read: true`、`allow_send: true`），然后重启栈与 Hermes Gateway：

```bash
./scripts/mac_stack.sh stop && ./scripts/mac_stack.sh start
./scripts/mac_stack.sh hermes gateway status
./scripts/mac_stack.sh hermes gateway run   # 或通过系统服务重启 gateway
```

---

## 4. 四类群聊验收场景

1. **普通群友闲聊（未 `@`）**：在测试群发送 `中午吃什么？` → 预期 `intent_gate=rejected`，**静默不回复**。
2. **未 `@` 明确向 AI 求助**：例如发送 `小赫，能再把刚才那个启动命令发一遍吗？` → `TypeSafe` 判定 `choice == "reply_required"` 且 `noul >= 0.80` → **触发 Hermes 回复**并写入近期上下文。
3. **`@机器人`（含微信窄空格 `\u2005`）**：例如 `@Hermes助手 今天进度如何` → 短路直通不依赖 `TypeSafe` → **必触发回复**，并由 `Bridge Core` 等待自发消息回流后标记 `confirmed`。
4. **安全护栏验证**：
   - 将 `sessions.yaml` 的 `expected_window_title` 故意改错或执行 Kill Switch：
     ```bash
     curl -X POST http://127.0.0.1:18790/v1/admin/kill-switch \
       -H "X-Bridge-Token: $BRIDGE_API_TOKEN" \
       -H "Content-Type: application/json" \
       -d '{"active":true,"reason":"drill"}'
     ```
     预期中止发送且不误发、不重复发送。
