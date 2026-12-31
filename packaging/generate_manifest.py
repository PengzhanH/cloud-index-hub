"""Generate release/latest.json with exact SHA-256 and GitHub Releases download URL."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.config import utc_now_iso
from core.updater import compute_sha256
from core.version import APP_VERSION, GITHUB_OWNER, GITHUB_REPO


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate latest.json for GitHub Releases")
    parser.add_argument(
        "--installer",
        default="",
        help="Path to compiled setup EXE (default: release/CloudIndexHub-Setup-v<APP_VERSION>.exe)",
    )
    parser.add_argument(
        "--notes",
        default="",
        help="Release notes text (optional)",
    )
    parser.add_argument(
        "--out",
        default=str(ROOT_DIR / "release" / "latest.json"),
        help="Output manifest JSON path",
    )
    args = parser.parse_args()

    installer_path = (
        Path(args.installer)
        if args.installer
        else ROOT_DIR / "release" / f"CloudIndexHub-Setup-v{APP_VERSION}.exe"
    )
    if not installer_path.exists():
        print(f"Installer not found: {installer_path}", file=sys.stderr)
        return 1

    filename = installer_path.name
    sha256 = compute_sha256(installer_path)
    size_bytes = installer_path.stat().st_size
    download_url = (
        f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/download/"
        f"v{APP_VERSION}/{filename}"
    )
    notes = args.notes.strip() or (
        f"Cloud Index Hub v{APP_VERSION}\n"
        "- 支持应用内检测更新、SHA-256 校验下载与一键静默覆盖升级\n"
        "- 兼容自定义更新清单地址与 GitHub 加速镜像"
    )

    manifest = {
        "version": APP_VERSION,
        "published_at": utc_now_iso(),
        "release_notes": notes,
        "filename": filename,
        "download_url": download_url,
        "size_bytes": size_bytes,
        "sha256": sha256,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Generated {out_path} (version={APP_VERSION}, size={size_bytes}, sha256={sha256[:16]}...)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
