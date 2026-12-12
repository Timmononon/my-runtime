"""Profiles must narrow file tools, jobs and requests with the same policy."""
import asyncio
import dataclasses
import json
import zipfile
from pathlib import Path

import pytest
import yaml
from test_sandbox_management import management

from aster.config import load_config
from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.sandbox.paths import filesystem_rules, workspace_path
from aster.sandbox.policy import (
    SandboxPolicy,
    cap_sandbox,
    narrow_sandbox,
    normalize_sandbox,
    sandbox_is_current,
)
from aster.sandbox.profiles import operator_sandbox, trusted_sandbox_roots
from aster.service import RunCoordinator
from aster.tools.files import build_file_tools


def directories(*, library=None):
    return {
        "read_only": ["raw_data", "results/fixed", *([str(library)] if library else [])],
        "read_write": ["code", "results"],
        "deny": ["private", "results/sealed"],
    }


def profile(*, library=None):
    return {
        "mode": "workspace-write", "network_access": False, "profile": "科研分析",
        "profiles": {"科研分析": directories(library=library), "other": {"read_write": ["inactive-fixture"]}},
    }


def write_config(root, value):
    root.mkdir(exist_ok=True)
    (root / "config.yaml").write_text(yaml.safe_dump(value, allow_unicode=True), encoding="utf-8")


def bind(project, data_dir, value, *, roots=None, **kwargs):
    return SandboxPolicy(**normalize_sandbox(value), data_dir=data_dir, workspace=project,
                         roots=roots or (project,), **kwargs)


@pytest.mark.parametrize("invalid", [
    {"profile": None}, {"profile": "missing"}, {"profile": "constructor", "filesystem": {"read_write": ["."]}},
    {"profile": "bad\n", "filesystem": {"read_write": ["."]}},
    {"profile": "p", "filesystem": {}}, {"profiles": {"p": {"paths": []}}},
    {"profiles": {"p": {"read_write": "."}}}, {"profiles": {"p": {"read_write": ["."], "deny": ["./"]}}},
    {"profiles": {"p": {"read_write": ["one/two"], "deny": ["one"]}}},
    {"profiles": {"p": {"read_write": ["output"], "read_only": ["./output"]}}},
    {"profiles": {"p": {"read_write": list(map(str, range(33)))}}},
    {"profiles": {str(i): {"read_only": ["."]} for i in range(17)}},
    {"profiles": {"Data": {"read_only": ["."]}, "data": {"read_write": ["."]}}},
    {"mode": "danger-full-access", "profile": "p", "filesystem": {"read_write": ["."]}},
])
def test_invalid_or_ambiguous_profiles_are_never_active(invalid):
    with pytest.raises(ValueError):
        operator_sandbox(invalid)


@pytest.mark.parametrize("path", [
    r"\\example.invalid\share", r"\\?\C:\project", r"C:relative", "AUX.txt", "results:stream",
    ".git", "secrets/.ssh", "data/.aster/work", "credentials.yaml", "nested/../output",
    "out*", "folder.", "", "~/config", "arg\nhidden", str(Path.home()), str(Path.home().anchor),
])
def test_profile_validation_rejects_reserved_paths_without_echoing(path):
    with pytest.raises(ValueError) as caught:
        operator_sandbox({"profile": "demo", "filesystem": {"read_write": [path]}})
    if len(path) > 3:
        assert path not in str(caught.value)


def test_snapshot_is_frozen_and_only_global_settings_can_select_a_profile(tmp_path):
    data = tmp_path / "state"
    value = profile()
    write_config(data, {"sandbox": value})
    snapshot = load_config(data)
    initial = snapshot.data["sandbox"]
    assert "profiles" not in initial and "inactive-fixture" not in json.dumps(snapshot.data)
    assert initial == normalize_sandbox(value)
    assert cap_sandbox(initial, role="reader") == {**initial, "mode": "read-only"}
    assert cap_sandbox(initial, role="worker") == initial
    assert narrow_sandbox(initial, {"mode": "danger-full-access"}) == initial
    for overlay in (value, {"profile": "other"}, {"directories": {"read_write": ["."]}},
                    {"filesystem": {}}, {"profiles": {}}, {"profile": None}):
        with pytest.raises(ValueError):
            load_config(data, overrides={"sandbox": overlay})
    value["profiles"]["other"] = {"read_only": ["new"]}
    assert sandbox_is_current(initial, value)
    value["profiles"]["科研分析"]["read_write"] = ["code"]
    write_config(data, {"sandbox": value})
    assert not sandbox_is_current(initial, load_config(data).data["sandbox"])
    assert not sandbox_is_current(initial, {})
    assert not sandbox_is_current({}, initial)
    assert snapshot.data["sandbox"] == initial


def test_file_rules_match_mxc_profile_and_worker_limits(tmp_path):
    data, project = tmp_path / "state", tmp_path / "project"
    data.mkdir()
    project.mkdir()
    for folder in ("results/fixed", "results/sealed", "code", "raw_data", "private"):
        (project / folder).mkdir(parents=True)
    policy = bind(project, data, profile())
    rules = filesystem_rules(policy)
    assert set(rules["readwritePaths"]) == {str(project / "code"), str(project / "results")}
    assert {str(project), str(project / "results/fixed")} <= set(rules["readonlyPaths"])
    assert {str(project / "private"), str(project / "results/sealed"),
            str(project / "results/.env")} <= set(rules["deniedPaths"])
    for raw in ("raw_data/x", "results/fixed/y", "random", "z/a.txt"):
        workspace_path(policy, raw, project, must_exist=False, write=False)
        with pytest.raises(PermissionError):
            workspace_path(policy, raw, project, must_exist=False, write=True)
    for raw in ("private/x.txt", "results/sealed", "results/.env", "code/.aster/private"):
        for write in (True, False):
            with pytest.raises(PermissionError):
                workspace_path(policy, raw, project, must_exist=False, write=write)
    assert workspace_path(policy, "code/main.py", project, must_exist=False, write=True) == project / "code/main.py"
    assert not filesystem_rules(dataclasses.replace(policy, mode="read-only"))["readwritePaths"]
    with pytest.raises(ValueError):
        bind(project, data, {"profile": "demo", "filesystem": {
            "read_write": [str(project / "private/other")], "deny": ["private"]}})


def test_external_directories_do_not_override_explicit_or_narrower_roots(tmp_path):
    project, library = tmp_path / "project", tmp_path / "library"
    project.mkdir()
    library.mkdir()
    value = profile(library=library)
    roots = trusted_sandbox_roots({"sandbox": value}, project)
    assert roots == [project, library]
    policy = bind(project, tmp_path / "state", value, roots=tuple(roots))
    workspace_path(policy, str(library / "test"), project, must_exist=False, write=False)
    with pytest.raises(PermissionError):
        workspace_path(policy, str(library / "test"), project, must_exist=False, write=True)
    narrowed = trusted_sandbox_roots({"sandbox": value, "allowed_roots": [str(project)]}, project)
    assert narrowed == [project]
    limited = dataclasses.replace(policy, roots=tuple(narrowed))
    with pytest.raises(PermissionError):
        workspace_path(limited, str(library / "test"), project, must_exist=False, write=False)
    rules = filesystem_rules(limited)
    assert str(library) not in rules["readonlyPaths"]
    # Conservatively protect missing ancestor directories until a later launch.
    assert str(project / "results") in rules["deniedPaths"]
    assert str(project / "results") not in rules["readwritePaths"]
    # Selecting a directory inside the project later must not reopen its parent.
    results = project / "results"
    results.mkdir()
    scoped = {"profile": "p", "filesystem": {"read_write": [str(project)]}}
    assert trusted_sandbox_roots({"sandbox": scoped}, results) == [results]


def test_directory_hints_are_bounded_current_and_project_relative(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    external, deny = tmp_path / "outside-value", "private-value"
    external.mkdir()
    entries = [f"output-{i}" for i in range(12)]
    for name in entries:
        (project / name).mkdir()
    policy = bind(project, tmp_path / "state", {"profile": "hint-fixture", "filesystem": {
        "read_write": ["missing", str(external), *entries], "deny": [deny]}}, roots=(project, external))
    implicit = policy.guidance()
    assert "output-" not in implicit
    hint = policy.guidance(lambda: None)
    assert hint.count("output-") == 8
    assert all(s not in hint for s in ("output-8", str(tmp_path), "outside-value", "private-value", "missing"))
    events = []

    def revoke():
        if events:
            raise PermissionError
        events.append(True)

    assert policy.guidance(revoke) == implicit
    assert "output-" not in dataclasses.replace(policy, mode="read-only").guidance(lambda: None)


async def test_file_tools_use_profile_for_write_search_archive_and_path_attachments(tmp_path):
    data, project, external = tmp_path / "state", tmp_path / "project", tmp_path / "library"
    for path in (project / "raw_data", project / "private", external):
        path.mkdir(parents=True)
        (path / "input.txt").write_text("visible-marker")
    write_config(data, {"sandbox": profile(library=external)})
    model = FakeModel([])
    runtime = RunCoordinator(data, model_factory=lambda _: model,
                             tools=build_file_tools(), browser_enabled=False)
    try:
        sid = runtime.create_session(project)["id"]

        async def call(name, **arguments):
            return await runtime.execute_session_tool(sid, name, arguments, approved=True)

        output = await call("file_write", path="results/result.txt", content="proposed")
        assert not output.is_error and (project / "results/result.txt").read_text() == "proposed"
        assert (await call("file_write", path="raw_data/must-not-exist.txt", content="no")).is_error
        assert (await call("file_write", path=str(external / "outside.txt"), content="no")).is_error
        assert (await call("file_read", path="private/input.txt")).is_error
        assert not (await call("file_read", path=str(external / "input.txt"))).is_error
        found = await call("text_search", path=".", query="visible-marker")
        assert "raw_data" in found.content and "private" not in found.content
        with pytest.raises(PermissionError):
            runtime.attachments.register_path(sid, "private/input.txt")
        with pytest.raises(PermissionError):
            runtime.attachments.register_path(sid, external / "input.txt")
        assert runtime.attachments.register_path(sid, "raw_data/input.txt")["attachment_id"]
        with zipfile.ZipFile(project / "bundle.zip", "w") as package:
            package.writestr("entry.txt", "public")
            package.writestr("hidden/entry.txt", "blocked")
        updated = profile(library=external)
        updated["profiles"]["科研分析"]["deny"].append("results/archive/hidden")
        write_config(data, {"sandbox": updated})
        extraction = await call("archive_extract", path="bundle.zip", destination="results/archive")
        assert extraction.is_error and not (project / "results/archive").exists()
        assert not model.calls
    finally:
        await runtime.close()


async def test_management_cas_edit_deactivate_and_delete_without_legacy_widening(tmp_path):
    data = tmp_path / "state"
    external = tmp_path / "library"
    external.mkdir()
    async with management(data) as client:
        state = (await client.get("/management")).json()
        original = {"expected_revision": state["revision"], "sandbox": profile(library=external)}
        saved = await client.patch("/management", json=original)
        assert saved.status_code == 200
        assert saved.json()["sandbox"] == operator_sandbox(original["sandbox"])
        assert (await client.patch("/management", json=original)).status_code == 409
        revision = saved.json()["revision"]
        for invalid in ({"profile": "missing"}, {"mode": "danger-full-access"},
                        {"profile": "bad", "filesystem": {"read_only": [str(data)]}},
                        {"profile": "bad", "filesystem": {"read_only": ["private-fixture/../never"]}}):
            result = await client.patch("/management", json={
                "expected_revision": revision, "sandbox": invalid, "confirm_full_access": True})
            assert result.status_code == 422 and "private-fixture" not in result.text
        legacy = await client.patch("/management", json={"expected_revision": revision, "sandbox": {"mode": "read-only"}})
        assert legacy.status_code == 200 and legacy.json()["sandbox"]["profiles"] == saved.json()["sandbox"]["profiles"]
        assert legacy.json()["sandbox"]["profile"] == "科研分析"
        registry = legacy.json()["sandbox"]["profiles"]
        clear = await client.patch("/management", json={
            "expected_revision": legacy.json()["revision"], "sandbox": {"profiles": registry}})
        assert clear.status_code == 200 and "profile" not in clear.json()["sandbox"]
        assert clear.json()["sandbox"]["profiles"] == registry
        removed = await client.patch("/management", json={
            "expected_revision": clear.json()["revision"], "sandbox": {"profiles": {}}})
        assert removed.json()["sandbox"] == {"mode": "read-only", "network_access": False}


async def test_pending_write_is_revoked_by_profile_change_without_replay(tmp_path):
    data, project = tmp_path / "state", tmp_path / "project"
    write_config(data, {"sandbox": profile()})
    model = FakeModel([ModelTurn(tool_calls=[ToolCall("write", "file_write", {
        "path": "results/report.txt", "content": "approved"})]), ModelTurn("done")])
    runtime = RunCoordinator(data, model_factory=lambda _: model, tools=build_file_tools(), browser_enabled=False)
    try:
        sid = runtime.create_session(project)["id"]
        run = await runtime.submit(sid, "prepare a report")
        async with asyncio.timeout(10):
            while not (pending := runtime.store.pending_requests(run["id"])):
                await asyncio.sleep(0.01)
        payload = pending[0]["payload"]
        assert not {"profiles", "directories"}.intersection(payload["sandbox"])
        assert "inactive-fixture" not in str(model.calls)
        changed = profile()
        changed["profiles"]["科研分析"]["read_write"] = ["code"]
        write_config(data, {"sandbox": changed})
        assert runtime.approvals.resolve(pending[0]["id"], True)
        await runtime.wait(run["id"], timeout=10)
        assert not (project / "results/report.txt").exists()
        assert not runtime.store.tool_executions(run["id"])
        assert runtime.store.run_request(run["id"])["snapshot"]["sandbox"] == normalize_sandbox(profile())
    finally:
        await runtime.close()
