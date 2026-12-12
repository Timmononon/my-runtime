"""Installed-package probe launched only inside verify_web_wheel's temporary cwd."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import aster
from aster.api import create_app
from aster.config import load_config
from aster.customization.credentials import CredentialStore
from aster.domain import ToolContext
from aster.paths import resolve_data_dir
from aster.service import RunCoordinator
from aster.tools.factory import ToolFactory


async def check_command_sandbox(target: Path, version: str) -> dict:
    """Run in an isolated, disposable profile with no developer tools on PATH."""
    from aster.sandbox import launch, native, policy

    assert aster.__version__ == version
    for module in (aster, native, launch, policy):
        assert Path(module.__file__).resolve().is_relative_to(target)
    assert native._DLL_PATH.resolve(strict=True).is_relative_to(target)
    assert not shutil.which("python") and not shutil.which("node")
    assert os.environ["ASTER_DELIVERY_SENTINEL"] == "synthetic-probe"
    profile = Path.cwd().resolve()
    home = profile / "state"
    assert resolve_data_dir(None) == home
    assert not home.exists()
    if (os.name == "nt" and sysconfig.get_platform() == "win-amd64"
            and sys.getwindowsversion().product_type == 1 and sys.getwindowsversion().build >= 26100):
        # Verify dependencies on the supported Windows client family. Older
        # systems still verify the same binary pins and must refuse execution.
        assert native._sdk().mxc_version().decode("ascii") == native._VERSION
    info = native.native_probe()
    # Keep the optional WSL CLI out of the diagnostic's search path. Playwright uses
    # the bundled driver and a temporary browser directory without downloading a browser.
    doctor = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-B", "-X", "utf8", "-m", "aster", "--data-dir", str(home), "doctor", "--json"],
        env={**os.environ, "PATH": str(profile / "empty-path")},
        cwd=profile, stdin=subprocess.DEVNULL, capture_output=True, timeout=40, check=True,
    )
    diagnosis = json.loads(doctor.stdout)
    assert not diagnosis["network_requests"] and not diagnosis["credentials_read"]
    assert diagnosis["checks"]["sandbox"] == {**info, "mode": "workspace-write", "network_access": False}
    outside = profile / "outside"
    outside.mkdir()
    (outside / "private").write_text("fixture", encoding="ascii")
    project = profile / "project"
    project.mkdir()
    script = """
import os, sys
from pathlib import Path
assert 'ASTER_DELIVERY_SENTINEL' not in os.environ and 'ASTER_DATA_DIR' not in os.environ
assert 'PYTHONPATH' not in os.environ
outside = Path(sys.argv[1])
for check in (lambda: (outside/'private').read_text(), lambda: (outside/'write').write_text('unexpected')):
    try:
        check()
    except PermissionError:
        continue
    raise AssertionError('expected an access denial')
Path('proof.txt').write_text('verified', encoding='ascii')
print('installed-sandbox-verified')
"""
    arguments = {"executable": sys.executable, "argv": ["-I", "-B", "-S", "-c", script, str(outside)]}
    coordinator = RunCoordinator(home, browser_enabled=False)
    try:
        session = coordinator.create_session(project)["id"]
        rejected = await coordinator.execute_session_tool(session, "process_exec", arguments, approved=False)
        assert rejected.outcome == "not_executed" and rejected.error_category == "permission"
        rejected_run, = coordinator.store.list_runs(session)
        assert not coordinator.store.tool_executions(rejected_run["id"])
        assert not (project / "proof.txt").exists()
        # No path through the host's Popen is authorized to launch this command.
        with patch("subprocess.Popen", side_effect=AssertionError("Unexpected host command")) as host:
            result = await coordinator.execute_session_tool(session, "process_exec", arguments, approved=True)
            host.assert_not_called()
        run, = [item for item in coordinator.store.list_runs(session) if item["id"] != rejected_run["id"]]
        request = coordinator.store.run_request(run["id"])
        assert request["operator_approved"] is True and request["arguments"] == arguments
        entry, = coordinator.store.tool_executions(run["id"])
        assert entry["result"]["data"] == result.data
        assert result.data["sandbox"] == {"mode": "workspace-write", "backend": "mxc", "network_access": False}
        assert not (outside / "write").exists()
        if info["available"]:
            assert entry["state"] == "checkpointed" and run["status"] == "completed"
            assert not result.is_error and result.outcome == "known" and result.data["exit_code"] == 0
            assert result.data["pid"] and "installed-sandbox-verified" in result.content
            assert (project / "proof.txt").read_text(encoding="ascii") == "verified"
        else:
            assert entry["state"] == "failed_no_effect" and run["status"] == "failed"
            assert result.is_error and result.outcome == "not_executed" and result.error_category == "sandbox"
            assert result.data["pid"] is None and not (project / "proof.txt").exists()
    finally:
        await coordinator.close()
    return {"backend": "mxc", "version": info["version"], "available": info["available"],
            "status": "verified" if info["available"] else "blocked_unavailable",
            "approved_ledger": True, "doctor": True, "clean_path": True}


def check():
    from vendor_mxc import probe_install

    target, version = Path(sys.argv[1]).resolve(), sys.argv[2]
    assert Path(aster.__file__).resolve().is_relative_to(target)
    assert aster.__version__ == version
    token = "temporary-wheel-test-token-with-at-least-thirty-two-characters"
    headers = {"Authorization": "Bearer " + token}
    with tempfile.TemporaryDirectory(prefix="aster-wheel-upgrade-") as directory:
        home, cwd = Path(directory) / "new-home", Path(directory) / "project"
        cwd.mkdir()
        (cwd / "AGENTS.md").write_text("INSTALLED_PROJECT_RULE", encoding="utf-8")
        home.mkdir()
        sid,job_id="ses_installed_legacy","auto_installed_legacy"
        raw=json.dumps({"role":"user","content":"Original immutable upgrade history","tool_calls":[],"tool_call_id":None,"provider_items":[],"metadata":{}})
        with closing(sqlite3.connect(home/"runtime.db")) as db,db:
            db.executescript("""
            CREATE TABLE sessions(id TEXT PRIMARY KEY,cwd TEXT NOT NULL,agent_id TEXT NOT NULL,project_id TEXT,title TEXT NOT NULL,created_at REAL NOT NULL,updated_at REAL NOT NULL);
            CREATE TABLE messages(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,session_id TEXT NOT NULL REFERENCES sessions(id),run_id TEXT,role TEXT NOT NULL,content TEXT NOT NULL,tool_call_id TEXT,message_json TEXT NOT NULL,created_at REAL NOT NULL);
            CREATE TABLE workbench_projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,cwd TEXT NOT NULL,created_at REAL NOT NULL,updated_at REAL NOT NULL,removed_at REAL);
            CREATE TABLE session_lineage(child_id TEXT PRIMARY KEY,parent_id TEXT NOT NULL,boundary_seq INTEGER NOT NULL,kind TEXT NOT NULL,created_at REAL NOT NULL,closed_at REAL);
            CREATE TABLE automation_meta(version INTEGER NOT NULL);
            INSERT INTO automation_meta VALUES(1);
            CREATE TABLE automation_jobs(id TEXT PRIMARY KEY,kind TEXT NOT NULL,session_id TEXT NOT NULL,prompt TEXT NOT NULL,config_json TEXT NOT NULL,enabled INTEGER NOT NULL,next_fire REAL,last_fire REAL,observation_hash TEXT,result_hash TEXT,created_at REAL NOT NULL,updated_at REAL NOT NULL);
            CREATE TABLE automation_triggers(id TEXT PRIMARY KEY,job_id TEXT NOT NULL,trigger_key TEXT NOT NULL,scheduled_at REAL NOT NULL,state TEXT NOT NULL,run_id TEXT,prompt TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,last_status TEXT,error TEXT,UNIQUE(job_id,trigger_key));
            PRAGMA user_version=1;
            """)
            db.execute("INSERT INTO workbench_projects VALUES(?,?,?,?,?,NULL)",("project-installed","Legacy project",str(cwd),1.,1.))
            db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?)",(sid,str(cwd),"default","project-installed","Legacy",1.,1.))
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)",(1,"msg_installed",sid,None,"user","Original immutable upgrade history",None,raw,1.))
            config={"cron":"0 0 1 1 *","timezone":"Asia/Shanghai","overlap":"skip","misfire":"coalesce","max_runs_per_day":1,"max_pending":1,"catchup_limit":1,"max_delivery_attempts":3,"grace_seconds":60}
            db.execute("INSERT INTO automation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(job_id,"schedule",sid,"Disabled legacy fixture",json.dumps(config),0,1900000000.,None,None,None,1.,1.))
            original=[tuple(row) for row in db.execute("SELECT * FROM messages ORDER BY seq")]
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='session_lifecycle'").fetchone()
            assert "created_at" not in {row[1] for row in db.execute("PRAGMA table_info(automation_triggers)")}
        CredentialStore(data_dir=home).set("synthetic-seeded-upgrade","synthetic-seeded-upgrade-secret")

        async def probe_optional_feishu():
            # Use the installed Factory with disposable state; neither catalogue
            # construction nor a missing optional CLI may start a subprocess.
            factory = ToolFactory(home, browser_enabled=False)
            try:
                feishu, = [tool for tool in factory.tools if tool.spec.name == "feishu_cli"]
                assert Path(sys.modules["aster.tools.feishu"].__file__).resolve().is_relative_to(target)
                context = ToolContext(sid, "installed-feishu-probe", cwd, home / "feishu-probe", asyncio.Event())
                missing = await feishu.execute({"argv": ["calendar", "+agenda"]}, context)
                assert missing.is_error and missing.error_category == "configuration"
                assert missing.outcome == "not_executed"
                assert not (home / "tools" / "feishu-cli").exists()
                assert not (home / "feishu-cli").exists()
            finally:
                await factory.close()

        with patch("subprocess.Popen", side_effect=AssertionError("Installed Feishu catalogue must stay offline")):
            asyncio.run(probe_optional_feishu())
        github_network_calls = []

        def forbid_github_network(request):
            github_network_calls.append(request.method)
            raise AssertionError("Installed management reads must never contact GitHub")

        second = RunCoordinator(home, tools=[], credentials=CredentialStore(data_dir=home),
                                github_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(forbid_github_network)))
        triage_model_calls = []

        def forbid_triage_model(*args):
            triage_model_calls.append(True)
            raise AssertionError("Installed management reads must never request a triage model")

        second.task_triage_model_factory = forbid_triage_model
        assert [tuple(row) for row in second.store.connection.execute("SELECT * FROM messages ORDER BY seq")] == original
        assert second.store.connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert second.automation.get_job(job_id)["config"]["session_mode"] == "source"
        assert second.automation.get_job(job_id)["config"]["selection_mode"] == "fixed"
        assert "created_at" in {row[1] for row in second.store.connection.execute("PRAGMA table_info(automation_triggers)")}
        assert "execution_json" in {row[1] for row in second.store.connection.execute("PRAGMA table_info(automation_triggers)")}
        assert second.credentials.get("synthetic-seeded-upgrade",use_environment=False)=="synthetic-seeded-upgrade-secret"
        assert "INSTALLED_PROJECT_RULE" in load_config(home, cwd=cwd).instructions
        assert resolve_data_dir(home) == home.resolve()
        app = create_app(second, token=token)
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            static = target / "aster/web/static"
            assert (static / "index.html").is_file()
            assets = [path for path in (static / "assets").rglob("*") if path.is_file()]
            assert assets
            for url in ["/", *("/" + path.relative_to(static).as_posix() for path in assets)]:
                assert client.get(url).status_code in {401, 404}
                assert client.get(url, headers=headers).status_code == 404
            assert client.get("/sessions").status_code == 401
            assert client.get("/health").json()["provider_configured"] is False
            capabilities = client.get("/capabilities", headers=headers).json()["capabilities"]
            assert "desktop_workbench_v1" in capabilities and "web_workbench_v1" not in capabilities
            assert "local_tasks_v1" in capabilities
            assert "github_sources_v1" in capabilities
            assert "task_triage_v1" in capabilities
            assert "github_tool_sources_v1" in capabilities
            assert "task_worker_interactions_v1" in capabilities
            assert client.get("/tasks/triage/settings").status_code == 401
            triage_settings = client.get("/tasks/triage/settings", headers=headers)
            assert triage_settings.status_code == 200
            triage_config = triage_settings.json()
            assert triage_config["provider_id"] == "deepseek" and triage_config["model"] == "deepseek-flash"
            assert triage_config["reasoning_effort"] == "none"
            assert client.get("/tasks/triage/decisions", headers=headers).json()["decisions"] == []
            triage_patch = {"expected_revision": triage_config["revision"],
                            "processing_scope": "Handle actionable changes within the configured repository."}
            saved_triage = client.patch("/tasks/triage/settings", headers=headers, json=triage_patch)
            assert saved_triage.status_code == 200
            assert saved_triage.json()["processing_scope"] == triage_patch["processing_scope"]
            assert client.patch("/tasks/triage/settings", headers=headers, json=triage_patch).status_code == 409
            assert not triage_model_calls
            assert client.get("/github/sources").status_code == 401
            sources = client.get("/github/sources", headers=headers)
            assert sources.status_code == 200 and sources.json()["sources"] == []
            github_source = client.post("/github/sources", headers=headers, json={
                "source_session_id": sid, "repository": "Timmononon/my-runtime",
            })
            assert github_source.status_code == 201
            github_record = github_source.json()
            assert not github_record["enabled"] and github_record["mode"] == "read_only"
            assert not github_record["allow_writes"] and not github_record["configured"]
            assert "credential_ref" not in github_record and "token" not in github_record
            source_id = github_record["id"]
            assert client.get(f"/github/sources/{source_id}/events", headers=headers).json()["events"] == []
            assert client.get(f"/github/sources/{source_id}/drafts", headers=headers).json()["drafts"] == []
            assert not github_network_calls
            assert client.get("/tasks").status_code == 401
            task_settings = client.get("/tasks/settings", headers=headers)
            assert task_settings.status_code == 200 and task_settings.json()["mode"] == "observe"
            policy = client.patch("/tasks/settings", headers=headers, json={
                "expected_revision": task_settings.json()["revision"], "mode": "observe",
                "rules": [{"id": "installed-probe", "enabled": True, "contains": ["installed-probe"]}],
            })
            assert policy.status_code == 200
            candidate_body = {"source_session_id": sid, "text": "installed-probe observation only",
                              "request_id": "installed-task-observation"}
            candidate = client.post("/tasks/candidates", headers=headers, json=candidate_body)
            assert candidate.status_code == 201 and candidate.json()["decision"] == "observed"
            replay = client.post("/tasks/candidates", headers=headers, json=candidate_body)
            assert replay.json()["id"] == candidate.json()["id"]
            overview = client.get("/tasks/overview", headers=headers)
            assert overview.status_code == 200 and overview.json()["counts"]["total"] == 0
            assert second.store.connection.execute("SELECT COUNT(*) FROM usage").fetchone()[0] == 0
            management = client.get("/management", headers=headers)
            assert management.status_code == 200 and management.json()["agents"][0]["id"] == "default"
            assert client.get(f"/browser-control/sessions/{sid}", headers=headers).status_code == 200
            assert client.get(f"/automations/{job_id}/triggers", headers=headers).json()["triggers"] == []
            assert client.get("/workbench/projects", headers=headers).json()["projects"][0]["id"] == "project-installed"
            assert client.post(f"/sessions/{sid}/archive", headers=headers).status_code == 200
            archived = client.get("/sessions?state=archived", headers=headers).json()["sessions"]
            assert any(session["id"] == sid for session in archived)
            assert client.post(f"/sessions/{sid}/unarchive", headers=headers).status_code == 200
            query = client.post(f"/customization/sessions/{sid}/memory_query", headers=headers,
                                json={"arguments": {"mode": "direct_relation", "relation": "owner", "scopes": ["agent"]}, "approved": False})
            assert query.status_code == 200 and not query.json()["is_error"],query.text
            record = client.post("/management/credentials", headers=headers, json={"expected_revision": management.json()["revision"],
                "account": "synthetic-delivery-only", "value": "synthetic-local-delivery-secret"})
            assert record.status_code == 201 and "synthetic-local-delivery-secret" not in record.text
            assert (home / "credentials.yaml").is_file()
            assert "synthetic-local-delivery-secret" not in client.get("/management", headers=headers).text
            assert "synthetic-local-delivery-secret" not in client.get(f"/sessions/{sid}", headers=headers).text
        with closing(sqlite3.connect(home / "runtime.db")) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert [tuple(row) for row in db.execute("SELECT * FROM messages WHERE id='msg_installed'")] == original
        sandbox = probe_install(Path(sys.executable), target, version, Path(directory))
    print(json.dumps({"runtime_http_api_only": "passed", "installed_renderer_assets": len(assets),
        "installed_command_sandbox": sandbox,
        "missing_provider_not_faked": True, "installed_management_memory_browser_routes": "passed",
        "installed_legacy_schema_upgrade": "passed", "raw_upgrade_history_preserved": True,
        "installed_project_instructions": "passed", "synthetic_file_credentials_write_only": "passed",
        "installed_local_task_observation": "passed", "installed_model_calls": 0,
        "installed_feishu_cli_catalogue": "passed", "installed_feishu_cli_missing_dependency": "passed",
        "installed_github_offline_management": "passed", "installed_github_network_calls": len(github_network_calls),
        "installed_task_triage_offline_management": "passed", "installed_task_triage_model_calls": len(triage_model_calls)}))


if __name__ == "__main__":
    if sys.argv[3:] == ["--sandbox"]:
        print(json.dumps(asyncio.run(check_command_sandbox(Path(sys.argv[1]).resolve(), sys.argv[2]))))
    else:
        check()
