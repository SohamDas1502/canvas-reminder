"""Course names for any university, worked out in the background and shared per university.

For a course code such as "COMP1511" seen at the university whose Canvas lives at
canvas.unsw.edu.au, the chain is:

  1. a reader for the university's public handbook, where we have one (courses.HANDBOOKS);
  2. a web search restricted to the university's own website (site:unsw.edu.au),
     accepting a result only if its title contains that exact code;
  3. otherwise the code itself.

Each answer is stored once per (university, code) in DynamoDB, so the first student who
takes a course triggers the lookup and everyone after gets it instantly. Names are
rechecked after a year; "not found" after 30 days. Searches are capped per month (an
atomic counter in the same table), so the search bill can never exceed the free tier.
Students never see or do any of this.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import requests
from botocore.exceptions import ClientError

from ..courses import HANDBOOKS, LookupUnavailable, handbook_name, short_code
from ..http_client import HttpError, request

logger = logging.getLogger(__name__)
SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
FOUND_TTL = timedelta(days=365)
MISSING_TTL = timedelta(days=30)
UNAVAILABLE_TTL = timedelta(days=1)  # site blocked us: back off, `make course-names` fills it
# Second-level labels under which universities register (unimelb.edu.au, ox.ac.uk).
_SECOND_LEVEL = {"edu", "ac", "co", "com", "org", "net", "gov", "sch"}
_SEPARATORS = (" | ", " \u2014 ", " \u2013 ", " :: ")  # em and en dashes
_SITE_WORDS = ("university", "handbook", "college", "institute", "courses", "catalog")


def university_key(feed_url: str) -> str:
    """Which university a student is at, for reporting: their university's website, or the
    Canvas host when it's a shared Instructure address (rmit.instructure.com)."""
    return university_domain(feed_url) or (urlsplit(feed_url).hostname or "unknown").lower()


def handbook_reader(session: requests.Session) -> Callable[[str, str, int], str]:
    return lambda domain, code, year: handbook_name(session, domain, code, year)


def university_domain(feed_url: str) -> str | None:
    """canvas.lms.unimelb.edu.au -> unimelb.edu.au; canvas.unsw.edu.au -> unsw.edu.au.

    Shared Instructure hostnames (school.instructure.com) don't name the university's own
    website, so they return None and the search step is skipped.
    """
    host = (urlsplit(feed_url).hostname or "").lower()
    if not host or host.endswith(".instructure.com"):
        return None
    labels = host.split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:]) if len(labels) >= 2 else None


def name_from_results(code: str, domain: str, results: list[dict[str, str]]) -> str:
    """The course name from search results on the university's own site, or ""."""
    spaced = (
        re.escape(code[:4]) + r"\s?" + re.escape(code[4:]) if len(code) > 4 else re.escape(code)
    )
    patterns = (
        re.compile(rf"^(?P<name>.+?)\s*[\(\[]\s*{spaced}\s*[\)\]]", re.I),
        re.compile(rf"\b{spaced}\b\s*[:\-\u2013\u2014|]\s*(?P<name>.+)$", re.I),
        re.compile(rf"^{spaced}\s+(?P<name>[A-Za-z].+)$", re.I),
    )
    for result in results:
        host = (urlsplit(result.get("url", "")).hostname or "").lower()
        if not (host == domain or host.endswith("." + domain)):
            continue
        title = re.sub(r"\s+", " ", result.get("title", "")).strip()
        for pattern in patterns:
            match = pattern.search(title)
            if match:
                name = _trim_site_name(match.group("name"))
                if _plausible(name, code):
                    return name
    return ""


def _trim_site_name(name: str) -> str:
    for sep in _SEPARATORS:
        name = name.split(sep, 1)[0]
    head, sep, tail = name.partition(" - ")
    if sep and any(word in tail.lower() for word in _SITE_WORDS):
        name = head
    return name.strip(" -:|")


def _plausible(name: str, code: str) -> bool:
    return (
        3 <= len(name) <= 90 and any(c.isalpha() for c in name) and code.lower() not in name.lower()
    )


class BraveSearch:
    """Brave Search API ($5 per 1,000 searches, with $5 of free credit each month)."""

    def __init__(self, session: requests.Session, api_key: str) -> None:
        self._session = session
        self._key = api_key

    def search(self, query: str) -> list[dict[str, str]]:
        response = request(
            self._session,
            "GET",
            SEARCH_URL,
            params={"q": query, "count": 5},
            headers={"X-Subscription-Token": self._key, "Accept": "application/json"},
            timeout=10,
        ).json()
        return [
            {"title": str(r.get("title", "")), "url": str(r.get("url", ""))}
            for r in response.get("web", {}).get("results", [])
        ]


class CourseNameStore:
    """One DynamoDB item per (university, code), plus a monthly search counter."""

    def __init__(self, table: Any) -> None:
        self._table = table

    def get(self, domain: str, code: str) -> str | None:
        """The stored name ("" = looked up, nothing found), or None if never looked up."""
        item = self._table.get_item(Key={"pk": f"{domain}#{code}"}).get("Item")
        return None if item is None else str(item.get("name", ""))

    def put(self, domain: str, code: str, name: str, source: str, now: datetime) -> None:
        if name:
            ttl = now + FOUND_TTL
        else:
            ttl = now + (UNAVAILABLE_TTL if source == "unavailable" else MISSING_TTL)
        self._table.put_item(
            Item={
                "pk": f"{domain}#{code}",
                "name": name,
                "source": source,
                "looked_up": now.isoformat(),
                "ttl": int(ttl.timestamp()),
            }
        )

    def claim_search(self, now: datetime, cap: int) -> bool:
        """Count one search against this month's cap. False once the cap is reached."""
        month = now.strftime("%Y-%m")
        try:
            self._table.update_item(
                Key={"pk": f"search-budget#{month}"},
                UpdateExpression="ADD #n :one SET #ttl = :ttl",
                ConditionExpression="attribute_not_exists(#n) OR #n < :cap",
                ExpressionAttributeNames={"#n": "count", "#ttl": "ttl"},
                ExpressionAttributeValues={
                    ":one": 1,
                    ":cap": cap,
                    ":ttl": int((now + timedelta(days=62)).timestamp()),
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True


class CourseNameService:
    def __init__(
        self,
        store: CourseNameStore,
        handbook: Callable[[str, str, int], str],
        search: Callable[[], BraveSearch | None],
        monthly_cap: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._handbook = handbook
        self._search = search
        self._cap = monthly_cap
        self._clock = clock
        self._memo: dict[tuple[str, str], str] = {}

    def for_feed(self, feed_url: str) -> Callable[[str], str]:
        """A resolver for one student's courses (their university comes from the feed)."""
        domain = university_domain(feed_url)
        return lambda course: self.name(domain, course)

    def name(self, domain: str | None, course: str) -> str:
        code = short_code(course)
        if not code:
            return course
        key = (domain or "", code)
        if key in self._memo:
            return self._memo[key]
        name = self._resolve(domain, code)
        if name:  # remember only real names: a code fallback is re-checked next run
            self._memo[key] = name
        return name or code

    def _resolve(self, domain: str | None, code: str) -> str:
        if domain is None:
            return ""
        try:
            stored = self._store.get(domain, code)
            if stored is not None:
                return stored
            name, source = self._lookup(domain, code)
        except LookupUnavailable:
            # The site didn't answer (often a bot check for cloud servers). Back off for a
            # day rather than asking every 30 minutes; `make course-names` can fill it.
            name, source = "", "unavailable"
        except Exception as exc:  # a name is a nicety; never let it break reminders
            logger.warning("Course name lookup failed for %s at %s: %s", code, domain, exc)
            return ""
        try:
            self._store.put(domain, code, name, source, self._clock())
            return name
        except Exception as exc:  # a name is a nicety; never let it break reminders
            logger.warning("Course name lookup failed for %s at %s: %s", code, domain, exc)
            return ""

    def _lookup(self, domain: str, code: str) -> tuple[str, str]:
        unavailable: LookupUnavailable | None = None
        if domain in HANDBOOKS:
            try:
                name = self._handbook(domain, code, self._clock().year)
            except LookupUnavailable as exc:
                unavailable = exc  # try search instead, if it's set up
            else:
                if name:
                    return name, "handbook"
        search = self._search()
        if search is None or not self._store.claim_search(self._clock(), self._cap):
            if unavailable is not None:
                raise unavailable
            return "", "none"
        try:
            results = search.search(f'"{code}" site:{domain}')
        except HttpError as exc:
            logger.info("Search failed for %s at %s: %s", code, domain, exc)
            return "", "search-error"
        return name_from_results(code, domain, results), "search"
