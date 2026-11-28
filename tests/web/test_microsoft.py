import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import responses

from canvas_reminder.config import ConfigError
from canvas_reminder.notifiers.mstodo import COMMON_TOKEN_URL, MicrosoftTodoNotifier
from canvas_reminder.notifiers.oauth import OAuthToken
from canvas_reminder.web import api, worker
from canvas_reminder.web.worker import WebContext
from tests.conftest import NOW, make_assignment, stored

ESSAY = stored(make_assignment())  # due Sat 24 Oct 2026, 11:59 pm AEDT
LEADS = (timedelta(days=2),)


def todo(**options: object) -> MicrosoftTodoNotifier:
    token = OAuthToken(None, "https://token.test", {"refresh_token": "r"})  # type: ignore[arg-type]
    return MicrosoftTodoNotifier(None, "Canvas", token, clock=lambda: NOW, **options)  # type: ignore[arg-type]


# --- task options ---------------------------------------------------------------------


def test_default_task_is_due_on_the_canvas_date_and_does_not_repeat() -> None:
    body = todo()._task_body(ESSAY, LEADS)
    assert body["dueDateTime"]["dateTime"] == "2026-10-24T23:59:00"
    assert body["recurrence"] is None and body["title"] == ESSAY.label


def test_due_date_can_be_earlier_than_canvas() -> None:
    body = todo(due_offset=timedelta(days=2))._task_body(ESSAY, LEADS)
    assert body["dueDateTime"]["dateTime"] == "2026-10-22T23:59:00"
    assert body["reminderDateTime"]["dateTime"] == "2026-10-22T23:59:00"  # still from Canvas


def test_daily_repeat_runs_from_today_until_the_due_date() -> None:
    body = todo(repeat="daily", due_offset=timedelta(days=1))._task_body(ESSAY, LEADS)
    assert body["recurrence"] == {
        "pattern": {"type": "daily", "interval": 1},
        "range": {"type": "endDate", "startDate": "2026-10-20", "endDate": "2026-10-23"},
    }
    assert body["dueDateTime"]["dateTime"] == "2026-10-20T23:59:00"  # first occurrence: today
    assert body["title"].endswith("(due Sat 24 Oct, 11:59 pm AEDT)")


def test_weekly_repeat_uses_todays_weekday() -> None:
    pattern = todo(repeat="weekly")._task_body(ESSAY, LEADS)["recurrence"]["pattern"]
    assert pattern["type"] == "weekly" and pattern["daysOfWeek"] == ["tuesday"]


def test_nothing_to_repeat_when_due_today() -> None:
    due_today = stored(make_assignment(due=NOW + timedelta(hours=5)))
    assert todo(repeat="daily")._task_body(due_today, LEADS)["recurrence"] is None


def test_options_are_part_of_the_sync_fingerprint() -> None:
    assert todo().options_key() != todo(repeat="daily").options_key()
    assert todo().options_key() != todo(due_offset=timedelta(days=1)).options_key()
    with pytest.raises(ValueError):
        todo(repeat="hourly")


# --- user settings --------------------------------------------------------------------


def test_todo_needs_a_connected_account_and_options_are_validated(web: WebContext) -> None:
    web.users.ensure("u1", "a@example.edu", NOW)
    prefs = {"lead_times": ["2d"], "digest": "off", "paused": False, "now": NOW}
    with pytest.raises(ConfigError, match="Connect your Microsoft account"):
        web.users.update_preferences("u1", channels=["mstodo"], **prefs)  # type: ignore[arg-type]

    connected = web.users.set_microsoft("u1", True, NOW)
    assert connected.ms_connected and connected.channels == ("email", "mstodo")
    saved = web.users.update_preferences(
        "u1",
        channels=["mstodo"],
        todo_due="1d",
        todo_repeat="daily",
        **prefs,  # type: ignore[arg-type]
    )
    assert (saved.todo_due, saved.todo_repeat, saved.todo_due_offset) == (
        "1d",
        "daily",
        timedelta(days=1),
    )
    kept = web.users.update_preferences("u1", channels=["mstodo"], **prefs)  # type: ignore[arg-type]
    assert (kept.todo_due, kept.todo_repeat) == ("1d", "daily")  # omitted = unchanged
    for bad in ({"todo_due": "9d"}, {"todo_repeat": "hourly"}):
        with pytest.raises(ConfigError):
            web.users.update_preferences("u1", channels=["mstodo"], **prefs, **bad)  # type: ignore[arg-type]

    disconnected = web.users.set_microsoft("u1", False, NOW)
    assert not disconnected.ms_connected and disconnected.channels == ("email",)


def test_sign_in_state_is_single_use_and_expires(web: WebContext) -> None:
    web.users.ensure("u1", "a@example.edu", NOW)
    web.users.start_microsoft("u1", "secret", "verifier", NOW)
    assert web.users.take_microsoft_state("u1", "wrong", NOW) is None
    web.users.start_microsoft("u1", "secret", "verifier", NOW)
    assert web.users.take_microsoft_state("u1", "secret", NOW) == "verifier"
    assert web.users.take_microsoft_state("u1", "secret", NOW) is None  # used up
    web.users.start_microsoft("u1", "secret", "verifier", NOW)
    assert web.users.take_microsoft_state("u1", "secret", NOW + timedelta(minutes=11)) is None
    assert web.users.take_microsoft_state("ghost", "secret", NOW) is None


# --- API: connect, callback, disconnect --------------------------------------------------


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
        parsed = json.loads(response["body"]) if response["body"] else {}
        return response["statusCode"], parsed, response["headers"]

    return _call


def start(call) -> dict:  # type: ignore[no-untyped-def]
    status, body, _ = call("POST /api/me/microsoft/connect")
    assert status == 200
    params = {k: v[0] for k, v in parse_qs(urlsplit(body["url"]).query).items()}
    assert params["client_id"] == "client-123" and params["code_challenge_method"] == "S256"
    assert params["redirect_uri"] == "https://app.example.edu/api/oauth/microsoft/callback"
    assert params["state"].startswith("alice.") and "Tasks.ReadWrite" in params["scope"]
    return params


@responses.activate
def test_connect_flow_stores_the_token_and_turns_todo_on(call, web) -> None:  # type: ignore[no-untyped-def]
    assert call("GET /api/me")[1]["microsoft_available"] is True
    params = start(call)
    responses.post(COMMON_TOKEN_URL, json={"refresh_token": "refresh-xyz", "access_token": "a"})

    status, _, headers = call(
        "GET /api/oauth/microsoft/callback",
        user=None,
        query={"code": "c0de", "state": params["state"]},
    )
    assert status == 302 and headers["location"] == "https://app.example.edu/?microsoft=connected"
    sent = parse_qs(responses.calls[0].request.body)
    assert sent["code_verifier"][0] and sent["client_secret"] == ["secret-456"]
    assert json.loads(web.ms_tokens.get("alice")) == {"refresh_token": "refresh-xyz"}
    me = call("GET /api/me")[1]
    assert me["microsoft_connected"] and "mstodo" in me["channels"]

    # The same state cannot be replayed.
    status, _, headers = call(
        "GET /api/oauth/microsoft/callback",
        user=None,
        query={"code": "c0de", "state": params["state"]},
    )
    assert headers["location"].endswith("microsoft=expired")

    status, me, _ = call("POST /api/me/microsoft/disconnect")
    assert not me["microsoft_connected"] and "mstodo" not in me["channels"]
    with pytest.raises(LookupError):
        web.ms_tokens.get("alice")


@responses.activate
@pytest.mark.parametrize(
    ("query", "outcome"),
    [
        ({"error": "access_denied", "error_description": "The user declined"}, "cancelled"),
        (
            {"error": "consent_required", "error_description": "AADSTS65001: needs admin approval"},
            "blocked",
        ),
        ({"code": "c", "state": "alice.not-the-state"}, "expired"),
        ({"code": "c"}, "expired"),
    ],
)
def test_callback_failures_redirect_with_a_reason(call, query, outcome) -> None:  # type: ignore[no-untyped-def]
    start(call)
    _, _, headers = call("GET /api/oauth/microsoft/callback", user=None, query=query)
    assert headers["location"] == f"https://app.example.edu/?microsoft={outcome}"


@responses.activate
def test_failed_code_exchange(call) -> None:  # type: ignore[no-untyped-def]
    params = start(call)
    responses.post(COMMON_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    _, _, headers = call(
        "GET /api/oauth/microsoft/callback",
        user=None,
        query={"code": "c", "state": params["state"]},
    )
    assert headers["location"].endswith("microsoft=failed")


def test_connect_unavailable_until_the_app_is_registered(call, web, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(web, "ms_app", lambda: None)
    assert call("POST /api/me/microsoft/connect")[0] == 503
    assert call("GET /api/me")[1]["microsoft_available"] is False


def test_preferences_api_saves_todo_options(call, web) -> None:  # type: ignore[no-untyped-def]
    call("GET /api/me")
    web.users.set_microsoft("alice", True, NOW)
    status, me, _ = call(
        "PUT /api/me/preferences",
        {"channels": ["mstodo"], "lead_times": ["2d"], "todo_due": "2d", "todo_repeat": "weekly"},
    )
    assert status == 200 and (me["todo_due"], me["todo_repeat"]) == ("2d", "weekly")


# --- worker ---------------------------------------------------------------------------


@responses.activate
def test_worker_builds_todo_and_saves_rotated_tokens(web: WebContext) -> None:
    web.users.ensure("alice", "alice@example.edu", NOW)
    web.users.set_microsoft("alice", True, NOW)
    web.users.update_preferences(
        "alice",
        channels=["mstodo"],
        lead_times=["2d"],
        digest="off",
        paused=False,
        now=NOW,
        todo_repeat="daily",
    )
    settings = web.users.get("alice")
    assert settings is not None
    assert web.notifiers(settings) == []  # no token stored yet: skipped, not crashing

    web.ms_tokens.put("alice", json.dumps({"refresh_token": "old"}))  # type: ignore[union-attr]
    [notifier] = web.notifiers(settings)
    assert isinstance(notifier, MicrosoftTodoNotifier) and notifier.options_key().endswith(
        "repeat-daily"
    )
    responses.post(COMMON_TOKEN_URL, json={"access_token": "a", "refresh_token": "new"})
    notifier._token.headers()
    assert json.loads(web.ms_tokens.get("alice")) == {"refresh_token": "new"}  # type: ignore[union-attr]


@responses.activate
def test_user_ids_containing_dots_still_round_trip(call, web, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(api, "context", lambda: web)
    _status, body, _ = call("POST /api/me/microsoft/connect", user="first.last")
    state = parse_qs(urlsplit(body["url"]).query)["state"][0]
    responses.post(COMMON_TOKEN_URL, json={"refresh_token": "r"})
    _, _, headers = call(
        "GET /api/oauth/microsoft/callback", user=None, query={"code": "c", "state": state}
    )
    assert headers["location"].endswith("microsoft=connected")
    token = web.users.new_apple_token("first.last")
    assert web.users.user_for_apple_token(token) == "first.last"
