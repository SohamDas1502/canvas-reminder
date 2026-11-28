"""Apple Reminders feed: a small read-only JSON endpoint that an iPhone Shortcut polls.

Apple has no server-side API for Reminders, so the pipeline cannot push to it. Instead
a Shortcut automation fetches this feed a few times a day and creates or updates one
reminder per assignment (matched by the `canvas-id` line in the reminder's notes).

Reminders get one alert each, so `alert` is the *next* upcoming lead time: with
[2d, 2h] it is 2 days before until that passes, then 2 hours before.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3

from .config import Config, load_config
from .models import Status, StoredAssignment
from .redact import setup_logging
from .schedule import LOCAL_TZ, format_local, next_lead
from .secrets import SecretStore
from .state import StateRepository

logger = logging.getLogger(__name__)
CHANNEL = "apple"
_cached: tuple[Config, StateRepository, SecretStore] | None = None


def canvas_tag(uid: str) -> str:
    """The line the Shortcut searches reminder notes for."""
    return f"canvas-id: {uid}"


def build_feed(
    records: Iterable[StoredAssignment], config: Config, now: datetime
) -> dict[str, Any]:
    items = []
    for record in sorted(records, key=lambda r: (r.due, r.uid)):
        if record.due <= now or config.is_ignored(record.course):
            continue
        alert = record.due - next_lead(record.due, config.leads_for(record.course), now)
        notes = "\n".join(part for part in (record.url, canvas_tag(record.uid)) if part)
        items.append(
            {
                "id": record.uid,
                "tag": canvas_tag(record.uid),
                "title": record.label,
                "due": record.due.astimezone(LOCAL_TZ).isoformat(),
                "due_text": format_local(record.due),
                "alert": alert.astimezone(LOCAL_TZ).isoformat(),
                "alert_text": format_local(alert),
                "notes": notes,
                # Text, not a boolean, so the Shortcut can compare it in an "If" action.
                # Mirrors on_removed: only "delete" removes the reminder from your phone.
                "action": "delete" if _deleted(record, config) else "add-or-update",
            }
        )
    return {"generated": now.astimezone(LOCAL_TZ).isoformat(), "items": items}


def delivery_fingerprint(item: dict[str, Any], record: StoredAssignment) -> str:
    """What the phone must hold for this assignment: its content and its date. The "d"
    marks this format; older fingerprints (plain hex) held the moving alert time."""
    raw = f"{record.content_hash}|{item['alert']}"
    return "d" + hashlib.sha256(raw.encode()).hexdigest()[:15]


def pending_items(
    records: Iterable[StoredAssignment],
    config: Config,
    now: datetime,
    due_offset: timedelta = timedelta(0),
) -> list[dict[str, Any]]:
    """Reminders the phone doesn't have yet, for the one-tap Shortcut, which only adds
    reminders and then confirms each one (see `/api/apple/ack`). A changed assignment is
    sent again as "Updated: …"; nothing is ever sent twice once confirmed.

    A Shortcut can give a reminder only one date, which Reminders shows as when it's due,
    so that date is the Canvas due date (or `due_offset` before it, the student's "Task
    due date" setting, if that's still ahead)."""
    by_uid = {r.uid: r for r in records}
    pending = []
    for item in build_feed(by_uid.values(), config, now)["items"]:
        if item["action"] == "delete":
            continue
        record = by_uid[item["id"]]
        date = record.due - due_offset if record.due - due_offset > now else record.due
        item = {
            **item,
            "alert": date.astimezone(LOCAL_TZ).isoformat(),
            "alert_text": format_local(date),
        }
        fingerprint = delivery_fingerprint(item, record)
        delivered = record.refs.get(CHANNEL, {}).get("hash")
        if delivered == fingerprint:
            continue
        # Reminders sent under the old format had the wrong date: resend them as new.
        prefix = "Updated: " if delivered and delivered.startswith("d") else ""
        pending.append(
            {
                **item,
                "title": f"{prefix}{item['title']} (due {item['due_text']})",
                "version": fingerprint,
            }
        )
    return pending


def _deleted(record: StoredAssignment, config: Config) -> bool:
    return record.status is Status.REMOVED and config.on_removed == "delete"


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda Function URL handler. Requires `Authorization: Bearer <token>`."""
    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    config, repo, secrets = _deps()
    if CHANNEL not in config.channels:
        return _response(404, {"error": "Apple Reminders is not enabled in config.yaml"})

    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    supplied = headers.get("authorization", "").removeprefix("Bearer ").strip()
    expected = str(secrets.get_json(CHANNEL)["token"])
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        logger.warning("Rejected Apple feed request with a missing or wrong token")
        return _response(401, {"error": "unauthorised"})

    feed = build_feed(repo.load_all().values(), config, datetime.now(UTC))
    logger.info("Served Apple feed with %d items", len(feed["items"]))
    return _response(200, feed)


def _deps() -> tuple[Config, StateRepository, SecretStore]:
    global _cached
    if _cached is None:
        dynamodb = boto3.resource(
            "dynamodb", endpoint_url=os.environ.get("DYNAMODB_ENDPOINT_URL") or None
        )
        _cached = (
            load_config(),
            StateRepository(dynamodb.Table(os.environ["TABLE_NAME"])),
            SecretStore(prefix=os.environ.get("SECRET_PREFIX", "canvas-reminder")),
        )
    return _cached


def _response(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body),
    }
