"""Single source of truth for Cloud Index Hub version and default update source."""

from __future__ import annotations

APP_NAME: str = "Cloud Index Hub"
APP_VERSION: str = "2.2.0"

GITHUB_OWNER: str = "PengzhanH"
GITHUB_REPO: str = "cloud-index-hub"
GITHUB_REPO_URL: str = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"

DEFAULT_UPDATE_MANIFEST_URL: str = (
    f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest/download/latest.json"
)
