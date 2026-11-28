from datetime import UTC, datetime

import boto3
import pytest
from moto import mock_aws

from canvas_reminder.http_client import HttpError
from canvas_reminder.web.course_lookup import (
    CourseNameService,
    CourseNameStore,
    name_from_results,
    university_domain,
)

NOW = datetime(2026, 10, 27, tzinfo=UTC)


@pytest.mark.parametrize(
    ("url", "domain"),
    [
        ("https://canvas.lms.unimelb.edu.au/feeds/calendars/user_x.ics", "unimelb.edu.au"),
        ("https://canvas.unsw.edu.au/feeds/x.ics", "unsw.edu.au"),
        ("https://canvas.ox.ac.uk/feeds/x.ics", "ox.ac.uk"),
        ("https://canvas.harvard.edu/feeds/x.ics", "harvard.edu"),
        ("https://school.instructure.com/feeds/x.ics", None),
        ("not a url", None),
    ],
)
def test_university_domain(url: str, domain: str | None) -> None:
    assert university_domain(url) == domain


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("Programming Fundamentals (COMP1511) | UNSW Handbook", "Programming Fundamentals"),
        ("COMP1511: Programming Fundamentals - UNSW Handbook", "Programming Fundamentals"),
        ("COMP 1511 - Programming Fundamentals | UNSW Sydney", "Programming Fundamentals"),
        ("COMP1511 Programming Fundamentals", "Programming Fundamentals"),
    ],
)
def test_name_from_results_formats(title: str, name: str) -> None:
    results = [{"title": title, "url": "https://www.handbook.unsw.edu.au/x/COMP1511"}]
    assert name_from_results("COMP1511", "unsw.edu.au", results) == name


def test_name_from_results_ignores_other_sites_and_other_codes() -> None:
    results = [
        {"title": "Programming Fundamentals (COMP1511)", "url": "https://studocu.com/x"},
        {"title": "Data Structures (COMP2521)", "url": "https://unsw.edu.au/x"},
        {"title": "Something unrelated", "url": "https://unsw.edu.au/y"},
    ]
    assert name_from_results("COMP1511", "unsw.edu.au", results) == ""


class FakeSearch:
    def __init__(self, results: list[dict[str, str]] | None = None, fail: bool = False) -> None:
        self.queries: list[str] = []
        self._results = results or []
        self._fail = fail

    def search(self, query: str) -> list[dict[str, str]]:
        self.queries.append(query)
        if self._fail:
            raise HttpError("GET api.search.brave.com returned HTTP 429", 429)
        return self._results


class FakeHandbook:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, domain: str, code: str, year: int) -> str:
        self.calls.append((domain, code))
        return {("unimelb.edu.au", "COMP30026"): "Models of Computation"}.get((domain, code), "")


@pytest.fixture
def store():  # type: ignore[no-untyped-def]
    with mock_aws():
        table = boto3.resource("dynamodb").create_table(
            TableName="course-names",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield CourseNameStore(table)


def service(store, search, cap=10):  # type: ignore[no-untyped-def]
    return CourseNameService(store, FakeHandbook(), lambda: search, cap, clock=lambda: NOW)  # type: ignore[arg-type]


UNSW = "https://canvas.unsw.edu.au/feeds/calendars/user_a.ics"
RESULT = [{"title": "Programming Fundamentals (COMP1511) | UNSW", "url": "https://unsw.edu.au/c"}]


def test_lookup_once_per_university_then_shared(store) -> None:  # type: ignore[no-untyped-def]
    search = FakeSearch(RESULT)
    assert service(store, search).for_feed(UNSW)("COMP1511_T3_2026") == "Programming Fundamentals"
    assert search.queries == ['"COMP1511" site:unsw.edu.au']
    # A different student (new process, empty memory) at the same university: no search.
    other = FakeSearch(RESULT)
    assert service(store, other).for_feed(UNSW)("COMP1511_T1_2027") == "Programming Fundamentals"
    assert other.queries == []


def test_unimelb_uses_the_handbook_without_searching(store) -> None:  # type: ignore[no-untyped-def]
    search = FakeSearch()
    feed = "https://canvas.lms.unimelb.edu.au/feeds/x.ics"
    assert service(store, search).for_feed(feed)("COMP30026_2026_SM2") == "Models of Computation"
    assert search.queries == []


def test_not_found_and_failures_fall_back_to_the_code(store) -> None:  # type: ignore[no-untyped-def]
    assert service(store, FakeSearch([])).for_feed(UNSW)("MATH1131_T3") == "MATH1131"
    assert service(store, FakeSearch(fail=True)).for_feed(UNSW)("PHYS1121_T3") == "PHYS1121"
    assert service(store, None).for_feed(UNSW)("CHEM1011_T3") == "CHEM1011"  # search not set up
    shared_host = "https://school.instructure.com/feeds/x.ics"
    assert service(store, FakeSearch(RESULT)).for_feed(shared_host)("COMP1511_T3") == "COMP1511"


def test_monthly_cap_stops_searching(store) -> None:  # type: ignore[no-untyped-def]
    search = FakeSearch([])
    names = service(store, search, cap=2).for_feed(UNSW)
    for code in ("AAAA1001_X", "BBBB1002_X", "CCCC1003_X"):
        names(code)
    assert len(search.queries) == 2  # the third waits for next month and shows its code


def test_university_key_for_reports() -> None:
    from canvas_reminder.web.course_lookup import university_key

    assert university_key("https://canvas.lms.unimelb.edu.au/x.ics") == "unimelb.edu.au"
    assert university_key("https://rmit.instructure.com/x.ics") == "rmit.instructure.com"


def test_an_unreachable_handbook_backs_off_for_a_day(store) -> None:  # type: ignore[no-untyped-def]
    from canvas_reminder.courses import LookupUnavailable

    calls: list[str] = []

    def blocked(domain: str, code: str, year: int) -> str:
        calls.append(code)
        raise LookupUnavailable("GET handbook.unimelb.edu.au returned HTTP 403")

    feed = "https://canvas.lms.unimelb.edu.au/feeds/x.ics"
    names = CourseNameService(store, blocked, lambda: None, 10, clock=lambda: NOW).for_feed(feed)
    assert names("COMP30026_2026_SM2") == "COMP30026"
    assert calls == ["COMP30026"]
    # Backed off for a day (short expiry) and marked so `make course-names` can fill it.
    item = store._table.get_item(Key={"pk": "unimelb.edu.au#COMP30026"})["Item"]
    assert item["name"] == "" and item["source"] == "unavailable"
    assert int(item["ttl"]) - int(NOW.timestamp()) == 86400
