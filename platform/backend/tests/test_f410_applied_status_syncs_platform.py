"""F410 -- marking an application Applied must update the whole platform.

Reported 2026-12-04 while preparing three applications for the operator to
review and submit. The platform has two routes that record "this was
applied to":

  * ``POST /applications/{id}/confirm-submitted`` (the browser skill), which
    upserts the Review, moves the Job to ``accepted``, creates or advances
    the company's pipeline card, and queues scoring feedback; and
  * the **Applied** button on the Applications page, which is
    ``PATCH /applications/{id}`` with ``{status: "applied"}``.

Only the first did any of that. The button flipped one column and stamped a
date. So an operator who submitted by hand and clicked Applied left the job
in the "new" queue (it kept being offered as a target), got no pipeline
card, and no review -- the platform was not "aware where we have applied".

The sync now lives in ``_sync_applied_to_platform`` and both routes call it.
These tests lock that, and lock the behaviours that were easy to get wrong:
the transition guard (re-saving must not re-run it), the F316 twin-listing
guard (a duplicate must not block the application being recorded), and the
fact that the pipeline card is created with the resume and the person who
applied.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("DATABASE_URL_SYNC", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET", "pytest-f410")

_SRC = (pathlib.Path(__file__).resolve().parents[1] / "app" / "api" / "v1" / "applications.py").read_text()


class _Result:
    def __init__(self, v):
        self.v = v

    def scalar_one_or_none(self):
        return self.v


class FakeDB:
    """Answers each SELECT by the table it reads from."""

    def __init__(self, **rows):
        self.rows = rows
        self.added: list = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, stmt):
        text = str(stmt).lower()
        for table, row in self.rows.items():
            if f"from {table}" in text:
                return _Result(row)
        raise AssertionError(f"unexpected query: {text[:120]}")

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _user():
    return SimpleNamespace(id=uuid.uuid4())


def _app(status="prepared"):
    return SimpleNamespace(
        id=uuid.uuid4(), job_id=uuid.uuid4(), resume_id=uuid.uuid4(), status=status,
        applied_at=None, submitted_at=None, notes=None, prepared_answers=[],
    )


def _job(status="new"):
    return SimpleNamespace(id=uuid.uuid4(), status=status, company_id=uuid.uuid4(), title="SRE")


def _run(coro):
    return asyncio.run(coro)


# --- the shared helper ---------------------------------------------------

def test_sync_creates_review_accepts_job_and_makes_a_pipeline_card():
    from app.api.v1 import applications as mod

    app, job, user = _app(), _job(), _user()
    company = SimpleNamespace(is_target=False)
    db = FakeDB(reviews=None, jobs=job, potential_clients=None, companies=company)
    issues: list[str] = []
    with mock.patch("app.api.v1.jobs._active_duplicates", new=mock.AsyncMock(return_value={})):
        card_id = _run(mod._sync_applied_to_platform(db, app, user, comment="Marked applied in the platform", issues=issues))

    assert job.status == "accepted", "the job must leave the new queue"
    assert company.is_target is True
    assert issues == []
    kinds = {type(o).__name__: o for o in db.added}
    review, card = kinds["Review"], kinds["PotentialClient"]
    assert review.decision == "accepted" and review.comment == "Marked applied in the platform"
    assert review.reviewer_id == user.id and review.job_id == app.job_id
    # The card must carry who applied and with which resume -- the pipeline
    # UI shows both, and they were blank before the fix on this route.
    assert card.applied_by == user.id and card.resume_id == app.resume_id
    assert card_id == card.id or card_id is None or isinstance(card_id, uuid.UUID)


def test_sync_upserts_an_existing_review_instead_of_inserting_a_duplicate():
    """uq_reviews_job_reviewer (F281): a previously rejected job must not 500."""
    from app.api.v1 import applications as mod

    prior = SimpleNamespace(decision="rejected", comment="old")
    db = FakeDB(reviews=prior, jobs=_job(), potential_clients=SimpleNamespace(resume_id=None, applied_by=None, id=uuid.uuid4()), companies=None)
    with mock.patch("app.api.v1.jobs._active_duplicates", new=mock.AsyncMock(return_value={})):
        _run(mod._sync_applied_to_platform(db, _app(), _user(), comment="Marked applied in the platform", issues=[]))
    assert prior.decision == "accepted"
    assert "superseded earlier decision: rejected" in prior.comment
    assert not any(type(o).__name__ == "Review" for o in db.added)


def test_sync_advances_an_existing_pipeline_card_without_creating_another():
    from app.api.v1 import applications as mod

    app, user = _app(), _user()
    card = SimpleNamespace(resume_id=None, applied_by=None, id=uuid.uuid4())
    db = FakeDB(reviews=None, jobs=_job(), potential_clients=card, companies=None)
    with mock.patch("app.api.v1.jobs._active_duplicates", new=mock.AsyncMock(return_value={})):
        got = _run(mod._sync_applied_to_platform(db, app, user, comment="x", issues=[]))
    assert got == card.id
    assert card.resume_id == app.resume_id and card.applied_by == user.id
    assert not any(type(o).__name__ == "PotentialClient" for o in db.added)


def test_twin_listing_is_reported_not_fatal_and_job_is_left_alone():
    """F316: a duplicate active listing blocks ``accepted``. The application
    still has to be recorded, so this is an issue string, not an error."""
    from app.api.v1 import applications as mod

    job = _job()
    db = FakeDB(reviews=None, jobs=job, potential_clients=None, companies=SimpleNamespace(is_target=False))
    issues: list[str] = []
    with mock.patch("app.api.v1.jobs._active_duplicates", new=mock.AsyncMock(return_value={job.id: uuid.uuid4()})):
        _run(mod._sync_applied_to_platform(db, _app(), _user(), comment="x", issues=issues))
    assert job.status == "new"
    assert any(i.startswith("job_status_not_advanced") for i in issues)


# --- the PATCH route -----------------------------------------------------

def _patch(app, status, db=None):
    from app.api.v1 import applications as mod
    from app.api.v1.applications import ApplicationUpdate

    db = db or FakeDB(applications=app)
    sync = mock.AsyncMock(return_value=uuid.uuid4())
    feedback = mock.AsyncMock(return_value=None)
    with mock.patch.object(mod, "_sync_applied_to_platform", sync), \
         mock.patch.object(mod, "_dispatch_review_feedback", feedback):
        out = _run(mod.update_application(app.id, ApplicationUpdate(status=status), _user_for(app), db))
    return out, sync, feedback, db


def _user_for(app):
    return SimpleNamespace(id=uuid.uuid4())


def test_patch_to_applied_runs_the_platform_sync_once():
    app = _app("prepared")
    out, sync, feedback, db = _patch(app, "applied")
    sync.assert_awaited_once()
    assert sync.await_args.kwargs["comment"] == "Marked applied in the platform"
    feedback.assert_awaited_once()
    assert out["status"] == "applied" and out["pipeline_entry_id"]
    assert app.applied_at is not None and db.commits == 1


def test_moving_past_applied_does_not_rerun_the_sync():
    """applied -> interview is an ordinary progression, not a new application."""
    app = _app("applied")
    _, sync, feedback, _ = _patch(app, "interview")
    sync.assert_not_awaited()
    feedback.assert_not_awaited()


def test_other_transitions_do_not_trigger_the_sync():
    for before, after in (("prepared", "needs_user"), ("prepared", "withdrawn"), ("in_flight", "submitted")):
        app = _app(before)
        _, sync, _, _ = _patch(app, after)
        sync.assert_not_awaited(), (before, after)


def test_a_commit_conflict_is_a_409_not_a_bare_500():
    from fastapi import HTTPException
    from sqlalchemy.exc import IntegrityError
    from app.api.v1 import applications as mod
    from app.api.v1.applications import ApplicationUpdate

    app = _app("prepared")
    db = FakeDB(applications=app)

    async def boom():
        raise IntegrityError("stmt", {}, Exception("dup"))

    db.commit = boom
    with mock.patch.object(mod, "_sync_applied_to_platform", mock.AsyncMock(return_value=None)):
        with pytest.raises(HTTPException) as e:
            _run(mod.update_application(app.id, ApplicationUpdate(status="applied"), _user(), db))
    assert e.value.status_code == 409
    assert db.rollbacks == 1


# --- both routes share one implementation -------------------------------

def test_both_routes_call_the_same_helper():
    """The regression itself: a second copy of this logic is how the UI path
    ended up without it."""
    assert _SRC.count("await _sync_applied_to_platform(") == 2
    assert _SRC.count("await _dispatch_review_feedback(") == 2
    confirm = _SRC[_SRC.index("async def confirm_submitted("):_SRC.index("async def _sync_applied_to_platform(")]
    assert "Applied via Claude routine" in confirm
    # The Review/Job/PotentialClient work must not be re-inlined in the handler.
    assert "PotentialClient(" not in confirm and "select(PotentialClient)" not in confirm
