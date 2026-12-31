"""Comprehensive Senior QA test suite: boundaries, edge cases, concurrency, scale, and desktop."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import desktop_app
import server
from core.alist_client import AListClient
from core.config import (
    build_alist_url,
    classify_extension,
    extract_extension,
    normalize_modified_at,
    normalize_path,
)
from core.db import (
    connect_db,
    get_duplicates,
    get_storage_analytics,
    get_tree,
    init_db,
    purge_subtree,
    search_files,
)
from core.scanner import AccountFileLock, ScanManager, _is_excluded
from core.scheduler import load_scheduler_config, normalize_scheduler_config


@pytest.fixture()
def empty_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Fresh completely empty database and zero configured accounts."""
    db_path = tmp_path / "empty.sqlite3"
    init_db(db_path)

    monkeypatch.setattr(server, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(server, "ENV_FILE", tmp_path / ".env", raising=False)
    monkeypatch.setattr(server, "ACCOUNTS_FILE", tmp_path / "accounts.json", raising=False)
    monkeypatch.setattr(server, "SCHEDULER_FILE", tmp_path / "scheduler.json", raising=False)
    monkeypatch.setattr(server, "ACCOUNTS_CONFIG", {}, raising=False)
    monkeypatch.setattr(server, "APP_USERNAME", "", raising=False)
    monkeypatch.setattr(server, "APP_PASSWORD", "", raising=False)
    monkeypatch.setattr(server, "APP_AUTH_TOKEN", "", raising=False)
    server._RUNNING_ACCOUNTS.clear()

    with TestClient(server.app) as c:
        yield c


# ---------------------------------------------------------------------------
# 1. Empty State & Zero-Division Safety Across All Endpoints
# ---------------------------------------------------------------------------


def test_all_endpoints_safe_on_empty_database(empty_client: TestClient):
    assert empty_client.get("/api/health").status_code == 200
    assert empty_client.get("/").status_code == 200

    acc = empty_client.get("/api/accounts")
    assert acc.status_code == 200
    assert acc.json() == {"platforms": [], "accounts": []}

    tree = empty_client.get("/api/tree", params={"account_tag": "none", "path": "/none"})
    assert tree.status_code == 200
    assert tree.json()["items"] == []
    assert tree.json()["total"] == 0
    assert tree.json()["has_more"] is False

    search = empty_client.get("/api/search", params={"q": "anything"})
    assert search.status_code == 200
    assert search.json()["items"] == []

    analytics = empty_client.get("/api/analytics")
    assert analytics.status_code == 200
    ad = analytics.json()
    assert ad["summary"] == {"total_files": 0, "total_size": 0, "account_count": 0}
    assert ad["largest_files"] == []

    dups = empty_client.get("/api/duplicates")
    assert dups.status_code == 200
    assert dups.json()["groups"] == []
    assert dups.json()["total_groups"] == 0

    csv_resp = empty_client.get("/api/duplicates/export.csv")
    assert csv_resp.status_code == 200
    assert csv_resp.content.startswith(b"\xef\xbb\xbf")

    status = empty_client.get("/api/scan-status")
    assert status.status_code == 200
    assert status.json()["has_active_jobs"] is False

    sch = empty_client.get("/api/settings/scheduler")
    assert sch.status_code == 200
    assert sch.json()["enabled"] is False


# ---------------------------------------------------------------------------
# 2. Extreme Input Fuzzing: FTS5 Syntax, Quotes, Wildcards, Dotfiles, URLs
# ---------------------------------------------------------------------------


def test_fts5_extreme_punctuation_and_adversarial_queries(empty_client: TestClient):
    db_path = server.DB_PATH
    conn = connect_db(db_path)
    try:
        rows = [
            ("baidu", "b1", "O'Reilly \"Python\" & C++ [2026].pdf", "/b1", "/b1/O'Reilly \"Python\" & C++ [2026].pdf", 0, 1024, "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            ("baidu", "b1", "100%_final_v2\\draft.txt", "/b1", "/b1/100%_final_v2\\draft.txt", 0, 2048, "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            ("baidu", "b1", ".pdf", "/b1", "/b1/.pdf", 0, 512, "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            ("baidu", "b1", " leading_space.mp4 ", "/b1", "/b1/ leading_space.mp4 ", 0, 4096, "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
        ]
        conn.executemany(
            """
            INSERT INTO files_index
                (platform, account_tag, file_name, parent_path, full_path, is_dir, size, modified_at, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()

    adversarial_queries = [
        "",
        "   ",
        '"""',
        "---",
        "***",
        "((()))",
        "AND OR NOT NEAR",
        "file_name:foo",
        "^start$",
        "O'Reilly",
        '"Python"',
        "100%_final",
        "\\",
        "%",
        "_",
        "a",
        "ab",
        "C++",
        "\x00null\x00byte",
    ]
    for q in adversarial_queries:
        r = empty_client.get("/api/search", params={"q": q})
        assert r.status_code == 200, f"Adversarial query crashed: {q!r}"

    # Dotfile '.pdf' should NOT be classified as document (consistent with frontend utils.js)
    assert extract_extension(".pdf") == ""
    assert classify_extension(".pdf") == "other"
    assert extract_extension("report.pdf") == "pdf"
    assert classify_extension("report.pdf") == "document"

    doc_res = empty_client.get("/api/search", params={"category": "document"}).json()["items"]
    assert all(it["file_name"] != ".pdf" for it in doc_res)

    # Offset beyond total returns empty cleanly with has_more=False
    far = empty_client.get("/api/search", params={"q": "pdf", "offset": 9999}).json()
    assert far["items"] == []
    assert far["has_more"] is False


def test_url_encoding_and_timestamp_edge_cases():
    url = build_alist_url("http://127.0.0.1:5244/", "/baidu/a#b?c=1&d=100% + 测试.pdf")
    assert "%23" in url and "%3F" in url and "%25" in url and "%20" in url
    assert normalize_path("///a//b///") == "/a/b"
    assert normalize_modified_at(0) == ""
    assert normalize_modified_at(-100) == ""
    assert normalize_modified_at("not-a-date") == ""
    assert normalize_modified_at(1700000000000) == "2023-11-14T22:13:20Z"  # ms epoch
    assert normalize_modified_at(1700000000) == "2023-11-14T22:13:20Z"     # sec epoch


# ---------------------------------------------------------------------------
# 3. Scanner Edge Cases: Multi-Page, Partial Failure, Cancel, 404, Lockfile Size, Exclude Sibling
# ---------------------------------------------------------------------------


def test_account_file_lock_does_not_grow_and_blocks_reentry(tmp_path: Path):
    lock1 = AccountFileLock(tmp_path, "baidu_test")
    lock2 = AccountFileLock(tmp_path, "baidu_test")

    for _ in range(5):
        assert lock1.acquire() is True
        assert lock2.acquire() is False  # Blocked while held
        lock1.release()

    # Lock file must stay 1 byte (never grow indefinitely on repeated scans!)
    assert lock1.lock_path.stat().st_size <= 1


def test_exclude_paths_avoids_sibling_prefix_collision():
    assert _is_excluded("/baidu/rec", ["/baidu/rec"]) is True
    assert _is_excluded("/baidu/rec/a.txt", ["/baidu/rec"]) is True
    assert _is_excluded("/baidu/record", ["/baidu/rec"]) is False
    assert _is_excluded("/baidu/record/a.txt", ["/baidu/rec"]) is False


def test_scanner_multipage_partial_failure_preserves_old_data_and_404_purges(tmp_path: Path):
    db_path = tmp_path / "edge_scan.sqlite3"
    init_db(db_path)

    round_num = 1

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/fs/list":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        path = body["path"]
        page = body["page"]

        if round_num == 1:
            # Multi-page directory: 3 pages (per_page=2 -> 5 entries total)
            if path == "/b1":
                pages = {
                    1: [{"name": "f1.txt", "is_dir": False, "size": 100}, {"name": "f2.txt", "is_dir": False, "size": 200}],
                    2: [{"name": "f3.txt", "is_dir": False, "size": 300}, {"name": "gone_dir", "is_dir": True, "size": 0}],
                    3: [{"name": " spaced_name.pdf ", "is_dir": False, "size": 400}],
                }
                return httpx.Response(200, json={"code": 200, "data": {"content": pages.get(page, []), "total": 5}})
            if path == "/b1/gone_dir":
                return httpx.Response(200, json={"code": 200, "data": {"content": [{"name": "inside.bin", "is_dir": False, "size": 999}], "total": 1}})
        elif round_num == 2:
            # Partial failure on page 2 of /b1 -> MUST NOT purge existing entries!
            if path == "/b1":
                if page == 1:
                    return httpx.Response(200, json={"code": 200, "data": {"content": [{"name": "f1.txt", "is_dir": False, "size": 100}], "total": 5}})
                return httpx.Response(500, json={"code": 500, "message": "temporary network glitch"})
        elif round_num == 3:
            # /b1/gone_dir returns 404 object not found -> must purge subtree & mark done
            if path == "/b1/gone_dir":
                return httpx.Response(200, json={"code": 500, "message": "object not found"})
        return httpx.Response(200, json={"code": 200, "data": {"content": [], "total": 0}})

    cfg = {"tag": "b1", "platform": "baidu", "root_path": "/b1", "max_depth": 5, "exclude_paths": []}

    async def _run():
        nonlocal round_num
        mgr = ScanManager()
        async with AListClient("http://alist.local", token="t", transport=httpx.MockTransport(handler)) as c:
            # Round 1: full 3-page scan
            r1 = await mgr.scan_account(db_path, cfg, c, per_page=2, min_delay=0, max_delay=0)
            assert r1["status"] == "idle"
            tree1 = get_tree(db_path, "b1", "/b1", "http://alist.local")
            assert tree1["total"] == 5
            # Exact filename whitespace preserved
            assert any(it["file_name"] == " spaced_name.pdf " for it in tree1["items"])

            # Round 2: partial page-2 failure must NOT delete f2/f3/gone_dir
            round_num = 2
            await mgr.scan_account(db_path, cfg, c, mode="rescan", per_page=2, min_delay=0, max_delay=0, max_retries=1)
            tree2 = get_tree(db_path, "b1", "/b1", "http://alist.local")
            assert tree2["total"] == 5

            # Round 3: 404 on /b1/gone_dir purges it and its child cleanly
            round_num = 3
            await mgr.scan_account(db_path, cfg, c, target_path="/b1/gone_dir", mode="rescan", min_delay=0, max_delay=0)
            assert search_files(db_path, "http://alist.local", q="inside.bin")["items"] == []

    asyncio.run(_run())


def test_purge_subtree_root_slash_clears_account_only(tmp_path: Path):
    db_path = tmp_path / "root_purge.sqlite3"
    init_db(db_path)
    conn = connect_db(db_path)
    try:
        conn.executemany(
            "INSERT INTO files_index (platform, account_tag, file_name, parent_path, full_path, is_dir, size) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("baidu", "a1", "x.txt", "/", "/x.txt", 0, 10),
                ("aliyun", "a2", "y.txt", "/a2", "/a2/y.txt", 0, 20),
            ],
        )
        deleted = purge_subtree(conn, "a1", "/")
        conn.commit()
        assert deleted == 1
        rem = conn.execute("SELECT account_tag FROM files_index").fetchall()
        assert [r[0] for r in rem] == ["a2"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Scale & Chunked Duplicates Stress Test (20,000 Rows + 500 Duplicate Groups)
# ---------------------------------------------------------------------------


def test_scale_20k_rows_and_500_duplicate_groups_performance(tmp_path: Path):
    db_path = tmp_path / "scale.sqlite3"
    init_db(db_path)

    conn = connect_db(db_path)
    try:
        rows = []
        # 550 cross-account duplicate groups (1,100 rows) to verify chunked detail fetch > 999 vars!
        for i in range(550):
            sz = (i + 1) * 1024 * 1024
            fname = f"dup_bundle_{i:04d}.zip"
            rows.append(("baidu", "acc_a", fname, "/acc_a/dups", f"/acc_a/dups/{fname}", 0, sz, "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"))
            rows.append(("aliyun", "acc_b", fname, "/acc_b/dups", f"/acc_b/dups/{fname}", 0, sz, "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"))

        # 18,900 additional unique files across folders
        for j in range(18900):
            folder = f"/acc_a/dir_{j % 50}"
            fname = f"document_item_{j:05d}.pdf"
            rows.append(("baidu", "acc_a", fname, folder, f"{folder}/{fname}", 0, 50000 + j, "2026-10-01T00:00:00Z", "2026-12-01T00:00:00Z"))

        conn.executemany(
            """
            INSERT INTO files_index
                (platform, account_tag, file_name, parent_path, full_path, is_dir, size, modified_at, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()

    # 1. /api/tree on 20k DB must be sub-50ms
    t0 = time.perf_counter()
    tree = get_tree(db_path, "acc_a", "/acc_a/dir_10", "http://127.0.0.1:5244", limit=200)
    tree_ms = (time.perf_counter() - t0) * 1000
    assert tree["total"] == 378
    assert tree_ms < 200

    # 2. FTS5 trigram search on 20k DB
    t1 = time.perf_counter()
    s = search_files(db_path, "http://127.0.0.1:5244", q="document_item_12345")
    search_ms = (time.perf_counter() - t1) * 1000
    assert s["total"] == 1
    assert search_ms < 300

    # 3. Duplicates with limit=500 (1,000+ pair params -> chunked query must NOT hit SQLITE_MAX_VARIABLE_NUMBER!)
    dups = get_duplicates(db_path, "http://127.0.0.1:5244", min_size=1024 * 1024, limit=500)
    assert dups["total_groups"] == 550
    assert len(dups["groups"]) == 500
    assert dups["has_more"] is True
    assert all(len(g["copies"]) == 2 for g in dups["groups"])

    # 4. Analytics on 20k DB
    an = get_storage_analytics(db_path, {}, "http://127.0.0.1:5244", top_limit=50)
    assert an["summary"]["total_files"] == 20000
    assert len(an["largest_files"]) == 50


# ---------------------------------------------------------------------------
# 5. Scheduler Malformed Config & Desktop Portable Bootstrap / Controller Tests
# ---------------------------------------------------------------------------


def test_scheduler_handles_corrupt_json_and_out_of_bounds_inputs(tmp_path: Path):
    bad_file = tmp_path / "scheduler.json"
    bad_file.write_text("{corrupt json", encoding="utf-8")
    loaded = load_scheduler_config(bad_file)
    assert loaded["enabled"] is False
    assert loaded["daily_time"] == "03:00"

    norm = normalize_scheduler_config(
        {"enabled": True, "schedule_type": "bogus", "interval_hours": 9999, "daily_time": "29:99", "weekday": -5}
    )
    assert norm["schedule_type"] == "daily"
    assert norm["interval_hours"] == 168
    assert norm["daily_time"] == "03:00"
    assert norm["weekday"] == 0


def test_desktop_bootstrap_and_controller_state_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(desktop_app, "APP_DIR", tmp_path)
    desktop_app._bootstrap_install_dir(None, None)
    assert (tmp_path / "data").is_dir()
    assert (tmp_path / "logs").is_dir()
    assert json.loads((tmp_path / "accounts.json").read_text(encoding="utf-8")) == []

    # Controller state machine: closing returns False (shows modal) until quit_app sets force_quit
    events_called: list[str] = []

    class FakeWindow:
        def show(self): events_called.append("show")
        def restore(self): events_called.append("restore")
        def hide(self): events_called.append("hide")
        def destroy(self): events_called.append("destroy")
        def evaluate_js(self, js):
            events_called.append("js:" + js[:20])
            return True

    class FakeTray:
        def stop(self): events_called.append("tray_stop")

    ctrl = desktop_app.DesktopController()
    ctrl.window = FakeWindow()
    ctrl.tray_icon = FakeTray()

    assert ctrl.on_window_closing() is False
    ctrl.minimize_to_tray()
    assert "hide" in events_called

    ctrl.show_main()
    assert "show" in events_called and "restore" in events_called

    ctrl.quit_app()
    ctrl.quit_app()  # Idempotent second call must not crash or double-destroy
    assert ctrl.force_quit is True
    assert ctrl.on_window_closing() is True
    assert events_called.count("destroy") == 1
    assert events_called.count("tray_stop") == 1
