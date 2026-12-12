from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import math
import os
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from aster.platform.filesystem import windows_path_overflow
from aster.sandbox import SandboxPolicy, native

MEMORY_CAPTURE_LIMIT_ERROR = "Process output exceeded the bounded in-memory capture limit"


def _output_artifact(directory: Path, stream: str) -> tuple[Path, str] | None:
    """Use the full UUID in the registry even when a legacy Win32 path needs a shorter name."""
    identity = uuid.uuid4()
    path = directory / f"{identity.hex}-{stream}.txt"
    if windows_path_overflow(path):
        token = base64.urlsafe_b64encode(identity.bytes).rstrip(b"=").decode("ascii")
        path = directory / f"{token}-{stream}.txt"
        if windows_path_overflow(path):
            path = directory / f"{token}.txt"
            if windows_path_overflow(path):
                return None
    return path, identity.hex


class WindowsJob:
    """Own a Windows process tree, including children created before parent exit."""

    def __init__(self):
        if os.name != "nt":
            raise OSError("Windows Job Objects require Windows")
        from ctypes import wintypes as w
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        self.api.CreateJobObjectW.restype = w.HANDLE
        self.api.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        self.api.SetInformationJobObject.restype = w.BOOL
        self.api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        self.api.AssignProcessToJobObject.restype = w.BOOL
        self.api.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        self.api.TerminateJobObject.restype = w.BOOL
        self.api.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        self.api.OpenProcess.restype = w.HANDLE
        self.api.OpenThread.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        self.api.OpenThread.restype = w.HANDLE
        self.api.ResumeThread.argtypes = [w.HANDLE]
        self.api.ResumeThread.restype = w.DWORD
        self.api.CloseHandle.argtypes = [w.HANDLE]
        self.api.CloseHandle.restype = w.BOOL

        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", w.DWORD), ("min_working", ctypes.c_size_t),
                        ("max_working", ctypes.c_size_t), ("active", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_ulonglong * 6),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = Extended()
        info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign_and_resume(self, pid: int):
        import psutil
        handle = self.api.OpenProcess(0x0100 | 0x0001 | 0x0400, False, pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.api.AssignProcessToJobObject(self.handle, handle):
                raise ctypes.WinError(ctypes.get_last_error())
            # Popen closes its primary thread handle. The suspended process has
            # exactly one thread; reopen it only after the job owns the process.
            threads = psutil.Process(pid).threads()
            if len(threads) != 1:
                raise RuntimeError("Expected one thread in suspended child")
            thread = self.api.OpenThread(0x0002, False, threads[0].id)
            if not thread:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if self.api.ResumeThread(thread) == 0xFFFFFFFF:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                self.api.CloseHandle(thread)
        finally:
            self.api.CloseHandle(handle)

    def terminate(self):
        if self.handle and not self.api.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


@dataclass
class ProcessResult:
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    cancelled: bool = False
    timed_out: bool = False
    pid: int | None = None
    artifacts: list[dict] = field(default_factory=list)
    duration: float = 0
    error: str | None = None
    not_executed: bool = False
    unknown: bool = False


class ProcessSupervisor:
    def __init__(self, *, preview_bytes: int = 24_000, output_bytes: int = 20_000_000):
        self.preview_bytes, self.output_bytes = preview_bytes, output_bytes
        self._active: dict[int, threading.Event] = {}
        self._owners: dict[int, tuple[str | None, float]] = {}
        self._pending: set[threading.Event] = set()
        self._lock = threading.Lock()
        self._closed = False

    async def run(self, argv: list[str], *, cwd: Path, artifact_dir: Path,
                  cancel: asyncio.Event | None = None, env: dict[str, str] | None = None,
                  timeout: float = 60, encoding: str = "utf-8",
                  on_cancel: Callable[[], None] | None = None, session_id: str | None = None,
                  persist_output: bool = True, sandbox: SandboxPolicy | None = None,
                  sandbox_guard: Callable[[], None] | None = None) -> ProcessResult:
        if not argv or not all(isinstance(arg, str) and "\0" not in arg for arg in argv):
            raise ValueError("argv must be a non-empty string list without NUL")
        if timeout <= 0 or not math.isfinite(timeout):
            raise ValueError("timeout must be positive")
        if sandbox is not None and not isinstance(sandbox, SandboxPolicy):
            raise ValueError("Invalid process sandbox policy")
        # Fail before launch for unknown or non-text codecs.
        b"test".decode(encoding, errors="replace")
        if type(persist_output) is not bool:
            raise ValueError("persist_output must be a boolean")
        stopped = threading.Event()
        with self._lock:
            if self._closed:
                raise RuntimeError("Process supervisor is closed")
            self._pending.add(stopped)
        task = asyncio.create_task(asyncio.to_thread(
            self._run, list(argv), Path(cwd), Path(artifact_dir), cancel, stopped, dict(env or {}), timeout,
            encoding, on_cancel, session_id, persist_output, sandbox, sandbox_guard
        ))
        try:
            while True:
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    stopped.set()
                    if task.done():
                        return task.result()
                    # Do not abandon the owner while the OS process is still alive.
        finally:
            with self._lock:
                self._pending.discard(stopped)

    def _run(self, argv, cwd, artifact_dir, cancel, stopped, env, timeout, encoding, on_cancel, session_id,
             persist_output=True, sandbox=None, sandbox_guard=None):
        start = time.monotonic()
        if stopped.is_set() or (cancel and cancel.is_set()):
            return ProcessResult(None, cancelled=True, not_executed=True)
        restricted = sandbox is not None and sandbox.restricted
        scope = contextlib.ExitStack()
        job = None
        resumed = False
        process = None
        readers = []
        captures = {}
        result = ProcessResult(None)

        def before_spawn():
            if sandbox_guard:
                try:
                    sandbox_guard()
                except Exception:  # noqa: BLE001 - do not expose configuration or secret references
                    raise native.NativeSandboxError("Sandbox authorization changed.", started=False) from None
            result.cancelled = stopped.is_set() or bool(cancel and cancel.is_set())
            result.timed_out = time.monotonic() - start >= timeout
            return result.cancelled or result.timed_out

        def terminate():
            if restricted:
                process.kill()
            elif job:
                # Assignment may have failed before the suspended child became
                # a job member. Popen.kill uses our original process handle on
                # Windows. Never reopen a potentially reused PID to kill it.
                try:
                    job.terminate()
                finally:
                    if not resumed and process.poll() is None:
                        process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)

        try:
            outputs = {}
            if persist_output:
                # Both destinations must fit before either launch path can execute.
                # A later reader error could otherwise leave real effects unconfirmed.
                for stream in ("stdout", "stderr"):
                    slot = _output_artifact(artifact_dir, stream)
                    if slot is None:
                        result.not_executed = True
                        result.error = "Command output path is too long. Shorten the Aster data directory."
                        return result
                    outputs[stream] = slot
                artifact_dir.mkdir(parents=True, exist_ok=True)
            else:
                # Preserve the usual empty directory without requiring an output path.
                with contextlib.suppress(OSError):
                    artifact_dir.mkdir(parents=True, exist_ok=True)
            if restricted:
                from aster.sandbox.launch import prepare_launch

                if os.name != "nt":
                    raise native.NativeSandboxError("Windows MXC requires supported Windows.", started=False)
                request = scope.enter_context(prepare_launch(sandbox, argv, cwd, env, timeout))
                process = native.spawn(request, cancelled=before_spawn)
            else:
                # Only trusted host services and explicitly unrestricted commands use Popen.
                # Build a child environment without mutating the host process environment.
                # Concurrent invocations can supply different overrides independently.
                merged_env = os.environ.copy()
                merged_env.update(env or {})
                job = WindowsJob() if os.name == "nt" else None
                # Windows children start suspended until the owning Job can contain them.
                # POSIX children instead start a separate session for owned group cleanup.
                options = {"creationflags": 0x00000004 | 0x08000000} if job else {"start_new_session": True}
                if before_spawn():
                    result.not_executed = True
                    return result
                process = subprocess.Popen(argv, cwd=cwd, env=merged_env, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
            result.pid = process.pid
            try:
                identity = psutil.Process(process.pid)
                created = identity.create_time()
                if restricted and identity.ppid() != os.getpid():
                    raise psutil.NoSuchProcess(process.pid)
            except psutil.NoSuchProcess:
                # A fast MXC command can exit before registration.
                if process.poll() is None:
                    raise
            else:
                with self._lock:
                    self._active[process.pid] = stopped
                    self._owners[process.pid] = (session_id, created)
            if job:
                job.assign_and_resume(process.pid)
                resumed = True
            for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr)):
                path, identity = outputs.get(name, (None, None))
                capture = {"preview": bytearray(), "size": 0, "written": 0, "error": None}
                captures[name] = (capture, path, identity)

                def drain(stream=pipe, data=capture, target=path):
                    try:
                        # Sensitive CLI envelopes remain in bounded memory when
                        # persistence is disabled. No raw stream file is opened.
                        with target.open("xb") if persist_output else contextlib.nullcontext() as output:
                            while block := stream.read(8192):
                                data["size"] += len(block)
                                remaining = max(0, self.output_bytes - data["written"])
                                if output is not None:
                                    output.write(block[:remaining])
                                data["written"] += len(block[:remaining])
                                capture_limit = self.preview_bytes if persist_output else self.output_bytes
                                space = max(0, capture_limit - len(data["preview"]))
                                data["preview"].extend(block[:space])
                    except Exception as exc:  # noqa: BLE001 - reader failure must terminate its owner
                        data["error"] = "Command output collection failed" if sandbox else str(exc)
                        stopped.set()
                    finally:
                        stream.close()

                thread = threading.Thread(target=drain, daemon=True)
                thread.start()
                readers.append(thread)
            while process.poll() is None:
                result.cancelled = stopped.is_set() or bool(cancel and cancel.is_set())
                result.timed_out = time.monotonic() - start >= timeout
                if result.cancelled or result.timed_out:
                    if on_cancel:
                        try:
                            on_cancel()
                        except Exception as exc:  # noqa: BLE001 - caller's cleanup must not skip Job termination
                            result.error = ("External cancellation failed" if sandbox
                                            else f"External cancellation failed: {exc}")
                    terminate()
                    break
                time.sleep(0.025)
            result.exit_code = process.wait(timeout=10)
            if restricted:
                result.timed_out |= process.timed_out
        except Exception as exc:  # noqa: BLE001 - always reap owned OS processes on infrastructure errors
            if isinstance(exc, native.NativeSandboxError):
                result.error = str(exc)
                result.pid = result.pid or exc.pid
                result.unknown = exc.started
            elif sandbox:
                result.error = ("Command startup failed. Check sandbox support, executable, environment "
                                "and workspace permissions." if not process else "Command supervision failed.")
            else:
                result.error = str(exc)
            result.not_executed = process is None and not result.unknown
            if process:
                try:
                    if process.poll() is None:
                        terminate()
                    result.exit_code = process.wait(timeout=10)
                except Exception:  # noqa: BLE001 - still release the owning job below
                    result.error = "Process tree shutdown could not be confirmed."
        finally:
            # Stop advertising the identity before releasing the OS handle that
            # keeps it unambiguous. A later launch can reuse the numeric PID.
            if process:
                with self._lock:
                    if self._active.get(process.pid) is stopped:
                        self._active.pop(process.pid, None)
                        self._owners.pop(process.pid, None)
            # A bounded tool never leaves detached descendants running after its
            # root exits. Job close also closes inherited pipes held by children.
            try:
                if restricted and process:
                    process.release_job()
                elif job:
                    job.close()
                elif process:
                    os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:  # noqa: BLE001 - continue draining and release the launch scope
                result.error = "Process tree cleanup failed."
            for thread in readers:
                thread.join(timeout=10)
                if thread.is_alive():
                    result.error = "Output reader did not finish after process-tree cleanup"
            try:
                if restricted and process:
                    process.close()
                elif process:
                    # Thread creation itself may have failed before a reader
                    # acquired its stream on the host path.
                    for stream in (process.stdout, process.stderr)[len(readers):]:
                        stream.close()
            except OSError:
                result.error = "Process stream cleanup failed."
            try:
                scope.close()
            except Exception:  # noqa: BLE001 - cleanup errors may contain private paths
                result.error = "Command sandbox cleanup failed."
            for name, (capture, path, identity) in captures.items():
                try:
                    setattr(result, name, bytes(capture["preview"]).decode(encoding, errors="replace"))
                except (UnicodeError, LookupError, ValueError, TypeError):
                    result.error = "Command output decoding failed."
                if persist_output and not capture["error"] and path.is_file():
                    result.artifacts.append({"artifact_id": identity, "path": str(path), "type": "text/plain",
                                             "size": capture["written"], "stream": name,
                                             "total_bytes": capture["size"],
                                             "truncated": capture["size"] > capture["written"]})
                if capture["error"]:
                    result.error = capture["error"]
                elif not persist_output and capture["size"] > self.output_bytes:
                    result.error = MEMORY_CAPTURE_LIMIT_ERROR
            result.duration = time.monotonic() - start
            result.unknown |= bool(process and (result.timed_out or result.cancelled or result.error))
        return result

    def inspect(self, session_id):
        """Only this session's managed roots; never enumerate command lines/env."""
        with self._lock:
            owned = dict(self._owners)
        rows = []
        for pid, (owner, created) in owned.items():
            if owner != session_id:
                continue
            try:
                process = psutil.Process(pid)
                if process.create_time() != created:
                    continue
                rows.append({"pid": pid, "create_time": created, "name": process.name(),
                             "status": process.status(), "managed": True})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return rows

    def stop_owned(self, session_id, pid, expected_create_time):
        """Signal the existing owner; it alone terminates/reaps its original job."""
        with self._lock:
            record = self._owners.get(pid)
            if pid in {0, 1, os.getpid()} or not record or record[0] != session_id:
                raise PermissionError("Only this session's active Runtime-managed process roots can be stopped")
            if record[1] != expected_create_time or psutil.Process(pid).create_time() != expected_create_time:
                raise PermissionError("Process identity changed; refusing PID reuse")
            self._active[pid].set()
        return {"pid": pid, "create_time": expected_create_time, "stop_requested": True,
                "confirmed_exited": False}

    async def close(self):
        with self._lock:
            self._closed = True
            events = list(self._pending)
        for event in events:
            event.set()
        deadline = time.monotonic() + 25
        while self._pending and time.monotonic() < deadline:
            await asyncio.sleep(0.025)
        if self._pending:
            raise TimeoutError("Processes still shutting down")
