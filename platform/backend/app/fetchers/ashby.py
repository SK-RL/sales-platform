from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from app.fetchers.base import BaseFetcher

logger = logging.getLogger(__name__)

API_URL = "https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"

_EMPLOYMENT = {"FullTime": "Full-time", "PartTime": "Part-time", "Intern": "Internship"}


class AshbyFetcher(BaseFetcher):
    """Fetch open positions from an Ashby job board."""

    PLATFORM = "ashby"

    def fetch(self, slug: str) -> list[dict]:
        client = self._get_client()
        url = API_URL.format(slug=slug)

        try:
            resp = client.get(url)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning("Ashby %s returned %s", slug, exc.response.status_code)
            return []
        except httpx.RequestError as exc:
            logger.warning("Ashby %s request failed: %s", slug, exc)
            return []

        data = resp.json()
        jobs: list[dict] = data.get("jobs", [])
        return [self._normalize(job, slug) for job in jobs]

    def _normalize(self, raw: dict[str, Any], slug: str) -> dict:
        location_name = raw.get("location") or raw.get("locationName") or ""
        if isinstance(location_name, dict):
            location_name = location_name.get("name", "")

        department = raw.get("departmentName") or raw.get("department") or ""
        if isinstance(department, dict):
            department = department.get("name", "")

        job_id = raw.get("id", "")
        job_url = raw.get("jobUrl") or raw.get("applyUrl") or ""
        if not job_url and job_id:
            job_url = f"https://jobs.ashbyhq.com/{slug}/{job_id}"

        # F410: the board API carries all of this; we used to drop it, so
        # every Ashby job had no date (and scored as if of unknown age) and
        # a remote role with an office location read as on-site.
        others = [
            (o.get("location") or "").strip()
            for o in raw.get("secondaryLocations") or [] if isinstance(o, dict)
        ]
        locations = [loc for loc in dict.fromkeys([location_name, *others]) if loc]
        remote_scope = self._detect_remote_scope(*locations)
        workplace = (raw.get("workplaceType") or "").lower()
        if not remote_scope:
            if workplace == "remote" or (raw.get("isRemote") is True and workplace != "hybrid"):
                remote_scope = "remote"
            elif workplace == "hybrid":
                remote_scope = "hybrid"

        return {
            "external_id": str(job_id),
            "company_slug": slug,
            "title": raw.get("title", ""),
            "url": job_url,
            "platform": self.PLATFORM,
            "location_raw": "; ".join(locations),
            "remote_scope": remote_scope,
            "department": department,
            "employment_type": _EMPLOYMENT.get(raw.get("employmentType") or "", raw.get("employmentType") or ""),
            "salary_range": ((raw.get("compensation") or {}).get("scrapeableCompensationSalarySummary") or ""),
            "posted_at": raw.get("publishedAt") or raw.get("publishedDate") or "",
            "raw_json": raw,
        }
