"""Scheduled work for the web app.

Every 30 minutes the dispatcher puts one SQS message per active user on a queue; the
worker runs the shared, tested pipeline for that one user. Users are processed in
parallel and in isolation: one user's broken feed never delays or breaks another's.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import islice
from typing import Any

import boto3
import requests

from ..http_client import make_session
from ..ics import FeedError, fetch_ics
from ..messages import digest_message
from ..notifiers import Notifier, PushNotifier
from ..notifiers.email import EmailNotifier
from ..notifiers.mstodo import COMMON_TOKEN_URL, MicrosoftTodoNotifier
from ..notifiers.ntfy import NtfyNotifier
from ..notifiers.oauth import OAuthToken, StaticToken
from ..notifiers.ticktick import TickTickNotifier
from ..notifiers.todoist import TOKEN_URL as TODOIST_TOKEN_URL
from ..notifiers.todoist import TodoistNotifier
from ..pipeline import Deps, PipelineError, run
from ..redact import redact, setup_logging
from ..schedule import LOCAL_TZ
from ..state import StateRepository
from .course_lookup import (
    BraveSearch,
    CourseNameService,
    CourseNameStore,
    handbook_reader,
    university_key,
)
from .feeds import FeedVault
from .microsoft import SCOPES, MicrosoftApp
from .microsoft import load_app as microsoft_load_app
from .ticktick import TickTickApp
from .ticktick import load_app as ticktick_load_app
from .todoist import TodoistApp
from .todoist import load_app as todoist_load_app
from .users import UserSettings, UserStore

logger = logging.getLogger(__name__)
DIGEST_HOUR = 8  # local time
DIGEST_DAYS = {"daily": 2, "weekly": 7}


@dataclass
class WebContext:
    users: UserStore
    assignments: Any  # DynamoDB Table keyed by (user, uid)
    session: requests.Session
    ses: Any
    sqs: Any
    queue_url: str
    from_email: str
    ntfy_server: str
    app_url: str
    # Microsoft To Do: per-user refresh tokens, and the registered app (None until set up).
    ms_tokens: FeedVault | None = None
    ms_app: Callable[[], MicrosoftApp | None] = field(default=lambda: None)
    # Todoist: the same shape.
    todoist_tokens: FeedVault | None = None
    todoist_app: Callable[[], TodoistApp | None] = field(default=lambda: None)
    course_names: CourseNameService | None = None  # code -> "Models of Computation"
    # TickTick: long-lived access tokens, no refresh.
    ticktick_tokens: FeedVault | None = None
    ticktick_app: Callable[[], TickTickApp | None] = field(default=lambda: None)

    def repo(self, user_id: str) -> StateRepository:
        return StateRepository(self.assignments, user=user_id)

    def push_notifiers(self, settings: UserSettings) -> list[Notifier]:
        """Channels that deliver a message now (email, phone). Needs no connected-app
        tokens, so the API can use it for "Send a test" without read access to them."""
        out: list[Notifier] = []
        if "ntfy" in settings.channels and settings.ntfy_topic:
            out.append(NtfyNotifier(self.session, self.ntfy_server, settings.ntfy_topic))
        if "email" in settings.channels and settings.email:
            out.append(EmailNotifier(self.ses, self.from_email, settings.email, self.app_url))
        return out

    def notifiers(self, settings: UserSettings) -> list[Notifier]:
        out = self.push_notifiers(settings)
        if "todoist" in settings.channels and settings.todoist_connected:
            todoist = self._todoist_notifier(settings)
            if todoist:
                out.append(todoist)
        if "ticktick" in settings.channels and settings.ticktick_connected:
            ticktick = self._ticktick_notifier(settings)
            if ticktick:
                out.append(ticktick)
        if "mstodo" in settings.channels and settings.ms_connected:
            todo = self._todo_notifier(settings)
            if todo:
                out.append(todo)
        return out

    def _ticktick_notifier(self, settings: UserSettings) -> Notifier | None:
        if self.ticktick_app() is None or self.ticktick_tokens is None:
            return None
        try:
            stored = json.loads(self.ticktick_tokens.get(settings.user_id))
        except LookupError:
            logger.warning("User %s has TickTick on but no TickTick token", settings.user_id)
            return None
        return TickTickNotifier(
            self.session,
            "Canvas",
            StaticToken(stored["access_token"]),
            due_offset=settings.todo_due_offset,
            repeat=settings.todo_repeat,
        )

    def _todoist_notifier(self, settings: UserSettings) -> Notifier | None:
        app = self.todoist_app()
        if app is None or self.todoist_tokens is None:
            return None
        vault, user_id = self.todoist_tokens, settings.user_id
        try:
            stored = json.loads(vault.get(user_id))
        except LookupError:
            logger.warning("User %s has Todoist on but no Todoist token", user_id)
            return None
        token: OAuthToken | StaticToken
        if "refresh_token" in stored:

            def save_rotated(new: str) -> None:
                # Todoist rotates refresh tokens and revokes everything if an old one is
                # reused, so the newest must be saved every time.
                vault.put(user_id, json.dumps({"refresh_token": new}))

            token = OAuthToken(
                self.session,
                TODOIST_TOKEN_URL,
                {
                    "client_id": app.client_id,
                    "client_secret": app.client_secret,
                    "refresh_token": stored["refresh_token"],
                },
                on_rotated=save_rotated,
            )
        else:
            token = StaticToken(stored["access_token"])
        return TodoistNotifier(
            self.session,
            "Canvas",
            token,
            due_offset=settings.todo_due_offset,
            repeat=settings.todo_repeat,
        )

    def _todo_notifier(self, settings: UserSettings) -> Notifier | None:
        app = self.ms_app()
        if app is None or self.ms_tokens is None:
            return None
        vault, user_id = self.ms_tokens, settings.user_id
        try:
            refresh = json.loads(vault.get(user_id))["refresh_token"]
        except LookupError:
            logger.warning("User %s has To Do on but no Microsoft token", user_id)
            return None

        def save_rotated(token: str) -> None:
            # Microsoft rotates refresh tokens on use; keep the newest.
            vault.put(user_id, json.dumps({"refresh_token": token}))

        token = OAuthToken(
            self.session,
            COMMON_TOKEN_URL,
            {
                "client_id": app.client_id,
                "client_secret": app.client_secret,
                "refresh_token": refresh,
                "scope": SCOPES,
            },
            on_rotated=save_rotated,
        )
        return MicrosoftTodoNotifier(
            self.session,
            "Canvas",
            token,
            due_offset=settings.todo_due_offset,
            repeat=settings.todo_repeat,
        )


_context: WebContext | None = None


def context() -> WebContext:
    """Built once per Lambda container from environment variables set by the template."""
    global _context
    if _context is None:
        dynamodb = boto3.resource("dynamodb")
        session = make_session()
        _context = WebContext(
            users=UserStore(
                dynamodb.Table(os.environ["USERS_TABLE"]),
                FeedVault(boto3.client("ssm"), os.environ["FEED_PARAMETER_PATH"]),
            ),
            assignments=dynamodb.Table(os.environ["ASSIGNMENTS_TABLE"]),
            session=session,
            course_names=_course_names(session, dynamodb),
            ses=boto3.client("sesv2"),
            sqs=boto3.client("sqs"),
            queue_url=os.environ.get("WORK_QUEUE_URL", ""),
            from_email=os.environ.get("FROM_EMAIL", ""),
            ntfy_server=os.environ.get("NTFY_SERVER", "https://ntfy.sh"),
            app_url=_app_url(),
            ms_tokens=FeedVault(boto3.client("ssm"), os.environ.get("MS_TOKEN_PATH", "/unset")),
            ms_app=_app_loader("MS_APP_PARAMETER", microsoft_load_app),
            todoist_tokens=FeedVault(
                boto3.client("ssm"), os.environ.get("TODOIST_TOKEN_PATH", "/unset")
            ),
            todoist_app=_app_loader("TODOIST_APP_PARAMETER", todoist_load_app),
            ticktick_tokens=FeedVault(
                boto3.client("ssm"), os.environ.get("TICKTICK_TOKEN_PATH", "/unset")
            ),
            ticktick_app=_app_loader("TICKTICK_APP_PARAMETER", ticktick_load_app),
        )
    return _context


def _app_loader[T](env_name: str, loader: Callable[[Any, str], T | None]) -> Callable[[], T | None]:
    """Load an OAuth app's credentials on first use and cache them for the container."""
    name = os.environ.get(env_name)
    cache: dict[str, T | None] = {}

    def load() -> T | None:
        if not name:
            return None
        if cache.get("app") is None:  # keep checking until it's been set up
            cache["app"] = loader(boto3.client("ssm"), name)
        return cache["app"]

    return load


def _course_names(session: requests.Session, dynamodb: Any) -> CourseNameService | None:
    table = os.environ.get("COURSE_NAMES_TABLE")
    if not table:
        return None

    def api_key(ssm: Any, name: str) -> BraveSearch | None:
        try:
            key = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
        except ssm.exceptions.ParameterNotFound:
            return None  # search not set up yet: names fall back to the code
        return BraveSearch(session, str(key).strip())

    return CourseNameService(
        CourseNameStore(dynamodb.Table(table)),
        handbook_reader(session),
        _app_loader("SEARCH_API_KEY_PARAMETER", api_key),
        int(os.environ.get("SEARCH_MONTHLY_CAP", "900")),
    )


def _app_url() -> str:
    """The site's public URL, published by the stack as an SSM parameter."""
    name = os.environ.get("APP_URL_PARAMETER")
    if not name:
        return os.environ.get("APP_URL", "")
    try:
        return str(boto3.client("ssm").get_parameter(Name=name)["Parameter"]["Value"]).rstrip("/")
    except Exception as exc:  # links in emails are a nicety; never block reminders on them
        logger.warning("Could not read the app URL: %s", type(exc).__name__)
        return ""


# --- dispatcher ---------------------------------------------------------------------------


def dispatch_handler(event: dict[str, Any], _: Any) -> dict[str, int]:
    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    return {"dispatched": dispatch(context())}


def dispatch(ctx: WebContext) -> int:
    count = 0
    for chunk in _chunks(ctx.users.active_user_ids(), 10):  # SQS batch limit
        ctx.sqs.send_message_batch(
            QueueUrl=ctx.queue_url,
            Entries=[
                {"Id": str(i), "MessageBody": json.dumps({"user": user_id})}
                for i, user_id in enumerate(chunk)
            ],
        )
        count += len(chunk)
    logger.info("Dispatched %d users", count)
    return count


# --- worker -------------------------------------------------------------------------------


def worker_handler(event: dict[str, Any], _: Any) -> dict[str, list[dict[str, str]]]:
    """SQS batch handler. Only unexpected failures are retried (and end up in the DLQ);
    a user's own problems, like a dead feed link, are recorded for their dashboard."""
    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    failures = []
    for record in event.get("Records", []):
        try:
            run_for_user(context(), json.loads(record["body"])["user"], datetime.now(UTC))
        except Exception:
            logger.exception("Worker failed for message %s", record.get("messageId"))
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}


def run_for_user(ctx: WebContext, user_id: str, now: datetime) -> dict[str, int]:
    settings = ctx.users.get(user_id)
    if settings is None or settings.status != "active" or not settings.has_feed:
        return {}
    try:
        feed_url = ctx.users.feed_url(user_id)
    except LookupError:
        ctx.users.record_run(user_id, now, "Your Canvas link is missing. Paste it again.")
        return {}
    deps = Deps(
        config=settings.to_config(ctx.ntfy_server),
        repo=ctx.repo(user_id),
        notifiers=ctx.notifiers(settings),
        fetch_feed=lambda: fetch_ics(ctx.session, feed_url),
        course_names=ctx.course_names.for_feed(feed_url) if ctx.course_names else None,
    )
    summary: dict[str, int] = {}
    error = None
    try:
        summary = run(deps, now)
    except (FeedError, PipelineError) as exc:
        error = redact(str(exc))
        logger.warning("Run for %s finished with a problem: %s", user_id, error)
    ctx.users.record_run(user_id, now, error, university=university_key(feed_url))
    send_digest_if_due(ctx, settings, deps, now)
    return summary


def send_digest_if_due(ctx: WebContext, settings: UserSettings, deps: Deps, now: datetime) -> bool:
    """At 8am Melbourne time: daily, or Mondays for weekly. Claimed first, so at most once."""
    local = now.astimezone(LOCAL_TZ)
    if settings.digest not in DIGEST_DAYS or local.hour != DIGEST_HOUR:
        return False
    if settings.digest == "weekly":
        if local.weekday() != 0:
            return False
        period = f"weekly:{local:%G-W%V}"
    else:
        period = f"daily:{local:%Y-%m-%d}"
    message = digest_message(
        list(deps.repo.load_all().values()), now, DIGEST_DAYS[settings.digest], settings.digest
    )
    if message is None or not ctx.users.claim_once(settings.user_id, "last_digest", period):
        return False
    for notifier in deps.notifiers:
        if isinstance(notifier, PushNotifier):
            try:
                notifier.send(message)
            except Exception as exc:
                logger.warning("Digest via %s failed: %s", notifier.name, type(exc).__name__)
    return True


def _chunks(items: Iterable[str], size: int) -> Iterator[list[str]]:
    iterator = iter(items)
    while chunk := list(islice(iterator, size)):
        yield chunk
