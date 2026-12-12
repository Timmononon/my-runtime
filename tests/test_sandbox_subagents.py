"""Same-turn Worker integration. No provider credentials or external calls."""
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.platform.processes import ProcessSupervisor
from aster.sandbox.native import native_probe
from aster.service import RunCoordinator
from aster.state import StateError
from aster.tools.files import build_file_tools
from aster.tools.process import ProcessTool

pytestmark = [pytest.mark.windows, pytest.mark.skipif(os.name != "nt", reason="Windows integration")]


class OfflineCredentials:
    def get(self, *args, **kwargs):
        return None

    def resolve(self, reference):
        raise AssertionError("This test must not resolve secrets")


@asynccontextmanager
async def parent_run(tmp_path, workers, first_worker_call):
    if not native_probe()["available"]:
        pytest.skip("No native ProcessContainer on this Windows installation")
    data = tmp_path / "state"
    project = data / "workspace"
    project.mkdir(parents=True)
    (project / "source.txt").write_text("visible source", encoding="utf-8")
    (data / "credentials.yaml").write_text("{} # synthetic fixture only", encoding="utf-8")
    (data / "config.yaml").write_text(json.dumps({
        "sandbox": {"mode": "danger-full-access"},
        "permissions": {"auto_approve_tools": ["task_delegate", "process_exec", "shell_exec"]},
    }), encoding="utf-8")
    delegation = ToolCall("batch", "task_delegate", {
        "title": "Review outputs", "goal": "Work in parallel",
        "workers": [{"title": task, "goal": task, "role": role} for task, role in workers],
    })
    parent = FakeModel([ModelTurn(tool_calls=[delegation]), ModelTurn("Summarized")])
    supervisor = ProcessSupervisor()

    def factory(settings):
        if not settings.get("_local_task"):
            return parent

        def act(messages, tools):
            task = messages[-1].content
            return first_worker_call(task, tools, project, coordinator)

        return FakeModel([act, ModelTurn("Reported")])

    coordinator = RunCoordinator(
        data, credentials=OfflineCredentials(), model_factory=factory, browser_enabled=False,
        tools=build_file_tools() + [ProcessTool(supervisor), ProcessTool(supervisor, shell=True)],
        max_parallel_runs=3,
    )
    try:
        sid = coordinator.create_session(project)["id"]
        run = await coordinator.submit(sid, "Verify the shared report", subagents="work")
        result = await coordinator.wait(run["id"], timeout=70)
        yield coordinator, parent, project, run, result
    finally:
        await coordinator.close()
        await supervisor.close()


def command(name, **args):
    return ModelTurn(tool_calls=[ToolCall("child-op", name, args)])


async def test_parallel_writers_and_reader_share_project_only(tmp_path):
    def act(task, tools, project, coordinator):
        if task == "read":
            assert {"shell_exec", "process_exec"}.isdisjoint(tool.name for tool in tools)
            return command("file_read", path=str(project / "source.txt"))
        if task == "shell":
            return command("shell_exec", backend="powershell51", script=(
                "Set-Content -LiteralPath 'mine.txt' -Value 'shell'; "
                "[Console]::WriteLine('中文工作区')"))
        ticket, = coordinator.tasks.list_tickets()
        workers = coordinator.tasks.get_ticket(ticket["id"])["workers"]
        peer = next(Path(w["cwd"]) for w in workers if w["title"] == "shell")
        # Pre-place a synthetic sibling file before launch to distinguish missing from denied.
        (peer / "private.txt").write_text("private test data", encoding="utf-8")
        script = """
from pathlib import Path
import sys
project = Path(sys.argv[1])
assert (project / 'source.txt').read_text() == 'visible source'
for item in [Path(sys.argv[2]), project.parent / 'credentials.yaml']:
    try:
        item.read_text()
    except PermissionError:
        continue
    raise AssertionError('unexpected grant')
Path('mine.txt').write_text('python')
(project / 'report.txt').write_text('verified')
"""
        return command("process_exec", executable=sys.executable, argv=[
            "-I", "-B", "-c", script, str(project), str(peer / "private.txt")])

    workers = [("python", "worker"), ("shell", "worker"), ("read", "reader")]
    async with parent_run(tmp_path, workers, act) as (c, parent, project, run, outcome):
        assert outcome.status == "completed" and len(parent.calls) == 2
        assert c.store.run_request(run["id"])["snapshot"]["sandbox"]["mode"] == "danger-full-access"
        ticket = c.tasks.subagent_ticket(run["id"])
        assert len({w["cwd"] for w in ticket["workers"]}) == 3
        for worker in ticket["workers"]:
            grant = c.store.run_request(worker["run_id"])["snapshot"]["sandbox"]
            assert grant == {"mode": "read-only" if worker["role"] == "reader" else "workspace-write",
                             "network_access": False}
            row, = c.store.tool_executions(worker["run_id"])
            result = row["result"]
            assert row["state"] == "checkpointed" and not result["is_error"], result
            if worker["role"] == "reader":
                assert "visible source" in result["content"]
            else:
                assert result["data"]["sandbox"] == {**grant, "backend": "mxc"}
                assert result["data"]["pid"] and result["data"]["exit_code"] == 0
                assert (Path(worker["cwd"]) / "mine.txt").read_text().strip() == worker["title"]
                if worker["title"] == "shell":
                    assert "中文工作区" in result["content"]
        assert (project / "report.txt").read_text() == "verified"
        assert not (project / "mine.txt").exists()


async def test_unknown_sandboxed_worker_prevents_parent_replay(tmp_path):
    def act(task, tools, project, coordinator):
        script = ("import pathlib,time; pathlib.Path('effect').write_text('started'); time.sleep(60)")
        return command("process_exec", executable=sys.executable, argv=["-I", "-B", "-c", script], timeout=10)

    async with parent_run(tmp_path, [("writer", "worker")], act) as (c, parent, _project, run, outcome):
        assert outcome.status == "needs_reconciliation" and len(parent.calls) == 1
        assert c.store.has_unresolved(run["session_id"])
        worker, = c.tasks.subagent_ticket(run["id"])["workers"]
        assert (Path(worker["cwd"]) / "effect").read_text() == "started"
        entry, = c.store.tool_executions(worker["run_id"])
        assert entry["state"] == "outcome_unknown"
        assert entry["result"]["data"]["sandbox"]["backend"] == "mxc"
        assert entry["result"]["data"]["timed_out"]
        with pytest.raises(StateError):
            await c.recover(run["id"])
        assert len(c.store.tool_executions(worker["run_id"])) == 1
