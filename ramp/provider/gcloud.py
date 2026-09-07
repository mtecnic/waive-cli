"""Google Application Default Credentials, refreshed for the life of the process.

`gcloud auth application-default login` leaves a JSON file with a client id, a client
secret and a refresh token -- the user's own OAuth grant, made through Google's own
client. Vertex AI accepts the access token it yields as a bearer. Tokens last an hour
and an agent session does not, so the token is renewed a few minutes before it
expires, on the request that would otherwise fail.

Only the `authorized_user` file type is handled. A service-account file needs an RSA
signed JWT assertion; that is a dependency and a decision for later, and the error
says so rather than failing on the wire.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.wire.base import Auth

TOKEN_URL = "https://oauth2.googleapis.com/token"
ENV_PATH = "GOOGLE_APPLICATION_CREDENTIALS"
DEFAULT_PATH = Path("~/.config/gcloud/application_default_credentials.json")
#: Renew this far ahead of expiry, so a request never starts on a token about to die.
SKEW_SECONDS = 300.0


def credentials_path() -> Path:
    override = os.environ.get(ENV_PATH)
    return Path(override).expanduser() if override else DEFAULT_PATH.expanduser()


class ADCRefresher:
    """One per endpoint. `refresh` is the `Auth.refresher` hook."""

    def __init__(self, path: Path | None = None, *, token_url: str = TOKEN_URL) -> None:
        self._path = path
        self._token_url = token_url
        self._expires_at = 0.0

    async def refresh(self, auth: Auth) -> None:
        if auth.bearer and time.monotonic() < self._expires_at - SKEW_SECONDS:
            return
        path = self._path or credentials_path()
        creds = _load(path)
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
            try:
                response = await client.post(
                    self._token_url,
                    data={
                        "grant_type": "refresh_token",
                        "client_id": creds["client_id"],
                        "client_secret": creds["client_secret"],
                        "refresh_token": creds["refresh_token"],
                    },
                )
            except httpx.HTTPError as exc:
                raise LLMError(
                    LLMErrorKind.NETWORK, f"could not reach Google's token endpoint: {exc}"
                ) from exc
        if response.status_code != 200:
            raise LLMError(
                LLMErrorKind.AUTH,
                f"Google refused to refresh the ADC token (HTTP {response.status_code}); "
                f"run `gcloud auth application-default login` again",
            )
        payload: Any = response.json()
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token:
            raise LLMError(LLMErrorKind.AUTH, "Google's token response carried no access_token")
        lifetime = payload.get("expires_in")
        auth.bearer = token
        self._expires_at = time.monotonic() + (
            float(lifetime) if isinstance(lifetime, (int, float)) else 3600.0
        )


def _load(path: Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        raise LLMError(
            LLMErrorKind.AUTH,
            f"no Google credentials at {path}; run `gcloud auth application-default login`"
            f" or set {ENV_PATH}",
        ) from None
    except (OSError, ValueError) as exc:
        raise LLMError(
            LLMErrorKind.AUTH, f"unreadable Google credentials at {path}: {exc}"
        ) from exc
    kind = raw.get("type") if isinstance(raw, dict) else None
    if kind != "authorized_user":
        raise LLMError(
            LLMErrorKind.AUTH,
            f"{path} is a {kind or 'unknown'!s} credential; only authorized_user "
            f"(from `gcloud auth application-default login`) is supported",
        )
    missing = [k for k in ("client_id", "client_secret", "refresh_token") if not raw.get(k)]
    if missing:
        raise LLMError(LLMErrorKind.AUTH, f"{path} lacks {', '.join(missing)}")
    return {k: str(raw[k]) for k in ("client_id", "client_secret", "refresh_token")}
