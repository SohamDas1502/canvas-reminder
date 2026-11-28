"""HTTP API for the web app (API Gateway HTTP API, payload format 2.0).

Every `/api/me/*` route sits behind the Cognito JWT authorizer, and the user id comes
only from the verified token, never from the request body, so a user can only ever
read or change their own data. `/api/apple/feed` is public and checks its own token.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import boto3

from ..apple import build_feed, pending_items
from ..config import ConfigError
from ..courses import short_code
from ..http_client import HttpError
from ..ics import FeedError, fetch_ics, normalize_feed_url, parse_assignments
from ..models import Message
from ..notifiers import PushNotifier
from ..redact import setup_logging
from ..schedule import format_local, humanize
from . import microsoft, ticktick, todoist
from .course_lookup import university_domain
from .worker import WebContext, context

logger = logging.getLogger(__name__)
PREVIEW_LIMIT = 10


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Request:
    method: str
    path: str
    body: dict[str, Any]
    headers: dict[str, str]
    claims: dict[str, Any]
    query: dict[str, str]

    @property
    def user_id(self) -> str:
        sub = self.claims.get("sub")
        if not sub:
            raise ApiError(401, "Please sign in again")
        return str(sub)

    @property
    def email(self) -> str:
        return str(self.claims.get("email", ""))


Handler = Callable[[WebContext, Request, datetime], dict[str, Any]]
ROUTES: dict[str, Handler] = {}


def route(key: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        ROUTES[key] = fn
        return fn

    return register


def lambda_handler(event: dict[str, Any], _: Any) -> dict[str, Any]:
    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    handler = ROUTES.get(event.get("routeKey", ""))
    if handler is None:
        return _json(404, {"error": "Not found"})
    try:
        result = handler(context(), _request(event), datetime.now(UTC))
        return result if "statusCode" in result else _json(200, result)
    except ApiError as exc:
        return _json(exc.status, {"error": exc.message})
    except Exception:
        logger.exception("Unhandled error on %s", event.get("routeKey"))
        return _json(500, {"error": "Something went wrong on our side. Please try again."})


# --- routes -------------------------------------------------------------------------------


@route("GET /api/me")
def get_me(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Also creates the user record on first sign-in."""
    settings = ctx.users.ensure(req.user_id, req.email, now)
    return {
        **settings.public(),
        "ntfy_server": ctx.ntfy_server,
        "apple_feed_url": f"{ctx.app_url}/api/apple/feed",
        "microsoft_available": ctx.ms_app() is not None,
        "todoist_available": ctx.todoist_app() is not None,
        "ticktick_available": ctx.ticktick_app() is not None,
    }


@route("PUT /api/me/feed")
def put_feed(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Check the link really is a Canvas calendar, then store it encrypted."""
    ctx.users.ensure(req.user_id, req.email, now)
    try:
        url = normalize_feed_url(str(req.body.get("url", "")))
        assignments = parse_assignments(fetch_ics(ctx.session, url))
    except FeedError:
        raise ApiError(
            400,
            "That doesn't look like a Canvas calendar feed. In Canvas, open Calendar, "
            "click 'Calendar Feed' (bottom right) and copy the whole link.",
        ) from None
    ctx.users.set_feed(req.user_id, url, now)
    _run_soon(ctx, req.user_id)
    upcoming = [a for a in assignments if a.due > now]
    return {
        "upcoming_count": len(upcoming),
        "preview": [
            {
                "title": a.title,
                "course": _course_name(ctx, url, a.course),
                "due": format_local(a.due),
            }
            for a in upcoming[:PREVIEW_LIMIT]
        ],
    }


@route("PUT /api/me/preferences")
def put_preferences(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    body = req.body
    try:
        settings = ctx.users.update_preferences(
            req.user_id,
            channels=[str(c) for c in body.get("channels", [])],
            lead_times=[str(x) for x in body.get("lead_times", [])],
            digest=str(body.get("digest", "off")),
            paused=bool(body.get("paused", False)),
            now=now,
            todo_due=str(body["todo_due"]) if "todo_due" in body else None,
            todo_repeat=str(body["todo_repeat"]) if "todo_repeat" in body else None,
        )
    except ConfigError as exc:
        raise ApiError(400, str(exc)) from None
    return settings.public()


@route("POST /api/me/test")
def send_test(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Send a test reminder to every chosen channel. At most once a minute."""
    settings = ctx.users.get(req.user_id)
    if settings is None:
        raise ApiError(404, "Finish setup first")
    if not ctx.users.claim_once(req.user_id, "last_test", now.strftime("%Y-%m-%dT%H:%M")):
        raise ApiError(429, "You just sent a test. Try again in a minute.")
    message = _test_message(ctx, req.user_id, now)
    results: dict[str, str] = {}
    for notifier in ctx.push_notifiers(settings):
        if isinstance(notifier, PushNotifier):
            try:
                notifier.send(message)
                results[notifier.name] = "sent"
            except Exception as exc:
                logger.warning("Test via %s failed: %s", notifier.name, type(exc).__name__)
                results[notifier.name] = "failed"
    return {"results": results}


@route("POST /api/me/apple-token")
def new_apple_token(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    ctx.users.ensure(req.user_id, req.email, now)
    return {"token": ctx.users.new_apple_token(req.user_id)}


def _run_soon(ctx: WebContext, user_id: str) -> None:
    """Queue this user's first run now, so a new student isn't waiting for the next
    scheduled round (up to 30 minutes) before reminders and the Shortcut work."""
    try:
        ctx.sqs.send_message(QueueUrl=ctx.queue_url, MessageBody=json.dumps({"user": user_id}))
    except Exception as exc:  # the scheduled run picks them up anyway
        logger.warning("Could not queue a run: %s", type(exc).__name__)


@route("GET /api/me/assignments")
def list_assignments(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    records = sorted(ctx.repo(req.user_id).load_all().values(), key=lambda r: r.due)
    return {
        "assignments": [
            {
                "title": r.title,
                "course": r.course_display,
                "due": format_local(r.due),
                "status": r.status.value,
                "url": r.url,
            }
            for r in records
            if r.due > now
        ]
    }


@route("DELETE /api/me")
def delete_me(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Delete everything we hold about the user, then their sign-in account."""
    for vault in (ctx.ms_tokens, ctx.todoist_tokens, ctx.ticktick_tokens):
        if vault is not None:
            vault.delete(req.user_id)
    deleted = ctx.users.delete(req.user_id, ctx.assignments)
    pool = os.environ.get("USER_POOL_ID")
    if pool:
        username = str(req.claims.get("cognito:username") or req.user_id)
        boto3.client("cognito-idp").admin_delete_user(UserPoolId=pool, Username=username)
    return {"deleted_items": deleted}


@route("POST /api/me/microsoft/connect")
def microsoft_connect(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Start Microsoft sign-in: returns the URL the browser should go to."""
    app = ctx.ms_app()
    if app is None:
        raise ApiError(503, "Microsoft To Do isn't available yet.")
    ctx.users.ensure(req.user_id, req.email, now)
    secret = secrets.token_urlsafe(24)
    verifier, challenge = microsoft.pkce_pair()
    ctx.users.start_microsoft(req.user_id, secret, verifier, now)
    state = f"{req.user_id}.{secret}"
    return {"url": microsoft.authorize_url(app, _callback_url(ctx), state, challenge)}


@route("GET /api/oauth/microsoft/callback")
def microsoft_callback(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Microsoft sends the browser here after sign-in. Public route: the state proves
    which user started it, and it can be used once, within 10 minutes."""
    if "error" in req.query:
        reason = microsoft.denial_reason(req.query["error"], req.query.get("error_description", ""))
        return _redirect(ctx, f"/?microsoft={reason}")
    user_id, _, secret = req.query.get("state", "").rpartition(".")
    code = req.query.get("code", "")
    app = ctx.ms_app()
    verifier = ctx.users.take_microsoft_state(user_id, secret, now) if user_id and secret else None
    if not code or verifier is None or app is None or ctx.ms_tokens is None:
        return _redirect(ctx, "/?microsoft=expired")
    try:
        refresh = microsoft.exchange_code(ctx.session, app, code, verifier, _callback_url(ctx))
    except HttpError as exc:
        logger.warning("Microsoft code exchange failed: %s", exc)
        return _redirect(ctx, "/?microsoft=failed")
    ctx.ms_tokens.put(user_id, json.dumps({"refresh_token": refresh}))
    ctx.users.set_microsoft(user_id, True, now)
    return _redirect(ctx, "/?microsoft=connected")


@route("POST /api/me/microsoft/disconnect")
def microsoft_disconnect(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Forget the Microsoft token. Tasks already in To Do stay there."""
    if ctx.ms_tokens is not None:
        ctx.ms_tokens.delete(req.user_id)
    return ctx.users.set_microsoft(req.user_id, False, now).public()


@route("POST /api/me/todoist/connect")
def todoist_connect(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Start Todoist sign-in: returns the URL the browser should go to."""
    app = ctx.todoist_app()
    if app is None:
        raise ApiError(503, "Todoist isn't available yet.")
    ctx.users.ensure(req.user_id, req.email, now)
    secret = secrets.token_urlsafe(24)
    ctx.users.start_oauth("todoist", req.user_id, secret, "-", now)
    state = f"{req.user_id}.{secret}"
    return {"url": todoist.authorize_url(app, _todoist_callback_url(ctx), state)}


@route("GET /api/oauth/todoist/callback")
def todoist_callback(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Todoist sends the browser here after sign-in. Public route: the one-time state
    proves which user started it."""
    if "error" in req.query:
        return _redirect(ctx, f"/?todoist={todoist.denial_reason(req.query['error'])}")
    user_id, _, secret = req.query.get("state", "").rpartition(".")
    code = req.query.get("code", "")
    app = ctx.todoist_app()
    started = (
        ctx.users.take_oauth_state("todoist", user_id, secret, now) if user_id and secret else None
    )
    if not code or started is None or app is None or ctx.todoist_tokens is None:
        return _redirect(ctx, "/?todoist=expired")
    try:
        tokens = todoist.exchange_code(ctx.session, app, code, _todoist_callback_url(ctx))
    except HttpError as exc:
        logger.warning("Todoist code exchange failed: %s", exc)
        return _redirect(ctx, "/?todoist=failed")
    ctx.todoist_tokens.put(user_id, json.dumps(tokens))
    ctx.users.set_connected("todoist", user_id, True, now)
    return _redirect(ctx, "/?todoist=connected")


@route("POST /api/me/todoist/disconnect")
def todoist_disconnect(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Forget the Todoist token. Tasks already in Todoist stay there."""
    if ctx.todoist_tokens is not None:
        ctx.todoist_tokens.delete(req.user_id)
    return ctx.users.set_connected("todoist", req.user_id, False, now).public()


@route("POST /api/me/ticktick/connect")
def ticktick_connect(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Start TickTick sign-in: returns the URL the browser should go to."""
    app = ctx.ticktick_app()
    if app is None:
        raise ApiError(503, "TickTick isn't available yet.")
    ctx.users.ensure(req.user_id, req.email, now)
    secret = secrets.token_urlsafe(24)
    ctx.users.start_oauth("ticktick", req.user_id, secret, "-", now)
    state = f"{req.user_id}.{secret}"
    return {"url": ticktick.authorize_url(app, _ticktick_callback_url(ctx), state)}


@route("GET /api/oauth/ticktick/callback")
def ticktick_callback(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """TickTick sends the browser here after sign-in. Public route: the one-time state
    proves which user started it."""
    if "error" in req.query:
        return _redirect(ctx, f"/?ticktick={ticktick.denial_reason(req.query['error'])}")
    user_id, _, secret = req.query.get("state", "").rpartition(".")
    code = req.query.get("code", "")
    app = ctx.ticktick_app()
    started = (
        ctx.users.take_oauth_state("ticktick", user_id, secret, now) if user_id and secret else None
    )
    if not code or started is None or app is None or ctx.ticktick_tokens is None:
        return _redirect(ctx, "/?ticktick=expired")
    try:
        tokens = ticktick.exchange_code(ctx.session, app, code, _ticktick_callback_url(ctx))
    except HttpError as exc:
        logger.warning("TickTick code exchange failed: %s", exc)
        return _redirect(ctx, "/?ticktick=failed")
    ctx.ticktick_tokens.put(user_id, json.dumps(tokens))
    ctx.users.set_connected("ticktick", user_id, True, now)
    return _redirect(ctx, "/?ticktick=connected")


@route("POST /api/me/ticktick/disconnect")
def ticktick_disconnect(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """Forget the TickTick token. Tasks already in TickTick stay there."""
    if ctx.ticktick_tokens is not None:
        ctx.ticktick_tokens.delete(req.user_id)
    return ctx.users.set_connected("ticktick", req.user_id, False, now).public()


@route("GET /api/apple/feed")
def apple_feed(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    user_id, settings = _apple_user(ctx, req)
    config = settings.to_config(ctx.ntfy_server)
    records = list(ctx.repo(user_id).load_all().values())
    if req.query.get("pending") != "1":
        return build_feed(records, config, now)
    items = pending_items(records, config, now, settings.todo_due_offset)
    for item in items:
        query = urlencode({"uid": item["id"], "v": item["version"]})
        item["ack_url"] = f"{ctx.app_url}/api/apple/ack?{query}"
    return {"generated": now.isoformat(), "items": items, "summary": apple_summary(items, records)}


@route("POST /api/apple/ack")
def apple_ack(ctx: WebContext, req: Request, now: datetime) -> dict[str, Any]:
    """The Shortcut confirms it added a reminder, so it isn't sent again."""
    user_id, _ = _apple_user(ctx, req)
    uid, version = req.query.get("uid", ""), req.query.get("v", "")
    if not uid or not version:
        raise ApiError(400, "uid and v are required")
    if not ctx.repo(user_id).set_ref(uid, "apple", "phone", version):
        raise ApiError(404, "Unknown assignment")
    return {"ok": True}


AUTOMATION_TIP = (
    "Tip: to get new assignments automatically, open Shortcuts → Automation → + → "
    "Time of Day → 8:00 am, Daily → Run Immediately → choose Duely."
)


def apple_summary(items: list[dict[str, Any]], records: Any) -> str:
    """The notification the Shortcut shows after a run; empty means "show nothing"."""
    if not items:
        return ""
    count = len(items)
    text = f"Added {count} new assignment{'' if count == 1 else 's'} to Reminders."
    first_time = not any("apple" in r.refs for r in records)
    return f"{text}\n{AUTOMATION_TIP}" if first_time else text


def _apple_user(ctx: WebContext, req: Request) -> tuple[str, Any]:
    # Tolerate a pasted "Bearer …" value being prefixed with Bearer again.
    token = req.headers.get("authorization", "").strip()
    while token.lower().startswith("bearer "):
        token = token[7:].strip()
    user_id = ctx.users.user_for_apple_token(token) if token else None
    if user_id is None:
        raise ApiError(401, "Missing or wrong token")
    settings = ctx.users.get(user_id)
    if settings is None or "apple" not in settings.channels or settings.status != "active":
        raise ApiError(404, "Apple Reminders is turned off for this account")
    return user_id, settings


# --- helpers ------------------------------------------------------------------------------


def _request(event: dict[str, Any]) -> Request:
    raw = event.get("body") or ""
    if raw and event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        raise ApiError(400, "Request body must be JSON") from None
    context_ = event.get("requestContext", {})
    claims = context_.get("authorizer", {}).get("jwt", {}).get("claims", {})
    return Request(
        query={k: str(v) for k, v in (event.get("queryStringParameters") or {}).items()},
        method=context_.get("http", {}).get("method", ""),
        path=event.get("rawPath", ""),
        body=body if isinstance(body, dict) else {},
        headers={k.lower(): v for k, v in (event.get("headers") or {}).items()},
        claims=claims,
    )


def _callback_url(ctx: WebContext) -> str:
    return f"{ctx.app_url}{microsoft.CALLBACK_PATH}"


def _ticktick_callback_url(ctx: WebContext) -> str:
    return f"{ctx.app_url}{ticktick.CALLBACK_PATH}"


def _todoist_callback_url(ctx: WebContext) -> str:
    return f"{ctx.app_url}{todoist.CALLBACK_PATH}"


def _test_message(ctx: WebContext, user_id: str, now: datetime) -> Message:
    """A preview that looks like a real reminder, using the next assignment if there is one."""
    upcoming = sorted(
        (r for r in ctx.repo(user_id).load_all().values() if r.due > now), key=lambda r: r.due
    )
    if not upcoming:
        return Message(
            "Test: you're all set",
            "This is how your reminders will arrive.\n"
            "We'll remind you before each Canvas assignment is due.",
            ("white_check_mark",),
        )
    record = upcoming[0]
    return Message(
        f"Test: {record.label}",
        f"This is how your reminders will look.\nDue {format_local(record.due)} "
        f"(in {humanize(record.due - now)})",
        ("white_check_mark",),
        click=record.url,
    )


def _course_name(ctx: WebContext, feed_url: str, course: str) -> str:
    if ctx.course_names is None:
        return short_code(course)
    return ctx.course_names.name(university_domain(feed_url), course)


def _redirect(ctx: WebContext, path: str) -> dict[str, Any]:
    return {
        "statusCode": 302,
        "headers": {"location": f"{ctx.app_url}{path}", "cache-control": "no-store"},
        "body": "",
    }


def _json(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body),
    }
