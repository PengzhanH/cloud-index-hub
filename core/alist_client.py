"""Async AList HTTP client with single-flight token refresh and error classification."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from core.config import infer_platform_from_hint, normalize_path, suggest_account_tag

logger = logging.getLogger(__name__)

RATE_LIMIT_KEYWORDS = (
    "429",
    "too many requests",
    "frequency",
    "rate limit",
    "qps",
    "throttl",
    "风控",
    "频繁",
    "限流",
)

AUTH_ERROR_KEYWORDS = (
    "oauth",
    "refresh token",
    "refresh_token",
    "access_token",
    "invalid_grant",
    "storage not found",
    "storage is disabled",
    "failed get storage",
    "cookie",
    "unauthorized storage",
    "未授权",
)

NOT_FOUND_KEYWORDS = (
    "object not found",
    "not found",
    "no such file",
    "不存在",
)


class AListError(Exception):
    """Base error returned by AList gateway."""

    def __init__(self, message: str, code: int = 500):
        super().__init__(message)
        self.code = code


class AListTokenExpiredError(AListError):
    """AList JWT token missing or expired (401)."""


class AListRateLimitError(AListError):
    """Upstream cloud drive or gateway rate-limit / anti-abuse error."""


class AListNotFoundError(AListError):
    """Target directory no longer exists on upstream storage."""


class AListAuthError(AListError):
    """Upstream storage OAuth / credential failure requiring user action in AList."""


def classify_alist_error(http_status: int, code: int, message: str) -> AListError:
    """Classify both HTTP status codes and AList JSON soft errors (HTTP 200 + code != 200)."""
    msg_lower = (message or "").lower()

    if http_status == 401 or code == 401 or "token is invalidated" in msg_lower or "token is expired" in msg_lower:
        return AListTokenExpiredError(message or "AList token expired", code=401)

    if http_status == 429 or code == 429 or any(k in msg_lower for k in RATE_LIMIT_KEYWORDS):
        return AListRateLimitError(message or "Rate limited by upstream", code=code or 429)

    if http_status == 404 or code == 404 or any(k in msg_lower for k in NOT_FOUND_KEYWORDS):
        return AListNotFoundError(message or "Directory not found", code=code or 404)

    if any(k in msg_lower for k in AUTH_ERROR_KEYWORDS):
        return AListAuthError(message or "Upstream storage auth failed", code=code or 403)

    return AListError(message or f"AList error (http={http_status}, code={code})", code=code or http_status)


class AListClient:
    """Async client for AList /api/auth/login and /api/fs/list."""

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        token: str = "",
        timeout: float = 30.0,
        trust_env: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self._token = token
        self._token_lock = asyncio.Lock()
        if trust_env is None:
            host = (urlparse(self.base_url).hostname or "").lower()
            trust_env = host not in ("127.0.0.1", "localhost", "::1")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            trust_env=trust_env,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "AListClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    async def _ensure_token(self, force_refresh: bool = False) -> str:
        if self._token and not force_refresh:
            return self._token
        if not self.username or not self.password:
            return self._token

        async with self._token_lock:
            if self._token and not force_refresh:
                return self._token
            resp = await self._client.post(
                "/api/auth/login",
                json={"username": self.username, "password": self.password},
            )
            if resp.status_code in (502, 503, 504):
                raise AListError(
                    f"AList gateway unreachable (HTTP {resp.status_code}); check if AList is running at {self.base_url}",
                    code=resp.status_code,
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise AListError(
                    f"Invalid JSON from /api/auth/login (HTTP {resp.status_code})",
                    code=resp.status_code,
                ) from exc

            code = int(payload.get("code", resp.status_code))
            if resp.status_code != 200 or code != 200:
                raise AListAuthError(
                    str(payload.get("message", "AList login failed")),
                    code=code,
                )
            token = str((payload.get("data") or {}).get("token", "")).strip()
            if not token:
                raise AListAuthError("AList login succeeded without returning a token", code=401)
            self._token = token
            logger.info("Refreshed AList JWT token for user '%s'", self.username)
            return self._token

    async def list_dir(
        self,
        path: str,
        page: int = 1,
        per_page: int = 100,
        refresh: bool = False,
        password: str = "",
    ) -> dict[str, Any]:
        """List one page of entries under path, handling 401 refresh and error classification."""
        norm_path = normalize_path(path)
        token = await self._ensure_token(force_refresh=False)

        for attempt in range(2):
            headers = {"Authorization": token} if token else {}
            resp = await self._client.post(
                "/api/fs/list",
                headers=headers,
                json={
                    "path": norm_path,
                    "password": password,
                    "page": page,
                    "per_page": per_page,
                    "refresh": bool(refresh),
                },
            )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise classify_alist_error(
                    resp.status_code,
                    resp.status_code,
                    f"Non-JSON response from AList (HTTP {resp.status_code})",
                ) from exc

            code = int(payload.get("code", resp.status_code))
            message = str(payload.get("message", ""))

            if resp.status_code != 200 or code != 200:
                err = classify_alist_error(resp.status_code, code, message)
                if isinstance(err, AListTokenExpiredError) and attempt == 0 and self.username and self.password:
                    token = await self._ensure_token(force_refresh=True)
                    continue
                raise err

            data = payload.get("data") or {}
            raw_content = data.get("content")
            content = list(raw_content) if isinstance(raw_content, list) else []
            total = int(data.get("total", len(content)) or 0)
            return {
                "content": content,
                "total": total,
                "readme": str(data.get("readme", "") or ""),
                "provider": str(data.get("provider", "") or ""),
            }

        raise AListTokenExpiredError("Failed to refresh AList token after retry", code=401)

    async def test_connection(self) -> dict[str, Any]:
        """Verify AList gateway reachability, credentials, and root listing."""
        try:
            res = await self.list_dir("/", page=1, per_page=100, refresh=False)
        except (AListNotFoundError, AListAuthError) as exc:
            msg_l = str(exc).lower()
            if "storage not found" in msg_l or "add a storage" in msg_l:
                return {
                    "ok": True,
                    "base_url": self.base_url,
                    "root_total": 0,
                    "mount_dir_count": 0,
                    "message": "连接与认证成功！当前 OpenList/AList 尚未挂载任何网盘，请先前往后台添加第一个存储",
                }
            raise
        except httpx.ConnectError as exc:
            raise AListError(
                f"无法连接到 {self.base_url}，请确认 AList 服务已启动且端口正确",
                code=503,
            ) from exc
        except httpx.TimeoutException as exc:
            raise AListError(
                f"连接 {self.base_url} 超时，请检查网络或 AList 状态",
                code=504,
            ) from exc

        dirs = [item for item in res["content"] if item.get("is_dir")]
        return {
            "ok": True,
            "base_url": self.base_url,
            "root_total": res["total"],
            "mount_dir_count": len(dirs),
            "message": f"连接成功！检测到根目录共有 {len(dirs)} 个一级目录/挂载点",
        }

    async def discover_mounts(self) -> list[dict[str, Any]]:
        """Discover mounted cloud drives via admin API if permitted, else via root /api/fs/list."""
        token = await self._ensure_token(force_refresh=False)
        headers = {"Authorization": token} if token else {}

        # 1. Try /api/admin/storage/list for rich driver & status info (succeeds if admin token)
        try:
            resp = await self._client.get(
                "/api/admin/storage/list",
                headers=headers,
                params={"page": 1, "per_page": 200},
            )
            if resp.status_code == 200:
                payload = resp.json()
                if int(payload.get("code", 0)) == 200:
                    content = (payload.get("data") or {}).get("content") or []
                    discovered: list[dict[str, Any]] = []
                    used_tags: set[str] = set()
                    for st in content:
                        mount_path = normalize_path(str(st.get("mount_path", "")))
                        if not mount_path or mount_path == "/":
                            continue
                        driver = str(st.get("driver", "") or "")
                        remark = str(st.get("remark", "") or "").strip()
                        platform = infer_platform_from_hint(f"{driver} {mount_path}")
                        tag = suggest_account_tag(mount_path, used_tags)
                        used_tags.add(tag)
                        display_name = remark or mount_path.strip("/").split("/")[-1]
                        discovered.append(
                            {
                                "mount_path": mount_path,
                                "suggested_tag": tag,
                                "platform": platform,
                                "display_name": display_name,
                                "driver": driver,
                                "disabled": bool(st.get("disabled", False)),
                                "status": str(st.get("status", "") or ""),
                                "source": "admin_api",
                            }
                        )
                    if discovered:
                        return discovered
        except (httpx.HTTPError, ValueError):
            pass

        # 2. Fallback: list root '/' via /api/fs/list (works for read-only accounts)
        try:
            root_res = await self.list_dir("/", page=1, per_page=200, refresh=False)
        except (AListNotFoundError, AListAuthError) as exc:
            msg_l = str(exc).lower()
            if "storage not found" in msg_l or "add a storage" in msg_l:
                return []
            raise
        except httpx.ConnectError as exc:
            raise AListError(
                f"无法连接到 {self.base_url}，请确认 AList 服务已启动",
                code=503,
            ) from exc
        except httpx.TimeoutException as exc:
            raise AListError(
                f"连接 {self.base_url} 超时",
                code=504,
            ) from exc

        discovered = []
        used_tags = set()
        for entry in root_res["content"]:
            if not entry.get("is_dir"):
                continue
            name = str(entry.get("name", "")).strip()
            if not name:
                continue
            mount_path = normalize_path("/" + name)
            platform = infer_platform_from_hint(name)
            tag = suggest_account_tag(mount_path, used_tags)
            used_tags.add(tag)
            discovered.append(
                {
                    "mount_path": mount_path,
                    "suggested_tag": tag,
                    "platform": platform,
                    "display_name": name,
                    "driver": "",
                    "disabled": False,
                    "status": "work",
                    "source": "root_dir",
                }
            )
        return discovered

    async def _admin_request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an authenticated OpenList /api/admin/* request with single-flight 401 retry."""
        token = await self._ensure_token(force_refresh=False)
        for attempt in range(2):
            headers = {"Authorization": token} if token else {}
            resp = await self._client.request(
                method,
                endpoint,
                headers=headers,
                params=params,
                json=json_body,
            )
            try:
                payload = resp.json()
            except ValueError as exc:
                raise AListError(
                    f"Non-JSON response from {endpoint} (HTTP {resp.status_code})",
                    code=resp.status_code,
                ) from exc

            code = int(payload.get("code", resp.status_code))
            message = str(payload.get("message", ""))
            if resp.status_code != 200 or code != 200:
                err = classify_alist_error(resp.status_code, code, message)
                if (
                    isinstance(err, AListTokenExpiredError)
                    and attempt == 0
                    and self.username
                    and self.password
                ):
                    token = await self._ensure_token(force_refresh=True)
                    continue
                raise err
            return payload
        raise AListTokenExpiredError("Admin token refresh failed", code=401)

    async def list_storages(self) -> list[dict[str, Any]]:
        payload = await self._admin_request(
            "GET", "/api/admin/storage/list", params={"page": 1, "per_page": 200}
        )
        return list((payload.get("data") or {}).get("content") or [])

    async def get_storage(self, storage_id: int) -> dict[str, Any]:
        payload = await self._admin_request(
            "GET", "/api/admin/storage/get", params={"id": storage_id}
        )
        return dict(payload.get("data") or {})

    async def create_storage(
        self,
        mount_path: str,
        driver: str,
        addition: dict[str, Any],
        remark: str = "",
        order: int = 0,
    ) -> dict[str, Any]:
        """Create a storage in OpenList and verify its live status."""
        norm_mount = normalize_path(mount_path)
        body = {
            "mount_path": norm_mount,
            "order": order,
            "driver": driver,
            "cache_expiration": 30,
            "web_proxy": False,
            "webdav_policy": "302_redirect",
            "remark": remark,
            "addition": json.dumps(addition, ensure_ascii=False),
        }
        payload = await self._admin_request(
            "POST", "/api/admin/storage/create", json_body=body
        )
        storage_id = int((payload.get("data") or {}).get("id", 0) or 0)
        info: dict[str, Any] = {
            "id": storage_id,
            "mount_path": norm_mount,
            "driver": driver,
            "status": "work",
        }
        if storage_id > 0:
            try:
                fetched = await self.get_storage(storage_id)
                info["status"] = str(fetched.get("status", "") or "work")
            except AListError:
                pass
        return info

    async def delete_storage(self, storage_id: int) -> bool:
        await self._admin_request(
            "POST", "/api/admin/storage/delete", params={"id": storage_id}
        )
        return True

    async def delete_storage_by_mount_path(self, mount_path: str) -> bool:
        norm_mount = normalize_path(mount_path)
        storages = await self.list_storages()
        for st in storages:
            if normalize_path(str(st.get("mount_path", ""))) == norm_mount:
                sid = int(st.get("id", 0) or 0)
                if sid > 0:
                    await self.delete_storage(sid)
                    return True
        return False


def build_storage_addition(platform: str, credential: str) -> tuple[str, dict[str, Any]]:
    """Build (driver_name, addition_dict) for one-click cloud drive mounting in OpenList."""
    plat = (platform or "").strip().lower()
    cred = (credential or "").strip()
    if not cred:
        raise ValueError("授权凭证（Refresh Token 或 Cookie）不能为空")

    if plat == "baidu":
        return (
            "BaiduNetdisk",
            {
                "root_folder_path": "/",
                "order_by": "name",
                "order_direction": "asc",
                "download_api": "official",
                "use_online_api": True,
                "api_url_address": "https://api.oplist.org/baiduyun/renewapi",
                "refresh_token": cred,
            },
        )
    if plat == "aliyun":
        return (
            "AliyundriveOpen",
            {
                "root_folder_id": "root",
                "order_by": "name",
                "order_direction": "ASC",
                "use_online_api": True,
                "api_url_address": "https://api.oplist.org/alicloud/renewapi",
                "oauth_token_url": "https://api.oplist.org/alicloud/renewapi",
                "refresh_token": cred,
            },
        )
    if plat == "quark":
        return (
            "Quark",
            {
                "root_folder_id": "0",
                "order_by": "file_name",
                "order_direction": "asc",
                "cookie": cred,
            },
        )
    raise ValueError(f"暂不支持自动挂载平台: {platform}")
