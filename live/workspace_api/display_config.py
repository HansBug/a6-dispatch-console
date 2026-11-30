"""Public browser settings. Secrets and service-to-service URLs are never included."""

import os
from functools import lru_cache
from urllib.parse import urlsplit

from dispatch_config import ACTIVE_MODEL, API_ORIGIN, GROUP_ID, MARKET_ORIGIN, origin


def configured_origin(value):
    if not value:
        return None
    address = origin(value)
    return None if urlsplit(address).hostname.endswith('.invalid') else address


@lru_cache(maxsize=1)
def display_config():
    return {
        'active_model': ACTIVE_MODEL,
        'group_id': GROUP_ID,
        'api_origin': configured_origin(API_ORIGIN),
        'market_origin': configured_origin(MARKET_ORIGIN),
        'native_origin': configured_origin(os.getenv('SUB2API_CONSOLE_URL')),
    }
