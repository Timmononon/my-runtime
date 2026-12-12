"""Offline coverage of sandbox authority across configuration and delegation."""
from dataclasses import FrozenInstanceError

import pytest
import yaml

from aster.config import load_config
from aster.sandbox.policy import SandboxPolicy, cap_sandbox, narrow_sandbox, normalize_sandbox
from aster.tasks.service import _authority, _matches_authority

OFFLINE = {"mode": "workspace-write", "network_access": False}
FULL = {"mode": "danger-full-access", "network_access": True}
READER = {"mode": "read-only", "network_access": False}


@pytest.mark.parametrize("invalid", [None, [], True, "danger-full-access", {"mode": "host"},
                                    {"mode": None}, {"mode": []}, {"mode": "danger-full-access", "network_access": False},
                                    {"network_access": "true"}, {"network_access": 1}, {"api_key": "private-fixture"}])
def test_invalid_settings_never_describe_the_supplied_value(invalid):
    for validate in (normalize_sandbox, lambda value: narrow_sandbox(OFFLINE, value)):
        with pytest.raises(ValueError) as error:
            validate(invalid)
        assert "private-fixture" not in str(error.value)


def test_configuration_layers_only_narrow_and_derive_safe_legacy_defaults(tmp_path):
    assert load_config(tmp_path).data["sandbox"] == OFFLINE
    assert load_config(tmp_path, overrides={"sandbox": FULL}).data["sandbox"] == OFFLINE
    (tmp_path / "config.yaml").write_text("sandbox: {mode: danger-full-access}")
    assert load_config(tmp_path).data["sandbox"] == FULL
    agent = tmp_path / "agents" / "default"
    project = tmp_path / "projects" / "p"
    agent.mkdir(parents=True)
    project.mkdir(parents=True)
    (agent / "config.yaml").write_text("sandbox: {mode: workspace-write}")
    assert load_config(tmp_path).data["sandbox"] == OFFLINE
    (project / "config.yaml").write_text("sandbox: {mode: read-only, network_access: true}")
    snapshot = load_config(tmp_path, project_id="p", overrides={"sandbox": FULL})
    assert snapshot.data["sandbox"] == READER
    (agent / "config.yaml").write_text(yaml.safe_dump({"sandbox": FULL}))
    assert load_config(tmp_path, project_id="p").data["sandbox"] == {**READER, "network_access": True}
    assert snapshot.data["sandbox"] == READER
    with pytest.raises(ValueError):
        load_config(tmp_path, overrides={"sandbox": {"allowed_roots": [str(tmp_path)]}})


def test_later_overlay_cannot_restore_workspace_removed_by_an_agent(tmp_path):
    agent = tmp_path / "agents" / "default"
    agent.mkdir(parents=True)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"allowed_roots": [str(tmp_path)]}))
    (agent / "config.yaml").write_text(yaml.safe_dump({"allowed_roots": [str(tmp_path / "narrow")]}))
    with pytest.raises(ValueError, match="cannot broaden"):
        load_config(tmp_path, overrides={"allowed_roots": [str(tmp_path)]})


def test_role_caps_preserve_stricter_restrictions_and_task_identity(tmp_path):
    assert cap_sandbox(FULL, unattended=True) == OFFLINE
    assert cap_sandbox(FULL, role="worker") == OFFLINE
    assert cap_sandbox(FULL, role="reader") == READER
    assert cap_sandbox(READER, role="worker") == READER
    assert narrow_sandbox({**OFFLINE, "network_access": True}, {"mode": "read-only"}) == {
        **READER, "network_access": True}
    policy = SandboxPolicy(**OFFLINE, roots=(tmp_path,), data_dir=tmp_path / "state", worker_dir=tmp_path / "worker")
    with pytest.raises(FrozenInstanceError):
        policy.network_access = True
    with pytest.raises(ValueError):
        SandboxPolicy(**FULL, roots=(tmp_path,), data_dir=tmp_path / "state", worker_dir=tmp_path / "worker")
    old = _authority({}, legacy=True)
    assert _matches_authority({"sandbox": OFFLINE}, old)
    assert not _matches_authority({"sandbox": FULL}, old)
    assert _authority({"sandbox": FULL}) != _authority({"sandbox": OFFLINE})
