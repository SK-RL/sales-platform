"""Workable's cross-employer job search (jobs.workable.com), F410.

Our ``workable`` source reads one employer's board at a time, so it only sees
employers we already know. This one searches every employer on Workable for
the roles the team works on. Measured on 24 Dec 2026: ~600 relevant remote
roles from ~160 employers, most of them not in the catalogue.

Public JSON behind Workable's own job search page, no key. robots.txt does not
disallow it. 20 results a page, pages follow ``nextPageToken``;
``day_range`` limits to recent postings, which matters because some
employers leave roles open for years.

A single synthetic board, slug ``__all__``; each job names its employer.
"""
from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from app.fetchers.base import BaseFetcher

logger = logging.getLogger(__name__)

API_URL = "https://jobs.workable.com/api/v1/jobs"

SEARCH_QUERIES: tuple[str, ...] = (
    "devops engineer", "site reliability engineer", "platform engineer",
    "cloud engineer", "infrastructure engineer", "kubernetes",
    "systems administrator", "security engineer", "cybersecurity",
    "security analyst", "devsecops",
)
DAY_RANGE = 30
MAX_PAGES = 15


class WorkableSearchFetcher(BaseFetcher):
    PLATFORM = "workable_search"

    def fetch(self, slug: str) -> list[dict]:
        client = self._get_client()
        jobs: dict[str, dict] = {}
        for query in SEARCH_QUERIES:
            params: dict[str, Any] = {"query": query, "workplace": "remote", "day_range": DAY_RANGE, "limit": 20}
            for _ in range(MAX_PAGES):
                try:
                    resp = client.get(API_URL, params=params)
                    resp.raise_for_status()
                    data = resp.json()
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("Workable search %r failed: %s", query, exc)
                    break
                raws = data.get("jobs") or []
                for raw in raws:
                    job = self._normalize(raw, slug)
                    if job:
                        jobs.setdefault(job["external_id"], job)
                token = data.get("nextPageToken")
                if not raws or not token:
                    break
                params = {**params, "pageToken": token}
        logger.info("Workable search fetched %d jobs", len(jobs))
        return list(jobs.values())

    def _normalize(self, raw: dict[str, Any], slug: str) -> dict | None:
        job_id = raw.get("id")
        title = (raw.get("title") or "").strip()
        company = raw.get("company") or {}
        name = (company.get("title") or "").strip()
        if not job_id or not title or not name or (raw.get("state") or "published") != "published":
            return None
        # "TELECOMMUTE" marks a remote job; the rest say where from.
        places = [p for p in raw.get("locations") or [] if isinstance(p, str) and p and p != "TELECOMMUTE"]
        remote = (raw.get("workplace") or "").lower() == "remote"
        location = "; ".join(places)
        body = "\n".join(
            raw.get(k) or "" for k in ("description", "requirementsSection", "benefitsSection")
        ).strip()
        return {
            "external_id": f"workable_search-{job_id}",
            "company_slug": re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"),
            "company_name": name,
            "title": title,
            "url": raw.get("url") or "",
            "platform": self.PLATFORM,
            "location_raw": f"Remote ({location})" if remote and location else location or ("Remote" if remote else ""),
            "remote_scope": "remote" if remote else (raw.get("workplace") or "").lower(),
            "department": raw.get("department") or "",
            "employment_type": raw.get("employmentType") or "",
            "posted_at": raw.get("created") or "",
            "raw_json": {
                "id": job_id, "company_name": name, "company_website": company.get("website") or "",
                "locations": places, "workplace": raw.get("workplace"), "description": body,
            },
        }
