"""Tests for per-connection proxies and API key rotation.

These pin the behaviour the call sites in routers/openai.py rely on: proxy URL
normalisation, rotation cursors that never interfere with each other, and one
pooled session per proxy that still carries the AWS signing middleware.
"""

import asyncio

import pytest
from open_webui.utils import api_key_rotation, session_pool
from open_webui.utils.aws import sign_aws_request
from open_webui.utils.proxy_config import (
    ProxyConfigError,
    describe_proxy,
    normalize_proxy,
    request_proxy_kwargs,
    resolve_proxies,
)


@pytest.fixture(autouse=True)
def _reset_rotation():
    api_key_rotation.reset_state()
    yield
    api_key_rotation.reset_state()


@pytest.mark.parametrize(
    'raw, expected',
    [
        ('socks5://u:p@h:1080:1080', 'socks5://u:p@h:1080'),
        ('u:p@h:1080', 'socks5://u:p@h:1080'),
        ('socks5://h', 'socks5://h:1080'),
        ('http://h', 'http://h:8080'),
        ('socks5://u:p@ss@h:1080', 'socks5://u:p%40ss@h:1080'),
        ('', ''),
        (None, ''),
    ],
)
def test_normalize_proxy(raw, expected):
    assert normalize_proxy(raw) == expected


def test_normalize_proxy_rejects_unsupported_scheme():
    with pytest.raises(ProxyConfigError):
        normalize_proxy('ftp://h:21')


def test_request_proxy_kwargs_only_for_http_proxies():
    assert request_proxy_kwargs('') == {}
    assert request_proxy_kwargs('socks5://h:1080') == {}
    assert request_proxy_kwargs('http://h:8080') == {'proxy': 'http://h:8080'}


def test_proxy_list_rotates_and_wins_over_single_proxy():
    config = {'proxy': 'http://single:8080', 'proxies': ['socks5://a:1080', 'socks5://b:1080']}
    picks = [resolve_proxies(config, 'conn') for _ in range(4)]
    assert picks == ['socks5://a:1080', 'socks5://b:1080', 'socks5://a:1080', 'socks5://b:1080']


def test_invalid_stored_proxy_degrades_to_direct():
    assert resolve_proxies({'proxy': 'ftp://h:21'}) == ''
    assert describe_proxy({'proxy': 'ftp://h:21'})['error']


def test_key_and_proxy_rotation_use_separate_cursors():
    config = {'api_keys': ['k1', 'k2'], 'proxies': ['socks5://a:1080', 'socks5://b:1080']}
    keys = api_key_rotation.resolve_keys(config, 'legacy')
    assert keys == ['k1', 'k2']
    assert api_key_rotation.select_key('conn', keys) == 'k1'
    # Advancing the key cursor must not move the proxy cursor.
    assert resolve_proxies(config, 'conn') == 'socks5://a:1080'
    assert api_key_rotation.select_key('conn', keys) == 'k2'
    assert resolve_proxies(config, 'conn') == 'socks5://b:1080'


def test_sticky_key_selection_holds_for_ttl():
    keys = ['k1', 'k2']
    first = api_key_rotation.select_key('c', keys, 'sticky', sticky_ttl=10, now=100)
    assert api_key_rotation.select_key('c', keys, 'sticky', sticky_ttl=10, now=105) == first
    assert api_key_rotation.select_key('c', keys, 'sticky', sticky_ttl=10, now=111) != first


def test_legacy_single_key_is_unchanged():
    assert api_key_rotation.resolve_keys({}, 'sk-one') == ['sk-one']
    assert api_key_rotation.resolve_keys(None, '') == []


def test_one_session_per_proxy_with_aws_signing():
    async def run():
        try:
            direct = await session_pool.get_session()
            assert await session_pool.get_session(None) is direct
            proxied = await session_pool.get_session('http://h')
            assert proxied is not direct
            # Normalised key: the same proxy in another spelling reuses the session.
            assert await session_pool.get_session('http://h:8080') is proxied
            for session in (direct, proxied):
                assert sign_aws_request in session._middlewares
            assert direct.trust_env is True
            assert proxied.trust_env is False
        finally:
            await session_pool.close_session()

    asyncio.run(run())
