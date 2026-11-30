"""Instance settings shared by native dispatch, the marketplace workers and their observers."""

import ipaddress
import os
import re
from urllib.parse import urlsplit


def origin(value, *, loopback_only=False):
    """Validate an origin before attaching credentials or constructing public source links."""
    parts = urlsplit(value)
    host = parts.hostname
    if not host or any(c.isspace() for c in value) or "\\" in value:
        raise ValueError("expected a valid HTTP(S) origin")
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if (
        parts.username is not None or parts.password is not None or parts.query or parts.fragment
        or parts.path not in ("", "/") or parts.scheme not in ("http", "https")
        or parts.scheme == "http" and not loopback or loopback_only and not loopback
    ):
        raise ValueError("expected HTTPS or a loopback HTTP origin without credentials, paths, queries or fragments")
    # Accessing port validates both its syntax and its range.
    if parts.port == 0:
        raise ValueError("invalid origin port")
    return f"{parts.scheme}://{parts.netloc}"


def native_origin():
    return origin(os.environ.get("SUB2API_ADMIN_URL", "http://127.0.0.1:8080"))


_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,78}", re.ASCII)
_RETIRED_ACCOUNT_ALIAS = re.compile(r"a6-s[0-9]+-", re.IGNORECASE | re.ASCII)


def is_public_model_id(value):
    """Check the routing alphabet while preserving the provider's exact spelling."""
    return isinstance(value, str) and bool(_MODEL_ID.fullmatch(value)) and not _RETIRED_ACCOUNT_ALIAS.match(value)


def _id(name):
    value = os.environ.get(name, "1")
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


ACTIVE_MODEL = os.environ.get("A6_ACTIVE_MODEL", "example-model")
if not is_public_model_id(ACTIVE_MODEL):
    raise ValueError("invalid A6_ACTIVE_MODEL")
GROUP_ID = _id("A6_GROUP_ID")
CHANNEL_ID = _id("A6_CHANNEL_ID")
API_ORIGIN = origin(os.environ.get("A6_API_ORIGIN", "https://api.a6api.vip"))
MARKET_ORIGIN = origin(os.environ.get("A6_MARKET_ORIGIN", os.environ.get("A6_API_ORIGIN", "https://a6api.vip")))

_inference_url = os.environ.get("A6_INFERENCE_BASE_URL", API_ORIGIN + "/v1").rstrip("/")
if not _inference_url.endswith("/v1"):
    raise ValueError("A6_INFERENCE_BASE_URL must be an origin followed by /v1")
INFERENCE_BASE_URL = origin(_inference_url[:-3]) + "/v1"
