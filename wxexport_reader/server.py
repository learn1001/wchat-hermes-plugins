"""FastAPI local loopback HTTP server for wxexport_reader (default 127.0.0.1:5035)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from wxexport_reader.backend import WxExportBackend


def create_reader_app(backend: WxExportBackend) -> FastAPI:
    """Create the read-only local HTTP service implementing the chatlog-compatible API contract."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await asyncio.to_thread(backend.close)

    app = FastAPI(title="WeChat wxexport Local Reader", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        snap = await asyncio.to_thread(backend.health)
        return snap.to_dict()

    @app.get("/api/v1/session")
    async def list_sessions(
        keyword: str = "",
        limit: int = Query(default=100, ge=1, le=500),
        format: str = "json",  # noqa: A002 - chatlog API compatibility
    ) -> dict[str, Any]:
        _ = format
        try:
            items = await asyncio.to_thread(backend.list_sessions, keyword=keyword, limit=limit)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"items": items}

    @app.get("/api/v1/contact")
    async def list_contacts(
        keyword: str = "",
        limit: int = Query(default=100, ge=1, le=500),
        format: str = "json",  # noqa: A002
    ) -> dict[str, Any]:
        _ = format
        try:
            items = await asyncio.to_thread(backend.list_contacts, keyword=keyword, limit=limit)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"items": items}

    @app.get("/api/v1/chatlog")
    async def get_chatlog(
        talker: str = Query(min_length=1),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        format: str = "json",  # noqa: A002
    ) -> dict[str, Any]:
        _ = format
        try:
            items = await asyncio.to_thread(backend.get_chatlog, talker, limit=limit, offset=offset)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"items": items}

    @app.get("/api/v1/chatroom")
    async def get_chatroom(
        keyword: str = "",
        format: str = "json",  # noqa: A002
    ) -> dict[str, Any]:
        _ = format
        try:
            items = await asyncio.to_thread(backend.get_chatroom, keyword=keyword)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"items": items}

    return app
