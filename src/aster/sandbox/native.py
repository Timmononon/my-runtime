"""Aster's synchronous Windows ProcessContainer adapter for Microsoft MXC 1.2.0.

The pinned C ABI is documented in Microsoft's v1.2.0 src/ffi/mxc_ffi/src/{lib,streaming}.rs.
The supervisor is the sole owner of a live sandbox handle. Only the two independent
output streams may be used by other threads. No native diagnostic text is returned.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sys
import sysconfig
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import BinaryIO

_VERSION = "1.2.0"
_DLL_SHA256 = "35f0f151b90c53b5a64bf250c7449b6691bcb3c77ccf879fba828f2a9aae65c8"
_DLL_PATH = Path(__file__).parent / "vendor/win-x64/mxc_ffi.dll"
_UNAVAILABLE = "Windows MXC ProcessContainer is unavailable. Check Windows updates and the Aster installation."
_POLICY_ERROR = "Windows MXC cannot enforce this command's sandbox policy."
_LOAD_LOCK = threading.Lock()
_library: ctypes.CDLL | None = None


class NativeSandboxError(RuntimeError):
    """Only a proven pre-dispatch failure may be reported as not executed."""

    def __init__(self, message: str, *, started: bool = True, pid: int | None = None):
        super().__init__(message)
        self.started = started
        self.pid = pid


class _Stdio(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ssize_t) for name in ("stdin", "stdout", "stderr")]


class _ErrorDetail(ctypes.Structure):
    # Keep diagnostic payloads opaque. Only the fixed failing API name is inspected.
    _fields_ = [(name, ctypes.c_void_p) for name in ("message", "operation", "code", "hint", "details")]


def _bind(dll: ctypes.CDLL) -> None:
    address, integer, string = ctypes.c_void_p, ctypes.c_int32, ctypes.c_char_p
    out_int = ctypes.POINTER(integer)
    definitions = (
        ("mxc_version", string),
        ("mxc_probe_request_json", address, string),
        ("mxc_string_free", None, address),
        ("mxc_spawn_json", integer, string, integer, ctypes.POINTER(address), ctypes.POINTER(_ErrorDetail)),
        ("mxc_error_detail_free", None, ctypes.POINTER(_ErrorDetail)),
        ("mxc_sandbox_id", ctypes.c_uint32, address),
        ("mxc_sandbox_take_native_stdio", integer, address, ctypes.POINTER(_Stdio)),
        ("mxc_native_pipe_close", None, ctypes.c_ssize_t),
        ("mxc_sandbox_try_wait", integer, address, out_int, out_int, out_int),
        ("mxc_sandbox_kill", integer, address),
        ("mxc_sandbox_free", None, address),
    )
    for name, result, *args in definitions:
        function = getattr(dll, name)
        function.argtypes = args
        function.restype = result


def _load_verified(path: Path) -> ctypes.CDLL:
    import msvcrt

    # Hold an open read-only sharing lock from hashing through LoadLibraryEx.
    # Resolve imported DLLs only from System32. Never search the project or PATH.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
    create.restype = ctypes.c_void_p
    path = path.resolve(strict=True)
    handle = create(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError("Missing MXC binary")
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        raise
    with os.fdopen(fd, "rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != _DLL_SHA256:
            raise OSError("MXC binary integrity failure")
        dll = ctypes.CDLL(str(path), winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        _bind(dll)
        if dll.mxc_version() != _VERSION.encode("ascii"):
            raise OSError("MXC SDK version mismatch")
        return dll


def _sdk() -> ctypes.CDLL:
    global _library
    if sys.platform != "win32" or sysconfig.get_platform() != "win-amd64":
        raise NativeSandboxError(_UNAVAILABLE, started=False)
    with _LOAD_LOCK:
        if _library is None:
            try:
                _library = _load_verified(_DLL_PATH)
            except Exception:  # noqa: BLE001 - never include loader paths or native details
                raise NativeSandboxError(_UNAVAILABLE, started=False) from None
        return _library


def _probe(dll: ctypes.CDLL, payload: bytes | None) -> None:
    ptr = dll.mxc_probe_request_json(payload)
    if not ptr:
        raise NativeSandboxError(_POLICY_ERROR if payload else _UNAVAILABLE, started=False)
    try:
        result = json.loads(ctypes.string_at(ptr))
    finally:
        dll.mxc_string_free(ptr)
    probes = result.get("probes", {})
    if not (probes.get("baseContainerApiPresent") is True
            and probes.get("baseContainerSupportsDenyPaths") is True):
        raise NativeSandboxError(_UNAVAILABLE, started=False)
    if result.get("tier") != "base-container" or result.get("needsDaclAugmentation") is not False:
        raise NativeSandboxError(_POLICY_ERROR, started=False)


def native_probe() -> dict:
    """Offline capability check. Does not create a sandbox or execute any command."""
    try:
        _probe(_sdk(), None)
        available = True
    except Exception:  # noqa: BLE001 - management diagnostics must remain safe and offline
        available = False
    return {"available": available, "backend": "mxc", "version": _VERSION,
            "reason": None if available else _UNAVAILABLE}


def _adopt_pipe(pipes: _Stdio, name: str) -> BinaryIO:
    import msvcrt

    handle = getattr(pipes, name)
    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    setattr(pipes, name, 0)
    try:
        return os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise


class NativeProcess:
    """Single-controller live child. The SDK owns the Windows job and its process tree."""

    def __init__(self, dll: ctypes.CDLL, handle: ctypes.c_void_p):
        self._dll = dll
        self._handle = handle
        self.returncode: int | None = None
        self.timed_out = False
        self.pid = dll.mxc_sandbox_id(handle)
        if self.pid in (0, 4, os.getpid()):
            raise NativeSandboxError("MXC did not supply a child process identity.")
        pipes = _Stdio()
        if dll.mxc_sandbox_take_native_stdio(handle, ctypes.byref(pipes)):
            raise NativeSandboxError("MXC failed to transfer process streams.", pid=self.pid)
        try:
            if not pipes.stdout or not pipes.stderr:
                raise NativeSandboxError("MXC did not provide separate output streams.", pid=self.pid)
            with ExitStack() as stack:
                self.stdout = stack.enter_context(_adopt_pipe(pipes, "stdout"))
                self.stderr = stack.enter_context(_adopt_pipe(pipes, "stderr"))
                stack.pop_all()
        finally:
            # This adapter has no stdin. Closing it also lets tools waiting for EOF exit.
            for pipe in (pipes.stdin, pipes.stdout, pipes.stderr):
                if pipe:
                    dll.mxc_native_pipe_close(pipe)

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        code, running, timeout = ctypes.c_int32(), ctypes.c_int32(), ctypes.c_int32()
        if not self._handle or self._dll.mxc_sandbox_try_wait(
            self._handle, ctypes.byref(code), ctypes.byref(running), ctypes.byref(timeout)
        ):
            raise NativeSandboxError("MXC child status is unknown.", pid=self.pid)
        if not running.value:
            self.timed_out = bool(timeout.value)
            self.returncode = code.value
        return self.returncode

    def wait(self, timeout: float = 10) -> int:
        deadline = time.monotonic() + timeout
        while (code := self.poll()) is None:
            if time.monotonic() >= deadline:
                raise NativeSandboxError("MXC did not confirm child exit.", pid=self.pid)
            time.sleep(0.01)
        return code

    def kill(self) -> None:
        if self._handle and self.returncode is None and self._dll.mxc_sandbox_kill(self._handle):
            raise NativeSandboxError("MXC did not confirm process tree cancellation.", pid=self.pid)

    def release_job(self) -> None:
        """Reap the tree even on controller failure, without interrupting pending pipe drains."""
        if self._handle:
            handle, self._handle = self._handle, None
            self._dll.mxc_sandbox_free(handle)

    def close(self) -> None:
        self.release_job()
        self.stdout.close()
        self.stderr.close()


def spawn(request: dict, *, cancelled: Callable[[], bool] | None = None) -> NativeProcess:
    """Dispatch once with optional MXC telemetry disabled. Required SDK diagnostics may remain."""
    try:
        if (request.get("version") != "1.0.0" or request.get("containment") != "processcontainer"
                or request.get("telemetry", {}).get("enabled") is not False
                or request.get("fallback", {}).get("allowDaclMutation", False) is not False
                or not isinstance(request["process"].get("env"), list)
                or request["process"].get("inheritDefaultEnv") is not False):
            raise NativeSandboxError(_POLICY_ERROR, started=False)
        payload = json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")
        dll = _sdk()
        _probe(dll, payload)
    except NativeSandboxError:
        raise
    except Exception:  # noqa: BLE001 - policy parser errors can contain raw input
        raise NativeSandboxError(_POLICY_ERROR, started=False) from None
    handle = ctypes.c_void_p()
    detail = _ErrorDetail()
    if cancelled is not None and cancelled():
        raise NativeSandboxError("Cancelled before MXC dispatch.", started=False)
    try:
        status = dll.mxc_spawn_json(payload, 0, ctypes.byref(handle), ctypes.byref(detail))
        if status or not handle:
            # PSEC setup precedes CreateProcessW. Other backend failures can
            # happen after creation. Never infer the stage from diagnostic prose.
            setup_failed = (status == 12 and detail.operation
                            and ctypes.string_at(detail.operation) == b"CreateProcessSecurityEnvironment")
            rejected = not handle and (status in {1, 2, 3, 4, 11, 100, 101} or setup_failed)
            raise NativeSandboxError("Windows MXC could not start or verify the command.",
                                     started=not rejected)
        return NativeProcess(dll, handle)
    except BaseException as exc:
        if handle:
            dll.mxc_sandbox_free(handle)
        if isinstance(exc, NativeSandboxError) or not isinstance(exc, Exception):
            raise
        raise NativeSandboxError("Windows MXC command state is unknown.") from None
    finally:
        dll.mxc_error_detail_free(ctypes.byref(detail))
