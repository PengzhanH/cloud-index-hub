"""Configuration, path/time normalization, and escaping utilities."""

from __future__ import annotations

import json
import os
import posixpath
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from dotenv import load_dotenv

from core.version import APP_VERSION, DEFAULT_UPDATE_MANIFEST_URL

IS_FROZEN: bool = bool(getattr(sys, "frozen", False))
# Writable installation directory (exe folder when packaged, repo folder in dev)
APP_DIR: Path = (
    Path(sys.executable).resolve().parent
    if IS_FROZEN
    else Path(__file__).resolve().parent.parent
)
# Read-only bundled resources (templates/, static/, assets/)
RESOURCE_DIR: Path = (
    Path(getattr(sys, "_MEIPASS", APP_DIR)) if IS_FROZEN else APP_DIR
)
BASE_DIR: Path = APP_DIR

ENV_FILE: Path = APP_DIR / ".env"
load_dotenv(ENV_FILE)


def _resolve_path(raw: str, default_rel: str) -> Path:
    val = (raw or "").strip() or default_rel
    p = Path(val)
    if not p.is_absolute():
        p = APP_DIR / p
    return p


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


DB_PATH: Path = _resolve_path(os.getenv("DB_PATH", ""), "data/index.sqlite3")
LOG_PATH: Path = _resolve_path(os.getenv("LOG_PATH", ""), "logs/indexer.log")
ACCOUNTS_FILE: Path = _resolve_path(os.getenv("ACCOUNTS_FILE", ""), "accounts.json")

ALIST_BASE_URL: str = os.getenv("ALIST_BASE_URL", "http://127.0.0.1:5244").strip().rstrip("/")
ALIST_USERNAME: str = os.getenv("ALIST_USERNAME", "").strip()
ALIST_PASSWORD: str = os.getenv("ALIST_PASSWORD", "").strip()
ALIST_TOKEN: str = os.getenv("ALIST_TOKEN", "").strip()

APP_HOST: str = os.getenv("APP_HOST", "127.0.0.1").strip() or "127.0.0.1"
APP_PORT: int = _env_int("APP_PORT", 8000)

APP_USERNAME: str = os.getenv("APP_USERNAME", "").strip()
APP_PASSWORD: str = os.getenv("APP_PASSWORD", "").strip()
APP_AUTH_TOKEN: str = os.getenv("APP_AUTH_TOKEN", "").strip()

SCAN_MIN_DELAY: float = _env_float("SCAN_MIN_DELAY", 0.4)
SCAN_MAX_DELAY: float = _env_float("SCAN_MAX_DELAY", 1.2)
SCAN_PER_PAGE: int = _env_int("SCAN_PER_PAGE", 100)
SCAN_MAX_RETRIES: int = _env_int("SCAN_MAX_RETRIES", 5)
SCAN_COOLDOWN_SECONDS: int = _env_int("SCAN_COOLDOWN_SECONDS", 300)

NOISE_FILENAMES = frozenset(
    {
        ".ds_store",
        "thumbs.db",
        "desktop.ini",
        ".gitkeep",
    }
)

FILE_CATEGORY_META: dict[str, dict[str, Any]] = {
    "video": {
        "label": "视频",
        "extensions": (
            "mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v", "ts", "rmvb", "mpeg", "mpg"
        ),
    },
    "image": {
        "label": "图片",
        "extensions": (
            "jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "heic", "raw", "tiff", "ico", "psd"
        ),
    },
    "audio": {
        "label": "音频",
        "extensions": ("mp3", "flac", "wav", "aac", "ogg", "m4a", "wma", "ape", "opus"),
    },
    "document": {
        "label": "文档",
        "extensions": (
            "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "md", "csv",
            "epub", "mobi", "azw3", "rtf", "pages", "numbers", "key",
        ),
    },
    "archive": {
        "label": "压缩包与镜像",
        "extensions": ("zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz", "iso", "dmg"),
    },
    "code_app": {
        "label": "程序与代码",
        "extensions": (
            "exe", "msi", "apk", "deb", "rpm", "appimage", "py", "js", "ts", "jsx", "tsx",
            "html", "css", "json", "yaml", "yml", "sql", "sh", "ps1", "go", "rs", "java",
            "c", "cpp", "h",
        ),
    },
    "other": {
        "label": "其他",
        "extensions": (),
    },
}

EXT_TO_CATEGORY: dict[str, str] = {
    ext: cat
    for cat, meta in FILE_CATEGORY_META.items()
    for ext in meta["extensions"]
}

SCHEDULER_FILE: Path = _resolve_path(
    os.getenv("SCHEDULER_FILE", ""), "data/scheduler.json"
)
UPDATES_DIR: Path = _resolve_path(
    os.getenv("UPDATES_DIR", ""), "data/updates"
)
UPDATE_MANIFEST_URL: str = (
    os.getenv("UPDATE_MANIFEST_URL", DEFAULT_UPDATE_MANIFEST_URL).strip()
    or DEFAULT_UPDATE_MANIFEST_URL
)
UPDATE_MIRROR_PREFIX: str = os.getenv("UPDATE_MIRROR_PREFIX", "").strip()
UPDATE_AUTO_CHECK: bool = os.getenv("UPDATE_AUTO_CHECK", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)


def extract_extension(file_name: str) -> str:
    """Return lowercase extension without leading dot, ignoring dotfiles without basename."""
    name = (file_name or "").strip().lower()
    dot_idx = name.rfind(".")
    if dot_idx <= 0 or dot_idx >= len(name) - 1:
        return ""
    ext = name[dot_idx + 1 :]
    if not ext or len(ext) > 12 or "/" in ext:
        return ""
    return ext


def classify_extension(file_name: str) -> str:
    """Map a file name to one of FILE_CATEGORY_META keys."""
    ext = extract_extension(file_name)
    return EXT_TO_CATEGORY.get(ext, "other")


def normalize_path(path: str | None) -> str:
    """Normalize a cloud path to start with '/' and omit trailing '/' (except root '/')."""
    if not path:
        return "/"
    # Preserve leading/trailing spaces inside path segments (only strip CR/LF)
    cleaned = path.replace("\r", "").replace("\n", "").replace("\\", "/")
    if not cleaned.strip():
        return "/"
    cleaned = re.sub(r"/+", "/", cleaned)
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if len(cleaned) > 1 and cleaned.endswith("/"):
        cleaned = cleaned.rstrip("/")
    return cleaned or "/"


def get_parent_path(full_path: str) -> str:
    """Return normalized parent path for a normalized full_path ('' for root '/')."""
    norm = normalize_path(full_path)
    if norm == "/":
        return ""
    parent = posixpath.dirname(norm)
    return normalize_path(parent) if parent else "/"


def join_cloud_path(parent_dir: str, name: str) -> str:
    """Join a normalized cloud directory path and a child entry name."""
    parent = normalize_path(parent_dir)
    clean_name = name.strip("/")
    if parent == "/":
        return normalize_path("/" + clean_name)
    return normalize_path(f"{parent}/{clean_name}")


def escape_like(value: str) -> str:
    """Escape SQLite LIKE wildcards ('\\', '%', '_') using '\\' as escape character."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def build_alist_url(base_url: str, full_path: str) -> str:
    """Build a safe percent-encoded AList web URL for a cloud path."""
    norm = normalize_path(full_path)
    encoded = quote(norm, safe="/")
    return f"{base_url.rstrip('/')}{encoded}"


def normalize_modified_at(value: Any) -> str:
    """Normalize cloud timestamps (ISO, space-separated, unix epoch) into UTC ISO-8601."""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return ""
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, OverflowError, ValueError):
            return ""

    raw = str(value).strip()
    if not raw:
        return ""

    # Handle numeric string timestamp
    if raw.isdigit():
        return normalize_modified_at(int(raw))

    candidate = raw.replace(" ", "T")
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"

    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y/%m/%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(candidate, fmt)
                break
            except ValueError:
                continue
        else:
            return ""

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize Excel/WPS CSV formula injection for text values."""
    text = "" if value is None else str(value)
    if not text:
        return ""
    stripped = text.lstrip(" ")
    if text[0] in ("\t", "\r") or (stripped and stripped[0] in ("=", "+", "-", "@")):
        return "'" + text
    return text


def load_accounts_config(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load accounts.json into a dict keyed by account_tag."""
    target = path or ACCOUNTS_FILE
    if not target.exists():
        return {}

    raw = json.loads(target.read_text(encoding="utf-8"))
    items: list[dict[str, Any]]
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = []
        for key, val in raw.items():
            entry = dict(val)
            entry.setdefault("tag", key)
            items.append(entry)
    else:
        return {}

    accounts: dict[str, dict[str, Any]] = {}
    for item in items:
        tag = str(item.get("tag", "")).strip()
        if not tag:
            continue
        root_path = normalize_path(str(item.get("root_path", f"/{tag}")))
        excludes = [
            normalize_path(p)
            for p in item.get("exclude_paths", [])
            if isinstance(p, str) and p.strip()
        ]
        accounts[tag] = {
            "tag": tag,
            "platform": str(item.get("platform", "other")).strip() or "other",
            "display_name": str(item.get("display_name", tag)).strip() or tag,
            "root_path": root_path,
            "enabled": bool(item.get("enabled", True)),
            "max_depth": int(item.get("max_depth", 16)),
            "exclude_paths": excludes,
        }
    return accounts


def save_accounts_config(
    accounts: dict[str, dict[str, Any]], path: Path | None = None
) -> Path:
    """Atomically persist accounts dict as a clean JSON array in accounts.json."""
    target = path or ACCOUNTS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = []
    for tag, cfg in accounts.items():
        clean_tag = str(cfg.get("tag", tag)).strip()
        if not clean_tag:
            continue
        excludes = [
            normalize_path(p)
            for p in cfg.get("exclude_paths", [])
            if isinstance(p, str) and p.strip()
        ]
        payload.append(
            {
                "tag": clean_tag,
                "platform": str(cfg.get("platform", "other")).strip() or "other",
                "display_name": str(cfg.get("display_name", clean_tag)).strip() or clean_tag,
                "root_path": normalize_path(str(cfg.get("root_path", f"/{clean_tag}"))),
                "enabled": bool(cfg.get("enabled", True)),
                "max_depth": max(1, min(int(cfg.get("max_depth", 16)), 64)),
                "exclude_paths": excludes,
            }
        )
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(target)
    return target


def update_env_file(updates: dict[str, str], env_path: Path | None = None) -> Path:
    """Update or append KEY=VALUE lines in .env while preserving unrelated lines/comments."""
    target = env_path or ENV_FILE
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.exists():
        lines = target.read_text(encoding="utf-8").splitlines()
    elif (RESOURCE_DIR / ".env.example").exists() and target == ENV_FILE:
        lines = (RESOURCE_DIR / ".env.example").read_text(encoding="utf-8").splitlines()
    else:
        lines = []

    sanitized: dict[str, str] = {}
    for k, v in updates.items():
        key = k.strip()
        val = str(v).replace("\r", "").replace("\n", "")
        sanitized[key] = val

    remaining = dict(sanitized)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={remaining.pop(key)}")
                continue
        new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key}={val}")

    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tmp_path.replace(target)
    return target


def infer_platform_from_hint(text: str) -> str:
    """Infer cloud platform identifier from AList driver name or mount path."""
    lower = (text or "").lower()
    if any(k in lower for k in ("baidu", "百度")):
        return "baidu"
    if any(k in lower for k in ("aliyun", "alipan", "阿里")):
        return "aliyun"
    if any(k in lower for k in ("quark", "夸克")):
        return "quark"
    if any(k in lower for k in ("115",)):
        return "115"
    if any(k in lower for k in ("onedrive", "sharepoint")):
        return "onedrive"
    if any(k in lower for k in ("google", "gdrive")):
        return "gdrive"
    if any(k in lower for k in ("uc", "ucdrive")):
        return "uc"
    if any(k in lower for k in ("123", "pan123")):
        return "123pan"
    if any(k in lower for k in ("pikpak",)):
        return "pikpak"
    return "other"


def suggest_account_tag(mount_path: str, existing_tags: set[str] | None = None) -> str:
    """Generate a safe account_tag from a mount_path (e.g. '/baidu_main' -> 'baidu_main')."""
    norm = normalize_path(mount_path).strip("/")
    base = re.sub(r"[^a-zA-Z0-9_-]+", "_", norm).strip("_").lower()
    if not base:
        base = "drive"
    base = base[:48]
    existing = existing_tags or set()
    if base not in existing:
        return base
    idx = 2
    while f"{base}_{idx}" in existing:
        idx += 1
    return f"{base}_{idx}"

