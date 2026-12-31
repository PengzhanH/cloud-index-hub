"""Backend API, SQLite/FTS5, CSV export, auth, and recovery tests."""

from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

import server
from core.alist_client import AListClient, build_storage_addition
from core.auth_capture import (
    extract_refresh_token_from_url,
    format_quark_cookies,
    has_baidu_session_cookies,
    is_oplist_host,
)
from core.config import (
    classify_extension,
    escape_like,
    get_parent_path,
    normalize_modified_at,
    normalize_path,
    sanitize_csv_cell,
)
from core.db import annotate_copies_with_retention
from core.scheduler import compute_next_run


def _init_schema_and_seed(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;

            CREATE TABLE files_index (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                account_tag TEXT NOT NULL,
                file_name TEXT NOT NULL,
                parent_path TEXT NOT NULL,
                full_path TEXT NOT NULL UNIQUE,
                is_dir INTEGER NOT NULL DEFAULT 0,
                size INTEGER NOT NULL DEFAULT 0,
                modified_at TEXT DEFAULT '',
                indexed_at TEXT DEFAULT '2026-12-01T00:00:00Z'
            );

            CREATE INDEX idx_files_tree
                ON files_index (account_tag, parent_path, is_dir DESC, file_name ASC);
            CREATE INDEX idx_files_platform_account
                ON files_index (platform, account_tag);
            CREATE INDEX idx_files_dup
                ON files_index (is_dir, file_name, size);

            CREATE VIRTUAL TABLE files_fts USING fts5(
                file_name,
                full_path,
                content='files_index',
                content_rowid='id',
                tokenize='trigram'
            );

            CREATE TRIGGER files_index_ai AFTER INSERT ON files_index BEGIN
                INSERT INTO files_fts(rowid, file_name, full_path)
                VALUES (new.id, new.file_name, new.full_path);
            END;

            CREATE TRIGGER files_index_ad AFTER DELETE ON files_index BEGIN
                INSERT INTO files_fts(files_fts, rowid, file_name, full_path)
                VALUES ('delete', old.id, old.file_name, old.full_path);
            END;

            CREATE TRIGGER files_index_au AFTER UPDATE ON files_index BEGIN
                INSERT INTO files_fts(files_fts, rowid, file_name, full_path)
                VALUES ('delete', old.id, old.file_name, old.full_path);
                INSERT INTO files_fts(rowid, file_name, full_path)
                VALUES (new.id, new.file_name, new.full_path);
            END;

            CREATE TABLE scan_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_tag TEXT NOT NULL,
                dir_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                retries INTEGER NOT NULL DEFAULT 0,
                next_retry_at REAL NOT NULL DEFAULT 0,
                last_error TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                UNIQUE(account_tag, dir_path)
            );

            CREATE TABLE account_state (
                account_tag TEXT PRIMARY KEY,
                cooldown_until REAL NOT NULL DEFAULT 0,
                health_status TEXT NOT NULL DEFAULT 'ok',
                last_error TEXT DEFAULT ''
            );

            CREATE TABLE scan_jobs (
                account_tag TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'idle',
                mode TEXT NOT NULL DEFAULT '',
                target_path TEXT NOT NULL DEFAULT '',
                started_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                scanned_dirs INTEGER NOT NULL DEFAULT 0,
                last_message TEXT DEFAULT ''
            );
            """
        )

        rows = [
            # baidu_main 目录层级
            ("baidu", "baidu_main", "工作", "/baidu_main", "/baidu_main/工作", 1, 0, "2026-11-01T10:00:00Z"),
            ("baidu", "baidu_main", "工作归档", "/baidu_main", "/baidu_main/工作归档", 1, 0, "2026-11-02T10:00:00Z"),
            ("baidu", "baidu_main", "2026工作周报.pdf", "/baidu_main/工作", "/baidu_main/工作/2026工作周报.pdf", 0, 2 * 1024 * 1024, "2026-11-10T10:00:00Z"),
            ("baidu", "baidu_main", "2025旧周报.pdf", "/baidu_main/工作归档", "/baidu_main/工作归档/2025旧周报.pdf", 0, 2 * 1024 * 1024, "2026-09-01T10:00:00Z"),
            # 含 URL 敏感字符（#、%、空格）的文件名
            ("baidu", "baidu_main", "C++ #1 100%.pdf", "/baidu_main", "/baidu_main/C++ #1 100%.pdf", 0, 512 * 1024, "2026-11-15T10:00:00Z"),
            # 跨账号重复文件（同名 + 同大小 50MB）
            ("baidu", "baidu_main", "dataset.tar.gz", "/baidu_main", "/baidu_main/dataset.tar.gz", 0, 50 * 1024 * 1024, "2026-10-01T10:00:00Z"),
            ("aliyun", "aliyun_work", "dataset.tar.gz", "/aliyun_work", "/aliyun_work/dataset.tar.gz", 0, 50 * 1024 * 1024, "2026-11-20T10:00:00Z"),
            # 公式注入风险文件名（用于验证 CSV 导出防护）
            ("baidu", "baidu_main", "=SUM(1,1).csv", "/baidu_main", "/baidu_main/=SUM(1,1).csv", 0, 5 * 1024 * 1024, "2026-11-20T10:00:00Z"),
            ("aliyun", "aliyun_work", "=SUM(1,1).csv", "/aliyun_work", "/aliyun_work/=SUM(1,1).csv", 0, 5 * 1024 * 1024, "2026-11-20T10:00:00Z"),
            # 同账号同名（cross_account 不计入，scope=all 计入）
            ("quark", "quark_a", "notes.md", "/quark_a/a", "/quark_a/a/notes.md", 0, 10 * 1024 * 1024, "2026-10-01T10:00:00Z"),
            ("quark", "quark_a", "notes.md", "/quark_a/b", "/quark_a/b/notes.md", 0, 10 * 1024 * 1024, "2026-10-02T10:00:00Z"),
            # 文件夹同名不应算作重复文件
            ("baidu", "baidu_main", "assets", "/baidu_main", "/baidu_main/assets", 1, 0, "2026-10-01T10:00:00Z"),
            ("aliyun", "aliyun_work", "assets", "/aliyun_work", "/aliyun_work/assets", 1, 0, "2026-10-01T10:00:00Z"),
            # 含 % 和 _ 的目录前缀转义测试样本（正反两面）
            ("baidu", "baidu_main", "100%_report", "/baidu_main", "/baidu_main/100%_report", 1, 0, "2026-11-11T10:00:00Z"),
            ("baidu", "baidu_main", "final.pdf", "/baidu_main/100%_report", "/baidu_main/100%_report/final.pdf", 0, 1024 * 1024, "2026-11-12T10:00:00Z"),
            ("baidu", "baidu_main", "v1_draft", "/baidu_main", "/baidu_main/v1_draft", 1, 0, "2026-11-13T10:00:00Z"),
            ("baidu", "baidu_main", "spec.md", "/baidu_main/v1_draft", "/baidu_main/v1_draft/spec.md", 0, 512 * 1024, "2026-11-14T10:00:00Z"),
            ("baidu", "baidu_main", "v1Xdraft", "/baidu_main", "/baidu_main/v1Xdraft", 1, 0, "2026-11-13T10:00:00Z"),
            ("baidu", "baidu_main", "spec.md", "/baidu_main/v1Xdraft", "/baidu_main/v1Xdraft/spec.md", 0, 512 * 1024, "2026-11-14T10:00:00Z"),
        ]

        conn.executemany(
            """
            INSERT INTO files_index
                (platform, account_tag, file_name, parent_path, full_path, is_dir, size, modified_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "test_index.sqlite3"
    _init_schema_and_seed(db_path)

    monkeypatch.setattr(server, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(server, "ENV_FILE", tmp_path / ".env", raising=False)
    monkeypatch.setattr(server, "ACCOUNTS_FILE", tmp_path / "accounts.json", raising=False)
    monkeypatch.setattr(server, "SCHEDULER_FILE", tmp_path / "scheduler.json", raising=False)
    monkeypatch.setattr(server, "ALIST_BASE_URL", "http://127.0.0.1:5244", raising=False)
    monkeypatch.setattr(server, "ALIST_USERNAME", "readonly", raising=False)
    monkeypatch.setattr(server, "ALIST_PASSWORD", "init_pwd", raising=False)
    monkeypatch.setattr(server, "ALIST_TOKEN", "", raising=False)
    monkeypatch.setattr(server, "APP_USERNAME", "", raising=False)
    monkeypatch.setattr(server, "APP_PASSWORD", "", raising=False)
    monkeypatch.setattr(server, "APP_AUTH_TOKEN", "", raising=False)
    monkeypatch.setattr(
        server,
        "ACCOUNTS_CONFIG",
        {
            "baidu_main": {"tag": "baidu_main", "platform": "baidu", "display_name": "百度主号", "root_path": "/baidu_main"},
            "aliyun_work": {"tag": "aliyun_work", "platform": "aliyun", "display_name": "阿里工作", "root_path": "/aliyun_work"},
            "quark_a": {"tag": "quark_a", "platform": "quark", "display_name": "夸克A", "root_path": "/quark_a"},
        },
        raising=False,
    )

    server._RUNNING_ACCOUNTS.clear()

    async def _noop_rescan(account_tag: str, path: str = "", force_refresh: bool = True) -> None:
        return None

    monkeypatch.setattr(server, "run_account_rescan", _noop_rescan, raising=False)

    with TestClient(server.app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# Unit tests for path, time, retention, and CSV helpers
# ---------------------------------------------------------------------------


def test_path_and_escape_helpers():
    assert normalize_path("") == "/"
    assert normalize_path("///") == "/"
    assert normalize_path("baidu_main/工作/") == "/baidu_main/工作"
    assert get_parent_path("/") == ""
    assert get_parent_path("/baidu_main") == "/"
    assert get_parent_path("/baidu_main/工作") == "/baidu_main"
    assert escape_like(r"100%_a\b") == r"100\%\_a\\b"


def test_time_normalization_and_retention_annotation():
    assert normalize_modified_at("2026-11-20 10:00:00") == "2026-11-20T10:00:00Z"
    assert normalize_modified_at("2026-11-20T18:00:00+08:00") == "2026-11-20T10:00:00Z"
    assert normalize_modified_at("") == ""

    # Tied latest + older + missing
    annotated = annotate_copies_with_retention(
        [
            {"id": 1, "modified_at": "2026-11-20T10:00:00Z"},
            {"id": 2, "modified_at": "2026-11-20T10:00:00Z"},
            {"id": 3, "modified_at": "2026-10-01T10:00:00Z"},
            {"id": 4, "modified_at": ""},
        ]
    )
    hints = {row["id"]: (row["age_rank"], row["retention_hint"]) for row in annotated}
    assert hints[1] == (1, "keep_latest")
    assert hints[2] == (1, "keep_latest")
    assert hints[3] == (2, "review_candidate")
    assert hints[4] == (None, "unknown")

    # All missing -> all unknown
    unknowns = annotate_copies_with_retention([{"id": 1, "modified_at": ""}, {"id": 2, "modified_at": ""}])
    assert all(u["retention_hint"] == "unknown" and u["age_rank"] is None for u in unknowns)


def test_csv_formula_sanitization():
    assert sanitize_csv_cell("=SUM(1,1)") == "'=SUM(1,1)"
    assert sanitize_csv_cell(" @cmd") == "' @cmd"
    assert sanitize_csv_cell("+1+1") == "'+1+1"
    assert sanitize_csv_cell("-2") == "'-2"
    assert sanitize_csv_cell("\t=1") == "'\t=1"
    assert sanitize_csv_cell("normal.pdf") == "normal.pdf"


# ---------------------------------------------------------------------------
# API Integration Tests
# ---------------------------------------------------------------------------


def test_accounts_overview_and_scan_status(client: TestClient):
    resp = client.get("/api/accounts")
    assert resp.status_code == 200
    data = resp.json()
    assert set(data["platforms"]) == {"aliyun", "baidu", "quark"}
    baidu = next(a for a in data["accounts"] if a["tag"] == "baidu_main")
    assert baidu["file_count"] > 0
    assert baidu["dir_count"] > 0

    status_resp = client.get("/api/scan-status")
    assert status_resp.status_code == 200
    assert status_resp.json()["has_active_jobs"] is False


def test_tree_returns_direct_children_only_and_encodes_alist_url(client: TestClient):
    resp = client.get("/api/tree", params={"account_tag": "baidu_main", "path": "/baidu_main"})
    assert resp.status_code == 200
    data = resp.json()

    names = [item["file_name"] for item in data["items"]]
    assert "工作" in names
    assert "工作归档" in names
    assert "dataset.tar.gz" in names
    assert "2026工作周报.pdf" not in names  # 不应混入孙子级

    special = next(it for it in data["items"] if it["file_name"] == "C++ #1 100%.pdf")
    alist_url = special["alist_url"]
    assert "%23" in alist_url
    assert "%25" in alist_url
    assert "%20" in alist_url
    assert unquote(alist_url).endswith("/baidu_main/C++ #1 100%.pdf")

    # Pagination check
    page1 = client.get(
        "/api/tree", params={"account_tag": "baidu_main", "path": "/baidu_main", "limit": 2, "offset": 0}
    ).json()
    page2 = client.get(
        "/api/tree", params={"account_tag": "baidu_main", "path": "/baidu_main", "limit": 2, "offset": 2}
    ).json()
    assert len(page1["items"]) == 2
    assert page1["has_more"] is True
    assert page1["total"] == data["total"]
    assert page1["items"][0]["full_path"] != page2["items"][0]["full_path"]


def test_search_chinese_substring_and_fts_special_chars(client: TestClient):
    # 1. 短中文子串（<3 字符）自动降级 LIKE，可命中“2026工作周报.pdf”
    resp_short = client.get(
        "/api/search",
        params={"q": "周报", "account_tag": "baidu_main", "path_prefix": "/baidu_main/工作"},
    )
    assert resp_short.status_code == 200
    paths = [it["full_path"] for it in resp_short.json()["items"]]
    assert "/baidu_main/工作/2026工作周报.pdf" in paths
    assert "/baidu_main/工作归档/2025旧周报.pdf" not in paths

    # 2. 长中文子串走 trigram FTS5
    resp_trigram = client.get("/api/search", params={"q": "工作周报", "account_tag": "baidu_main"})
    assert resp_trigram.status_code == 200
    assert any(it["file_name"] == "2026工作周报.pdf" for it in resp_trigram.json()["items"])

    # 3. FTS5 特殊符号（. / + / # / - / : / "）不能导致 500 语法报错
    for tricky_q in ["dataset.tar.gz", "C++ #1", "v1-draft", 'foo:bar "baz"']:
        resp = client.get("/api/search", params={"q": tricky_q})
        assert resp.status_code == 200, f"query failed: {tricky_q}"


def test_search_path_prefix_escapes_percent_and_underscore(client: TestClient):
    resp_pct = client.get(
        "/api/search",
        params={
            "q": "final",
            "account_tag": "baidu_main",
            "path_prefix": "/baidu_main/100%_report",
        },
    )
    assert resp_pct.status_code == 200
    pct_paths = [it["full_path"] for it in resp_pct.json()["items"]]
    assert "/baidu_main/100%_report/final.pdf" in pct_paths

    resp_pct_mismatch = client.get(
        "/api/search",
        params={
            "q": "final",
            "account_tag": "baidu_main",
            "path_prefix": "/baidu_main/100%",
        },
    )
    assert resp_pct_mismatch.status_code == 200
    assert resp_pct_mismatch.json()["items"] == []

    resp_underscore = client.get(
        "/api/search",
        params={
            "q": "spec",
            "account_tag": "baidu_main",
            "path_prefix": "/baidu_main/v1_draft",
        },
    )
    assert resp_underscore.status_code == 200
    spec_paths = [it["full_path"] for it in resp_underscore.json()["items"]]
    assert "/baidu_main/v1_draft/spec.md" in spec_paths
    assert "/baidu_main/v1Xdraft/spec.md" not in spec_paths


def test_duplicates_scope_and_excludes_dirs(client: TestClient):
    resp = client.get("/api/duplicates", params={"min_size": 1024 * 1024})
    assert resp.status_code == 200
    data = resp.json()

    file_names = [g["file_name"] for g in data["groups"]]
    assert "dataset.tar.gz" in file_names
    assert "=SUM(1,1).csv" in file_names
    assert "notes.md" not in file_names
    assert "assets" not in file_names

    target = next(g for g in data["groups"] if g["file_name"] == "dataset.tar.gz")
    assert target["account_count"] == 2
    assert target["redundant_bytes"] == 50 * 1024 * 1024
    hints = {c["account_tag"]: c["retention_hint"] for c in target["copies"]}
    assert hints["aliyun_work"] == "keep_latest"
    assert hints["baidu_main"] == "review_candidate"

    resp_all = client.get("/api/duplicates", params={"min_size": 1024 * 1024, "scope": "all"})
    assert resp_all.status_code == 200
    all_names = [g["file_name"] for g in resp_all.json()["groups"]]
    assert "notes.md" in all_names
    assert "assets" not in all_names


def test_duplicates_csv_streaming_export_protects_formulas(client: TestClient):
    resp = client.get("/api/duplicates/export.csv", params={"min_size": 1024 * 1024})
    assert resp.status_code == 200
    raw = resp.content
    assert raw.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM
    text = raw.decode("utf-8-sig")
    assert "\r\n" in text
    assert "'=SUM(1,1).csv" in text
    assert "keep_latest" in text
    assert "review_candidate" in text


def test_rescan_conflict_cancel_and_path_guard(client: TestClient):
    # Path outside account root -> 400
    bad_path = client.post("/api/accounts/baidu_main/rescan", params={"path": "/aliyun_work"})
    assert bad_path.status_code == 400

    # Conflict 409 when running
    server._RUNNING_ACCOUNTS.add("baidu_main")
    try:
        resp = client.post("/api/accounts/baidu_main/rescan")
        assert resp.status_code == 409
    finally:
        server._RUNNING_ACCOUNTS.discard("baidu_main")

    # Normal accepted rescan + cancel endpoint
    ok_resp = client.post("/api/accounts/baidu_main/rescan", params={"path": "/baidu_main/工作"})
    assert ok_resp.status_code == 200
    assert ok_resp.json()["accepted"] is True

    cancel_resp = client.post("/api/accounts/baidu_main/cancel")
    assert cancel_resp.status_code == 200


def test_optional_auth_enforcement(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(server, "APP_USERNAME", "admin", raising=False)
    monkeypatch.setattr(server, "APP_PASSWORD", "secret123", raising=False)
    monkeypatch.setattr(server, "APP_AUTH_TOKEN", "tok-xyz", raising=False)

    assert client.get("/api/accounts").status_code == 401
    assert client.get("/api/accounts", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/accounts", headers={"Authorization": "Bearer tok-xyz"}).status_code == 200

    basic = base64.b64encode(b"admin:secret123").decode("ascii")
    assert client.get("/api/accounts", headers={"Authorization": f"Basic {basic}"}).status_code == 200


def test_startup_recovers_stale_running_tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "recover_test.sqlite3"
    _init_schema_and_seed(db_path)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO scan_queue (account_tag, dir_path, status) VALUES ('baidu_main', '/baidu_main/工作', 'running')"
        )
        conn.execute(
            "INSERT INTO scan_jobs (account_tag, status, mode) VALUES ('baidu_main', 'running', 'full')"
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(server, "DB_PATH", db_path, raising=False)
    with TestClient(server.app):
        pass

    conn = sqlite3.connect(db_path)
    try:
        q_status = conn.execute(
            "SELECT status FROM scan_queue WHERE account_tag='baidu_main' AND dir_path='/baidu_main/工作'"
        ).fetchone()[0]
        j_status = conn.execute(
            "SELECT status FROM scan_jobs WHERE account_tag='baidu_main'"
        ).fetchone()[0]
        assert q_status == "pending"
        assert j_status in ("interrupted", "idle")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Gateway Settings, AList Discovery, and Account CRUD (Hot-Reload) Tests
# ---------------------------------------------------------------------------


def test_gateway_settings_persist_and_preserve_secrets(client: TestClient):
    # Initial GET masks secrets
    r0 = client.get("/api/settings/gateway")
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["alist_base_url"] == "http://127.0.0.1:5244"
    assert d0["alist_manage_url"] == "http://127.0.0.1:5244/@manage/storages"
    assert d0["has_password"] is True
    assert "init_pwd" not in json.dumps(d0)

    # Update URL without sending password -> must preserve existing password
    r1 = client.put(
        "/api/settings/gateway",
        json={"alist_base_url": "http://127.0.0.1:5255/", "alist_username": "reader2"},
    )
    assert r1.status_code == 200
    assert r1.json()["alist_base_url"] == "http://127.0.0.1:5255"
    assert r1.json()["has_password"] is True
    assert server.ALIST_PASSWORD == "init_pwd"
    assert server.ALIST_BASE_URL == "http://127.0.0.1:5255"

    # Invalid URL rejected with 400
    r_bad = client.put("/api/settings/gateway", json={"alist_base_url": "ftp://bad"})
    assert r_bad.status_code == 400

    # Clear password explicitly
    r2 = client.put(
        "/api/settings/gateway",
        json={"alist_base_url": "http://127.0.0.1:5255", "alist_username": "reader2", "clear_password": True},
    )
    assert r2.status_code == 200
    assert r2.json()["has_password"] is False
    assert server.ALIST_PASSWORD == ""

    env_text = server.ENV_FILE.read_text(encoding="utf-8")
    assert "ALIST_BASE_URL=http://127.0.0.1:5255" in env_text
    assert "ALIST_USERNAME=reader2" in env_text


def test_gateway_test_and_discover_and_import_accounts(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"code": 200, "data": {"token": "mock-jwt"}})
        if request.url.path == "/api/admin/storage/list":
            # Simulate read-only account denied on admin endpoint -> falls back to root /api/fs/list
            return httpx.Response(200, json={"code": 403, "message": "permission denied"})
        if request.url.path == "/api/fs/list":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "total": 2,
                        "content": [
                            {"name": "baidu_main", "is_dir": True, "size": 0},
                            {"name": "夸克个人盘", "is_dir": True, "size": 0},
                        ],
                    },
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(
        server,
        "_create_alist_client",
        lambda base_url, username, password, token: AListClient(
            base_url=base_url,
            username=username,
            password=password,
            token=token,
            transport=transport,
        ),
    )

    test_resp = client.post("/api/settings/gateway/test", json={})
    assert test_resp.status_code == 200
    assert test_resp.json()["ok"] is True
    assert test_resp.json()["mount_dir_count"] == 2

    disc_resp = client.post("/api/settings/alist/discover", json={})
    assert disc_resp.status_code == 200
    mounts = disc_resp.json()["mounts"]
    assert len(mounts) == 2

    baidu_m = next(m for m in mounts if m["mount_path"] == "/baidu_main")
    quark_m = next(m for m in mounts if m["mount_path"] == "/夸克个人盘")
    assert baidu_m["already_configured"] is True
    assert quark_m["already_configured"] is False
    assert quark_m["platform"] == "quark"

    # Import new mount and verify hot reload + persistence to accounts.json
    imp_resp = client.post(
        "/api/settings/accounts/import",
        json={
            "accounts": [
                {
                    "tag": "quark_personal",
                    "platform": "quark",
                    "display_name": "夸克个人盘",
                    "root_path": "/夸克个人盘",
                }
            ]
        },
    )
    assert imp_resp.status_code == 200
    assert "quark_personal" in server.ACCOUNTS_CONFIG
    saved_json = json.loads(server.ACCOUNTS_FILE.read_text(encoding="utf-8"))
    assert any(item["tag"] == "quark_personal" for item in saved_json)


def test_account_crud_upsert_delete_and_purge(client: TestClient):
    # Upsert new account
    up = client.post(
        "/api/settings/accounts",
        json={
            "tag": "pan115_media",
            "platform": "115",
            "display_name": "115影音盘",
            "root_path": "pan115_media/",
            "max_depth": 8,
            "exclude_paths": ["/pan115_media/回收站/"],
            "enabled": True,
        },
    )
    assert up.status_code == 200
    assert up.json()["account"]["root_path"] == "/pan115_media"
    assert up.json()["account"]["exclude_paths"] == ["/pan115_media/回收站"]

    # Invalid tag rejected
    bad_tag = client.post(
        "/api/settings/accounts",
        json={"tag": "bad tag!", "platform": "other", "root_path": "/bad"},
    )
    assert bad_tag.status_code == 400

    # Delete while running -> 409
    server._RUNNING_ACCOUNTS.add("baidu_main")
    try:
        conflict = client.delete("/api/settings/accounts/baidu_main")
        assert conflict.status_code == 409
    finally:
        server._RUNNING_ACCOUNTS.discard("baidu_main")

    # Delete baidu_main with purge_data=true removes both config and DB rows
    del_resp = client.delete("/api/settings/accounts/baidu_main", params={"purge_data": "true"})
    assert del_resp.status_code == 200
    assert del_resp.json()["purged_rows"] > 0
    assert "baidu_main" not in server.ACCOUNTS_CONFIG

    # Tree for deleted account now returns empty
    tree = client.get("/api/tree", params={"account_tag": "baidu_main", "path": "/baidu_main"}).json()
    assert tree["items"] == []


# ---------------------------------------------------------------------------
# Analytics, File Category Search, and Periodic Scheduler Tests
# ---------------------------------------------------------------------------


def test_file_category_classification_and_search_filter(client: TestClient):
    assert classify_extension("movie.MKV") == "video"
    assert classify_extension("photo.png") == "image"
    assert classify_extension("2026工作周报.pdf") == "document"
    assert classify_extension("dataset.tar.gz") == "archive"
    assert classify_extension("script.py") == "code_app"
    assert classify_extension("README") == "other"

    resp_doc = client.get("/api/search", params={"category": "document"})
    assert resp_doc.status_code == 200
    doc_items = resp_doc.json()["items"]
    assert len(doc_items) > 0
    assert all(not it["is_dir"] and it["category"] == "document" for it in doc_items)
    assert any(it["file_name"] == "2026工作周报.pdf" for it in doc_items)
    assert all(it["file_name"] != "dataset.tar.gz" for it in doc_items)

    resp_arc = client.get("/api/search", params={"category": "archive"})
    assert resp_arc.status_code == 200
    arc_names = [it["file_name"] for it in resp_arc.json()["items"]]
    assert "dataset.tar.gz" in arc_names
    assert "2026工作周报.pdf" not in arc_names


def test_storage_analytics_and_largest_files_leaderboard(client: TestClient):
    resp = client.get("/api/analytics", params={"top_limit": 5})
    assert resp.status_code == 200
    data = resp.json()

    assert data["summary"]["total_files"] > 0
    assert data["summary"]["total_size"] > 0
    assert data["summary"]["account_count"] == 3

    # Largest files sorted strictly descending by size
    top_files = data["largest_files"]
    assert len(top_files) == 5
    sizes = [f["size"] for f in top_files]
    assert sizes == sorted(sizes, reverse=True)
    assert top_files[0]["file_name"] == "dataset.tar.gz"
    assert top_files[0]["rank"] == 1

    # Category filter restricts largest files list
    resp_doc = client.get("/api/analytics", params={"category": "document", "top_limit": 10})
    assert resp_doc.status_code == 200
    assert all(f["category"] == "document" for f in resp_doc.json()["largest_files"])


def test_scheduler_next_run_calculation_and_api_persistence(client: TestClient):
    ref = datetime(2026, 12, 30, 10, 0, 0)  # Wednesday (weekday=2)
    assert compute_next_run({"enabled": False}, now=ref) is None

    next_int = compute_next_run(
        {"enabled": True, "schedule_type": "interval", "interval_hours": 6}, now=ref
    )
    assert next_int == datetime(2026, 12, 30, 16, 0, 0)

    next_daily_tomorrow = compute_next_run(
        {"enabled": True, "schedule_type": "daily", "daily_time": "03:00"}, now=ref
    )
    assert next_daily_tomorrow == datetime(2026, 12, 31, 3, 0, 0)

    next_weekly = compute_next_run(
        {"enabled": True, "schedule_type": "weekly", "weekday": 4, "daily_time": "02:30"},
        now=ref,
    )
    assert next_weekly == datetime(2027, 1, 1, 2, 30, 0)

    # API GET / PUT round-trip
    r0 = client.get("/api/settings/scheduler")
    assert r0.status_code == 200
    assert r0.json()["enabled"] is False

    r1 = client.put(
        "/api/settings/scheduler",
        json={
            "enabled": True,
            "schedule_type": "daily",
            "daily_time": "04:15",
            "force_refresh": True,
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["enabled"] is True
    assert d1["daily_time"] == "04:15"
    assert d1["force_refresh"] is True
    assert d1["next_run_at"] != ""
    assert server.SCHEDULER_FILE.exists()


# ---------------------------------------------------------------------------
# One-Click Cloud Drive Wizard & Auth Capture Tests
# ---------------------------------------------------------------------------


def test_auth_capture_url_and_quark_cookie_parsers():
    # Strict hostname check must NOT be fooled by redirect_uri query parameter!
    ali_oauth_url = "https://openapi.aliyundrive.com/oauth/authorize?client_id=abc&redirect_uri=https%3A%2F%2Fapi.oplist.org%2Falicloud%2Fcallback"
    assert is_oplist_host(ali_oauth_url) is False
    assert is_oplist_host("https://api.oplist.org/?driver_txt=alicloud_go") is True

    good_url = "https://api.oplist.org/?driver_txt=baiduyun_go&refresh_token=122.abcdef1234567890abcdef1234567890"
    assert extract_refresh_token_from_url(good_url) == "122.abcdef1234567890abcdef1234567890"
    assert extract_refresh_token_from_url("https://api.oplist.org/?refresh_token=undefined") == ""
    assert extract_refresh_token_from_url("https://example.com/?refresh_token=122.abcdef1234567890abcdef") == ""

    assert format_quark_cookies([("foo", "bar")]) == ""
    cookie_str = format_quark_cookies([("__pus", "abc123"), ("b-user-id", "u999"), ("extra", "1")])
    assert "__pus=abc123" in cookie_str
    assert "b-user-id=u999" in cookie_str

    assert has_baidu_session_cookies([("BAIDUID", "12345")]) is False
    assert has_baidu_session_cookies([("BDUSS", "abcdef1234567890xyz")]) is True

    drv_b, add_b = build_storage_addition("baidu", "tok-baidu")
    assert drv_b == "BaiduNetdisk" and add_b["refresh_token"] == "tok-baidu" and add_b["use_online_api"] is True
    drv_a, add_a = build_storage_addition("aliyun", "tok-ali")
    assert drv_a == "AliyundriveOpen" and add_a["refresh_token"] == "tok-ali"
    drv_q, add_q = build_storage_addition("quark", "__pus=1; b-user-id=2")
    assert drv_q == "Quark" and add_q["cookie"] == "__pus=1; b-user-id=2"


def test_wizard_manual_mount_and_delete_storage_sync(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    created_storages: dict[int, dict] = {}
    deleted_ids: list[int] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"code": 200, "data": {"token": "admin-jwt"}})
        if request.url.path == "/api/admin/storage/create":
            body = json.loads(request.content.decode("utf-8"))
            sid = len(created_storages) + 10
            addition = json.loads(body["addition"])
            status = "work" if addition.get("refresh_token") != "BAD_TOKEN" else "failed init"
            created_storages[sid] = {
                "id": sid,
                "mount_path": body["mount_path"],
                "driver": body["driver"],
                "status": status,
            }
            return httpx.Response(200, json={"code": 200, "data": {"id": sid}})
        if request.url.path == "/api/admin/storage/get":
            sid = int(request.url.params["id"])
            return httpx.Response(200, json={"code": 200, "data": created_storages[sid]})
        if request.url.path == "/api/admin/storage/list":
            return httpx.Response(200, json={"code": 200, "data": {"content": list(created_storages.values())}})
        if request.url.path == "/api/admin/storage/delete":
            sid = int(request.url.params["id"])
            deleted_ids.append(sid)
            created_storages.pop(sid, None)
            return httpx.Response(200, json={"code": 200, "message": "success"})
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(
        server,
        "_create_alist_client",
        lambda base_url, username, password, token: AListClient(
            base_url=base_url,
            username=username,
            password=password,
            token=token,
            transport=transport,
        ),
    )

    # 1. Bad token fails verification and auto-cleans the broken storage in OpenList
    r_bad = client.post(
        "/api/wizard/mount-manual",
        json={"platform": "baidu", "display_name": "测试失败号", "credential": "BAD_TOKEN", "auto_scan": False},
    )
    assert r_bad.status_code == 502
    assert len(deleted_ids) == 1

    # 2. Valid token auto-creates storage, verifies status=work, saves account, and auto-generates tag
    r_ok = client.post(
        "/api/wizard/mount-manual",
        json={"platform": "baidu", "display_name": "百度副号", "credential": "122.valid_refresh_token", "auto_scan": False},
    )
    assert r_ok.status_code == 200
    d_ok = r_ok.json()
    assert d_ok["ok"] is True
    assert d_ok["account"]["tag"] == "baidu_1"
    assert d_ok["account"]["root_path"] == "/baidu_1"
    assert "baidu_1" in server.ACCOUNTS_CONFIG

    # 3. Deleting with delete_storage=true removes it from OpenList too
    r_del = client.delete("/api/settings/accounts/baidu_1", params={"purge_data": "true", "delete_storage": "true"})
    assert r_del.status_code == 200
    assert r_del.json()["storage_deleted"] is True
    assert "baidu_1" not in server.ACCOUNTS_CONFIG



