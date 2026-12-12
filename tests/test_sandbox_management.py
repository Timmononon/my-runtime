"""Authenticated offline management and CLI sandbox diagnostics."""
import json
from contextlib import asynccontextmanager

import httpx
import yaml

from aster.api import create_app
from aster.maintenance import doctor
from aster.service import RunCoordinator

TOKEN = "local-sandbox-management-offline-fixture"
SECRET = "private-fixture-should-never-appear"
OFFLINE = {"mode": "workspace-write", "network_access": False}
FULL = {"mode": "danger-full-access", "network_access": True}


@asynccontextmanager
async def management(root):
    def forbidden(*args, **kwargs):
        raise AssertionError("A management request tried to load a provider")

    coordinator = RunCoordinator(root, tools=[], model_factory=forbidden, browser_enabled=False)
    app = create_app(coordinator, token=TOKEN)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        yield client
        assert not coordinator.store.list_runs()


async def test_capability_offline_probe_and_confirmed_cas_full_access(tmp_path, monkeypatch):
    status = {"available": True, "backend": "mxc", "version": "1.2.0", "reason": None}
    monkeypatch.setattr("aster.sandbox.native.native_probe", lambda: {**status, "diagnostic": SECRET})
    path = tmp_path / "config.yaml"
    path.write_text("unrelated_option: preserve\n")
    async with management(tmp_path) as client:
        assert "command_sandbox_v1" in (await client.get("/capabilities")).json()["capabilities"]
        original = await client.get("/management")
        assert SECRET not in original.text
        data = original.json()
        assert data["sandbox"] == OFFLINE and data["sandbox_status"] == status
        assert "sandbox" not in yaml.safe_load(path.read_text())
        body = {"expected_revision": data["revision"], "sandbox": FULL}
        for invalid in [{}, {"confirm_full_access": 1}, {"confirm_full_access": "true"}]:
            assert (await client.patch("/management", json={**body, **invalid})).status_code == 422
        assert "sandbox" not in yaml.safe_load(path.read_text())
        body["confirm_full_access"] = True
        success = await client.patch("/management", json=body)
        assert success.status_code == 200 and success.json()["sandbox"] == FULL
        assert "confirm_full_access" not in path.read_text()
        assert (await client.patch("/management", json=body)).status_code == 409
        legacy = await client.patch("/management", json={
            "expected_revision": success.json()["revision"], "permissions": {"allowed_tools": ["file_read"]}})
        assert legacy.status_code == 200 and legacy.json()["sandbox"] == FULL
        assert yaml.safe_load(path.read_text())["unrelated_option"] == "preserve"
        restricted = await client.patch("/management", json={
            "expected_revision": legacy.json()["revision"], "sandbox": {"mode": "read-only"}})
        assert restricted.json()["sandbox"] == {"mode": "read-only", "network_access": False}
        assert (await client.patch("/management", json={
            "expected_revision": restricted.json()["revision"], "sandbox": FULL})).status_code == 422


async def test_invalid_sandbox_and_probe_failure_cannot_expose_input_or_disable_other_settings(tmp_path, monkeypatch):
    def failed():
        raise RuntimeError(SECRET)

    monkeypatch.setattr("aster.sandbox.native.native_probe", failed)
    async with management(tmp_path) as client:
        reply = await client.get("/management")
        assert reply.status_code == 200 and SECRET not in reply.text
        data = reply.json()
        assert data["sandbox_status"]["available"] is False and data["sandbox_status"]["reason"]
        for value in [None, {}, {"network_access": SECRET}, {"mode": SECRET}, {"token": SECRET},
                      {"mode": "read-only", "network_access": 0}, {**FULL, "network_access": False}]:
            response = await client.patch("/management", json={"expected_revision": data["revision"],
                                                               "sandbox": value, "confirm_full_access": True})
            assert response.status_code == 422 and SECRET not in response.text
        saved = await client.patch("/management", json={"expected_revision": data["revision"], "permissions": {}})
        assert saved.status_code == 200 and "sandbox" not in yaml.safe_load((tmp_path / "config.yaml").read_text())


async def test_bad_handwritten_mode_can_be_repaired_without_revealing_values(tmp_path):
    (tmp_path / "config.yaml").write_text("sandbox: {mode: " + SECRET + "}\n")
    async with management(tmp_path) as client:
        reply = await client.get("/management")
        assert reply.status_code == 200 and SECRET not in reply.text
        data = reply.json()
        assert not data["sandbox_status"]["available"]
        response = await client.patch("/management", json={"expected_revision": data["revision"], "sandbox": OFFLINE})
        assert response.status_code == 200 and response.json()["sandbox"] == OFFLINE


def test_doctor_projects_only_public_config_and_probe_status(tmp_path, monkeypatch):
    status = {"available": False, "backend": "mxc", "version": "1.2.0", "reason": "Offline fixture"}
    monkeypatch.setattr("aster.sandbox.native.native_probe", lambda: status)
    monkeypatch.setattr("aster.maintenance.shutil.which", lambda _: None)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: (_ for _ in ()).throw(RuntimeError()))
    (tmp_path / "credentials.yaml").write_text("secret: " + SECRET)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"sandbox": OFFLINE, "unexpected": SECRET}))
    report = doctor(tmp_path)
    assert report["checks"]["sandbox"] == {**status, **OFFLINE}
    assert not report["network_requests"] and not report["credentials_read"] and SECRET not in json.dumps(report)
    (tmp_path / "config.yaml").write_text("sandbox: {mode: " + SECRET + "}\n")
    invalid = doctor(tmp_path)
    assert not invalid["checks"]["sandbox"]["available"] and SECRET not in json.dumps(invalid)
