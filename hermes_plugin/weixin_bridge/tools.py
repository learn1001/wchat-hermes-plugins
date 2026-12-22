"""Read-only WeChat query tools registered on Hermes via ctx.register_tool."""

from __future__ import annotations

import json
from typing import Any, Callable, Optional

from .bridge_client import BridgeClient
from .config_scope import resolve_bridge_connection


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        val = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))


def register_tools(ctx: Any, client_factory: Optional[Callable[[], BridgeClient]] = None) -> None:
    """Register read-only WeChat Bridge query tools scoped to the weixin_bridge platform."""

    def _get_client() -> BridgeClient:
        if client_factory:
            return client_factory()
        url, token = resolve_bridge_connection(ctx=ctx)
        if not url:
            raise ValueError("WEIXIN_BRIDGE_URL is not configured for the active profile")
        return BridgeClient(base_url=url, token=token)

    async def list_sessions_handler(args: dict[str, Any], **_kw: Any) -> str:
        try:
            client = _get_client()
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        try:
            sessions = await client.list_sessions(
                keyword=str(args.get("keyword") or ""),
                limit=_clamp_int(args.get("limit"), 50, 1, 200),
            )
            return json.dumps({"count": len(sessions), "sessions": sessions}, ensure_ascii=False)
        finally:
            await client.aclose()

    async def get_messages_handler(args: dict[str, Any], **_kw: Any) -> str:
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return json.dumps({"error": "session_id is required"}, ensure_ascii=False)
        try:
            client = _get_client()
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        try:
            msgs = await client.get_messages(
                session_id,
                limit=_clamp_int(args.get("limit"), 30, 1, 200),
                offset=_clamp_int(args.get("offset"), 0, 0, 100000),
                keyword=str(args.get("keyword") or ""),
            )
            return json.dumps({"session_id": session_id, "count": len(msgs), "messages": msgs}, ensure_ascii=False)
        finally:
            await client.aclose()

    async def get_group_members_handler(args: dict[str, Any], **_kw: Any) -> str:
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return json.dumps({"error": "session_id is required"}, ensure_ascii=False)
        try:
            client = _get_client()
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        try:
            members = await client.get_group_members(session_id)
            return json.dumps({"session_id": session_id, "count": len(members), "members": members}, ensure_ascii=False)
        finally:
            await client.aclose()

    common_kwargs = {
        "toolset": "weixin_bridge",
        "is_async": True,
        "default_platforms": ("weixin_bridge",),
        "emoji": "💬",
    }

    ctx.register_tool(
        name="weixin_bridge_list_sessions",
        schema={
            "name": "weixin_bridge_list_sessions",
            "description": "List allowlisted personal WeChat DMs and groups exposed by Weixin Bridge.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "Optional display name or session_id filter"},
                    "limit": {"type": "integer", "description": "Max sessions to return (default 50)"},
                },
            },
        },
        handler=list_sessions_handler,
        description="List allowlisted WeChat sessions",
        **common_kwargs,
    )

    ctx.register_tool(
        name="weixin_bridge_get_messages",
        schema={
            "name": "weixin_bridge_get_messages",
            "description": "Query recent or keyword-filtered messages in an allowlisted WeChat session.",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "Allowlisted WeChat session_id"},
                    "limit": {"type": "integer", "description": "Max messages to return (default 30)"},
                    "offset": {"type": "integer", "description": "Pagination offset"},
                    "keyword": {"type": "string", "description": "Optional case-insensitive substring filter"},
                },
                "required": ["session_id"],
            },
        },
        handler=get_messages_handler,
        description="Read history messages from an allowlisted WeChat chat",
        **common_kwargs,
    )

    ctx.register_tool(
        name="weixin_bridge_get_group_members",
        schema={
            "name": "weixin_bridge_get_group_members",
            "description": "List members and group nicknames of an allowlisted WeChat group.",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "Allowlisted group session_id (@chatroom)"},
                },
                "required": ["session_id"],
            },
        },
        handler=get_group_members_handler,
        description="List members in an allowlisted WeChat group",
        **common_kwargs,
    )
