"""TickTick (Open API v1): one task per assignment in a "Canvas" list, with reminders.

Each task's content carries a `canvas-id: <uid>` line. Before creating a task we look for
one with that line in the Canvas list, so a crash after TickTick accepted a task can't
create a second.

TickTick allows several reminders per task, so every lead time the user chose becomes a
reminder (unlike Microsoft To Do, which allows one). Options match the other task apps:
due on the Canvas date or a few days early, and optionally repeating daily or weekly
until then (an RRULE with a COUNT, so it stops by itself).

A task's ref is "<projectId>:<taskId>", because TickTick's update and delete need both.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import requests

from ..http_client import HttpError, request
from ..models import StoredAssignment
from ..schedule import LOCAL_TZ, format_local
from .base import ReminderNotifier

API = "https://api.ticktick.com/open/v1"
AUTHORIZE_URL = "https://ticktick.com/oauth/authorize"
TOKEN_URL = "https://ticktick.com/oauth/token"  # noqa: S105 - endpoint, not a secret
SCOPE = "tasks:write tasks:read"
REPEATS = ("none", "daily", "weekly")
GONE = (404,)


class TokenSource(Protocol):
    def headers(self) -> dict[str, str]: ...


def canvas_tag(uid: str) -> str:
    return f"canvas-id: {uid}"


def ticktick_time(moment: datetime) -> str:
    """TickTick's "yyyy-MM-dd'T'HH:mm:ssZ", e.g. 2026-10-24T12:59:00+0000."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")


def trigger(lead: timedelta) -> str:
    """A reminder `lead` before the due time, e.g. TRIGGER:-P2DT0H0M0S."""
    seconds = int(lead.total_seconds())
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    return f"TRIGGER:-P{days}DT{hours}H{rest // 60}M0S"


class TickTickNotifier(ReminderNotifier):
    name = "ticktick"

    def __init__(
        self,
        session: requests.Session,
        project_name: str,
        token: TokenSource,
        *,
        due_offset: timedelta = timedelta(0),
        repeat: str = "none",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if repeat not in REPEATS:
            raise ValueError(f"repeat must be one of {REPEATS}")
        self._session = session
        self._project_name = project_name
        self._token = token
        self._project_id: str | None = None
        self._due_offset = due_offset
        self._repeat = repeat
        self._clock = clock

    def options_key(self) -> str:
        return f"due-{int(self._due_offset.total_seconds())}|repeat-{self._repeat}"

    def upsert(
        self, assignment: StoredAssignment, leads: Sequence[timedelta], ref: str | None
    ) -> str:
        project_id = self._project()
        task_id = ref.split(":", 1)[1] if ref and ":" in ref else self._find_task(assignment.uid)
        body = self._task_body(assignment, leads, project_id)
        if task_id:
            try:
                self._call("POST", f"{API}/task/{task_id}", json={**body, "id": task_id})
                return f"{project_id}:{task_id}"
            except HttpError as exc:
                if exc.status not in GONE:
                    raise  # 404: the user deleted it; create a fresh one below
        created = self._call("POST", f"{API}/task", json=body).json()
        return f"{project_id}:{created['id']}"

    def delete(self, ref: str) -> None:
        project_id, _, task_id = ref.partition(":")
        try:
            self._call("DELETE", f"{API}/project/{project_id}/task/{task_id}")
        except HttpError as exc:
            if exc.status not in GONE:
                raise

    # --- helpers -----------------------------------------------------------------------

    def _task_body(
        self, a: StoredAssignment, leads: Sequence[timedelta], project_id: str
    ) -> dict[str, Any]:
        due = a.due - self._due_offset
        content = "\n\n".join(part for part in (a.description, a.url, canvas_tag(a.uid)) if part)
        body: dict[str, Any] = {
            "projectId": project_id,
            "title": a.label,
            "content": content,
            "isAllDay": False,
            "dueDate": ticktick_time(due),
            "timeZone": "Australia/Melbourne",
            # Reminders count back from the task's due time; shift them so they still
            # fire the chosen time before the real Canvas deadline.
            "reminders": [trigger(max(lead - self._due_offset, timedelta(0))) for lead in leads],
            "repeatFlag": "",
        }
        rule = self._repeat_rule(due)
        if rule:
            first = datetime.combine(
                self._clock().astimezone(LOCAL_TZ).date(), due.astimezone(LOCAL_TZ).timetz()
            )
            body["startDate"] = body["dueDate"] = ticktick_time(first)
            body["title"] = f"{a.label} (due {format_local(a.due)})"
            body["repeatFlag"] = rule
            body["reminders"] = ["TRIGGER:PT0S"]  # once per occurrence
        return body

    def _repeat_rule(self, due: datetime) -> str:
        if self._repeat == "none":
            return ""
        days = (due.astimezone(LOCAL_TZ).date() - self._clock().astimezone(LOCAL_TZ).date()).days
        if days < 1:
            return ""  # due today or already: nothing left to repeat
        if self._repeat == "daily":
            return f"RRULE:FREQ=DAILY;INTERVAL=1;COUNT={days + 1}"
        return f"RRULE:FREQ=WEEKLY;INTERVAL=1;COUNT={days // 7 + 1}"

    def _project(self) -> str:
        if self._project_id is None:
            projects = self._call("GET", f"{API}/project").json()
            match = next((p for p in projects if p.get("name") == self._project_name), None)
            if match is None:
                match = self._call(
                    "POST", f"{API}/project", json={"name": self._project_name}
                ).json()
            self._project_id = str(match["id"])
        return self._project_id

    def _find_task(self, uid: str) -> str | None:
        data = self._call("GET", f"{API}/project/{self._project()}/data").json()
        tag = canvas_tag(uid)
        for task in data.get("tasks", []):
            if tag in (task.get("content") or ""):
                return str(task["id"])
        return None

    def _call(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        return request(self._session, method, url, headers=self._token.headers(), **kwargs)
