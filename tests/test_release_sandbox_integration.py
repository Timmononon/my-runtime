"""Exercise the combined sandbox and supervision boundaries with temporary state."""
import json
import os
import sys
from pathlib import Path

import pytest
from test_subagent_evidence import assignment, call
from test_subagent_runtime import runtime

from aster.domain import ModelTurn
from aster.engine import FakeModel
from aster.platform.processes import ProcessSupervisor
from aster.sandbox.native import native_probe
from aster.sandbox.paths import filesystem_rules, workspace_path
from aster.tools.files import build_file_tools
from aster.tools.process import ProcessTool

READ_ONLY = {"mode": "read-only", "network_access": False}


async def test_read_only_parent_rejects_mandatory_outputs_before_worker_admission(tmp_path):
    project = tmp_path / "project"
    parent = FakeModel([assignment({"role": "worker", "required_writes": ["out.txt"]}), ModelTurn("Summary")])
    child = FakeModel([ModelTurn("Should not run")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent,
                       tools=build_file_tools(), approved=("task_delegate", "file_write")) as c:
        run = await c.submit(c.create_session(project)["id"], "Save a file", subagents="work", sandbox_mode="read-only")
        result = await c.wait(run["id"], timeout=10)
        assert result.status == "failed"
        assert not c.tasks.list_tickets() and not child.calls and not list(project.iterdir())


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
async def test_redirected_worker_parent_is_rejected_before_creating_a_directory(tmp_path):
    import _winapi

    project = tmp_path / "project"
    (project / ".aster").mkdir(parents=True)
    moved = project / "elsewhere"
    moved.mkdir()
    junction = project / ".aster" / "work"
    _winapi.CreateJunction(str(moved), str(junction))
    parent = FakeModel([assignment({"role": "worker"}), ModelTurn("Summary")])
    child = FakeModel([ModelTurn("Should not run")])
    try:
        async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent) as c:
            run = await c.submit(c.create_session(project)["id"], "Write", subagents="work")
            result = await c.wait(run["id"], timeout=10)
            assert not list(moved.iterdir()) and not child.calls
            assert result.status == "failed" and not c.tasks.list_tickets()
    finally:
        junction.rmdir()


@pytest.mark.parametrize("mode", ["review", "work"])
async def test_read_only_group_uses_independent_empty_directories_and_exact_grants(tmp_path, mode):
    project = tmp_path / "sources"
    project.mkdir()
    source = project / "allowed.txt"
    source.write_text("expected content")
    parent = FakeModel([])
    children = []

    def factory(settings):
        if not (binding := settings.get("_local_task")):
            return parent
        path = binding["attachment_grants"][0]["attachment_id"] if binding["attachment_grants"] else str(source)
        model = FakeModel([call("list", "directory_list", path="."), call("read", "file_read", path=path),
                           ModelTurn("Observation")])
        children.append(model)
        return model

    async with runtime(tmp_path, factory, tools=build_file_tools(), capacity=3) as c:
        (c.data_dir / "config.yaml").write_text(json.dumps({"sandbox": {"mode": "danger-full-access"},
            "permissions": {"auto_approve_tools": ["task_delegate", "file_write"]}}))
        sid = c.create_session(project)["id"]
        aid = c.attachments.register_bytes(sid, "input.txt", b"selected attachment")["attachment_id"]
        parent.turns.extend([assignment({"role": "worker" if mode == "work" else "reader",
                                        "attachments": [aid], "required_reads": [aid]},
                                       {"required_reads": ["allowed.txt"]}), ModelTurn("Summary")])
        run = await c.submit(sid, "Compare", subagents=mode, sandbox_mode="read-only" if mode == "work" else None,
                             attachments=[aid], subagent_options={"share_attachments": [aid], "verify": True})
        result = await c.wait(run["id"], timeout=15)
        assert result.status == "completed", result.error
        workers = c.tasks.subagent_detail(run["id"])["workers"]
        assert list(project.iterdir()) == [source]
        assert len({w["cwd"] for w in workers}) == len(children) == 3
        assert sum("selected attachment" in str(m.calls) for m in children) == 1
        for w in workers:
            root = Path(w["cwd"])
            child = c.store.run_request(w["run_id"])
            binding = c.tasks.worker_binding(w["session_id"])
            assert w["sandbox"] == child["snapshot"]["sandbox"] == READ_ONLY
            assert child["snapshot"]["allowed_roots"] == [str(project)]
            assert root.is_relative_to(c.data_dir) and not list(root.iterdir())
            policy, _ = c._sandbox_for_run(child["snapshot"], child, binding, c.store.get_session(w["session_id"]), w["run_id"])
            assert set(filesystem_rules(policy)["readonlyPaths"]) == {str(project), str(root)}
            assert workspace_path(policy, ".", root, must_exist=True, write=False) == root
            sibling = next(Path(other["cwd"]) for other in workers if other["id"] != w["id"])
            for item in (root.parent, sibling, c.data_dir / "config.yaml", root / "fake.txt"):
                with pytest.raises(PermissionError):
                    workspace_path(policy, str(item), root, must_exist=False, write=False)
            with pytest.raises(PermissionError):
                workspace_path(policy, str(source), root, must_exist=True, write=True)
            assert [e["result"]["is_error"] for e in c.store.tool_executions(w["run_id"])] == [False, False]


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows native sandbox")
async def test_actual_read_only_command_cannot_enter_runtime_or_write_to_source(tmp_path):
    if not native_probe()["available"]:
        pytest.skip("ProcessContainer unavailable")
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.txt").write_text("known source")
    parent = FakeModel([assignment({}, {"role": "worker"}), ModelTurn("Summary")])
    probe = """
from pathlib import Path
import sys
project, cwd, sibling, config = map(Path, sys.argv[1:])
assert Path.cwd() == cwd
assert (project/'project.txt').read_text() == 'known source'
for operation in (lambda: list(sibling.iterdir()), lambda: list(cwd.parent.iterdir()),
                  lambda: config.read_text(), lambda: (cwd/'blocked').write_text('no'),
                  lambda: (project/'blocked').write_text('no')):
    try:
        operation()
    except PermissionError:
        continue
    raise AssertionError('unexpected access')
print('isolated')
"""

    def factory(settings):
        if not (binding := settings.get("_local_task")):
            return parent
        if binding["role"] == "reader":
            return FakeModel([ModelTurn("Checked")])
        sibling = c.tasks.subagent_ticket(binding["parent_run_id"])["workers"][0]["cwd"]
        return FakeModel([call("check", "process_exec", executable=sys.executable, argv=[
            "-I", "-B", "-c", probe, str(project), settings["cwd"], sibling, str(c.data_dir / "config.yaml")]),
            ModelTurn("Checked")])

    supervisor = ProcessSupervisor()
    try:
        async with runtime(tmp_path, factory, capacity=2, tools=[ProcessTool(supervisor)],
                           approved=("task_delegate", "process_exec")) as c:
            run = await c.submit(c.create_session(project)["id"], "Check", subagents="work", sandbox_mode="read-only")
            result = await c.wait(run["id"], timeout=45)
            child = c.tasks.subagent_ticket(run["id"])["workers"][1]
            receipt, = c.store.tool_executions(child["run_id"])
            assert result.status == "completed" and "isolated" in receipt["result"]["content"], receipt["result"]
            assert receipt["result"]["data"]["sandbox"] == {**READ_ONLY, "backend": "mxc"}
            assert not (project / ".aster").exists() and not (project / "blocked").exists()
    finally:
        await supervisor.close()
