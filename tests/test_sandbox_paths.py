import asyncio
import dataclasses
import json
import os
import zipfile
from pathlib import Path

import pytest

from aster.domain import ToolContext
from aster.platform.filesystem import scoped_path
from aster.sandbox.paths import filesystem_rules
from aster.sandbox.policy import SandboxPolicy
from aster.tools.files import build_file_tools


@pytest.fixture
def workspace(tmp_path):
    data = tmp_path / ".aster"
    root = data / "workspace"
    root.mkdir(parents=True)
    sandbox = SandboxPolicy("workspace-write", False, data, (root,))
    return ToolContext("session", "run", root, data / "artifacts/session/run", asyncio.Event(),
                       services={"sandbox": sandbox, "allowed_roots": [root]})


async def call(ctx, name, **args):
    tool = next(tool for tool in build_file_tools() if tool.spec.name == name)
    return await tool.execute(args, ctx)


def test_worker_grant_is_exact_and_cannot_be_requested_as_a_workspace(workspace):
    root = workspace.cwd
    worker = root / ".aster/work/ticket/worker"
    worker.mkdir(parents=True)
    (root / ".git").mkdir()
    policy = dataclasses.replace(workspace.services["sandbox"], worker_dir=worker)
    workspace.services["sandbox"] = policy
    workspace.cwd = worker
    rules = filesystem_rules(policy)
    assert {str(worker), str(root)} == set(rules["readwritePaths"])
    assert {str(root / ".aster"), str(policy.data_dir), str(root / ".git/config")} <= set(rules["deniedPaths"])
    assert str(root / ".git") in rules["readonlyPaths"]
    assert scoped_path("result.txt", workspace, write=True) == worker / "result.txt"
    assert scoped_path(str(root / "shared"), workspace, write=True) == root / "shared"
    for denied in (worker.parent / "other", worker.parent, root / ".aster", worker / ".aster",
                   policy.data_dir / "credentials.yaml", workspace.artifact_dir, worker / ".git/hooks/pre-commit"):
        with pytest.raises(PermissionError):
            scoped_path(str(denied), workspace)
    with pytest.raises(PermissionError):
        filesystem_rules(dataclasses.replace(policy, roots=(root, worker.parent / "other")))
    reader = dataclasses.replace(policy, mode="read-only")
    assert filesystem_rules(reader)["readwritePaths"] == []
    assert set(filesystem_rules(reader)["readonlyPaths"]) == {str(root), str(worker)}


@pytest.mark.parametrize("name", [
    r"\\example.invalid\share\file", r"\\?\C:\Windows", r"\\.\pipe\test", r"\rooted", "NUL.txt",
    "lpt1", "aux .log", "COM¹", "C:relative", "foo:stream", "safe/../target", ".aster.", ".git ",
])
def test_windows_aliases_are_blocked_before_probing_untrusted_paths(workspace, name):
    with pytest.raises(PermissionError):
        scoped_path(name, workspace, write=True)


def test_broad_and_sensitive_grants_are_rejected(workspace):
    policy = workspace.services["sandbox"]
    for blocked in (policy.data_dir, policy.data_dir / "artifacts", policy.data_dir / "tools/bin",
                    workspace.cwd / ".git", Path(workspace.cwd.anchor), Path.home()):
        with pytest.raises(PermissionError):
            filesystem_rules(dataclasses.replace(policy, roots=(blocked,)))
    workspace.services["allowed_roots"] = [workspace.cwd / "subproject"]
    with pytest.raises(PermissionError):
        scoped_path("elsewhere", workspace)


def test_wider_allowed_root_does_not_hide_project_metadata_or_grant_runtime_files(workspace):
    policy = workspace.services["sandbox"]
    project = workspace.cwd / "project"
    project.mkdir()
    (project / ".git").mkdir()
    rules = filesystem_rules(dataclasses.replace(policy, workspace=project))
    for name in (".aster", ".git/config", "credentials.yaml"):
        assert str(project / name) in rules["deniedPaths"]
    assert str(project) not in rules["readwritePaths"]
    original = policy.data_dir / "runtime.db"
    original.touch()
    for path in (original, policy.data_dir / "work/ticket/other"):
        workspace.services["sandbox"] = dataclasses.replace(policy, roots=(path,))
        workspace.services["allowed_roots"] = [path]
        with pytest.raises(PermissionError):
            scoped_path(str(path), workspace)


async def test_recursive_reads_skip_internal_entries_and_aliased_files(workspace):
    root = workspace.cwd
    for name in (".aster/work/ticket/other/draft", "repo/.aster/hidden", "repo/.git/config",
                 "credentials.yaml", ".env", "ok", ".git/HEAD"):
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("example text")
    (root / "alias").hardlink_to(root / "credentials.yaml")
    result = await call(workspace, "directory_list", path=".")
    assert {row["name"] for row in json.loads(result.content)} == {".git", "ok", "repo"}
    assert json.loads((await call(workspace, "glob", path=".", pattern="**/*")).content) == ["ok"]
    rows = json.loads((await call(workspace, "text_search", path=".", query="example")).content)
    assert [row["path"] for row in rows] == ["ok"]
    for name in ("alias", "repo/.git/config", ".aster/work/ticket/other/draft"):
        assert (await call(workspace, "file_read", path=name)).error_category == "permission"
    with pytest.raises(PermissionError):
        filesystem_rules(workspace.services["sandbox"])
    assert not (await call(workspace, "file_read", path=".git/HEAD")).is_error
    assert (await call(workspace, "file_write", path=".git/index", content="x")).is_error


async def test_write_edit_archive_and_sidecar_respect_path_grants(workspace):
    root = workspace.cwd
    write = await call(workspace, "file_write", path="demo.txt", content="draft")
    assert not write.is_error
    changed = await call(workspace, "file_edit", path="demo.txt", expected_hash=write.data["sha256"],
                         old_text="draft", new_text="ready")
    assert not changed.is_error and (root / "demo.txt").read_text() == "ready"
    outside = root.parent / "hidden"
    outside.touch()
    (root / ".second.aster.lock").hardlink_to(outside)
    assert (await call(workspace, "file_write", path="second", content="x")).error_category == "permission"
    assert outside.stat().st_size == 0
    assert not (root / "second").exists()
    with zipfile.ZipFile(root / "sample.zip", "w") as archive:
        archive.writestr("ok.txt", "ready")
        archive.writestr("sub/.aster/rules/change.md", "blocked")
    extraction = await call(workspace, "archive_extract", path="sample.zip", destination="out")
    assert extraction.error_category == "permission"
    assert not (root / "out").exists()
    with zipfile.ZipFile(root / "sample.zip", "w") as archive:
        archive.writestr("ok.txt", "ready")
    assert not (await call(workspace, "archive_extract", path="sample.zip", destination="out")).is_error
    workspace.services["sandbox"] = dataclasses.replace(workspace.services["sandbox"], mode="read-only")
    assert not (await call(workspace, "archive_inspect", path="sample.zip")).is_error
    assert (await call(workspace, "archive_extract", path="sample.zip", destination="out2")).is_error
    assert (await call(workspace, "file_write", path="third", content="y")).is_error
    assert (await call(workspace, "file_edit", path="demo.txt", expected_hash=changed.data["sha256"],
                       old_text="ready", new_text="oops")).is_error
    assert not (root / "out2").exists() and (root / "demo.txt").read_text() == "ready"


async def test_exact_artifact_read_does_not_grant_neighbors_or_writes(workspace):
    workspace.artifact_dir.mkdir(parents=True)
    allowed = workspace.artifact_dir / "grant"
    allowed.write_text("visible")
    other = allowed.with_name("neighbor")
    other.write_text("not granted")

    def resolve(session, raw):
        if session == workspace.session_id and raw in {"registered", str(allowed)}:
            return allowed
        raise PermissionError

    workspace.services["artifact_read_resolver"] = resolve
    assert "visible" in (await call(workspace, "file_read", path="registered")).content
    assert (await call(workspace, "file_read", path=str(other))).is_error
    assert (await call(workspace, "file_write", path=str(allowed), content="oops")).error_category == "permission"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
async def test_windows_junction_inside_a_workspace_is_not_a_grant(workspace):
    import _winapi

    outside = workspace.cwd.parent / "private"
    outside.mkdir()
    (outside / "data").write_text("example")
    junction = workspace.cwd / "junction"
    _winapi.CreateJunction(str(outside), str(junction))
    try:
        assert (await call(workspace, "file_read", path="junction/data")).error_category == "permission"
        assert (await call(workspace, "file_write", path="junction/temp", content="x")).is_error
        assert json.loads((await call(workspace, "glob", path=".", pattern="**/*")).content) == []
        with pytest.raises(PermissionError):
            filesystem_rules(dataclasses.replace(workspace.services["sandbox"], roots=(junction,)))
    finally:
        junction.rmdir()
