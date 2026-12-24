"""Automated database backup task.

Runs nightly via Celery beat. Executes pg_dump inside the postgres container,
writes timestamped backup + manifest + checksums to /app/backups/, rotates old
files, and records the outcome in the scan_logs table.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from celery import shared_task

from app.workers.tasks._db import SyncSession
from app.models.scan import ScanLog

logger = logging.getLogger(__name__)

# ── configuration ─────────────────────────────────────────────────────────────
BACKUP_ROOT = Path(os.getenv("BACKUP_DIR", "/app/backups"))
KEEP_LAST   = int(os.getenv("BACKUP_KEEP_LAST", "3"))  # Sarthak, 2026-09-11: daily backup, keep the last 3
# F410: a dump takes ~13 minutes at today's size. The old 600s limit had
# failed every nightly backup since 22 November.
DUMP_TIMEOUT_S = int(os.getenv("BACKUP_TIMEOUT_SECONDS", "5400"))
PG_HOST     = os.getenv("POSTGRES_HOST", "postgres")
PG_PORT     = os.getenv("POSTGRES_PORT", "5432")
PG_DB       = os.getenv("POSTGRES_DB",  "jobplatform")
PG_USER     = os.getenv("POSTGRES_USER", "postgres")
PG_PASSWORD = os.getenv("POSTGRES_PASSWORD", "postgres")


# ── helpers ───────────────────────────────────────────────────────────────────

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _pg_env() -> dict:
    env = os.environ.copy()
    env["PGPASSWORD"] = PG_PASSWORD
    return env


def _row_counts(env: dict) -> list[dict]:
    """Return [{table, rows}] from pg_stat_user_tables."""
    sql = (
        "SELECT json_agg(row_to_json(t)) FROM ("
        "  SELECT relname AS table, n_live_tup::int AS rows"
        "  FROM pg_stat_user_tables ORDER BY relname"
        ") t;"
    )
    result = subprocess.run(
        ["psql", "-h", PG_HOST, "-p", PG_PORT, "-U", PG_USER, "-d", PG_DB,
         "-t", "-A", "-c", sql],
        env=env, capture_output=True, text=True, timeout=30,
    )
    if result.returncode == 0:
        raw = result.stdout.strip()
        return json.loads(raw) if raw and raw != "null" else []
    return []


def _alembic_rev(env: dict) -> str:
    result = subprocess.run(
        ["psql", "-h", PG_HOST, "-p", PG_PORT, "-U", PG_USER, "-d", PG_DB,
         "-t", "-A", "-c", "SELECT version_num FROM alembic_version;"],
        env=env, capture_output=True, text=True, timeout=15,
    )
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def _is_complete(d: Path) -> bool:
    """The manifest is written last, so its presence means the rest is there."""
    return (d / "manifest.json").exists()


def _dated_dirs(backup_root: Path) -> list[Path]:
    return sorted((d for d in backup_root.iterdir() if d.is_dir() and d.name[:1].isdigit()), reverse=True)


def _require_space(backup_root: Path) -> None:
    """Stop before filling the disk the database itself lives on."""
    last = next((d for d in _dated_dirs(backup_root) if _is_complete(d)), None)
    if last is None:
        return
    need = int(1.5 * sum(f.stat().st_size for f in last.iterdir() if f.is_file()))
    free = shutil.disk_usage(backup_root).free
    if free < need:
        raise RuntimeError(f"not enough disk for a backup: {free / 1e9:.1f} GB free, {need / 1e9:.1f} GB needed")


def _write_sql_copy(dump_file: Path, sql_file: Path, timeout: int) -> None:
    """Plain-SQL copy, produced from the dump just written.

    Reading the dump end to end is also what proves it is complete: a
    truncated file still lists its contents, but fails here.
    """
    with open(sql_file, "wb") as out:
        restore = subprocess.Popen(["pg_restore", "-f", "-", str(dump_file)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        pack = subprocess.Popen(["gzip", "-6"], stdin=restore.stdout, stdout=out)
        restore.stdout.close()  # type: ignore[union-attr]
        try:
            _, err = restore.communicate(timeout=timeout)
            pack.wait(timeout=120)
        except subprocess.TimeoutExpired:
            restore.kill()
            pack.kill()
            raise
    if restore.returncode != 0 or pack.returncode != 0:
        raise RuntimeError(f"dump is not readable (pg_restore {restore.returncode}, gzip {pack.returncode}): {(err or b'').decode()[:300]}")


def _rotate(backup_root: Path, keep: int) -> int:
    """Rotate stale backups, keeping the most recent ``keep`` of each kind.

    Two backup shapes coexist in this directory:

    * **Nightly backups** — dated subdirs like ``20260426_030000/`` written
      by ``run_backup`` (this task). Sortable by name = sortable by time.
    * **Pre-deploy backups** — flat ``pre-deploy-<sha>.sql.gz`` files
      written by ``scripts/ci-deploy.sh:pre_deploy_backup`` before each
      rolling restart. Sortable by mtime = sortable by deploy time.

    Pre-fix this function only rotated the dated subdirs. The flat
    pre-deploy files accumulated unbounded — live monitoring on
    2026-04-26 showed **77 backups occupying 13.3 GB** with the oldest
    going back 20 days (one per deploy, multiple per busy day). At the
    free-tier 200 GB cap this would fill the disk in ~3 months.

    Now we rotate BOTH shapes with the same ``keep`` count. Order is:
      1. Subdirs (nightly + manual labels that begin with a digit)
      2. ``pre-deploy-*.sql.gz`` flat files

    Failure on either path is logged but doesn't abort — half-rotated
    is strictly better than not-rotated when disk is filling.
    """
    removed = 0

    # 1. Dated subdirs — the original behaviour.
    try:
        # F410: count complete backups only. A run of failed ones used to
        # push the good ones out.
        dirs = [d for d in _dated_dirs(backup_root) if _is_complete(d)]
        for old in dirs[keep:]:
            shutil.rmtree(old, ignore_errors=True)
            logger.info("Rotated old backup dir: %s", old.name)
            removed += 1
    except Exception as exc:
        logger.warning("backup-rotate: subdir sweep failed: %s", exc)

    # 2. Flat pre-deploy .sql.gz files — written by ci-deploy.sh, NOT by
    # this task. Sort by mtime so we keep the most recent ``keep``
    # regardless of the embedded short-sha (sha-tags don't sort
    # chronologically — ``sha-aa6017d`` is alphabetically before
    # ``sha-15cf095`` despite being newer).
    try:
        flats = sorted(
            backup_root.glob("pre-deploy-*.sql.gz"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in flats[keep:]:
            try:
                old.unlink()
                logger.info("Rotated old pre-deploy backup: %s", old.name)
                removed += 1
            except OSError as exc:
                logger.warning("Could not unlink %s: %s", old.name, exc)
    except Exception as exc:
        logger.warning("backup-rotate: flat-file sweep failed: %s", exc)

    return removed


# ── main task ─────────────────────────────────────────────────────────────────

@shared_task(name="app.workers.tasks.backup_task.run_backup", bind=True, max_retries=1)
def run_backup(self, label: str = "scheduled") -> dict:
    """Full pg_dump backup with manifest, checksums, and rotation.

    F284 (closes F143) — releases the ``scan_lock:backup`` Redis
    lock in the outermost ``finally`` so back-to-back manual +
    nightly backups are possible once one finishes. The endpoint
    in monitoring.py acquires the lock before queueing; if this
    task crashes before reaching the release, the lock's TTL is the
    safety valve.
    """
    from app.utils.scan_lock import release_scan_lock

    started = datetime.now(timezone.utc)
    ts      = started.strftime("%Y%m%d_%H%M%S")
    dest    = BACKUP_ROOT / ts
    dest.mkdir(parents=True, exist_ok=True)

    env = _pg_env()
    status = "ok"
    error_msg = ""
    dump_bytes = 0

    try:
        _require_space(BACKUP_ROOT)

        # 1. Row counts before dump
        table_counts = _row_counts(env)
        total_rows   = sum(t["rows"] for t in table_counts)
        alembic_rev  = _alembic_rev(env)

        # 2. pg_dump custom format (compressed, fast restore)
        dump_file = dest / "jobplatform.pgdump"
        result = subprocess.run(
            [
                "pg_dump",
                "-h", PG_HOST, "-p", PG_PORT, "-U", PG_USER, "-d", PG_DB,
                "--format=custom", "--compress=6", "--no-password",
                "-f", str(dump_file),
            ],
            env=env, capture_output=True, text=True, timeout=DUMP_TIMEOUT_S,
        )
        if result.returncode != 0:
            raise RuntimeError(f"pg_dump failed: {result.stderr[:500]}")
        dump_bytes = dump_file.stat().st_size
        logger.info("pg_dump complete: %s (%.1f MB)", dump_file.name, dump_bytes / 1024 / 1024)

        # 3. Plain SQL gzip (human-readable emergency copy)
        sql_file = dest / "jobplatform.sql.gz"
        _write_sql_copy(dump_file, sql_file, DUMP_TIMEOUT_S)
        logger.info("SQL dump complete: %s (%.1f MB)", sql_file.name, sql_file.stat().st_size / 1024 / 1024)

        # 4. Checksums
        checksum_file = dest / "checksums.sha256"
        checksums = {
            "jobplatform.pgdump": _sha256(dump_file),
            "jobplatform.sql.gz": _sha256(sql_file),
        }
        with open(checksum_file, "w") as fh:
            for name, sha in checksums.items():
                fh.write(f"{sha}  {name}\n")

        # 5. Manifest
        manifest = {
            "timestamp":       ts,
            "created_at":      started.isoformat(),
            "label":           label,
            "database":        PG_DB,
            "alembic_revision": alembic_rev,
            "total_rows":      total_rows,
            "dump_size_bytes": dump_bytes,
            "sql_gz_size_bytes": sql_file.stat().st_size,
            "table_row_counts": table_counts,
            "checksums":       checksums,
        }
        with open(dest / "manifest.json", "w") as fh:
            json.dump(manifest, fh, indent=2)

        # 6. Rotation
        removed = _rotate(BACKUP_ROOT, KEEP_LAST)
        logger.info("Backup %s complete — %d rows, %d old removed", ts, total_rows, removed)

    except Exception as exc:
        status    = "error"
        error_msg = str(exc)
        logger.exception("Backup failed: %s", exc)
        # This run's own half-written files. Left behind, they looked like
        # backups and used 3 GB a night.
        shutil.rmtree(dest, ignore_errors=True)

    # 7. Record in scan_logs
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    with SyncSession() as db:
        # Five of these kwargs previously named non-existent columns, so the
        # constructor raised TypeError outside any try — the task died here
        # every run, after the except block had swallowed the real failure.
        # `errors` must be non-zero on failure or /monitoring/scan-errors
        # filters the row out and the failure stays invisible.
        log_entry = ScanLog(
            source=f"backup/{ts}",
            platform="backup",
            started_at=started,
            completed_at=datetime.now(timezone.utc),
            jobs_found=0,
            new_jobs=0,
            updated_jobs=0,
            errors=0 if status == "ok" else 1,
            error_message=error_msg,
            duration_ms=int(elapsed * 1000),
        )
        db.add(log_entry)
        db.commit()

    # F284: release the lock unconditionally — success, failure,
    # AND the early-return path implicit in any future refactor.
    # ``release_scan_lock`` is a no-op on a non-existent key so a
    # double-release is safe.
    release_scan_lock("backup")

    return {
        "timestamp":   ts,
        "status":      status,
        "dump_bytes":  dump_bytes,
        "elapsed_s":   round(elapsed, 1),
        "error":       error_msg,
    }
