"""Scenario tests with a recording command tool. No native process or provider is invoked."""
import asyncio
import json
from pathlib import Path

import pytest
import yaml

from aster.domain import ModelTurn, ToolCall, ToolResult, ToolSpec
from aster.engine import FakeModel
from aster.service import RunCoordinator
from aster.service.coordinator import ConfigurationError
from aster.state import StateError
from aster.tools.files import build_file_tools

OFFLINE = {"mode": "workspace-write", "network_access": False}
FULL = {"mode": "danger-full-access", "network_access": True}
READER = {"mode": "read-only", "network_access": False}


class CommandProbe:
    def __init__(self, name="process_exec"):
        self.spec = ToolSpec(name, "Check authorized dispatch", {"type": "object"}, risk="execute")
        self.calls = []

    async def execute(self, arguments, context):
        store = context.services["store"]
        assert store.tool_execution(context.services["tool_execution_id"])["state"] == "dispatching"
        await asyncio.to_thread(context.services["sandbox_guard"])
        self.calls.append(context.services["sandbox"])
        return ToolResult("Recorded command")


def config(data_dir, **settings):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")


@pytest.mark.parametrize("change", ["revoke", "widen", "cancel", "deny_tool"])
async def test_live_authority_is_rechecked_after_approval_and_snapshots_are_immutable(tmp_path, change):
    probe = CommandProbe()
    model = FakeModel([ModelTurn(tool_calls=[ToolCall("test-id", "process_exec", {})]), ModelTurn("done")])
    runtime = RunCoordinator(tmp_path / "state", model_factory=lambda _: model, tools=[probe])
    try:
        sid = runtime.create_session(tmp_path / "work")["id"]
        run = await runtime.submit(sid, "run the probe")
        rid = run["id"]
        async with asyncio.timeout(6):
            while not (items := runtime.store.pending_requests(rid)):
                await asyncio.sleep(0.01)
        assert not probe.calls and not runtime.store.tool_executions(rid)
        assert items[0]["payload"]["sandbox"] == OFFLINE
        assert "Command sandbox: workspace-write" in model.calls[0]["system"]
        assert "Command sandbox" not in runtime.store.get_run(rid)["system"]
        if change == "revoke":
            config(runtime.data_dir, sandbox=READER)
        elif change == "deny_tool":
            config(runtime.data_dir, permissions={"denied_tools": ["process_exec"]})
        elif change == "widen":
            config(runtime.data_dir, sandbox=FULL)
        if change == "cancel":
            runtime.cancel(rid)
        else:
            assert runtime.approvals.resolve(items[0]["id"], True)
        outcome = await runtime.wait(rid, timeout=6)
        assert outcome.status == ("cancelled" if change == "cancel" else "completed")
        assert runtime.store.run_request(rid)["snapshot"]["sandbox"] == OFFLINE
        assert "Command sandbox" not in str(runtime.store.history(sid))
        if change == "widen":
            assert len(probe.calls) == 1 and probe.calls[0].restricted and not probe.calls[0].network_access
            assert runtime.store.tool_executions(rid)[0]["state"] in ("committed", "checkpointed")
        else:
            assert not probe.calls and not runtime.store.tool_executions(rid)
    finally:
        await runtime.close()


async def test_tool_started_sink_can_revoke_before_invoke_without_replaying(tmp_path):
    probe = CommandProbe()
    runtime = RunCoordinator(tmp_path / "state", tools=[probe], model_factory=lambda _: FakeModel([]))
    try:
        sid = runtime.create_session(tmp_path / "work")["id"]

        async def revoke(kind, payload):
            if kind == "tool.started":
                config(runtime.data_dir, sandbox=READER)

        result = await runtime.execute_session_tool(sid, "process_exec", {}, emit=revoke, approved=True)
        assert result.is_error and result.outcome == "not_executed" and not probe.calls
        runs = runtime.store.list_runs(sid)
        assert runtime.store.tool_executions(runs[0]["id"])[0]["state"] == "failed_no_effect"
        assert not runtime.store.has_unresolved(sid)
    finally:
        await runtime.close()


async def test_revoked_unrestricted_read_cannot_use_the_old_path_policy_after_a_model_wait(tmp_path):
    config(tmp_path / "state", sandbox=FULL)

    def revoke(messages, tools):
        config(tmp_path / "state", sandbox=OFFLINE)
        return ModelTurn(tool_calls=[ToolCall("read", "file_read", {"path": ".env"})])

    model = FakeModel([revoke, ModelTurn("done")])
    runtime = RunCoordinator(tmp_path / "state", tools=build_file_tools(), model_factory=lambda _: model)
    try:
        sid = runtime.create_session(tmp_path / "work")["id"]
        (tmp_path / "work" / ".env").write_text("private-fixture")
        run = await runtime.submit(sid, "read")
        assert (await runtime.wait(run["id"], timeout=6)).status == "completed"
        messages = runtime.store.history(sid)
        assert any(item.role == "tool" and item.metadata["outcome"] == "not_executed" for item in messages)
        assert "private-fixture" not in str(messages) and not runtime.store.tool_executions(run["id"])
    finally:
        await runtime.close()


async def test_operator_approval_cannot_grant_writes_or_wsl_to_a_read_only_run(tmp_path):
    shell, process = CommandProbe("shell_exec"), CommandProbe()
    config(tmp_path / "state", sandbox=READER)
    runtime = RunCoordinator(tmp_path / "state", tools=build_file_tools() + [shell, process],
                             model_factory=lambda _: FakeModel([]))
    try:
        workspace = tmp_path / "work"
        sid = runtime.create_session(workspace)["id"]
        for name, args in [
            ("file_write", {"path": "result.txt", "content": "unexpected"}),
            ("file_edit", {"path": "result.txt", "old_text": "old", "new_text": "new", "expected_hash": "abc"}),
            ("archive_extract", {"path": "test.zip", "destination": "out"}),
            ("process_exec", {"executable": r"C:\Windows\System32\WSL.EXE"}),
            ("shell_exec", {"backend": "wsl"}),
        ]:
            result = await runtime.execute_session_tool(sid, name, args, approved=True, unattended=False)
            assert result.outcome == "not_executed" and result.error_category == "permission", result
        assert not list(workspace.iterdir()) and not shell.calls and not process.calls
        assert not runtime.store.pending_requests()
    finally:
        await runtime.close()


async def test_background_legacy_capture_and_recovery_cannot_inherit_host_access(tmp_path):
    probe = CommandProbe()
    config(tmp_path / "state", sandbox=FULL, permissions={"auto_approve_tools": ["process_exec"]})
    ids = iter(("attended", "unattended", "legacy", "recovered"))
    runtime = RunCoordinator(tmp_path / "state", tools=[probe], model_factory=lambda _: FakeModel([
        ModelTurn(tool_calls=[ToolCall(next(ids), "process_exec", {})]), ModelTurn("done")]))
    try:
        sid = runtime.create_session(tmp_path / "work")["id"]
        captured = runtime.capture_automation_execution(sid)
        captured["snapshot"].pop("sandbox")
        before = json.dumps(captured, sort_keys=True)
        for opts in ({}, {"unattended": True}, {"execution_snapshot": captured, "unattended": True}):
            run = await runtime.submit(sid, "inspect", **opts)
            result = await runtime.wait(run["id"], timeout=5)
            assert result.status == "completed", result.error
        assert [call.mode for call in probe.calls] == ["danger-full-access", "workspace-write", "workspace-write"]
        assert json.dumps(captured, sort_keys=True) == before
        # Rebuild an old unattended run as recovery would, retaining its original bytes.
        payload = runtime.store.run_request(run["id"])
        del payload["snapshot"]["sandbox"]
        _, services, _ = await runtime._build_engine(run, payload)
        assert services["sandbox"].restricted and not services["sandbox"].network_access
        assert "sandbox" not in payload["snapshot"]
    finally:
        await runtime.close()


async def test_worker_ceiling_is_durable_and_source_revocation_invalidates_a_ticket(tmp_path):
    config(tmp_path / "state", sandbox=FULL)
    runtime = RunCoordinator(tmp_path / "state", tools=[], model_factory=lambda _: FakeModel([]))
    try:
        sid = runtime.create_session(tmp_path / "work")["id"]
        ticket = runtime.tasks.create_ticket(sid, "parallel", "test", workers=[
            {"title": "write", "goal": "produce"}, {"title": "review", "goal": "check", "role": "reader"}])
        for worker, expected in zip(ticket["workers"], (OFFLINE, READER), strict=True):
            pin = runtime.tasks.worker_execution(worker["session_id"])
            assert pin["snapshot"]["sandbox"] == expected
            binding = runtime.tasks.worker_binding(worker["session_id"])
            session = runtime.store.get_session(worker["session_id"])
            sandbox, guard = runtime._sandbox_for_run(pin["snapshot"], {**pin, "unattended": False}, binding, session, None)
            assert sandbox.worker_dir == Path(worker["cwd"])
            assert sandbox.workspace == tmp_path / "work"
            await asyncio.to_thread(guard)
        config(runtime.data_dir, sandbox=READER)
        with pytest.raises(StateError, match="authority changed"):
            runtime.tasks.worker_execution(session["id"])
        with pytest.raises(PermissionError, match="Sandbox authority changed"):
            await asyncio.to_thread(guard)
    finally:
        await runtime.close()


@pytest.mark.parametrize("narrower", [True, False])
async def test_source_workspace_is_metadata_only_and_never_replaces_effective_grants(tmp_path, narrower):
    workspace = tmp_path / "work"
    granted = (workspace / "subproject") if narrower else tmp_path
    granted.mkdir(parents=True, exist_ok=True)
    config(tmp_path / "state", allowed_roots=[str(tmp_path)])
    config(tmp_path / "state" / "agents" / "default", allowed_roots=[str(granted)])
    probe = CommandProbe()
    runtime = RunCoordinator(tmp_path / "state", tools=[probe], model_factory=lambda _: FakeModel([]))
    try:
        sid = runtime.create_session(workspace)["id"]
        result = await runtime.execute_session_tool(sid, "process_exec", {}, approved=True)
        assert not result.is_error
        assert probe.calls[0].roots == (granted,) and probe.calls[0].workspace == workspace
    finally:
        await runtime.close()


@pytest.mark.parametrize("source", ["project", "override", "remove_hook", "remove_required"])
async def test_project_and_run_cannot_replace_host_extension_authority(tmp_path, source):
    runtime = RunCoordinator(tmp_path / "state", tools=[], model_factory=lambda _: FakeModel([]))
    try:
        sid = runtime.create_session(tmp_path / "work", project_id="p")["id"]
        overrides = {}
        if source == "project":
            config(runtime.data_dir / "projects" / "p", hooks=[{"event": "PreToolUse", "executable": "unused"}])
        elif source == "override":
            overrides = {"mcp_servers": [{"name": "injected", "command": "unused"}]}
        elif source == "remove_hook":
            config(runtime.data_dir, hooks=[{"event": "PreToolUse", "executable": "unused"}])
            config(runtime.data_dir / "agents" / "default", hooks=[])
        else:
            config(runtime.data_dir, mcp_servers=[{"name": "required", "command": "unused", "required": True}])
            overrides = {"mcp_servers": []}
        with pytest.raises(ConfigurationError):
            await runtime.submit(sid, "no discovery", overrides=overrides)
        assert not runtime.store.list_runs(sid)
    finally:
        await runtime.close()
