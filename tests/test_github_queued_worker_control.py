"""Offline GitHub ticket controls never create or replace a Worker's directory."""
from pathlib import Path

import pytest
from test_github_worker_context import runtime, worker


async def test_prelaunch_discovery_is_local_and_does_not_initialize_a_workspace(tmp_path):
    async with runtime(tmp_path) as (c, source, remote, clock):
        ticket, sid = worker(c, source, clock, role="reader")
        path = Path(ticket["workers"][0]["cwd"])
        assert not path.exists()
        result = await c.execute_session_tool(sid, "github_read", {"resource": "sources"})
        assert not result.is_error and result.data["sources"][0]["source_id"] == source["id"]
        assert not path.exists() and not remote.requests
        item, = c.tasks.get_ticket(ticket["id"])["workers"]
        assert item["state"] == "queued" and item["run_id"] is None
        action, = c.store.list_runs(sid)
        receipt, = c.store.tool_executions(action["id"])
        assert receipt["tool_name"] == "github_read" and receipt["state"] == "checkpointed"


@pytest.mark.parametrize("case", ["different_tool", "different_origin", "unacknowledged", "started"])
async def test_no_missing_directory_exception_outside_a_new_github_control(tmp_path, case):
    async with runtime(tmp_path) as (c, source, remote, clock):
        ticket, sid = worker(c, source, clock)
        item, = ticket["workers"]
        path = Path(item["cwd"])
        if case == "started":
            await c.tasks.tick(ticket_id=ticket["id"])
            rid = c.tasks.get_ticket(ticket["id"])["workers"][0]["run_id"]
            assert (await c.wait(rid, timeout=8)).status == "completed"
            assert path.resolve().is_relative_to(tmp_path.resolve()) and path.is_dir()
            path.rmdir()
        elif case == "unacknowledged":
            # The run exists but the scheduler has not yet attached its ID.
            run, _ = c.store.create_run(sid, request_id=f"local-task:{item['id']}:0")
            c.store.set_run_status(run["id"], "failed")
        assert not path.exists()
        name, args = (("task_list", {}) if case == "different_tool" else ("github_read", {"resource": "sources"}))
        result = await c.execute_session_tool(sid, name, args, source="mcp_client" if case == "different_origin" else "operator")
        assert result.is_error and result.outcome == "not_executed"
        assert not c.store.tool_executions(c.store.list_runs(sid)[0]["id"])
        assert not path.exists() and not remote.requests
