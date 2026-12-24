import logging
import time
from abc import ABC, abstractmethod
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# F410: answers that mean "ask again", as opposed to "there is nothing here".
_TRANSIENT_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})


class RetryingTransport(httpx.HTTPTransport):
    """Retries short outages, and remembers one that did not clear (F410).

    Every fetcher turns an HTTP error into an empty list, which the scanner
    then read as "this employer has no jobs": five in a row switched the
    board off for good. ``failure`` lets the scanner tell the two apart.
    Only reads are retried, except on a refusal (429), where nothing ran.
    """

    MAX_ATTEMPTS = 3
    MAX_WAIT_S = 30.0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.failure: str = ""

    def _wait(self, attempt: int, retry_after: str = "") -> None:
        delay = 2.0 * (2 ** attempt)
        if retry_after.strip().isdigit():
            delay = max(delay, float(retry_after))
        time.sleep(min(delay, self.MAX_WAIT_S))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        for attempt in range(self.MAX_ATTEMPTS):
            last = attempt == self.MAX_ATTEMPTS - 1
            try:
                response = super().handle_request(request)
            except httpx.TransportError as exc:
                if last or request.method != "GET":
                    self.failure = f"{type(exc).__name__} from {request.url.host}"
                    raise
                self._wait(attempt)
                continue
            if response.status_code not in _TRANSIENT_STATUS:
                return response
            if last or (request.method != "GET" and response.status_code != 429):
                self.failure = f"HTTP {response.status_code} from {request.url.host}"
                return response
            retry_after = response.headers.get("retry-after", "")
            response.close()
            logger.info("HTTP %s from %s; retrying", response.status_code, request.url.host)
            self._wait(attempt, retry_after)
        raise AssertionError("unreachable")


class BaseFetcher(ABC):
    """Abstract base class for ATS board fetchers."""

    PLATFORM: str = ""

    def __init__(self, client: Optional[httpx.Client] = None):
        self._client = client
        self._own_client = client is None

    # Browser-ish UA so bot-detection (Cloudflare, Akamai) doesn't auto-block
    # us on first request. Some platforms (Wellfound) still block this — that
    # is a per-fetcher problem, not a base-client problem.
    _DEFAULT_UA = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )

    def _get_client(self) -> httpx.Client:
        """Return the injected client or create a new one."""
        if self._client:
            return self._client
        if getattr(self, "_created_client", None) is not None:
            return self._created_client
        self._transport = RetryingTransport()
        self._created_client = httpx.Client(
            timeout=30,
            follow_redirects=True,
            transport=self._transport,
            headers={"User-Agent": self._DEFAULT_UA},
        )
        return self._created_client

    @property
    def transient_failure(self) -> str:
        """Why a request failed for a reason that says nothing about the
        board (rate limit, outage, network), or ""."""
        return getattr(getattr(self, "_transport", None), "failure", "") or ""

    @abstractmethod
    def fetch(self, slug: str) -> list[dict]:
        """Fetch all jobs from a company's board.

        Returns a list of normalized job dicts with keys:
            external_id, company_slug, title, url, platform,
            location_raw, remote_scope, department, raw_json
        """

    def fetch_one(self, slug: str, external_id: str) -> Optional[dict]:
        """Fetch a single job by its (slug, external_id) pair.

        Used by ``POST /jobs/submit-link`` (Feature A — manual link
        submission) so a pasted URL resolves to exactly one upsertable
        job dict without paging through an entire board.

        Default implementation: call :meth:`fetch` and filter. Cheap
        and safe for small boards (Lever, Ashby, Recruitee), but
        expensive on large Greenhouse boards where a single-job API
        endpoint exists — concrete fetchers with such an endpoint
        override this method to avoid the full-board round-trip.

        Returns the normalized job dict or ``None`` if no posting
        with ``external_id`` is live on the board. The caller
        translates ``None`` into HTTP 404 "job no longer listed".
        """
        for job in self.fetch(slug):
            if str(job.get("external_id", "")) in self._id_forms(external_id):
                return job
        return None

    def _id_forms(self, external_id: str) -> set[str]:
        """The raw and the namespaced form of an id.

        F383 namespaced the ids of the newer fetchers
        (``teamtailor-8237846``); rows created before that carry the raw
        id, and a lookup with either must still find the posting —
        production: a Teamtailor job created pre-namespacing extracted
        as the 8-field fallback because fetch_one matched neither.
        """
        raw = str(external_id or "")
        prefix = f"{self.PLATFORM}-"
        bare = raw[len(prefix):] if raw.startswith(prefix) else raw
        return {bare, f"{prefix}{bare}"}

    def _normalize(self, raw: dict, slug: str) -> dict:
        """Override in subclass to normalize a raw API response to the standard format."""
        raise NotImplementedError

    # Signals that indicate truly global/worldwide remote
    _WORLDWIDE_SIGNALS = (
        "worldwide", "work from anywhere", "anywhere in the world",
        "global remote", "remote - global", "remote global",
        "fully remote", "100% remote", "remote (anywhere)",
        "remote - anywhere", "any country", "any location",
        "open to all", "location independent", "location-independent",
    )

    @staticmethod
    def _detect_remote_scope(*texts: str) -> Optional[str]:
        """Heuristic remote-scope detection from one or more text fields.

        Returns one of: "worldwide", "remote", or None.
        - "worldwide": fully global, anyone can apply from anywhere
        - "remote": remote work allowed but may have country/region restrictions
        - None: no remote signal detected (on-site or unspecified)
        """
        for text in texts:
            if not text:
                continue
            lower = text.lower()
            if any(sig in lower for sig in BaseFetcher._WORLDWIDE_SIGNALS):
                return "worldwide"

        # Second pass: check for plain "remote"
        for text in texts:
            if not text:
                continue
            if "remote" in text.lower():
                return "remote"

        return None

    # Context-manager support for resource cleanup.

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self._own_client and hasattr(self, "_created_client"):
            self._created_client.close()
            del self._created_client  # so a later call opens a fresh one
