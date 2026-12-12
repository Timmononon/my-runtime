"""Deep Windows Runtime paths must not invalidate a verified subagent deliverable."""
import asyncio
import errno
import hashlib
import os
import tempfile
from pathlib import Path

import pytest
from test_subagent_evidence import assignment, call
from test_subagent_runtime import runtime

from aster.domain import ModelTurn, ToolContext
from aster.engine import FakeModel
from aster.platform.filesystem import atomic_write
from aster.sandbox import SandboxPolicy
from aster.tools.deliverables import DeliverableTool
from aster.tools.files import build_file_tools

pytestmark = [pytest.mark.windows, pytest.mark.skipif(os.name != "nt", reason="Windows path limits")]
NAME = "workbench-report-12345678.html"


def units(path):
    return len(str(path).encode("utf-16-le")) // 2


def nested(root, length):
    remaining = length - units(root) - 1
    if remaining < 1:
        pytest.skip("Temporary root already exceeds the synthetic path depth")
    return root / ("x" * remaining)


async def test_child_writes_and_registers_original_filename_under_deep_runtime():
    # Mirror the user-facing report flow including the full session and run IDs.
    with tempfile.TemporaryDirectory(prefix="aster-") as temporary:
        base = Path(temporary).resolve()
        data_parent = nested(base, 104)
        data_parent.mkdir()
        project = base / "project"
        parent = FakeModel([assignment({"role": "worker"}), ModelTurn("Summary")])
        child = FakeModel([call("write", "file_write", path=NAME, content="verified"),
                           call("present", "present_deliverable", path=NAME, preview=False), ModelTurn("Saved")])
        async with runtime(data_parent, lambda s: child if s.get("_local_task") else parent,
                           tools=[*build_file_tools(), DeliverableTool()], approved=("task_delegate", "file_write")) as c:
            run = await c.submit(c.create_session(project)["id"], "Prepare report", subagents="work")
            result = await c.wait(run["id"], timeout=15)
            worker, = c.tasks.subagent_detail(run["id"])["workers"]
            folder = c.data_dir / "artifacts" / worker["session_id"] / worker["run_id"]
            assert units(folder / ("deliverable-" + "1" * 32) / NAME) >= 260
            assert result.status == "completed" and not worker["gaps"]
            item, = worker["artifacts"]
            actual, record = c.artifact(item["artifact_id"])
            assert actual.parent.parent == folder and actual.name == item["filename"] == NAME
            assert actual.read_bytes() == b"verified"
            assert item["sha256"] == record["sha256"] == hashlib.sha256(b"verified").hexdigest()
            assert record["session_id"] == worker["session_id"] and record["run_id"] == worker["run_id"]
            assert [r["state"] for r in c.store.tool_executions(worker["run_id"])] == ["checkpointed"] * 2


@pytest.mark.parametrize("length", [245, 246, 259, 260])
def test_atomic_write_utf16_boundary_and_cleanup(tmp_path, length, monkeypatch):
    monkeypatch.setattr("aster.platform.filesystem._legacy_win32_paths", lambda: True)
    folder = nested(tmp_path, 205)
    target = folder / ("x" * (length - units(folder) - 7) + "\U0001f4c1.txt")
    assert units(target) == length
    temporary = []
    mkstemp = tempfile.mkstemp

    def record(**kwargs):
        fd, name = mkstemp(**kwargs)
        temporary.append(Path(name))
        return fd, name

    monkeypatch.setattr(tempfile, "mkstemp", record)
    if length == 260:
        with pytest.raises(OSError) as error:
            atomic_write(target, b"no")
        assert error.value.errno == errno.ENAMETOOLONG
        assert not temporary and not folder.exists()
        return
    atomic_write(target, b"first")
    atomic_write(target, b"second")
    assert target.read_bytes() == b"second" and list(folder.iterdir()) == [target]
    assert len(temporary) == 2 and all(p.parent == folder and units(p) < 260 for p in temporary)
    assert all(p.name.startswith(f".{target.name}.") == (length == 245) for p in temporary)


def test_long_path_aware_process_keeps_original_file_contract(tmp_path, monkeypatch):
    monkeypatch.setattr("aster.platform.filesystem._legacy_win32_paths", lambda: False)
    target = nested(tmp_path, 205) / ("x" * 55 + ".txt")

    def stop_before_os_write(**kwargs):
        assert kwargs["dir"] == target.parent and kwargs["prefix"] == f".{target.name}."
        assert kwargs["suffix"] == ".tmp"
        raise PermissionError("fixture stopped at OS boundary")

    monkeypatch.setattr(tempfile, "mkstemp", stop_before_os_write)
    with pytest.raises(PermissionError, match="fixture stopped"):
        atomic_write(target, b"payload")


def test_failed_deep_replace_preserves_existing_output_and_cleans_temp(tmp_path, monkeypatch):
    monkeypatch.setattr("aster.platform.filesystem._legacy_win32_paths", lambda: True)
    target = nested(tmp_path, 220) / NAME
    target.parent.mkdir()
    target.write_bytes(b"original")

    def reject(src, dst):
        assert Path(src).parent == dst.parent == target.parent
        raise PermissionError("controlled sharing failure")

    monkeypatch.setattr(os, "replace", reject)
    with pytest.raises(PermissionError, match="controlled sharing failure"):
        atomic_write(target, b"replacement")
    assert list(target.parent.iterdir()) == [target] and target.read_bytes() == b"original"


@pytest.mark.parametrize("case", ["collision", "too_long", "denied"])
async def test_delivery_rejects_collision_impossible_path_and_ungranted_source(tmp_path, monkeypatch, case):
    monkeypatch.setattr("aster.platform.filesystem._legacy_win32_paths", lambda: True)
    project = tmp_path / "project"
    project.mkdir()
    source = (tmp_path if case == "denied" else project) / NAME
    source.write_text("source")
    folder = nested(tmp_path, 218 if case == "too_long" else 196)
    policy = SandboxPolicy("workspace-write", False, tmp_path / "state", (project,))
    context = ToolContext("sid", "rid", project, folder, asyncio.Event(), services={"sandbox": policy})
    monkeypatch.setattr("aster.tools.deliverables.secrets.token_urlsafe", lambda size: "k" * 16)
    previous = folder / ("d-" + "k" * 16) / NAME
    if case == "collision":
        previous.parent.mkdir(parents=True)
        previous.write_text("existing")
    result = await DeliverableTool().execute({"path": str(source), "preview": False}, context)
    assert result.is_error and not result.artifacts and not result.data and source.read_text() == "source"
    assert result.error_category == {"collision": "io", "too_long": "validation", "denied": "permission"}[case]
    if case == "collision":
        assert previous.read_text() == "existing" and list(folder.iterdir()) == [previous.parent]
    else:
        assert not folder.exists()
