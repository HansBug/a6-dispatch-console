"""Public browser settings. Secrets and service-to-service URLs are never included."""

import os
from functools import lru_cache
from urllib.parse import urlsplit

from dispatch.dispatch_config import API_ORIGIN, MARKET_ORIGIN, origin


def configured_origin(value):
    if not value:
        return None
    address = origin(value)
    return None if urlsplit(address).hostname.endswith('.invalid') else address


@lru_cache(maxsize=8)
def display_config(active_model=None, group_id=None):
    return {
        'active_model': active_model,
        'group_id': group_id,
        'api_origin': configured_origin(API_ORIGIN),
        'market_origin': configured_origin(MARKET_ORIGIN),
        'native_origin': configured_origin(os.getenv('SUB2API_CONSOLE_URL')),
    }
