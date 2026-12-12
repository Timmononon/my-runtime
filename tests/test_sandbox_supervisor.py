"""Real Windows command ownership and supervisor failure semantics."""
import asyncio
import io
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest

from aster.platform.processes import ProcessSupervisor, WindowsJob
from aster.sandbox import SandboxPolicy, launch, native


def config(tmp_path, *, host=False):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    policy = SandboxPolicy("danger-full-access" if host else "workspace-write", host, state, (work,))
    return {"cwd": work, "artifact_dir": state / "output", "sandbox": policy}


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("host", [True, False])
async def test_check_revocation_and_cancellation_immediately_before_spawn(tmp_path, monkeypatch, host, cancel):
    supervisor = ProcessSupervisor()
    stop = asyncio.Event()
    calls = []
    options = config(tmp_path, host=host)

    def guard():
        calls.append("guard")
        if cancel:
            stop.set()
        else:
            raise PermissionError("sensitive-configuration-error")

    if not host:
        if os.name != "nt":
            pytest.skip("ProcessContainer preparation is specific to Windows")
        monkeypatch.setattr(native, "_sdk", lambda: object())
        monkeypatch.setattr(native, "_probe", lambda *_: calls.append("probe"))
    result = await supervisor.run([sys.executable, "-c", "open('disallowed','w')"], cancel=stop,
                                  sandbox_guard=guard, **options)
    assert calls == (["guard"] if host else ["probe", "guard"])
    assert result.not_executed and result.pid is None and not result.unknown
    assert result.cancelled == cancel
    assert "sensitive" not in str(result.error)
    assert not (options["cwd"] / "disallowed").exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows ProcessContainer integration")
async def test_dual_stream_limits_and_argv_in_real_mxc(tmp_path):
    options = config(tmp_path)
    supervisor = ProcessSupervisor(preview_bytes=48, output_bytes=512)
    argument = '中文  "quoted"\\'
    result = await supervisor.run(
        [sys.executable, "-I", "-B", "-c",
         "import sys; assert sys.argv[1] == " + repr(argument) +
         "; sys.stdout.buffer.write(b'x'*200000); sys.stderr.buffer.write(b'y'*180000)", argument], **options)
    if not native.native_probe()["available"]:
        assert result.error and result.not_executed and not result.unknown
        return
    assert result.exit_code == 0 and not result.error and not result.unknown, result
    assert result.stdout == "x" * 48 and result.stderr == "y" * 48
    assert [entry["total_bytes"] for entry in result.artifacts] == [200000, 180000]
    assert all(Path(entry["path"]).stat().st_size == 512 and entry["truncated"] for entry in result.artifacts)
    assert not psutil.pid_exists(result.pid)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows ProcessContainer integration")
@pytest.mark.parametrize("method", ["timeout", "close", "owned", "cancel"])
async def test_real_tree_cleanup_and_only_own_process_is_cancellable(tmp_path, method):
    if not native.native_probe()["available"]:
        pytest.skip("No native ProcessContainer on this Windows installation")
    supervisor = ProcessSupervisor()
    options = config(tmp_path)
    marker = options["cwd"] / "pid"
    script = ("import pathlib,subprocess,sys,time; "
              "p=subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import time; time.sleep(60)']); "
              "pathlib.Path('pid').write_text(str(p.pid)); time.sleep(60)")
    job = asyncio.create_task(supervisor.run(
        [sys.executable, "-I", "-B", "-c", script], session_id="owner",
        timeout=10 if method == "timeout" else 35, **options))
    try:
        async with asyncio.timeout(25):
            while not marker.exists() or marker.stat().st_size == 0:
                assert not job.done(), job.result() if job.done() else None
                await asyncio.sleep(0.03)
        descendant = int(marker.read_text())
        root, = supervisor.inspect("owner")
        assert supervisor.inspect("other") == [] and psutil.pid_exists(descendant)
        with pytest.raises(PermissionError):
            supervisor.stop_owned("other", root["pid"], root["create_time"])
        with pytest.raises(PermissionError):
            supervisor.stop_owned("owner", root["pid"], root["create_time"] - 1)
        if method == "close":
            await supervisor.close()
        elif method == "owned":
            supervisor.stop_owned("owner", root["pid"], root["create_time"])
        elif method == "cancel":
            job.cancel()
            await asyncio.sleep(0)
            job.cancel()
        result = await asyncio.wait_for(job, 25)
        assert result.timed_out == (method == "timeout")
        assert result.cancelled == (method != "timeout")
        assert result.unknown and not result.not_executed and result.pid == root["pid"]
        assert not psutil.pid_exists(root["pid"]) and not psutil.pid_exists(descendant)
        assert supervisor.inspect("owner") == []
    finally:
        await supervisor.close()
        await asyncio.gather(job, return_exceptions=True)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Suspended Windows host process")
async def test_failed_job_assignment_reaps_unassigned_suspended_child(tmp_path, monkeypatch):
    children = []

    def fail_before_assignment(job, pid):
        children.append(psutil.Process(pid))
        raise RuntimeError("private marker")

    monkeypatch.setattr(WindowsJob, "assign_and_resume", fail_before_assignment)
    options = config(tmp_path, host=True)
    supervisor = ProcessSupervisor()
    try:
        result = await supervisor.run([sys.executable, "-c", "open('unexpected','w')"], **options)
        child, = children
        assert child.pid == result.pid and not child.is_running()
        assert result.error and "private marker" not in result.error and not supervisor.inspect(None)
        assert not (options["cwd"] / "unexpected").exists()
    finally:
        # If this test regresses, clean up only the exact root this fixture captured.
        for child in children:
            if child.is_running() and child.ppid() == os.getpid():
                child.kill()
                child.wait(5)
        await supervisor.close()


async def test_reader_open_error_reaps_tree_and_does_not_register_missing_artifact(tmp_path, monkeypatch):
    options = config(tmp_path, host=True)
    original = Path.open

    def fail_stderr(path, *args, **kwargs):
        if path.name.endswith("-stderr.txt"):
            raise PermissionError("private command marker")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_stderr)
    supervisor = ProcessSupervisor()
    result = await supervisor.run([sys.executable, "-c", "import time; time.sleep(30)"], **options)
    assert result.unknown and result.error and "private" not in result.error
    assert not psutil.pid_exists(result.pid) and not supervisor.inspect(None)
    assert [a["stream"] for a in result.artifacts] == ["stdout"]
    await supervisor.close()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows MXC supervisor")
@pytest.mark.parametrize("cleanup_failure", [False, True])
async def test_fast_command_never_registers_or_kills_an_unrelated_pid(tmp_path, monkeypatch, cleanup_failure):
    options = config(tmp_path)
    supervisor = ProcessSupervisor()
    observed = []

    class AlreadyExited:
        # Simulate immediate child exit and reuse of the number by an unrelated process.
        pid = os.getpid()
        timed_out = False
        stdout = io.BytesIO(b"finished")
        stderr = io.BytesIO()

        def poll(self):
            return 0

        def wait(self, timeout):
            observed.extend(supervisor.inspect(None))
            return 0

        def kill(self):
            pytest.fail("attempted to kill a reused PID")

        def release_job(self):
            pass

        def close(self):
            pass

    @contextmanager
    def scope(*args):
        yield {}
        if cleanup_failure:
            raise PermissionError("sensitive locked file path")

    monkeypatch.setattr(launch, "prepare_launch", scope)
    monkeypatch.setattr(native, "spawn", lambda *args, **kwargs: AlreadyExited())
    result = await supervisor.run(["unused"], **options)
    assert not observed and result.exit_code == 0 and result.stdout == "finished"
    assert result.unknown is cleanup_failure and not result.not_executed
    if cleanup_failure:
        assert result.error == "Command sandbox cleanup failed."
    await supervisor.close()
