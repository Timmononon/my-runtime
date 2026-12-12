"""Exercise directory profiles against the shipping Windows process backend."""
import dataclasses
import os
import sys

import pytest

from aster.platform.processes import ProcessSupervisor
from aster.sandbox.native import native_probe
from aster.sandbox.paths import filesystem_rules, workspace_path
from aster.sandbox.policy import SandboxPolicy

pytestmark = [pytest.mark.windows, pytest.mark.skipif(os.name != "nt", reason="Windows MXC")]


def setup_workspace(tmp_path, isolated):
    data, project, library = tmp_path / "data", tmp_path / "source", tmp_path / "library"
    data.mkdir()
    project.mkdir()
    library.mkdir()
    (library / "input.txt").write_text("external")
    (project / "original.txt").write_text("original")
    copy = project / ".aster" / "work" / "ticket" / "worker"
    sibling = copy.parent / "other"
    sibling.mkdir(parents=True)
    (sibling / "private.txt").write_text("sibling")
    for base in (project, copy):
        for name in ("input", "results", "results/protected", "results/hidden"):
            (base / name).mkdir(parents=True)
            (base / name / "read.txt").write_text("visible")
        (base / "results" / ".env").write_text("private synthetic fixture")
    return SandboxPolicy(
        "workspace-write", False, data, (project, library), workspace=project,
        isolated_worker=isolated, worker_dir=copy if isolated else None, profile="research",
        directories={"read_only": ["input", "results/protected"], "read_write": ["results", str(library)],
                     "deny": ["results/hidden"]},
    )


@pytest.mark.parametrize("isolated", [False, True])
async def test_real_windows_command_tracks_nested_and_mapped_authority(tmp_path, isolated):
    if not native_probe()["available"]:
        pytest.skip("Requires Windows BaseContainer")
    policy = setup_workspace(tmp_path, isolated)
    project, library = policy.roots
    cwd = policy.worker_dir or project
    script = """
from pathlib import Path
import sys
project, library = map(Path, sys.argv[1:3])
isolated = sys.argv[3] == 'yes'
assert Path("input/read.txt").read_text() == "visible"
assert Path("results/protected/read.txt").read_text() == "visible"
assert (library / "input.txt").read_text() == "external"
Path("results/checked.txt").write_text("done")
def rejected(action, path):
    try:
        action(path)
    except PermissionError:
        return
    raise AssertionError("unexpected access " + str(path))
for item in ("root.txt", "input/new.txt", "results/protected/new.txt", "results/hidden/new.txt"):
    rejected(lambda path: path.write_text("not allowed"), Path(item))
for item in ("results/hidden/read.txt", "results/.env"):
    rejected(Path.read_text, Path(item))
rejected(Path.read_text, project / ".aster/work/ticket/other/private.txt")
if isolated:
    rejected(Path.read_text, project / "original.txt")
    rejected(lambda path: path.write_text("not allowed"), project / "results/wrong.txt")
    rejected(lambda path: path.write_text("not allowed"), library / "write.txt")
else:
    (library / "write.txt").write_text("granted")
print("checked")
"""
    supervisor = ProcessSupervisor()
    try:
        args = [sys.executable, "-I", "-B", "-c", script, str(project), str(library), "yes" if isolated else "no"]
        result = await supervisor.run(args, cwd=cwd, artifact_dir=policy.data_dir / "artifacts", sandbox=policy)
        assert result.exit_code == 0 and "checked" in result.stdout, result.error or result.stderr
    finally:
        await supervisor.close()
    assert (cwd / "results/checked.txt").read_text() == "done"
    assert (library / "write.txt").exists() == (not isolated)
    if isolated:
        assert not (project / "results/checked.txt").exists() and not (project / "results/wrong.txt").exists()


def test_profile_rejects_redirected_writable_path_and_aliases(tmp_path):
    import _winapi

    policy = setup_workspace(tmp_path, False)
    project, library = policy.roots
    junction = project / "link"
    _winapi.CreateJunction(str(library), str(junction))
    try:
        redirected = dataclasses.replace(policy, directories={"read_write": ["link"]})
        with pytest.raises(PermissionError):
            workspace_path(redirected, "link/data.txt", project, write=True, must_exist=False)
        with pytest.raises(PermissionError):
            filesystem_rules(redirected)
    finally:
        junction.rmdir()
