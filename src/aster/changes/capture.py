"""Checkpoints for approved tools, never an extra tool invocation or a replay."""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path

from aster.domain import ToolContext, ToolResult
from aster.sandbox.policy import SandboxPolicy
from aster.state import StateError

from .files import Tree, checked, difference, read_file, scan, sha
from .filters import MAX_FILE_BYTES, contains_secret
from .records import QuotaError, Records

_SKIP = (OSError, ValueError, StateError, sqlite3.Error)


@dataclass(frozen=True)
class Capture:
    run_id: str
    worker_id: str | None
    policy: SandboxPolicy
    execution: str

    @property
    def pending(self):
        return f"incomplete/{self.execution}"


def _scope(ctx: ToolContext) -> Capture | None:
    sandbox = ctx.services.get("sandbox")
    execution = ctx.services.get("tool_execution_id")
    if not execution or not sandbox or sandbox.mode == "read-only":
        return None
    binding = ctx.services.get("task_binding") or {}
    if binding.get("workspace_strategy") == "isolated":
        # Isolated proposals are computed once from a sealed copy, not individual tools.
        return None
    owner = binding.get("parent_run_id") if binding else ctx.run_id
    if not owner or binding and binding.get("role") != "worker":
        return None
    if not sandbox.restricted:
        sandbox = replace(sandbox, mode="workspace-write", network_access=False)
    return Capture(owner, binding.get("worker_id"), sandbox, execution)


class ToolCheckpoints:
    records: Records

    @contextlib.contextmanager
    def file_checkpoint(self, ctx, path: Path, expected: str | None, content: bytes):
        """Called under FileTool's writer lock after validation. Never supply authority."""
        scope = _scope(ctx)
        if not scope:
            yield None
            return
        try:
            checked(path, scope.policy, write=True)
            if len(content) > MAX_FILE_BYTES or contains_secret(content):
                raise PermissionError
            old = read_file(path, missing_ok=True)
            if sha(old) != expected:
                raise StateError("The file was changed during checkpoint preparation")
            with self.records.store.transaction() as db:
                self.records.note(db, scope.run_id, scope.pending)
                db.execute("INSERT INTO workspace_change_stage VALUES(?,?,?,?,?)",
                           (scope.run_id, scope.execution, str(path), old, sha(content)))
                self.records.budget(db, scope.run_id)
        except _SKIP:
            self.records.warn(scope.run_id, "partial")
            yield None
            return
        written = False

        def acknowledge():
            nonlocal written
            written = True

        yield acknowledge
        # Should persistence be interrupted, retain the private preimage and durable
        # warning. Do not turn a successful file write into a replayable failure.
        try:
            with self.records.store.transaction() as db:
                if written:
                    self.records.add(db, scope.run_id, path, old, content, worker_id=scope.worker_id)
                db.execute("DELETE FROM workspace_change_stage WHERE execution_id=?", (scope.execution,))
                self._complete(db, scope)
        except QuotaError:
            with self.records.store.transaction() as db:
                db.execute("DELETE FROM workspace_change_stage WHERE execution_id=?", (scope.execution,))
                self.records.note(db, scope.run_id, "partial")
        except _SKIP:
            pass  # The pending note survives a failed commit.

    def _complete(self, db, scope: Capture):
        db.execute("DELETE FROM workspace_change_notes WHERE run_id=? AND code=?",
                   (scope.run_id, scope.pending))
        self.records.budget(db, scope.run_id)

    def extracted(self, ctx, created: list[tuple[Path, str | None]]):
        """Archive extraction creates new files exclusively. Only claim verified writes."""
        scope = _scope(ctx)
        if not scope or not created:
            return
        tree = Tree()
        partial = False
        for path, digest in created:
            try:
                checked(path, scope.policy, write=True)
                content = read_file(path)
                if digest != sha(content):
                    raise PermissionError
                tree.add(path, content)
            except _SKIP:
                partial = True
        try:
            with self.records.store.transaction() as db:
                for path, value in tree.files.items():
                    self.records.add(db, scope.run_id, path, None, value, worker_id=scope.worker_id)
                if partial:
                    self.records.note(db, scope.run_id, "partial")
                self.records.budget(db, scope.run_id)
        except _SKIP:
            self.records.warn(scope.run_id, "partial")

    def _command_end(self, ctx, scope: Capture, before: Tree | None, outcome):
        try:
            if outcome == "not_executed":
                after = None
            elif outcome != "known" or before is None:
                raise ValueError
            else:
                if guard := ctx.services.get("sandbox_guard"):
                    guard()
                after = scan(scope.policy, cancel=ctx.cancel)
            with self.records.store.transaction() as db:
                if after is not None:
                    for path, old, value in difference(before, after):
                        self.records.add(db, scope.run_id, path, old, value, worker_id=scope.worker_id)
                        self.records.note(db, scope.run_id, "command")
                    if before.skipped or after.skipped:
                        self.records.note(db, scope.run_id, "partial")
                self._complete(db, scope)
        except _SKIP:
            self.records.warn(scope.run_id, "partial")

    async def command(self, ctx, invoke):
        scope = _scope(ctx)
        if not scope:
            return await invoke()
        # Unchanged files are only held in memory, never saved in the checkpoint store.
        self.records.warn(scope.run_id, scope.pending)
        try:
            before = await asyncio.to_thread(scan, scope.policy, cancel=ctx.cancel)
        except _SKIP:
            before = None
        if ctx.cancel.is_set():
            result = ToolResult("Cancelled before command dispatch", True, "cancelled", "not_executed")
        else:
            result = await invoke()
        with contextlib.suppress(*_SKIP):
            await asyncio.to_thread(self._command_end, ctx, scope, before, result.outcome)
        return result
