"""Path registration is a host read and must not turn Runtime files into downloadable artifacts."""
import os

import httpx
import pytest

from aster.api import create_app
from aster.service import RunCoordinator

TOKEN = "offline-attachment-sandbox-local-test-only"


@pytest.mark.parametrize("layout", ["nested_state", "private_state", "workspace", "legacy"])
async def test_path_attachment_does_not_publish_private_state_or_link_aliases(tmp_path, layout):
    data = tmp_path / (".aster" if layout == "nested_state" else "state")
    workspace = {"workspace": data / "workspace", "legacy": data}.get(layout, tmp_path)
    c = RunCoordinator(data, tools=[], model_factory=lambda _: pytest.fail("No model requested"))
    try:
        sid = c.create_session(workspace)["id"]
        source = data / "credentials.yaml"
        source.write_text("synthetic-private-sentinel")
        public = workspace / "report.txt"
        public.write_text("known public sample")
        link = workspace / "linked.txt"
        os.link(source, link)
        app = create_app(c, token=TOKEN, manage_lifecycle=False)
        endpoint = f"/sessions/{sid}/attachments"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765",
                                     headers={"Authorization": "Bearer " + TOKEN}) as api:
            for raw in (str(source), str(link), str(data / "runtime.db"), str(data / "config.yaml"),
                        "../report.txt", r"\\offline.invalid\share\file.txt", "report.txt:stream"):
                reply = await api.post(endpoint + "/from-path", json={"path": raw})
                assert reply.status_code == 403, reply.text
                assert "synthetic-private-sentinel" not in reply.text and str(tmp_path) not in reply.text
            link.unlink()
            # Exercise the actual private pathname independently of the hard-link check.
            denied = await api.post(endpoint + "/from-path", json={"path": str(source)})
            assert denied.status_code == 403
            assert not (await api.get(endpoint)).json()["attachments"]
            reply = await api.post(endpoint + "/from-path", json={"path": "report.txt"})
            assert reply.status_code == 201, reply.text
            artifact = await api.get("/artifacts/" + reply.json()["artifact_id"])
            assert artifact.status_code == 200 and artifact.content == b"known public sample"
            upload = await api.post(endpoint, params={"filename": "user-chosen.txt"}, content=b"explicit upload")
            assert upload.status_code == 201
            if layout == "legacy":
                sub = data / "workspace"
                sub.mkdir(exist_ok=True)
                (sub / "note.txt").write_text("workspace file")
                ordinary = await api.post(endpoint + "/from-path", json={"path": "workspace/note.txt"})
                assert ordinary.status_code == 201
            assert not c.store.list_runs(sid)
    finally:
        await c.close()
