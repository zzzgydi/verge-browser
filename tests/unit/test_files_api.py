from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models.sandbox import RuntimeEndpoint, SandboxKind, SandboxRecord, SandboxStatus
from app.services.files import file_service
from app.services.registry import registry

AUTH = {"Authorization": "Bearer dev-admin-token"}


def _seed_sandbox(tmp_path: Path, sandbox_id: str = "sb_files") -> SandboxRecord:
    root = tmp_path / sandbox_id
    workspace = root / "workspace"
    downloads = workspace / "downloads"
    uploads = workspace / "uploads"
    profile = workspace / "browser-profile"
    workspace.mkdir(parents=True, exist_ok=True)
    sandbox = SandboxRecord(
        id=sandbox_id,
        kind=SandboxKind.XVFB_VNC,
        status=SandboxStatus.RUNNING,
        workspace_dir=workspace,
        downloads_dir=downloads,
        uploads_dir=uploads,
        browser_profile_dir=profile,
        container_id="cid-files",
        runtime=RuntimeEndpoint(),
    )
    registry.put(sandbox)
    return sandbox


def test_files_api_virtual_paths_roundtrip_and_legacy_input_compat(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_files_rt")
    client = TestClient(create_app())
    host_marker = str(tmp_path)
    try:
        # Write via relative path -> returns /workspace/...
        write_resp = client.post(
            f"/sandbox/{sandbox.id}/files/write",
            json={"path": "notes/hello.txt", "content": "hello world", "overwrite": True},
            headers=AUTH,
        )
        assert write_resp.status_code == 200
        assert write_resp.json()["data"]["path"] == "/workspace/notes/hello.txt"
        assert host_marker not in write_resp.text

        # List returns /workspace/... paths
        list_resp = client.get(f"/sandbox/{sandbox.id}/files/list", params={"path": "/workspace/notes"}, headers=AUTH)
        assert list_resp.status_code == 200
        entries = list_resp.json()["data"]
        assert len(entries) == 1
        assert entries[0]["path"] == "/workspace/notes/hello.txt"
        assert host_marker not in list_resp.text

        # Read via virtual path, relative path, and legacy guarded host path all succeed and return /workspace/...
        for query_path in (
            "/workspace/notes/hello.txt",
            "notes/hello.txt",
            str(sandbox.workspace_dir / "notes" / "hello.txt"),
        ):
            read_resp = client.get(f"/sandbox/{sandbox.id}/files/read", params={"path": query_path}, headers=AUTH)
            assert read_resp.status_code == 200
            assert read_resp.json()["data"] == {"path": "/workspace/notes/hello.txt", "content": "hello world"}

        # Upload returns /workspace/uploads/...
        upload_resp = client.post(
            f"/sandbox/{sandbox.id}/files/upload",
            files={"upload": ("sample.txt", b"uploaded-bytes", "text/plain")},
            headers=AUTH,
        )
        assert upload_resp.status_code == 200
        assert upload_resp.json()["data"]["path"] == "/workspace/uploads/sample.txt"
        assert host_marker not in upload_resp.text

        # Download using returned virtual path works
        dl_resp = client.get(
            f"/sandbox/{sandbox.id}/files/download",
            params={"path": "/workspace/uploads/sample.txt"},
            headers=AUTH,
        )
        assert dl_resp.status_code == 200
        assert dl_resp.content == b"uploaded-bytes"
    finally:
        registry.remove(sandbox.id)


def test_files_api_rejects_escape_and_symlink_escape_with_403(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_files_sec")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top-secret", encoding="utf-8")
    (sandbox.workspace_dir / "escape_link").symlink_to(outside, target_is_directory=True)
    client = TestClient(create_app())
    try:
        for bad_path in ("../outside/secret.txt", "/workspace/../outside/secret.txt", "escape_link/secret.txt"):
            resp = client.get(f"/sandbox/{sandbox.id}/files/read", params={"path": bad_path}, headers=AUTH)
            assert resp.status_code == 403
            assert "path escapes workspace" in resp.json()["message"]

            dl_resp = client.get(f"/sandbox/{sandbox.id}/files/download", params={"path": bad_path}, headers=AUTH)
            assert dl_resp.status_code == 403

            del_resp = client.delete(f"/sandbox/{sandbox.id}/files", params={"path": bad_path}, headers=AUTH)
            assert del_resp.status_code == 403

        # Listing workspace skips escaping symlinks instead of crashing or leaking target.
        list_resp = client.get(f"/sandbox/{sandbox.id}/files/list", params={"path": "/workspace"}, headers=AUTH)
        assert list_resp.status_code == 200
        assert all(entry["name"] != "escape_link" for entry in list_resp.json()["data"])
    finally:
        registry.remove(sandbox.id)


def test_files_api_delete_root_and_non_empty_directory_return_4xx(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_files_del")
    client = TestClient(create_app())
    try:
        # Even when workspace is empty, deleting workspace root must be rejected with 400.
        for root_path in ("/workspace", "."):
            resp = client.delete(f"/sandbox/{sandbox.id}/files", params={"path": root_path}, headers=AUTH)
            assert resp.status_code == 400
            assert "workspace root" in resp.json()["message"]
        assert sandbox.workspace_dir.exists()

        # Non-empty directory returns 409, not 500.
        nested = sandbox.workspace_dir / "folder"
        nested.mkdir()
        (nested / "child.txt").write_text("hi", encoding="utf-8")
        resp = client.delete(f"/sandbox/{sandbox.id}/files", params={"path": "/workspace/folder"}, headers=AUTH)
        assert resp.status_code == 409
        assert "not empty" in resp.json()["message"]

        # After deleting child, empty directory can be deleted.
        assert client.delete(f"/sandbox/{sandbox.id}/files", params={"path": "/workspace/folder/child.txt"}, headers=AUTH).status_code == 200
        assert client.delete(f"/sandbox/{sandbox.id}/files", params={"path": "/workspace/folder"}, headers=AUTH).status_code == 200
    finally:
        registry.remove(sandbox.id)


def test_files_api_read_text_rejects_binary_and_oversized_while_download_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_files_bin")
    binary_file = sandbox.workspace_dir / "blob.bin"
    binary_bytes = b"\x89PNG\r\n\x1a\n\xff\xfe\xfd"
    binary_file.write_bytes(binary_bytes)

    large_file = sandbox.workspace_dir / "large.txt"
    large_file.write_text("x" * 2048, encoding="utf-8")
    monkeypatch.setattr(file_service, "max_read_text_bytes", 1024)

    client = TestClient(create_app())
    try:
        bin_read = client.get(f"/sandbox/{sandbox.id}/files/read", params={"path": "/workspace/blob.bin"}, headers=AUTH)
        assert bin_read.status_code == 415
        assert "UTF-8" in bin_read.json()["message"]

        bin_dl = client.get(f"/sandbox/{sandbox.id}/files/download", params={"path": "/workspace/blob.bin"}, headers=AUTH)
        assert bin_dl.status_code == 200
        assert bin_dl.content == binary_bytes

        large_read = client.get(f"/sandbox/{sandbox.id}/files/read", params={"path": "/workspace/large.txt"}, headers=AUTH)
        assert large_read.status_code == 413

        large_dl = client.get(f"/sandbox/{sandbox.id}/files/download", params={"path": "/workspace/large.txt"}, headers=AUTH)
        assert large_dl.status_code == 200
        assert len(large_dl.content) == 2048
    finally:
        registry.remove(sandbox.id)


def test_files_api_rejects_fifo_and_prevents_tmp_symlink_escape(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_files_fifo")
    fifo_path = sandbox.workspace_dir / "pipe.fifo"
    os.mkfifo(fifo_path)

    outside_victim = tmp_path / "outside_victim.txt"
    outside_victim.write_text("do-not-overwrite", encoding="utf-8")
    # Pre-plant the old deterministic .tmp symlink pointing outside workspace.
    (sandbox.workspace_dir / "notes.txt.tmp").symlink_to(outside_victim)

    client = TestClient(create_app())
    try:
        # Reading a FIFO must fail fast with 400 instead of blocking forever.
        fifo_resp = client.get(f"/sandbox/{sandbox.id}/files/read", params={"path": "/workspace/pipe.fifo"}, headers=AUTH)
        assert fifo_resp.status_code == 400
        assert "regular file" in fifo_resp.json()["message"]

        # Writing notes.txt must not follow notes.txt.tmp outside the workspace.
        write_resp = client.post(
            f"/sandbox/{sandbox.id}/files/write",
            json={"path": "notes.txt", "content": "safe-content", "overwrite": True},
            headers=AUTH,
        )
        assert write_resp.status_code == 200
        assert (sandbox.workspace_dir / "notes.txt").read_text(encoding="utf-8") == "safe-content"
        assert outside_victim.read_text(encoding="utf-8") == "do-not-overwrite"
    finally:
        registry.remove(sandbox.id)


def test_files_api_list_skips_broken_and_cyclic_symlinks(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_files_symlinks")
    (sandbox.workspace_dir / "good.txt").write_text("ok", encoding="utf-8")
    (sandbox.workspace_dir / "broken_link").symlink_to(sandbox.workspace_dir / "does_not_exist")
    (sandbox.workspace_dir / "loop_a").symlink_to(sandbox.workspace_dir / "loop_b")
    (sandbox.workspace_dir / "loop_b").symlink_to(sandbox.workspace_dir / "loop_a")

    client = TestClient(create_app())
    try:
        list_resp = client.get(f"/sandbox/{sandbox.id}/files/list", params={"path": "/workspace"}, headers=AUTH)
        assert list_resp.status_code == 200
        names = [entry["name"] for entry in list_resp.json()["data"]]
        assert names == ["good.txt"]
    finally:
        registry.remove(sandbox.id)


def test_files_api_upload_rejects_fifo_and_symlinks(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_files_upload_sec")
    sandbox.uploads_dir.mkdir(parents=True, exist_ok=True)
    fifo_path = sandbox.uploads_dir / "pipe.fifo"
    os.mkfifo(fifo_path)

    outside_dir = tmp_path / "outside_upload"
    outside_dir.mkdir()
    outside_victim = outside_dir / "victim.txt"
    outside_victim.write_text("original", encoding="utf-8")
    (sandbox.uploads_dir / "link.txt").symlink_to(outside_victim)

    client = TestClient(create_app())
    try:
        # Uploading onto an existing FIFO must fail fast with 400 without blocking.
        fifo_resp = client.post(
            f"/sandbox/{sandbox.id}/files/upload",
            files={"upload": ("pipe.fifo", b"hello", "application/octet-stream")},
            headers=AUTH,
        )
        assert fifo_resp.status_code == 400
        assert "regular file" in fifo_resp.json()["message"]

        # Uploading onto a symlink target must be rejected with 403 and leave outside target intact.
        link_resp = client.post(
            f"/sandbox/{sandbox.id}/files/upload",
            files={"upload": ("link.txt", b"pwned", "text/plain")},
            headers=AUTH,
        )
        assert link_resp.status_code == 403
        assert outside_victim.read_text(encoding="utf-8") == "original"

        # Writing into a symlinked parent directory must be rejected with 403.
        (sandbox.workspace_dir / "linked_parent").symlink_to(outside_dir, target_is_directory=True)
        write_resp = client.post(
            f"/sandbox/{sandbox.id}/files/write",
            json={"path": "linked_parent/escape.txt", "content": "bad", "overwrite": True},
            headers=AUTH,
        )
        assert write_resp.status_code == 403
        assert not (outside_dir / "escape.txt").exists()

        # Replacing uploads dir itself with a symlink must be rejected with 403.
        fifo_path.unlink()
        (sandbox.uploads_dir / "link.txt").unlink()
        sandbox.uploads_dir.rmdir()
        sandbox.uploads_dir.symlink_to(outside_dir, target_is_directory=True)
        parent_link_resp = client.post(
            f"/sandbox/{sandbox.id}/files/upload",
            files={"upload": ("escape.txt", b"bad", "text/plain")},
            headers=AUTH,
        )
        assert parent_link_resp.status_code == 403
        assert not (outside_dir / "escape.txt").exists()
    finally:
        registry.remove(sandbox.id)


@pytest.mark.asyncio
async def test_files_service_upload_pinned_dir_fd_blocks_parent_swap_toctou(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_files_toctou")
    sandbox.uploads_dir.mkdir(parents=True, exist_ok=True)
    outside_dir = tmp_path / "outside_toctou"
    outside_dir.mkdir()
    swapped_backup = sandbox.workspace_dir / "uploads_moved"

    class SwappingUpload:
        filename = "race.txt"

        def __init__(self) -> None:
            self._chunks = [b"chunk-1-", b"chunk-2"]

        async def read(self, _size: int = -1) -> bytes:
            if not self._chunks:
                return b""
            chunk = self._chunks.pop(0)
            if len(self._chunks) == 1:
                # Mid-upload: swap uploads directory with a symlink pointing outside workspace.
                sandbox.uploads_dir.rename(swapped_backup)
                sandbox.uploads_dir.symlink_to(outside_dir, target_is_directory=True)
            return chunk

    try:
        await file_service.upload(sandbox, SwappingUpload())  # type: ignore[arg-type]
        # Outside directory must remain completely untouched; data stays in the original pinned inode.
        assert not (outside_dir / "race.txt").exists()
        assert (swapped_backup / "race.txt").read_bytes() == b"chunk-1-chunk-2"
    finally:
        registry.remove(sandbox.id)

