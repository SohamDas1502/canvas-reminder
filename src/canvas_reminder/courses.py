"""Human course names for the codes in a Canvas feed.

Canvas's calendar feed only gives a course code such as "COMP30026_2026_SM2". Many
universities publish each subject at a predictable public address, so for those we open
that page and read the name from its title (or main heading). A name is only accepted if
the page also contains the exact code. Anything else falls back to the short code
("COMP30026"). Readers are listed per university website in HANDBOOKS; adding one is a
line of config (see `make uni-report` for which universities students actually use).
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import requests

from .http_client import HttpError, request
from .schedule import LOCAL_TZ

logger = logging.getLogger(__name__)
_UNIMELB_CODE = re.compile(r"^([A-Z]{4}\d{5})(?:_|$)")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")
_SEPARATORS = re.compile(r"\s+(?:\||\u2014|\u2013|-)\s+")  # | em/en dash, hyphen
_SITE_SEGMENTS = {"handbook", "unit", "subject", "course", "anu", "my.uq", "404 page"}
_SITE_WORDS = ("university", "handbook")


@dataclass(frozen=True)
class Handbook:
    """Where a university publishes each subject. URL templates are tried in order and may
    use {code} (lower case), {CODE} and {year}; `part` is where the name is."""

    urls: tuple[str, ...]
    part: str = "title"  # or "h1"


HANDBOOKS: dict[str, Handbook] = {
    "unimelb.edu.au": Handbook(("https://handbook.unimelb.edu.au/subjects/{code}",)),
    "sydney.edu.au": Handbook(("https://www.sydney.edu.au/units/{CODE}",), part="h1"),
    "unsw.edu.au": Handbook(
        (
            "https://handbook.unsw.edu.au/undergraduate/courses/{year}/{CODE}",
            "https://handbook.unsw.edu.au/postgraduate/courses/{year}/{CODE}",
        )
    ),
    "monash.edu": Handbook(("https://handbook.monash.edu/{year}/units/{CODE}",)),
    "anu.edu.au": Handbook(("https://programsandcourses.anu.edu.au/course/{CODE}",)),
    "uq.edu.au": Handbook(
        ("https://my.uq.edu.au/programs-courses/course.html?course_code={CODE}",)
    ),
    "uts.edu.au": Handbook(("https://coursehandbook.uts.edu.au/subject/{year}/{CODE}",)),
}


def short_code(course: str) -> str:
    """ "COMP30026_2026_SM2" -> "COMP30026": the part before the first underscore."""
    match = _UNIMELB_CODE.match(course)
    if match:
        return match.group(1)
    return course.split("_", 1)[0].strip() if "_" in course else course


def clean_name(raw: str, code: str) -> str:
    """ "Models of Computation (COMP30026) — The University of Melbourne Handbook" and
    "FIT1008 - Fundamentals of algorithms - Monash University" -> just the name."""
    text = html.unescape(_TAGS.sub("", raw))
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(rf"[\(\[]?\b{re.escape(code)}\b[\)\]]?\s*:?", " ", text, flags=re.I)
    for segment in _SEPARATORS.split(text):
        segment = segment.strip(" -:|")
        lowered = segment.lower()
        if not segment or lowered in _SITE_SEGMENTS or any(w in lowered for w in _SITE_WORDS):
            continue
        if 3 <= len(segment) <= 90 and any(c.isalpha() for c in segment):
            return segment
    return ""


class LookupUnavailable(Exception):
    """The university's site didn't answer usefully (blocked, down, timed out). Unlike "not
    found", this isn't cached, so the next run tries again."""


def handbook_name(session: requests.Session, domain: str, code: str, year: int) -> str:
    """The subject's name from the university's own page, or "" if there's no reader for
    this university or no page that mentions the code. Raises LookupUnavailable when the
    site refused or failed every request (as opposed to answering "no such subject")."""
    handbook = HANDBOOKS.get(domain)
    if handbook is None:
        return ""
    answered = False
    failures: list[str] = []
    for template in handbook.urls:
        years = (year, year - 1) if "{year}" in template else (year,)
        for when in years:  # next year's handbook may not exist yet
            url = template.format(code=code.lower(), CODE=code.upper(), year=when)
            try:
                page = request(session, "GET", url, timeout=10).text
            except HttpError as exc:
                if exc.status == 404:
                    answered = True  # a definite "no such page"
                failures.append(str(exc))
                continue
            if code.lower() not in page.lower():
                # Not "no such subject" (that's a 404): likely a bot check or error page.
                failures.append(f"GET {url.split('/')[2]} returned a page without {code}")
                continue
            answered = True
            pattern = _H1 if handbook.part == "h1" else _TITLE
            match = pattern.search(page)
            name = clean_name(match.group(1), code) if match else ""
            if name:
                return name
    if not answered:
        logger.warning("Handbook for %s unavailable: %s", domain, "; ".join(failures))
        raise LookupUnavailable("; ".join(failures))
    return ""


class CourseNames:
    """Callable resolver for one university (default UniMelb), cached in memory. Used by
    the single-user stack; the web app shares names across students (course_lookup.py)."""

    def __init__(self, session: requests.Session, domain: str = "unimelb.edu.au") -> None:
        self._session = session
        self._domain = domain
        self._cache: dict[str, str] = {}

    def __call__(self, course: str) -> str:
        code = short_code(course)
        if code not in self._cache:
            year = datetime.now(UTC).astimezone(LOCAL_TZ).year
            try:
                name = handbook_name(self._session, self._domain, code, year)
            except LookupUnavailable:
                return code  # not cached: try again next run
            self._cache[code] = name or code
        return self._cache[code]
