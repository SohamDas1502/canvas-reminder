"""Per-user settings for the web app, in DynamoDB (one item per user, keyed by Cognito `sub`).

The Canvas feed link is not in this table at all: it lives in its own encrypted SSM
parameter (see feeds.py); the table only records that one exists. The Apple Reminders token
is stored only as a SHA-256 hash: the user sees it once, and we can verify it but never
show it again.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

from ..config import Config, ConfigError, config_from_dict, format_duration, parse_leads
from .feeds import FeedVault

# Channels the web app offers in this phase. Google Calendar and To Do come later.
WEB_CHANNELS = ("email", "ntfy", "apple", "mstodo", "todoist", "ticktick")
# Apps connected by OAuth: provider -> (attribute prefix in the users table, channel).
OAUTH_PROVIDERS = {
    "microsoft": ("ms", "mstodo"),
    "todoist": ("todoist", "todoist"),
    "ticktick": ("ticktick", "ticktick"),
}
DIGESTS = ("off", "daily", "weekly")
# Microsoft To Do task options: the task's due date relative to Canvas's, and repeating.
TODO_DUE_OPTIONS = ("due", "1d", "2d", "3d")
TODO_REPEATS = ("none", "daily", "weekly")
OAUTH_STATE_TTL = timedelta(minutes=10)
DEFAULT_LEADS = ("2d", "2h")


@dataclass(frozen=True)
class UserSettings:
    user_id: str
    email: str
    status: str = "active"
    channels: tuple[str, ...] = ("email",)
    lead_times: tuple[str, ...] = DEFAULT_LEADS
    digest: str = "off"
    ntfy_topic: str = ""
    has_feed: bool = False
    has_apple_token: bool = False
    last_run_at: str | None = None
    last_error: str | None = None
    ms_connected: bool = False
    todoist_connected: bool = False
    ticktick_connected: bool = False
    todo_due: str = "due"
    todo_repeat: str = "none"

    @property
    def todo_due_offset(self) -> timedelta:
        return timedelta(0) if self.todo_due == "due" else parse_leads([self.todo_due])[0]

    def to_config(self, ntfy_server: str) -> Config:
        return config_from_dict(
            {
                "channels": list(self.channels),
                "lead_times": list(self.lead_times),
                "ntfy_server": ntfy_server,
            }
        )

    def public(self) -> dict[str, Any]:
        """What the signed-in user may see about themselves (never the feed link)."""
        return {
            "email": self.email,
            "status": self.status,
            "channels": list(self.channels),
            "lead_times": list(self.lead_times),
            "digest": self.digest,
            "ntfy_topic": self.ntfy_topic,
            "feed_connected": self.has_feed,
            "apple_token_set": self.has_apple_token,
            "last_run_at": self.last_run_at,
            "last_error": self.last_error,
            "microsoft_connected": self.ms_connected,
            "todoist_connected": self.todoist_connected,
            "ticktick_connected": self.ticktick_connected,
            "todo_due": self.todo_due,
            "todo_repeat": self.todo_repeat,
        }


class UserStore:
    def __init__(self, table: Any, feeds: FeedVault) -> None:
        self._table = table
        self._feeds = feeds

    def get(self, user_id: str) -> UserSettings | None:
        item = self._item(user_id)
        return _settings(item) if item else None

    def ensure(self, user_id: str, email: str, now: datetime) -> UserSettings:
        """Create the user on first sign-in; otherwise return what's stored."""
        item = {
            "user_id": user_id,
            "email": email,
            "status": "active",
            "channels": ["email"],
            "lead_times": list(DEFAULT_LEADS),
            "digest": "off",
            "ntfy_topic": "canvas-" + secrets.token_urlsafe(18),
            "created_at": now.isoformat(),
        }
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(user_id)",
            )
        except ClientError as exc:
            if _code(exc) != "ConditionalCheckFailedException":
                raise
            return self._require(user_id)
        return _settings(item)

    def update_preferences(
        self,
        user_id: str,
        *,
        channels: Sequence[str],
        lead_times: Sequence[str],
        digest: str,
        paused: bool,
        now: datetime,
        todo_due: str | None = None,
        todo_repeat: str | None = None,
    ) -> UserSettings:
        """Validate and save. Raises ConfigError with a message fit to show the user.
        `todo_due` / `todo_repeat` are kept as they are when not given."""
        chosen = [c for c in WEB_CHANNELS if c in channels]
        unknown = set(channels) - set(WEB_CHANNELS)
        if unknown:
            raise ConfigError(f"Unknown reminder channel: {', '.join(sorted(unknown))}")
        if not chosen:
            raise ConfigError("Pick at least one way to be reminded")
        if digest not in DIGESTS:
            raise ConfigError("Summary must be off, daily or weekly")
        leads = [format_duration(x) for x in parse_leads([str(v) for v in lead_times])]
        current = self._require(user_id)
        if "mstodo" in chosen and not current.ms_connected:
            raise ConfigError("Connect your Microsoft account first, then choose Microsoft To Do")
        if "todoist" in chosen and not current.todoist_connected:
            raise ConfigError("Connect your Todoist account first, then choose Todoist")
        if "ticktick" in chosen and not current.ticktick_connected:
            raise ConfigError("Connect your TickTick account first, then choose TickTick")
        if todo_due is not None and todo_due not in TODO_DUE_OPTIONS:
            raise ConfigError("To Do due date must be the Canvas due date or 1-3 days early")
        if todo_repeat is not None and todo_repeat not in TODO_REPEATS:
            raise ConfigError("To Do repeat must be none, daily or weekly")
        self._table.update_item(
            Key={"user_id": user_id},
            UpdateExpression=(
                "SET channels = :c, lead_times = :l, digest = :d, #s = :s, updated_at = :now, "
                "todo_due = :td, todo_repeat = :tr"
            ),
            ConditionExpression="attribute_exists(user_id)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":c": chosen,
                ":l": leads,
                ":d": digest,
                ":s": "paused" if paused else "active",
                ":now": now.isoformat(),
                ":td": todo_due if todo_due is not None else current.todo_due,
                ":tr": todo_repeat if todo_repeat is not None else current.todo_repeat,
            },
        )
        return self._require(user_id)

    # --- connected apps: OAuth state, PKCE verifier, connected flag -----------------------

    def start_oauth(
        self, provider: str, user_id: str, state_secret: str, verifier: str, now: datetime
    ) -> None:
        """Remember this sign-in attempt for 10 minutes; only the state's hash is stored."""
        prefix, _ = OAUTH_PROVIDERS[provider]
        self._table.update_item(
            Key={"user_id": user_id},
            UpdateExpression="SET #s = :s, #v = :v, #e = :e",
            ConditionExpression="attribute_exists(user_id)",
            ExpressionAttributeNames={
                "#s": f"{prefix}_state",
                "#v": f"{prefix}_verifier",
                "#e": f"{prefix}_state_expires",
            },
            ExpressionAttributeValues={
                ":s": _hash(state_secret),
                ":v": verifier,
                ":e": int((now + OAUTH_STATE_TTL).timestamp()),
            },
        )

    def take_oauth_state(
        self, provider: str, user_id: str, state_secret: str, now: datetime
    ) -> str | None:
        """The stored verifier if `state_secret` matches an unexpired attempt; single use."""
        prefix, _ = OAUTH_PROVIDERS[provider]
        item = self._item(user_id) or {}
        stored = str(item.get(f"{prefix}_state", ""))
        valid = (
            bool(stored)
            and hmac.compare_digest(stored, _hash(state_secret))
            and int(item.get(f"{prefix}_state_expires", 0)) > now.timestamp()
        )
        if item:
            self._table.update_item(
                Key={"user_id": user_id},
                UpdateExpression="REMOVE #s, #v, #e",
                ExpressionAttributeNames={
                    "#s": f"{prefix}_state",
                    "#v": f"{prefix}_verifier",
                    "#e": f"{prefix}_state_expires",
                },
            )
        return str(item.get(f"{prefix}_verifier", "")) if valid else None

    def set_connected(
        self, provider: str, user_id: str, connected: bool, now: datetime
    ) -> UserSettings:
        """Mark the app connected (and turn its channel on), or disconnected."""
        prefix, channel = OAUTH_PROVIDERS[provider]
        current = self._require(user_id)
        channels = [c for c in current.channels if c != channel]
        if connected:
            channels.append(channel)
        elif not channels:
            channels = ["email"]
        self._table.update_item(
            Key={"user_id": user_id},
            UpdateExpression="SET #flag = :m, channels = :c, updated_at = :now",
            ExpressionAttributeNames={"#flag": f"{prefix}_connected"},
            ExpressionAttributeValues={
                ":m": connected,
                ":c": [c for c in WEB_CHANNELS if c in channels],
                ":now": now.isoformat(),
            },
        )
        return self._require(user_id)

    # Microsoft-named shortcuts, used by the Microsoft routes and tests.
    def start_microsoft(
        self, user_id: str, state_secret: str, verifier: str, now: datetime
    ) -> None:
        self.start_oauth("microsoft", user_id, state_secret, verifier, now)

    def take_microsoft_state(self, user_id: str, state_secret: str, now: datetime) -> str | None:
        return self.take_oauth_state("microsoft", user_id, state_secret, now)

    def set_microsoft(self, user_id: str, connected: bool, now: datetime) -> UserSettings:
        return self.set_connected("microsoft", user_id, connected, now)

    # --- the Canvas feed link (its own encrypted parameter) --------------------------------

    def set_feed(self, user_id: str, url: str, now: datetime) -> None:
        if self.get(user_id) is None:
            raise LookupError(f"Unknown user {user_id}")
        self._feeds.put(user_id, url)
        self._table.update_item(
            Key={"user_id": user_id},
            UpdateExpression="SET feed_set = :t, updated_at = :now REMOVE last_error",
            ConditionExpression="attribute_exists(user_id)",
            ExpressionAttributeValues={":t": True, ":now": now.isoformat()},
        )

    def feed_url(self, user_id: str) -> str:
        return self._feeds.get(user_id)

    # --- Apple Reminders token (hashed) ---------------------------------------------------

    def new_apple_token(self, user_id: str) -> str:
        """A fresh token, returned once. Replaces (and so revokes) any previous token, and
        turns Apple Reminders on: setting up the Shortcut is choosing it."""
        current = self._require(user_id)
        channels = [c for c in WEB_CHANNELS if c in current.channels or c == "apple"]
        secret = secrets.token_urlsafe(32)
        self._table.update_item(
            Key={"user_id": user_id},
            UpdateExpression="SET apple_token_hash = :h, channels = :c",
            ConditionExpression="attribute_exists(user_id)",
            ExpressionAttributeValues={":h": _hash(secret), ":c": channels},
        )
        return f"{user_id}.{secret}"

    def user_for_apple_token(self, token: str) -> str | None:
        user_id, _, secret = token.rpartition(".")  # secrets never contain "."
        if not user_id or not secret:
            return None
        item = self._item(user_id)
        stored = (item or {}).get("apple_token_hash", "")
        return user_id if stored and hmac.compare_digest(stored, _hash(secret)) else None

    # --- bookkeeping for the scheduled workers --------------------------------------------

    def active_user_ids(self) -> Iterator[str]:
        """Users who are not paused and have connected a feed."""
        kwargs: dict[str, Any] = {
            "ProjectionExpression": "user_id",
            "FilterExpression": "#s = :active AND attribute_exists(feed_set)",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": {":active": "active"},
        }
        while True:
            page = self._table.scan(**kwargs)
            yield from (item["user_id"] for item in page["Items"])
            if "LastEvaluatedKey" not in page:
                return
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def record_run(
        self, user_id: str, now: datetime, error: str | None, university: str = ""
    ) -> None:
        expression = "SET last_run_at = :now"
        values: dict[str, Any] = {":now": now.isoformat()}
        if university:  # for the operator's university report (`make uni-report`)
            expression += ", university = :u"
            values[":u"] = university
        expression += ", last_error = :e" if error else " REMOVE last_error"
        if error:
            values[":e"] = error[:500]
        self._update_if_exists(user_id, expression, values)

    def claim_once(self, user_id: str, field: str, value: str) -> bool:
        """Set `field` to `value` unless it already is: a once-per-period guard (digests,
        test messages). False if this period was already claimed."""
        try:
            self._table.update_item(
                Key={"user_id": user_id},
                UpdateExpression="SET #f = :v",
                ConditionExpression=(
                    "attribute_exists(user_id) AND (attribute_not_exists(#f) OR #f <> :v)"
                ),
                ExpressionAttributeNames={"#f": field},
                ExpressionAttributeValues={":v": value},
            )
        except ClientError as exc:
            if _code(exc) == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def delete(self, user_id: str, assignments_table: Any) -> int:
        """Delete the user and every assignment stored for them. Returns items deleted."""
        deleted = 0
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "#u = :u",
            "ExpressionAttributeNames": {"#u": "user"},
            "ExpressionAttributeValues": {":u": user_id},
            "ProjectionExpression": "#u, uid",
        }
        with assignments_table.batch_writer() as batch:
            while True:
                page = assignments_table.query(**kwargs)
                for item in page["Items"]:
                    batch.delete_item(Key={"user": item["user"], "uid": item["uid"]})
                    deleted += 1
                if "LastEvaluatedKey" not in page:
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        self._feeds.delete(user_id)
        self._table.delete_item(Key={"user_id": user_id})
        return deleted + 1

    # --- helpers --------------------------------------------------------------------------

    def _require(self, user_id: str) -> UserSettings:
        settings = self.get(user_id)
        if settings is None:
            raise LookupError(f"User {user_id} disappeared mid-request")
        return settings

    def _item(self, user_id: str) -> dict[str, Any] | None:
        item: dict[str, Any] | None = self._table.get_item(
            Key={"user_id": user_id}, ConsistentRead=True
        ).get("Item")
        return item

    def _update_if_exists(
        self, user_id: str, expression: str, values: dict[str, Any] | None
    ) -> None:
        kwargs: dict[str, Any] = {
            "Key": {"user_id": user_id},
            "UpdateExpression": expression,
            "ConditionExpression": "attribute_exists(user_id)",
        }
        if values:
            kwargs["ExpressionAttributeValues"] = values
        try:
            self._table.update_item(**kwargs)
        except ClientError as exc:
            if _code(exc) != "ConditionalCheckFailedException":
                raise


def _settings(item: dict[str, Any]) -> UserSettings:
    return UserSettings(
        user_id=item["user_id"],
        email=item.get("email", ""),
        status=item.get("status", "active"),
        channels=tuple(item.get("channels", ["email"])),
        lead_times=tuple(item.get("lead_times", DEFAULT_LEADS)),
        digest=item.get("digest", "off"),
        ntfy_topic=item.get("ntfy_topic", ""),
        has_feed=bool(item.get("feed_set")),
        has_apple_token="apple_token_hash" in item,
        last_run_at=item.get("last_run_at"),
        last_error=item.get("last_error"),
        ms_connected=bool(item.get("ms_connected")),
        todoist_connected=bool(item.get("todoist_connected")),
        ticktick_connected=bool(item.get("ticktick_connected")),
        todo_due=item.get("todo_due", "due"),
        todo_repeat=item.get("todo_repeat", "none"),
    )


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


__all__ = ["DIGESTS", "WEB_CHANNELS", "ConfigError", "UserSettings", "UserStore"]
