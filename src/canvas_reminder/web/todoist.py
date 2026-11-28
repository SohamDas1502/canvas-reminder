"""Connecting a user's Todoist account (OAuth 2.0 authorization code flow).

Same shape as Microsoft (microsoft.py): a one-time state proves which signed-in user
started the flow, the token is stored encrypted in Parameter Store per user, and the
app's own client id and secret live in a SecureString parameter you create once after
registering the app in the Todoist App Management console.

New Todoist apps get hourly access tokens plus rotating refresh tokens; apps created
before that get a long-lived access token only. Both are handled.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import requests
from botocore.exceptions import ClientError

from ..http_client import request
from ..notifiers.todoist import AUTHORIZE_URL, SCOPE, TOKEN_URL
from ..redact import register_secret

CALLBACK_PATH = "/api/oauth/todoist/callback"


@dataclass(frozen=True)
class TodoistApp:
    client_id: str
    client_secret: str


def load_app(ssm: Any, name: str) -> TodoistApp | None:
    """The registered app's credentials, or None if Todoist isn't set up yet."""
    try:
        value = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        raise
    data = json.loads(value)
    register_secret(data["client_secret"])
    return TodoistApp(client_id=data["client_id"], client_secret=data["client_secret"])


def authorize_url(app: TodoistApp, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": app.client_id,
        "scope": SCOPE,
        "state": state,
        "redirect_uri": redirect_uri,
        "response_type": "code",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(
    session: requests.Session, app: TodoistApp, code: str, redirect_uri: str
) -> dict[str, str]:
    """Trade the one-time code for tokens: {"refresh_token": ...} for new apps, or
    {"access_token": ...} for legacy apps without refresh tokens."""
    body: dict[str, Any] = request(
        session,
        "POST",
        TOKEN_URL,
        data={
            "client_id": app.client_id,
            "client_secret": app.client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
    ).json()
    if body.get("refresh_token"):
        register_secret(str(body["refresh_token"]))
        return {"refresh_token": str(body["refresh_token"])}
    register_secret(str(body["access_token"]))
    return {"access_token": str(body["access_token"])}


def denial_reason(error: str) -> str:
    return "cancelled" if error == "access_denied" else "failed"
