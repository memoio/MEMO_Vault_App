from __future__ import annotations

import asyncio
import httpx
from tests.unit.entrypoints.memo_vault.auth_helpers import connect_plugin_async


async def test_background_knowledge_zip_returns_early_and_can_be_downloaded(tmp_path, monkeypatch):
    from everos.entrypoints.memo_vault.app import app
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "vault"))
    started, release = asyncio.Event(), asyncio.Event()
    async def remote(request):
        started.set()
        await release.wait()
        return httpx.Response(200, content=b"zip test bytes", headers={"content-type": "application/zip"})
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        await connect_plugin_async(client)
        client.headers["Authorization"] = "Bearer " + app.state.owner_security.secret
        app.state.everos_adapter.transport = httpx.MockTransport(remote)
        response = await asyncio.wait_for(client.post('/api/v1/knowledge-export/zip/start', json={"project_id":"personal","doc_ids":["d_" + "a" * 12]}), 2)
        assert response.status_code == 202
        job = response.json()['data']['job_id']
        await asyncio.wait_for(started.wait(), 2)
        release.set()
        for _ in range(100):
            status = (await client.get(f'/api/v1/knowledge-export/zip/jobs/{job}')).json()['data']
            if status['status'] == 'completed': break
            await asyncio.sleep(0.01)
        assert status['status'] == 'completed'
        result = await client.get(f'/api/v1/knowledge-export/zip/jobs/{job}/download')
        assert result.status_code == 200
        assert result.content == b'zip test bytes'


async def test_background_export_restart_marks_running_job_failed(tmp_path, monkeypatch):
    from everos.entrypoints.memo_vault.app import app
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "vault"))
    started = asyncio.Event()
    async def remote(request):
        started.set()
        await asyncio.Event().wait()
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        await connect_plugin_async(client)
        client.headers["Authorization"] = "Bearer " + app.state.owner_security.secret
        app.state.everos_adapter.transport = httpx.MockTransport(remote)
        response = await client.post('/api/v1/knowledge-export/zip/start', json={"project_id":"personal","doc_ids":["d_" + "a" * 12]})
        job = response.json()['data']['job_id']
        await asyncio.wait_for(started.wait(), 2)
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        await connect_plugin_async(client)
        client.headers["Authorization"] = "Bearer " + app.state.owner_security.secret
        assert (await client.get(f'/api/v1/knowledge-export/zip/jobs/{job}')).json()['data']['status'] == 'failed'
        assert (await client.get(f'/api/v1/knowledge-export/zip/jobs/{job}/download')).status_code == 404


async def test_background_export_failure_is_reported(tmp_path, monkeypatch):
    from everos.entrypoints.memo_vault.app import app
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "vault"))
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        await connect_plugin_async(client)
        client.headers["Authorization"] = "Bearer " + app.state.owner_security.secret
        app.state.everos_adapter.transport = httpx.MockTransport(lambda _: httpx.Response(503))
        response = await client.post('/api/v1/knowledge-export/zip/start', json={"project_id":"personal","doc_ids":["d_" + "a" * 12]})
        job = response.json()['data']['job_id']
        for _ in range(100):
            status = (await client.get(f'/api/v1/knowledge-export/zip/jobs/{job}')).json()['data']
            if status['status'] == 'failed': break
            await asyncio.sleep(.01)
        assert status['status'] == 'failed'
        assert status['error_message']
        assert (await client.get(f'/api/v1/knowledge-export/zip/jobs/{job}/download')).status_code == 404


async def test_knowledge_export_includes_descendant_projects(tmp_path, monkeypatch):
    import json
    from everos.entrypoints.memo_vault.app import app

    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "vault"))
    doc_root = "d_" + "1" * 12
    doc_child = "d_" + "2" * 12
    export_payloads: list[dict] = []

    async def remote(request: httpx.Request):
        path = request.url.path
        if request.method == "GET" and path == "/api/v2/knowledge/documents":
            pid = request.url.params.get("project_id")
            if pid == "personal":
                docs = [{
                    "doc_id": doc_root,
                    "category_id": "Notes",
                    "title": "Root Doc",
                    "topic_count": 1,
                    "created_at": "2026-11-28T10:00:00+00:00",
                    "source_name": "root.md",
                    "source_type": "claude",
                    "original_available": True,
                    "original_bytes": 100,
                }]
            elif pid == child_id:
                docs = [{
                    "doc_id": doc_child,
                    "category_id": "Notes",
                    "title": "Child Doc",
                    "topic_count": 2,
                    "created_at": "2026-11-29T10:00:00+00:00",
                    "source_name": "child.md",
                    "source_type": "claude",
                    "original_available": True,
                    "original_bytes": 200,
                }]
            else:
                docs = []
            return httpx.Response(200, json={"request_id": "r1", "data": {"documents": docs, "total": len(docs), "page": 1, "page_size": 100}})
        if request.method == "GET" and path == f"/api/v2/knowledge/documents/{doc_child}":
            if request.url.params.get("project_id") == child_id:
                return httpx.Response(200, json={"request_id": "r2", "data": {"doc_id": doc_child, "title": "Child Doc", "original_file_path": "/tmp/child.md"}})
            return httpx.Response(404)
        if request.method == "GET" and path == f"/api/v2/knowledge/documents/{doc_child}/original":
            if request.url.params.get("project_id") == child_id:
                return httpx.Response(200, content=b"child bytes", headers={"content-disposition": 'attachment; filename="child.md"'})
            return httpx.Response(404)
        if request.method == "POST" and path == "/api/v2/knowledge/exports":
            export_payloads.append(json.loads(request.content.decode()))
            return httpx.Response(200, content=b"merged zip bytes", headers={"content-type": "application/zip"})
        return httpx.Response(404)

    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        await connect_plugin_async(client)
        client.headers["Authorization"] = "Bearer " + app.state.owner_security.secret
        created = app.state.vault_store.create_project(name="project-a", parent_project_id="personal", description="")
        child_id = str(created["project_id"])
        app.state.everos_adapter.transport = httpx.MockTransport(remote)

        # Parent space lists both parent and child documents, newest first
        listed = await client.get("/api/v1/knowledge-export/documents", params={"project_id": "personal"})
        assert listed.status_code == 200
        data = listed.json()["data"]
        assert data["total"] == 2
        assert [item["doc_id"] for item in data["documents"]] == [doc_child, doc_root]
        assert data["documents"][0]["project_id"] == child_id
        assert data["documents"][0]["project_full_path"].endswith("/project-a")

        # Child space lists only child documents
        child_only = await client.get("/api/v1/knowledge-export/documents", params={"project_id": child_id})
        assert child_only.status_code == 200
        assert [item["doc_id"] for item in child_only.json()["data"]["documents"]] == [doc_child]

        # Detail and original download under parent scope resolve descendant document
        detail = await client.get(f"/api/v1/knowledge-export/documents/{doc_child}", params={"project_id": "personal"})
        assert detail.status_code == 200
        assert detail.json()["data"]["project_id"] == child_id
        assert detail.json()["data"]["original_available"] is True

        original = await client.get(f"/api/v1/knowledge-export/documents/{doc_child}/original", params={"project_id": "personal"})
        assert original.status_code == 200
        assert original.content == b"child bytes"

        # Background ZIP export under parent scope sends expanded project_ids
        started = await client.post("/api/v1/knowledge-export/zip/start", json={"project_id": "personal", "doc_ids": [doc_root, doc_child]})
        assert started.status_code == 202
        job = started.json()["data"]["job_id"]
        for _ in range(100):
            status = (await client.get(f"/api/v1/knowledge-export/zip/jobs/{job}")).json()["data"]
            if status["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        assert status["status"] == "completed"
        assert len(export_payloads) == 1
        assert export_payloads[0]["project_id"] == "personal"
        assert set(export_payloads[0]["project_ids"]) == {"personal", child_id}
        downloaded = await client.get(f"/api/v1/knowledge-export/zip/jobs/{job}/download")
        assert downloaded.status_code == 200
        assert downloaded.content == b"merged zip bytes"


async def test_prepare_zip_supports_multiple_project_ids(tmp_path, monkeypatch):
    import json
    import zipfile
    from types import SimpleNamespace
    from everos.core.errors import DocumentNotFoundError
    from everos.core.persistence import MemoryRoot
    from everos.service import knowledge_export as ke

    root = tmp_path / "everos-root"
    root.mkdir()
    monkeypatch.setattr(MemoryRoot, "resolve", classmethod(lambda cls: MemoryRoot(root)))

    doc_a = "d_" + "a" * 12
    doc_b = "d_" + "b" * 12
    doc_other = "d_" + "c" * 12

    def make_doc(pid: str, did: str, filename: str, content: bytes):
        doc_dir = MemoryRoot(root).knowledge_dir("app1", pid) / "Notes" / did
        (doc_dir / "_original").mkdir(parents=True)
        (doc_dir / "_original" / filename).write_bytes(content)
        md = doc_dir / "doc.md"
        md.write_text("# doc", encoding="utf-8")
        return SimpleNamespace(
            doc_id=did,
            app_id="app1",
            project_id=pid,
            title=filename,
            category_id="Notes",
            source_name=filename,
            md_path=str(md),
        )

    rows = {
        doc_a: make_doc("personal", doc_a, "a.md", b"alpha"),
        doc_b: make_doc("project-a", doc_b, "b.md", b"beta"),
        doc_other: make_doc("other", doc_other, "c.md", b"gamma"),
    }

    async def fake_get(did: str):
        return rows.get(did)

    monkeypatch.setattr(ke.knowledge_document_repo, "get_by_doc_id", fake_get)

    archive = await ke.prepare_zip([doc_a, doc_b], "app1", "personal", project_ids=["personal", "project-a"], include_derived=True)
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            names = set(zf.namelist())
            assert f"originals/{doc_a}/a.md" in names
            assert f"originals/{doc_b}/b.md" in names
            assert f"processed/{doc_b}/doc.md" in names
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest["project_ids"] == ["personal", "project-a"]
            assert {item["doc_id"]: item["project_id"] for item in manifest["documents"]} == {
                doc_a: "personal",
                doc_b: "project-a",
            }
    finally:
        archive.unlink(missing_ok=True)

    # Document outside allowed project_ids is still rejected
    import pytest
    with pytest.raises(DocumentNotFoundError):
        await ke.prepare_zip([doc_other], "app1", "personal", project_ids=["personal", "project-a"])
