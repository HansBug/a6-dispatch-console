"""Read the credential shared by the local observer and its server-side clients."""

import os
import re
from pathlib import Path


def observer_authorization():
    with Path(os.environ["WORKSPACE_OBSERVER_TOKEN_FILE"]).open("rb") as source:
        raw = source.read(128)
    token = raw.rstrip(b"\r\n")
    if len(raw) == 128 or not re.fullmatch(rb"[A-Za-z0-9_-]{43}", token):
        raise ValueError("Invalid workspace observer credential file.")
    return "Bearer " + token.decode("ascii")
