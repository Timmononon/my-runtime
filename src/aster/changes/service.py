"""Run-owned workspace checkpoints and recorded operator decisions."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import tempfile
import threading
import time
from pathlib import Path

from aster.domain import ToolCall, ToolResult
from aster.platform.filesystem import FileLock, windows_path_overflow
from aster.sandbox.paths import local_path, workspace_path
from aster.state import SessionBusy, StateError
from aster.state.store import TERMINAL, dumps, identifier

from .capture import ToolCheckpoints
from .copies import CopyCheckpoints
from .files import checked, preview, read_file, sha
from .filters import contains_secret
from .records import OPERATOR, Records


class _Stale(StateError):
    """The writer proved that it did not publish the target."""


def _publish(path, expected, value):
    """Compare again *after* flushing new bytes. Never replace a late arrival on creation."""
    if value is None:
        if sha(read_file(path, missing_ok=True)) != expected:
            raise _Stale("The file changed after review")
        path.unlink()
        return
    directory = local_path(path.parent)
    short = windows_path_overflow(directory, reserve=28)
    identity = None
    fd, name = tempfile.mkstemp(dir=directory, prefix="." if short else ".aster-review-",
                                suffix="" if short else ".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            identity = os.fstat(handle.fileno())
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        if (not os.path.samestat(identity, local_path(Path(name)).lstat())
                or read_file(Path(name)) != value
                or sha(read_file(path, missing_ok=True)) != expected):
            raise _Stale("The file changed after review")
        if expected is not None:
            os.replace(name, path)
        elif os.name == "nt":
            os.rename(name, path)  # Windows rename refuses an existing destination.
        else:
            os.link(name, path)
    finally:
        # The path may have been replaced while the temporary file was open.
        with contextlib.suppress(OSError):
            if identity and os.path.samestat(identity, local_path(Path(name)).lstat()):
                Path(name).unlink()


def _expected(row):
    return row["before_sha"] if row["action"] == "apply" else row["after_sha"]


class ChangeService(ToolCheckpoints, CopyCheckpoints):
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.store = coordinator.store
        self.records = Records(coordinator)

    def recorded_runs(self, session_id: str) -> list[str]:
        with self.store._lock:
            return [row[0] for row in self.store.connection.execute(
                "SELECT id FROM runs WHERE session_id=? AND (EXISTS "
                "(SELECT 1 FROM workspace_changes c WHERE c.run_id=runs.id) OR EXISTS "
                "(SELECT 1 FROM workspace_change_notes n WHERE n.run_id=runs.id)) "
                "ORDER BY created_at,id", (session_id,))]

    def has_record(self, run_id: str) -> bool:
        with self.store._lock:
            return self.store.connection.execute(
                "SELECT 1 FROM workspace_changes WHERE run_id=? UNION ALL "
                "SELECT 1 FROM workspace_change_notes WHERE run_id=? LIMIT 1", (run_id, run_id)
            ).fetchone() is not None

    def _titles(self, run):
        from aster.tasks.evidence import safe_text
        with self.store._lock:
            rows = self.store.connection.execute(
                "SELECT w.id,w.title FROM local_task_workers w "
                "JOIN local_task_tickets t ON w.ticket_id=t.id "
                "JOIN local_task_bindings b ON w.session_id=b.session_id "
                "JOIN sessions s ON w.session_id=s.id "
                "LEFT JOIN session_lifecycle l ON s.id=l.session_id "
                "WHERE t.parent_run_id=? AND t.source_session_id=? AND t.origin='subagent' "
                "AND NOT b.retired AND l.deleted_at IS NULL",
                (run["id"], run["session_id"])).fetchall()
        return {worker_id: safe_text(title, 80) for worker_id, title in rows
                if not contains_secret(title.encode("utf-8"))}

    def _idle(self, run, *, dispatch=False):
        sid = run["session_id"]
        if run["status"] not in TERMINAL or run["status"] == "needs_reconciliation":
            return False
        if self.store.has_unresolved(sid, include_live_dispatches=not dispatch):
            return False
        if self.coordinator._closed or (self.store.lineage(sid) or {}).get("closed_at"):
            return False
        session = self.store.get_session(sid)
        if session["deleted_at"] or session["archived_at"]:
            return False
        with self.store._lock:
            # A different session may also own this exact checkout. Never undo beneath it.
            return self.store.connection.execute(
                "SELECT 1 FROM runs r JOIN sessions s ON r.session_id=s.id WHERE "
                "r.status IN ('queued','running','waiting_input','waiting_approval','cancelling') "
                "AND (s.id=? OR s.cwd=? COLLATE NOCASE) LIMIT 1", (sid, session["cwd"]),
            ).fetchone() is None

    def _view(self, run_id):
        run = self.store.get_run(run_id)
        policy = self.coordinator.sandbox_for_changes(run_id)
        records, warnings = self.records.metadata(run_id)
        titles = self._titles(run) if any(row["worker_id"] for row in records) else {}
        visible, values, workers = {}, [], {}
        writable = policy.mode == "workspace-write" and self._idle(run)
        hidden = False
        for row in records:
            target = Path(row["path"])
            try:
                label = checked(target, policy, write=False)
            except (OSError, ValueError):
                hidden = True
                continue
            state = row["state"]
            if state == "ready" and not writable:
                state = "blocked"
            if state == "ready":
                try:
                    checked(target, policy, write=True)
                    if row["action"] == "apply":
                        worker = row["worker_id"]
                        if worker not in workers:
                            workers[worker] = self._worker(run_id, worker, "sealed")[1]
                        checked(target, workers[worker], write=True)
                    if sha(read_file(target, missing_ok=True)) != _expected(row):
                        state = "conflict"
                except (OSError, KeyError, ValueError, StateError):
                    state = "blocked"
            visible[row["id"]] = row
            kind = ("added" if row["before_sha"] is None else
                    "deleted" if row["after_sha"] is None else "modified")
            item = {"id": row["id"], "path": label, "kind": kind, "action": row["action"], "state": state,
                    "before_size": row["before_size"], "after_size": row["after_size"]}
            if row["worker_id"]:
                item["worker_id"] = row["worker_id"]
                if title := titles.get(row["worker_id"]):
                    item["worker_title"] = title
            values.append(item)
        if hidden:
            warnings.append("部分文件已不在当前授权范围内或路径发生变化，已隐藏。")
        if not writable and any(r["state"] == "ready" for r in records):
            warnings.append("请在工作区可写、相关操作已结束且没有待核验结果时再应用或恢复。")
        # Bind a human decision to the reviewed bytes and owners, including empty files and deletions.
        version = dumps([run_id, values, [
            (r["path"], r["before_sha"], r["after_sha"]) for r in visible.values()
        ]])
        result = {"run_id": run_id, "changes": values, "warnings": warnings,
                  "revision": hashlib.sha256(version.encode()).hexdigest()}
        return result, visible, policy

    def list_changes(self, run_id):
        return self._view(run_id)[0]

    def detail(self, run_id, change_id):
        result, rows, policy = self._view(run_id)
        item = next((v for v in result["changes"] if v["id"] == change_id), None)
        if not item:
            raise KeyError("change")
        row = rows[change_id]
        body = preview(item["path"], *self.records.content(row))
        if self.coordinator.sandbox_for_changes(run_id) != policy:
            raise PermissionError
        checked(Path(row["path"]), policy, write=False)
        return {**item, "revision": result["revision"], **body}

    async def decide(self, run_id: str, action: str, revision: str, change_ids: list[str]):
        """One human writer. Drain disk work before releasing the coordinator's session gate."""
        sid = self.store.get_run(run_id)["session_id"]
        gate = self.coordinator._session_gates.setdefault(sid, asyncio.Lock())
        if gate.locked() or self.coordinator._closed:
            raise SessionBusy("The session is busy")
        async with gate:
            stop = threading.Event()
            job = asyncio.create_task(asyncio.to_thread(
                self._decide, run_id, action, revision, change_ids, stop))
            self.coordinator._session_tool_tasks.add(job)
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                stop.set()
                await asyncio.gather(job, return_exceptions=True)
                raise
            finally:
                self.coordinator._session_tool_tasks.discard(job)

    def _decide(self, run_id, action, revision, change_ids, stop):
        if action not in OPERATOR or not change_ids or len(set(change_ids)) != len(change_ids):
            raise ValueError("Choose distinct changes for one operation")
        with self.records.operator_lock():
            view, entries, policy = self._view(run_id)
            if revision != view["revision"]:
                raise StateError("The reviewed changes have expired")
            if policy.mode != "workspace-write":
                raise PermissionError
            ready = {v["id"] for v in view["changes"] if v["action"] == action and v["state"] == "ready"}
            if not ready.issuperset(change_ids):
                raise StateError("Only current, conflict-free changes can be selected")
            rows = sorted((entries[k] for k in change_ids), key=lambda r: Path(r["path"]))
            if len({Path(r["path"]) for r in rows}) != len(rows):
                raise StateError("Choose one proposal per file")
            run = self.store.get_run(run_id)
            if not self._idle(run) or stop.is_set():
                raise SessionBusy("The workspace is busy")
            # Operator-only ledger entry, like an independent hook. No model message, replay or budget use.
            call = ToolCall(identifier("operator"), OPERATOR[action],
                            {"revision": revision, "change_ids": change_ids})
            execution = self.store.prepare_tool(run["session_id"], run_id, call, risk="write", replay_safe=False)
            self._execute(execution["id"], run, rows, action, policy, stop)
            return self.list_changes(run_id)

    def _execute(self, eid, run, rows, action, policy, stop):
        completed = 0
        attempting = False
        try:
            with self.store.tool_dispatch(eid), contextlib.ExitStack() as locks:
                # Same stable sidecars and ordering as ordinary file tools. Preflight *all*
                # selected rows before publishing any, then repeat the checks at each write.
                for row in rows:
                    target = Path(row["path"])
                    lock = target.parent / f".{target.name}.aster.lock"
                    checked(target, policy, write=True)
                    workspace_path(policy, str(lock), policy.workspace, write=True, must_exist=False)
                    locks.enter_context(FileLock(lock, timeout=0.5))
                    self.records.content(row)
                    if stop.is_set() or sha(read_file(target, missing_ok=True)) != _expected(row):
                        raise StateError("The reviewed file has changed")
                for row in rows:
                    if stop.is_set() or not self._idle(run, dispatch=True):
                        raise SessionBusy("Action cancelled or workspace busy")
                    target = Path(row["path"])
                    if self.coordinator.sandbox_for_changes(run["id"]) != policy:
                        raise PermissionError
                    checked(target, policy, write=True)
                    if action == "apply":
                        worker_policy = self._worker(run["id"], row["worker_id"], "sealed", authorized=True)[1]
                        checked(target, worker_policy, write=True)
                    old, new = self.records.content(row)
                    with self.store.transaction() as db:
                        reserved = db.execute(
                            "UPDATE workspace_changes SET state='unknown',execution_id=?,updated_at=? "
                            "WHERE id=? AND run_id=? AND state='ready' AND action=? AND path=? "
                            "AND before_sha IS ? AND after_sha IS ?",
                            (eid, time.time(), row["id"], run["id"], action, str(target),
                             row["before_sha"], row["after_sha"]),
                        )
                        if not reserved.rowcount:
                            raise StateError("The selected change was already handled")
                    attempting = True
                    try:
                        _publish(target, _expected(row), new if action == "apply" else old)
                    except _Stale:
                        with self.store.transaction() as db:
                            db.execute("UPDATE workspace_changes SET state='ready',execution_id=NULL "
                                       "WHERE id=? AND execution_id=?", (row["id"], eid))
                        attempting = False
                        raise
                    with self.store.transaction() as db:
                        db.execute("UPDATE workspace_changes SET state=?,updated_at=? WHERE id=? AND execution_id=?",
                                   ("applied" if action == "apply" else "restored", time.time(), row["id"], eid))
                        if action == "apply":
                            self.records.add(db, run["id"], target, old, new, worker_id=row["worker_id"])
                    attempting = False
                    completed += 1
        except Exception as exc:
            # Anything between reservation and acknowledgement might have taken effect.
            outcome = "unknown" if attempting else "known" if completed else "not_executed"
            self.store.commit_tool(eid, ToolResult(
                "File operation interrupted. Inspect the recorded changes.", True,
                "io", outcome, data={"completed": completed}))
            if isinstance(exc, PermissionError) and not attempting:
                raise
            raise StateError("Review interrupted. Verify the files before continuing.") from None
        self.store.commit_tool(eid, ToolResult("Reviewed files updated.", data={"completed": completed}))
