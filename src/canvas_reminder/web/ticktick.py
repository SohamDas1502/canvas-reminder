"""Connecting a user's TickTick account (OAuth 2.0 authorization code flow).

Same shape as Todoist (todoist.py): a one-time state proves which signed-in user started
the flow, the access token is stored encrypted in Parameter Store per user, and the app's
own client id and secret live in a SecureString parameter you create once after
registering the app at developer.ticktick.com. TickTick issues a long-lived access token
and no refresh token. The token exchange authenticates with HTTP Basic, per TickTick's docs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import requests
from botocore.exceptions import ClientError

from ..http_client import request
from ..notifiers.ticktick import AUTHORIZE_URL, SCOPE, TOKEN_URL
from ..redact import register_secret

CALLBACK_PATH = "/api/oauth/ticktick/callback"


@dataclass(frozen=True)
class TickTickApp:
    client_id: str
    client_secret: str


def load_app(ssm: Any, name: str) -> TickTickApp | None:
    """The registered app's credentials, or None if TickTick isn't set up yet."""
    try:
        value = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        raise
    data = json.loads(value)
    register_secret(data["client_secret"])
    return TickTickApp(client_id=data["client_id"], client_secret=data["client_secret"])


def authorize_url(app: TickTickApp, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": app.client_id,
        "scope": SCOPE,
        "state": state,
        "redirect_uri": redirect_uri,
        "response_type": "code",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(
    session: requests.Session, app: TickTickApp, code: str, redirect_uri: str
) -> dict[str, str]:
    """Trade the one-time code for {"access_token": ...}."""
    body: dict[str, Any] = request(
        session,
        "POST",
        TOKEN_URL,
        auth=(app.client_id, app.client_secret),
        data={
            "code": code,
            "grant_type": "authorization_code",
            "scope": SCOPE,
            "redirect_uri": redirect_uri,
        },
    ).json()
    register_secret(str(body["access_token"]))
    return {"access_token": str(body["access_token"])}


def denial_reason(error: str) -> str:
    return "cancelled" if error == "access_denied" else "failed"
