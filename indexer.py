"""CLI entry point for initial full indexing and resumable incremental scans."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from core.alist_client import AListClient
from core.config import (
    ACCOUNTS_FILE,
    ALIST_BASE_URL,
    ALIST_PASSWORD,
    ALIST_TOKEN,
    ALIST_USERNAME,
    DB_PATH,
    LOG_PATH,
    SCAN_MAX_DELAY,
    SCAN_MIN_DELAY,
    load_accounts_config,
)
from core.db import init_db, recover_stale_tasks
from core.scanner import ScanManager


def _setup_logging(verbose: bool = False) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
        ],
    )


async def _run_cli(args: argparse.Namespace) -> int:
    init_db(DB_PATH)
    recovered = recover_stale_tasks(DB_PATH)
    if recovered["recovered_queue"] or recovered["recovered_jobs"]:
        logging.info(
            "Recovered stale state: queue=%d, jobs=%d",
            recovered["recovered_queue"],
            recovered["recovered_jobs"],
        )

    accounts = load_accounts_config(ACCOUNTS_FILE)
    if not accounts:
        logging.error("No accounts configured in %s", ACCOUNTS_FILE)
        return 1

    manager = ScanManager()
    async with AListClient(
        base_url=ALIST_BASE_URL,
        username=ALIST_USERNAME,
        password=ALIST_PASSWORD,
        token=ALIST_TOKEN,
    ) as client:
        if args.account:
            cfg = accounts.get(args.account)
            if not cfg:
                logging.error("Account '%s' not found in %s", args.account, ACCOUNTS_FILE)
                return 1
            res = await manager.scan_account(
                db_path=DB_PATH,
                account_cfg=cfg,
                alist_client=client,
                target_path=args.path or "",
                force_refresh=bool(args.force_refresh),
                mode=args.mode,
                min_delay=args.min_delay,
                max_delay=args.max_delay,
            )
            logging.info("Scan result: %s", res)
        else:
            results = await manager.scan_all_accounts(
                db_path=DB_PATH,
                accounts_config=accounts,
                alist_client=client,
                force_refresh=bool(args.force_refresh),
                mode=args.mode,
                min_delay=args.min_delay,
                max_delay=args.max_delay,
            )
            for res in results:
                logging.info("Scan result: %s", res)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cloud Index Hub CLI — index cloud drive metadata via AList"
    )
    parser.add_argument("--account", default="", help="Scan only the specified account_tag")
    parser.add_argument("--path", default="", help="Optional subtree path to scan (requires --account)")
    parser.add_argument(
        "--mode",
        choices=("incremental", "rescan"),
        default="incremental",
        help="incremental resumes queue; rescan resets target subtree to pending",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Pass refresh=true to AList to bypass AList cache",
    )
    parser.add_argument("--min-delay", type=float, default=SCAN_MIN_DELAY)
    parser.add_argument("--max-delay", type=float, default=SCAN_MAX_DELAY)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if args.path and not args.account:
        parser.error("--path requires --account")

    _setup_logging(verbose=args.verbose)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
