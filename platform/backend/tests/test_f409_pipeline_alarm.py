"""F409 — an alarm for "no fresh jobs are arriving".

Scans stopped for weeks in Oct-Dec 2026 while every health check stayed
green: they looked at the servers, not at whether data was coming in.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("DATABASE_URL_SYNC", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET", "pytest-f409")


@pytest.mark.parametrize("active,fresh,status", [
    (0, 0, "unknown"), (900, 890, "ok"), (100, 80, "ok"), (100, 79, "stalled"), (900, 0, "stalled"),
])
def test_status(active, fresh, status):
    from app.services.pipeline_health import evaluate

    assert evaluate(active, fresh) == status


def test_the_window_covers_the_gap_between_scans():
    """Changing the scan times must force a look at the alarm."""
    from app.services.pipeline_health import FRESH_WINDOW
    from app.workers.celery_app import celery_app

    (entry,) = [e for e in celery_app.conf.beat_schedule.values()
                if e["task"] == "app.workers.tasks.scan_task.scan_all_platforms"]
    hours = sorted(entry["schedule"].hour)
    gap = max((b - a) % 24 or 24 for a, b in zip(hours, hours[1:] + hours[:1]))
    assert gap + 1 <= FRESH_WINDOW.total_seconds() / 3600 < 2 * gap


@pytest.mark.parametrize("status,backup_stale,code", [
    ("ok", False, 200), ("unknown", False, 200), ("stalled", False, 503), ("ok", True, 503),
])
def test_the_public_endpoint_answers_503_when_something_is_wrong(monkeypatch, status, backup_stale, code):
    from app import main
    from app.services import pipeline_health
    from tests._routes import registered_paths

    async def fake():
        return {"status": status, "backup_stale": backup_stale}

    monkeypatch.setattr(pipeline_health, "compute_public", fake)
    assert "/api/health/pipeline" in registered_paths()
    response = asyncio.run(main.health_pipeline())
    assert response.status_code == code and json.loads(response.body)["status"] == status
