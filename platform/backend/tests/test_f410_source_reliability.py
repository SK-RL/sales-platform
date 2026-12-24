"""F410 — jobs that were live on a source but missing, hidden or wrong here.

Measured on production, 24 Dec 2026: ~10% of the relevant jobs live on our
employers' boards were missing, ~4,150 live jobs were stuck as expired, and
288 rows named the wrong employer. Each rule below is one of the causes.

The matching rules run against real Postgres (CI has one), inside a
transaction that is always rolled back: the bugs were in how SQL lookups and
the partial UNIQUE index interact, which a mocked session cannot show.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("DATABASE_URL_SYNC", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET", "pytest-f410")

NOW = datetime.now(timezone.utc)


@pytest.fixture
def db():
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.orm import Session

    engine = create_engine(os.environ["DATABASE_URL_SYNC"], connect_args={"connect_timeout": 3})
    try:
        conn = engine.connect()
    except Exception:
        pytest.skip("needs Postgres")
    if not inspect(conn).has_table("jobs"):
        conn.close()
        pytest.skip("needs the schema")
    conn.rollback()
    outer = conn.begin()
    session = Session(bind=conn, join_transaction_mode="create_savepoint")
    yield session
    session.close()
    outer.rollback()
    conn.close()
    engine.dispose()


def _company(db, name="Acme", slug=None):
    from app.models.company import Company

    c = Company(name=name, slug=slug or f"{name.lower()}-{uuid.uuid4().hex[:8]}")
    db.add(c)
    db.flush()
    return c


def _board(db, company, platform="greenhouse", slug=None, **kw):
    from app.models.company import CompanyATSBoard

    b = CompanyATSBoard(company_id=company.id, platform=platform, slug=slug or f"s-{uuid.uuid4().hex[:8]}", **kw)
    db.add(b)
    db.flush()
    return b


def _raw(ext, title, url=None, **kw):
    return {"external_id": ext, "title": title, "url": url or f"https://example.com/{ext}",
            "location_raw": "Remote", "remote_scope": "remote", "raw_json": {"src": ext}, **kw}


def _upsert(db, company, board, raw, feed=None):
    from app.workers.tasks.scan_task import _upsert_job

    out = _upsert_job(db, company, board, raw, feed_ids=feed)
    db.flush()
    return out


def _jobs(db, company):
    from sqlalchemy import select

    from app.models.job import Job

    db.expire_all()
    return db.execute(select(Job).where(Job.company_id == company.id).order_by(Job.title)).scalars().all()


class TestMatching:
    def test_two_openings_for_the_same_role_on_one_board_are_both_kept(self, db):
        c = _company(db)
        b = _board(db, c)
        feed = {"g1", "g2"}
        assert _upsert(db, c, b, _raw("g1", "Senior Site Reliability Engineer, Storage"), feed) == "new"
        assert _upsert(db, c, b, _raw("g2", "Senior Site Reliability Engineer, Network"), feed) == "new"
        assert len(_jobs(db, c)) == 2

    def test_a_second_platform_still_collapses_but_only_one_posting_each(self, db):
        c = _company(db)
        gh, him = _board(db, c), _board(db, c, "himalayas", "__all__")
        _upsert(db, c, gh, _raw("g1", "Senior DevOps Engineer - Remote"))
        assert _upsert(db, c, him, _raw("h1", "Senior DevOps Engineer (US)")) == "updated"
        assert _upsert(db, c, him, _raw("h2", "Senior DevOps Engineer, Payments")) == "new"
        assert len(_jobs(db, c)) == 2

    def test_a_copy_never_replaces_the_employers_link(self, db):
        c = _company(db)
        gh, him = _board(db, c), _board(db, c, "himalayas", "__all__")
        _upsert(db, c, gh, _raw("g1", "DevOps Engineer", "https://boards.greenhouse.io/acme/jobs/1"))
        _upsert(db, c, him, _raw("h1", "DevOps Engineer", "https://himalayas.app/x"))
        (job,) = _jobs(db, c)
        assert (job.platform, job.external_id, job.url) == ("greenhouse", "g1", "https://boards.greenhouse.io/acme/jobs/1")
        assert job.raw_json["src"] == "g1" and job.raw_json["_also_seen_on"] == ["himalayas:h1"]

    def test_the_employers_posting_takes_over_a_copy(self, db):
        c = _company(db)
        gh, him = _board(db, c), _board(db, c, "himalayas", "__all__")
        _upsert(db, c, him, _raw("h1", "DevOps Engineer", "https://himalayas.app/x"))
        assert _upsert(db, c, gh, _raw("g1", "DevOps Engineer", "https://boards.greenhouse.io/acme/jobs/1")) == "updated"
        # and stays taken over when the copy is seen again
        assert _upsert(db, c, him, _raw("h1", "DevOps Engineer", "https://himalayas.app/x")) == "updated"
        (job,) = _jobs(db, c)
        assert (job.platform, job.external_id) == ("greenhouse", "g1")
        assert "greenhouse" in job.url and job.raw_json["_also_seen_on"] == ["himalayas:h1"]

    def test_a_job_listed_again_comes_back(self, db):
        c = _company(db)
        b = _board(db, c)
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"))
        (job,) = _jobs(db, c)
        job.status, job.expired_at = "expired", NOW
        db.flush()
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"))
        (job,) = _jobs(db, c)
        assert (job.status, job.expired_at) == ("new", None)

    def test_a_reviewers_rejection_is_never_undone(self, db):
        c = _company(db)
        b = _board(db, c)
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"))
        _jobs(db, c)[0].status = "rejected"
        db.flush()
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"))
        assert _jobs(db, c)[0].status == "rejected"

    def test_coming_back_onto_a_taken_title_refreshes_the_live_row(self, db):
        c = _company(db)
        b = _board(db, c)
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"))
        _jobs(db, c)[0].status = "expired"
        db.flush()
        _upsert(db, c, b, _raw("g2", "DevOps Engineer"), {"g2"})
        assert _upsert(db, c, b, _raw("g1", "DevOps Engineer"), {"g1", "g2"}) == "updated"
        assert sorted((j.external_id, j.status) for j in _jobs(db, c)) == [("g1", "expired"), ("g2", "new")]

    def test_coming_back_when_the_live_row_is_gone_from_the_board(self, db):
        """The live row takes the id, which the expired row still owned."""
        c = _company(db)
        b = _board(db, c)
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"))
        _jobs(db, c)[0].status = "expired"
        db.flush()
        _upsert(db, c, b, _raw("g2", "DevOps Engineer"), {"g2"})
        assert _upsert(db, c, b, _raw("g1", "DevOps Engineer"), {"g1"}) == "updated"
        assert sorted((j.external_id, j.status) for j in _jobs(db, c)) == [("g1", "new"), ("g2", "expired")]

    def test_coming_back_when_a_copy_holds_the_title(self, db):
        c = _company(db)
        gh, him = _board(db, c), _board(db, c, "himalayas", "__all__")
        _upsert(db, c, gh, _raw("g1", "DevOps Engineer"))
        job = _jobs(db, c)[0]
        job.status, job.expired_at = "expired", NOW - timedelta(days=40)
        db.flush()
        assert _upsert(db, c, him, _raw("h1", "DevOps Engineer")) == "new"
        assert _upsert(db, c, gh, _raw("g1", "DevOps Engineer")) == "updated"
        assert sorted((j.platform, j.external_id, j.status) for j in _jobs(db, c)) == [
            ("greenhouse", "g1", "new"), ("himalayas", "h1", "expired")]

    def test_a_retitled_job_that_collides_does_not_fail_the_scan(self, db):
        c = _company(db)
        b = _board(db, c)
        feed = {"g1", "g2"}
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"), feed)
        _upsert(db, c, b, _raw("g2", "Cloud Engineer"), feed)
        assert _upsert(db, c, b, _raw("g2", "DevOps Engineer"), feed) == "updated"  # used to raise

    def test_same_title_reposted_under_a_new_id_moves_to_it(self, db):
        c = _company(db)
        b = _board(db, c)
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"), {"g1"})
        _upsert(db, c, b, _raw("g2", "DevOps Engineer"), {"g2"})
        (job,) = _jobs(db, c)
        assert (job.external_id, job.url) == ("g2", "https://example.com/g2")

    def test_same_title_in_another_city_leaves_the_row_alone(self, db):
        c = _company(db)
        b = _board(db, c)
        feed = {"g1", "g2"}
        _upsert(db, c, b, _raw("g1", "DevOps Engineer"), feed)
        _upsert(db, c, b, _raw("g2", "DevOps Engineer"), feed)
        (job,) = _jobs(db, c)
        assert (job.external_id, job.url) == ("g1", "https://example.com/g1")

    def test_a_copy_of_a_job_the_employer_closed_is_not_added(self, db):
        c = _company(db)
        gh, him = _board(db, c), _board(db, c, "himalayas", "__all__")
        _upsert(db, c, gh, _raw("g1", "DevOps Engineer"))
        (job,) = _jobs(db, c)
        job.status, job.expired_at = "expired", NOW
        db.flush()
        assert _upsert(db, c, him, _raw("h1", "DevOps Engineer")) == "skipped"
        gh.is_active = False  # we no longer read the employer's board: trust the copy
        db.flush()
        assert _upsert(db, c, him, _raw("h1", "DevOps Engineer")) == "new"

    def test_an_old_sheet_row_is_not_revived_by_still_being_in_the_sheet(self, db):
        c = _company(db)
        b = _board(db, c, "google_sheet")
        _upsert(db, c, b, _raw("s1", "DevOps Engineer"))
        (job,) = _jobs(db, c)
        job.status, job.first_seen_at = "expired", NOW - timedelta(days=90)
        db.flush()
        assert _upsert(db, c, b, _raw("s1", "DevOps Engineer")) == "skipped"
        assert _jobs(db, c)[0].status == "expired"

    def test_long_fields_are_clipped_and_a_missing_date_is_filled_in(self, db):
        c = _company(db)
        b = _board(db, c, "dover")
        assert _upsert(db, c, b, _raw("d1", "DevOps Engineer", location_raw="Remote; " * 200)) == "new"
        _upsert(db, c, b, _raw("d1", "DevOps Engineer", posted_at="2026-11-01T10:00:00Z"))
        (job,) = _jobs(db, c)
        assert job.posted_at.date().isoformat() == "2026-11-01"


class TestHimalayasIds:
    def _raw(self, company, job="devops-engineer"):
        from app.fetchers.himalayas import HimalayasFetcher

        return HimalayasFetcher()._normalize(
            {"title": "DevOps Engineer", "companyName": company.title(), "companySlug": company,
             "guid": f"https://himalayas.app/companies/{company}/jobs/{job}"}, "")

    def test_the_employer_is_part_of_the_id(self):
        assert self._raw("ripjar")["external_id"] == "himalayas-ripjar--devops-engineer"
        assert self._raw("drexel")["external_id"] != self._raw("ripjar")["external_id"]

    def test_an_old_row_is_adopted_only_by_its_own_employer(self, db):
        drexel, ripjar = _company(db, "Drexel"), _company(db, "Ripjar")
        b = _board(db, drexel, "himalayas", "__all__")
        _upsert(db, drexel, b, _raw("himalayas-devops-engineer", "DevOps Engineer"))
        assert _upsert(db, ripjar, b, self._raw("ripjar")) == "new"
        assert _upsert(db, drexel, b, self._raw("drexel")) == "updated"
        assert [j.external_id for j in _jobs(db, drexel)] == ["himalayas-drexel--devops-engineer"]
        assert [j.external_id for j in _jobs(db, ripjar)] == ["himalayas-ripjar--devops-engineer"]


class _Feed:
    """A fetcher stand-in."""

    def __init__(self, jobs=(), failure="", details=None):
        self.jobs, self.transient_failure, self.details, self.asked = list(jobs), failure, details or {}, []

    def fetch(self, slug):
        return list(self.jobs)

    def fetch_one(self, slug, ext):
        self.asked.append(ext)
        return self.details.get(ext)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class TestBoardScan:
    def _scan(self, db, board, feed, monkeypatch):
        from app.workers.tasks import scan_task

        monkeypatch.setattr(scan_task, "_get_fetcher_for_platform", lambda p: feed)
        return scan_task._scan_board(db, board)

    def test_an_outage_is_not_an_empty_board(self, db, monkeypatch):
        b = _board(db, _company(db), consecutive_zero_scans=14)
        stats = self._scan(db, b, _Feed(failure="HTTP 503 from x"), monkeypatch)
        assert stats["errors"] == 1 and "503" in stats["error_message"]
        assert b.is_active and b.consecutive_zero_scans == 14 and b.last_scanned_at is None

    def test_five_days_of_empty_answers_switch_a_board_off(self, db, monkeypatch):
        b = _board(db, _company(db), consecutive_zero_scans=13)
        self._scan(db, b, _Feed(), monkeypatch)
        assert b.is_active
        self._scan(db, b, _Feed(), monkeypatch)
        assert not b.is_active and b.deactivated_reason.startswith("auto:")

    def test_duplicate_employer_names_do_not_lose_the_job(self, db, monkeypatch):
        name = f"Twin {uuid.uuid4().hex[:6]}"
        first, _ = _company(db, name, f"a-{uuid.uuid4().hex}"), _company(db, name, f"b-{uuid.uuid4().hex}")
        b = _board(db, _company(db), "workable_search", "__all__")
        stats = self._scan(db, b, _Feed([{**_raw(f"w-{uuid.uuid4()}", "DevOps Engineer"), "company_name": name}]), monkeypatch)
        assert (stats["new_jobs"], stats["errors"]) == (1, 0) and len(_jobs(db, first)) == 1

    def test_missing_descriptions_are_fetched_once(self, db, monkeypatch):
        c = _company(db)
        b = _board(db, c, "dover")
        ext = f"dover-{uuid.uuid4()}"
        detail = {ext: {"raw_json": {"description": "<p>Run Kubernetes clusters</p>"}, "posted_at": "2026-12-01"}}
        feed = _Feed([_raw(ext, "DevOps Engineer"), _raw(f"dover-{uuid.uuid4()}", "Office Manager")], details=detail)
        self._scan(db, b, feed, monkeypatch)
        self._scan(db, b, feed, monkeypatch)
        assert feed.asked == [ext]  # relevant only, and not again once we have it

    def test_one_read_serves_duplicate_boards_and_employers_come_first(self, db):
        from app.workers.tasks.scan_task import _distinct_boards

        c = _company(db)
        agg = _board(db, c, "himalayas", "__all__")
        a, dup = _board(db, c, slug="honeycomb"), _board(db, _company(db), slug="Honeycomb")
        assert _distinct_boards([agg, a, dup]) == [(a, [dup]), (agg, [])]

    def test_prefetch_keeps_order_and_reports_errors(self, db, monkeypatch):
        from app.workers.tasks import scan_task

        c = _company(db)
        boards = [_board(db, c, slug=f"b{i}") for i in range(12)]

        class F(_Feed):
            def fetch(self, slug):
                if slug == "b5":
                    raise RuntimeError("boom")
                return [slug]

        monkeypatch.setattr(scan_task, "_get_fetcher_for_platform", lambda p: F())
        got = []
        for board, _d, pre in scan_task._iter_prefetched([(b, []) for b in boards]):
            try:
                got.append(pre.fetch(board.slug)[0])
            except RuntimeError as exc:
                got.append(str(exc))
        assert got == [f"b{i}" if i != 5 else "boom" for i in range(12)]


class TestRecheck:
    def _run(self, monkeypatch, db, fetch):
        from app.workers.tasks import scan_task

        class F(_Feed):
            def fetch(self, slug):
                return fetch(slug)

        monkeypatch.setattr(scan_task, "SyncSession", lambda: db)
        monkeypatch.setattr(db, "close", lambda: None)
        monkeypatch.setattr(scan_task, "_get_fetcher_for_platform", lambda p: F())
        return scan_task.recheck_inactive_boards()

    def test_only_boards_we_switched_off_come_back(self, db, monkeypatch):
        c, off = _company(db), {"is_active": False, "consecutive_zero_scans": 15}
        live = _board(db, c, slug="live", deactivated_reason="auto: 5 consecutive zero-job scans", **off)
        gone = _board(db, c, slug="gone", deactivated_reason="auto: 5 consecutive zero-job scans", **off)
        paused = _board(db, c, slug="paused", deactivated_reason="admin: paused", **off)
        out = self._run(monkeypatch, db, lambda slug: [] if slug == "gone" else [{"id": 1}])
        assert "greenhouse/live" in out["reactivated"] and "greenhouse/paused" not in out["reactivated"]
        assert (live.is_active, live.consecutive_zero_scans, gone.is_active, paused.is_active) == (True, 0, False, False)


class TestExpiry:
    def _closed(self, db, **board):
        from sqlalchemy import select

        from app.models.job import Job
        from app.workers.tasks.maintenance_task import _closed_on_own_board

        c = _company(db)
        platform = board.pop("platform", "greenhouse")
        b = _board(db, c, platform, **{"last_scanned_at": NOW, **board})
        _upsert(db, c, b, _raw(f"g-{uuid.uuid4()}", "DevOps Engineer"))
        _jobs(db, c)[0].last_seen_at = NOW - timedelta(days=3)
        db.flush()
        return bool(db.execute(select(Job.id).where(Job.company_id == c.id, _closed_on_own_board(NOW))).all())

    def test_gone_from_a_healthy_board_means_closed(self, db):
        assert self._closed(db)

    @pytest.mark.parametrize("board", [
        {"last_scanned_at": NOW - timedelta(days=2)}, {"last_scanned_at": None},
        {"consecutive_zero_scans": 1}, {"is_active": False}, {"platform": "himalayas"},
    ])
    def test_otherwise_we_cannot_tell(self, db, board):
        assert not self._closed(db, **board)


class TestTransport:
    def _get(self, monkeypatch, answers):
        from app.fetchers import base

        waits, queue = [], list(answers)

        def answer(self, request):
            a = queue.pop(0)
            if isinstance(a, Exception):
                raise a
            return httpx.Response(a[0], headers=a[1], request=request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
        monkeypatch.setattr(base.time, "sleep", waits.append)
        t = base.RetryingTransport()
        with httpx.Client(transport=t) as c:
            try:
                status = c.get("https://x.test/").status_code
            except httpx.HTTPError as exc:
                status = type(exc).__name__
        return status, t.failure, waits

    def test_a_short_outage_is_retried(self, monkeypatch):
        assert self._get(monkeypatch, [(503, {}), (200, {})]) == (200, "", [2.0])

    def test_it_waits_as_long_as_it_is_told_within_reason(self, monkeypatch):
        assert self._get(monkeypatch, [(429, {"retry-after": "9"}), (429, {"retry-after": "900"}), (200, {})])[2] == [9.0, 30.0]

    def test_a_lasting_outage_is_remembered(self, monkeypatch):
        assert self._get(monkeypatch, [(502, {})] * 3)[:2] == (502, "HTTP 502 from x.test")
        assert self._get(monkeypatch, [httpx.ConnectError("no")] * 3)[:2] == ("ConnectError", "ConnectError from x.test")

    def test_not_found_is_an_answer(self, monkeypatch):
        assert self._get(monkeypatch, [(404, {})]) == (404, "", [])


@pytest.mark.parametrize("value,expected", [
    ("2026-12-19T06:47:34.720+00:00", "2026-12-19"), ("2026-12-01 10:00:00 UTC", "2026-12-01"),
    ("Tue, 01 Dec 2026 10:00:00 +0000", "2026-12-01"), (1796083200, "2026-12-01"), (1796083200000, "2026-12-01"),
    ("1796083200", "2026-12-01"), ("2026-12-01", "2026-12-01"),
    ("", None), (None, None), ("last week", None), ("2099-01-01", None), (0, None),
])
def test_posting_dates_in_every_shape_our_sources_use(value, expected):
    from app.utils.sources import parse_posted_at

    got = parse_posted_at(value)
    assert (got.date().isoformat() if got else None) == expected


@pytest.mark.parametrize("location,policy,countries", [
    ("Sweden (Remote)", "country_restricted", ["SE"]), ("Belgium", "country_restricted", ["BE"]),
    ("Austria, Belgium, Bulgaria", "country_restricted", ["AT", "BE", "BG"]),
    ("Bosnia and Herzegovina, Serbia", "country_restricted", ["BA", "RS"]),
    ("Remote (Philadelphia, PA)", "country_restricted", ["US"]), ("Baltimore, MD (Remote)", "country_restricted", ["US"]),
    ("Remote, Washington D.C.", "country_restricted", ["US"]), ("Atlanta, Georgia", "country_restricted", ["US"]),
    ("Georgia", "country_restricted", ["GE"]), ("Remote International", "worldwide", []),
    ("Remote APAC", "region_restricted", []), ("Asia Only", "region_restricted", []),
    ("Berlin, DE", "unknown", []), ("Dublin", "unknown", []),
])
def test_remote_locations_are_read(location, policy, countries):
    from app.workers.tasks._role_matching import classify_remote_policy

    assert classify_remote_policy(location, "remote") == (policy, countries)


def test_open_to_every_country_is_worldwide():
    from app.fetchers.himalayas import HimalayasFetcher

    raw = {"title": "SRE", "companySlug": "a", "guid": "https://himalayas.app/companies/a/jobs/sre"}
    f = HimalayasFetcher()
    assert f._normalize({**raw, "locationRestrictions": [f"C{i}" for i in range(148)]}, "")["location_raw"] == "Worldwide"
    assert f._normalize({**raw, "locationRestrictions": ["Albania", "Austria", "Belgium", "Spain"]}, "")["location_raw"].endswith("Spain")


@pytest.mark.parametrize("title,cluster", [
    ("Chef(fe) cuisinier(ère) pour donner des cours de cuisine", ""), ("Chef DevOps Engineer", "infra"),
    ("MiFID Compliance Officer", ""), ("Facility Security Officer", ""), ("Security Officer Trainee", ""),
    ("Information Security Officer", "security"), ("Chief Security Officer", "security"),
    ("Chief Information Security Officer", "security"), ("Physical Security Manager", ""),
    ("Senior Verification Engineer, SoC", ""), ("SOC Analyst II", "security"),
    ("SAP Public Cloud Consultant", ""), ("Senior Consultant Genesys Cloud Engineer", ""),
    ("Finance Systems Engineer", ""), ("Systems Engineer", "infra"),
    ("DevOps Engineer, Developer Relations", "infra"), ("Systems Administrator - Supply Chain", "infra"),
])
def test_words_shared_with_other_professions(title, cluster):
    from app.workers.tasks._role_matching import match_role

    assert match_role(title)["role_cluster"] == cluster


def test_workable_search_reads_a_posting():
    from app.fetchers.workable_search import WorkableSearchFetcher

    job = WorkableSearchFetcher()._normalize({
        "id": "abc", "title": "DevOps Engineer", "state": "published", "description": "<p>About</p>",
        "requirementsSection": "<p>Kubernetes</p>", "url": "https://jobs.workable.com/view/x", "workplace": "remote",
        "locations": ["TELECOMMUTE", "Cyprus"], "created": "2026-12-21T15:09:55.957Z",
        "company": {"title": "Arival Bank", "website": "https://arival.com/"}}, "__all__")
    assert (job["company_name"], job["company_slug"], job["location_raw"]) == ("Arival Bank", "arival-bank", "Remote (Cyprus)")
    assert "Kubernetes" in job["raw_json"]["description"]


def test_a_new_source_is_known_everywhere_it_must_be():
    from typing import get_args

    from app.fetchers import FETCHER_MAP
    from app.schemas.job import PlatformFilter
    from app.seed_remote_companies import REMOTE_COMPANIES
    from app.workers.tasks._scoring import SOURCE_TIERS

    assert "workable_search" in FETCHER_MAP and "workable_search" in get_args(PlatformFilter)
    assert "workable_search" in SOURCE_TIERS and any(r["platform"] == "workable_search" for r in REMOTE_COMPANIES)


class TestBackup:
    def _dir(self, root, name, complete):
        d = root / name
        d.mkdir()
        (d / "jobplatform.pgdump").write_bytes(b"x")
        if complete:
            (d / "manifest.json").write_text("{}")

    def test_failed_backups_never_push_out_good_ones(self, tmp_path):
        from app.workers.tasks.backup_task import _rotate

        for n, ok in (("20261109_0", 1), ("20261121_0", 1), ("20261122_0", 1), ("20261221_0", 0), ("20261222_0", 0), ("20261223_0", 0)):
            self._dir(tmp_path, n, ok)
        assert _rotate(tmp_path, 2) == 1
        assert sorted(d.name for d in tmp_path.iterdir()) == ["20261121_0", "20261122_0", "20261221_0", "20261222_0", "20261223_0"]

    def test_it_refuses_to_fill_the_disk(self, tmp_path, monkeypatch):
        from app.workers.tasks import backup_task

        self._dir(tmp_path, "20261122_0", True)
        monkeypatch.setattr(backup_task.shutil, "disk_usage", lambda p: type("U", (), {"free": 0})())
        with pytest.raises(RuntimeError, match="not enough disk"):
            backup_task._require_space(tmp_path)


class TestEnrichment:
    def test_no_mail_server_checks_when_port_25_is_blocked(self, db, monkeypatch):
        from app.services.enrichment import orchestrator as o

        c = _company(db)
        c.website = "https://acme.test"
        res = type("R", (), {"success": True, "error": "", "data": {}, "company_data": {}, "contacts": [
            {"first_name": "Ada", "last_name": "Lovelace", "title": "CTO"}] * 3, "offices": [
            {"label": "<tt:name>London</tt:name>", "city": "<tt:address>x</tt:address>" * 60, "country": "GB"}]})()
        monkeypatch.setattr(o, "port25_reachable", lambda: False)
        for name in ("scrape_company_website", "enrich_from_internal_data", "scrape_crunchbase_funding",
                     "find_linkedin_people", "search_company_leadership"):
            monkeypatch.setattr(o, name, lambda *a, **k: res)
        monkeypatch.setattr(o, "get_clearbit_logo", lambda d: "")
        monkeypatch.setattr(o, "detect_email_pattern", lambda *a: pytest.fail("guessed an address it cannot check"))
        o.run_enrichment(db, c)
        assert c.enrichment_status == "enriched"

    def test_the_time_limit_gets_through(self, db, monkeypatch):
        from celery.exceptions import SoftTimeLimitExceeded

        from app.services.enrichment import orchestrator as o

        c = _company(db)
        c.website = "https://acme.test"

        def late(*a, **k):
            raise SoftTimeLimitExceeded()

        monkeypatch.setattr(o, "enrich_from_internal_data", late)
        with pytest.raises(SoftTimeLimitExceeded):
            o.run_enrichment(db, c)


def test_health_flags_missing_backups(db):
    """Runs the real queries through a thin async shim over the test session."""
    import asyncio

    from app.models.scan import ScanLog
    from app.services import pipeline_health

    class Shim:
        async def execute(self, q):
            return db.execute(q)

    def check():
        return asyncio.run(pipeline_health.compute(Shim()))

    db.query(ScanLog).filter(ScanLog.platform == "backup").delete()
    assert check()["backup_stale"] is False  # never ran: a fresh install
    db.add(ScanLog(source="backup/a", platform="backup", completed_at=NOW, errors=1))
    db.flush()
    assert check()["backup_stale"] is True
    db.add(ScanLog(source="backup/b", platform="backup", completed_at=NOW, errors=0))
    db.flush()
    assert check()["backup_stale"] is False
