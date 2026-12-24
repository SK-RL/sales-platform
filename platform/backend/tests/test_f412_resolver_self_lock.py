"""F412 - the link resolver froze on a job whose employer posting it found.

It changed the job's row, then the lookup updated the same row through a
second connection: each waited for the other until the worker was killed,
every hour, on the same job. Needs two real Postgres connections to show.
"""
import os
import uuid

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("DATABASE_URL_SYNC", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET", "pytest-f412")


def test_employer_posting_taking_over_the_repost_does_not_lock(monkeypatch):
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.orm import sessionmaker

    from app.models.company import Company
    from app.models.job import Job
    from app.services import aggregator_resolver, company_lookup, own_link

    # A lock wait fails after 3s here instead of hanging the suite.
    engine = create_engine(os.environ["DATABASE_URL_SYNC"],
                           connect_args={"connect_timeout": 3, "options": "-c lock_timeout=3000"})
    try:
        ok = inspect(engine).has_table("jobs")
    except Exception:
        ok = False
    if not ok:
        pytest.skip("needs Postgres with the schema")
    make = sessionmaker(bind=engine)

    tag = uuid.uuid4().hex[:8]
    slug, title = f"f412-{tag}", "DevOps Engineer (Remote Opportunity)"
    ext = str(uuid.uuid4().int)[:10]
    raw = {"external_id": ext, "title": title, "url": f"https://boards.greenhouse.io/{slug}/jobs/{ext}",
           "location_raw": "Remote", "remote_scope": "remote", "raw_json": {"company_name": slug}}
    monkeypatch.setattr("app.workers.tasks._db.SyncSession", make)
    monkeypatch.setattr(own_link, "_fetch_board", lambda platform, s: [raw])
    monkeypatch.setattr(company_lookup, "probe_boards", lambda name, t, fetch=None: ("greenhouse", slug, raw))
    monkeypatch.setattr(aggregator_resolver, "resolve_page", lambda url: aggregator_resolver.Resolution("blocked"))

    session = make()
    try:
        company = Company(name=slug, slug=slug)
        session.add(company)
        session.flush()
        job = Job(external_id=f"rok-{tag}", company_id=company.id, title=title, platform="remoteok",
                  url="https://remoteok.com/x", status="new", raw_json={})
        session.add(job)
        session.commit()

        out = aggregator_resolver.resolve_job(session, job)

        assert out["status"] == "resolved", out
        assert out["resolved_job_id"] == str(job.id)  # the repost became the employer's posting
        assert (job.platform, job.external_id) == ("greenhouse", ext)
        assert job.apply_resolved_at is not None  # not picked again next hour
    finally:
        session.rollback()
        session.close()
        with engine.begin() as c:
            c.execute(text("delete from jobs where company_id in (select id from companies where slug=:s)"), {"s": slug})
            c.execute(text("delete from companies where slug=:s"), {"s": slug})
        engine.dispose()
