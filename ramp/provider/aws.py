"""AWS credentials and Signature Version 4, by hand.

Bedrock is the only provider whose requests must be signed, and the SDK that does it
weighs more than ramp. SigV4 is a few dozen lines: a canonical request over the method,
path, query, signed headers and the body's SHA-256; a string to sign over its digest;
a signing key derived from the secret through four HMACs; the signature in the
`Authorization` header. Proven against the worked example in AWS's own documentation.

Credentials come from where the AWS tools look, in the order the SDK uses, minus the
parts that need a network: `AWS_BEARER_TOKEN_BEDROCK` (a Bedrock API key, no signing
at all), then the access-key environment variables, then a profile in
`~/.aws/credentials` and `~/.aws/config`. Instance roles, SSO and STS are not read;
export keys or run the SDK's own credential helper to a profile first.
"""

from __future__ import annotations

import configparser
import datetime as dt
import hashlib
import hmac
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

from ramp.error.types import LLMError, LLMErrorKind

DEFAULT_REGION = "us-east-1"
BEARER_ENV = "AWS_BEARER_TOKEN_BEDROCK"


@dataclass(slots=True)
class Credentials:
    access_key: str
    secret_key: str
    session_token: str | None = None


def region_from_environment(default: str = DEFAULT_REGION) -> str:
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or default


def bearer_from_environment() -> str | None:
    """A Bedrock API key, which authenticates as a plain bearer with no signing."""
    return os.environ.get(BEARER_ENV) or None


def credentials_from_chain(profile: str | None = None, *, home: Path | None = None) -> Credentials:
    """Static keys from the environment, else from a profile in the shared files.

    `profile` is the config name; without one, `AWS_PROFILE` and then `default`.
    """
    env_key = os.environ.get("AWS_ACCESS_KEY_ID")
    env_secret = os.environ.get("AWS_SECRET_ACCESS_KEY")
    if env_key and env_secret and not profile:
        return Credentials(env_key, env_secret, os.environ.get("AWS_SESSION_TOKEN") or None)

    name = profile or os.environ.get("AWS_PROFILE") or "default"
    base = (home or Path.home()) / ".aws"
    for path in (base / "credentials", base / "config"):
        section = _section(path, name, path.name == "config")
        if section and section.get("aws_access_key_id") and section.get("aws_secret_access_key"):
            return Credentials(
                section["aws_access_key_id"],
                section["aws_secret_access_key"],
                section.get("aws_session_token") or None,
            )
    raise LLMError(
        LLMErrorKind.AUTH,
        f"no AWS credentials for profile {name!r}: set {BEARER_ENV} (a Bedrock API key), "
        f"AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or a profile in {base}/credentials",
    )


def region_from_profile(profile: str | None = None, *, home: Path | None = None) -> str | None:
    name = profile or os.environ.get("AWS_PROFILE") or "default"
    section = _section((home or Path.home()) / ".aws" / "config", name, True)
    return section.get("region") if section else None


def _section(path: Path, name: str, is_config: bool) -> dict[str, str] | None:
    parser = configparser.RawConfigParser()
    try:
        parser.read(path)
    except (OSError, configparser.Error):
        return None
    # The config file prefixes every profile but `default` with the word.
    key = f"profile {name}" if is_config and name != "default" else name
    if parser.has_section(key):
        return dict(parser.items(key))
    return None


# --- SigV4 ----------------------------------------------------------------------------

_ALGORITHM = "AWS4-HMAC-SHA256"


def sign_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes,
    *,
    credentials: Credentials,
    region: str,
    service: str,
    now: dt.datetime | None = None,
) -> dict[str, str]:
    """The headers SigV4 adds: `x-amz-date`, the session token when there is one, and
    `Authorization`. `headers` are the request's own; `host` is derived from the URL
    and always signed. The body is covered by its digest inside the canonical request,
    not by an `x-amz-content-sha256` header -- that one is S3's."""
    parts = urlsplit(url)
    when = now or dt.datetime.now(dt.UTC)
    amz_date = when.strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    payload_hash = hashlib.sha256(body).hexdigest()

    signed = {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    signed["host"] = parts.netloc
    signed["x-amz-date"] = amz_date
    if credentials.session_token:
        signed["x-amz-security-token"] = credentials.session_token
    names = sorted(signed)
    canonical_headers = "".join(f"{name}:{signed[name]}\n" for name in names)
    signed_names = ";".join(names)

    canonical_request = "\n".join(
        (
            method.upper(),
            _canonical_path(parts.path),
            _canonical_query(parts.query),
            canonical_headers,
            signed_names,
            payload_hash,
        )
    )
    scope = f"{date}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        (
            _ALGORITHM,
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        )
    )
    key = _signing_key(credentials.secret_key, date, region, service)
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    out = {
        "x-amz-date": amz_date,
        "authorization": (
            f"{_ALGORITHM} Credential={credentials.access_key}/{scope}, "
            f"SignedHeaders={signed_names}, Signature={signature}"
        ),
    }
    if credentials.session_token:
        out["x-amz-security-token"] = credentials.session_token
    return out


def _signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    key = f"AWS4{secret}".encode()
    for piece in (date, region, service, "aws4_request"):
        key = hmac.new(key, piece.encode(), hashlib.sha256).digest()
    return key


def _canonical_path(path: str) -> str:
    """URI-encoded once more over the already-encoded path, as every service but S3
    wants -- which is why a Bedrock model id's `:` arrives as `%253A`."""
    if not path:
        return "/"
    return quote(path, safe="/~")


def _canonical_query(query: str) -> str:
    if not query:
        return ""
    pairs = []
    for item in query.split("&"):
        name, _, value = item.partition("=")
        pairs.append((quote(name, safe="~"), quote(value, safe="~")))
    return "&".join(f"{n}={v}" for n, v in sorted(pairs))
