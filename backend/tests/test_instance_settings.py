"""Configuration and native admission must use the A6 listing's exact identity."""
import os
import subprocess
import sys

import pytest

from dispatch import native_pool


def settings(**overrides):
    env = {k: v for k, v in os.environ.items() if not k.startswith('A6_')}
    env.update(overrides)
    return subprocess.run(
        [sys.executable, '-c', 'from dispatch import dispatch_config as s; print(s.ACTIVE_MODEL, s.API_ORIGIN, s.MARKET_ORIGIN)'],
        check=True, capture_output=True, text=True, env=env,
    ).stdout.strip().split()


def test_native_pool_and_settings_keep_the_market_spelling():
    exact = 'Example-V4-Flash'
    assert native_pool.model_name(exact) == exact
    assert settings(A6_ACTIVE_MODEL=exact)[0] == exact


@pytest.mark.parametrize('name', [' A6', 'model/..', 'A6-S105-test', 'a6-s9-alias', 'model?variant=1'])
def test_reserved_aliases_and_non_identifiers_are_invalid(name):
    with pytest.raises(native_pool.PoolError):
        native_pool.model_name(name)


def test_public_market_is_available_in_an_unconfigured_installation():
    assert settings()[1:] == ['https://api.a6api.vip', 'https://a6api.vip']


def test_isolated_installation_keeps_its_own_configured_origins():
    assert settings(A6_API_ORIGIN='http://127.0.0.1:8038')[1:] == ['http://127.0.0.1:8038'] * 2
    assert settings(A6_API_ORIGIN='https://buyer.example', A6_MARKET_ORIGIN='https://market.example')[1:] == [
        'https://buyer.example', 'https://market.example',
    ]
