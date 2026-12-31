"""Populate local SQLite database with rich mock multi-cloud metadata for UI preview."""

from __future__ import annotations

import argparse
from pathlib import Path

from core.config import DB_PATH, get_parent_path, normalize_path, utc_now_iso
from core.db import connect_db, init_db, update_account_state, update_scan_job

DEMO_ENTRIES: list[tuple[str, str, str, str, int, int, str]] = [
    # (platform, account_tag, file_name, full_path, is_dir, size, modified_at)
    # --- 百度网盘：baidu_main ---
    ("baidu", "baidu_main", "工作文档", "/baidu_main/工作文档", 1, 0, "2026-12-20T09:00:00Z"),
    ("baidu", "baidu_main", "工作文档归档", "/baidu_main/工作文档归档", 1, 0, "2026-10-05T08:30:00Z"),
    ("baidu", "baidu_main", "媒体素材", "/baidu_main/媒体素材", 1, 0, "2026-12-18T14:20:00Z"),
    ("baidu", "baidu_main", "100%_report", "/baidu_main/100%_report", 1, 0, "2026-12-10T11:00:00Z"),
    ("baidu", "baidu_main", "v1_draft", "/baidu_main/v1_draft", 1, 0, "2026-11-12T10:00:00Z"),
    ("baidu", "baidu_main", "v1Xdraft", "/baidu_main/v1Xdraft", 1, 0, "2026-11-12T10:00:00Z"),
    ("baidu", "baidu_main", "C++ #1 100% 笔记.pdf", "/baidu_main/C++ #1 100% 笔记.pdf", 0, 4 * 1024 * 1024, "2026-12-25T16:40:00Z"),
    ("baidu", "baidu_main", "2026Q4工作周报.pdf", "/baidu_main/工作文档/2026Q4工作周报.pdf", 0, 3 * 1024 * 1024, "2026-12-26T10:15:00Z"),
    ("baidu", "baidu_main", "项目架构设计_v2.pptx", "/baidu_main/工作文档/项目架构设计_v2.pptx", 0, 28 * 1024 * 1024, "2026-12-22T09:00:00Z"),
    ("baidu", "baidu_main", "年度财务汇总.xlsx", "/baidu_main/工作文档/年度财务汇总.xlsx", 0, 18 * 1024 * 1024, "2026-12-20T12:00:00Z"),
    ("baidu", "baidu_main", "子项目A", "/baidu_main/工作文档/子项目A", 1, 0, "2026-12-19T08:00:00Z"),
    ("baidu", "baidu_main", "接口契约.md", "/baidu_main/工作文档/子项目A/接口契约.md", 0, 128 * 1024, "2026-12-19T08:00:00Z"),
    ("baidu", "baidu_main", "2025旧周报.pdf", "/baidu_main/工作文档归档/2025旧周报.pdf", 0, 2 * 1024 * 1024, "2025-12-28T09:00:00Z"),
    ("baidu", "baidu_main", "2026_发布会母带.mp4", "/baidu_main/媒体素材/2026_发布会母带.mp4", 0, 1850 * 1024 * 1024, "2026-11-15T18:00:00Z"),
    ("baidu", "baidu_main", "dataset_v3.tar.gz", "/baidu_main/媒体素材/dataset_v3.tar.gz", 0, 420 * 1024 * 1024, "2026-10-12T06:00:00Z"),
    ("baidu", "baidu_main", "final.pdf", "/baidu_main/100%_report/final.pdf", 0, 6 * 1024 * 1024, "2026-12-10T11:05:00Z"),
    ("baidu", "baidu_main", "spec.md", "/baidu_main/v1_draft/spec.md", 0, 512 * 1024, "2026-11-12T10:10:00Z"),
    ("baidu", "baidu_main", "spec.md", "/baidu_main/v1Xdraft/spec.md", 0, 512 * 1024, "2026-11-12T10:15:00Z"),
    ("baidu", "baidu_main", "=SUM(1,1)_模板.csv", "/baidu_main/工作文档/=SUM(1,1)_模板.csv", 0, 2500 * 1024, "2026-12-01T08:00:00Z"),
    ("baidu", "baidu_main", "历史扫描件.pdf", "/baidu_main/工作文档归档/历史扫描件.pdf", 0, 35 * 1024 * 1024, ""),
    ("baidu", "baidu_main", ".DS_Store", "/baidu_main/.DS_Store", 0, 12 * 1024, "2026-12-01T00:00:00Z"),

    # --- 阿里云盘：aliyun_work ---
    ("aliyun", "aliyun_work", "同步盘", "/aliyun_work/同步盘", 1, 0, "2026-12-27T10:00:00Z"),
    ("aliyun", "aliyun_work", "视频备份", "/aliyun_work/视频备份", 1, 0, "2026-12-24T15:00:00Z"),
    ("aliyun", "aliyun_work", "研发资料", "/aliyun_work/研发资料", 1, 0, "2026-12-21T09:00:00Z"),
    ("aliyun", "aliyun_work", "年度财务汇总.xlsx", "/aliyun_work/同步盘/年度财务汇总.xlsx", 0, 18 * 1024 * 1024, "2026-12-20T12:00:00Z"),
    ("aliyun", "aliyun_work", "项目架构设计_v2.pptx", "/aliyun_work/同步盘/项目架构设计_v2.pptx", 0, 28 * 1024 * 1024, "2026-12-26T15:30:00Z"),
    ("aliyun", "aliyun_work", "2026_发布会母带.mp4", "/aliyun_work/视频备份/2026_发布会母带.mp4", 0, 1850 * 1024 * 1024, "2026-12-24T15:00:00Z"),
    ("aliyun", "aliyun_work", "dataset_v3.tar.gz", "/aliyun_work/研发资料/dataset_v3.tar.gz", 0, 420 * 1024 * 1024, "2026-12-18T09:45:00Z"),
    ("aliyun", "aliyun_work", "=SUM(1,1)_模板.csv", "/aliyun_work/同步盘/=SUM(1,1)_模板.csv", 0, 2500 * 1024, "2026-11-10T08:00:00Z"),
    ("aliyun", "aliyun_work", "历史扫描件.pdf", "/aliyun_work/同步盘/历史扫描件.pdf", 0, 35 * 1024 * 1024, ""),
    ("aliyun", "aliyun_work", ".DS_Store", "/aliyun_work/.DS_Store", 0, 12 * 1024, "2026-12-01T00:00:00Z"),

    # --- 夸克网盘：quark_archive ---
    ("quark", "quark_archive", "冷备归档", "/quark_archive/冷备归档", 1, 0, "2026-12-15T20:00:00Z"),
    ("quark", "quark_archive", "学习资料", "/quark_archive/学习资料", 1, 0, "2026-12-10T14:00:00Z"),
    ("quark", "quark_archive", "副本A", "/quark_archive/学习资料/副本A", 1, 0, "2026-11-20T10:00:00Z"),
    ("quark", "quark_archive", "副本B", "/quark_archive/学习资料/副本B", 1, 0, "2026-12-08T10:00:00Z"),
    ("quark", "quark_archive", "dataset_v3.tar.gz", "/quark_archive/冷备归档/dataset_v3.tar.gz", 0, 420 * 1024 * 1024, "2026-09-01T04:00:00Z"),
    ("quark", "quark_archive", "系统设计实战课程.zip", "/quark_archive/学习资料/副本A/系统设计实战课程.zip", 0, 260 * 1024 * 1024, "2026-11-20T10:00:00Z"),
    ("quark", "quark_archive", "系统设计实战课程.zip", "/quark_archive/学习资料/副本B/系统设计实战课程.zip", 0, 260 * 1024 * 1024, "2026-12-08T10:00:00Z"),
    ("quark", "quark_archive", "Rust编程指南.epub", "/quark_archive/学习资料/Rust编程指南.epub", 0, 14 * 1024 * 1024, "2026-12-05T13:00:00Z"),
]


def seed_demo(db_path: Path) -> int:
    init_db(db_path)
    now_iso = utc_now_iso()

    conn = connect_db(db_path)
    try:
        conn.execute("DELETE FROM files_index")
        conn.execute("DELETE FROM scan_queue")
        conn.execute("DELETE FROM account_state")
        conn.execute("DELETE FROM scan_jobs")

        rows = []
        for platform, tag, name, raw_path, is_dir, size, mod in DEMO_ENTRIES:
            full_path = normalize_path(raw_path)
            parent_path = get_parent_path(full_path)
            rows.append(
                (platform, tag, name, parent_path, full_path, is_dir, size, mod, now_iso)
            )

        conn.executemany(
            """
            INSERT INTO files_index
                (platform, account_tag, file_name, parent_path, full_path,
                 is_dir, size, modified_at, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

        for tag, root, dirs_cnt in (
            ("baidu_main", "/baidu_main", 8),
            ("aliyun_work", "/aliyun_work", 4),
            ("quark_archive", "/quark_archive", 5),
        ):
            update_account_state(
                conn, tag, cooldown_until=0.0, health_status="ok", last_error=""
            )
            update_scan_job(
                conn,
                tag,
                status="idle",
                mode="demo_seed",
                target_path=root,
                started_at=now_iso,
                finished_at=now_iso,
                scanned_dirs=dirs_cnt,
                last_message=f"Demo data seeded ({dirs_cnt} directories)",
            )

        conn.commit()
        return len(rows)
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed local SQLite DB with demo cloud metadata.")
    parser.add_argument("--db", default=str(DB_PATH), help="Path to SQLite database file")
    args = parser.parse_args()

    target = Path(args.db)
    count = seed_demo(target)
    print(f"Seeded {count} demo entries into {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
