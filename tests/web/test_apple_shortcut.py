"""The one-tap Shortcut's protocol: fetch pending reminders, add each, confirm each."""

import json
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from canvas_reminder.web import api, worker
from canvas_reminder.web.worker import WebContext
from tests.conftest import NOW, make_assignment


@pytest.fixture
def phone(web: WebContext, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(worker, "_context", web)
    monkeypatch.setattr(api, "context", lambda: web)

    class Frozen:
        @staticmethod
        def now(tz: object) -> datetime:
            return NOW

    monkeypatch.setattr(api, "datetime", Frozen)
    web.users.ensure("alice", "alice@example.edu", NOW)
    web.users.update_preferences(
        "alice", channels=["apple"], lead_times=["2d"], digest="off", paused=False, now=NOW
    )
    token = web.users.new_apple_token("alice")
    repo = web.repo("alice")
    repo.create(make_assignment("event-assignment-1"), NOW)
    repo.create(make_assignment("event-assignment-2", title="Lab"), NOW)

    def request(route: str, query: dict, auth: str | None = None) -> tuple[int, dict]:
        event = {
            "routeKey": route,
            "queryStringParameters": query,
            "headers": {"authorization": auth if auth is not None else f"Bearer {token}"},
            "requestContext": {},
        }
        response = api.lambda_handler(event, None)
        return response["statusCode"], json.loads(response["body"])

    return request, token, repo


def ack(request, item: dict) -> int:  # type: ignore[no-untyped-def]
    query = {k: v[0] for k, v in parse_qs(urlsplit(item["ack_url"]).query).items()}
    return request("POST /api/apple/ack", query)[0]


def test_pending_items_are_confirmed_once_and_not_resent(phone) -> None:  # type: ignore[no-untyped-def]
    request, _, _ = phone
    status, body = request("GET /api/apple/feed", {"pending": "1"})
    assert status == 200 and len(body["items"]) == 2
    first = body["items"][0]
    assert first["title"].endswith("(due Sat 24 Oct, 11:59 pm AEDT)")
    assert first["ack_url"].startswith("https://app.example.edu/api/apple/ack?uid=")

    assert ack(request, first) == 200
    left = request("GET /api/apple/feed", {"pending": "1"})[1]["items"]
    assert [i["id"] for i in left] == ["event-assignment-2"]
    assert len(request("GET /api/apple/feed", {})[1]["items"]) == 2  # full feed unchanged


def test_changed_assignment_is_sent_again_as_updated(phone) -> None:  # type: ignore[no-untyped-def]
    request, _, repo = phone
    for item in request("GET /api/apple/feed", {"pending": "1"})[1]["items"]:
        ack(request, item)
    assert request("GET /api/apple/feed", {"pending": "1"})[1]["items"] == []

    moved = make_assignment(
        "event-assignment-1", due=datetime(2026, 10, 27, 12, 59, tzinfo=NOW.tzinfo)
    )
    repo.apply_change(moved, 1, make_assignment("event-assignment-1").due, NOW)
    [item] = request("GET /api/apple/feed", {"pending": "1"})[1]["items"]
    assert item["title"].startswith("Updated: ") and "Tue 27 Oct" in item["title"]


def test_token_checks_and_doubled_bearer(phone) -> None:  # type: ignore[no-untyped-def]
    request, token, _ = phone
    assert request("GET /api/apple/feed", {"pending": "1"}, auth="Bearer wrong")[0] == 401
    assert request("GET /api/apple/feed", {"pending": "1"}, auth=f"Bearer Bearer {token}")[0] == 200
    assert request("POST /api/apple/ack", {"uid": "x"})[0] == 400
    assert request("POST /api/apple/ack", {"uid": "nope", "v": "1"})[0] == 404


def test_summary_tells_the_user_what_happened(phone) -> None:  # type: ignore[no-untyped-def]
    request, _, _ = phone
    body = request("GET /api/apple/feed", {"pending": "1"})[1]
    assert body["summary"].startswith("Added 2 new assignments to Reminders.")
    assert "Automation" in body["summary"]  # first time: how to make it automatic
    ack(request, body["items"][0])
    body = request("GET /api/apple/feed", {"pending": "1"})[1]
    assert body["summary"] == "Added 1 new assignment to Reminders."  # no tip once set up
    ack(request, body["items"][0])
    assert request("GET /api/apple/feed", {"pending": "1"})[1]["summary"] == ""


def test_reminder_date_is_the_due_date_not_the_alert(phone) -> None:  # type: ignore[no-untyped-def]
    request, _, _ = phone
    item = request("GET /api/apple/feed", {"pending": "1"})[1]["items"][0]
    assert item["alert_text"] == "Sat 24 Oct, 11:59 pm AEDT"  # due date, not 2 days before


def test_task_due_date_setting_moves_the_reminder_earlier(phone, web) -> None:  # type: ignore[no-untyped-def]
    request, _, _ = phone
    web.users.update_preferences(
        "alice",
        channels=["apple"],
        lead_times=["2d"],
        digest="off",
        paused=False,
        now=NOW,
        todo_due="1d",
    )
    item = request("GET /api/apple/feed", {"pending": "1"})[1]["items"][0]
    assert item["alert_text"] == "Fri 23 Oct, 11:59 pm AEDT"


def test_reminders_sent_with_the_old_moving_date_are_resent_as_new(phone) -> None:  # type: ignore[no-untyped-def]
    request, _, repo = phone
    repo.set_ref("event-assignment-1", "apple", "phone", "0123456789abcdef")  # old format
    item = request("GET /api/apple/feed", {"pending": "1"})[1]["items"][0]
    assert item["id"] == "event-assignment-1" and not item["title"].startswith("Updated: ")
