"""Policy binding, cancellation and execution receipts for model-facing commands."""
import asyncio
import dataclasses
import os
import shutil
import sys

import pytest

from aster.customization.skills import SkillRegistry, SkillScope
from aster.domain import ToolCall, ToolContext
from aster.engine.dispatcher import Dispatcher
from aster.platform.processes import ProcessSupervisor
from aster.policy import PermissionPolicy
from aster.sandbox import SandboxPolicy, native
from aster.state import Store
from aster.tools.process import ProcessTool
from aster.tools.registry import Registry


@pytest.fixture
def ctx(tmp_path):
    work, data = tmp_path / "work", tmp_path / "state"
    work.mkdir()
    data.mkdir()
    policy = SandboxPolicy("workspace-write", False, data, (work,))
    return ToolContext("session", "run", work, data / "out", asyncio.Event(), services={"sandbox": policy})


def python(script, **extra):
    return {"executable": sys.executable, "argv": ["-I", "-B", "-c", script], **extra}


@pytest.mark.parametrize("kind", ["missing", "invalid", "wsl", "private", "cwd", "invalid-encoding"])
async def test_no_command_without_explicit_authority(ctx, kind):
    # A bare standalone ProcessTool must not default to the host.
    tool = ProcessTool(ProcessSupervisor())
    args = python("open('ran', 'w')")
    if kind == "missing":
        ctx.services.clear()
    elif kind == "invalid":
        ctx.services["sandbox"] = {"mode": "danger-full-access"}
    elif kind == "wsl":
        args = {"executable": r"C:\Windows\System32\WSL.exe", "argv": ["--version"]}
    elif kind == "private":
        args["env"] = {"VALUE": {"synthetic-sensitive": True}}
    elif kind == "invalid-encoding":
        args["encoding"] = "nonexistent-encoding"
    else:
        args["cwd"] = str(ctx.cwd.parent)
    result = await tool.execute(args, ctx)
    assert result.is_error and result.outcome == "not_executed"
    assert "synthetic-sensitive" not in repr(result) and not (ctx.cwd / "ran").exists()


async def test_restricted_skill_secrets_not_resolved_or_exposed(ctx):
    root = ctx.cwd.parent / "state/skills"
    (root / "example").mkdir(parents=True)
    (root / "example/SKILL.md").write_text(
        "---\nname: example\nsecrets:\n  SAMPLE: env:DO_NOT_READ\n---\nTest only", encoding="utf-8")
    registry = SkillRegistry(root)
    registry.reload()
    scope = SkillScope(registry, secret_resolver=lambda *_: pytest.fail("unapproved credential lookup"))
    ctx.services["skill_scope"] = scope
    tool = ProcessTool(ProcessSupervisor())
    args = python("open('ran','w')", skill_name="example")
    for activated in (False, True):
        if activated:
            scope.activate("example")
        result = await tool.execute(args, ctx)
        assert result.outcome == "not_executed" and result.error_category == "permission"
        assert "DO_NOT_READ" not in repr(result) and not (ctx.cwd / "ran").exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native launch fault injection on Windows")
@pytest.mark.parametrize("started", [True, False])
async def test_dispatch_journals_launch_and_never_retries_unknown(ctx, monkeypatch, started):
    supervisor = ProcessSupervisor()
    store = Store(ctx.cwd.parent / "state/runtime.db")
    ctx.session_id = store.create_session(ctx.cwd)["id"]
    ctx.run_id = store.create_run(ctx.session_id)[0]["id"]
    dispatcher = Dispatcher(Registry([ProcessTool(supervisor)]), store,
                            PermissionPolicy(allowed_tools={"process_exec"}))
    launches = []

    def fail(request, *, cancelled):
        assert not cancelled()
        launches.append(request["containment"])
        entry, = store.tool_executions(ctx.run_id)
        assert entry["state"] == "dispatching"
        raise native.NativeSandboxError("Synthetic backend failure.", started=started)

    monkeypatch.setattr(native, "spawn", fail)
    try:
        command = ToolCall("execute", "process_exec", python("open('ran','w')"))
        result, = await dispatcher.execute([command], ctx)
        assert result.is_error and result.outcome == ("unknown" if started else "not_executed")
        assert result.data["sandbox"] == {"mode": "workspace-write", "backend": "mxc", "network_access": False}
        entry, = store.tool_executions(ctx.run_id)
        assert entry["state"] == ("outcome_unknown" if started else "failed_no_effect")
        if started:
            blocked, = await dispatcher.execute([dataclasses.replace(command, id="another")], ctx)
            assert blocked.outcome == "not_executed" and blocked.error_category == "permission"
        assert launches == ["processcontainer"] and not (ctx.cwd / "ran").exists()
    finally:
        await supervisor.close()
        store.close()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows ProcessContainer integration")
@pytest.mark.parametrize(("backend", "exe"), [("powershell51", "powershell"), ("powershell7", "pwsh")])
async def test_restricted_powershell_with_unicode_and_denied_ancestor(ctx, backend, exe):
    if not shutil.which(exe):
        pytest.skip(f"{backend} is not installed")
    work = ctx.cwd / ".aster/work/ticket/worker"
    work.mkdir(parents=True)
    ctx.services["sandbox"] = dataclasses.replace(ctx.services["sandbox"], worker_dir=work)
    ctx.cwd = work
    supervisor = ProcessSupervisor()
    try:
        result = await ProcessTool(supervisor, shell=True).execute({
            "backend": backend,
            "script": "Set-Content -LiteralPath 'file.txt' -Value 'here'; [Console]::WriteLine('沙箱 中文')",
        }, ctx)
        if native.native_probe()["available"]:
            assert not result.is_error and "沙箱 中文" in result.content, result
            assert (work / "file.txt").read_text().strip() == "here"
            assert result.data["sandbox"]["backend"] == "mxc"
        else:
            assert result.is_error and result.outcome == "not_executed"
            assert not (work / "file.txt").exists()
    finally:
        await supervisor.close()


async def test_unavailable_and_invalid_launch_never_dispatch_to_host(ctx, monkeypatch):
    def unavailable():
        raise native.NativeSandboxError("Windows MXC is unavailable.", started=False)

    monkeypatch.setattr(native, "_sdk", unavailable)
    supervisor = ProcessSupervisor()
    try:
        for command in (python("open('ran','w')"), {"executable": "missing-program", "argv": []}):
            result = await ProcessTool(supervisor).execute(command, ctx)
            assert result.is_error and result.outcome == "not_executed" and result.data["pid"] is None
            assert not (ctx.cwd / "ran").exists()
    finally:
        await supervisor.close()
