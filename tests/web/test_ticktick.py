import base64
import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import responses

from canvas_reminder.config import ConfigError
from canvas_reminder.http_client import HttpError, make_session
from canvas_reminder.notifiers.oauth import StaticToken
from canvas_reminder.notifiers.ticktick import API, TOKEN_URL, TickTickNotifier, trigger
from canvas_reminder.web import api, worker
from canvas_reminder.web.worker import WebContext
from tests.conftest import NOW, make_assignment, stored

ESSAY = stored(make_assignment("event-assignment-7"))  # due Sat 24 Oct 2026, 11:59 pm AEDT
LEADS = (timedelta(days=2), timedelta(hours=2))


def ticktick(**options: object) -> TickTickNotifier:
    return TickTickNotifier(
        make_session(retries=0),
        "Canvas",
        StaticToken("tok"),
        clock=lambda: NOW,
        **options,  # type: ignore[arg-type]
    )


def last_body() -> dict:
    return json.loads(responses.calls[-1].request.body)


def test_reminder_triggers() -> None:
    assert trigger(timedelta(days=2)) == "TRIGGER:-P2DT0H0M0S"
    assert trigger(timedelta(hours=2, minutes=30)) == "TRIGGER:-P0DT2H30M0S"


def test_plain_task_has_every_reminder_time() -> None:
    body = ticktick()._task_body(ESSAY, LEADS, "p1")
    assert body["dueDate"] == "2026-10-24T12:59:00+0000"
    assert body["reminders"] == ["TRIGGER:-P2DT0H0M0S", "TRIGGER:-P0DT2H0M0S"]
    assert body["projectId"] == "p1" and "canvas-id: event-assignment-7" in body["content"]
    assert body["repeatFlag"] == ""


def test_early_due_date_keeps_reminders_relative_to_canvas() -> None:
    body = ticktick(due_offset=timedelta(days=1))._task_body(ESSAY, LEADS, "p1")
    assert body["dueDate"] == "2026-10-23T12:59:00+0000"
    assert body["reminders"] == ["TRIGGER:-P1DT0H0M0S", "TRIGGER:-P0DT0H0M0S"]


def test_repeats_stop_by_themselves() -> None:
    daily = ticktick(repeat="daily")._task_body(ESSAY, LEADS, "p1")
    assert daily["repeatFlag"] == "RRULE:FREQ=DAILY;INTERVAL=1;COUNT=5"  # 20 → 24 Oct
    assert daily["dueDate"] == "2026-10-20T12:59:00+0000" and daily["title"].endswith("AEDT)")
    weekly = ticktick(repeat="weekly")._task_body(ESSAY, LEADS, "p1")
    assert weekly["repeatFlag"] == "RRULE:FREQ=WEEKLY;INTERVAL=1;COUNT=1"
    due_today = stored(make_assignment(due=NOW + timedelta(hours=3)))
    assert ticktick(repeat="daily")._task_body(due_today, LEADS, "p1")["repeatFlag"] == ""
    with pytest.raises(ValueError):
        ticktick(repeat="hourly")


@responses.activate
def test_creates_list_then_task_and_returns_combined_ref() -> None:
    responses.get(f"{API}/project", json=[{"id": "inbox", "name": "Inbox"}])
    responses.post(f"{API}/project", json={"id": "p1", "name": "Canvas"})
    responses.get(f"{API}/project/p1/data", json={"tasks": []})
    responses.post(f"{API}/task", json={"id": "t1"})
    assert ticktick().upsert(ESSAY, LEADS, None) == "p1:t1"
    assert responses.calls[-1].request.headers["Authorization"] == "Bearer tok"


@responses.activate
def test_reuses_a_task_from_a_crashed_run() -> None:
    responses.get(f"{API}/project", json=[{"id": "p1", "name": "Canvas"}])
    responses.get(
        f"{API}/project/p1/data",
        json={"tasks": [{"id": "t9", "content": "x\n\ncanvas-id: event-assignment-7"}]},
    )
    responses.post(f"{API}/task/t9", json={"id": "t9"})
    assert ticktick().upsert(ESSAY, LEADS, None) == "p1:t9"
    assert last_body()["id"] == "t9"


@responses.activate
def test_recreates_deleted_task_and_delete_is_idempotent() -> None:
    responses.get(f"{API}/project", json=[{"id": "p1", "name": "Canvas"}])
    responses.post(f"{API}/task/gone", status=404)
    responses.post(f"{API}/task", json={"id": "t2"})
    responses.delete(f"{API}/project/p1/task/t2", status=404)
    responses.post(f"{API}/task/locked", status=403)
    notifier = ticktick()
    assert notifier.upsert(ESSAY, LEADS, "p1:gone") == "p1:t2"
    notifier.delete("p1:t2")
    with pytest.raises(HttpError):
        notifier.upsert(ESSAY, LEADS, "p1:locked")


# --- connecting -----------------------------------------------------------------------------


@pytest.fixture
def call(web: WebContext, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(worker, "_context", web)
    monkeypatch.setattr(api, "context", lambda: web)

    class Frozen:
        @staticmethod
        def now(tz: object) -> datetime:
            return NOW

    monkeypatch.setattr(api, "datetime", Frozen)

    def _call(route: str, user: str | None = "alice", query: dict | None = None):  # type: ignore[no-untyped-def]
        claims = {"sub": user, "email": f"{user}@example.edu"} if user else {}
        event = {
            "routeKey": route,
            "queryStringParameters": query,
            "requestContext": {"authorizer": {"jwt": {"claims": claims}}},
        }
        response = api.lambda_handler(event, None)
        body = json.loads(response["body"]) if response["body"] else {}
        return response["statusCode"], body, response["headers"]

    return _call


@responses.activate
def test_connect_flow(call, web) -> None:  # type: ignore[no-untyped-def]
    assert call("GET /api/me")[1]["ticktick_available"] is True
    _, body, _ = call("POST /api/me/ticktick/connect")
    params = {k: v[0] for k, v in parse_qs(urlsplit(body["url"]).query).items()}
    assert body["url"].startswith("https://ticktick.com/oauth/authorize")
    assert params["scope"] == "tasks:write tasks:read"
    assert params["redirect_uri"] == "https://app.example.edu/api/oauth/ticktick/callback"

    responses.post(TOKEN_URL, json={"access_token": "tt-token"})
    _, _, headers = call(
        "GET /api/oauth/ticktick/callback", user=None, query={"code": "c", "state": params["state"]}
    )
    assert headers["location"] == "https://app.example.edu/?ticktick=connected"
    sent = responses.calls[0].request
    assert (
        sent.headers["Authorization"]
        == "Basic " + base64.b64encode(b"tt-client:tt-secret").decode()
    )
    assert json.loads(web.ticktick_tokens.get("alice")) == {"access_token": "tt-token"}
    me = call("GET /api/me")[1]
    assert me["ticktick_connected"] and "ticktick" in me["channels"]

    settings = web.users.get("alice")
    [notifier] = [n for n in web.notifiers(settings) if n.name == "ticktick"]
    assert isinstance(notifier, TickTickNotifier)

    me = call("POST /api/me/ticktick/disconnect")[1]
    assert not me["ticktick_connected"] and "ticktick" not in me["channels"]


@responses.activate
@pytest.mark.parametrize(
    ("query", "outcome"),
    [
        ({"error": "access_denied"}, "cancelled"),
        ({"error": "x"}, "failed"),
        ({"code": "c", "state": "alice.x"}, "expired"),
    ],
)
def test_callback_failures(call, query, outcome) -> None:  # type: ignore[no-untyped-def]
    call("POST /api/me/ticktick/connect")
    _, _, headers = call("GET /api/oauth/ticktick/callback", user=None, query=query)
    assert headers["location"] == f"https://app.example.edu/?ticktick={outcome}"


def test_ticktick_needs_a_connection(web: WebContext) -> None:
    web.users.ensure("u1", "a@example.edu", NOW)
    with pytest.raises(ConfigError, match="Connect your TickTick"):
        web.users.update_preferences(
            "u1", channels=["ticktick"], lead_times=["2d"], digest="off", paused=False, now=NOW
        )
