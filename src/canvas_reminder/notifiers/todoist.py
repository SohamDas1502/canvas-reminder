"""Todoist (API v1): one task per assignment in a "Canvas" project.

Each task's description carries a `canvas-id: <uid>` line. Before creating a task we look
for one with that line, so a crash after Todoist accepted a task can't create a second.

Options match Microsoft To Do: the task can be due on the Canvas date or a few days
early, and can repeat daily or weekly until then. Repeating uses Todoist's own natural
language ("every day at 23:59 starting 20 Oct 2026 ending 24 Oct 2026"); if Todoist
can't parse it, the task falls back to a plain due date rather than failing.
Todoist's reminder alerts are a Pro feature, so only due dates are set here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import requests

from ..http_client import HttpError, request
from ..models import StoredAssignment
from ..schedule import LOCAL_TZ
from .base import ReminderNotifier

API = "https://api.todoist.com/api/v1"
AUTHORIZE_URL = "https://app.todoist.com/oauth/authorize"
TOKEN_URL = "https://api.todoist.com/oauth/access_token"  # noqa: S105 - endpoint, not a secret
SCOPE = "data:read_write"
REPEATS = ("none", "daily", "weekly")


class TokenSource(Protocol):
    def headers(self) -> dict[str, str]: ...


def canvas_tag(uid: str) -> str:
    return f"canvas-id: {uid}"


class TodoistNotifier(ReminderNotifier):
    name = "todoist"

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
        task_id = ref or self._find_task(assignment.uid)
        if task_id:
            try:
                self._save(f"{API}/tasks/{task_id}", assignment)
                return task_id
            except HttpError as exc:
                if exc.status != 404:
                    raise  # 404: the user deleted it; create a fresh one below
        created = self._save(f"{API}/tasks", assignment, project_id=self._project())
        return str(created["id"])

    def delete(self, ref: str) -> None:
        try:
            self._call("DELETE", f"{API}/tasks/{ref}")
        except HttpError as exc:
            if exc.status != 404:
                raise

    # --- helpers -----------------------------------------------------------------------

    def _save(self, url: str, a: StoredAssignment, **extra: Any) -> dict[str, Any]:
        body = {**self._task_body(a), **extra}
        try:
            return dict(self._call("POST", url, json=body).json())
        except HttpError as exc:
            if exc.status != 400 or "due_string" not in body:
                raise
        # Todoist couldn't parse the repeating date: keep the task, drop the repeat.
        plain = {**self._task_body(a, repeat=False), **extra}
        return dict(self._call("POST", url, json=plain).json())

    def _task_body(self, a: StoredAssignment, repeat: bool = True) -> dict[str, Any]:
        due = a.due - self._due_offset
        description = "\n\n".join(part for part in (a.url, canvas_tag(a.uid)) if part)
        body: dict[str, Any] = {"content": a.label, "description": description}
        phrase = self._repeat_phrase(due) if repeat else None
        if phrase:
            body["due_string"] = phrase
            body["due_lang"] = "en"
        else:
            body["due_datetime"] = due.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return body

    def _repeat_phrase(self, due: datetime) -> str | None:
        if self._repeat == "none":
            return None
        start = self._clock().astimezone(LOCAL_TZ).date()
        local_due = due.astimezone(LOCAL_TZ)
        if start >= local_due.date():
            return None  # due today or already: nothing left to repeat
        every = "every day" if self._repeat == "daily" else f"every {start:%A}"
        return (
            f"{every} at {local_due:%H:%M} starting {start.day} {start:%b %Y} "
            f"ending {local_due.day} {local_due:%b %Y}"
        )

    def _find_task(self, uid: str) -> str | None:
        tag = canvas_tag(uid)
        for task in self._paged(f"{API}/tasks", {"project_id": self._project(), "limit": 200}):
            if tag in (task.get("description") or ""):
                return str(task["id"])
        return None

    def _project(self) -> str:
        if self._project_id is None:
            for project in self._paged(f"{API}/projects", {"limit": 200}):
                if project.get("name") == self._project_name:
                    self._project_id = str(project["id"])
                    break
            else:
                created = self._call("POST", f"{API}/projects", json={"name": self._project_name})
                self._project_id = str(created.json()["id"])
        return self._project_id

    def _paged(self, url: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        cursor = None
        while True:
            page = self._call(
                "GET", url, params={**params, **({"cursor": cursor} if cursor else {})}
            ).json()
            yield from page.get("results", [])
            cursor = page.get("next_cursor")
            if not cursor:
                return

    def _call(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        return request(self._session, method, url, headers=self._token.headers(), **kwargs)
