"""An attended worker can inspect a read-only workspace without changing it."""
import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest
from test_subagent_runtime import delegate, runtime

from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.platform.processes import ProcessSupervisor
from aster.sandbox import native
from aster.state import StateError
from aster.tools.files import build_file_tools
from aster.tools.process import ProcessTool


@pytest.mark.parametrize("operator_read_only", [True, False])
async def test_edited_output_conflict_keeps_the_same_approval_and_budget(tmp_path, operator_read_only):
    work = tmp_path / "workspace"
    work.mkdir()
    source = work / "source.txt"
    source.write_text("verified", encoding="utf-8")
    proposal = delegate("Inspect", role="worker")
    parent = FakeModel([proposal, ModelTurn("Combined")])
    child = FakeModel([ModelTurn(tool_calls=[ToolCall("read", "file_read", {"path": str(source)})]),
                       ModelTurn("Verified")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent, tools=build_file_tools()) as c:
        if operator_read_only:
            config = c.data_dir / "config.yaml"
            cfg = json.loads(config.read_text(encoding="utf-8"))
            cfg["sandbox"] = {"mode": "read-only"}
            config.write_text(json.dumps(cfg), encoding="utf-8")
        sid = c.create_session(work)["id"]
        run = await c.submit(sid, "Inspect", subagents="work", subagent_options={"edit_plan": True},
                             sandbox_mode="workspace-write" if operator_read_only else "read-only")
        rid = run["id"]
        async with asyncio.timeout(6):
            while not (pending := c.store.pending_requests(rid)):
                await asyncio.sleep(0.01)
        assert "Do not assign file changes or declare required_writes" in parent.calls[0]["system"]
        pid = pending[0]["id"]
        edited = delegate("Check one file", role="worker").tool_calls[0].arguments
        worker, = edited["workers"]
        worker["required_writes"] = ["result.txt"]
        before = c.store.run_budget(rid)
        with pytest.raises(ValueError):
            c.approvals.approve_plan(pid, edited)
        assert c.store.get_pending(pid)["state"] == "pending" and c.store.run_budget(rid) == before
        assert not c.tasks.list_tickets() and not c.store.tool_executions(rid) and not child.calls
        del worker["required_writes"]
        worker["required_reads"] = [str(source)]
        assert c.approvals.approve_plan(pid, edited)
        result = await c.wait(rid, timeout=8)
        assert result.status == "completed", result
        ticket = c.tasks.subagent_detail(rid)
        item, = ticket["workers"]
        assert item["role"] == "worker" and item["file_reads"][0]["path"] == str(source)
        captured = c.store.run_request(item["run_id"])
        assert captured["snapshot"]["allowed_roots"] == [str(work)]
        assert captured["snapshot"]["sandbox"] == {"mode": "read-only", "network_access": False}
        binding = c.tasks.worker_binding(item["session_id"])
        assert binding["runtime_worker"] is True
        expected = c.data_dir / "subagent-work" / ticket["id"] / item["id"]
        assert Path(item["cwd"]) == expected and not list(expected.iterdir())
        assert list(work.iterdir()) == [source]
        session = c.store.get_session(item["session_id"])
        other = str(expected.with_name("worker_" + "f" * 32))
        with pytest.raises(StateError):
            c._sandbox_for_run({**captured["snapshot"], "cwd": other}, captured, binding,
                               {**session, "cwd": other}, item["run_id"])


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt" or not shutil.which("powershell"), reason="Requires Windows PowerShell 5.1")
async def test_read_only_powershell_uses_its_own_cwd_and_reads_the_granted_source(tmp_path):
    if not native.native_probe()["available"]:
        pytest.skip("Requires Windows ProcessContainer")
    work = tmp_path / "workspace"
    work.mkdir()
    source = work / "fixture.txt"
    source.write_text("project-data", encoding="utf-8")
    path = str(source).replace("'", "''")
    script = ("[Console]::WriteLine((Get-Location).ProviderPath); "
              f"[Console]::WriteLine((Get-Content -Raw -LiteralPath '{path}'))")
    parent = FakeModel([delegate("Check the local fixture", role="worker"), ModelTurn("Done")])
    child = FakeModel([ModelTurn(tool_calls=[ToolCall("check", "shell_exec", {
        "backend": "powershell51", "script": script, "timeout": 20})]), ModelTurn("Checked")])
    supervisor = ProcessSupervisor()
    try:
        async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent,
                           tools=[ProcessTool(supervisor, shell=True)], approved=("task_delegate", "shell_exec")) as c:
            sid = c.create_session(work)["id"]
            run = await c.submit(sid, "Inspect", subagents="work", sandbox_mode="read-only")
            outcome = await c.wait(run["id"], timeout=35)
            ticket = c.tasks.subagent_detail(run["id"])
            worker, = ticket["workers"]
            receipt, = c.store.tool_executions(worker["run_id"])
            result = receipt["result"]
            assert outcome.status == "completed" and not result["is_error"], result
            assert result["data"]["sandbox"] == {"mode": "read-only", "backend": "mxc", "network_access": False}
            assert "project-data" in result["content"] and worker["cwd"].casefold() in result["content"].casefold()
            assert list(work.iterdir()) == [source]
    finally:
        await supervisor.close()
