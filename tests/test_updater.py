"""Comprehensive unit & integration tests for the in-app software updater."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import server
from core import db
from core.updater import (
    UpdateManager,
    apply_mirror_prefix,
    compute_sha256,
    is_newer_version,
    parse_semver,
    validate_installer_filename,
    validate_update_url,
)


def test_semver_and_validation_helpers():
    assert parse_semver("2.2.0") == (2, 2, 0)
    assert parse_semver("v2.3.1-beta.1") == (2, 3, 1)
    assert parse_semver("invalid") is None

    assert is_newer_version("2.2.1", "2.2.0") is True
    assert is_newer_version("v3.0.0", "2.2.0") is True
    assert is_newer_version("2.2.0", "2.2.0") is False
    assert is_newer_version("2.1.9", "2.2.0") is False

    assert validate_update_url("https://github.com/PengzhanH/cloud-index-hub/releases/latest/download/latest.json").startswith("https://")
    assert validate_update_url("http://127.0.0.1:9000/latest.json").startswith("http://127.0.0.1")
    with pytest.raises(ValueError):
        validate_update_url("http://example.com/latest.json")
    with pytest.raises(ValueError):
        validate_update_url("javascript:alert(1)")

    assert validate_installer_filename("CloudIndexHub-Setup-v2.3.0.exe") == "CloudIndexHub-Setup-v2.3.0.exe"
    for bad in ("../evil.exe", "sub/a.exe", "setup.bat", ""):
        with pytest.raises(ValueError):
            validate_installer_filename(bad)

    assert apply_mirror_prefix(
        "https://github.com/PengzhanH/cloud-index-hub/releases/latest/download/latest.json",
        "https://gh-proxy.com",
    ) == "https://gh-proxy.com/https://github.com/PengzhanH/cloud-index-hub/releases/latest/download/latest.json"
    # Mirror prefix should NOT wrap non-GitHub hosts
    assert apply_mirror_prefix("https://oss.example.com/latest.json", "https://gh-proxy.com") == "https://oss.example.com/latest.json"


def test_updater_check_download_verify_cache_and_cleanup(tmp_path: Path):
    installer_bytes = b"MZ" + (b"FAKE_INNO_SETUP_PAYLOAD_" * 4096)
    expected_sha = hashlib.sha256(installer_bytes).hexdigest().lower()

    manifest = {
        "version": "2.3.0",
        "published_at": "2027-01-01T00:00:00Z",
        "release_notes": "New features and bug fixes",
        "filename": "CloudIndexHub-Setup-v2.3.0.exe",
        "download_url": "https://github.com/PengzhanH/cloud-index-hub/releases/download/v2.3.0/CloudIndexHub-Setup-v2.3.0.exe",
        "size_bytes": len(installer_bytes),
        "sha256": expected_sha,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("latest.json"):
            return httpx.Response(200, json=manifest)
        if request.url.path.endswith(".exe"):
            return httpx.Response(
                200,
                content=installer_bytes,
                headers={
                    "content-type": "application/octet-stream",
                    "content-length": str(len(installer_bytes)),
                },
            )
        return httpx.Response(404)

    updates_dir = tmp_path / "updates"
    mgr = UpdateManager(
        get_updates_dir=lambda: updates_dir,
        current_version="2.2.0",
        manifest_url="https://github.com/PengzhanH/cloud-index-hub/releases/latest/download/latest.json",
        transport=httpx.MockTransport(handler),
    )

    async def _run():
        st = await mgr.check_for_update()
        assert st["status"] == "available"
        assert st["has_update"] is True
        assert st["release"]["version"] == "2.3.0"

        await mgr.start_download()
        assert mgr._download_task is not None
        await mgr._download_task

        st2 = mgr.get_status()
        assert st2["status"] == "ready"
        assert st2["percent"] == 100.0
        ready_path = mgr.verify_ready_installer()
        assert ready_path.exists()
        assert compute_sha256(ready_path) == expected_sha

        # Re-checking with verified file present should immediately reuse cache -> ready
        mgr.status = "idle"
        st3 = await mgr.check_for_update()
        assert st3["status"] == "ready"

        # Cleanup should remove stale .part and <= current_version installers, keeping v2.3.0
        (updates_dir / "old.part").write_bytes(b"partial")
        (updates_dir / "CloudIndexHub-Setup-v2.1.0.exe").write_bytes(b"old")
        removed = mgr.cleanup_old_installers()
        assert removed == 2
        assert ready_path.exists()

    asyncio.run(_run())


def test_updater_rejects_sha256_mismatch_and_html_redirect(tmp_path: Path):
    updates_dir = tmp_path / "updates"
    bad_bytes = b"CORRUPTED_BINARY_DATA"
    wrong_sha = "0" * 64

    manifest = {
        "version": "2.3.0",
        "filename": "CloudIndexHub-Setup-v2.3.0.exe",
        "download_url": "https://github.com/PengzhanH/cloud-index-hub/releases/download/v2.3.0/CloudIndexHub-Setup-v2.3.0.exe",
        "size_bytes": len(bad_bytes),
        "sha256": wrong_sha,
    }

    mode = {"html": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("latest.json"):
            return httpx.Response(200, json=manifest)
        if mode["html"]:
            return httpx.Response(200, text="<html>Login Required</html>", headers={"content-type": "text/html"})
        return httpx.Response(200, content=bad_bytes, headers={"content-type": "application/octet-stream"})

    mgr = UpdateManager(
        get_updates_dir=lambda: updates_dir,
        current_version="2.2.0",
        manifest_url="https://github.com/PengzhanH/cloud-index-hub/releases/latest/download/latest.json",
        transport=httpx.MockTransport(handler),
    )

    async def _run():
        await mgr.check_for_update()
        await mgr.start_download()
        await mgr._download_task
        assert mgr.status == "error"
        assert "SHA-256" in mgr.message
        assert not (updates_dir / "CloudIndexHub-Setup-v2.3.0.exe").exists()
        assert not (updates_dir / "CloudIndexHub-Setup-v2.3.0.exe.part").exists()

        # Test HTML login page rejection (e.g., Gitee redirect)
        mode["html"] = True
        mgr.status = "available"
        await mgr.start_download()
        await mgr._download_task
        assert mgr.status == "error"
        assert "HTML" in mgr.message
        assert not (updates_dir / "CloudIndexHub-Setup-v2.3.0.exe.part").exists()

    asyncio.run(_run())


def test_updater_api_endpoints_and_apply_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "index.sqlite3"
    env_path = tmp_path / ".env"
    updates_dir = tmp_path / "updates"
    installer_bytes = b"MZ_VALID_SETUP_DATA_123456"
    expected_sha = hashlib.sha256(installer_bytes).hexdigest().lower()

    manifest = {
        "version": "2.4.0",
        "published_at": "2027-02-01T00:00:00Z",
        "release_notes": "v2.4.0 test notes",
        "filename": "CloudIndexHub-Setup-v2.4.0.exe",
        "download_url": "https://github.com/PengzhanH/cloud-index-hub/releases/download/v2.4.0/CloudIndexHub-Setup-v2.4.0.exe",
        "size_bytes": len(installer_bytes),
        "sha256": expected_sha,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("latest.json"):
            return httpx.Response(200, json=manifest)
        return httpx.Response(200, content=installer_bytes, headers={"content-type": "application/octet-stream"})

    test_mgr = UpdateManager(
        get_updates_dir=lambda: updates_dir,
        current_version="2.2.0",
        manifest_url="https://github.com/PengzhanH/cloud-index-hub/releases/latest/download/latest.json",
        transport=httpx.MockTransport(handler),
    )

    monkeypatch.setattr(server, "DB_PATH", db_path)
    monkeypatch.setattr(server, "ENV_FILE", env_path)
    monkeypatch.setattr(server, "UPDATES_DIR", updates_dir)
    monkeypatch.setattr(server, "SCHEDULER_FILE", tmp_path / "scheduler.json")
    monkeypatch.setattr(server, "_updater", test_mgr)
    monkeypatch.setattr(server, "_APPLY_UPDATE_HANDLER", None)

    with TestClient(server.app) as client:
        r_cfg = client.put(
            "/api/updater/config",
            json={
                "manifest_url": "https://github.com/PengzhanH/cloud-index-hub/releases/latest/download/latest.json",
                "mirror_prefix": "https://gh-proxy.com",
                "auto_check": False,
            },
        )
        assert r_cfg.status_code == 200
        assert env_path.exists()
        assert "UPDATE_MIRROR_PREFIX=https://gh-proxy.com" in env_path.read_text(encoding="utf-8")

        # Reject insecure public HTTP URL
        r_bad = client.put(
            "/api/updater/config",
            json={"manifest_url": "http://evil.example.com/latest.json", "mirror_prefix": "", "auto_check": True},
        )
        assert r_bad.status_code == 400

        # Check + download
        r_chk = client.post("/api/updater/check")
        assert r_chk.status_code == 200
        assert r_chk.json()["has_update"] is True

        r_dl = client.post("/api/updater/download")
        assert r_dl.status_code == 200

        # Wait briefly for in-memory mock stream to finish
        for _ in range(30):
            st = client.get("/api/updater/status").json()
            if st["status"] == "ready":
                break
        assert st["status"] == "ready"

        # Without desktop handler -> auto_install=False
        r_apply_web = client.post("/api/updater/apply")
        assert r_apply_web.status_code == 200
        assert r_apply_web.json()["auto_install"] is False

        # With desktop handler -> auto_install=True
        called: list[Path] = []
        server.register_apply_update_handler(lambda p: called.append(p))
        r_apply_desk = client.post("/api/updater/apply")
        assert r_apply_desk.status_code == 200
        assert r_apply_desk.json()["auto_install"] is True

        # Tamper file on disk -> secondary SHA-256 check must block apply (409)
        Path(st["installer_path"]).write_bytes(b"TAMPERED")
        r_tamper = client.post("/api/updater/apply")
        assert r_tamper.status_code == 409


def test_sqlite_schema_user_version_migration(tmp_path: Path):
    db_path = tmp_path / "mig.sqlite3"
    db.init_db(db_path)
    conn = db.connect_db(db_path)
    try:
        ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        assert ver == db.SCHEMA_VERSION
    finally:
        conn.close()
