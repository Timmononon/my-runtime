"""Bounded snapshots of regular files, never directories, links, or host metadata."""
from __future__ import annotations

import difflib
import hashlib
import os
import stat
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from aster.sandbox.paths import local_path, workspace_path, workspace_scope
from aster.sandbox.policy import SandboxPolicy

from .filters import MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, contains_secret, protected_path

MAX_DIFF_CHARS = 64_000
MAX_DIFF_LINES = 3_000


def sha(content: bytes | None) -> str | None:
    return hashlib.sha256(content).hexdigest() if content is not None else None


def ordinary(info) -> bool:
    return (not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1))


def checked(path: Path, policy: SandboxPolicy, *, write: bool) -> str:
    """Revalidate absolute paths at each use, even for rows in the private database."""
    if not path.is_absolute():
        raise PermissionError
    cwd = policy.workspace
    if cwd is None:
        raise PermissionError
    workspace_path(policy, str(path), cwd, write=write, must_exist=False)
    if path.is_relative_to(cwd):
        relative = path.relative_to(cwd)
        label = relative.as_posix()
    else:
        root = next((base for base in policy.roots if path.is_relative_to(base)), None)
        if not root:
            raise PermissionError
        relative = path.relative_to(root)
        # Two externally granted directories can share the same basename.
        label = str(path)
    if protected_path(relative):
        raise PermissionError
    return label


def read_file(path: Path, *, missing_ok: bool = False) -> bytes | None:
    """Read a limited snapshot only after checking every component and open-handle identity."""
    try:
        local_path(path)
        info = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            local_path(path, must_exist=False)
            return None
        raise
    return _read_regular(path, info)


@cache
def _windows_final_path():
    import ctypes
    get_path = ctypes.WinDLL("kernel32", winmode=0x00000800).GetFinalPathNameByHandleW
    get_path.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32)
    get_path.restype = ctypes.c_uint32
    return get_path


def _validate_open_path(path: Path, fd: int):
    """Check the OS identity of the object actually opened, before reading a single byte."""
    if os.name != "nt":
        local_path(path)
        return
    import ctypes
    import msvcrt
    expected = "\\\\?\\" + str(path)
    buffer = ctypes.create_unicode_buffer(len(expected.encode("utf-16-le")) // 2 + 2)
    count = _windows_final_path()(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
    if not 0 < count < len(buffer) or os.path.normcase(buffer.value) != os.path.normcase(expected):
        raise PermissionError


def _same_parent(directory, identity):
    current = directory.lstat()
    if not stat.S_ISDIR(current.st_mode) or not ordinary(current) or not os.path.samestat(current, identity):
        raise PermissionError


def _read_regular(path: Path, info, *, parent=None) -> bytes:
    """The caller already authorized the parent and obtained a non-following lstat."""
    if not stat.S_ISREG(info.st_mode) or not ordinary(info) or info.st_size > MAX_FILE_BYTES:
        raise PermissionError
    with path.open("rb") as f:
        opened = os.fstat(f.fileno())
        if not ordinary(opened) or not os.path.samestat(info, opened):
            raise PermissionError
        _validate_open_path(path, f.fileno())
        if parent is not None:
            _same_parent(path.parent, parent)
        data = f.read(info.st_size + 1)
        end = os.fstat(f.fileno())
    current = path.lstat()
    if (len(data) != info.st_size or not os.path.samestat(current, opened)
            or not ordinary(end) or not ordinary(current)
            or info.st_mtime_ns != end.st_mtime_ns or current.st_mtime_ns != end.st_mtime_ns
            or contains_secret(data)):
        raise PermissionError
    return data


@dataclass
class Tree:
    files: dict[Path, bytes] = field(default_factory=dict)
    skipped: set[Path] = field(default_factory=set)
    walked: set[Path] = field(default_factory=set)
    size: int = 0
    visited: int = 0

    def add(self, path: Path, value: bytes) -> None:
        if (self.size + len(value) > MAX_TOTAL_BYTES or len(self.files) >= MAX_FILES
                or path in self.files):
            raise ValueError("Checkpoint size or member limit reached")
        self.files[path] = value
        self.size += len(value)

    def seen(self, path: Path) -> bool:
        """Missing in a skipped subtree must never be interpreted as created or deleted."""
        return path not in self.skipped and all(parent not in self.skipped for parent in path.parents)


def scan(policy: SandboxPolicy, *, copy_root: Path | None = None, cancel=None) -> Tree:
    """Scan candidate writable paths separately from source read grants.

    An isolated copy maps to its original project. Its own .aster
    ancestor must never act as a fresh general-purpose workspace grant.
    """
    result = Tree()
    grants = {policy.workspace} if copy_root else set(policy.roots)
    if policy.directories:
        grants.update(path for path, access in policy.directories.bind(policy.workspace)
                      if access == "read_write" and any(path.is_relative_to(r) for r in policy.roots))
    # Start each explicitly writable cut separately. A read-only collection or
    # external data library is never enumerated, even with writable grandchildren.
    for source in sorted(grants, key=lambda p: len(p.parts)):
        if copy_root:
            if not source.is_relative_to(policy.workspace):
                continue
            target = copy_root / source.relative_to(policy.workspace)
        else:
            target = source
        if target in result.walked:
            continue
        try:
            workspace_path(policy, str(source), policy.workspace, must_exist=False, write=True)
        except PermissionError:
            continue
        if local_path(target, must_exist=False).is_dir():
            _scan_writable(source, target, policy, result, cancel)
    return result


def _scan_writable(root, physical, policy, result, cancel):
    pending = [physical]
    while pending:
        if cancel and cancel.is_set():
            raise InterruptedError
        directory = pending.pop()
        identity = local_path(directory).lstat()
        result.walked.add(directory)
        with os.scandir(directory) as entries:
            for entry in entries:
                result.visited += 1
                if result.visited > MAX_FILES * 4 or cancel and cancel.is_set():
                    raise ValueError("Checkpoint scan incomplete")
                path = Path(entry.path)
                relative = path.relative_to(physical)
                if protected_path(relative):
                    continue
                source = root / relative
                try:
                    # On Windows cached DirEntry metadata may lack st_nlink and st_ino.
                    info = path.lstat()
                    if not ordinary(info):
                        raise PermissionError
                    if stat.S_ISDIR(info.st_mode):
                        try:
                            checked(source, policy, write=True)
                        except PermissionError:
                            continue  # Read-only and denied cuts never consume snapshot budget.
                        pending.append(path)
                        continue
                    workspace_scope(policy, source, write=True)
                    value = _read_regular(path, info, parent=identity)
                except OSError:
                    result.skipped.add(source)
                    continue
                result.add(source, value)
        _same_parent(local_path(directory), identity)


def difference(before: Tree, after: Tree):
    """Attribution requires observing both sides of a regular file change."""
    for path in sorted(before.files.keys() | after.files.keys()):
        old, new = before.files.get(path), after.files.get(path)
        if old != new and before.seen(path) and after.seen(path):
            yield (path, old, new)


def preview(label: str, old: bytes | None, new: bytes | None) -> dict:
    """Show bounded text only; do not run git, filters or native preview programs."""
    texts = []
    truncated = False
    for data in (old or b"", new or b""):
        try:
            if b"\0" in data:
                raise ValueError
            text = data.decode("utf-8")
        except ValueError:
            return {"diff": None, "binary": True, "truncated": False}
        truncated |= len(text) > MAX_DIFF_CHARS
        lines = text[:MAX_DIFF_CHARS].splitlines(keepends=True)
        truncated |= len(lines) > MAX_DIFF_LINES
        texts.append(lines[:MAX_DIFF_LINES])
    # Mark a missing final newline rather than accidentally joining removed and added lines.
    lines = difflib.unified_diff(*texts, fromfile=f"a/{label}" if old is not None else "/dev/null",
                                 tofile=f"b/{label}" if new is not None else "/dev/null")
    result = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                     for line in lines)
    return {"diff": result[:MAX_DIFF_CHARS], "binary": False,
            "truncated": truncated or len(result) > MAX_DIFF_CHARS}
