"""The global outbound User-Agent reaches every request built by get_headers_and_cookies."""

import asyncio

import pytest
from open_webui.utils import headers as headers_module


class _Request:
    cookies = {}
    headers = {}

    class state:
        pass


@pytest.fixture
def user_agent(monkeypatch):
    value = {'ua': ''}

    async def fake_get(key, default=None, **_):
        assert key == headers_module.GLOBAL_USER_AGENT_KEY
        return value['ua']

    monkeypatch.setattr(headers_module.Config, 'get', fake_get)
    monkeypatch.setitem(headers_module._GLOBAL_USER_AGENT_CACHE, 'value', None)
    yield value
    headers_module._GLOBAL_USER_AGENT_CACHE['value'] = None


def _headers(config):
    headers, _ = asyncio.run(headers_module.get_headers_and_cookies(_Request(), 'https://x.test/v1', 'sk-1', config))
    return headers


def test_unset_user_agent_leaves_client_default(user_agent):
    assert 'User-Agent' not in _headers({})


def test_global_user_agent_applied(user_agent):
    user_agent['ua'] = '  claude-cli/2.0.1 (external, cli) '
    headers = _headers({})
    assert headers['User-Agent'] == 'claude-cli/2.0.1 (external, cli)'
    assert headers['Authorization'] == 'Bearer sk-1'


def test_connection_header_overrides_global_user_agent(user_agent):
    user_agent['ua'] = 'claude-cli/2.0.1'
    assert _headers({'headers': {'User-Agent': 'mine/1.0'}})['User-Agent'] == 'mine/1.0'
