"""Resumable directory scanner with diff cleanup, rate-limit cooldown, and locking."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from core.alist_client import (
    AListAuthError,
    AListClient,
    AListError,
    AListNotFoundError,
    AListRateLimitError,
)
from core.config import (
    SCAN_COOLDOWN_SECONDS,
    SCAN_MAX_DELAY,
    SCAN_MAX_RETRIES,
    SCAN_MIN_DELAY,
    SCAN_PER_PAGE,
    normalize_path,
    utc_now_iso,
)
from core.db import (
    connect_db,
    enqueue_dir,
    purge_missing_children,
    purge_subtree,
    reset_subtree_for_rescan,
    update_account_state,
    update_scan_job,
    upsert_directory_entries,
)

logger = logging.getLogger(__name__)


class AccountFileLock:
    """Cross-process non-blocking lock per account to prevent CLI/Web dual writes."""

    def __init__(self, lock_dir: Path, account_tag: str) -> None:
        self.lock_dir = lock_dir
        self.lock_path = lock_dir / f".scan_{account_tag}.lock"
        self._fp: Any = None

    def acquire(self) -> bool:
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fp.seek(0, os.SEEK_END)
                if fp.tell() == 0:
                    fp.write(b" ")
                    fp.flush()
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fp = fp
            return True
        except OSError:
            fp.close()
            return False

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None


def _relative_depth(root_path: str, dir_path: str) -> int:
    root = normalize_path(root_path)
    cur = normalize_path(dir_path)
    if cur == root:
        return 0
    if root == "/":
        return len([p for p in cur.strip("/").split("/") if p])
    if cur.startswith(root + "/"):
        rel = cur[len(root) + 1 :]
        return len([p for p in rel.split("/") if p])
    return 0


def _is_excluded(path: str, exclude_paths: list[str]) -> bool:
    norm = normalize_path(path)
    for ex in exclude_paths:
        ex_norm = normalize_path(ex)
        if norm == ex_norm or norm.startswith(ex_norm + "/"):
            return True
    return False


class ScanManager:
    """Manages in-process scan concurrency, cancellation, and platform staggering."""

    def __init__(self) -> None:
        self.running_accounts: set[str] = set()
        self._cancel_events: dict[str, asyncio.Event] = {}

    def is_running(self, account_tag: str) -> bool:
        return account_tag in self.running_accounts

    def request_cancel(self, account_tag: str) -> bool:
        ev = self._cancel_events.get(account_tag)
        if ev is not None:
            ev.set()
            return True
        return False

    async def _sleep_jitter(
        self, min_delay: float, max_delay: float, cancel_event: asyncio.Event
    ) -> None:
        if max_delay <= 0:
            return
        delay = random.uniform(max(0.0, min_delay), max(min_delay, max_delay))
        if delay <= 0:
            return
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    async def scan_account(
        self,
        db_path: Path,
        account_cfg: dict[str, Any],
        alist_client: AListClient,
        target_path: str = "",
        force_refresh: bool = False,
        mode: str = "incremental",
        min_delay: float = SCAN_MIN_DELAY,
        max_delay: float = SCAN_MAX_DELAY,
        per_page: int = SCAN_PER_PAGE,
        max_retries: int = SCAN_MAX_RETRIES,
        cooldown_seconds: int = SCAN_COOLDOWN_SECONDS,
    ) -> dict[str, Any]:
        account_tag = account_cfg["tag"]
        platform = account_cfg["platform"]
        root_path = normalize_path(account_cfg.get("root_path", f"/{account_tag}"))
        exclude_paths = list(account_cfg.get("exclude_paths", []))
        max_depth = int(account_cfg.get("max_depth", 16))
        effective_target = normalize_path(target_path) if target_path.strip() else root_path

        file_lock = AccountFileLock(db_path.parent, account_tag)
        if not file_lock.acquire():
            return {"account_tag": account_tag, "status": "locked", "scanned_dirs": 0}

        cancel_event = asyncio.Event()
        self.running_accounts.add(account_tag)
        self._cancel_events[account_tag] = cancel_event

        scanned_dirs = 0
        final_status = "idle"
        final_message = "Scan completed"

        try:
            conn = connect_db(db_path)
            try:
                now_ts = time.time()
                state = conn.execute(
                    "SELECT cooldown_until, health_status FROM account_state WHERE account_tag = ?",
                    (account_tag,),
                ).fetchone()
                if state and float(state["cooldown_until"]) > now_ts:
                    remaining = int(float(state["cooldown_until"]) - now_ts)
                    final_status = "idle"
                    final_message = f"Account in cooldown ({remaining}s remaining)"
                    update_scan_job(
                        conn,
                        account_tag,
                        status="idle",
                        mode=mode,
                        target_path=effective_target,
                        finished_at=utc_now_iso(),
                        last_message=final_message,
                    )
                    conn.commit()
                    return {
                        "account_tag": account_tag,
                        "status": "cooldown",
                        "scanned_dirs": 0,
                        "message": final_message,
                    }

                started_iso = utc_now_iso()
                if mode == "rescan" or target_path.strip():
                    reset_subtree_for_rescan(conn, account_tag, effective_target, now_iso=started_iso)
                else:
                    enqueue_dir(conn, account_tag, effective_target, reset=False, now_iso=started_iso)
                    # If nothing is pending/error under target, reset so manual run does real work
                    pending_cnt = int(
                        conn.execute(
                            """
                            SELECT COUNT(*) FROM scan_queue
                            WHERE account_tag = ? AND status IN ('pending', 'error')
                            """,
                            (account_tag,),
                        ).fetchone()[0]
                    )
                    if pending_cnt == 0:
                        reset_subtree_for_rescan(
                            conn, account_tag, effective_target, now_iso=started_iso
                        )

                update_scan_job(
                    conn,
                    account_tag,
                    status="running",
                    mode=mode,
                    target_path=effective_target,
                    started_at=started_iso,
                    finished_at="",
                    scanned_dirs=0,
                    last_message="Scanning started",
                )
                conn.commit()
            finally:
                conn.close()

            while True:
                if cancel_event.is_set():
                    final_status = "cancelled"
                    final_message = f"Cancelled after scanning {scanned_dirs} directories"
                    break

                dir_row = self._claim_next_dir(db_path, account_tag, max_retries)
                if dir_row is None:
                    final_status = "idle"
                    final_message = f"Completed ({scanned_dirs} directories scanned)"
                    break

                dir_path = dir_row["dir_path"]
                retries = int(dir_row["retries"])

                if _is_excluded(dir_path, exclude_paths) or _relative_depth(root_path, dir_path) > max_depth:
                    self._mark_queue_done(db_path, account_tag, dir_path)
                    continue

                try:
                    entries = await self._fetch_all_pages(
                        alist_client=alist_client,
                        dir_path=dir_path,
                        per_page=per_page,
                        force_refresh=force_refresh,
                        min_delay=min_delay,
                        max_delay=max_delay,
                        cancel_event=cancel_event,
                    )
                except asyncio.CancelledError:
                    self._reset_queue_pending(db_path, account_tag, dir_path)
                    final_status = "cancelled"
                    final_message = f"Cancelled during {dir_path}"
                    break
                except AListNotFoundError as exc:
                    conn = connect_db(db_path)
                    try:
                        purge_subtree(conn, account_tag, dir_path)
                        conn.execute(
                            """
                            UPDATE scan_queue
                            SET status = 'done', last_error = ?, updated_at = ?
                            WHERE account_tag = ? AND dir_path = ?
                            """,
                            (str(exc), utc_now_iso(), account_tag, dir_path),
                        )
                        conn.commit()
                    finally:
                        conn.close()
                    logger.info("Purged missing dir %s for %s", dir_path, account_tag)
                    continue
                except AListRateLimitError as exc:
                    backoff = min(3600, (2 ** min(retries + 1, 8)) * 15)
                    cooldown_until = time.time() + max(cooldown_seconds, backoff)
                    conn = connect_db(db_path)
                    try:
                        conn.execute(
                            """
                            UPDATE scan_queue
                            SET status = 'error',
                                retries = retries + 1,
                                next_retry_at = ?,
                                last_error = ?,
                                updated_at = ?
                            WHERE account_tag = ? AND dir_path = ?
                            """,
                            (cooldown_until, str(exc), utc_now_iso(), account_tag, dir_path),
                        )
                        update_account_state(
                            conn,
                            account_tag,
                            cooldown_until=cooldown_until,
                            health_status="cooldown",
                            last_error=str(exc),
                        )
                        conn.commit()
                    finally:
                        conn.close()
                    final_status = "error"
                    final_message = f"Rate limited on {dir_path}; entering cooldown"
                    logger.warning("Rate limited on %s (%s): %s", account_tag, dir_path, exc)
                    break
                except AListAuthError as exc:
                    conn = connect_db(db_path)
                    try:
                        conn.execute(
                            """
                            UPDATE scan_queue
                            SET status = 'error',
                                last_error = ?,
                                updated_at = ?
                            WHERE account_tag = ? AND dir_path = ?
                            """,
                            (str(exc), utc_now_iso(), account_tag, dir_path),
                        )
                        update_account_state(
                            conn,
                            account_tag,
                            health_status="auth_error",
                            last_error=str(exc),
                        )
                        conn.commit()
                    finally:
                        conn.close()
                    final_status = "error"
                    final_message = f"Auth error: {exc}"
                    logger.error("Auth error on %s: %s", account_tag, exc)
                    break
                except (AListError, Exception) as exc:
                    backoff = min(1800, (2 ** min(retries + 1, 7)) * 5)
                    next_retry = time.time() + backoff
                    conn = connect_db(db_path)
                    try:
                        conn.execute(
                            """
                            UPDATE scan_queue
                            SET status = 'error',
                                retries = retries + 1,
                                next_retry_at = ?,
                                last_error = ?,
                                updated_at = ?
                            WHERE account_tag = ? AND dir_path = ?
                            """,
                            (next_retry, str(exc), utc_now_iso(), account_tag, dir_path),
                        )
                        update_account_state(conn, account_tag, last_error=str(exc))
                        conn.commit()
                    finally:
                        conn.close()
                    logger.warning("Transient error on %s (%s): %s", account_tag, dir_path, exc)
                    await self._sleep_jitter(min_delay, max_delay, cancel_event)
                    continue

                if cancel_event.is_set():
                    self._reset_queue_pending(db_path, account_tag, dir_path)
                    final_status = "cancelled"
                    final_message = f"Cancelled before committing {dir_path}"
                    break

                # Complete directory fetched cleanly: commit upsert + diff purge + enqueue subdirs
                now_iso = utc_now_iso()
                conn = connect_db(db_path)
                try:
                    upserted = upsert_directory_entries(
                        conn=conn,
                        platform=platform,
                        account_tag=account_tag,
                        parent_dir=dir_path,
                        entries=entries,
                        now_iso=now_iso,
                    )
                    present_paths = {fp for fp, _ in upserted}
                    purge_missing_children(conn, account_tag, dir_path, present_paths)

                    cur_depth = _relative_depth(root_path, dir_path)
                    for child_path, is_dir in upserted:
                        if not is_dir:
                            continue
                        if cur_depth + 1 > max_depth:
                            continue
                        if _is_excluded(child_path, exclude_paths):
                            continue
                        enqueue_dir(
                            conn,
                            account_tag,
                            child_path,
                            reset=(mode == "rescan" or bool(target_path.strip())),
                            now_iso=now_iso,
                        )

                    conn.execute(
                        """
                        UPDATE scan_queue
                        SET status = 'done', last_error = '', updated_at = ?
                        WHERE account_tag = ? AND dir_path = ?
                        """,
                        (now_iso, account_tag, dir_path),
                    )
                    scanned_dirs += 1
                    update_account_state(
                        conn,
                        account_tag,
                        cooldown_until=0.0,
                        health_status="ok",
                        last_error="",
                    )
                    update_scan_job(
                        conn,
                        account_tag,
                        status="running",
                        scanned_dirs=scanned_dirs,
                        last_message=f"Scanned {dir_path}",
                    )
                    conn.commit()
                finally:
                    conn.close()

                await self._sleep_jitter(min_delay, max_delay, cancel_event)

            conn = connect_db(db_path)
            try:
                update_scan_job(
                    conn,
                    account_tag,
                    status=final_status,
                    finished_at=utc_now_iso(),
                    scanned_dirs=scanned_dirs,
                    last_message=final_message,
                )
                conn.commit()
            finally:
                conn.close()

            return {
                "account_tag": account_tag,
                "status": final_status,
                "scanned_dirs": scanned_dirs,
                "message": final_message,
            }
        finally:
            self._cancel_events.pop(account_tag, None)
            self.running_accounts.discard(account_tag)
            file_lock.release()

    async def _fetch_all_pages(
        self,
        alist_client: AListClient,
        dir_path: str,
        per_page: int,
        force_refresh: bool,
        min_delay: float,
        max_delay: float,
        cancel_event: asyncio.Event,
    ) -> list[dict[str, Any]]:
        all_entries: list[dict[str, Any]] = []
        page = 1
        while True:
            if cancel_event.is_set():
                raise asyncio.CancelledError()
            res = await alist_client.list_dir(
                path=dir_path,
                page=page,
                per_page=per_page,
                refresh=force_refresh if page == 1 else False,
            )
            batch = res["content"]
            total = int(res["total"])
            all_entries.extend(batch)

            if not batch or (total > 0 and len(all_entries) >= total) or (total == 0 and len(batch) < per_page):
                break
            if page >= 10000:
                break
            page += 1
            await self._sleep_jitter(min_delay, max_delay, cancel_event)
        return all_entries

    def _claim_next_dir(
        self, db_path: Path, account_tag: str, max_retries: int
    ) -> dict[str, Any] | None:
        now_ts = time.time()
        conn = connect_db(db_path)
        try:
            row = conn.execute(
                """
                SELECT id, dir_path, retries
                FROM scan_queue
                WHERE account_tag = ?
                  AND (
                      status = 'pending'
                      OR (status = 'error' AND retries < ? AND next_retry_at <= ?)
                  )
                ORDER BY id ASC
                LIMIT 1
                """,
                (account_tag, max_retries, now_ts),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE scan_queue
                SET status = 'running', updated_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), row["id"]),
            )
            conn.commit()
            return dict(row)
        finally:
            conn.close()

    def _mark_queue_done(self, db_path: Path, account_tag: str, dir_path: str) -> None:
        conn = connect_db(db_path)
        try:
            conn.execute(
                """
                UPDATE scan_queue
                SET status = 'done', updated_at = ?
                WHERE account_tag = ? AND dir_path = ?
                """,
                (utc_now_iso(), account_tag, dir_path),
            )
            conn.commit()
        finally:
            conn.close()

    def _reset_queue_pending(self, db_path: Path, account_tag: str, dir_path: str) -> None:
        conn = connect_db(db_path)
        try:
            conn.execute(
                """
                UPDATE scan_queue
                SET status = 'pending', updated_at = ?
                WHERE account_tag = ? AND dir_path = ? AND status = 'running'
                """,
                (utc_now_iso(), account_tag, dir_path),
            )
            conn.commit()
        finally:
            conn.close()

    async def scan_all_accounts(
        self,
        db_path: Path,
        accounts_config: dict[str, dict[str, Any]],
        alist_client: AListClient,
        force_refresh: bool = False,
        mode: str = "incremental",
        min_delay: float = SCAN_MIN_DELAY,
        max_delay: float = SCAN_MAX_DELAY,
    ) -> list[dict[str, Any]]:
        """Group accounts by platform so same-platform accounts run serially with staggering."""
        by_platform: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for cfg in accounts_config.values():
            if cfg.get("enabled", True):
                by_platform[cfg["platform"]].append(cfg)

        async def _run_platform_group(group: list[dict[str, Any]]) -> list[dict[str, Any]]:
            results = []
            for idx, cfg in enumerate(group):
                if idx > 0 and max_delay > 0:
                    await asyncio.sleep(random.uniform(min_delay, max_delay))
                res = await self.scan_account(
                    db_path=db_path,
                    account_cfg=cfg,
                    alist_client=alist_client,
                    force_refresh=force_refresh,
                    mode=mode,
                    min_delay=min_delay,
                    max_delay=max_delay,
                )
                results.append(res)
            return results

        grouped_results = await asyncio.gather(
            *(_run_platform_group(group) for group in by_platform.values())
        )
        return [item for sublist in grouped_results for item in sublist]
