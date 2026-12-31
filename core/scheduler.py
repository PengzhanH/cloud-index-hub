"""Built-in lightweight asyncio scheduler for periodic automatic incremental rescans."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from core.config import utc_now_iso

logger = logging.getLogger(__name__)

TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

DEFAULT_SCHEDULER_CONFIG: dict[str, Any] = {
    "enabled": False,
    "schedule_type": "daily",  # interval | daily | weekly
    "interval_hours": 24,
    "daily_time": "03:00",
    "weekday": 0,  # 0=Mon .. 6=Sun
    "force_refresh": False,
    "account_tags": [],
    "last_run_at": "",
    "last_status": "",
    "last_summary": "",
}


def normalize_scheduler_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(DEFAULT_SCHEDULER_CONFIG)
    if isinstance(raw, dict):
        data.update(raw)

    stype = str(data.get("schedule_type", "daily")).strip().lower()
    if stype not in ("interval", "daily", "weekly"):
        stype = "daily"

    try:
        interval_hours = int(data.get("interval_hours", 24))
    except (TypeError, ValueError):
        interval_hours = 24
    interval_hours = max(1, min(interval_hours, 168))

    daily_time = str(data.get("daily_time", "03:00")).strip()
    if not TIME_RE.match(daily_time):
        daily_time = "03:00"

    try:
        weekday = int(data.get("weekday", 0))
    except (TypeError, ValueError):
        weekday = 0
    weekday = max(0, min(weekday, 6))

    tags = [
        str(t).strip()
        for t in (data.get("account_tags") or [])
        if isinstance(t, str) and t.strip()
    ]

    return {
        "enabled": bool(data.get("enabled", False)),
        "schedule_type": stype,
        "interval_hours": interval_hours,
        "daily_time": daily_time,
        "weekday": weekday,
        "force_refresh": bool(data.get("force_refresh", False)),
        "account_tags": tags,
        "last_run_at": str(data.get("last_run_at", "") or ""),
        "last_status": str(data.get("last_status", "") or ""),
        "last_summary": str(data.get("last_summary", "") or ""),
    }


def load_scheduler_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return dict(DEFAULT_SCHEDULER_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return normalize_scheduler_config(raw)
    except Exception:
        return dict(DEFAULT_SCHEDULER_CONFIG)


def save_scheduler_config(cfg: dict[str, Any], path: Path) -> dict[str, Any]:
    norm = normalize_scheduler_config(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(norm, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    tmp.replace(path)
    return norm


def compute_next_run(
    cfg: dict[str, Any], now: datetime | None = None
) -> datetime | None:
    """Compute the next local scheduled execution datetime, or None if disabled."""
    norm = normalize_scheduler_config(cfg)
    if not norm["enabled"]:
        return None

    ref = now or datetime.now()
    stype = norm["schedule_type"]

    if stype == "interval":
        return ref + timedelta(hours=norm["interval_hours"])

    hour, minute = map(int, norm["daily_time"].split(":"))
    candidate = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)

    if stype == "daily":
        if candidate <= ref:
            candidate += timedelta(days=1)
        return candidate

    # weekly: 0=Mon .. 6=Sun
    target_wd = norm["weekday"]
    days_ahead = (target_wd - ref.weekday()) % 7
    candidate = candidate + timedelta(days=days_ahead)
    if candidate <= ref:
        candidate += timedelta(days=7)
    return candidate


class AutoRescanScheduler:
    """Background asyncio scheduler supporting live config reload and manual run-now."""

    def __init__(
        self,
        get_config_path: Callable[[], Path],
        execute_batch: Callable[[list[str], bool], Awaitable[str]],
    ) -> None:
        self._get_config_path = get_config_path
        self._execute_batch = execute_batch
        self._task: asyncio.Task[None] | None = None
        self._loop_ref: asyncio.AbstractEventLoop | None = None
        self._wakeup: asyncio.Event | None = None
        self._stop: asyncio.Event | None = None
        self.is_running_batch: bool = False
        self._next_run: datetime | None = None

    def _signal_wakeup(self) -> None:
        loop = self._loop_ref
        ev = self._wakeup
        if loop is not None and ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def get_status(self) -> dict[str, Any]:
        cfg = load_scheduler_config(self._get_config_path())
        next_dt = self._next_run if cfg["enabled"] else None
        if cfg["enabled"] and next_dt is None:
            next_dt = compute_next_run(cfg)
        return {
            **cfg,
            "is_running": self.is_running_batch,
            "next_run_at": next_dt.strftime("%Y-%m-%d %H:%M:%S") if next_dt else "",
        }

    def update_config(self, partial: dict[str, Any]) -> dict[str, Any]:
        path = self._get_config_path()
        current = load_scheduler_config(path)
        merged = dict(current)
        merged.update(partial)
        saved = save_scheduler_config(merged, path)
        self._next_run = compute_next_run(saved)
        self._signal_wakeup()
        return self.get_status()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._loop_ref = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self._wakeup = asyncio.Event()
        cfg = load_scheduler_config(self._get_config_path())
        self._next_run = compute_next_run(cfg)
        self._task = asyncio.create_task(self._loop(), name="auto-rescan-scheduler")

    async def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._wakeup is not None:
            self._wakeup.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._loop_ref = None
        self._stop = None
        self._wakeup = None

    async def run_now(self) -> str:
        if self.is_running_batch:
            raise RuntimeError("Scheduled rescan batch is already running")
        cfg = load_scheduler_config(self._get_config_path())
        return await self._execute_and_record(cfg)

    async def _execute_and_record(self, cfg: dict[str, Any]) -> str:
        self.is_running_batch = True
        status = "ok"
        summary = ""
        try:
            summary = await self._execute_batch(
                list(cfg.get("account_tags") or []),
                bool(cfg.get("force_refresh", False)),
            )
            return summary
        except Exception as exc:
            status = "error"
            summary = f"Failed: {exc}"
            logger.exception("Scheduled auto-rescan failed")
            return summary
        finally:
            self.is_running_batch = False
            path = self._get_config_path()
            latest = load_scheduler_config(path)
            latest["last_run_at"] = utc_now_iso()
            latest["last_status"] = status
            latest["last_summary"] = summary
            save_scheduler_config(latest, path)
            self._next_run = compute_next_run(latest)

    async def _loop(self) -> None:
        stop_ev = self._stop
        wake_ev = self._wakeup
        if stop_ev is None or wake_ev is None:
            return
        while not stop_ev.is_set():
            cfg = load_scheduler_config(self._get_config_path())
            if not cfg["enabled"]:
                self._next_run = None
                wake_ev.clear()
                await wake_ev.wait()
                continue

            if self._next_run is None:
                self._next_run = compute_next_run(cfg)

            now = datetime.now()
            wait_sec = (
                max(0.0, (self._next_run - now).total_seconds())
                if self._next_run is not None
                else 60.0
            )
            if wait_sec > 0:
                wake_ev.clear()
                try:
                    await asyncio.wait_for(wake_ev.wait(), timeout=min(wait_sec, 300.0))
                except asyncio.TimeoutError:
                    pass
                continue

            if not self.is_running_batch:
                await self._execute_and_record(cfg)
            else:
                await asyncio.sleep(5.0)
