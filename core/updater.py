"""In-app software update manager: check, stream-download, SHA-256 verify, and handoff."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from core.config import utc_now_iso
from core.version import APP_VERSION, DEFAULT_UPDATE_MANIFEST_URL

logger = logging.getLogger(__name__)

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}\.exe$", re.IGNORECASE)
SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")


def parse_semver(version_str: str) -> tuple[int, int, int] | None:
    """Parse '2.2.0' or 'v2.2.0' into a (major, minor, patch) tuple."""
    m = SEMVER_RE.match((version_str or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_newer_version(remote_version: str, current_version: str = APP_VERSION) -> bool:
    """Return True strictly when remote_version > current_version."""
    rem = parse_semver(remote_version)
    cur = parse_semver(current_version)
    if rem is None or cur is None:
        return False
    return rem > cur


def validate_update_url(raw_url: str, *, allow_empty: bool = False) -> str:
    """Validate update URL (HTTPS required, except localhost/127.0.0.1 for local tests)."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("更新地址不能为空")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and parsed.netloc:
        return cleaned
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1") and parsed.netloc:
        return cleaned
    raise ValueError("更新地址必须使用 https://（仅本机调试允许 http://127.0.0.1）")


def validate_installer_filename(filename: str) -> str:
    """Ensure installer filename is a single safe .exe basename without path traversal."""
    name = (filename or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name or not SAFE_FILENAME_RE.match(name):
        raise ValueError(f"非法的安装包文件名: {filename}")
    return name


def apply_mirror_prefix(url: str, mirror_prefix: str) -> str:
    """Optionally prepend a user-configured mirror prefix for GitHub URLs."""
    prefix = (mirror_prefix or "").strip()
    if not prefix:
        return url
    host = (urlparse(url).hostname or "").lower()
    if host not in ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"):
        return url
    if not prefix.endswith("/"):
        prefix += "/"
    return prefix + url


def compute_sha256(file_path: Path) -> str:
    """Compute lowercase hex SHA-256 hash of a file in streaming 1MB chunks."""
    h = hashlib.sha256()
    with open(file_path, "rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _should_trust_env(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host not in ("127.0.0.1", "localhost", "::1")


class UpdateManager:
    """Coordinates manifest checks, streaming downloads, SHA-256 verification, and cleanup."""

    def __init__(
        self,
        get_updates_dir: Callable[[], Path],
        current_version: str = APP_VERSION,
        manifest_url: str = DEFAULT_UPDATE_MANIFEST_URL,
        mirror_prefix: str = "",
        auto_check: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._get_updates_dir = get_updates_dir
        self.current_version = current_version
        self.manifest_url = manifest_url or DEFAULT_UPDATE_MANIFEST_URL
        self.mirror_prefix = mirror_prefix
        self.auto_check = auto_check
        self._transport = transport

        self.status: str = "idle"  # idle | checking | up_to_date | available | downloading | verifying | ready | installing | error
        self.message: str = ""
        self.last_checked_at: str = ""
        self.release: dict[str, Any] | None = None
        self.downloaded_bytes: int = 0
        self.total_bytes: int = 0
        self.speed_bps: int = 0
        self.installer_path: Path | None = None
        self.can_auto_install: bool = False

        self._download_task: asyncio.Task[None] | None = None
        self._cancel_requested: bool = False

    def _build_client(self, url: str, timeout: float = 20.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            trust_env=_should_trust_env(url),
            transport=self._transport,
            headers={"User-Agent": f"CloudIndexHub/{self.current_version}"},
        )

    def get_status(self) -> dict[str, Any]:
        percent = 0.0
        if self.total_bytes > 0:
            percent = min(100.0, round((self.downloaded_bytes / self.total_bytes) * 100.0, 1))
        elif self.status == "ready":
            percent = 100.0

        return {
            "current_version": self.current_version,
            "manifest_url": self.manifest_url,
            "mirror_prefix": self.mirror_prefix,
            "auto_check": self.auto_check,
            "status": self.status,
            "message": self.message,
            "last_checked_at": self.last_checked_at,
            "has_update": bool(
                self.release and is_newer_version(str(self.release.get("version", "")), self.current_version)
            ),
            "release": dict(self.release) if self.release else None,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "percent": percent,
            "speed_bps": self.speed_bps,
            "installer_path": str(self.installer_path) if self.installer_path else "",
            "can_auto_install": self.can_auto_install,
        }

    def configure(
        self,
        *,
        manifest_url: str | None = None,
        mirror_prefix: str | None = None,
        auto_check: bool | None = None,
    ) -> dict[str, Any]:
        if manifest_url is not None:
            self.manifest_url = validate_update_url(manifest_url)
        if mirror_prefix is not None:
            self.mirror_prefix = validate_update_url(mirror_prefix, allow_empty=True)
        if auto_check is not None:
            self.auto_check = bool(auto_check)
        return self.get_status()

    def cleanup_old_installers(self) -> int:
        """Delete stale .part files and installers for versions <= current_version."""
        updates_dir = self._get_updates_dir()
        if not updates_dir.exists():
            return 0
        removed = 0
        for item in updates_dir.iterdir():
            if not item.is_file():
                continue
            if item.name.endswith(".part"):
                try:
                    item.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
                continue
            m = re.search(r"v(\d+\.\d+\.\d+)\.exe$", item.name, re.IGNORECASE)
            if m and not is_newer_version(m.group(1), self.current_version):
                try:
                    item.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        return removed

    async def check_for_update(self) -> dict[str, Any]:
        if self.status in ("downloading", "verifying", "installing"):
            return self.get_status()

        manifest_url = validate_update_url(self.manifest_url)
        effective_url = apply_mirror_prefix(manifest_url, self.mirror_prefix)
        self.status = "checking"
        self.message = "正在检查最新版本…"
        self.last_checked_at = utc_now_iso()

        try:
            async with self._build_client(effective_url, timeout=15.0) as client:
                resp = await client.get(effective_url)
                if resp.status_code == 404:
                    self.status = "up_to_date"
                    self.release = None
                    self.message = "远端尚未发布新版本清单（HTTP 404）"
                    return self.get_status()
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            self.status = "error"
            self.message = f"检查更新失败：{exc}"
            logger.warning("Update check failed: %s", exc)
            return self.get_status()

        if not isinstance(data, dict):
            self.status = "error"
            self.message = "更新清单格式无效（非 JSON 对象）"
            return self.get_status()

        remote_ver = str(data.get("version", "")).strip().lstrip("vV")
        if parse_semver(remote_ver) is None:
            self.status = "error"
            self.message = f"更新清单中的版本号无效：{remote_ver}"
            return self.get_status()

        try:
            download_url = validate_update_url(str(data.get("download_url", "")))
            filename = validate_installer_filename(
                str(data.get("filename") or f"CloudIndexHub-Setup-v{remote_ver}.exe")
            )
        except ValueError as exc:
            self.status = "error"
            self.message = str(exc)
            return self.get_status()

        sha256 = str(data.get("sha256", "")).strip().lower()
        if not SHA256_RE.match(sha256):
            self.status = "error"
            self.message = "更新清单缺少合法的 64 位 SHA-256 校验值"
            return self.get_status()

        size_bytes = max(0, int(data.get("size_bytes", 0) or 0))
        release_info = {
            "version": remote_ver,
            "published_at": str(data.get("published_at", "") or ""),
            "release_notes": str(data.get("release_notes", "") or ""),
            "filename": filename,
            "download_url": download_url,
            "size_bytes": size_bytes,
            "sha256": sha256,
        }
        self.release = release_info

        if not is_newer_version(remote_ver, self.current_version):
            self.status = "up_to_date"
            self.installer_path = None
            self.downloaded_bytes = 0
            self.total_bytes = 0
            self.message = f"当前已是最新版本（v{self.current_version}）"
            return self.get_status()

        # Reuse cached installer if already downloaded & SHA-256 verified
        cached_path = self._get_updates_dir() / filename
        if cached_path.exists():
            try:
                if compute_sha256(cached_path) == sha256:
                    fsize = cached_path.stat().st_size
                    self.installer_path = cached_path
                    self.downloaded_bytes = fsize
                    self.total_bytes = fsize
                    self.status = "ready"
                    self.message = f"新版本 v{remote_ver} 已下载并通过 SHA-256 校验，可立即安装"
                    return self.get_status()
            except OSError:
                pass

        self.installer_path = None
        self.downloaded_bytes = 0
        self.total_bytes = size_bytes
        self.speed_bps = 0
        self.status = "available"
        self.message = f"发现新版本 v{remote_ver}"
        return self.get_status()

    async def start_download(self) -> dict[str, Any]:
        if not self.release or not is_newer_version(
            str(self.release.get("version", "")), self.current_version
        ):
            raise RuntimeError("当前没有可下载的新版本，请先检查更新")
        if self.status in ("downloading", "verifying"):
            return self.get_status()
        if self.status == "ready" and self.installer_path and self.installer_path.exists():
            return self.get_status()

        self._cancel_requested = False
        self.status = "downloading"
        self.downloaded_bytes = 0
        self.total_bytes = int(self.release.get("size_bytes", 0) or 0)
        self.speed_bps = 0
        self.message = "正在连接下载源…"

        self._download_task = asyncio.create_task(
            self._download_worker(dict(self.release)),
            name="updater-download",
        )
        return self.get_status()

    async def _download_worker(self, release: dict[str, Any]) -> None:
        updates_dir = self._get_updates_dir()
        updates_dir.mkdir(parents=True, exist_ok=True)

        filename = validate_installer_filename(str(release["filename"]))
        expected_sha256 = str(release["sha256"]).lower()
        target_path = updates_dir / filename
        part_path = updates_dir / f"{filename}.part"

        raw_url = validate_update_url(str(release["download_url"]))
        effective_url = apply_mirror_prefix(raw_url, self.mirror_prefix)

        try:
            async with self._build_client(effective_url, timeout=60.0) as client:
                async with client.stream("GET", effective_url) as resp:
                    resp.raise_for_status()
                    content_type = (resp.headers.get("content-type") or "").lower()
                    if "text/html" in content_type:
                        raise RuntimeError("下载源返回了 HTML 页面而非安装包（可能需要登录或链接失效）")

                    cl = resp.headers.get("content-length")
                    if cl and cl.isdigit():
                        self.total_bytes = int(cl)

                    hasher = hashlib.sha256()
                    started = time.monotonic()
                    self.message = f"正在下载 {filename}…"

                    with open(part_path, "wb") as fp:
                        async for chunk in resp.aiter_bytes(chunk_size=128 * 1024):
                            if self._cancel_requested:
                                raise asyncio.CancelledError()
                            if not chunk:
                                continue
                            fp.write(chunk)
                            hasher.update(chunk)
                            self.downloaded_bytes += len(chunk)
                            elapsed = max(0.1, time.monotonic() - started)
                            self.speed_bps = int(self.downloaded_bytes / elapsed)

            self.status = "verifying"
            self.message = "正在校验安装包 SHA-256 完整性…"
            actual_sha256 = hasher.hexdigest().lower()
            if actual_sha256 != expected_sha256:
                part_path.unlink(missing_ok=True)
                self.status = "error"
                self.installer_path = None
                self.message = "安装包 SHA-256 校验失败，已自动删除损坏文件，请重试"
                logger.error(
                    "Update SHA-256 mismatch: expected=%s actual=%s",
                    expected_sha256,
                    actual_sha256,
                )
                return

            part_path.replace(target_path)
            self.installer_path = target_path
            self.total_bytes = target_path.stat().st_size
            self.downloaded_bytes = self.total_bytes
            self.speed_bps = 0
            self.status = "ready"
            self.message = f"v{release['version']} 已下载并校验通过，点击即可静默安装并重启"
        except asyncio.CancelledError:
            part_path.unlink(missing_ok=True)
            self.installer_path = None
            self.downloaded_bytes = 0
            self.speed_bps = 0
            self.status = "available"
            self.message = "已取消下载"
        except Exception as exc:
            part_path.unlink(missing_ok=True)
            self.installer_path = None
            self.speed_bps = 0
            self.status = "error"
            self.message = f"下载更新失败：{exc}"
            logger.warning("Update download failed: %s", exc)
        finally:
            self._download_task = None

    async def cancel_download(self) -> dict[str, Any]:
        self._cancel_requested = True
        task = self._download_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return self.get_status()

    def verify_ready_installer(self) -> Path:
        """Re-verify ready installer right before launching setup process."""
        if not self.release or not self.installer_path or not self.installer_path.exists():
            raise RuntimeError("尚未下载完成可用的新版安装包")
        expected_sha = str(self.release.get("sha256", "")).lower()
        actual_sha = compute_sha256(self.installer_path)
        if not expected_sha or actual_sha != expected_sha:
            self.installer_path.unlink(missing_ok=True)
            self.installer_path = None
            self.status = "error"
            self.message = "安装包二次校验失败，已删除文件，请重新下载"
            raise RuntimeError(self.message)
        return self.installer_path
