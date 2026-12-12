"""Authenticated operator review of local workspace changes."""
from __future__ import annotations

import asyncio
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from aster.changes.records import MAX_ROWS
from aster.state import StateError


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    change_ids: list[Annotated[str, Field(pattern=r"^change_[0-9a-f]{32}$")]] = Field(
        min_length=1, max_length=MAX_ROWS)


async def _checked(operation):
    try:
        return await operation
    except PermissionError:
        raise HTTPException(403, "当前权限不允许查看或修改这些文件。") from None
    except (ValueError, StateError, OSError, sqlite3.Error):
        raise HTTPException(409, "文件、授权或执行状态已变更。请刷新并核对结果，不要自动重试。") from None


def create_changes_router(coordinator):
    router = APIRouter(prefix="/runs/{run_id}/changes")

    @router.get("")
    async def list_changes(run_id: str):
        return await _checked(asyncio.to_thread(coordinator.changes.list_changes, run_id))

    @router.get("/{change_id}")
    async def detail(run_id: str, change_id: str):
        return await _checked(asyncio.to_thread(coordinator.changes.detail, run_id, change_id))

    @router.post("/{action}")
    async def decide(run_id: str, action: Literal["apply", "restore"], decision: Decision):
        return await _checked(coordinator.changes.decide(run_id, action, decision.revision, decision.change_ids))

    return router
