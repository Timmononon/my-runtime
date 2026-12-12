from __future__ import annotations

import errno
import hashlib
import os
import tempfile
import time
from functools import cache
from pathlib import Path


class FileLock:
    """Lock a stable sidecar; never remove it or lock a replaced target."""

    def __init__(self, path: Path, timeout: float = 10):
        self.path, self.timeout, self.file = Path(path), timeout, None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+b")
        if self.file.seek(0, 2) == 0:
            self.file.write(b"\0")
            self.file.flush()
        # Use elapsed monotonic time so wall-clock adjustments do not extend lock waits.
        # Contention retries remain bounded by the same acquisition deadline.
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.file.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    self.file.close()
                    self.file = None
                    raise TimeoutError(f"Lock busy: {self.path}") from None
                time.sleep(0.025)

    def release(self):
        if self.file is None:
            return
        try:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()
            self.file = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.release()


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


@cache
def _legacy_win32_paths() -> bool:
    """Query the process policy, which also accounts for the application manifest."""
    import ctypes
    try:
        enabled = ctypes.WinDLL("ntdll", winmode=0x00000800).RtlAreLongPathsEnabled
        enabled.argtypes = ()
        enabled.restype = ctypes.c_ubyte
        return not enabled()
    except (AttributeError, OSError):
        # Leave the decision to the filesystem when the process policy is unknown.
        return False


def windows_path_overflow(path: Path, *, reserve: int = 0) -> bool:
    """Measure the ordinary absolute Win32 path in UTF-16 units, including room for a terminator."""
    return (os.name == "nt" and len(os.path.abspath(path).encode("utf-16-le", "surrogatepass")) // 2 + reserve >= 260
            and _legacy_win32_paths())


def atomic_write(path: Path, content: bytes) -> None:
    prefix, suffix = f".{path.name}.", ".tmp"
    # CPython adds eight random characters to the two dots and .tmp suffix.
    if windows_path_overflow(path, reserve=14):
        # A short temporary name must remain distinct from the destination.
        prefix, suffix = ("_" if path.name.startswith(".") else "."), ""
        if windows_path_overflow(path) or windows_path_overflow(path.parent, reserve=10):
            raise OSError(errno.ENAMETOOLONG, "Windows file path too long for an atomic write")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        # Flush the temporary file before publishing it under the destination name.
        # Keeping both paths in one directory allows replacement on the same volume.
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def scoped_path(raw: str, context, *, must_exist: bool = False, write: bool = False) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError("path must be a non-empty string")
    policy = context.services.get("sandbox")
    if policy is not None and policy.restricted:
        from aster.sandbox.paths import workspace_path
        path = workspace_path(policy, raw, context.cwd, must_exist=must_exist, write=write)
        if policy.runtime_worker and path == policy.worker_dir:
            # A verified empty cwd can be listed. It grants no additional file paths.
            return path
        roots = context.services.get("allowed_roots")
        if roots is not None and not any(path.is_relative_to(Path(root)) for root in roots):
            raise PermissionError("Path is outside allowed roots")
        return path
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = context.cwd / path
    path = path.resolve(strict=must_exist)
    roots = context.services.get("allowed_roots", [context.cwd])
    roots = [Path(root).resolve() for root in roots] + [context.artifact_dir.resolve()]
    if not any(path.is_relative_to(root) for root in roots):
        raise PermissionError(f"Path is outside allowed roots: {path}")
    return path
