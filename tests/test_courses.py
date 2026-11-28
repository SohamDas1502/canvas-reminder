import pytest
import responses

from canvas_reminder.courses import CourseNames, clean_name, handbook_name, short_code
from canvas_reminder.http_client import make_session

MELB = "https://handbook.unimelb.edu.au/subjects/{code}"


def test_short_code() -> None:
    assert short_code("COMP30026_2026_SM2") == "COMP30026"
    assert short_code("COMP1511_T3_2026") == "COMP1511"
    assert short_code("MATH 101 Fall") == "MATH 101 Fall"


@pytest.mark.parametrize(
    ("raw", "code", "name"),
    [
        (
            "Models of Computation (COMP30026) &mdash; The University of Melbourne Handbook",
            "COMP30026",
            "Models of Computation",
        ),
        (
            "FIT1008 - Fundamentals of algorithms - Monash University",
            "FIT1008",
            "Fundamentals of algorithms",
        ),
        ("Handbook - Programming Fundamentals", "COMP1511", "Programming Fundamentals"),
        ("Programming as Problem Solving - ANU", "COMP1100", "Programming as Problem Solving"),
        (
            "Introduction to Software Engineering - my.UQ - "
            "The University of Queensland, Australia",
            "CSSE1001",
            "Introduction to Software Engineering",
        ),
        ("COMP2123: Data Structures and Algorithms", "COMP2123", "Data Structures and Algorithms"),
        ("Unit - The University of Sydney", "COMP2123", ""),
        ("Handbook - 404 Page", "ZZZZ9999", ""),
    ],
)
def test_clean_name(raw: str, code: str, name: str) -> None:
    assert clean_name(raw, code) == name


@responses.activate
def test_reader_needs_the_code_on_the_page_and_tries_last_year() -> None:
    from canvas_reminder.courses import LookupUnavailable

    session = make_session(retries=0)
    unsw = "https://handbook.unsw.edu.au/{level}/courses/{year}/COMP1511"
    responses.get(unsw.format(level="undergraduate", year=2027), status=404)
    responses.get(
        unsw.format(level="undergraduate", year=2026),
        body="<title>Handbook - Programming Fundamentals</title> COMP1511",
    )
    assert handbook_name(session, "unsw.edu.au", "COMP1511", 2027) == "Programming Fundamentals"
    responses.get(MELB.format(code="comp10001"), body="<title>Something (OTHER1234)</title>")
    with pytest.raises(LookupUnavailable):  # a page without the code: likely a bot check
        handbook_name(session, "unimelb.edu.au", "COMP10001", 2026)
    responses.get(MELB.format(code="comp20001"), status=404)
    assert handbook_name(session, "unimelb.edu.au", "COMP20001", 2026) == ""  # truly not found
    assert handbook_name(session, "rmit.edu.au", "COSC2299", 2026) == ""  # no reader


@responses.activate
def test_sydney_reads_the_heading() -> None:
    responses.get(
        "https://www.sydney.edu.au/units/COMP2123",
        body="<title>Unit - The University of Sydney</title>"
        "<h1 class='x'>COMP2123: Data Structures and Algorithms</h1>",
    )
    assert (
        handbook_name(make_session(retries=0), "sydney.edu.au", "COMP2123", 2026)
        == "Data Structures and Algorithms"
    )


@responses.activate
def test_course_names_cache_and_fall_back() -> None:
    responses.get(
        MELB.format(code="comp30026"),
        body="<title>Models of Computation (COMP30026) &mdash; Handbook</title>",
    )
    responses.get(MELB.format(code="comp99999"), status=404)
    names = CourseNames(make_session(retries=0))
    assert names("COMP30026_2026_SM2") == "Models of Computation"
    assert names("COMP30026_2026_SM1") == "Models of Computation"
    assert names("COMP99999_2026_SM2") == "COMP99999"
    assert len(responses.calls) == 2


def test_pipeline_uses_course_names(repo) -> None:  # type: ignore[no-untyped-def]
    from tests.test_pipeline import NOW, World

    world = World(repo)
    world.deps.course_names = lambda code: {"DEMO10001": "Systems Design"}.get(
        short_code(code), short_code(code)
    )
    world.run(NOW)
    labels = {r.label for r in repo.load_all().values()}
    assert "Assignment 1: Systems Report (Systems Design)" in labels
    assert "Lab 4 Quiz (DEMO20002)" in labels


@responses.activate
def test_blocked_site_raises_instead_of_saying_not_found() -> None:
    from canvas_reminder.courses import LookupUnavailable

    responses.get(MELB.format(code="comp30026"), status=403)
    with pytest.raises(LookupUnavailable):
        handbook_name(make_session(retries=0), "unimelb.edu.au", "COMP30026", 2026)
    names = CourseNames(make_session(retries=0))
    assert names("COMP30026_2026_SM2") == "COMP30026"  # falls back, not cached
