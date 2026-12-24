"""Is fresh data arriving? One answer, used by the dashboard and the alarm.

Why this exists (F409). The platform went without a completed scan for
13 days in September and again for 6 days in October. Both times the
dashboard said "All systems operational", because that banner turned red
only when Postgres failed a query, and every other signal was error-driven.
The failure produced no errors. The scan simply never started, and a scan
that never starts writes nothing to any log. The dashboard measured the
machine; nothing measured the outcome.

The metric. The share of ACTIVE boards scanned in the last
``FRESH_WINDOW``. Chosen after measuring the real distribution: after a
healthy full scan 352 of 354 active boards sat in one tight bucket, and two
Google Sheet boards had failed for 1,915 hours. So:

  * "age of the newest scan" is wrong. Tiny single-board scans run every few
    hours and keep it fresh while the full scan is dead.
  * "age of the oldest board" is wrong. Two chronic failures pin it at
    80 days forever, so it would be permanently red.
  * A percentage tolerates both. Healthy is ~99%; a stall decays to 0%.

It alarms on the symptom, not on a cause, so it also catches causes nobody
has thought of yet.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

# Full scans run at 00:00 / 08:00 / 16:00 UTC (celery_app beat schedule), so
# the worst healthy gap is 8h plus the scan's own runtime (11 to 45 minutes
# observed). 10h leaves a margin without hiding a missed cycle for long. A
# test ties this to the beat schedule so changing the cadence forces a
# decision here too.
FRESH_WINDOW = timedelta(hours=10)

# Below this share of active boards scanned within the window, the pipeline
# is "stalled". Healthy is ~99%, so there is wide room for chronic failures.
MIN_FRESH_FRACTION = 0.80

# Backups run nightly. Two missed nights is a problem; they once failed for a
# month before anyone noticed.
BACKUP_MAX_AGE = timedelta(hours=50)

# The public endpoint is unauthenticated, so it must not be a way to hammer
# the database. A few seconds of staleness is irrelevant to a 4-hourly probe.
_CACHE_TTL_SECONDS = 30
_cache: tuple[float, dict] | None = None


def evaluate(boards_active: int, boards_fresh: int) -> str:
    """Pure decision: "ok" | "stalled" | "unknown".

    "unknown" (no active boards) is deliberately NOT "stalled": a fresh
    install or an empty test database must not page anyone.
    """
    if boards_active <= 0:
        return "unknown"
    if boards_fresh / boards_active < MIN_FRESH_FRACTION:
        return "stalled"
    return "ok"


async def compute(db, now: datetime | None = None) -> dict:
    """Measure ingestion freshness from the boards table."""
    from app.models.company import CompanyATSBoard
    from app.models.scan import ScanLog

    now = now or datetime.now(timezone.utc)
    cutoff = now - FRESH_WINDOW

    active_col = CompanyATSBoard.is_active.is_(True)
    row = (await db.execute(
        select(
            func.count().filter(active_col),
            func.count().filter(active_col & (CompanyATSBoard.last_scanned_at >= cutoff)),
            func.max(CompanyATSBoard.last_scanned_at).filter(active_col),
            # Median age is robust to the chronic-failure outliers.
            func.percentile_cont(0.5).within_group(
                func.extract("epoch", func.now() - CompanyATSBoard.last_scanned_at)
            ).filter(active_col & CompanyATSBoard.last_scanned_at.is_not(None)),
        )
    )).one()
    active, fresh, newest, median_age_s = row[0] or 0, row[1] or 0, row[2], row[3]

    new_jobs_24h = (await db.execute(
        select(func.coalesce(func.sum(ScanLog.new_jobs), 0)).where(
            ScanLog.started_at >= now - timedelta(hours=24)
        )
    )).scalar() or 0

    # ``scan_logs`` is pruned, so no success row at all also means "stale",
    # unless no backup was ever logged (a fresh install).
    logged, last_ok = (await db.execute(
        select(func.count(), func.max(ScanLog.completed_at).filter(ScanLog.errors == 0)).where(ScanLog.platform == "backup")
    )).one()
    backup_stale = bool(logged) and (last_ok is None or last_ok < now - BACKUP_MAX_AGE)

    status = evaluate(active, fresh)
    return {
        "status": status,
        "boards_active": active,
        "boards_fresh": fresh,
        "fresh_pct": round(100 * fresh / active, 1) if active else None,
        "window_hours": int(FRESH_WINDOW.total_seconds() // 3600),
        "median_board_age_hours": round(median_age_s / 3600, 1) if median_age_s is not None else None,
        "newest_board_scan_at": newest.isoformat() if newest else None,
        "new_jobs_24h": int(new_jobs_24h),
        "last_backup_ok_at": last_ok.isoformat() if last_ok else None,
        "backup_stale": backup_stale,
        "checked_at": now.isoformat(),
    }


async def compute_public() -> dict:
    """Own session + short cache, for the unauthenticated endpoint."""
    global _cache
    if _cache and time.monotonic() - _cache[0] < _CACHE_TTL_SECONDS:
        return _cache[1]
    from app.database import async_session

    async with async_session() as db:
        result = await compute(db)
    _cache = (time.monotonic(), result)
    return result
