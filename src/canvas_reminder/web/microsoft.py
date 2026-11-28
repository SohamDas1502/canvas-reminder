"""Connecting a user's Microsoft account so their assignments become To Do tasks.

OAuth 2.0 authorization code flow with PKCE, as a confidential client:

1. The signed-in user asks to connect; we store a one-time state (hashed) and a PKCE
   verifier, and send them to Microsoft's sign-in page.
2. Microsoft redirects back to /api/oauth/microsoft/callback with a code and the state.
3. We check the state, exchange the code for a refresh token, and store that token
   encrypted in Parameter Store (one parameter per user), never in the database.

The app's own client id and secret live in a SecureString parameter you create once
after registering the app in Microsoft Entra (see web/README section in the main README).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import requests
from botocore.exceptions import ClientError

from ..http_client import request
from ..notifiers.mstodo import COMMON_AUTHORIZE_URL, COMMON_TOKEN_URL
from ..redact import register_secret

SCOPES = "offline_access Tasks.ReadWrite"
CALLBACK_PATH = "/api/oauth/microsoft/callback"


@dataclass(frozen=True)
class MicrosoftApp:
    client_id: str
    client_secret: str


def load_app(ssm: Any, name: str) -> MicrosoftApp | None:
    """The registered app's credentials, or None if Microsoft To Do isn't set up yet."""
    try:
        value = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        raise
    data = json.loads(value)
    register_secret(data["client_secret"])
    return MicrosoftApp(client_id=data["client_id"], client_secret=data["client_secret"])


def pkce_pair() -> tuple[str, str]:
    """(verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def authorize_url(app: MicrosoftApp, redirect_uri: str, state: str, challenge: str) -> str:
    params = {
        "client_id": app.client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{COMMON_AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(
    session: requests.Session, app: MicrosoftApp, code: str, verifier: str, redirect_uri: str
) -> str:
    """Trade the one-time code for a refresh token. Raises HttpError on failure."""
    body: dict[str, Any] = request(
        session,
        "POST",
        COMMON_TOKEN_URL,
        data={
            "client_id": app.client_id,
            "client_secret": app.client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "scope": SCOPES,
        },
    ).json()
    refresh = str(body["refresh_token"])
    register_secret(refresh)
    return refresh


def denial_reason(error: str, description: str) -> str:
    """Map Microsoft's error to what we tell the user."""
    text = f"{error} {description}".lower()
    if "admin" in text or "aadsts65001" in text or "aadsts90094" in text:
        return "blocked"  # e.g. a university that doesn't let students approve apps
    return "cancelled"
