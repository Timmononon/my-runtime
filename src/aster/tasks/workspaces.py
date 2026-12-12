"""Bounded, offline project copies for supervised writers.

An assignment owns one directory. This module never switches a checkout,
runs git, creates links, or writes results back to the project. Only the
separate change-review service can apply a sealed proposal.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import threading
from contextlib import contextmanager
from functools import cache
from pathlib import Path

from aster.changes.files import read_file, sha
from aster.changes.filters import MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, contains_secret, protected_path
from aster.sandbox.paths import local_path, validate_name, workspace_path
from aster.sandbox.policy import SandboxPolicy, cap_sandbox
from aster.state.store import StateError, dumps

COPY_ERRORS = {
    "copy_limit": ("独立副本超过限制。请缩小项目范围，将大型数据放到工作区外并单独授权只读。"
                   f"最多 {MAX_FILES} 个文件，单文件 {MAX_FILE_BYTES // 2**20} MiB，"
                   f"合计 {MAX_TOTAL_BYTES // 2**20} MiB。"),
    "copy_inputs": "必查文件未复制，可能属于受保护、受限或不存在的文件。请核对路径和目录授权。",
    "copy_unavailable": "未能验证独立副本。请检查项目、沙箱权限及磁盘空间。",
    "copy_interrupted": "独立副本未完成核验，不能应用到原项目。",
}


class CopyError(StateError):
    """A bounded public category, never a file name, configuration or OS error."""


def copy_root(binding):
    ticket, worker = binding["ticket_id"], binding["worker_id"]
    if (not re.fullmatch(r"task_[0-9a-f]{32}", ticket) or not re.fullmatch(r"worker_[0-9a-f]{32}", worker)
            or binding.get("subagent_mode") not in ("auto", "work") or binding["role"] != "worker"
            or binding.get("runtime_worker") or binding.get("workspace_strategy") != "isolated"):
        raise StateError("Invalid isolated workspace binding")
    return Path(binding["source_cwd"]) / ".aster" / "work" / ticket / worker


def copy_policy(snapshot, data_dir):
    binding = snapshot["_local_task"]
    source = Path(binding["source_cwd"])
    roots = tuple(Path(r) for r in snapshot["allowed_roots"])
    if (Path(snapshot["cwd"]) != copy_root(binding) or not any(source.is_relative_to(base) for base in roots)
            or snapshot["sandbox"].get("mode") != "workspace-write"
            or snapshot["sandbox"].get("network_access") is not False):
        raise StateError("An isolated writer requires the original workspace and an offline policy")
    return SandboxPolicy(**cap_sandbox(snapshot["sandbox"], role="worker"),
                         data_dir=data_dir, roots=roots, workspace=source)


def copy_relative(raw, binding):
    """Use the same logical path in the approved source and its private copy."""
    path = Path(raw)
    if path.is_absolute() and path.is_relative_to(binding["source_cwd"]):
        return str(path.relative_to(binding["source_cwd"]))
    return raw


def validate_copy(snapshot, data_dir):
    """No disk changes or directory walk during ticket preparation."""
    source = copy_policy(snapshot, data_dir)
    cwd = source.workspace
    workspace_path(source, str(cwd), cwd, must_exist=True, write=False)
    binding = snapshot["_local_task"]
    for raw in binding.get("required_writes", []):
        validate_name(raw)
        path = cwd / raw
        if not path.is_relative_to(cwd) or protected_path(path.relative_to(cwd)):
            raise StateError("An isolated output must be an ordinary file inside the project")
        workspace_path(source, str(path), cwd, must_exist=False, write=True)
    for raw in binding.get("required_reads", []):
        validate_name(raw)


def output_hashes(context):
    """Observe only nominated outputs in the exact copy. Never parse program output."""
    policy = context.services["sandbox"]
    binding = context.services.get("task_binding") or {}
    guard = context.services.get("sandbox_guard")
    if not policy.isolated_worker or not guard or binding.get("workspace_strategy") != "isolated":
        return {}
    observed = {}
    try:
        guard()
        if policy.worker_dir != copy_root(binding):
            return {}
        total = 0
        for name in binding.get("required_writes", [])[:24]:
            relative = Path(copy_relative(name, binding))
            if context.cancel.is_set() or protected_path(relative):
                return {}
            path = workspace_path(policy, str(relative), policy.worker_dir, must_exist=False, write=True)
            data = read_file(path, missing_ok=True)
            total += len(data or b"")
            if total > MAX_TOTAL_BYTES:
                return {}
            observed[relative.as_posix()] = sha(data)
        guard()
        return {} if context.cancel.is_set() else observed
    except (KeyError, OSError, StateError, ValueError):
        # A missing observation is never a receipt, even when the command exited zero.
        return {}


def _identity(info):
    return f"{info.st_dev}/{info.st_ino}"


def _ordinary(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _check_directory(root, identity):
    info = local_path(root).lstat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino or _identity(info) != identity:
        raise CopyError("copy_unavailable")


def _read_input(path, expected):
    # Reject concurrent replacement, growth beyond the cap and mixed revisions.
    if expected.st_size > MAX_FILE_BYTES:
        raise CopyError("copy_limit")
    with path.open("rb") as handle:
        if not os.path.samestat(os.fstat(handle.fileno()), expected):
            raise CopyError("copy_unavailable")
        content = handle.read(MAX_FILE_BYTES + 1)
        after = os.fstat(handle.fileno())
    if (len(content) != expected.st_size or not _ordinary(after)
            or (after.st_size, after.st_mtime_ns) != (expected.st_size, expected.st_mtime_ns)
            or not os.path.samestat(expected, local_path(path).lstat())):
        raise CopyError("copy_unavailable")
    return content


def _populate(policy, root, identity, manifest, guard):
    """Copy only files the inherited file policy would allow the child to read."""
    pending = [policy.workspace]
    total = entries = 0
    while pending:
        source = pending.pop()
        local_path(source)
        with os.scandir(source) as listing:
            for entry in listing:
                if entries % 32 == 0:
                    guard()
                entries += 1
                if entries > MAX_FILES * 2:
                    raise CopyError("copy_limit")
                path = Path(entry.path)
                relative = path.relative_to(policy.workspace)
                if protected_path(relative):
                    continue
                info = path.lstat()
                if (not stat.S_ISDIR(info.st_mode) and not _ordinary(info)
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    continue
                try:
                    workspace_path(policy, str(path), policy.workspace, must_exist=True, write=False)
                except PermissionError:
                    continue  # A denial never becomes a grant through copying.
                _check_directory(root, identity)
                target = local_path(root / relative, must_exist=False)
                if stat.S_ISDIR(info.st_mode):
                    target.mkdir()
                    pending.append(path)
                    continue
                if len(manifest) >= MAX_FILES or total + info.st_size > MAX_TOTAL_BYTES:
                    raise CopyError("copy_limit")
                total += info.st_size
                content = _read_input(path, info)
                if contains_secret(content):
                    continue
                with target.open("xb") as handle:
                    handle.write(content)
                    handle.flush()
                    stamp = os.fstat(handle.fileno())
                if not _ordinary(stamp) or not os.path.samestat(stamp, local_path(target).lstat()):
                    raise CopyError("copy_unavailable")
                manifest[relative.as_posix()] = (_identity(stamp), hashlib.sha256(content).hexdigest())


@cache
def _disposition_api():
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
    create.restype = ctypes.c_void_p
    dispose = kernel.SetFileInformationByHandle
    dispose.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    dispose.restype = ctypes.c_int
    return create, dispose, kernel.CloseHandle


@contextmanager
def _owned_file(path):
    """On Windows, hold a non-replaceable handle and retire only that checked object."""
    if os.name != "nt":
        with path.open("rb") as handle:
            yield handle, path.unlink
        return
    import ctypes
    import msvcrt

    create, dispose, close = _disposition_api()
    # GENERIC_READ | DELETE, only share reads, OPEN_EXISTING, OPEN_REPARSE_POINT.
    value = create(str(path), 0x80010000, 1, None, 3, 0x00200000, None)
    if value == ctypes.c_void_p(-1).value:
        raise OSError("Copy is in use")
    try:
        fd = msvcrt.open_osfhandle(value, os.O_RDONLY | os.O_BINARY)
    except OSError:
        close(ctypes.c_void_p(value))
        raise

    def discard():
        # FileDispositionInfo marks the open file for deletion on close.
        flag = ctypes.c_int(1)
        if not dispose(value, 4, ctypes.byref(flag), ctypes.sizeof(flag)):
            raise OSError("Copy cannot be retired")

    with os.fdopen(fd, "rb") as handle:
        yield handle, discard


def _discard_unchanged(root, identity, manifest):
    """Never recursively delete a worker tree. Keep edits, outputs and unknown entries."""
    for relative, (stamp, digest) in manifest.items():
        try:
            _check_directory(root, identity)
            if protected_path(relative):
                continue
            path = local_path(root / relative)
            info = path.lstat()
            if not _ordinary(info) or _identity(info) != stamp or info.st_size > MAX_FILE_BYTES:
                continue
            with _owned_file(path) as (handle, discard):
                if not os.path.samestat(os.fstat(handle.fileno()), info):
                    continue
                if hashlib.sha256(handle.read(MAX_FILE_BYTES + 1)).hexdigest() != digest:
                    continue
                _check_directory(root, identity)
                current = local_path(path).lstat()
                if (_ordinary(current) and os.path.samestat(current, info)
                        and current.st_mtime_ns == info.st_mtime_ns):
                    discard()
        except (OSError, ValueError, StateError):
            continue  # Unknown ownership or contents: leave the file alone.


async def _drain(operation):
    """Keep filesystem ownership until a running thread can no longer write."""
    stop = threading.Event()
    job = asyncio.create_task(asyncio.to_thread(operation, stop))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        stop.set()
        while not job.done():
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - cancellation remains authoritative
                break
        if not job.cancelled():
            job.exception()
        raise


class WorkspaceCopies:
    """Each durable worker intent permits one copy, never a rebase or automatic retry."""

    def __init__(self, tasks):
        self.tasks, self.store = tasks, tasks.store
        self._lock = asyncio.Lock()

    def _row(self, worker_id):
        with self.store._lock:
            return self.store.connection.execute(
                "SELECT state,identity,error FROM local_task_copies WHERE worker_id=?", (worker_id,)).fetchone()

    def check(self, snapshot, *, must_exist):
        binding = snapshot["_local_task"]
        root = copy_root(binding)
        copy_policy(snapshot, self.tasks.coordinator.data_dir)
        row = self._row(binding["worker_id"])
        if must_exist and (not row or row["state"] != "ready"):
            raise StateError("No verified independent workspace")
        if row and row["identity"] and row["state"] in ("ready", "preparing"):
            _check_directory(root, row["identity"])

    def project(self, worker):
        row = self._row(worker["id"])
        if row:
            worker["workspace_state"] = row["state"]
            if row["error"] in COPY_ERRORS and worker["state"] in ("failed", "completed"):
                worker.update(state="failed", error=COPY_ERRORS[row["error"]],
                              failure_reason=row["error"], answer="")

    def _stage(self, session_id, snapshot, stop):
        owner = self.tasks.coordinator
        binding = snapshot["_local_task"]
        wid, rid = binding["worker_id"], binding["parent_run_id"]
        root = copy_root(binding)
        source = copy_policy(snapshot, owner.data_dir)

        def guard():
            if stop.is_set():
                raise CopyError("copy_interrupted")
            self.tasks.worker_guard(session_id)

        guard()
        with self.store.transaction() as db:
            if not db.execute(
                "INSERT OR IGNORE INTO local_task_copies(worker_id,ticket_id,parent_run_id,state) "
                "SELECT id,ticket_id,?,'preparing' FROM local_task_workers WHERE id=? AND session_id=? "
                "AND state='queued' AND run_id IS NULL", (rid, wid, session_id)
            ).rowcount:
                raise StateError("Worker is no longer eligible for a new copy")
        identity, manifest = None, {}
        try:
            validate_copy(snapshot, owner.data_dir)
            local_path(root, must_exist=False)
            root.mkdir(parents=True, exist_ok=False)
            identity = _identity(local_path(root).lstat())
            _check_directory(root, identity)
            _populate(source, root, identity, manifest, guard)
            available = {Path(name) for name in manifest}
            attachments = {g["attachment_id"] for g in binding.get("attachment_grants", [])}
            for raw in binding.get("required_reads", []):
                relative = Path(copy_relative(raw, binding))
                if raw not in attachments and not relative.is_absolute() and relative not in available:
                    raise CopyError("copy_inputs")
            guard()
            _check_directory(root, identity)
            owner.changes.begin_isolation(rid, wid, root, {p: item[1] for p, item in manifest.items()})
            guard()
            _check_directory(root, identity)
            with self.store.transaction() as db:
                if not db.execute(
                    "UPDATE local_task_copies SET state='ready',identity=?,manifest=? "
                    "WHERE worker_id=? AND state='preparing'", (identity, dumps(manifest), wid)
                ).rowcount:
                    raise CopyError("copy_interrupted")
        except Exception as exc:  # noqa: BLE001 - partial copies must never reach the worker
            reason = str(exc) if isinstance(exc, CopyError) else "copy_unavailable"
            try:
                owner.changes.abort_isolation(rid, wid)
            finally:
                if identity:
                    _discard_unchanged(root, identity, manifest)
                with self.store.transaction() as db:
                    db.execute("UPDATE local_task_copies SET state='failed',error=? WHERE worker_id=?",
                               (reason, wid))
            raise CopyError(reason) from None

    async def prepare(self, session_id, snapshot):
        async with self._lock:
            await _drain(lambda stop: self._stage(session_id, snapshot, stop))

    def _finish(self, rid, *, publish, stop):
        owner = self.tasks.coordinator
        with self.store._lock:
            rows = self.store.connection.execute(
                "SELECT c.*,w.session_id,w.cwd FROM local_task_copies c "
                "JOIN local_task_workers w ON w.id=c.worker_id AND w.ticket_id=c.ticket_id "
                "WHERE c.parent_run_id=? AND c.state IN ('preparing','ready')", (rid,)).fetchall()
        failed = False
        for row in rows:
            wid = row["worker_id"]
            state, error = "aborted", None
            try:
                if publish and not stop.is_set() and row["state"] == "ready":
                    self.tasks.guard_subagent_parent(rid)
                    binding = self.tasks.worker_binding(row["session_id"])
                    if (not binding or binding["worker_id"] != wid or binding["parent_run_id"] != rid
                            or copy_root(binding) != Path(row["cwd"])
                            or self.tasks.get_ticket(row["ticket_id"])["state"] != "completed"):
                        raise CopyError("copy_interrupted")
                    _check_directory(copy_root(binding), row["identity"])
                    owner.changes.finish_isolation(rid, wid)
                    self.tasks.guard_subagent_parent(rid)
                    if stop.is_set():
                        raise CopyError("copy_interrupted")
                    state = "sealed"
            except Exception:  # noqa: BLE001 - no OS detail in task views
                state, error, failed = "failed", "copy_interrupted", True
            if state != "sealed":
                owner.changes.abort_isolation(rid, wid)
            if row["identity"]:
                _discard_unchanged(Path(row["cwd"]), row["identity"], json.loads(row["manifest"]))
            with self.store.transaction() as db:
                db.execute("UPDATE local_task_copies SET state=?,error=?,manifest='{}' "
                           "WHERE worker_id=? AND parent_run_id=?", (state, error, wid, rid))
        if failed:
            raise StateError(COPY_ERRORS["copy_interrupted"])

    async def settle(self, rid, *, publish):
        async with self._lock:
            await _drain(lambda stop: self._finish(rid, publish=publish, stop=stop))

    async def recover(self):
        """Never rescan a stranded workspace as a successful proposal on restart."""
        with self.store._lock:
            rows = self.store.connection.execute(
                "SELECT DISTINCT parent_run_id FROM local_task_copies WHERE state IN ('preparing','ready')"
            ).fetchall()
        for row in rows:
            if self.tasks._subagent_owners.get(row[0]) is None:
                await self.settle(row[0], publish=False)
