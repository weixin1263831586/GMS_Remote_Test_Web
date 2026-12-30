"""Personal documents stay human-only while external search retains its scope."""

import base64
import contextlib
import hashlib
import io
from pathlib import Path
from unittest.mock import patch as mock_patch
from zipfile import ZipFile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.knowledge import api
from features.knowledge.service import KnowledgeService
from features.knowledge.storage import KnowledgeStore
from foundation.observability import evidence_delivery
from foundation.storage import files as evidence_files


@contextlib.contextmanager
def _pinned_copies():
    """Record every private evidence directory the shared pin creates."""
    created = []
    real_scratch_dir = evidence_delivery.make_runtime_scratch_dir

    def recording_scratch_dir(prefix):
        directory = real_scratch_dir(prefix)
        created.append(Path(directory))
        return directory

    with mock_patch.object(
        evidence_delivery, "make_runtime_scratch_dir", side_effect=recording_scratch_dir
    ):
        yield created


def _released(created):
    """Private evidence directories that are still on disk."""
    return [str(path) for path in created if path.exists()]


def _add_attachment(client, doc, name, payload):
    response = client.post(
        f"/api/knowledge/docs/{doc['doc_id']}/attachments", files={"file": (name, payload)}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _attachment_file(store, doc, attachment):
    """The stored file of one attachment; the upload API does not expose its path."""
    stored = store.get_attachment("owner", doc["doc_id"], attachment["attachment_id"])
    path = api._attachment_path("owner", doc["doc_id"], stored)
    assert path is not None
    return path


@pytest.fixture
def personal_client(tmp_path, monkeypatch):
    monkeypatch.setenv("GMS_AUTH_REQUIRED", "true")
    store = KnowledgeStore(tmp_path / "knowledge.sqlite3", tmp_path / "attachments")
    service = KnowledgeService(store)
    monkeypatch.setattr(api, "_service", service)
    doc = service.create_doc_from_text(
        "owner", space_id=store.default_space_id("owner", "gms"),
        title="private note", content="private contents",
    )
    app = FastAPI()

    @app.middleware("http")
    async def identity(request, call_next):
        method = request.headers.get("X-Auth", "session")
        request.state.auth_method = method
        request.state.current_user = CurrentUser(
            id="owner" if method == "session" else "agent:test",
            username="test", role=request.headers.get("X-Role", "user") if method == "session" else "agent_service",
            resource_owner_id=request.headers.get("X-Owner", "owner"),
            extra_permissions=frozenset(filter(None, request.headers.get("X-Scopes", "").split(","))),
        )
        return await call_next(request)

    app.include_router(api.router)
    with TestClient(app) as client:
        yield client, store, doc


@pytest.mark.parametrize("auth", ["agent_token", "machine_authority"])
@pytest.mark.parametrize("scopes", ["", "knowledge.read"])
def test_nonhuman_cannot_read_or_mutate_personal_documents(personal_client, auth, scopes):
    client, store, doc = personal_client
    requests = [
        ("GET", f"/api/knowledge/docs/{doc['doc_id']}", None),
        ("PUT", f"/api/knowledge/docs/{doc['doc_id']}", {"content_md": "changed"}),
        ("DELETE", f"/api/knowledge/nodes/{doc['node_id']}", None),
        ("POST", "/api/knowledge/spaces", {"name": "new"}),
        ("DELETE", f"/api/knowledge/spaces/{doc['space_id']}", None),
    ]
    for method, path, body in requests:
        response = client.request(method, path, headers={"X-Auth": auth, "X-Scopes": scopes}, json=body)
        assert response.status_code == 403
    assert store.get_doc("owner", doc["doc_id"])["content_md"] == "private contents"


def test_human_owner_can_edit_but_another_account_cannot(personal_client):
    client, store, doc = personal_client
    path = f"/api/knowledge/docs/{doc['doc_id']}"
    assert client.get(path, headers={"X-Owner": "other"}).status_code == 404
    assert client.put(path, json={"content_md": "updated"}).status_code == 200
    assert store.get_doc("owner", doc["doc_id"])["content_md"] == "updated"


def test_markdown_bytes_follow_a_retained_revision_after_update(personal_client):
    client, _, doc = personal_client
    path = f"/api/knowledge/docs/{doc['doc_id']}"
    original = "证据信息\r\n保留原文"
    assert client.put(path, json={"content_md": original}).status_code == 200
    first = client.get(path, params={"byte_offset": 0, "byte_limit": 2}).json()["data"]
    assert first["representation"] == "markdown_utf8"
    assert client.put(path, json={"content_md": "new version"}).status_code == 200
    params = {"revision": first["revision"], "byte_offset": first["coverage"]["next_offset"]}
    rest = client.get(path, params=params).json()["data"]
    assert base64.b64decode(first["content"]) + base64.b64decode(rest["content"]) == original.encode()
    assert rest["sha256"] == first["sha256"] == hashlib.sha256(original.encode()).hexdigest()
    assert rest["coverage"]["next_offset"] is None
    assert client.get(path, params=params, headers={"X-Owner": "other"}).status_code == 404
    assert client.get(path, params=params, headers={"X-Auth": "agent_token"}).status_code == 403


def test_external_sources_are_not_subject_to_personal_human_gate(personal_client, monkeypatch):
    client, _, _ = personal_client
    monkeypatch.setattr(api._external_api, "federated_status", lambda: [])
    response = client.get("/api/knowledge/external/sources", headers={"X-Auth": "agent_token", "X-Scopes": "knowledge.read"})
    assert response.status_code == 200



def test_import_readonly_version_upload_and_original_integrity(personal_client, tmp_path, monkeypatch):
    from features.knowledge.personal_semantic import _revision

    client, store, _ = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    first = client.post("/api/knowledge/upload", files={"file": ("guide.md", b"# Guide\n\noldtoken", "text/markdown")})
    assert first.status_code == 200, first.text
    doc = first.json()["data"]
    assert doc["read_only"] and len(doc["original_sha256"]) == 64
    tree = client.get("/api/knowledge/tree", params={"space_id": doc["space_id"]}).json()["data"]["nodes"]
    imported = next(node for node in tree if node.get("doc_id") == doc["doc_id"])
    assert imported["source_file"] == "guide.md"
    assert imported["title"] == doc["title"]
    path = f"/api/knowledge/docs/{doc['doc_id']}"
    original = path + f"/attachments/{doc['original_attachment_id']}/download"
    assert client.get(original).content == b"# Guide\n\noldtoken"
    assert client.get(original, headers={"X-Owner": "other"}).status_code == 404
    assert client.put(path, json={"title": "Renamed", "tags": ["manual-tag"]}).status_code == 200
    for patch in ({"content_md": "edited"}, {"raw_content": "edited"}, {"summary": "edited"},
                  {"source": "manual"}, {"source_file": ""}):
        assert client.put(path, json=patch).status_code == 409
    versions = client.get(path + "/versions").json()["data"]["versions"]
    assert len(versions) == 2  # Original snapshot and title-only revision.
    old_version = versions[-1]
    assert client.post(path + f"/versions/{old_version['version_id']}/restore").status_code == 409
    assert client.post(path + "/attachments", files={"file": ("other.txt", b"other")}).status_code == 409
    assert client.post(path + "/versions/upload", files={"file": ("bad.bin", b"bad")}).status_code == 400
    assert client.get(path).json()["data"]["original_sha256"] == doc["original_sha256"]
    updated = client.post(path + "/versions/upload", files={"file": ("guide.md", b"# Guide\n\nnewtoken")})
    assert updated.status_code == 200, updated.text
    new = updated.json()["data"]
    assert new["doc_id"] == doc["doc_id"] and new["title"] == "Renamed"
    assert new["original_sha256"] != doc["original_sha256"] and _revision(new) != _revision(doc)
    assert client.get(original).content == b"# Guide\n\noldtoken"
    cited = client.get(path, params={"revision": _revision(doc)}).json()["data"]["cited_version"]
    assert cited["version_id"] == old_version["version_id"] and cited["raw_content"].endswith("oldtoken")
    assert client.get(path, params={"revision": "0" * 64}).status_code == 409
    assert client.get(path + f"/versions/{old_version['version_id']}").json()["data"]["raw_content"].endswith("oldtoken")
    assert not store.search("owner", "oldtoken")
    assert store.search("owner", "newtoken")
    duplicate = client.post(path + "/versions/upload", files={"file": ("guide.md", b"# Guide\n\nnewtoken")})
    assert duplicate.status_code == 200
    assert len(client.get(path + "/versions").json()["data"]["versions"]) == 3
    latest = path + f"/attachments/{new['original_attachment_id']}/download"
    from pathlib import Path
    Path(store.get_attachment("owner", doc["doc_id"], new["original_attachment_id"])["path"]).write_bytes(b"tampered")
    assert client.get(latest).status_code == 409
    assert client.delete(f"/api/knowledge/nodes/{doc['node_id']}").status_code == 200
    assert client.get(original).status_code == 404
    assert client.get(path + f"/versions/{old_version['version_id']}").status_code == 404


@pytest.mark.parametrize(("filename", "payload", "expected"), [
    ("diagram.png", b"\x89PNG\r\n\x1a\n" + b"sample", "image/png"),
    ("fake.png", b"<svg onload=alert(1)>", "application/octet-stream"),
    ("diagram.svg", b"<svg onload=alert(1)>", "application/octet-stream"),
])
def test_attachment_preview_is_owner_scoped_and_raster_only(personal_client, monkeypatch, filename, payload, expected):
    client, store, doc = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    path = f"/api/knowledge/docs/{doc['doc_id']}/attachments"
    response = client.post(path, files={"file": (filename, payload)})
    assert response.status_code == 200, response.text
    attachment = response.json()["data"]
    url = path + f"/{attachment['attachment_id']}/download"
    preview = client.get(url, params={"preview": True})
    assert preview.status_code == 200
    assert preview.headers["content-type"] == expected
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert preview.headers["content-disposition"].startswith("inline" if expected == "image/png" else "attachment")
    assert client.get(url).headers["content-type"] == "application/octet-stream"
    assert client.get(url, params={"preview": True}, headers={"X-Owner": "other"}).status_code == 404



def _markdown_package(contents, extra=None):
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("guide.md", "# Guide\n\n![图](assets/图.png)\n\n[附件](assets/note.txt)")
        archive.writestr("assets/图.png", base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jv1sAAAAASUVORK5CYII="))
        archive.writestr("assets/note.txt", contents)
        if extra:
            archive.writestr(extra, "invalid")
    return stream.getvalue()


def test_markdown_package_resources_are_version_bound(personal_client, monkeypatch):
    client, store, _ = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    upload = client.post("/api/knowledge/upload", files={"file": ("guide.zip", _markdown_package("old"))})
    assert upload.status_code == 200, upload.text
    doc = upload.json()["data"]
    assert doc["read_only"]
    path = f"/api/knowledge/docs/{doc['doc_id']}"
    current = client.get(path).json()["data"]
    assert {"path": "assets/图.png", "image": True} in current["bundle_assets"]
    old = path + f"/attachments/{doc['original_attachment_id']}/download"
    image = client.get(old, params={"resource": "assets/图.png", "preview": True})
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"
    assert client.get(old, params={"resource": "../secret.txt"}).status_code == 404
    assert client.get(old, params={"resource": "guide.md"}).status_code == 404
    assert client.get(old, params={"resource": "assets/note.txt"},
                      headers={"X-Owner": "other"}).status_code == 404
    assert client.get(old, params={"resource": "assets/note.txt"}).content == b"old"
    updated = client.post(path + "/versions/upload",
                          files={"file": ("guide.zip", _markdown_package("new"))})
    assert updated.status_code == 200, updated.text
    latest = path + f"/attachments/{updated.json()['data']['original_attachment_id']}/download"
    assert client.get(latest, params={"resource": "assets/note.txt"}).content == b"new"
    assert client.get(old, params={"resource": "assets/note.txt"}).content == b"old"
    versions = client.get(path + "/versions").json()["data"]["versions"]
    previous = client.get(path + f"/versions/{versions[-1]['version_id']}").json()["data"]
    assert previous["original_attachment_id"] == doc["original_attachment_id"]
    assert previous["bundle_assets"] == current["bundle_assets"]
    assert client.post("/api/knowledge/upload", files={
        "file": ("bad.zip", _markdown_package("invalid", "../escape.txt"))
    }).status_code == 400



def test_import_title_ignores_fences_and_falls_back_to_filename(personal_client, monkeypatch):
    client, store, _ = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    for content, expected in (
        (b"\x60\x60\x60shell\n# not a heading\nmake systemimage\n\x60\x60\x60", "Android notes"),
        (b"# Real title\n\n\x60\x60\x60shell\nmake systemimage\n\x60\x60\x60", "Real title"),
    ):
        response = client.post("/api/knowledge/upload", files={
            "file": ("Android notes.md", content, "text/markdown")
        })
        assert response.status_code == 200, response.text
        assert response.json()["data"]["title"] == expected


def test_manual_image_and_attachment_versions_are_immutable(personal_client):
    client, store, doc = personal_client
    path = f"/api/knowledge/docs/{doc['doc_id']}"
    name = "paste-" + "a" * 32 + ".png"
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j7VQAAAAASUVORK5CYII=")
    content = f"# Note\n\n![screen]({name})"
    body = {"content_md": content, "raw_content": content,
            "inline_images": [{"name": name, "data": base64.b64encode(png).decode()}]}
    assert client.put(path, json=body, headers={"X-Owner": "other"}).status_code == 404
    response = client.put(path, json=body)
    assert response.status_code == 200, response.text
    attachment = response.json()["data"]["attachments"][0]
    url = path + f"/attachments/{attachment['attachment_id']}/download?preview=true"
    assert client.get(url).content == png
    assert client.get(url).headers["content-type"] == "image/png"
    assert client.get(url, headers={"X-Owner": "other"}).status_code == 404
    versions = client.get(path + "/versions").json()["data"]["versions"]
    version = versions[0]["version_id"]
    assert client.put(path, json={"content_md": "without picture", "raw_content": "without picture"}).status_code == 200
    assert client.get(path).json()["data"]["attachments"] == []
    historical = client.get(path + f"/versions/{version}").json()["data"]
    assert historical["attachments"] == [attachment]
    restored = client.post(path + f"/versions/{version}/restore").json()["data"]
    assert restored["content_md"] == content and restored["attachments"] == [attachment]
    invalid = {**body, "inline_images": [{"name": name, "data": "not base64"}]}
    assert client.put(path, json=invalid).status_code == 422
    assert store.get_doc("owner", doc["doc_id"])["content_md"] == content


def test_attachment_only_revision_changes_and_restores_manifest(personal_client, monkeypatch):
    client, store, doc = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    endpoint = f"/api/knowledge/docs/{doc['doc_id']}"
    initial = client.get(endpoint).json()["data"]
    initial_version = client.get(endpoint + "/versions").json()["data"]["versions"][0]["version_id"]
    upload = client.post(endpoint + "/attachments", files={"file": ("notes.txt", b"attachment")})
    assert upload.status_code == 200, upload.text
    current = client.get(endpoint).json()["data"]
    assert current["current_revision"] != initial["current_revision"]
    cited = client.get(endpoint, params={"revision": initial["current_revision"]}).json()["data"]["cited_version"]
    assert cited["attachments"] == []
    latest_version = client.get(endpoint + "/versions").json()["data"]["versions"][0]["version_id"]
    assert client.post(endpoint + f"/versions/{initial_version}/restore").json()["data"]["attachments"] == []
    assert client.post(endpoint + f"/versions/{latest_version}/restore").json()["data"]["attachments"] == current["attachments"]



def test_upload_success_requires_the_original_to_read_back(personal_client, isolated_task_registry):
    """A committed row is not a successful import when its file cannot be read back."""
    import hashlib
    from pathlib import Path

    client, store, _ = personal_client
    payload = b"# Guide\n\nreadback-token\n"
    digest = hashlib.sha256(payload).hexdigest()
    real_create = store.create_doc

    def create_then_drop_original(*args, **kwargs):
        saved = real_create(*args, **kwargs)
        attachment = store.get_attachment("owner", saved["doc_id"], saved["original_attachment_id"])
        Path(attachment["path"]).unlink()
        return saved

    store.create_doc = create_then_drop_original
    try:
        response = client.post(
            "/api/knowledge/upload",
            files={"file": ("guide.md", payload, "text/markdown")},
            headers={"X-GMS-Upload-ID": "ab" * 16},
        )
    finally:
        store.create_doc = real_create
    assert response.status_code == 503
    assert response.json()["code"] == "DEPENDENCY_UNAVAILABLE"
    tasks = isolated_task_registry.list_tasks(owner_id="owner")
    assert tasks and all(task.status == "failed" for task in tasks)
    again = client.post(
        "/api/knowledge/upload",
        files={"file": ("guide.md", payload, "text/markdown")},
        headers={"X-GMS-Upload-ID": "cd" * 16},
    )
    assert again.status_code == 503
    conn = store._connect()
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM knowledge_docs WHERE user_id=? AND original_sha256=?",
            ("owner", digest),
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_import_deduplicates_bytes_within_owner_space_and_preserves_versions(personal_client, monkeypatch):
    client, store, _ = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    payload = b"# Duplicate guide\n\nOriginal"
    def upload(name, content, **kwargs):
        return client.post("/api/knowledge/upload", files={"file": (name, content)}, **kwargs)
    first = upload("guide.md", payload).json()["data"]
    assert first["import_status"] == "created"
    repeat = upload("renamed.md", payload).json()["data"]
    assert repeat["doc_id"] == first["doc_id"] and repeat["import_status"] == "duplicate"
    endpoint = f"/api/knowledge/docs/{first['doc_id']}"
    assert len(client.get(endpoint + "/versions").json()["data"]["versions"]) == 1
    assert len(store.get_doc("owner", first["doc_id"])["attachments"]) == 1
    updated = client.post(endpoint + "/versions/upload", files={"file": ("guide.md", b"# Duplicate guide\n\nUpdated")})
    assert updated.status_code == 200
    old = upload("guide.md", payload).json()["data"]
    assert old["doc_id"] == first["doc_id"] and old["import_status"] == "existing_version"
    assert "Updated" in old["content_md"]
    different = upload("guide.md", b"# Duplicate guide\n\nDifferent").json()["data"]
    assert different["doc_id"] != first["doc_id"]
    other_space_id = store.create_space("owner", "Other space")["space_id"]
    other_space = upload("guide.md", payload, data={"space_id": other_space_id}).json()["data"]
    assert other_space["doc_id"] != first["doc_id"]
    other_owner = upload("guide.md", payload, headers={"X-Owner": "other"}).json()["data"]
    assert other_owner["doc_id"] != first["doc_id"]
    tree = client.get("/api/knowledge/tree", params={"space_id": first["space_id"]}).json()["data"]["nodes"]
    matches = [node for node in tree if node.get("doc_id") in {first["doc_id"], different["doc_id"]}]
    assert len(matches) == 2


def test_concurrent_import_is_atomic(personal_client, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    _, store, _ = personal_client
    path = tmp_path / "concurrent.md"
    path.write_bytes(b"# Concurrent import")
    space = store.default_space_id("owner", "gms")

    def create(_):
        return store.create_doc("owner", space_id=space, title="Concurrent import",
                                content_md="# Concurrent import", source="md",
                                source_file=path.name, original_path=str(path))

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(create, range(4)))
    assert len({doc["doc_id"] for doc in results}) == 1
    assert sum(doc["import_status"] == "created" for doc in results) == 1
    assert len(store.list_versions("owner", results[0]["doc_id"])) == 1



def test_public_corpus_is_explicit_and_read_only_for_ordinary_users(personal_client, monkeypatch):
    client, store, private = personal_client
    from features.knowledge.storage import PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE
    admin = {"X-Owner": "owner", "X-Role": "admin"}
    ordinary = {"X-Owner": "other"}
    public_space = PUBLIC_KNOWLEDGE_SPACE
    spaces = client.get("/api/knowledge/spaces", headers=ordinary).json()["data"]["spaces"]
    shared = next(row for row in spaces if row["space_id"] == public_space)
    assert shared["visibility"] == "public" and not shared["can_manage"]
    payload = {"space_id": public_space, "title": "Shared rotation guide",
               "content_md": "屏幕旋转命令：\nsettings get system user_rotation\n"}
    assert client.post("/api/knowledge/docs", json=payload, headers=ordinary).status_code == 403
    assert client.post("/api/knowledge/docs", json=payload, headers=admin).status_code == 200
    shared_doc = store.list_docs(PUBLIC_KNOWLEDGE_OWNER)[0]
    endpoint = f"/api/knowledge/docs/{shared_doc['doc_id']}"
    read = client.get(endpoint, headers=ordinary).json()["data"]
    assert read["visibility"] == "public" and not read["can_manage"]
    assert client.get(endpoint, headers=admin).json()["data"]["can_manage"]
    assert client.get(f"/api/knowledge/docs/{private['doc_id']}", headers=ordinary).status_code == 404
    assert client.get(f"/api/knowledge/docs/{private['doc_id']}", headers={"X-Owner": "other", "X-Role": "admin"}).status_code == 404
    assert client.put(endpoint, json={"content_md": "changed"}, headers=ordinary).status_code == 403
    assert client.delete(f"/api/knowledge/nodes/{shared_doc['node_id']}", headers=ordinary).status_code == 403
    assert client.get(endpoint + "/versions", headers=ordinary).status_code == 200
    versions = client.get(endpoint + "/versions", headers=ordinary).json()["data"]["versions"]
    version = versions[0]["version_id"]
    assert client.post(endpoint + f"/versions/{version}/restore", headers=ordinary).status_code == 403
    assert client.post(endpoint + "/attachments", files={"file": ("test.txt", b"shared")}, headers=ordinary).status_code == 403
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    attachment = client.post(endpoint + "/attachments", files={"file": ("test.txt", b"shared")}, headers=admin)
    assert attachment.status_code == 200, attachment.text
    aid = attachment.json()["data"]["attachment_id"]
    assert client.get(endpoint + f"/attachments/{aid}/download", headers=ordinary).content == b"shared"
    assert client.get(endpoint + f"/attachments/{aid}/download", headers={"X-Auth": "agent_token"}).status_code == 403
    assert client.get("/api/knowledge/tree", params={"space_id": public_space}, headers=ordinary).json()["data"]["nodes"]
    assert client.post("/api/knowledge/upload", files={"file": ("policy.pdf", b"placeholder")},
                       data={"space_id": public_space, "tags": "external-policy-ai-approved"}, headers=admin).status_code == 403


def test_public_and_private_evidence_are_recalled_without_cross_owner_leakage(personal_client, monkeypatch):
    client, store, _ = personal_client
    from features.knowledge import evidence_bundle, personal_semantic
    from features.knowledge.storage import PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda _: None)
    monkeypatch.setattr(personal_semantic, "local_reranker", lambda _: None)
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda _: lambda _doc: False)
    monkeypatch.setattr(evidence_bundle, "policy_import_filter", lambda _: lambda _doc: False)
    monkeypatch.setattr(api, "policy_import_filter", lambda _: lambda _doc: False)
    store.ensure_default_spaces(PUBLIC_KNOWLEDGE_OWNER)
    public = store.create_doc(PUBLIC_KNOWLEDGE_OWNER, space_id=PUBLIC_KNOWLEDGE_SPACE, title="Shared",
                              content_md="屏幕旋转命令：\nsettings get system user_rotation\n")
    own = store.create_doc("other", space_id=store.default_space_id("other"), title="Mine",
                           content_md="屏幕旋转命令：\nsettings put system user_rotation 1\n")
    secret = store.create_doc("owner", space_id=store.default_space_id("owner"), title="Private",
                              content_md="屏幕旋转命令：\nsettings put system user_rotation 2\n")
    params = {"q": "bundle:lookup:屏幕旋转命令", "model_context": "true"}
    headers = {"X-Owner": "other"}
    data = client.get("/api/knowledge/search", params=params, headers=headers).json()["data"]
    ids = {row["doc_id"] for row in data["items"]}
    assert {public["doc_id"], own["doc_id"]} <= ids
    assert secret["doc_id"] not in ids
    assert not data["direct_reference"]
    shared = next(row for row in data["items"] if row["doc_id"] == public["doc_id"])
    read = client.get("/api/knowledge/search", params={"q": "read:" + shared["reference"], "model_context": "true"}, headers=headers)
    assert shared["snippet"] in read.json()["data"]["items"][0]["snippet"]


def test_new_account_lists_only_public_space_until_user_creates_private_space(personal_client):
    client, store, _ = personal_client
    headers = {"X-Owner": "new-owner"}
    assert store.list_spaces("new-owner") == []
    payload = client.get("/api/knowledge/spaces", headers=headers).json()["data"]
    assert [s["space_id"] for s in payload["spaces"]] == ["public_knowledge"]
    assert payload["default_space_id"] == "public_knowledge"
    tree = client.get("/api/knowledge/tree", headers=headers)
    assert tree.status_code == 200 and tree.json()["data"]["nodes"] == []
    assert store.list_spaces("new-owner") == []
    response = client.post("/api/knowledge/spaces", headers=headers, json={"name": "Android系统"})
    assert response.status_code == 200
    payload = client.get("/api/knowledge/spaces", headers=headers).json()["data"]
    assert [s["name"] for s in payload["spaces"]] == ["公共知识库", "Android系统"]
    assert payload["default_space_id"] == response.json()["data"]["space_id"]


@pytest.mark.parametrize("role", ["admin", "user"])
def test_public_library_is_pinned_and_default_selection_follows_account_role(personal_client, role):
    client, store, _ = personal_client
    headers = {"X-Owner": "owner", "X-Role": role}
    store.create_space("owner", "Android系统")
    store.create_space("owner", "GMS测试")
    store.create_space("other", "Other private library")
    private_ids = [row["space_id"] for row in store.list_spaces("owner")]
    payload = client.get("/api/knowledge/spaces", headers=headers).json()["data"]
    spaces = payload["spaces"]
    assert [row["space_id"] for row in spaces] == ["public_knowledge", *private_ids]
    assert payload["default_space_id"] == ("public_knowledge" if role == "admin" else private_ids[0])
    shared = next(row for row in spaces if row["space_id"] == "public_knowledge")
    assert shared["visibility"] == "public"
    assert shared["can_manage"] == (role == "admin")
    assert all(row["visibility"] == "private" and row["can_manage"]
               for row in spaces if row["space_id"] != "public_knowledge")


def test_public_write_endpoints_require_admin_for_upload_folder_move_and_version(personal_client, monkeypatch):
    client, store, _ = personal_client
    from features.knowledge.storage import PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE

    admin = {"X-Owner": "owner", "X-Role": "admin"}
    ordinary = {"X-Owner": "other", "X-Role": "user"}
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    scope = {"space_id": PUBLIC_KNOWLEDGE_SPACE}
    folder_url = "/api/knowledge/folders"
    upload_url = "/api/knowledge/upload"
    assert client.post(folder_url, json={**scope, "title": "Blocked"}, headers=ordinary).status_code == 403
    folder = client.post(folder_url, json={**scope, "title": "Shared folder"}, headers=admin)
    assert folder.status_code == 200, folder.text
    parent = folder.json()["data"]["node_id"]
    payload = {**scope, "parent_id": parent}
    blocked = client.post(upload_url, data=payload, files={"file": ("blocked.md", b"# Blocked")}, headers=ordinary)
    assert blocked.status_code == 403
    uploaded = client.post(upload_url, data=payload, files={"file": ("shared.md", b"# Original")}, headers=admin)
    assert uploaded.status_code == 200, uploaded.text
    doc = uploaded.json()["data"]
    endpoint = "/api/knowledge/docs/" + doc["doc_id"]
    node = "/api/knowledge/nodes/" + doc["node_id"]
    for headers in (ordinary, {**ordinary, "X-Auth": "agent_token", "X-Scopes": "knowledge.read"}):
        assert client.post(node + "/move", json={"parent_id": ""}, headers=headers).status_code == 403
        assert client.delete(node, headers=headers).status_code == 403
        assert client.delete("/api/knowledge/nodes/" + parent, headers=headers).status_code == 403
        assert client.post(endpoint + "/versions/upload", files={"file": ("shared.md", b"# Unauthorized")}, headers=headers).status_code == 403
        assert client.put(endpoint, json={"title": "Unauthorized"}, headers=headers).status_code == 403
    assert len(store.list_docs(PUBLIC_KNOWLEDGE_OWNER)) == 1
    assert client.get(endpoint, headers=ordinary).json()["data"]["content_md"] == doc["content_md"]
    assert client.post(endpoint + "/versions/upload", files={"file": ("shared.md", b"# Authorized update")}, headers=admin).status_code == 200
    assert client.post(node + "/move", json={"parent_id": ""}, headers=admin).status_code == 200
    assert client.delete(node, headers=admin).status_code == 200
    assert client.delete("/api/knowledge/nodes/" + parent, headers=admin).status_code == 200
    assert not store.list_docs(PUBLIC_KNOWLEDGE_OWNER)


def test_pdf_picture_resources_follow_exact_version_and_owner(personal_client, monkeypatch):
    import hashlib

    from features.knowledge import parsers
    from foundation.documents.parser import ParsedPdf

    client, store, _ = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j7VQAAAAASUVORK5CYII=")
    name = "pdf-images/" + hashlib.sha256(png).hexdigest() + ".png"
    markdown = f"## PDF 第 1 页\n\nAPI Level 33\n\n![picture]({name})"
    monkeypatch.setattr(parsers, "parse_pdf", lambda path: ParsedPdf(markdown, {
        "parser_revision": "fixture", "assets": {name: base64.b64encode(png).decode()}}))
    response = client.post("/api/knowledge/upload", files={"file": ("guide.pdf", b"%PDF-1.7 fake")})
    assert response.status_code == 200, response.text
    doc = response.json()["data"]
    path = f"/api/knowledge/docs/{doc['doc_id']}"
    original = path + f"/attachments/{doc['original_attachment_id']}/download"
    assert client.get(path).json()["data"]["bundle_assets"] == [{"path": name, "image": True, "pdf": True}]
    picture = client.get(original, params={"resource": name, "preview": True})
    assert picture.content == png and picture.headers["content-type"] == "image/png"
    assert client.get(original, params={"resource": name}, headers={"X-Owner": "other"}).status_code == 404
    assert client.get(original, params={"resource": "../bad"}).status_code == 404
    version = client.get(path + "/versions").json()["data"]["versions"][0]["version_id"]
    monkeypatch.setattr(parsers, "parse_pdf", lambda path: ParsedPdf("## PDF 第 1 页\n\nAPI Level 34", {
        "parser_revision": "fixture2", "assets": {}}))
    update = client.post(path + "/versions/upload", files={"file": ("guide.pdf", b"%PDF-1.7 fake")})
    assert update.status_code == 200, update.text
    assert update.json()["data"]["original_attachment_id"] == doc["original_attachment_id"]
    assert client.get(original, params={"resource": name}).status_code == 404
    assert client.get(original, params={"resource": name, "pdf_version": version}).content == png


def test_delete_private_space_cascades_and_preserves_other_corpora(personal_client, monkeypatch):
    client, store, doc = personal_client
    from features.knowledge.storage import PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE

    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    space = doc["space_id"]
    keep = store.create_space("owner", "Keep")["space_id"]
    other = store.create_space("other", "Other")["space_id"]
    store.ensure_default_spaces(PUBLIC_KNOWLEDGE_OWNER)
    root = store.create_folder("owner", space, "Nested")
    nested = store.create_doc("owner", space_id=space, parent_id=root["node_id"],
                              title="Nested doc", content_md="unique-delete-token")
    kept_doc = store.create_doc("owner", space_id=keep, title="Keep", content_md="keep")
    shared_doc = store.create_doc(PUBLIC_KNOWLEDGE_OWNER, space_id=PUBLIC_KNOWLEDGE_SPACE,
                                  title="Shared", content_md="shared")
    doc_url = f"/api/knowledge/docs/{nested['doc_id']}"
    upload = client.post(doc_url + "/attachments", files={"file": ("notes.txt", b"attachment")})
    assert upload.status_code == 200, upload.text
    aid = upload.json()["data"]["attachment_id"]
    attachment = store.get_attachment("owner", nested["doc_id"], aid)
    from pathlib import Path
    attachment_path = Path(attachment["path"])
    assert attachment_path.exists()
    version = client.get(doc_url + "/versions").json()["data"]["versions"][0]["version_id"]
    url = f"/api/knowledge/spaces/{space}"
    for role in ("user", "admin"):
        assert client.delete(url, headers={"X-Owner": "other", "X-Role": role}).status_code == 404
    assert client.delete("/api/knowledge/spaces/public_knowledge",
                         headers={"X-Role": "user"}).status_code == 403
    assert client.delete("/api/knowledge/spaces/gms").status_code == 404
    assert client.delete(url).status_code == 200
    assert client.delete(url).status_code == 404
    assert not store.list_tree("owner", space)
    assert not store.get_doc("owner", doc["doc_id"])
    assert not store.get_doc("owner", nested["doc_id"])
    assert not store.search("owner", "unique-delete-token")
    assert not attachment_path.exists()
    assert client.get(doc_url + f"/versions/{version}").status_code == 404
    assert client.get(doc_url + f"/attachments/{aid}/download").status_code == 404
    assert [row["space_id"] for row in store.list_spaces("owner")] == [keep]
    assert store.get_doc("owner", kept_doc["doc_id"])
    assert store.get_doc(PUBLIC_KNOWLEDGE_OWNER, shared_doc["doc_id"])
    assert store.list_spaces("other")[0]["space_id"] == other
    assert client.delete(f"/api/knowledge/spaces/{keep}").status_code == 200
    assert store.list_spaces("owner") == []
    assert [row["space_id"] for row in client.get("/api/knowledge/spaces").json()["data"]["spaces"]] == [PUBLIC_KNOWLEDGE_SPACE]
    with pytest.raises(ValueError, match="知识库不存在"):
        store.create_folder("owner", space, "Stale write")



def test_upload_progress_is_actor_scoped_and_request_bound(personal_client):
    from features.knowledge.upload_progress import report_upload, track_upload

    client, _, _ = personal_client
    upload_id = "a" * 32
    path = "/api/knowledge/upload/progress/" + upload_id
    assert client.get(path).json()["data"]["phase"] == "inactive"
    with track_upload("owner", upload_id, actor_id="owner"):
        assert client.get(path).json()["data"]["percent"] == 25
        report_upload("parsing", 30)
        report_upload("received", 25)
        assert client.get(path).json()["data"] == {"phase": "parsing", "percent": 30}
        assert client.get(path, headers={"X-Owner": "other"}).json()["data"]["phase"] == "inactive"
        assert client.get(path, headers={"X-Auth": "agent_token"}).status_code == 403
    assert client.get(path).json()["data"]["phase"] == "inactive"



def test_upload_progress_reaches_parser_thread_and_is_removed_on_failure(personal_client, monkeypatch):
    from features.knowledge import service
    from features.knowledge.upload_progress import upload_status
    from foundation.documents.parser import CorruptDocumentError

    client, store, _ = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    upload_id = "b" * 32
    seen = []

    def fail_parse(*args, **kwargs):
        seen.append(upload_status("owner", upload_id))
        raise CorruptDocumentError("test parser failure")

    monkeypatch.setattr(service, "parse_file", fail_parse)
    response = client.post("/api/knowledge/upload",
                           headers={"X-GMS-Upload-ID": upload_id},
                           files={"file": ("guide.pdf", b"test", "application/pdf")})
    assert response.status_code == 400
    assert response.json()["details"]["category"] == "corrupt_document"
    assert seen == [{"phase": "parsing", "percent": 30}]
    assert upload_status("owner", upload_id) is None


def test_public_library_clear_requires_admin_and_keeps_fixed_entry(personal_client, monkeypatch):
    from pathlib import Path

    from features.knowledge.storage import PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE

    client, store, private = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    public = PUBLIC_KNOWLEDGE_SPACE
    admin = {"X-Role": "admin"}
    store.ensure_default_spaces(PUBLIC_KNOWLEDGE_OWNER)
    folder = store.create_folder(PUBLIC_KNOWLEDGE_OWNER, public, "Shared folder")
    doc = store.create_doc(PUBLIC_KNOWLEDGE_OWNER, space_id=public, parent_id=folder["node_id"],
                           title="Shared", content_md="shared-clear-token")
    endpoint = f"/api/knowledge/docs/{doc['doc_id']}"
    upload = client.post(endpoint + "/attachments", headers=admin,
                         files={"file": ("shared.txt", b"shared")})
    assert upload.status_code == 200, upload.text
    aid = upload.json()["data"]["attachment_id"]
    original = Path(store.get_attachment(PUBLIC_KNOWLEDGE_OWNER, doc["doc_id"], aid)["path"])
    version = client.get(endpoint + "/versions").json()["data"]["versions"][0]["version_id"]
    url = f"/api/knowledge/spaces/{public}"
    assert client.delete(url).status_code == 403
    assert client.delete(url, headers={"X-Auth": "agent_token", "X-Scopes": "knowledge.read"}).status_code == 403
    assert store.get_doc(PUBLIC_KNOWLEDGE_OWNER, doc["doc_id"])
    assert original.exists()
    assert client.delete(url, headers=admin).status_code == 200
    assert not store.list_tree(PUBLIC_KNOWLEDGE_OWNER, public)
    assert not store.search(PUBLIC_KNOWLEDGE_OWNER, "shared-clear-token")
    assert not original.exists()
    assert client.get(endpoint).status_code == 404
    assert client.get(endpoint + f"/versions/{version}").status_code == 404
    assert client.get(endpoint + f"/attachments/{aid}/download").status_code == 404
    assert store.get_doc("owner", private["doc_id"])
    for headers in ({}, admin):
        spaces = client.get("/api/knowledge/spaces", headers=headers).json()["data"]["spaces"]
        shared = next(row for row in spaces if row["space_id"] == public)
        assert shared["doc_count"] == 0
        assert spaces[0]["space_id"] == public
    assert client.delete(url, headers=admin).status_code == 200
    assert client.post("/api/knowledge/docs", headers=admin,
                       json={"space_id": public, "title": "New shared", "content_md": "new"}).status_code == 200


def test_parser_page_progress_is_scoped_to_upload_actor_and_cleared(personal_client, monkeypatch):
    from features.knowledge import service
    from features.knowledge.upload_progress import upload_status
    from foundation.documents.progress import emit_document_progress

    client, store, _ = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    upload_id = "c" * 32
    seen = []

    def parse(*args, **kwargs):
        emit_document_progress("converting", total=12)
        seen.append(upload_status("owner", upload_id))
        assert upload_status("other", upload_id) is None
        emit_document_progress("exporting", completed=5, total=12)
        seen.append(upload_status("owner", upload_id))
        return {"text": "# Imported", "source": "pdf"}

    monkeypatch.setattr(service, "parse_file", parse)
    response = client.post("/api/knowledge/upload", headers={"X-GMS-Upload-ID": upload_id},
                           files={"file": ("guide.pdf", b"test", "application/pdf")})
    assert response.status_code == 200, response.text
    assert seen == [{"phase": "converting", "percent": 30, "total": 12},
                    {"phase": "exporting", "percent": 30, "completed": 5, "total": 12}]
    assert upload_status("owner", upload_id) is None


def test_attachment_without_recorded_digest_binds_the_delivered_bytes(personal_client, monkeypatch):
    client, store, doc = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    payload = "附件原始字节\n".encode() + bytes(range(0x80, 0x88)) + b"\xff\xfe\x00tail"
    attachment = _add_attachment(client, doc, "note.bin", payload)
    conn = store._connect()
    try:
        conn.execute("UPDATE knowledge_attachments SET sha256='' WHERE attachment_id=?",
                     (attachment["attachment_id"],))
        conn.commit()
    finally:
        conn.close()
    url = f"/api/knowledge/docs/{doc['doc_id']}/attachments/{attachment['attachment_id']}/download"
    actual = hashlib.sha256(payload).hexdigest()

    with _pinned_copies() as created:
        response = client.get(url)
        resumed = client.get(url, headers={"Range": "bytes=9-15", "If-Range": f'"{actual}"'})

    # 旧数据缺校验和：ETag 是实际完整交付原件的内容哈希，而不是 mtime 元数据值。
    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["etag"] == f'"{actual}"'
    assert response.headers["x-evidence-sha256"] == actual
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"] == 'attachment; filename="note.bin"'
    for header, value in (("content-security-policy", "sandbox"), ("x-content-type-options", "nosniff"),
                          ("referrer-policy", "no-referrer")):
        assert response.headers[header] == value
    assert resumed.status_code == 206
    assert resumed.content == payload[9:16]
    assert resumed.headers["content-range"] == f"bytes 9-15/{len(payload)}"
    assert resumed.headers["etag"] == f'"{actual}"'
    assert _released(created) == []


def test_attachment_download_refuses_bytes_that_disagree_with_the_recorded_digest(personal_client, monkeypatch):
    client, store, doc = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    payload = b"recorded attachment bytes"
    attachment = _add_attachment(client, doc, "note.bin", payload)
    recorded = attachment["sha256"]
    tampered = b"tampered replacement"
    _attachment_file(store, doc, attachment).write_bytes(tampered)
    url = f"/api/knowledge/docs/{doc['doc_id']}/attachments/{attachment['attachment_id']}/download"

    with _pinned_copies() as created:
        response = client.get(url, headers={"Range": "bytes=0-3", "If-Range": f'"{recorded}"'})

    # 摘要核对先于响应开始：Range 不会被处理，也没有任何字节或 ETag。
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "STATE_CONFLICT"
    assert body["details"] == {"expected_sha256": recorded,
                               "actual_sha256": hashlib.sha256(tampered).hexdigest()}
    for header in ("etag", "content-range", "x-evidence-sha256"):
        assert header not in response.headers
    assert tampered[:4] not in response.content and payload[:4] not in response.content
    assert _released(created) == []


def test_attachment_download_reports_a_file_rewritten_during_the_copy_as_conflict(personal_client, monkeypatch):
    client, store, doc = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    payload = b"attachment rewritten while copying"
    attachment = _add_attachment(client, doc, "note.bin", payload)
    url = f"/api/knowledge/docs/{doc['doc_id']}/attachments/{attachment['attachment_id']}/download"
    original = evidence_files.evidence_file_version
    seen = []

    def grow_after_first_version(handle):
        version = original(handle)
        seen.append(version)
        if len(seen) == 1:
            with _attachment_file(store, doc, attachment).open("ab") as extra:
                extra.write(b"grew while copying")
        return version

    with mock_patch.object(evidence_files, "evidence_file_version", side_effect=grow_after_first_version), \
            _pinned_copies() as created:
        response = client.get(url)

    # 版本变化不是摘要判定：409 建议重读，不伪造 expected/actual 摘要。
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "STATE_CONFLICT"
    assert "details" not in body
    assert payload[:4] not in response.content
    assert _released(created) == []


def test_attachment_download_pins_only_after_authorization(personal_client, monkeypatch):
    client, store, doc = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    upload = client.post("/api/knowledge/upload", files={"file": ("guide.zip", _markdown_package("old"))})
    assert upload.status_code == 200, upload.text
    imported = upload.json()["data"]
    original = (f"/api/knowledge/docs/{imported['doc_id']}/attachments/"
                f"{imported['original_attachment_id']}/download")
    plain = _add_attachment(client, doc, "note.bin", b"private note bytes")
    url = f"/api/knowledge/docs/{doc['doc_id']}/attachments/{plain['attachment_id']}/download"

    with _pinned_copies() as created:
        other = client.get(url, headers={"X-Owner": "other", "Range": "bytes=0-3"})
        agent = client.get(url, headers={"X-Auth": "agent_token", "Range": "bytes=0-3"})
        # ZIP 派生资源沿用既有授权与版本路径：按需读取已验证原件，不复制整份原件。
        asset = client.get(original, params={"resource": "assets/note.txt"})
        denied_asset = client.get(original, params={"resource": "assets/note.txt"},
                                  headers={"X-Owner": "other"})

    assert (other.status_code, agent.status_code) == (404, 403)
    for response in (other, agent):
        assert b"private note" not in response.content
        assert "etag" not in response.headers and "content-range" not in response.headers
    assert (asset.status_code, asset.content) == (200, b"old")
    assert denied_asset.status_code == 404
    assert created == []


def test_original_downloads_bind_range_to_the_served_revision(personal_client, monkeypatch):
    client, store, _ = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    upload = client.post("/api/knowledge/upload", files={"file": ("guide.md", b"# Guide\n\noldtoken")})
    doc = upload.json()["data"]
    path = f"/api/knowledge/docs/{doc['doc_id']}"
    old_url = path + f"/attachments/{doc['original_attachment_id']}/download"
    old_bytes = Path(store.get_attachment("owner", doc["doc_id"], doc["original_attachment_id"])["path"]).read_bytes()
    old_digest = hashlib.sha256(old_bytes).hexdigest()
    updated = client.post(path + "/versions/upload", files={"file": ("guide.md", b"# Guide\n\nnewtoken")})
    new = updated.json()["data"]
    new_bytes = Path(store.get_attachment("owner", doc["doc_id"], new["original_attachment_id"])["path"]).read_bytes()
    new_digest = hashlib.sha256(new_bytes).hexdigest()
    new_url = path + f"/attachments/{new['original_attachment_id']}/download"

    # 历史版本原件：内容、ETag 与续传都属于它自己的字节。
    old = client.get(old_url, headers={"Range": "bytes=0-8", "If-Range": f'"{old_digest}"'})
    assert (old.status_code, old.content, old.headers["etag"]) == (206, old_bytes[:9], f'"{old_digest}"')
    # 旧 If-Range 打到新版本原件：摘要不同，退回完整的新字节，绝不拼接。
    switched = client.get(new_url, headers={"Range": "bytes=0-8", "If-Range": f'"{old_digest}"'})
    assert (switched.status_code, switched.content, switched.headers["etag"]) == (200, new_bytes, f'"{new_digest}"')
    assert "content-range" not in switched.headers
    current = client.get(new_url, headers={"Range": "bytes=0-8", "If-Range": f'"{new_digest}"'})
    assert (current.status_code, current.content) == (206, new_bytes[:9])
    assert current.headers["content-range"] == f"bytes 0-8/{len(new_bytes)}"
    assert current.headers["x-evidence-sha256"] == new_digest


def test_identical_attachments_of_two_accounts_do_not_share_access(personal_client, monkeypatch, tmp_path):
    client, store, doc = personal_client
    monkeypatch.setattr(api, "ATTACHMENT_DIR", store.attachment_dir)
    payload = b"same bytes held by two accounts"
    digest = hashlib.sha256(payload).hexdigest()
    mine = _add_attachment(client, doc, "note.bin", payload)
    # 另一个账户持有字节完全相同的附件：相同摘要不构成访问依据。
    other_doc = KnowledgeService(store).create_doc_from_text(
        "other", space_id=store.default_space_id("other", "gms"), title="other note", content="other",
    )
    held = tmp_path / "note.bin"
    held.write_bytes(payload)
    theirs = store.add_attachment(
        "other", other_doc["doc_id"], source_path=str(held), original_name="note.bin", mime="",
    )
    assert (mine["sha256"], theirs["sha256"]) == (digest, digest)
    base = "/api/knowledge/docs"
    mine_url = f"{base}/{doc['doc_id']}/attachments/{mine['attachment_id']}/download"
    theirs_url = f"{base}/{other_doc['doc_id']}/attachments/{theirs['attachment_id']}/download"
    resume = {"Range": "bytes=0-3", "If-Range": f'"{digest}"'}

    with _pinned_copies() as created:
        own = client.get(theirs_url, headers={"X-Owner": "other", **resume})
        stolen = client.get(theirs_url, headers={"X-Owner": "owner", **resume})
        reverse = client.get(mine_url, headers={"X-Owner": "other", **resume})

    # 各自的所有者拿到的是同一摘要绑定的续传；跨账户即使摘要和 If-Range 都正确也不复制、不交付。
    assert (own.status_code, own.content, own.headers["etag"]) == (206, payload[:4], f'"{digest}"')
    assert (stolen.status_code, reverse.status_code) == (404, 404)
    for response in (stolen, reverse):
        assert payload[:4] not in response.content
        assert "etag" not in response.headers and "content-range" not in response.headers
    assert len(created) == 1 and _released(created) == []


def test_public_knowledge_semantic_index_and_tags_aggregation(personal_client, monkeypatch):
    from features.knowledge.storage import PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE

    client, store, _ = personal_client
    store.ensure_default_spaces(PUBLIC_KNOWLEDGE_OWNER)
    store.create_doc(
        "owner", space_id=store.default_space_id("owner", "gms"),
        title="private tagged", content_md="body", tags=["shared-tag", "private-only"],
    )
    store.create_doc(
        PUBLIC_KNOWLEDGE_OWNER, space_id=PUBLIC_KNOWLEDGE_SPACE,
        title="public tagged", content_md="public body", tags=["shared-tag", "public-only"],
    )

    all_tags = client.get("/api/knowledge/tags")
    assert all_tags.status_code == 200
    counts = {row["tag"]: row["count"] for row in all_tags.json()["data"]["tags"]}
    assert counts == {"shared-tag": 2, "private-only": 1, "public-only": 1}

    pub_tags = client.get("/api/knowledge/tags", params={"space_id": PUBLIC_KNOWLEDGE_SPACE})
    assert pub_tags.status_code == 200
    assert {row["tag"]: row["count"] for row in pub_tags.json()["data"]["tags"]} == {
        "shared-tag": 1, "public-only": 1,
    }

    seen_owners = []

    class FakeSemantic:
        def __init__(self, _store, owner):
            self.owner = owner

        def status(self):
            seen_owners.append(("status", self.owner))
            return {"status": "ready", "indexed": 1, "total": 1, "coverage_complete": True}

        def sync(self, batch_size=128):
            seen_owners.append(("sync", self.owner, batch_size))
            return {"status": "ready", "indexed": 1, "total": 1, "coverage_complete": True}

    monkeypatch.setattr(api, "PersonalSemantic", FakeSemantic)
    monkeypatch.setattr(api, "embedding_configuration_issue", lambda _source: None)

    assert client.get("/api/knowledge/semantic-index", params={"space_id": PUBLIC_KNOWLEDGE_SPACE}).status_code == 200
    assert client.get(
        "/api/knowledge/semantic-index",
        params={"space_id": PUBLIC_KNOWLEDGE_SPACE, "kind": "understanding", "approved_only": "true"},
    ).status_code == 422
    assert client.post("/api/knowledge/semantic-index", params={"space_id": PUBLIC_KNOWLEDGE_SPACE}).status_code == 403
    assert client.post(
        "/api/knowledge/semantic-index",
        params={"space_id": PUBLIC_KNOWLEDGE_SPACE},
        headers={"X-Role": "admin"},
    ).status_code == 200
    assert ("status", PUBLIC_KNOWLEDGE_OWNER) in seen_owners
    assert ("sync", PUBLIC_KNOWLEDGE_OWNER, 128) in seen_owners
