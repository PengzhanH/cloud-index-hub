"""Tests for AListClient error classification/token refresh and ScanManager diff cleanup."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from core.alist_client import AListClient
from core.db import init_db, search_files
from core.scanner import ScanManager


def _make_mock_transport(handler):
    return httpx.MockTransport(handler)


def test_scanner_full_scan_and_incremental_diff_cascade_delete(tmp_path: Path):
    db_path = tmp_path / "scan.sqlite3"
    init_db(db_path)

    # Round 1: initial cloud state (including an empty dir returning content=None and an excluded dir)
    cloud_state: dict[str, list[dict] | None] = {
        "/baidu_main": [
            {"name": "keep.txt", "is_dir": False, "size": 1024, "modified": "2026-11-01T00:00:00Z"},
            {"name": "obsolete.pdf", "is_dir": False, "size": 2048, "modified": "2026-11-01T00:00:00Z"},
            {"name": "old_folder", "is_dir": True, "size": 0, "modified": "2026-11-01T00:00:00Z"},
            {"name": "empty_folder", "is_dir": True, "size": 0, "modified": "2026-11-01T00:00:00Z"},
            {"name": "回收站", "is_dir": True, "size": 0, "modified": "2026-11-01T00:00:00Z"},
        ],
        "/baidu_main/old_folder": [
            {"name": "deep_ghost.bin", "is_dir": False, "size": 4096, "modified": "2026-11-01T00:00:00Z"},
        ],
        "/baidu_main/empty_folder": None,
        "/baidu_main/回收站": [
            {"name": "should_not_index.txt", "is_dir": False, "size": 100, "modified": "2026-11-01T00:00:00Z"},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fs/list":
            body = json.loads(request.content.decode("utf-8"))
            path = body["path"]
            content = cloud_state.get(path)
            total = len(content) if isinstance(content, list) else 0
            return httpx.Response(200, json={"code": 200, "message": "success", "data": {"content": content, "total": total}})
        return httpx.Response(404, json={"code": 404, "message": "not found"})

    account_cfg = {
        "tag": "baidu_main",
        "platform": "baidu",
        "root_path": "/baidu_main",
        "max_depth": 5,
        "exclude_paths": ["/baidu_main/回收站"],
    }

    async def _run():
        manager = ScanManager()
        async with AListClient("http://alist.local", token="static-tok", transport=_make_mock_transport(handler)) as client:
            res1 = await manager.scan_account(
                db_path=db_path,
                account_cfg=account_cfg,
                alist_client=client,
                min_delay=0,
                max_delay=0,
            )
            assert res1["status"] == "idle"

            # Verify initial state: deep_ghost indexed, excluded dir's child NOT indexed
            s1 = search_files(db_path, "http://alist.local", q="deep_ghost")
            assert len(s1["items"]) == 1
            s_ex = search_files(db_path, "http://alist.local", q="should_not_index")
            assert len(s_ex["items"]) == 0

            # Round 2: obsolete.pdf and old_folder deleted on cloud; brand_new.md added
            cloud_state["/baidu_main"] = [
                {"name": "keep.txt", "is_dir": False, "size": 1024, "modified": "2026-11-05T00:00:00Z"},
                {"name": "brand_new.md", "is_dir": False, "size": 512, "modified": "2026-11-05T00:00:00Z"},
                {"name": "empty_folder", "is_dir": True, "size": 0, "modified": "2026-11-01T00:00:00Z"},
            ]
            res2 = await manager.scan_account(
                db_path=db_path,
                account_cfg=account_cfg,
                alist_client=client,
                mode="rescan",
                force_refresh=True,
                min_delay=0,
                max_delay=0,
            )
            assert res2["status"] == "idle"

    asyncio.run(_run())

    # Deleted file & deleted folder's nested child must be gone from both files_index and files_fts
    assert search_files(db_path, "http://alist.local", q="obsolete")["items"] == []
    assert search_files(db_path, "http://alist.local", q="deep_ghost")["items"] == []
    assert len(search_files(db_path, "http://alist.local", q="brand_new")["items"]) == 1


def test_alist_soft_rate_limit_and_token_auto_refresh(tmp_path: Path):
    db_path = tmp_path / "ratelimit.sqlite3"
    init_db(db_path)

    login_calls = 0
    list_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_calls, list_calls
        if request.url.path == "/api/auth/login":
            login_calls += 1
            return httpx.Response(200, json={"code": 200, "message": "success", "data": {"token": f"jwt-{login_calls}"}})
        if request.url.path == "/api/fs/list":
            list_calls += 1
            if list_calls == 1:
                # First call returns expired token soft error -> client must re-login and retry
                return httpx.Response(200, json={"code": 401, "message": "token is expired"})
            # Second call returns HTTP 200 soft rate-limit error
            return httpx.Response(200, json={"code": 500, "message": "upstream 429 too many requests"})
        return httpx.Response(404)

    account_cfg = {
        "tag": "baidu_main",
        "platform": "baidu",
        "root_path": "/baidu_main",
        "max_depth": 5,
        "exclude_paths": [],
    }

    async def _run():
        manager = ScanManager()
        async with AListClient(
            "http://alist.local",
            username="readonly",
            password="pwd",
            token="stale-token",
            transport=_make_mock_transport(handler),
        ) as client:
            return await manager.scan_account(
                db_path=db_path,
                account_cfg=account_cfg,
                alist_client=client,
                min_delay=0,
                max_delay=0,
                cooldown_seconds=120,
            )

    res = asyncio.run(_run())
    assert login_calls == 1
    assert list_calls == 2
    assert res["status"] == "error"

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT cooldown_until, health_status, last_error FROM account_state WHERE account_tag='baidu_main'"
        ).fetchone()
        assert row is not None
        assert row[0] > 0
        assert row[1] == "cooldown"
        assert "429" in row[2]
    finally:
        conn.close()


def test_alist_oauth_error_circuit_breaks_account(tmp_path: Path):
    db_path = tmp_path / "auth_err.sqlite3"
    init_db(db_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"code": 500, "message": "failed get storage: invalid_grant refresh_token expired"},
        )

    account_cfg = {
        "tag": "aliyun_work",
        "platform": "aliyun",
        "root_path": "/aliyun_work",
    }

    async def _run():
        manager = ScanManager()
        async with AListClient("http://alist.local", token="tok", transport=_make_mock_transport(handler)) as client:
            return await manager.scan_account(
                db_path=db_path,
                account_cfg=account_cfg,
                alist_client=client,
                min_delay=0,
                max_delay=0,
            )

    res = asyncio.run(_run())
    assert res["status"] == "error"

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT health_status, last_error FROM account_state WHERE account_tag='aliyun_work'"
        ).fetchone()
        assert row[0] == "auth_error"
        assert "refresh_token" in row[1]
    finally:
        conn.close()


def test_same_platform_multi_account_isolation_tokens_errors_and_duplicates(tmp_path: Path):
    """Verify multiple accounts on the same platform (e.g. 2 Baidu accounts) never conflict:
    1. Distinct OpenList storages & refresh_tokens (no token overwrite);
    2. Serial staggering within the same platform in scan_all_accounts (no concurrent IP burst);
    3. Auth/rate-limit error on account A does NOT affect account B;
    4. Incremental Diff delete on account A never touches identically named files in account B;
    5. Same-platform cross-account duplicates are accurately detected.
    """
    from core.alist_client import build_storage_addition
    from core.db import get_duplicates, get_tree

    db_path = tmp_path / "multi_baidu.sqlite3"
    init_db(db_path)

    storages: dict[int, dict] = {}
    active_baidu_requests = 0
    max_concurrent_baidu = 0
    fail_baidu_1 = False

    cloud_files: dict[str, list[dict]] = {
        "/baidu_1": [
            {"name": "shared_movie.mp4", "is_dir": False, "size": 20 * 1024 * 1024, "modified": "2026-11-01T00:00:00Z"},
            {"name": "only_in_1.pdf", "is_dir": False, "size": 2 * 1024 * 1024, "modified": "2026-11-01T00:00:00Z"},
        ],
        "/baidu_2": [
            {"name": "shared_movie.mp4", "is_dir": False, "size": 20 * 1024 * 1024, "modified": "2026-12-01T00:00:00Z"},
            {"name": "only_in_1.pdf", "is_dir": False, "size": 3 * 1024 * 1024, "modified": "2026-12-01T00:00:00Z"},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active_baidu_requests, max_concurrent_baidu
        if request.url.path == "/api/admin/storage/create":
            body = json.loads(request.content.decode("utf-8"))
            sid = len(storages) + 1
            storages[sid] = {
                "id": sid,
                "mount_path": body["mount_path"],
                "driver": body["driver"],
                "addition": json.loads(body["addition"]),
                "status": "work",
            }
            return httpx.Response(200, json={"code": 200, "data": {"id": sid}})

        if request.url.path == "/api/admin/storage/get":
            sid = int(request.url.params["id"])
            return httpx.Response(200, json={"code": 200, "data": storages[sid]})

        if request.url.path == "/api/fs/list":
            body = json.loads(request.content.decode("utf-8"))
            path = body["path"]
            active_baidu_requests += 1
            max_concurrent_baidu = max(max_concurrent_baidu, active_baidu_requests)
            try:
                if fail_baidu_1 and path.startswith("/baidu_1"):
                    return httpx.Response(
                        200,
                        json={"code": 500, "message": "upstream 429 too many requests"},
                    )
                entries = cloud_files.get(path, [])
                return httpx.Response(
                    200,
                    json={"code": 200, "data": {"content": entries, "total": len(entries)}},
                )
            finally:
                active_baidu_requests -= 1

        return httpx.Response(404)

    accounts_cfg = {
        "baidu_1": {"tag": "baidu_1", "platform": "baidu", "root_path": "/baidu_1", "enabled": True},
        "baidu_2": {"tag": "baidu_2", "platform": "baidu", "root_path": "/baidu_2", "enabled": True},
    }

    async def _run():
        nonlocal fail_baidu_1
        manager = ScanManager()
        async with AListClient("http://alist.local", token="admin-jwt", transport=_make_mock_transport(handler)) as client:
            # 1. Create two separate Baidu storages with different refresh_tokens
            drv1, add1 = build_storage_addition("baidu", "122.refresh_token_account_A")
            drv2, add2 = build_storage_addition("baidu", "122.refresh_token_account_B")
            s1 = await client.create_storage("/baidu_1", drv1, add1, remark="百度网盘 1")
            s2 = await client.create_storage("/baidu_2", drv2, add2, remark="百度网盘 2")
            assert s1["id"] != s2["id"]
            assert storages[s1["id"]]["addition"]["refresh_token"] == "122.refresh_token_account_A"
            assert storages[s2["id"]]["addition"]["refresh_token"] == "122.refresh_token_account_B"

            # 2. Scan both same-platform accounts -> must run serially (no concurrent burst)
            res = await manager.scan_all_accounts(
                db_path=db_path,
                accounts_config=accounts_cfg,
                alist_client=client,
                min_delay=0,
                max_delay=0,
            )
            assert len(res) == 2
            assert all(r["status"] == "idle" for r in res)
            assert max_concurrent_baidu == 1

            # 3. Delete only_in_1.pdf from baidu_1 -> must NOT touch baidu_2's same-named file
            cloud_files["/baidu_1"] = [cloud_files["/baidu_1"][0]]
            await manager.scan_account(
                db_path=db_path,
                account_cfg=accounts_cfg["baidu_1"],
                alist_client=client,
                mode="rescan",
                min_delay=0,
                max_delay=0,
            )

            # 4. Trigger 429 cooldown on baidu_1 -> baidu_2 must remain healthy & scannable
            fail_baidu_1 = True
            res_err = await manager.scan_all_accounts(
                db_path=db_path,
                accounts_config=accounts_cfg,
                alist_client=client,
                mode="rescan",
                min_delay=0,
                max_delay=0,
            )
            by_tag = {r["account_tag"]: r for r in res_err}
            assert by_tag["baidu_1"]["status"] == "error"
            assert by_tag["baidu_2"]["status"] == "idle"

    asyncio.run(_run())

    # Verify DB isolation after delete
    t1_names = [it["file_name"] for it in get_tree(db_path, "baidu_1", "/baidu_1", "http://alist.local")["items"]]
    t2_names = [it["file_name"] for it in get_tree(db_path, "baidu_2", "/baidu_2", "http://alist.local")["items"]]
    assert "only_in_1.pdf" not in t1_names
    assert "only_in_1.pdf" in t2_names

    # Verify state isolation (baidu_1 in cooldown, baidu_2 still ok)
    conn = sqlite3.connect(db_path)
    try:
        states = dict(conn.execute("SELECT account_tag, health_status FROM account_state").fetchall())
        assert states["baidu_1"] == "cooldown"
        assert states["baidu_2"] == "ok"
    finally:
        conn.close()

    # Verify same-platform cross-account duplicate detection
    dups = get_duplicates(db_path, "http://alist.local", min_size=1024 * 1024, scope="cross_account")
    dup_names = [g["file_name"] for g in dups["groups"]]
    assert dup_names == ["shared_movie.mp4"]
    assert dups["groups"][0]["account_count"] == 2

