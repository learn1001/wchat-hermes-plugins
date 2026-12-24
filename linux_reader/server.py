"""FastAPI loopback HTTP service for linux_reader (127.0.0.1:5037)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from linux_reader.backend import LinuxReadBackend


def create_reader_app(backend: LinuxReadBackend) -> FastAPI:
    """Create the local Linux WeChat 4.x read-only HTTP server."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            backend.close()

    app = FastAPI(title="WeChat Linux Local Reader", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        h = await asyncio.to_thread(backend.health)
        return h.to_dict()

    @app.get("/api/v1/session")
    async def list_sessions(
        keyword: str = "",
        limit: int = Query(default=100, ge=1, le=500),
        format: str = "json",  # noqa: A002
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
        limit: int = Query(default=200, ge=1, le=1000),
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
        talker: str = Query(..., min_length=1),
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
