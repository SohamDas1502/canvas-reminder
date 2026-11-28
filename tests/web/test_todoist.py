import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import responses

from canvas_reminder.config import ConfigError
from canvas_reminder.http_client import HttpError, make_session
from canvas_reminder.notifiers.oauth import StaticToken
from canvas_reminder.notifiers.todoist import API, TOKEN_URL, TodoistNotifier
from canvas_reminder.web import api, worker
from canvas_reminder.web.worker import WebContext
from tests.conftest import NOW, make_assignment, stored

ESSAY = stored(make_assignment("event-assignment-7"))  # due Sat 24 Oct 2026, 11:59 pm AEDT
LEADS = (timedelta(days=2),)


def todoist(**options: object) -> TodoistNotifier:
    return TodoistNotifier(
        make_session(retries=0),
        "Canvas",
        StaticToken("tok"),
        clock=lambda: NOW,
        **options,  # type: ignore[arg-type]
    )


def last_body() -> dict:
    return json.loads(responses.calls[-1].request.body)


# --- the task builder ---------------------------------------------------------------------


def test_plain_task_is_due_at_the_canvas_time_in_utc() -> None:
    body = todoist()._task_body(ESSAY)
    assert body["content"] == ESSAY.label
    assert body["due_datetime"] == "2026-10-24T12:59:00Z"
    assert "canvas-id: event-assignment-7" in body["description"] and "due_string" not in body


def test_due_offset_and_repeat_phrases() -> None:
    early = todoist(due_offset=timedelta(days=1))._task_body(ESSAY)
    assert early["due_datetime"] == "2026-10-23T12:59:00Z"
    daily = todoist(repeat="daily", due_offset=timedelta(days=1))._task_body(ESSAY)
    assert daily["due_string"] == "every day at 23:59 starting 20 Oct 2026 ending 23 Oct 2026"
    assert daily["due_lang"] == "en" and "due_datetime" not in daily
    weekly = todoist(repeat="weekly")._task_body(ESSAY)
    assert weekly["due_string"].startswith("every Tuesday at 23:59 starting 20 Oct 2026")
    due_today = stored(make_assignment(due=NOW + timedelta(hours=3)))
    assert "due_string" not in todoist(repeat="daily")._task_body(due_today)
    with pytest.raises(ValueError):
        todoist(repeat="hourly")


@responses.activate
def test_creates_the_project_then_the_task() -> None:
    responses.get(
        f"{API}/projects", json={"results": [{"id": "p0", "name": "Inbox"}], "next_cursor": None}
    )
    responses.post(f"{API}/projects", json={"id": "p1", "name": "Canvas"})
    responses.get(f"{API}/tasks", json={"results": [], "next_cursor": None})
    responses.post(f"{API}/tasks", json={"id": "t1"})
    assert todoist().upsert(ESSAY, LEADS, None) == "t1"
    assert last_body()["project_id"] == "p1"
    assert responses.calls[-1].request.headers["Authorization"] == "Bearer tok"


@responses.activate
def test_finds_a_task_left_by_a_crashed_run_instead_of_duplicating() -> None:
    responses.get(f"{API}/projects", json={"results": [], "next_cursor": "c2"})
    responses.get(
        f"{API}/projects", json={"results": [{"id": "p1", "name": "Canvas"}], "next_cursor": None}
    )
    responses.get(
        f"{API}/tasks",
        json={
            "results": [{"id": "t9", "description": "x\n\ncanvas-id: event-assignment-7"}],
            "next_cursor": None,
        },
    )
    responses.post(f"{API}/tasks/t9", json={"id": "t9"})
    assert todoist().upsert(ESSAY, LEADS, None) == "t9"
    assert "project_id" not in last_body()  # updates don't move tasks


@responses.activate
def test_recreates_a_deleted_task_and_delete_is_idempotent() -> None:
    responses.post(f"{API}/tasks/gone", status=404)
    responses.get(f"{API}/projects", json={"results": [{"id": "p1", "name": "Canvas"}]})
    responses.post(f"{API}/tasks", json={"id": "t2"})
    responses.delete(f"{API}/tasks/t2", status=404)
    responses.post(f"{API}/tasks/locked", status=403)
    notifier = todoist()
    assert notifier.upsert(ESSAY, LEADS, "gone") == "t2"
    notifier.delete("t2")
    with pytest.raises(HttpError):
        notifier.upsert(ESSAY, LEADS, "locked")


@responses.activate
def test_unparseable_repeat_falls_back_to_a_plain_due_date() -> None:
    responses.post(f"{API}/tasks/t1", status=400)
    responses.post(f"{API}/tasks/t1", json={"id": "t1"})
    assert todoist(repeat="daily").upsert(ESSAY, LEADS, "t1") == "t1"
    assert "due_datetime" in last_body() and "due_string" not in last_body()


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

    def _call(
        route: str, body: dict | None = None, user: str | None = "alice", query: dict | None = None
    ):  # type: ignore[no-untyped-def]
        claims = {"sub": user, "email": f"{user}@example.edu"} if user else {}
        event = {
            "routeKey": route,
            "body": json.dumps(body) if body is not None else None,
            "queryStringParameters": query,
            "requestContext": {"authorizer": {"jwt": {"claims": claims}}},
        }
        response = api.lambda_handler(event, None)
        return (
            response["statusCode"],
            (json.loads(response["body"]) if response["body"] else {}),
            response["headers"],
        )

    return _call


def start(call) -> str:  # type: ignore[no-untyped-def]
    status, body, _ = call("POST /api/me/todoist/connect")
    assert status == 200
    params = {k: v[0] for k, v in parse_qs(urlsplit(body["url"]).query).items()}
    assert body["url"].startswith("https://app.todoist.com/oauth/authorize")
    assert params["client_id"] == "td-client" and params["scope"] == "data:read_write"
    assert params["redirect_uri"] == "https://app.example.edu/api/oauth/todoist/callback"
    return params["state"]


@responses.activate
@pytest.mark.parametrize(
    ("token_response", "stored"),
    [
        ({"access_token": "a", "refresh_token": "r1", "expires_in": 3600}, {"refresh_token": "r1"}),
        ({"access_token": "legacy", "token_type": "Bearer"}, {"access_token": "legacy"}),
    ],
)
def test_connect_flow(call, web, token_response, stored) -> None:  # type: ignore[no-untyped-def]
    assert call("GET /api/me")[1]["todoist_available"] is True
    state = start(call)
    responses.post(TOKEN_URL, json=token_response)
    _, _, headers = call(
        "GET /api/oauth/todoist/callback", user=None, query={"code": "c", "state": state}
    )
    assert headers["location"] == "https://app.example.edu/?todoist=connected"
    assert parse_qs(responses.calls[0].request.body)["client_secret"] == ["td-secret"]
    assert json.loads(web.todoist_tokens.get("alice")) == stored
    me = call("GET /api/me")[1]
    assert me["todoist_connected"] and "todoist" in me["channels"]

    _, _, headers = call(
        "GET /api/oauth/todoist/callback", user=None, query={"code": "c", "state": state}
    )
    assert headers["location"].endswith("todoist=expired")  # one use only

    me = call("POST /api/me/todoist/disconnect")[1]
    assert not me["todoist_connected"] and "todoist" not in me["channels"]


@responses.activate
@pytest.mark.parametrize(
    ("query", "outcome"),
    [
        ({"error": "access_denied"}, "cancelled"),
        ({"error": "server_error"}, "failed"),
        ({"code": "c", "state": "alice.x"}, "expired"),
    ],
)
def test_callback_failures(call, query, outcome) -> None:  # type: ignore[no-untyped-def]
    start(call)
    _, _, headers = call("GET /api/oauth/todoist/callback", user=None, query=query)
    assert headers["location"] == f"https://app.example.edu/?todoist={outcome}"


@responses.activate
def test_failed_exchange_and_unavailable_app(call, web, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    state = start(call)
    responses.post(TOKEN_URL, status=400)
    _, _, headers = call(
        "GET /api/oauth/todoist/callback", user=None, query={"code": "c", "state": state}
    )
    assert headers["location"].endswith("todoist=failed")
    monkeypatch.setattr(web, "todoist_app", lambda: None)
    assert call("POST /api/me/todoist/connect")[0] == 503


def test_todoist_needs_a_connection(web: WebContext) -> None:
    web.users.ensure("u1", "a@example.edu", NOW)
    with pytest.raises(ConfigError, match="Connect your Todoist"):
        web.users.update_preferences(
            "u1", channels=["todoist"], lead_times=["2d"], digest="off", paused=False, now=NOW
        )


@responses.activate
def test_worker_builds_todoist_and_saves_rotated_tokens(web: WebContext) -> None:
    web.users.ensure("alice", "alice@example.edu", NOW)
    web.users.set_connected("todoist", "alice", True, NOW)
    settings = web.users.get("alice")
    assert settings is not None
    assert web.notifiers(settings) == [] or all(
        n.name != "todoist" for n in web.notifiers(settings)
    )

    web.todoist_tokens.put("alice", json.dumps({"refresh_token": "old"}))  # type: ignore[union-attr]
    todo = [n for n in web.notifiers(settings) if n.name == "todoist"]
    assert len(todo) == 1
    responses.post(
        TOKEN_URL, json={"access_token": "a", "refresh_token": "new", "expires_in": 3600}
    )
    todo[0]._token.headers()  # type: ignore[attr-defined]
    assert json.loads(web.todoist_tokens.get("alice")) == {"refresh_token": "new"}  # type: ignore[union-attr]

    web.todoist_tokens.put("alice", json.dumps({"access_token": "legacy"}))  # type: ignore[union-attr]
    [legacy] = [n for n in web.notifiers(settings) if n.name == "todoist"]
    assert legacy._token.headers() == {"Authorization": "Bearer legacy"}  # type: ignore[attr-defined]
