"""F411 - the seed crashed on duplicate boards, so new sources never appeared.

Two API processes seeded at once and inserted some boards twice. Every later
seed then died on the first duplicate, before reaching newly added entries.
Runs against a real Postgres: the lock and the duplicates are the point.
"""
import asyncio
import os
import uuid

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("DATABASE_URL_SYNC", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET", "pytest-f411")


def test_seed_survives_duplicates_and_parallel_runs(monkeypatch):
    from sqlalchemy import create_engine, inspect, text

    from app import seed_remote_companies as seed

    engine = create_engine(os.environ["DATABASE_URL_SYNC"], connect_args={"connect_timeout": 3})
    try:
        ok = inspect(engine).has_table("company_ats_boards")
    except Exception:
        ok = False
    if not ok:
        pytest.skip("needs Postgres with the schema")

    tag = uuid.uuid4().hex[:8]
    old, new = f"F411 Old {tag}", f"F411 New {tag}"
    monkeypatch.setattr(seed, "REMOTE_COMPANIES", [
        {"name": old, "platform": "greenhouse", "slug": f"old-{tag}"},
        {"name": new, "platform": "workable_search", "slug": f"new-{tag}"},
    ])

    from sqlalchemy.orm import Session

    from app.models.company import Company, CompanyATSBoard

    def boards(slug):
        with engine.connect() as c:
            return c.execute(text("select count(*) from company_ats_boards where slug=:s"), {"s": slug}).scalar()

    async def twice():
        await asyncio.gather(seed.seed_remote(), seed.seed_remote())

    try:
        with Session(engine) as s:
            company = Company(name=old, slug=f"f411-old-{tag}")
            s.add(company)
            s.flush()
            for _ in range(2):
                s.add(CompanyATSBoard(company_id=company.id, platform="greenhouse", slug=f"old-{tag}"))
            s.commit()
        asyncio.run(twice())
        assert boards(f"new-{tag}") == 1  # reached despite the duplicate, added once
        assert boards(f"old-{tag}") == 2  # existing rows untouched
    finally:
        with engine.begin() as c:
            c.execute(text("delete from companies where name in (:a, :b)"), {"a": old, "b": new})
        engine.dispose()
