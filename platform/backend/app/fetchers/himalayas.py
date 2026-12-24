"""Fetch open positions from Himalayas.app public API."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.fetchers.base import BaseFetcher

logger = logging.getLogger(__name__)

# Browse feed, newest first: https://himalayas.app/jobs/api
# 20 jobs a page whatever ``limit`` says. ``offset`` is deprecated and will be
# removed (announced 21 Aug 2026), so pages follow ``nextCursor``.
API_URL = "https://himalayas.app/jobs/api"
SEARCH_URL = "https://himalayas.app/jobs/api/search"

# F410. The feed holds ~120k jobs and answers 429 after ~240 pages, so "read
# it all" always meant "stop wherever the rate limit hits". Read a fixed
# window instead: scans run every 8h, so 26h covers three missed ones.
FEED_WINDOW = timedelta(hours=26)

# The roles the team works on, searched directly. This is what finds a
# relevant job the browse window missed (after an outage, say).
SEARCH_QUERIES: tuple[str, ...] = (
    "devops", "site reliability", "platform engineer", "cloud engineer",
    "infrastructure engineer", "kubernetes", "security engineer",
    "devsecops", "cybersecurity", "security analyst",
)
SEARCH_PAGES = 3


def external_id_for(company_slug: str, job_slug: str) -> str:
    """The employer is part of the id. Job slugs alone repeat across
    employers ("devops-engineer"), and the second employer's job used to
    overwrite the first's: 288 live rows named the wrong company."""
    return f"himalayas-{company_slug}--{job_slug}"


class HimalayasFetcher(BaseFetcher):
    """Fetch open positions from Himalayas.app."""

    PLATFORM = "himalayas"

    # Safety ceiling on one scan (regression finding 17), in case dates or
    # the cursor ever stop bounding the walk.
    _MAX_JOBS_PER_SCAN = 20000

    def fetch(self, slug: str) -> list[dict]:
        whole_board = slug == "__all__"
        jobs: dict[str, dict] = {}

        def _add(raws: list[dict]) -> None:
            for raw in raws:
                job = self._normalize(raw, "" if whole_board else slug)
                jobs.setdefault(job["external_id"], job)

        params: dict[str, Any] = {} if whole_board else {"company_slug": slug}
        oldest = (datetime.now(timezone.utc) - FEED_WINDOW).timestamp() if whole_board else 0
        read = 0
        while read < self._MAX_JOBS_PER_SCAN:
            data = self._page(API_URL, params, slug)
            raws = (data or {}).get("jobs") or []
            if not raws:
                break
            _add(raws)
            read += len(raws)
            dates = [r["pubDate"] for r in raws if isinstance(r.get("pubDate"), (int, float))]
            if dates and max(dates) < oldest:
                break
            cursor = data.get("nextCursor")
            if not cursor or cursor == params.get("cursor"):
                break
            params = {**params, "cursor": cursor}

        if whole_board:
            for query in SEARCH_QUERIES:
                for page in range(1, SEARCH_PAGES + 1):
                    data = self._page(SEARCH_URL, {"q": query, "sort": "recent", "page": page}, slug)
                    raws = (data or {}).get("jobs") or []
                    _add(raws)
                    if len(raws) < 20:
                        break
        logger.info("Himalayas %s fetched %d jobs", slug, len(jobs))
        return list(jobs.values())

    def _page(self, url: str, params: dict, slug: str) -> dict | None:
        try:
            resp = self._get_client().get(url, params=params)
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPStatusError as exc:
            logger.warning("Himalayas %s returned %s", slug, exc.response.status_code)
            return None
        except (httpx.RequestError, ValueError) as exc:
            logger.warning("Himalayas %s request failed: %s", slug, exc)
            return None
        return data if isinstance(data, dict) else None

    def _normalize(self, raw: dict[str, Any], slug: str) -> dict:
        title = raw.get("title", "")
        company_name = raw.get("companyName", "") or ""
        company_slug = raw.get("companySlug", slug) or slug

        # Location
        location_parts = []
        if raw.get("location"):
            location_parts.append(raw["location"])
        elif raw.get("locationRestrictions"):
            restrictions = raw["locationRestrictions"]
            if isinstance(restrictions, list):
                # F410: alphabetical, and "open to everyone" is spelled out
                # as 100+ countries. Keeping three turned those into
                # "Afghanistan, Albania, Algeria".
                if len(restrictions) >= 100:
                    location_parts.append("Worldwide")
                else:
                    location_parts.extend(str(r) for r in restrictions)

        location_raw = ", ".join(location_parts) if location_parts else ""

        # URL — API changed: now uses applicationLink / guid
        job_url = (
            raw.get("applicationLink", "")
            or raw.get("guid", "")
            or raw.get("applicationUrl", "")
            or raw.get("url", "")
        )

        guid = (raw.get("guid") or "").rstrip("/")
        m = re.search(r"/companies/([^/?#]+)/jobs/([^/?#]+)", guid)
        if m:
            company_slug = raw.get("companySlug") or m.group(1)
            job_slug = m.group(2)
        else:
            job_slug = guid.split("/")[-1] or title.lower().replace(" ", "-")[:100]

        # Department / category — use parentCategories first
        parent_cats = raw.get("parentCategories", [])
        categories = raw.get("categories", [])
        department = ""
        if isinstance(parent_cats, list) and parent_cats:
            department = parent_cats[0]
        elif isinstance(categories, list) and categories:
            department = categories[0]

        # Employment type
        employment_type = raw.get("employmentType", "") or raw.get("type", "") or ""

        # Salary
        salary_parts = []
        currency = raw.get("currency", "")
        min_sal = raw.get("minSalary")
        max_sal = raw.get("maxSalary")
        if currency and (min_sal or max_sal):
            if min_sal and max_sal:
                salary_parts.append(f"{currency} {min_sal} - {max_sal}")
            elif min_sal:
                salary_parts.append(f"{currency} {min_sal}+")
            elif max_sal:
                salary_parts.append(f"Up to {currency} {max_sal}")
        salary_range = " ".join(salary_parts) if salary_parts else ""

        # Remote scope — Himalayas jobs are remote-first
        remote_scope = self._detect_remote_scope(location_raw)
        if not remote_scope:
            remote_scope = "remote"

        # Posted date — pubDate is now a unix timestamp
        posted_at_raw = raw.get("pubDate", "") or raw.get("publishedAt", "")
        posted_at = ""
        if isinstance(posted_at_raw, (int, float)) and posted_at_raw > 1000000000:
            posted_at = datetime.fromtimestamp(posted_at_raw, tz=timezone.utc).isoformat()
        elif isinstance(posted_at_raw, str) and posted_at_raw:
            posted_at = posted_at_raw

        return {
            "external_id": external_id_for(company_slug, job_slug),
            # Rows from before F410; adopted only for the same employer.
            "legacy_external_id": f"himalayas-{job_slug}",
            "company_slug": company_slug,
            # F340 regression fix: pre-fix the Himalayas fetcher
            # omitted ``company_name`` from its return dict. The
            # downstream aggregator-resolution path in
            # ``scan_task.py`` had to fall back to
            # ``raw_json.companyName``, which sometimes carries a
            # stale / wrong value while ``companySlug`` (used by
            # the public URL) is correct. The scanner then derived
            # the lookup slug from the wrong name and bound the job
            # to a different Company row (user feedback 2026-04-29:
            # "showing about 'Senior Cloud Engineer' job at 'Ähdus
            # Technology' but it is showing the job details of a
            # different company"). Surfacing ``company_name``
            # explicitly here lets the scanner ALSO use it for
            # display while preferring ``companySlug`` for binding.
            "company_name": company_name,
            "title": title,
            "url": job_url,
            "platform": self.PLATFORM,
            "location_raw": location_raw,
            "remote_scope": remote_scope,
            "department": department,
            "employment_type": employment_type,
            "salary_range": salary_range,
            "posted_at": posted_at,
            "raw_json": raw,
        }
