"""SQLite storage, FTS5 trigram search, tree queries, and duplicate analysis."""

from __future__ import annotations

import csv
import io
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Sequence

from core.config import (
    FILE_CATEGORY_META,
    NOISE_FILENAMES,
    build_alist_url,
    classify_extension,
    escape_like,
    extract_extension,
    get_parent_path,
    join_cloud_path,
    normalize_modified_at,
    normalize_path,
    sanitize_csv_cell,
    utc_now_iso,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files_index (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    account_tag TEXT NOT NULL,
    file_name TEXT NOT NULL,
    parent_path TEXT NOT NULL,
    full_path TEXT NOT NULL UNIQUE,
    is_dir INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    modified_at TEXT DEFAULT '',
    indexed_at TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_files_tree
    ON files_index (account_tag, parent_path, is_dir DESC, file_name ASC);
CREATE INDEX IF NOT EXISTS idx_files_platform_account
    ON files_index (platform, account_tag);
CREATE INDEX IF NOT EXISTS idx_files_dup
    ON files_index (is_dir, file_name, size);

CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
    file_name,
    full_path,
    content='files_index',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS files_index_ai AFTER INSERT ON files_index BEGIN
    INSERT INTO files_fts(rowid, file_name, full_path)
    VALUES (new.id, new.file_name, new.full_path);
END;

CREATE TRIGGER IF NOT EXISTS files_index_ad AFTER DELETE ON files_index BEGIN
    INSERT INTO files_fts(files_fts, rowid, file_name, full_path)
    VALUES ('delete', old.id, old.file_name, old.full_path);
END;

CREATE TRIGGER IF NOT EXISTS files_index_au AFTER UPDATE ON files_index BEGIN
    INSERT INTO files_fts(files_fts, rowid, file_name, full_path)
    VALUES ('delete', old.id, old.file_name, old.full_path);
    INSERT INTO files_fts(rowid, file_name, full_path)
    VALUES (new.id, new.file_name, new.full_path);
END;

CREATE TABLE IF NOT EXISTS scan_queue (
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

CREATE INDEX IF NOT EXISTS idx_scan_queue_lookup
    ON scan_queue (account_tag, status, next_retry_at);

CREATE TABLE IF NOT EXISTS account_state (
    account_tag TEXT PRIMARY KEY,
    cooldown_until REAL NOT NULL DEFAULT 0,
    health_status TEXT NOT NULL DEFAULT 'ok',
    last_error TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS scan_jobs (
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


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    return conn


SCHEMA_VERSION = 1

# Ordered list of (target_version, migration_fn) for safe forward-only schema upgrades
MIGRATIONS: list[tuple[int, Any]] = []


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """Apply pending SQLite schema migrations tracked via PRAGMA user_version."""
    cur_ver = int(conn.execute("PRAGMA user_version;").fetchone()[0] or 0)
    if cur_ver == 0:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        return
    for target_ver, fn in MIGRATIONS:
        if cur_ver < target_ver:
            fn(conn)
            conn.execute(f"PRAGMA user_version = {int(target_ver)};")
            cur_ver = target_ver
    if cur_ver < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")


def init_db(db_path: Path) -> None:
    conn = connect_db(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        _apply_migrations(conn)
        conn.commit()
    finally:
        conn.close()


def recover_stale_tasks(db_path: Path) -> dict[str, int]:
    """Reset stale 'running' queue items and jobs left behind by an abrupt crash."""
    conn = connect_db(db_path)
    try:
        now_iso = utc_now_iso()
        q_cur = conn.execute(
            """
            UPDATE scan_queue
            SET status = 'pending', updated_at = ?
            WHERE status = 'running'
            """,
            (now_iso,),
        )
        j_cur = conn.execute(
            """
            UPDATE scan_jobs
            SET status = 'interrupted',
                finished_at = ?,
                last_message = CASE
                    WHEN last_message = '' THEN 'Recovered from unexpected process stop'
                    ELSE last_message
                END
            WHERE status = 'running'
            """,
            (now_iso,),
        )
        conn.commit()
        return {
            "recovered_queue": q_cur.rowcount,
            "recovered_jobs": j_cur.rowcount,
        }
    finally:
        conn.close()


def build_fts_query(raw_q: str) -> tuple[bool, list[str], str]:
    """Prepare search tokens and choose FTS5 trigram vs LIKE fallback.

    Returns (use_fts, tokens, fts_match_expr).
    """
    cleaned = (raw_q or "").replace("\x00", "").strip()
    if not cleaned:
        return False, [], ""
    tokens = [tok for tok in cleaned.split() if tok]
    if not tokens:
        return False, [], ""

    if all(len(tok) >= 3 for tok in tokens):
        quoted = ['"' + tok.replace('"', '""') + '"' for tok in tokens]
        return True, tokens, " ".join(quoted)
    return False, tokens, ""


def _parse_iso_ts(modified_at: str) -> float | None:
    norm = normalize_modified_at(modified_at)
    if not norm:
        return None
    try:
        dt = datetime.fromisoformat(norm.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


def annotate_copies_with_retention(copies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Annotate duplicate copies with age_rank and retention_hint (advisory)."""
    parsed: list[tuple[int, float | None]] = [
        (idx, _parse_iso_ts(str(copy.get("modified_at", ""))))
        for idx, copy in enumerate(copies)
    ]
    valid_timestamps = sorted({ts for _, ts in parsed if ts is not None}, reverse=True)

    if not valid_timestamps:
        result = []
        for copy in copies:
            item = dict(copy)
            item["age_rank"] = None
            item["retention_hint"] = "unknown"
            result.append(item)
        return result

    rank_by_ts = {ts: rank + 1 for rank, ts in enumerate(valid_timestamps)}
    latest_ts = valid_timestamps[0]

    result = []
    for idx, ts in parsed:
        item = dict(copies[idx])
        if ts is None:
            item["age_rank"] = None
            item["retention_hint"] = "unknown"
        elif ts == latest_ts:
            item["age_rank"] = 1
            item["retention_hint"] = "keep_latest"
        else:
            item["age_rank"] = rank_by_ts[ts]
            item["retention_hint"] = "review_candidate"
        result.append(item)
    return result


# ---------------------------------------------------------------------------
# Read Queries
# ---------------------------------------------------------------------------


def get_accounts_overview(
    db_path: Path,
    accounts_config: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    conn = connect_db(db_path)
    try:
        stats_rows = conn.execute(
            """
            SELECT
                account_tag,
                platform,
                COUNT(*) AS total_entries,
                SUM(CASE WHEN is_dir = 0 THEN 1 ELSE 0 END) AS file_count,
                SUM(CASE WHEN is_dir = 1 THEN 1 ELSE 0 END) AS dir_count,
                COALESCE(SUM(CASE WHEN is_dir = 0 THEN size ELSE 0 END), 0) AS total_size,
                COALESCE(MAX(indexed_at), '') AS last_indexed_at
            FROM files_index
            GROUP BY account_tag, platform
            """
        ).fetchall()
        stats_map = {row["account_tag"]: dict(row) for row in stats_rows}

        state_rows = conn.execute(
            "SELECT account_tag, cooldown_until, health_status, last_error FROM account_state"
        ).fetchall()
        state_map = {row["account_tag"]: dict(row) for row in state_rows}

        job_rows = conn.execute("SELECT * FROM scan_jobs").fetchall()
        job_map = {row["account_tag"]: dict(row) for row in job_rows}
    finally:
        conn.close()

    now_ts = time.time()
    all_tags = list(accounts_config.keys())
    for tag in stats_map:
        if tag not in accounts_config:
            all_tags.append(tag)

    accounts: list[dict[str, Any]] = []
    platforms_set: set[str] = set()

    for tag in all_tags:
        cfg = accounts_config.get(tag, {})
        stat = stats_map.get(tag, {})
        state = state_map.get(tag, {})
        job = job_map.get(tag, {})

        platform = str(cfg.get("platform") or stat.get("platform") or "other")
        platforms_set.add(platform)

        cooldown_until = float(state.get("cooldown_until", 0) or 0)
        cooldown_remaining = max(0, int(cooldown_until - now_ts))
        health_status = str(state.get("health_status") or "ok")
        if cooldown_remaining > 0 and health_status == "ok":
            health_status = "cooldown"
        elif cooldown_remaining == 0 and health_status == "cooldown":
            health_status = "ok"

        accounts.append(
            {
                "tag": tag,
                "platform": platform,
                "display_name": cfg.get("display_name", tag),
                "root_path": cfg.get("root_path", f"/{tag}"),
                "enabled": cfg.get("enabled", True),
                "configured": tag in accounts_config,
                "total_entries": int(stat.get("total_entries", 0) or 0),
                "file_count": int(stat.get("file_count", 0) or 0),
                "dir_count": int(stat.get("dir_count", 0) or 0),
                "total_size": int(stat.get("total_size", 0) or 0),
                "last_indexed_at": str(stat.get("last_indexed_at", "") or ""),
                "cooldown_until": cooldown_until,
                "cooldown_remaining": cooldown_remaining,
                "health_status": health_status,
                "last_error": str(state.get("last_error", "") or ""),
                "job_status": str(job.get("status", "idle") or "idle"),
                "job_message": str(job.get("last_message", "") or ""),
            }
        )

    return {
        "platforms": sorted(platforms_set),
        "accounts": accounts,
    }


def get_tree(
    db_path: Path,
    account_tag: str,
    path: str,
    alist_base_url: str,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    current_dir = normalize_path(path)
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)

    conn = connect_db(db_path)
    try:
        total = int(
            conn.execute(
                """
                SELECT COUNT(*)
                FROM files_index
                WHERE account_tag = ? AND parent_path = ?
                """,
                (account_tag, current_dir),
            ).fetchone()[0]
        )

        rows = conn.execute(
            """
            SELECT id, platform, account_tag, file_name, parent_path, full_path,
                   is_dir, size, modified_at, indexed_at
            FROM files_index
            WHERE account_tag = ? AND parent_path = ?
            ORDER BY is_dir DESC, file_name ASC
            LIMIT ? OFFSET ?
            """,
            (account_tag, current_dir, limit, offset),
        ).fetchall()
    finally:
        conn.close()

    items = []
    for row in rows:
        item = dict(row)
        item["is_dir"] = bool(item["is_dir"])
        item["alist_url"] = build_alist_url(alist_base_url, item["full_path"])
        items.append(item)

    return {
        "account_tag": account_tag,
        "current_dir": current_dir,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": (offset + len(items)) < total,
        "items": items,
    }


def _build_category_sql(category: str, col: str = "f.file_name") -> tuple[str, list[Any]]:
    cat = (category or "").strip().lower()
    if not cat or cat not in FILE_CATEGORY_META:
        return "", []
    if cat == "other":
        all_exts = [
            ext
            for key, meta in FILE_CATEGORY_META.items()
            if key != "other"
            for ext in meta["extensions"]
        ]
        parts = [f"(LOWER({col}) LIKE ? AND LOWER({col}) != ?)" for _ in all_exts]
        params_out: list[Any] = []
        for ext in all_exts:
            params_out.extend([f"%.{ext}", f".{ext}"])
        return f"NOT ({' OR '.join(parts)})", params_out

    exts = FILE_CATEGORY_META[cat]["extensions"]
    parts = [f"(LOWER({col}) LIKE ? AND LOWER({col}) != ?)" for _ in exts]
    params_out = []
    for ext in exts:
        params_out.extend([f"%.{ext}", f".{ext}"])
    return f"({' OR '.join(parts)})", params_out


def search_files(
    db_path: Path,
    alist_base_url: str,
    q: str = "",
    platform: str = "",
    account_tag: str = "",
    path_prefix: str = "",
    entry_type: str = "",
    category: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    limit = max(1, min(limit, 500))
    offset = max(0, offset)

    where_clauses: list[str] = []
    params: list[Any] = []

    if platform.strip():
        where_clauses.append("f.platform = ?")
        params.append(platform.strip())

    if account_tag.strip():
        where_clauses.append("f.account_tag = ?")
        params.append(account_tag.strip())

    entry_norm = entry_type.strip().lower()
    if entry_norm in ("dir", "folder", "1"):
        where_clauses.append("f.is_dir = 1")
    elif entry_norm in ("file", "0"):
        where_clauses.append("f.is_dir = 0")

    cat_norm = category.strip().lower()
    if cat_norm and cat_norm in FILE_CATEGORY_META:
        where_clauses.append("f.is_dir = 0")
        cat_sql, cat_params = _build_category_sql(cat_norm, col="f.file_name")
        if cat_sql:
            where_clauses.append(cat_sql)
            params.extend(cat_params)

    if path_prefix.strip():
        norm_prefix = normalize_path(path_prefix)
        if norm_prefix != "/":
            escaped_prefix = escape_like(norm_prefix)
            where_clauses.append(r"(f.full_path = ? OR f.full_path LIKE ? ESCAPE '\')")
            params.append(norm_prefix)
            params.append(f"{escaped_prefix}/%")

    use_fts, tokens, fts_expr = build_fts_query(q)

    def _run_like_query(conn: sqlite3.Connection) -> tuple[int, list[sqlite3.Row]]:
        like_clauses = list(where_clauses)
        like_params = list(params)
        for tok in tokens:
            pat = f"%{escape_like(tok)}%"
            like_clauses.append(
                r"(f.file_name LIKE ? ESCAPE '\' OR f.full_path LIKE ? ESCAPE '\')"
            )
            like_params.extend([pat, pat])

        where_sql = ("WHERE " + " AND ".join(like_clauses)) if like_clauses else ""
        total_cnt = int(
            conn.execute(
                f"SELECT COUNT(*) FROM files_index f {where_sql}",
                like_params,
            ).fetchone()[0]
        )
        rows_res = conn.execute(
            f"""
            SELECT f.id, f.platform, f.account_tag, f.file_name, f.parent_path,
                   f.full_path, f.is_dir, f.size, f.modified_at, f.indexed_at
            FROM files_index f
            {where_sql}
            ORDER BY f.is_dir DESC, f.file_name ASC
            LIMIT ? OFFSET ?
            """,
            like_params + [limit, offset],
        ).fetchall()
        return total_cnt, rows_res

    conn = connect_db(db_path)
    try:
        if use_fts and fts_expr:
            fts_clauses = ["files_fts MATCH ?"] + where_clauses
            fts_params: list[Any] = [fts_expr] + params
            where_sql = "WHERE " + " AND ".join(fts_clauses)
            try:
                total = int(
                    conn.execute(
                        f"""
                        SELECT COUNT(*)
                        FROM files_fts
                        JOIN files_index f ON f.id = files_fts.rowid
                        {where_sql}
                        """,
                        fts_params,
                    ).fetchone()[0]
                )
                rows = conn.execute(
                    f"""
                    SELECT f.id, f.platform, f.account_tag, f.file_name, f.parent_path,
                           f.full_path, f.is_dir, f.size, f.modified_at, f.indexed_at
                    FROM files_fts
                    JOIN files_index f ON f.id = files_fts.rowid
                    {where_sql}
                    ORDER BY bm25(files_fts) ASC, f.is_dir DESC, f.file_name ASC
                    LIMIT ? OFFSET ?
                    """,
                    fts_params + [limit, offset],
                ).fetchall()
            except sqlite3.OperationalError:
                total, rows = _run_like_query(conn)
        else:
            total, rows = _run_like_query(conn)
    finally:
        conn.close()

    items = []
    for row in rows:
        item = dict(row)
        item["is_dir"] = bool(item["is_dir"])
        item["category"] = "dir" if item["is_dir"] else classify_extension(item["file_name"])
        item["alist_url"] = build_alist_url(alist_base_url, item["full_path"])
        items.append(item)

    return {
        "q": q,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": (offset + len(items)) < total,
        "items": items,
    }


def get_storage_analytics(
    db_path: Path,
    accounts_config: dict[str, dict[str, Any]],
    alist_base_url: str,
    platform: str = "",
    account_tag: str = "",
    category: str = "",
    top_limit: int = 50,
) -> dict[str, Any]:
    """Compute per-account capacity, file-category breakdown, and largest-file leaderboard."""
    top_limit = max(1, min(top_limit, 200))
    where_clauses = ["is_dir = 0"]
    params: list[Any] = []

    if platform.strip():
        where_clauses.append("platform = ?")
        params.append(platform.strip())
    if account_tag.strip():
        where_clauses.append("account_tag = ?")
        params.append(account_tag.strip())

    where_sql = " AND ".join(where_clauses)

    cat_stats: dict[str, dict[str, Any]] = {
        key: {"category": key, "label": meta["label"], "file_count": 0, "total_size": 0}
        for key, meta in FILE_CATEGORY_META.items()
    }
    ext_stats: dict[str, dict[str, Any]] = {}
    acc_stats: dict[str, dict[str, Any]] = {}

    total_files = 0
    total_size = 0

    conn = connect_db(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT platform, account_tag, file_name, size
            FROM files_index
            WHERE {where_sql}
            """,
            params,
        ).fetchall()

        for row in rows:
            sz = int(row["size"] or 0)
            fname = str(row["file_name"] or "")
            tag = str(row["account_tag"])
            plat = str(row["platform"])

            total_files += 1
            total_size += sz

            cat = classify_extension(fname)
            cat_stats[cat]["file_count"] += 1
            cat_stats[cat]["total_size"] += sz

            ext = extract_extension(fname) or "(无后缀)"
            if ext not in ext_stats:
                ext_stats[ext] = {"ext": ext, "category": cat, "file_count": 0, "total_size": 0}
            ext_stats[ext]["file_count"] += 1
            ext_stats[ext]["total_size"] += sz

            if tag not in acc_stats:
                cfg = accounts_config.get(tag, {})
                acc_stats[tag] = {
                    "account_tag": tag,
                    "platform": plat,
                    "display_name": cfg.get("display_name", tag),
                    "file_count": 0,
                    "total_size": 0,
                }
            acc_stats[tag]["file_count"] += 1
            acc_stats[tag]["total_size"] += sz

        # Largest files leaderboard (supports optional category filter too)
        top_clauses = list(where_clauses)
        top_params = list(params)
        cat_norm = category.strip().lower()
        if cat_norm and cat_norm in FILE_CATEGORY_META:
            cat_sql, cat_params = _build_category_sql(cat_norm, col="file_name")
            if cat_sql:
                top_clauses.append(cat_sql)
                top_params.extend(cat_params)

        top_rows = conn.execute(
            f"""
            SELECT id, platform, account_tag, file_name, parent_path, full_path,
                   size, modified_at, indexed_at
            FROM files_index
            WHERE {' AND '.join(top_clauses)}
            ORDER BY size DESC, file_name ASC
            LIMIT ?
            """,
            top_params + [top_limit],
        ).fetchall()
    finally:
        conn.close()

    by_category = []
    for item in cat_stats.values():
        pct = round((item["total_size"] / total_size) * 100, 2) if total_size > 0 else 0.0
        item["share_pct"] = pct
        by_category.append(item)
    by_category.sort(key=lambda x: (-x["total_size"], -x["file_count"]))

    by_account = []
    for item in acc_stats.values():
        pct = round((item["total_size"] / total_size) * 100, 2) if total_size > 0 else 0.0
        item["share_pct"] = pct
        by_account.append(item)
    by_account.sort(key=lambda x: (-x["total_size"], -x["file_count"]))

    top_extensions = sorted(
        ext_stats.values(), key=lambda x: (-x["total_size"], -x["file_count"])
    )[:12]

    largest_files = []
    for rank, row in enumerate(top_rows, start=1):
        entry = dict(row)
        entry["rank"] = rank
        entry["category"] = classify_extension(entry["file_name"])
        entry["alist_url"] = build_alist_url(alist_base_url, entry["full_path"])
        largest_files.append(entry)

    return {
        "summary": {
            "total_files": total_files,
            "total_size": total_size,
            "account_count": len(by_account),
        },
        "by_category": by_category,
        "by_account": by_account,
        "top_extensions": top_extensions,
        "largest_files": largest_files,
    }


def get_duplicates(
    db_path: Path,
    alist_base_url: str,
    min_size: int = 1024 * 1024,
    platform: str = "",
    q: str = "",
    scope: str = "cross_account",
    exclude_noise: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    min_size = max(0, min_size)
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    scope_norm = "all" if scope.strip().lower() == "all" else "cross_account"

    where_clauses = ["is_dir = 0", "size > 0", "size >= ?"]
    params: list[Any] = [min_size]

    if platform.strip():
        where_clauses.append("platform = ?")
        params.append(platform.strip())

    if q.strip():
        for tok in q.strip().split():
            pat = f"%{escape_like(tok)}%"
            where_clauses.append(
                r"(file_name LIKE ? ESCAPE '\' OR full_path LIKE ? ESCAPE '\')"
            )
            params.extend([pat, pat])

    if exclude_noise:
        placeholders = ",".join("?" for _ in NOISE_FILENAMES)
        where_clauses.append(f"LOWER(file_name) NOT IN ({placeholders})")
        params.extend(sorted(NOISE_FILENAMES))

    where_sql = " AND ".join(where_clauses)
    having_sql = (
        "COUNT(*) >= 2" if scope_norm == "all" else "COUNT(DISTINCT account_tag) >= 2"
    )

    conn = connect_db(db_path)
    try:
        total_groups = int(
            conn.execute(
                f"""
                SELECT COUNT(*) FROM (
                    SELECT file_name, size
                    FROM files_index
                    WHERE {where_sql}
                    GROUP BY file_name, size
                    HAVING {having_sql}
                )
                """,
                params,
            ).fetchone()[0]
        )

        group_rows = conn.execute(
            f"""
            SELECT
                file_name,
                size,
                COUNT(*) AS copy_count,
                COUNT(DISTINCT account_tag) AS account_count,
                (COUNT(*) - 1) * size AS redundant_bytes
            FROM files_index
            WHERE {where_sql}
            GROUP BY file_name, size
            HAVING {having_sql}
            ORDER BY redundant_bytes DESC, size DESC, file_name ASC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()

        groups: list[dict[str, Any]] = []
        if group_rows:
            copies_by_key: dict[tuple[str, int], list[dict[str, Any]]] = {}
            # Chunk pair lookups to stay safely below SQLite's variable limit (999)
            chunk_size = 100
            for idx in range(0, len(group_rows), chunk_size):
                chunk = group_rows[idx : idx + chunk_size]
                pair_clauses = []
                pair_params: list[Any] = list(params)
                for gr in chunk:
                    pair_clauses.append("(file_name = ? AND size = ?)")
                    pair_params.extend([gr["file_name"], gr["size"]])

                detail_rows = conn.execute(
                    f"""
                    SELECT id, platform, account_tag, file_name, parent_path, full_path,
                           size, modified_at, indexed_at
                    FROM files_index
                    WHERE {where_sql} AND ({' OR '.join(pair_clauses)})
                    ORDER BY modified_at DESC, account_tag ASC, full_path ASC
                    """,
                    pair_params,
                ).fetchall()

                for row in detail_rows:
                    copy = dict(row)
                    copy["alist_url"] = build_alist_url(alist_base_url, copy["full_path"])
                    key = (copy["file_name"], int(copy["size"]))
                    copies_by_key.setdefault(key, []).append(copy)

            for gr in group_rows:
                key = (gr["file_name"], int(gr["size"]))
                annotated = annotate_copies_with_retention(copies_by_key.get(key, []))
                groups.append(
                    {
                        "file_name": gr["file_name"],
                        "size": int(gr["size"]),
                        "copy_count": int(gr["copy_count"]),
                        "account_count": int(gr["account_count"]),
                        "redundant_bytes": int(gr["redundant_bytes"]),
                        "copies": annotated,
                    }
                )
    finally:
        conn.close()

    return {
        "scope": scope_norm,
        "min_size": min_size,
        "total_groups": total_groups,
        "limit": limit,
        "offset": offset,
        "has_more": (offset + len(groups)) < total_groups,
        "groups": groups,
    }


def iter_duplicates_csv(
    db_path: Path,
    alist_base_url: str,
    min_size: int = 1024 * 1024,
    platform: str = "",
    q: str = "",
    scope: str = "cross_account",
    exclude_noise: bool = False,
) -> Iterator[bytes]:
    """Stream duplicate file details as UTF-8 BOM CSV with formula-injection protection."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(
        [
            "file_name",
            "size_bytes",
            "copy_count",
            "account_count",
            "redundant_bytes",
            "platform",
            "account_tag",
            "full_path",
            "modified_at",
            "age_rank",
            "retention_hint",
            "alist_url",
        ]
    )
    yield ("\ufeff" + buf.getvalue()).encode("utf-8")

    offset = 0
    batch_size = 200
    while True:
        page = get_duplicates(
            db_path=db_path,
            alist_base_url=alist_base_url,
            min_size=min_size,
            platform=platform,
            q=q,
            scope=scope,
            exclude_noise=exclude_noise,
            limit=batch_size,
            offset=offset,
        )
        groups = page["groups"]
        if not groups:
            break

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        for g in groups:
            for copy in g["copies"]:
                writer.writerow(
                    [
                        sanitize_csv_cell(g["file_name"]),
                        g["size"],
                        g["copy_count"],
                        g["account_count"],
                        g["redundant_bytes"],
                        sanitize_csv_cell(copy["platform"]),
                        sanitize_csv_cell(copy["account_tag"]),
                        sanitize_csv_cell(copy["full_path"]),
                        sanitize_csv_cell(copy["modified_at"]),
                        "" if copy["age_rank"] is None else copy["age_rank"],
                        sanitize_csv_cell(copy["retention_hint"]),
                        sanitize_csv_cell(copy["alist_url"]),
                    ]
                )
        yield buf.getvalue().encode("utf-8")

        if not page["has_more"]:
            break
        offset += len(groups)


def get_scan_status(
    db_path: Path,
    accounts_config: dict[str, dict[str, Any]],
    running_accounts: set[str],
) -> dict[str, Any]:
    conn = connect_db(db_path)
    try:
        job_rows = conn.execute("SELECT * FROM scan_jobs").fetchall()
        job_map = {row["account_tag"]: dict(row) for row in job_rows}

        state_rows = conn.execute("SELECT * FROM account_state").fetchall()
        state_map = {row["account_tag"]: dict(row) for row in state_rows}

        queue_rows = conn.execute(
            """
            SELECT account_tag, status, COUNT(*) AS cnt
            FROM scan_queue
            GROUP BY account_tag, status
            """
        ).fetchall()
    finally:
        conn.close()

    queue_counts: dict[str, dict[str, int]] = {}
    for row in queue_rows:
        tag = row["account_tag"]
        queue_counts.setdefault(
            tag, {"pending": 0, "running": 0, "done": 0, "error": 0}
        )[row["status"]] = int(row["cnt"])

    now_ts = time.time()
    all_tags = sorted(
        set(accounts_config.keys())
        | set(job_map.keys())
        | set(state_map.keys())
        | set(queue_counts.keys())
        | set(running_accounts)
    )

    accounts_status: dict[str, Any] = {}
    for tag in all_tags:
        job = job_map.get(tag, {})
        state = state_map.get(tag, {})
        cooldown_until = float(state.get("cooldown_until", 0) or 0)
        cooldown_remaining = max(0, int(cooldown_until - now_ts))
        health_status = str(state.get("health_status") or "ok")
        if cooldown_remaining > 0 and health_status == "ok":
            health_status = "cooldown"
        elif cooldown_remaining == 0 and health_status == "cooldown":
            health_status = "ok"

        accounts_status[tag] = {
            "account_tag": tag,
            "is_running": tag in running_accounts,
            "status": str(job.get("status", "idle") or "idle"),
            "mode": str(job.get("mode", "") or ""),
            "target_path": str(job.get("target_path", "") or ""),
            "started_at": str(job.get("started_at", "") or ""),
            "finished_at": str(job.get("finished_at", "") or ""),
            "scanned_dirs": int(job.get("scanned_dirs", 0) or 0),
            "last_message": str(job.get("last_message", "") or ""),
            "queue": queue_counts.get(
                tag, {"pending": 0, "running": 0, "done": 0, "error": 0}
            ),
            "health_status": health_status,
            "cooldown_until": cooldown_until,
            "cooldown_remaining": cooldown_remaining,
            "last_error": str(state.get("last_error", "") or ""),
        }

    return {
        "running_accounts": sorted(running_accounts),
        "has_active_jobs": bool(running_accounts),
        "accounts": accounts_status,
    }


# ---------------------------------------------------------------------------
# Write Helpers for Scanner
# ---------------------------------------------------------------------------


def upsert_directory_entries(
    conn: sqlite3.Connection,
    platform: str,
    account_tag: str,
    parent_dir: str,
    entries: Sequence[dict[str, Any]],
    now_iso: str,
) -> list[tuple[str, bool]]:
    """Upsert direct children of parent_dir using ON CONFLICT DO UPDATE (never REPLACE).

    Returns list of (full_path, is_dir) for the upserted entries.
    """
    norm_parent = normalize_path(parent_dir)
    rows_to_upsert: list[tuple[Any, ...]] = []
    seen: list[tuple[str, bool]] = []

    for entry in entries:
        raw_name = str(entry.get("name", ""))
        if not raw_name.strip():
            continue
        name = raw_name.strip("/")
        if not name:
            continue
        is_dir = bool(entry.get("is_dir", False))
        full_path = join_cloud_path(norm_parent, name)
        size = 0 if is_dir else int(entry.get("size", 0) or 0)
        modified_at = normalize_modified_at(entry.get("modified", ""))

        rows_to_upsert.append(
            (
                platform,
                account_tag,
                name,
                norm_parent,
                full_path,
                1 if is_dir else 0,
                size,
                modified_at,
                now_iso,
            )
        )
        seen.append((full_path, is_dir))

    if rows_to_upsert:
        conn.executemany(
            """
            INSERT INTO files_index
                (platform, account_tag, file_name, parent_path, full_path,
                 is_dir, size, modified_at, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(full_path) DO UPDATE SET
                platform = excluded.platform,
                account_tag = excluded.account_tag,
                file_name = excluded.file_name,
                parent_path = excluded.parent_path,
                is_dir = excluded.is_dir,
                size = excluded.size,
                modified_at = excluded.modified_at,
                indexed_at = excluded.indexed_at
            """,
            rows_to_upsert,
        )
    return seen


def purge_missing_children(
    conn: sqlite3.Connection,
    account_tag: str,
    parent_dir: str,
    present_paths: set[str],
) -> int:
    """Remove direct children no longer present in AList, cascading removed subdirectories."""
    norm_parent = normalize_path(parent_dir)
    existing = conn.execute(
        """
        SELECT full_path, is_dir
        FROM files_index
        WHERE account_tag = ? AND parent_path = ?
        """,
        (account_tag, norm_parent),
    ).fetchall()

    deleted_count = 0
    for row in existing:
        child_path = row["full_path"]
        if child_path in present_paths:
            continue
        if int(row["is_dir"]) == 1:
            deleted_count += purge_subtree(conn, account_tag, child_path)
        else:
            cur = conn.execute(
                "DELETE FROM files_index WHERE account_tag = ? AND full_path = ?",
                (account_tag, child_path),
            )
            deleted_count += cur.rowcount
    return deleted_count


def purge_subtree(conn: sqlite3.Connection, account_tag: str, dir_path: str) -> int:
    """Delete a directory entry, all of its descendants, and matching queued tasks."""
    norm_dir = normalize_path(dir_path)
    if norm_dir == "/":
        cur = conn.execute(
            "DELETE FROM files_index WHERE account_tag = ?",
            (account_tag,),
        )
        conn.execute(
            "DELETE FROM scan_queue WHERE account_tag = ?",
            (account_tag,),
        )
        return cur.rowcount

    escaped = escape_like(norm_dir)
    cur = conn.execute(
        r"""
        DELETE FROM files_index
        WHERE account_tag = ?
          AND (full_path = ? OR full_path LIKE ? ESCAPE '\')
        """,
        (account_tag, norm_dir, f"{escaped}/%"),
    )
    conn.execute(
        r"""
        DELETE FROM scan_queue
        WHERE account_tag = ?
          AND (dir_path = ? OR dir_path LIKE ? ESCAPE '\')
        """,
        (account_tag, norm_dir, f"{escaped}/%"),
    )
    return cur.rowcount


def enqueue_dir(
    conn: sqlite3.Connection,
    account_tag: str,
    dir_path: str,
    reset: bool = False,
    now_iso: str | None = None,
) -> None:
    norm_dir = normalize_path(dir_path)
    ts = now_iso or utc_now_iso()
    if reset:
        conn.execute(
            """
            INSERT INTO scan_queue
                (account_tag, dir_path, status, retries, next_retry_at, last_error, updated_at)
            VALUES (?, ?, 'pending', 0, 0, '', ?)
            ON CONFLICT(account_tag, dir_path) DO UPDATE SET
                status = 'pending',
                retries = 0,
                next_retry_at = 0,
                last_error = '',
                updated_at = excluded.updated_at
            """,
            (account_tag, norm_dir, ts),
        )
    else:
        conn.execute(
            """
            INSERT INTO scan_queue
                (account_tag, dir_path, status, retries, next_retry_at, last_error, updated_at)
            VALUES (?, ?, 'pending', 0, 0, '', ?)
            ON CONFLICT(account_tag, dir_path) DO NOTHING
            """,
            (account_tag, norm_dir, ts),
        )


def reset_subtree_for_rescan(
    conn: sqlite3.Connection,
    account_tag: str,
    target_path: str,
    now_iso: str | None = None,
) -> None:
    """Reset target_path and its known queued descendants to pending for incremental rescan."""
    norm_target = normalize_path(target_path)
    escaped = escape_like(norm_target)
    ts = now_iso or utc_now_iso()

    enqueue_dir(conn, account_tag, norm_target, reset=True, now_iso=ts)
    if norm_target == "/":
        conn.execute(
            """
            UPDATE scan_queue
            SET status = 'pending', retries = 0, next_retry_at = 0, last_error = '', updated_at = ?
            WHERE account_tag = ? AND status IN ('done', 'error')
            """,
            (ts, account_tag),
        )
    else:
        conn.execute(
            r"""
            UPDATE scan_queue
            SET status = 'pending', retries = 0, next_retry_at = 0, last_error = '', updated_at = ?
            WHERE account_tag = ?
              AND status IN ('done', 'error')
              AND (dir_path = ? OR dir_path LIKE ? ESCAPE '\')
            """,
            (ts, account_tag, norm_target, f"{escaped}/%"),
        )


def update_account_state(
    conn: sqlite3.Connection,
    account_tag: str,
    cooldown_until: float | None = None,
    health_status: str | None = None,
    last_error: str | None = None,
) -> None:
    existing = conn.execute(
        "SELECT cooldown_until, health_status, last_error FROM account_state WHERE account_tag = ?",
        (account_tag,),
    ).fetchone()

    cur_cooldown = float(existing["cooldown_until"]) if existing else 0.0
    cur_health = str(existing["health_status"]) if existing else "ok"
    cur_error = str(existing["last_error"]) if existing else ""

    new_cooldown = cur_cooldown if cooldown_until is None else float(cooldown_until)
    new_health = cur_health if health_status is None else health_status
    new_error = cur_error if last_error is None else last_error

    conn.execute(
        """
        INSERT INTO account_state (account_tag, cooldown_until, health_status, last_error)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(account_tag) DO UPDATE SET
            cooldown_until = excluded.cooldown_until,
            health_status = excluded.health_status,
            last_error = excluded.last_error
        """,
        (account_tag, new_cooldown, new_health, new_error),
    )


def update_scan_job(
    conn: sqlite3.Connection,
    account_tag: str,
    status: str,
    mode: str | None = None,
    target_path: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    scanned_dirs: int | None = None,
    last_message: str | None = None,
) -> None:
    existing = conn.execute(
        "SELECT * FROM scan_jobs WHERE account_tag = ?", (account_tag,)
    ).fetchone()

    row_mode = mode if mode is not None else (existing["mode"] if existing else "")
    row_target = (
        target_path if target_path is not None else (existing["target_path"] if existing else "")
    )
    row_started = (
        started_at if started_at is not None else (existing["started_at"] if existing else "")
    )
    row_finished = (
        finished_at if finished_at is not None else (existing["finished_at"] if existing else "")
    )
    row_scanned = (
        scanned_dirs
        if scanned_dirs is not None
        else (int(existing["scanned_dirs"]) if existing else 0)
    )
    row_msg = (
        last_message
        if last_message is not None
        else (existing["last_message"] if existing else "")
    )

    conn.execute(
        """
        INSERT INTO scan_jobs
            (account_tag, status, mode, target_path, started_at, finished_at, scanned_dirs, last_message)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_tag) DO UPDATE SET
            status = excluded.status,
            mode = excluded.mode,
            target_path = excluded.target_path,
            started_at = excluded.started_at,
            finished_at = excluded.finished_at,
            scanned_dirs = excluded.scanned_dirs,
            last_message = excluded.last_message
        """,
        (
            account_tag,
            status,
            row_mode,
            row_target,
            row_started,
            row_finished,
            row_scanned,
            row_msg,
        ),
    )


def purge_account_data(db_path: Path, account_tag: str) -> int:
    """Remove all indexed files, queue items, state, and job records for an account."""
    conn = connect_db(db_path)
    try:
        cur = conn.execute("DELETE FROM files_index WHERE account_tag = ?", (account_tag,))
        conn.execute("DELETE FROM scan_queue WHERE account_tag = ?", (account_tag,))
        conn.execute("DELETE FROM account_state WHERE account_tag = ?", (account_tag,))
        conn.execute("DELETE FROM scan_jobs WHERE account_tag = ?", (account_tag,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def get_parent_of_path(path: str) -> str:
    return get_parent_path(path)
