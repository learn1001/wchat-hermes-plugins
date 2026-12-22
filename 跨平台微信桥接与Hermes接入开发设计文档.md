# 跨平台微信桥接与 Hermes / MCP 接入开发设计文档

> **文档定位**：本文档为 [跨平台微信机器人桥接与Hermes接入开发需求文档.md](file:///Users/borg/Documents/work/hermes/wchat/跨平台微信机器人桥接与Hermes接入开发需求文档.md) 的工程实现设计稿，覆盖整体技术架构、接口契约与安全护栏，并重点细化 **Phase 1（macOS + Bridge Core + Hermes Platform Plugin + TypeSafe 意图门控）** 的可落地设计与 **Phase 2–4** 的演进接口。

---

## 1. 概述与技术选型

### 1.1 设计原则

1. **核心下沉，协议上浮**：所有跨平台共享状态、安全护栏、会话白名单、防串群校验与发送确认状态机均沉淀在 `Bridge Core`；`Hermes Platform Plugin`（一期）和 `WeChat MCP Server`（三期）仅作薄协议适配。
2. **安全第一（Fail-Closed）**：默认拒绝未加白会话；发送前校验目标窗口；发送结果不确定时绝不自动重发；未 `@` 群消息调用 `typesafe` API 超时或异常时默认静默。
3. **复用现有基线**：Phase 1 通过本地适配层对接 macOS 原作者项目（`weflow-api-cli-public` + `WeChatBridge-public`），不重写 SQLite 解密与 UI 自动化底层；不修改 `hermes-agent` 核心源码。

### 1.2 技术栈选型

| 组件 | 选型 | 理由 |
|---|---|---|
| **Bridge Core** | Python 3.11+（FastAPI + uvicorn + Pydantic v2 + httpx + websockets + SQLite） | 与 Hermes 插件同语言栈，模型/协议可共享；FastAPI 原生支持异步 HTTP + WebSocket；SQLite（WAL 模式）零外部依赖持久化游标与发送台账 |
| **Hermes Platform Plugin** | Python 3.11+（实现 `BasePlatformAdapter`） | 直接部署到 `~/.hermes/plugins/weixin-bridge/`，复用 Hermes 会话、记忆、Cron、`send_message` 与工具注册机制 |
| **Intent Gate（群意图门控）** | TypeSafe AI System One REST（`POST https://api.typesafe.ai/v1/systemone`）或 `typesafe-sdk` | 专用 `choice` + `noul` 结构化判决接口，延迟低（~100–500ms），避免通用 LLM 幻觉和自由文本解析开销 |
| **macOS Driver（Phase 0–1）** | Node.js（`weflow-api-cli-public` 5031/5032）+ Swift（`WeChatBridge-public` 5033）+ Python Driver 包装 | 复用 Phase 0 已验证可编译运行的两套开源基线；`WeChatBridge` 通过 `SDKROOT=MacOSX26.5.sdk` 编译 |
| **MCP Server（Phase 3）** | Python `mcp` 官方 SDK（stdio + Streamable HTTP） | 薄封装 Bridge Core REST/WS 接口 |

---

## 2. 工程目录规划

建议在 `/Users/borg/Documents/work/hermes/wchat/` 下组织独立工程（与 `hermes-agent/`、`mac-baseline/` 平级解耦）：

```text
wchat/
├── .env                          # 本地敏感配置（TYPESAFE_API_KEY、BRIDGE_API_TOKEN 等，0600，已 gitignore）
├── .env.example                  # 配置模板
├── .gitignore
├── pyproject.toml
├── 跨平台微信机器人桥接与Hermes接入开发需求文档.md
├── 跨平台微信桥接与Hermes接入开发设计文档.md
├── config/
│   ├── bridge.yaml               # Bridge Core 运行配置（端口、超时、Kill Switch、审计目录）
│   └── sessions.yaml             # 显式会话白名单与映射表（session_id ↔ search_target ↔ window_title）
├── bridge_core/                  # 统一桥接核心（FastAPI + SQLite + 状态机）
│   ├── __init__.py
│   ├── app.py                    # FastAPI / WebSocket 服务入口
│   ├── config.py                 # 配置加载与校验
│   ├── models.py                 # 统一 Pydantic 数据模型
│   ├── store.py                  # SQLite 持久化（游标、去重、发送台账、事件序列）
│   ├── guard.py                  # 白名单、防串群映射校验、Kill Switch、目录白名单
│   ├── send_queue.py             # 全局串行发送队列 + 回流 ACK 状态机
│   ├── event_bus.py              # 规范化事件分发、单调 seq 与 WS 断线补推
│   ├── audit.py                  # 结构化脱敏 JSONL 审计日志
│   └── drivers/
│       ├── base.py               # PlatformDriver 抽象协议
│       ├── synthetic.py          # 合成数据 / Dry-Run Driver（开发与 CI 默认）
│       ├── macos.py              # macOS Driver（对接 WeFlow 5031/5032 + WeChatBridge 5033）
│       ├── windows.py            # Phase 2 预留
│       └── linux.py              # Phase 4 预留
├── hermes_plugin/                # 独立 Hermes Platform Plugin（可软链或复制到 ~/.hermes/plugins/weixin-bridge）
│   └── weixin_bridge/
│       ├── plugin.yaml
│       ├── __init__.py
│       ├── adapter.py            # WeixinBridgeAdapter + register(ctx)
│       ├── bridge_client.py      # 调用 Bridge Core REST / WS 客户端
│       ├── intent_gate.py        # @直通 + TypeSafe AI 意图门控 + 上下文 Ring Buffer
│       └── tools.py              # ctx.register_tool 注册的只读微信查询工具
├── mcp_server/                   # Phase 3 预留：WeChat MCP Server（薄封装 Bridge Core）
├── scripts/
│   ├── mac_baseline_ctl.sh       # 一键启停 weflow / WeChatBridge / bridge_core
│   └── install_hermes_plugin.sh  # 挂载插件到 ~/.hermes/plugins/weixin-bridge
└── tests/
    ├── unit/                     # 游标防重、状态机、白名单、意图门控单元测试
    └── integration/              # 基于合成 v4 DB 的端到端集成测试
```

---

## 3. 统一数据模型与 Bridge Core API 契约

### 3.1 核心数据模型（`bridge_core/models.py`）

```python
from enum import Enum
from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


class ChatType(str, Enum):
    DM = "dm"
    GROUP = "group"


class MessageKind(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    VOICE = "voice"
    VIDEO = "video"
    FILE = "file"
    EMOJI = "emoji"
    LINK = "link"
    REPLY = "reply"
    SYSTEM = "system"
    RECALL = "recall"
    OTHER = "other"


class DeliveryState(str, Enum):
    PENDING = "pending"          # 已入队等待串行槽位
    SENDING = "sending"          # 正在调用底层 Driver 发送
    AWAITING_ACK = "awaiting_ack"# 底层调用返回 OK，等待读端回流确认
    CONFIRMED = "confirmed"      # 已在读端捕获到自发消息落库，确认送达
    UNKNOWN = "unknown"          # 超时/异常未捕获回流；禁止自动重发
    FAILED = "failed"            # 发送前校验失败或底层明确报错未发出


class AccountStatus(BaseModel):
    platform: Literal["macos", "windows", "linux", "synthetic"]
    online: bool
    wxid: str
    display_name: str
    aliases: list[str] = Field(default_factory=list)   # 用于 @ 匹配（微信号、昵称、默认群昵称）
    capabilities: dict[str, bool] = Field(default_factory=dict)
    kill_switch_active: bool = False


class SessionBinding(BaseModel):
    session_id: str                                    # 如 "1234567890@chatroom" / "wxid_xxx"
    chat_type: ChatType
    display_name: str
    search_target: str                                 # 写端用于精确搜索定位的唯一关键词
    expected_window_title: Optional[str] = None        # 发送前窗口标题校验预期值（防串群）
    allow_read: bool = True
    allow_send: bool = False                           # 默认只读，显式开启发送权限
    intent_gate_enabled: bool = True                   # 群消息是否启用意图门控
    intent_threshold: float = 0.85                     # 未 @ 时 should_reply 放行阈值
    group_aliases: list[str] = Field(default_factory=list)  # 该群内机器人群昵称/别名


class NormalizedMessage(BaseModel):
    session_id: str
    chat_type: ChatType
    platform_message_id: str                           # 微信 server_id（无 server_id 时降级 local_id）
    local_id: Optional[int] = None
    sort_seq: int = 0
    timestamp: int                                     # Unix 秒
    sender_id: str
    sender_name: Optional[str] = None
    is_self: bool = False
    kind: MessageKind = MessageKind.TEXT
    content: str
    raw_type: Optional[int] = None
    reply_to_id: Optional[str] = None
    mentions: list[str] = Field(default_factory=list)  # 解析出的被 @ 名称列表
    mention_me: bool = False                           # 是否明确 @ 了当前机器人
    url: Optional[str] = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class BridgeEvent(BaseModel):
    seq: int                                           # Bridge Core 单调递增事件序号
    event_type: Literal["new_message", "delivery_update", "status_change"]
    occurred_at: int
    payload: dict[str, Any]


class SendTextRequest(BaseModel):
    session_id: str
    text: str = Field(min_length=1, max_length=8000)
    idempotency_key: str = Field(min_length=8, max_length=128)
    reply_to_id: Optional[str] = None                  # P0 仅保留字段做审计，桌面端不强制原生引用
    caller: str = "hermes_plugin"


class SendFileRequest(BaseModel):                       # P1 显式独立文件发送契约，禁止路径嗅探
    session_id: str
    file_path: str
    idempotency_key: str = Field(min_length=8, max_length=128)
    caller: str = "hermes_plugin"


class DeliveryRecord(BaseModel):
    delivery_id: str
    idempotency_key: str
    session_id: str
    kind: Literal["text", "file"]
    content_preview: str
    content_hash: str
    state: DeliveryState
    platform_message_id: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    created_at: int
    updated_at: int
```

### 3.2 Bridge Core 本地 HTTP / WebSocket 接口

默认监听 `127.0.0.1:18790`；除 `/v1/health` 外，全部接口强制校验 Header `X-Bridge-Token: $BRIDGE_API_TOKEN`（或 WebSocket Query `?token=...`）。

| 接口 | 方法 | 说明 |
|---|---|---|
| `/v1/health` | `GET` | 健康检查（返回 Bridge、读端、写端连接状态与 `kill_switch` 状态） |
| `/v1/account` | `GET` | 获取当前登录账号信息、`aliases` 与平台能力矩阵 |
| `/v1/sessions` | `GET` | 获取**已加白**会话列表（支持 `keyword`、`limit`） |
| `/v1/sessions/{session_id}/messages` | `GET` | 读取白名单会话历史消息（支持 `limit`、`offset`、`before_ts`、`keyword`） |
| `/v1/sessions/{session_id}/members` | `GET` | 获取群成员与群昵称映射（P1 独立接口，Phase 1 可先从 `chatlab` 缓存提取） |
| `/v1/contacts` | `GET` | 查询联系人（仅返回允许范围内的基础显示信息） |
| `/v1/messages/send-text` | `POST` | 提交纯文本发送任务（入串行队列，立即或等待短 ACK 返回 `DeliveryRecord`） |
| `/v1/messages/send-file` | `POST` | 提交文件发送任务（P1，受文件扩展名与目录白名单限制） |
| `/v1/deliveries/{delivery_id}` | `GET` | 查询发送状态机终态（`confirmed` / `unknown` / `failed`） |
| `/v1/admin/kill-switch` | `POST` | 紧急暂停/恢复所有出站发送（`{"active": true, "reason": "..."}`） |
| `/v1/events` | `WS` | 实时事件流；支持 `?after_seq=<n>` 从 SQLite 事件日志断线重放 |

---

## 4. Bridge Core 核心机制设计

### 4.1 会话白名单与防串群护栏（`guard.py`）

针对 Phase 0 评估出的致命风险——`weflow` 使用稳定 ID（`123456@chatroom`）而 `WeChatBridge` 通过搜索框名称回车切群——建立三层防串群校验：

1. **会话白名单准入**：所有读写与发送请求必须先查 `config/sessions.yaml`；未配置或 `allow_send=false` 时直接返回 `403 FORBIDDEN_SESSION`。
2. **显式映射唯一性校验**：启动加载 `sessions.yaml` 时检查同一 `search_target` 不得映射到多个不同 `session_id`；`send-text` 请求只接受 `session_id`，严禁上层传入自由文本群名。
3. **发送前窗口标题校验（macOS 增强点）**：
   - 切换会话后、粘贴发送前，读取微信主窗口或聊天区域顶部标题（AXUIElement 属性），与 `SessionBinding.expected_window_title`（若未单独配置则回退 `display_name`）比对。
   - **不匹配立即中止发送**，返回 `FAILED`（`error_code="WINDOW_TITLE_MISMATCH"`），绝不执行粘贴和回车。
   - *注*：原版 `WeChatBridge-public` 尚未实现此校验，Phase 1 将对 `WeChatBridge` 的 `/send` 路由增加可选字段 `expectedWindowTitle` 或在 macOS Driver 侧扩展 AX 前置检查，未通过校验禁止发键。

### 4.2 游标持久化与防重启边界重推（`store.py`）

Phase 0 合成冒烟已实测确认 `weflow-api-cli-public`（[messagePushService.ts:453](file:///Users/borg/Documents/work/hermes/mac-baseline/weflow-api-cli-public/src/messagePushService.ts#L453)）在服务重启后首条新消息到达时，会把旧的末条边界消息重新推送一次。为此 `Bridge Core` 在 SQLite 中维护三张核心表：

```sql
CREATE TABLE IF NOT EXISTS session_cursors (
    session_id TEXT PRIMARY KEY,
    last_server_id TEXT NOT NULL DEFAULT '',
    last_sort_seq INTEGER NOT NULL DEFAULT 0,
    last_timestamp INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS seen_messages (
    dedup_key TEXT PRIMARY KEY,     -- "svr:<server_id>" 或 "fallback:<session_id>:<local_id>:<type>"
    session_id TEXT NOT NULL,
    seen_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    platform_message_id TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS event_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
```

**入站过滤流水线**：
1. 非白名单会话消息直接丢弃（可仅记 debug 计数，不入库不推送）。
2. 检查 `dedup_key` 是否已存在于 `seen_messages`（启动时若某会话无游标，先从读端拉取最新 1 条历史消息初始化 `session_cursors` 与 `seen_messages`）。
3. 若消息 `timestamp < cursor.last_timestamp` 或（`timestamp == cursor.last_timestamp` 且 `sort_seq <= cursor.last_sort_seq`）或 `platform_message_id == cursor.last_server_id`，且非撤回（`RECALL`）消息，判定为重启边界重推或旧消息，**直接吞掉不触发下游**。
4. 通过校验后更新 `session_cursors`、写入 `seen_messages` 与 `event_log`，再经 WS 推送。

### 4.3 串行发送队列与回流确认状态机（`send_queue.py`）

```mermaid
stateDiagram-v2
    [*] --> PENDING: "POST /v1/messages/send-text (校验白名单 + 幂等键)"
    PENDING --> FAILED: "Kill Switch 开启 / 队列取消"
    PENDING --> SENDING: "获取全局唯一 UI 发送锁"
    SENDING --> FAILED: "窗口标题校验失败 / Driver 明确返回未发出"
    SENDING --> AWAITING_ACK: "Driver 返回已执行发送动作"
    AWAITING_ACK --> CONFIRMED: "读端 WS 回流匹配到自发消息 (is_self=true 且内容哈希匹配)"
    AWAITING_ACK --> UNKNOWN: "超过 ACK 超时窗口 (默认 15s) 仍未看到落库"
```

- **幂等防重**：相同 `idempotency_key` 再次提交时直接返回已有 `DeliveryRecord`，即使处于 `UNKNOWN` 状态也**绝不二次入队**。
- **自发消息匹配与回环抑制**：
  - 当读端推送 `is_self=True`（即 `sender_id == account.wxid`）的消息时，优先在 `AWAITING_ACK` 队列中按 `(session_id, normalized_content_hash)` 匹配，命中后将对应 `DeliveryRecord` 推进至 `CONFIRMED` 并回填 `platform_message_id`。
  - **所有 `is_self=True` 的消息一律不作为入站用户消息投递给 Hermes**（无论是否由本系统发出），彻底杜绝自发自答死循环。
- **人工接管与 Kill Switch**：调用 `/v1/admin/kill-switch` 激活暂停后，队列中尚未进入 `SENDING` 的消息立刻转 `FAILED(error_code="KILL_SWITCH_ACTIVE")`，新请求直接返回 `503`。

### 4.4 结构化审计日志（`audit.py`）

写入本地独立目录（按天滚动 JSONL），记录字段：`ts`、`event`（`inbound_received` / `intent_gate_decision` / `send_requested` / `send_result` / `kill_switch`）、`session_id`、`sender_id`、`delivery_id`、`decision`、`reason`、`latency_ms`。**脱敏约束**：日志中禁止打印 `TYPESAFE_API_KEY`、`BRIDGE_API_TOKEN` 等凭证；消息正文可按配置截断或仅记前 64 字符摘要。

---

## 5. 群消息意图门控设计（TypeSafe AI System One）

### 5.1 完整决策时序

```mermaid
sequenceDiagram
    participant BC as "Bridge Core"
    participant PL as "Hermes Plugin (Adapter)"
    participant BUF as "群上下文 Ring Buffer"
    participant TS as "TypeSafe API (/v1/systemone)"
    participant HM as "Hermes Gateway Runner"

    BC->>PL: "WS new_message (group, text)"
    PL->>BUF: "无条件追加消息到近期上下文窗口 (N=10)"
    alt "消息命中 @机器人 (mention_me=true 或文本匹配昵称/别名)"
        PL->>HM: "短路直通 handle_message(event, channel_context=近期群聊, reply_expected=True)"
    else "未 @机器人"
        alt "处于同群冷却窗口内 或 文本过短无实质提问(如纯表情)"
            PL-->>PL: "静默忽略并记录 intent_gate=skipped_precheck"
        else "需要意图判定"
            PL->>TS: "POST /v1/systemone (state=身份+群名+上下文+当前消息, questions=intent_action+should_reply)"
            alt "API 超时(2.5s) / 报错 / 解析失败"
                PL-->>PL: "Fail-Closed 静默忽略并记录 intent_gate=error_fail_closed"
            else "choice=='reply_required' && noul>=0.85 && confidence>=0.80"
                PL->>HM: "放行 handle_message(event, channel_context=近期群聊, reply_expected=True)"
            else "未达极度克制阈值"
                PL-->>PL: "静默忽略并记录 intent_gate=rejected_by_policy"
            end
        end
    end
```

### 5.2 `@` 提及识别规则（`intent_gate.py`）

由于微信桌面端本地数据库对 `@` 的存储可能包含群昵称、备注名或 Unicode 窄空格（`\u2005`），按以下优先级判定 `mention_me`：
1. 若读端已结构化解析 `mentions` 且命中 `account.wxid` 或群配置 `group_aliases`，置为 `True`。
2. 否则用正则在消息文本中匹配 `@<名称>(?:\u2005|\s|$|[，。！？：,.!?:])`，候选 `<名称>` 集合取自：`account.display_name`、`account.aliases` 与 `session.group_aliases`（忽略大小写和首尾空白）。
3. 群聊中明确 `@` 了**其他具体成员**且未包含机器人别名时，直接标记 `mentioned_other_only=True`，未 `@` 路径可优先快速过滤（除非后续 `typesafe` 扩展显式允许，默认视为对他人说话）。

### 5.3 TypeSafe AI System One 请求与裁决契约

- **Endpoint**：`POST https://api.typesafe.ai/v1/systemone`
- **Headers**：
  - `Authorization: Bearer ${TYPESAFE_API_KEY}`（来自本地 `wchat/.env`）
  - `Content-Type: application/json`
- **超时设置**：连接超时 `1.0s`，总请求超时 `2.5s`（避免阻塞实时消息队列）。

**请求 Payload 示例**：

```json
{
  "model": "jev-latest",
  "state": {
    "assistant": {
      "names": ["Hermes助手", "小赫"],
      "role": "群内技术与事务AI助手，仅在被明确求助或明确指向自己时才介入，平时保持极度克制不插嘴。"
    },
    "group": {
      "name": "研发测试群",
      "recent_messages": [
        {"sender": "张三", "text": "刚才构建镜像挂了"},
        {"sender": "李四", "text": "我看下 CI 日志"}
      ]
    },
    "current_message": {
      "sender": "张三",
      "text": "谁知道昨天部署报错怎么排查？",
      "explicitly_mentions_others": false
    }
  },
  "questions": {
    "intent_action": {
      "type": "choice",
      "instructions": "判断当前群消息的真实对话对象与意图。没有@机器人时必须极度克制：只有当说话者明确在向AI助手提问、求助或继续刚才与AI的直接对话时才选 reply_required；群友互相交流、自言自语或指向不明均不得选 reply_required。",
      "criteria": {
        "reply_required": "明确向AI助手提问、下达指令，或紧接AI上一轮回复继续追问",
        "human_to_human": "群内人类成员之间的正常对话、讨论或汇报",
        "chitchat_or_ambiguous": "闲聊、感叹、表情、不明确指代谁的随口一问",
        "ignore": "系统提示、刷屏、测试无意义字符或纯转发"
      }
    },
    "should_reply": {
      "type": "noul",
      "instructions": "在没有@机器人的前提下，AI助手是否应该在群里公开回复这条消息？只有非常确定是在问机器人时才答是。"
    }
  }
}
```

**放行裁决公式（极度克制默认阈值）**：

```python
should_trigger = (
    choice_answer.get("choice") == "reply_required"
    and float(choice_answer.get("confidence", 0.0)) >= session_cfg.intent_confidence_min  # 默认 0.80
    and float(noul_answer.get("noul", 0.0)) >= session_cfg.intent_threshold               # 默认 0.85
)
```

- **上下文注入与冷却防刷屏**：
  - 每次群消息（无论是否触发 Hermes）都会写入该群的内存环形缓冲（默认保留最近 10 条 / 10 分钟内消息，重启可从 Bridge Core `GET /messages` 拉取预热）。
  - 放行时，将近期未被处理过的群聊上下文格式化后写入 `MessageEvent.channel_context`（`hermes-agent` 原生字段，见 [gateway/platforms/event.py:123](file:///Users/borg/Documents/work/hermes/hermes-agent/gateway/platforms/event.py#L123)），让 Hermes 在回答时具备上下文但不污染触发消息本身。
  - **未 `@` 冷却机制**：同一群通过未 `@` 意图放行触发一次回答后，可配置短冷却期（如 15 秒内不再对未 `@` 消息调 `typesafe` API，避免连续追问引发多轮刷屏；`@` 触发不受冷却限制）。

---

## 6. Hermes Platform Plugin 设计（独立共存）

### 6.1 与官方 `weixin` 插件的共存边界

| 维度 | 官方 `weixin` 插件（保留） | 本项目 `weixin_bridge` 插件（新增） |
|---|---|---|
| **平台名（`Platform`）** | `weixin` | `weixin_bridge` |
| **插件目录** | `~/.hermes/plugins/weixin` | `~/.hermes/plugins/weixin-bridge` |
| **环境变量前缀** | `WEIXIN_*` | `WEIXIN_BRIDGE_*` |
| **底层通道** | 腾讯官方 iLink Bot API | 本地 `Bridge Core`（HTTP + WS） |
| **会话 Key 隔离** | `agent:main:weixin:...` | `agent:main:weixin_bridge:...` |

两套插件在 Hermes 中完全独立，各自有独立的配置文件、工具集（`weixin_bridge`）与会话存储，互不干扰。

### 6.2 `plugin.yaml` 与 `adapter.py` 核心契约

基于 `hermes-agent` 现有源码接口（[gateway/platforms/base.py](file:///Users/borg/Documents/work/hermes/hermes-agent/gateway/platforms/base.py) 与 [hermes_cli/plugins_context.py](file:///Users/borg/Documents/work/hermes/hermes-agent/hermes_cli/plugins_context.py)）：

- **`plugin.yaml`**：声明 `name: weixin-bridge`、`label: Weixin (Bridge)`、`kind: platform`；`requires_env` 声明 `WEIXIN_BRIDGE_URL`（默认 `http://127.0.0.1:18790`）和 `WEIXIN_BRIDGE_TOKEN`（`password: true`）；`optional_env` 声明 `TYPESAFE_API_KEY`（`password: true`）、`WEIXIN_BRIDGE_HOME_CHANNEL`、`WEIXIN_BRIDGE_ALLOWED_USERS`。
- **`WeixinBridgeAdapter(BasePlatformAdapter)`**：
  - `connect(self, *, is_reconnect: bool = False) -> bool`：建立到 `Bridge Core` `/v1/events?after_seq=<last_seq>` 的异步 WebSocket 长连接任务；重连时保持本地 `last_seq`，由 Bridge Core 补推断线期间事件；调用 `self._mark_connected()`。
  - `disconnect(self) -> None`：优雅取消 WS 监听任务并关闭 HTTP 客户端，调用 `self._mark_disconnected()`。
  - `_on_bridge_message(msg: NormalizedMessage)`：
    - 忽略 `msg.is_self == True`；
    - 群聊先经 `IntentGate.evaluate(msg)`，未通过则仅记日志并写入群上下文缓冲区；
    - 通过后构造 `source = self.build_source(chat_id=msg.session_id, chat_name=..., chat_type=msg.chat_type.value, user_id=msg.sender_id, user_name=msg.sender_name, message_id=msg.platform_message_id)`，再调用 `await self.handle_message(MessageEvent(text=msg.content, message_type=MessageType.TEXT, user_id=msg.sender_id, user_name=msg.sender_name, source=source, message_id=msg.platform_message_id, reply_to_message_id=msg.reply_to_id, channel_context=recent_ctx, reply_expected=True))`。
  - `send(self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata=None) -> SendResult`：
    - 生成确定性 `idempotency_key`（如基于 `turn/message_id + chunk_index + content_hash`）；
    - 调用 `POST /v1/messages/send-text` 并轮询/等待至多 `20s` 确认结果；
    - `CONFIRMED` → `SendResult(success=True, message_id=record.platform_message_id)`；
    - `UNKNOWN` → **关键**：返回 `SendResult(success=False, error="delivery_unknown_not_retried", retryable=False, error_kind="unknown")`，**强制 `retryable=False`**，防止 `BasePlatformAdapter` 自动重试造成群内重复刷屏；
    - `FAILED` → 按错误码决定是否 `retryable`（仅发送前可确定未发出的瞬时错误允许重试）。
  - `get_chat_info(self, chat_id: str) -> dict[str, Any]`：从 Bridge Core `/v1/sessions` 查询会话名与类型（`"dm"` / `"group"`）。
- **`register(ctx)` 入口**：
  - 调用 `ctx.register_platform(name="weixin_bridge", label="Weixin (Bridge)", adapter_factory=WeixinBridgeAdapter, check_fn=..., validate_config=..., cron_deliver_env_var="WEIXIN_BRIDGE_HOME_CHANNEL", standalone_sender_fn=_standalone_send, max_message_length=2000, pii_safe=True, platform_hint=...)`。
  - 调用 `ctx.register_tool(..., toolset="weixin_bridge", default_platforms=("weixin_bridge",), is_async=True)` 注册**只读**微信查询工具，避免与 `send_message` 重复发送：
    - `weixin_bridge_list_sessions`：列出当前白名单会话与最近时间。
    - `weixin_bridge_get_messages`：按 `session_id` 查询历史消息或关键词过滤（Phase 1 工具层实现）。
    - `weixin_bridge_get_group_members`：查询指定白名单群的成员及群昵称。

---

## 7. 平台适配层（`PlatformDriver`）与三端演进设计

### 7.1 `PlatformDriver` 统一契约（`bridge_core/drivers/base.py`）

```python
class PlatformDriver(Protocol):
    name: str
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def get_account_status(self) -> AccountStatus: ...
    async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict]: ...
    async def list_contacts(self, keyword: str = "", limit: int = 100) -> list[dict]: ...
    async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[NormalizedMessage]: ...
    async def get_group_members(self, session_id: str) -> list[dict]: ...
    async def subscribe_events(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None: ...
    async def verify_and_send_text(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        text: str,
    ) -> DriverSendOutcome: ...
```

### 7.2 各端实现规划

| 阶段 | Driver | 底层实现与关键工程点 |
|---|---|---|
| **Phase 0–1** | `MacOSDriver` | **读端**：连接 `weflow-api-cli-public`（`HTTP 5031` + `WS 5032`）；通过 `/api/v1/messages?chatlab=1` 提取群成员映射，通过 WS `subscribe` 只订阅白名单会话。<br>**写端**：连接 `WeChatBridge-public`（`HTTP 5033`，由 `SDKROOT=MacOSX26.5.sdk` 编译）；**需补齐发送前 AX 窗口标题核对**，未核对一致禁止触发粘贴回车。 |
| **Phase 2** | `WindowsDriver` | 在 Windows 原生环境运行本地适配器（参考 `WeBridge` / `WeFlow` / `wechatauto-replica` / `chatlog`），暴露与 `Bridge Core` 兼容的 Driver RPC 或直接作为 Windows 端 Bridge Core 实例运行，验证锁屏、RDP 断开与 UIA 标题校验。 |
| **Phase 3** | `MCP Server` | 在 `Bridge Core` 上封装 `stdio` 与 `Streamable HTTP` MCP 工具集（显式拆分 `wechat_send_text` 与 `wechat_send_file`）。**Hermes 共存规则**：若 Hermes 已启用 `weixin_bridge` Platform Plugin，默认不在 Hermes 中挂载写操作 MCP 工具，防止双通路重发。 |
| **Phase 4** | `LinuxDriver` | 在 Docker + 虚拟桌面（参考 `docker-weixin` / `wechat-selkies` / `wechat-bridge-linux`）内运行官方 Linux 微信客户端并挂载持久化卷与远程 VNC/Web 登录接管页面，通过统一 `PlatformDriver` 接入 `Bridge Core`。 |

---

## 8. 配置示例、安全约束与测试验证计划

### 8.1 配置示例

**`config/bridge.yaml`**：

```yaml
server:
  host: "127.0.0.1"
  port: 18790
  db_path: "./data/bridge.db"
  audit_log_dir: "./logs/audit"

driver:
  type: "synthetic"          # synthetic | macos | windows | linux
  macos:
    weflow_http_url: "http://127.0.0.1:5031"
    weflow_ws_url: "ws://127.0.0.1:5032"
    wechatbridge_url: "http://127.0.0.1:5033"

send_policy:
  ack_timeout_seconds: 15
  ui_send_cooldown_ms: 400
  allow_file_roots: []       # P1 启用 send-file 时必填，默认空禁止一切文件发送
```

**`config/sessions.yaml`**：

```yaml
sessions:
  - session_id: "1234567890@chatroom"
    chat_type: "group"
    display_name: "合成测试群"
    search_target: "合成测试群"
    expected_window_title: "合成测试群"
    allow_read: true
    allow_send: true
    intent_gate_enabled: true
    intent_threshold: 0.85
    group_aliases: ["Hermes助手", "小赫"]
```

**`.env.example`**（实际密钥存于已 gitignore 且权限 `0600` 的 `.env`）：

```env
BRIDGE_API_TOKEN=change_me_to_random_hex
TYPESAFE_API_KEY=
WEIXIN_BRIDGE_URL=http://127.0.0.1:18790
WEIXIN_BRIDGE_TOKEN=change_me_to_random_hex
WEIXIN_BRIDGE_HOME_CHANNEL=
```

### 8.2 测试与验收计划（Phase 1）

1. **单元测试（纯离线 Mock，每次提交必跑）**：
   - `store`：验证 SQLite 游标持久化、重启后首条新消息到达时不重推边界历史消息（针对 Phase 0 实测 `weflow` 缺陷）。
   - `guard`：验证非白名单会话读写/发送拦截、重复 `search_target` 配置拒绝启动、窗口标题不匹配中止发送、Kill Switch 激活拦截。
   - `send_queue`：验证串行互斥执行、相同 `idempotency_key` 幂等返回、`is_self` 回流转 `CONFIRMED`、超时转 `UNKNOWN` 且不重试。
   - `intent_gate`：验证 `@` 别名短路直通、未 `@` 调用 `typesafe` Mock 达阈值放行/未达阈值拦截、`typesafe` 超时/HTTP 500 fail-closed 静默、冷却窗口防刷屏。
2. **合成端到端集成测试（复用 Phase 0 v4 SQLite 脚手架）**：
   - 启动 `weflow-api-cli-public`（合成 DB）+ `Bridge Core`（配合成写端 Mock）+ `IntentGate`（先 Mock 再可选实连 `typesafe` 沙箱测试）。
   - 验证从 DB 写入新群消息 → Bridge Core 去重入库 → IntentGate 判定 → Hermes `WeixinBridgeAdapter` 生成 `MessageEvent` → `send()` 经 Bridge Core 状态机确认的完整闭环。
3. **真机受控验收（仅专用测试群 + 实连 `typesafe` API）**：
   - 连续 20 条群消息测试：含普通群友闲聊（零误触发）、未 `@` 明确求助 AI（正确触发）、`@机器人` 消息（必触发）、人为制造发送超时（`UNKNOWN` 不重发），同时确认官方 `weixin` 插件不受影响。
