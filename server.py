"""FastAPI application for Cloud Index Hub (single-worker SQLite + AList)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
import sys
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core import config
from core.alist_client import AListClient, AListError, build_storage_addition
from core.db import (
    get_accounts_overview,
    get_duplicates,
    get_scan_status,
    get_storage_analytics,
    get_tree,
    init_db,
    iter_duplicates_csv,
    purge_account_data,
    recover_stale_tasks,
    search_files,
)
from core.scanner import ScanManager
from core.scheduler import AutoRescanScheduler
from core.updater import UpdateManager
from core.version import APP_VERSION

logger = logging.getLogger(__name__)

TAG_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

# Module-level settings exposed for hot-reload and clean test monkeypatching
BASE_DIR: Path = config.APP_DIR
RESOURCE_DIR: Path = config.RESOURCE_DIR
DB_PATH: Path = config.DB_PATH
ENV_FILE: Path = config.ENV_FILE
ACCOUNTS_FILE: Path = config.ACCOUNTS_FILE
SCHEDULER_FILE: Path = config.SCHEDULER_FILE
UPDATES_DIR: Path = config.UPDATES_DIR

ALIST_BASE_URL: str = config.ALIST_BASE_URL
ALIST_USERNAME: str = config.ALIST_USERNAME
ALIST_PASSWORD: str = config.ALIST_PASSWORD
ALIST_TOKEN: str = config.ALIST_TOKEN

ACCOUNTS_CONFIG: dict[str, dict[str, Any]] = config.load_accounts_config(ACCOUNTS_FILE)

APP_USERNAME: str = config.APP_USERNAME
APP_PASSWORD: str = config.APP_PASSWORD
APP_AUTH_TOKEN: str = config.APP_AUTH_TOKEN

_scan_manager = ScanManager()
_RUNNING_ACCOUNTS: set[str] = _scan_manager.running_accounts
_AUTH_SESSIONS: dict[str, dict[str, Any]] = {}
_AUTH_PROCS: dict[str, asyncio.subprocess.Process] = {}


class GatewaySettingsPayload(BaseModel):
    alist_base_url: str = ""
    alist_username: str = ""
    alist_password: str | None = None
    alist_token: str | None = None
    clear_password: bool = False
    clear_token: bool = False


class AccountUpsertPayload(BaseModel):
    tag: str
    platform: str = "other"
    display_name: str = ""
    root_path: str
    enabled: bool = True
    max_depth: int = Field(default=12, ge=1, le=64)
    exclude_paths: list[str] = Field(default_factory=list)


class AccountImportPayload(BaseModel):
    accounts: list[AccountUpsertPayload]


class SchedulerSettingsPayload(BaseModel):
    enabled: bool = False
    schedule_type: str = "daily"
    interval_hours: int = Field(default=24, ge=1, le=168)
    daily_time: str = "03:00"
    weekday: int = Field(default=0, ge=0, le=6)
    force_refresh: bool = False
    account_tags: list[str] = Field(default_factory=list)


class UpdaterConfigPayload(BaseModel):
    manifest_url: str = ""
    mirror_prefix: str = ""
    auto_check: bool = True


class WizardStartAuthPayload(BaseModel):
    platform: str
    display_name: str = ""
    tag: str = ""
    auto_scan: bool = True


class WizardManualMountPayload(BaseModel):
    platform: str
    display_name: str = ""
    tag: str = ""
    credential: str
    auto_scan: bool = True


def _validate_base_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail="AList 地址格式无效，需以 http:// 或 https:// 开头",
        )
    return cleaned


def _resolve_gateway_credentials(
    payload: GatewaySettingsPayload | None = None,
) -> tuple[str, str, str, str]:
    base_url = ALIST_BASE_URL
    username = ALIST_USERNAME
    password = ALIST_PASSWORD
    token = ALIST_TOKEN

    if payload is not None:
        if payload.alist_base_url.strip():
            base_url = _validate_base_url(payload.alist_base_url)
        if payload.alist_username is not None and payload.alist_username.strip() != "":
            username = payload.alist_username.strip()
        elif payload.alist_base_url.strip() and payload.alist_username == "":
            username = ""

        if payload.clear_password:
            password = ""
        elif payload.alist_password:
            password = payload.alist_password

        if payload.clear_token:
            token = ""
        elif payload.alist_token:
            token = payload.alist_token.strip()

    return base_url, username, password, token


def _create_alist_client(
    base_url: str, username: str, password: str, token: str
) -> AListClient:
    return AListClient(
        base_url=base_url,
        username=username,
        password=password,
        token=token,
    )


def _verify_optional_auth(request: Request) -> None:
    """Enforce optional Basic Auth or Bearer token when configured via env vars."""
    basic_enabled = bool(APP_USERNAME and APP_PASSWORD)
    token_enabled = bool(APP_AUTH_TOKEN)
    if not basic_enabled and not token_enabled:
        return

    auth_header = request.headers.get("Authorization", "")
    if token_enabled and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if secrets.compare_digest(token, APP_AUTH_TOKEN):
            return

    if basic_enabled and auth_header.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            user, _, pwd = decoded.partition(":")
            if secrets.compare_digest(user, APP_USERNAME) and secrets.compare_digest(
                pwd, APP_PASSWORD
            ):
                return
        except Exception:
            pass

    raise HTTPException(
        status_code=401,
        detail="Authentication required",
        headers={"WWW-Authenticate": 'Basic realm="Cloud Index Hub"'},
    )


async def run_account_rescan(
    account_tag: str,
    path: str = "",
    force_refresh: bool = True,
) -> None:
    """Background coroutine that executes an incremental/subtree rescan via AList."""
    account_cfg = ACCOUNTS_CONFIG.get(account_tag)
    if not account_cfg:
        return

    async with _create_alist_client(
        base_url=ALIST_BASE_URL,
        username=ALIST_USERNAME,
        password=ALIST_PASSWORD,
        token=ALIST_TOKEN,
    ) as client:
        await _scan_manager.scan_account(
            db_path=DB_PATH,
            account_cfg=account_cfg,
            alist_client=client,
            target_path=path,
            force_refresh=force_refresh,
            mode="rescan",
        )


async def _rescan_task_wrapper(
    account_tag: str, path: str, force_refresh: bool
) -> None:
    try:
        await run_account_rescan(account_tag, path=path, force_refresh=force_refresh)
    except Exception:
        logger.exception("Unexpected error in background rescan for %s", account_tag)
    finally:
        _RUNNING_ACCOUNTS.discard(account_tag)


async def _execute_scheduled_batch(
    account_tags: list[str], force_refresh: bool
) -> str:
    if account_tags:
        targets = {
            tag: cfg
            for tag, cfg in ACCOUNTS_CONFIG.items()
            if tag in account_tags and cfg.get("enabled", True)
        }
    else:
        targets = {
            tag: cfg
            for tag, cfg in ACCOUNTS_CONFIG.items()
            if cfg.get("enabled", True)
        }

    # Skip accounts currently scanning
    runnable = {
        tag: cfg
        for tag, cfg in targets.items()
        if tag not in _RUNNING_ACCOUNTS
    }
    if not runnable:
        return "No idle enabled accounts to scan"

    async with _create_alist_client(
        base_url=ALIST_BASE_URL,
        username=ALIST_USERNAME,
        password=ALIST_PASSWORD,
        token=ALIST_TOKEN,
    ) as client:
        results = await _scan_manager.scan_all_accounts(
            db_path=DB_PATH,
            accounts_config=runnable,
            alist_client=client,
            force_refresh=force_refresh,
            mode="rescan",
        )

    total_dirs = sum(int(r.get("scanned_dirs", 0) or 0) for r in results)
    ok_cnt = sum(1 for r in results if r.get("status") == "idle")
    return f"Scanned {len(results)} accounts ({ok_cnt} ok, {total_dirs} dirs)"


_scheduler = AutoRescanScheduler(
    get_config_path=lambda: SCHEDULER_FILE,
    execute_batch=_execute_scheduled_batch,
)

_updater = UpdateManager(
    get_updates_dir=lambda: UPDATES_DIR,
    current_version=APP_VERSION,
    manifest_url=config.UPDATE_MANIFEST_URL,
    mirror_prefix=config.UPDATE_MIRROR_PREFIX,
    auto_check=config.UPDATE_AUTO_CHECK,
)
_APPLY_UPDATE_HANDLER: Callable[[Path], None] | None = None


def register_apply_update_handler(handler: Callable[[Path], None] | None) -> None:
    """Register native desktop callback that launches silent setup and exits gracefully."""
    global _APPLY_UPDATE_HANDLER
    _APPLY_UPDATE_HANDLER = handler
    _updater.can_auto_install = handler is not None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db(DB_PATH)
    recovered = recover_stale_tasks(DB_PATH)
    if recovered["recovered_queue"] or recovered["recovered_jobs"]:
        logger.info(
            "Startup recovery reset %d queue items and %d scan jobs",
            recovered["recovered_queue"],
            recovered["recovered_jobs"],
        )
    _updater.cleanup_old_installers()
    _scheduler.start()
    try:
        yield
    finally:
        await _updater.cancel_download()
        await _scheduler.stop()


app = FastAPI(
    title="Cloud Index Hub",
    version=APP_VERSION,
    lifespan=lifespan,
)

_static_dir = RESOURCE_DIR / "static"
if _static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(_verify_optional_auth)])
def index_page() -> HTMLResponse:
    html_path = RESOURCE_DIR / "templates" / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>Cloud Index Hub</h1><p>Frontend template not found.</p>")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.get("/api/health")
def api_health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/accounts", dependencies=[Depends(_verify_optional_auth)])
def api_accounts() -> dict[str, Any]:
    return get_accounts_overview(DB_PATH, ACCOUNTS_CONFIG)


@app.get("/api/tree", dependencies=[Depends(_verify_optional_auth)])
def api_tree(
    account_tag: str = Query(..., min_length=1),
    path: str = Query(""),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    if not path.strip():
        cfg = ACCOUNTS_CONFIG.get(account_tag)
        effective_path = cfg["root_path"] if cfg else f"/{account_tag}"
    else:
        effective_path = path
    return get_tree(
        db_path=DB_PATH,
        account_tag=account_tag,
        path=effective_path,
        alist_base_url=ALIST_BASE_URL,
        limit=limit,
        offset=offset,
    )


@app.get("/api/search", dependencies=[Depends(_verify_optional_auth)])
def api_search(
    q: str = Query(""),
    platform: str = Query(""),
    account_tag: str = Query(""),
    path_prefix: str = Query(""),
    entry_type: str = Query(""),
    category: str = Query(""),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return search_files(
        db_path=DB_PATH,
        alist_base_url=ALIST_BASE_URL,
        q=q,
        platform=platform,
        account_tag=account_tag,
        path_prefix=path_prefix,
        entry_type=entry_type,
        category=category,
        limit=limit,
        offset=offset,
    )


@app.get("/api/analytics", dependencies=[Depends(_verify_optional_auth)])
def api_analytics(
    platform: str = Query(""),
    account_tag: str = Query(""),
    category: str = Query(""),
    top_limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    return get_storage_analytics(
        db_path=DB_PATH,
        accounts_config=ACCOUNTS_CONFIG,
        alist_base_url=ALIST_BASE_URL,
        platform=platform,
        account_tag=account_tag,
        category=category,
        top_limit=top_limit,
    )


@app.post(
    "/api/accounts/{account_tag}/rescan",
    dependencies=[Depends(_verify_optional_auth)],
)
def api_rescan_account(
    account_tag: str,
    background_tasks: BackgroundTasks,
    path: str = Query(""),
    force_refresh: bool = Query(True),
) -> dict[str, Any]:
    account_cfg = ACCOUNTS_CONFIG.get(account_tag)
    if not account_cfg:
        raise HTTPException(status_code=404, detail=f"Unknown account: {account_tag}")

    if account_tag in _RUNNING_ACCOUNTS:
        raise HTTPException(
            status_code=409,
            detail=f"Account '{account_tag}' already has a scan running",
        )

    root_path = config.normalize_path(account_cfg.get("root_path", f"/{account_tag}"))
    target_path = ""
    if path.strip():
        norm_target = config.normalize_path(path)
        if root_path != "/" and norm_target != root_path and not norm_target.startswith(root_path + "/"):
            raise HTTPException(
                status_code=400,
                detail=f"Target path '{norm_target}' is outside account root '{root_path}'",
            )
        target_path = norm_target

    _RUNNING_ACCOUNTS.add(account_tag)
    background_tasks.add_task(_rescan_task_wrapper, account_tag, target_path, force_refresh)
    return {
        "accepted": True,
        "account_tag": account_tag,
        "target_path": target_path or root_path,
        "force_refresh": force_refresh,
    }


@app.post(
    "/api/accounts/{account_tag}/cancel",
    dependencies=[Depends(_verify_optional_auth)],
)
def api_cancel_rescan(account_tag: str) -> dict[str, Any]:
    if account_tag not in ACCOUNTS_CONFIG:
        raise HTTPException(status_code=404, detail=f"Unknown account: {account_tag}")
    cancelled = _scan_manager.request_cancel(account_tag)
    return {
        "account_tag": account_tag,
        "cancel_requested": cancelled,
        "is_running": account_tag in _RUNNING_ACCOUNTS,
    }


@app.get("/api/scan-status", dependencies=[Depends(_verify_optional_auth)])
def api_scan_status() -> dict[str, Any]:
    return get_scan_status(DB_PATH, ACCOUNTS_CONFIG, _RUNNING_ACCOUNTS)


@app.get("/api/duplicates", dependencies=[Depends(_verify_optional_auth)])
def api_duplicates(
    min_size: int = Query(1024 * 1024, ge=0),
    platform: str = Query(""),
    q: str = Query(""),
    scope: str = Query("cross_account"),
    exclude_noise: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return get_duplicates(
        db_path=DB_PATH,
        alist_base_url=ALIST_BASE_URL,
        min_size=min_size,
        platform=platform,
        q=q,
        scope=scope,
        exclude_noise=exclude_noise,
        limit=limit,
        offset=offset,
    )


@app.get("/api/duplicates/export.csv", dependencies=[Depends(_verify_optional_auth)])
def api_duplicates_export_csv(
    min_size: int = Query(1024 * 1024, ge=0),
    platform: str = Query(""),
    q: str = Query(""),
    scope: str = Query("cross_account"),
    exclude_noise: bool = Query(False),
) -> StreamingResponse:
    stream = iter_duplicates_csv(
        db_path=DB_PATH,
        alist_base_url=ALIST_BASE_URL,
        min_size=min_size,
        platform=platform,
        q=q,
        scope=scope,
        exclude_noise=exclude_noise,
    )
    return StreamingResponse(
        stream,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="duplicates_report.csv"'
        },
    )


# ---------------------------------------------------------------------------
# Gateway & Account Settings (Hot-Reloadable)
# ---------------------------------------------------------------------------


@app.get("/api/settings/gateway", dependencies=[Depends(_verify_optional_auth)])
def api_get_gateway_settings() -> dict[str, Any]:
    return {
        "alist_base_url": ALIST_BASE_URL,
        "alist_manage_url": f"{ALIST_BASE_URL.rstrip('/')}/@manage/storages",
        "alist_username": ALIST_USERNAME,
        "has_password": bool(ALIST_PASSWORD),
        "has_token": bool(ALIST_TOKEN),
    }


@app.put("/api/settings/gateway", dependencies=[Depends(_verify_optional_auth)])
def api_update_gateway_settings(payload: GatewaySettingsPayload) -> dict[str, Any]:
    global ALIST_BASE_URL, ALIST_USERNAME, ALIST_PASSWORD, ALIST_TOKEN

    new_url = _validate_base_url(payload.alist_base_url)
    new_user = (payload.alist_username or "").strip()

    if payload.clear_password:
        new_pwd = ""
    elif payload.alist_password:
        new_pwd = payload.alist_password
    else:
        new_pwd = ALIST_PASSWORD

    if payload.clear_token:
        new_token = ""
    elif payload.alist_token:
        new_token = payload.alist_token.strip()
    else:
        new_token = ALIST_TOKEN

    config.update_env_file(
        {
            "ALIST_BASE_URL": new_url,
            "ALIST_USERNAME": new_user,
            "ALIST_PASSWORD": new_pwd,
            "ALIST_TOKEN": new_token,
        },
        env_path=ENV_FILE,
    )

    ALIST_BASE_URL = new_url
    ALIST_USERNAME = new_user
    ALIST_PASSWORD = new_pwd
    ALIST_TOKEN = new_token

    return {
        "saved": True,
        "alist_base_url": ALIST_BASE_URL,
        "alist_manage_url": f"{ALIST_BASE_URL.rstrip('/')}/@manage/storages",
        "alist_username": ALIST_USERNAME,
        "has_password": bool(ALIST_PASSWORD),
        "has_token": bool(ALIST_TOKEN),
    }


@app.post("/api/settings/gateway/test", dependencies=[Depends(_verify_optional_auth)])
async def api_test_gateway_connection(
    payload: GatewaySettingsPayload | None = None,
) -> dict[str, Any]:
    base_url, username, password, token = _resolve_gateway_credentials(payload)
    try:
        async with _create_alist_client(base_url, username, password, token) as client:
            return await client.test_connection()
    except AListError as exc:
        return {
            "ok": False,
            "base_url": base_url,
            "code": exc.code,
            "message": str(exc),
        }
    except Exception as exc:
        return {
            "ok": False,
            "base_url": base_url,
            "code": 500,
            "message": f"连接异常：{exc}",
        }


@app.post("/api/settings/alist/discover", dependencies=[Depends(_verify_optional_auth)])
async def api_discover_alist_mounts(
    payload: GatewaySettingsPayload | None = None,
) -> dict[str, Any]:
    base_url, username, password, token = _resolve_gateway_credentials(payload)
    try:
        async with _create_alist_client(base_url, username, password, token) as client:
            mounts = await client.discover_mounts()
    except AListError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"读取 AList 挂载失败：{exc}") from exc

    existing_roots = {
        config.normalize_path(cfg.get("root_path", ""))
        for cfg in ACCOUNTS_CONFIG.values()
    }
    existing_tags = set(ACCOUNTS_CONFIG.keys())

    for item in mounts:
        norm_mount = config.normalize_path(item["mount_path"])
        item["already_configured"] = norm_mount in existing_roots
        if not item["already_configured"] and item["suggested_tag"] in existing_tags:
            item["suggested_tag"] = config.suggest_account_tag(norm_mount, existing_tags)

    return {
        "base_url": base_url,
        "count": len(mounts),
        "mounts": mounts,
    }


@app.get("/api/settings/accounts", dependencies=[Depends(_verify_optional_auth)])
def api_list_configured_accounts() -> dict[str, Any]:
    return {"accounts": list(ACCOUNTS_CONFIG.values())}


def _normalize_account_entry(payload: AccountUpsertPayload) -> dict[str, Any]:
    tag = payload.tag.strip()
    if not TAG_PATTERN.match(tag):
        raise HTTPException(
            status_code=400,
            detail="账号标识 (tag) 仅支持 1-64 位字母、数字、下划线或短横线",
        )
    root_path = config.normalize_path(payload.root_path)
    platform = (payload.platform or "other").strip().lower() or "other"
    display_name = (payload.display_name or tag).strip() or tag
    excludes = [
        config.normalize_path(p)
        for p in payload.exclude_paths
        if isinstance(p, str) and p.strip()
    ]
    return {
        "tag": tag,
        "platform": platform,
        "display_name": display_name,
        "root_path": root_path,
        "enabled": bool(payload.enabled),
        "max_depth": int(payload.max_depth),
        "exclude_paths": excludes,
    }


@app.post("/api/settings/accounts", dependencies=[Depends(_verify_optional_auth)])
def api_upsert_account(payload: AccountUpsertPayload) -> dict[str, Any]:
    entry = _normalize_account_entry(payload)
    ACCOUNTS_CONFIG[entry["tag"]] = entry
    config.save_accounts_config(ACCOUNTS_CONFIG, path=ACCOUNTS_FILE)
    return {"saved": True, "account": entry, "total_accounts": len(ACCOUNTS_CONFIG)}


@app.post("/api/settings/accounts/import", dependencies=[Depends(_verify_optional_auth)])
def api_import_accounts(payload: AccountImportPayload) -> dict[str, Any]:
    if not payload.accounts:
        raise HTTPException(status_code=400, detail="请至少选择一个要导入的挂载目录")

    imported: list[dict[str, Any]] = []
    for item in payload.accounts:
        entry = _normalize_account_entry(item)
        ACCOUNTS_CONFIG[entry["tag"]] = entry
        imported.append(entry)

    config.save_accounts_config(ACCOUNTS_CONFIG, path=ACCOUNTS_FILE)
    return {
        "imported_count": len(imported),
        "imported": imported,
        "total_accounts": len(ACCOUNTS_CONFIG),
    }


@app.delete(
    "/api/settings/accounts/{account_tag}",
    dependencies=[Depends(_verify_optional_auth)],
)
async def api_delete_account(
    account_tag: str,
    purge_data: bool = Query(False),
    delete_storage: bool = Query(False),
) -> dict[str, Any]:
    if account_tag in _RUNNING_ACCOUNTS:
        raise HTTPException(
            status_code=409,
            detail=f"账号 '{account_tag}' 正在扫描中，请先中止扫描再删除",
        )
    if account_tag not in ACCOUNTS_CONFIG:
        raise HTTPException(status_code=404, detail=f"账号配置不存在: {account_tag}")

    removed_cfg = ACCOUNTS_CONFIG.pop(account_tag, None)
    config.save_accounts_config(ACCOUNTS_CONFIG, path=ACCOUNTS_FILE)

    storage_deleted = False
    if delete_storage and removed_cfg and removed_cfg.get("root_path"):
        try:
            async with _create_alist_client(
                ALIST_BASE_URL, ALIST_USERNAME, ALIST_PASSWORD, ALIST_TOKEN
            ) as client:
                storage_deleted = await client.delete_storage_by_mount_path(
                    str(removed_cfg["root_path"])
                )
        except Exception as exc:
            logger.warning("Failed to delete storage in OpenList for %s: %s", account_tag, exc)

    purged_rows = 0
    if purge_data:
        purged_rows = purge_account_data(DB_PATH, account_tag)

    return {
        "deleted": True,
        "account_tag": account_tag,
        "purged_rows": purged_rows,
        "storage_deleted": storage_deleted,
        "total_accounts": len(ACCOUNTS_CONFIG),
    }


# ---------------------------------------------------------------------------
# One-Click Cloud Drive Onboarding Wizard (Auto-Capture + Auto-Mount + Auto-Scan)
# ---------------------------------------------------------------------------


def _allocate_account_identity(platform: str, raw_tag: str, raw_display: str) -> tuple[str, str, str]:
    plat = (platform or "").strip().lower()
    if plat not in ("baidu", "aliyun", "quark"):
        raise HTTPException(status_code=400, detail=f"暂不支持自动添加平台: {platform}")

    platform_cn = {"baidu": "百度网盘", "aliyun": "阿里云盘", "quark": "夸克网盘"}[plat]
    existing_tags = set(ACCOUNTS_CONFIG.keys())
    existing_names = {str(cfg.get("display_name", "")) for cfg in ACCOUNTS_CONFIG.values()}
    existing_roots = {
        config.normalize_path(str(cfg.get("root_path", "")))
        for cfg in ACCOUNTS_CONFIG.values()
    }

    if raw_tag.strip():
        tag = raw_tag.strip()
        if not TAG_PATTERN.match(tag):
            raise HTTPException(
                status_code=400,
                detail="账号标识仅支持 1-64 位字母、数字、下划线或短横线",
            )
        num = 1
        while f"{platform_cn} {num}" in existing_names:
            num += 1
    else:
        num = 1
        while (
            f"{plat}_{num}" in existing_tags
            or f"{platform_cn} {num}" in existing_names
            or f"/{plat}_{num}" in existing_roots
        ):
            num += 1
        tag = f"{plat}_{num}"

    display_name = raw_display.strip() or f"{platform_cn} {num}"
    mount_path = config.normalize_path("/" + tag)
    return tag, display_name, mount_path


async def _mount_and_register_account(
    platform: str,
    tag: str,
    display_name: str,
    mount_path: str,
    credential: str,
    auto_scan: bool = True,
) -> dict[str, Any]:
    driver, addition = build_storage_addition(platform, credential)

    async with _create_alist_client(
        ALIST_BASE_URL, ALIST_USERNAME, ALIST_PASSWORD, ALIST_TOKEN
    ) as client:
        storage_info = await client.create_storage(
            mount_path=mount_path,
            driver=driver,
            addition=addition,
            remark=display_name,
        )

    status_str = str(storage_info.get("status", "") or "")
    if status_str.lower() != "work":
        # Clean up failed storage so user can retry cleanly
        sid = int(storage_info.get("id", 0) or 0)
        if sid > 0:
            try:
                async with _create_alist_client(
                    ALIST_BASE_URL, ALIST_USERNAME, ALIST_PASSWORD, ALIST_TOKEN
                ) as client:
                    await client.delete_storage(sid)
            except Exception:
                pass
        raise HTTPException(
            status_code=502,
            detail=f"挂载初始化未就绪（状态：{status_str}），请检查授权是否完整或网络是否畅通",
        )

    entry = {
        "tag": tag,
        "platform": platform,
        "display_name": display_name,
        "root_path": mount_path,
        "enabled": True,
        "max_depth": 12,
        "exclude_paths": [],
    }
    ACCOUNTS_CONFIG[tag] = entry
    config.save_accounts_config(ACCOUNTS_CONFIG, path=ACCOUNTS_FILE)

    scan_started = False
    if auto_scan and tag not in _RUNNING_ACCOUNTS:
        _RUNNING_ACCOUNTS.add(tag)
        asyncio.create_task(_rescan_task_wrapper(tag, "", True))
        scan_started = True

    return {
        "ok": True,
        "account": entry,
        "storage": storage_info,
        "scan_started": scan_started,
    }


async def _run_auth_capture_session(
    session_id: str,
    platform: str,
    tag: str,
    display_name: str,
    mount_path: str,
    auto_scan: bool,
) -> None:
    session = _AUTH_SESSIONS[session_id]
    with tempfile.NamedTemporaryFile(
        prefix=f"auth_{session_id}_", suffix=".json", delete=False
    ) as tf:
        out_path = Path(tf.name)

    try:
        if config.IS_FROZEN:
            cmd = [
                sys.executable,
                "--auth-capture",
                "--platform",
                platform,
                "--out",
                str(out_path),
            ]
        else:
            cmd = [
                sys.executable,
                "-m",
                "core.auth_capture",
                "--platform",
                platform,
                "--out",
                str(out_path),
            ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(BASE_DIR),
        )
        _AUTH_PROCS[session_id] = proc
        await proc.wait()
        _AUTH_PROCS.pop(session_id, None)

        if session.get("status") == "cancelled":
            return

        if not out_path.exists() or out_path.stat().st_size == 0:
            session["status"] = "cancelled"
            session["message"] = "登录窗口已关闭，未完成授权"
            return

        payload = json.loads(out_path.read_text(encoding="utf-8"))
        if not payload.get("ok"):
            if payload.get("cancelled"):
                session["status"] = "cancelled"
                session["message"] = "已取消登录"
            else:
                session["status"] = "error"
                session["message"] = str(payload.get("error") or "未获取到有效授权凭证")
            return

        credential = str(payload.get("credential", "")).strip()
        if not credential:
            session["status"] = "error"
            session["message"] = "捕获到的凭证为空，请重试"
            return

        session["status"] = "mounting"
        session["message"] = "授权成功！正在自动配置网盘并验证连接…"

        res = await _mount_and_register_account(
            platform=platform,
            tag=tag,
            display_name=display_name,
            mount_path=mount_path,
            credential=credential,
            auto_scan=auto_scan,
        )
        session["status"] = "done"
        session["scan_started"] = res["scan_started"]
        session["message"] = f"已自动挂载「{display_name}」并启动首次索引扫描！"
    except HTTPException as exc:
        session["status"] = "error"
        session["message"] = str(exc.detail)
    except AListError as exc:
        session["status"] = "error"
        session["message"] = f"网关配置失败：{exc}"
    except Exception as exc:
        logger.exception("Auth wizard session %s failed", session_id)
        session["status"] = "error"
        session["message"] = f"自动添加失败：{exc}"
    finally:
        _AUTH_PROCS.pop(session_id, None)
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass


@app.post("/api/wizard/start-auth", dependencies=[Depends(_verify_optional_auth)])
async def api_wizard_start_auth(payload: WizardStartAuthPayload) -> dict[str, Any]:
    plat = payload.platform.strip().lower()
    tag, display_name, mount_path = _allocate_account_identity(
        plat, payload.tag, payload.display_name
    )
    session_id = uuid.uuid4().hex[:12]
    _AUTH_SESSIONS[session_id] = {
        "session_id": session_id,
        "platform": plat,
        "tag": tag,
        "display_name": display_name,
        "mount_path": mount_path,
        "status": "waiting_login",
        "message": "正在直达网盘官方登录/扫码界面，请在弹出窗口内扫码或登录授权…",
        "scan_started": False,
    }
    asyncio.create_task(
        _run_auth_capture_session(
            session_id=session_id,
            platform=plat,
            tag=tag,
            display_name=display_name,
            mount_path=mount_path,
            auto_scan=payload.auto_scan,
        )
    )
    return dict(_AUTH_SESSIONS[session_id])


@app.get("/api/wizard/status/{session_id}", dependencies=[Depends(_verify_optional_auth)])
def api_wizard_status(session_id: str) -> dict[str, Any]:
    session = _AUTH_SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="未找到对应的授权会话")
    return dict(session)


@app.post("/api/wizard/cancel/{session_id}", dependencies=[Depends(_verify_optional_auth)])
async def api_wizard_cancel(session_id: str) -> dict[str, Any]:
    session = _AUTH_SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="未找到对应的授权会话")
    session["status"] = "cancelled"
    session["message"] = "已取消登录"
    proc = _AUTH_PROCS.pop(session_id, None)
    if proc is not None and proc.returncode is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
    return dict(session)


@app.post("/api/wizard/mount-manual", dependencies=[Depends(_verify_optional_auth)])
async def api_wizard_mount_manual(payload: WizardManualMountPayload) -> dict[str, Any]:
    plat = payload.platform.strip().lower()
    tag, display_name, mount_path = _allocate_account_identity(
        plat, payload.tag, payload.display_name
    )
    try:
        return await _mount_and_register_account(
            platform=plat,
            tag=tag,
            display_name=display_name,
            mount_path=mount_path,
            credential=payload.credential,
            auto_scan=payload.auto_scan,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AListError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Periodic Auto-Rescan Scheduler Settings
# ---------------------------------------------------------------------------


@app.get("/api/settings/scheduler", dependencies=[Depends(_verify_optional_auth)])
def api_get_scheduler_settings() -> dict[str, Any]:
    return _scheduler.get_status()


@app.put("/api/settings/scheduler", dependencies=[Depends(_verify_optional_auth)])
def api_update_scheduler_settings(payload: SchedulerSettingsPayload) -> dict[str, Any]:
    return _scheduler.update_config(payload.model_dump())


@app.post("/api/settings/scheduler/run-now", dependencies=[Depends(_verify_optional_auth)])
async def api_run_scheduler_now(background_tasks: BackgroundTasks) -> dict[str, Any]:
    if _scheduler.is_running_batch:
        raise HTTPException(status_code=409, detail="定时重扫批次正在执行中")
    background_tasks.add_task(_scheduler.run_now)
    return {"accepted": True, "message": "已触发一次定时增量重扫"}


# ---------------------------------------------------------------------------
# In-App Software Updater (Check + Stream Download + SHA-256 + Silent Handoff)
# ---------------------------------------------------------------------------


@app.get("/api/updater/status", dependencies=[Depends(_verify_optional_auth)])
def api_updater_status() -> dict[str, Any]:
    return _updater.get_status()


@app.put("/api/updater/config", dependencies=[Depends(_verify_optional_auth)])
def api_updater_config(payload: UpdaterConfigPayload) -> dict[str, Any]:
    try:
        status = _updater.configure(
            manifest_url=payload.manifest_url,
            mirror_prefix=payload.mirror_prefix,
            auto_check=payload.auto_check,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    config.update_env_file(
        {
            "UPDATE_MANIFEST_URL": status["manifest_url"],
            "UPDATE_MIRROR_PREFIX": status["mirror_prefix"],
            "UPDATE_AUTO_CHECK": "1" if status["auto_check"] else "0",
        },
        env_path=ENV_FILE,
    )
    return status


@app.post("/api/updater/check", dependencies=[Depends(_verify_optional_auth)])
async def api_updater_check() -> dict[str, Any]:
    try:
        return await _updater.check_for_update()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/updater/download", dependencies=[Depends(_verify_optional_auth)])
async def api_updater_download() -> dict[str, Any]:
    try:
        return await _updater.start_download()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/updater/cancel", dependencies=[Depends(_verify_optional_auth)])
async def api_updater_cancel() -> dict[str, Any]:
    return await _updater.cancel_download()


@app.post("/api/updater/apply", dependencies=[Depends(_verify_optional_auth)])
async def api_updater_apply() -> dict[str, Any]:
    try:
        installer_path = _updater.verify_ready_installer()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    handler = _APPLY_UPDATE_HANDLER
    if handler is None:
        return {
            "accepted": True,
            "auto_install": False,
            "installer_path": str(installer_path),
            "message": f"当前为非桌面模式，请手动运行已下载的安装包：{installer_path}",
        }

    _updater.status = "installing"
    _updater.message = "正在启动静默安装程序并退出当前版本…"
    loop = asyncio.get_running_loop()
    loop.call_later(0.25, handler, installer_path)
    return {
        "accepted": True,
        "auto_install": True,
        "installer_path": str(installer_path),
        "message": "正在启动静默更新程序，软件将自动关闭并在升级完成后重启…",
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "server:app",
        host=config.APP_HOST,
        port=config.APP_PORT,
        workers=1,
    )
