"""Tests for model -> connection resolution.

The behaviour that matters: a model declared on two connections must be reported
as ambiguous rather than silently resolved, because the silent pick is what sent
bansos/glm-5.3-flash to a blocked endpoint while a working copy existed
elsewhere.
"""

import asyncio
import importlib.util
import os
import sys

_SRC = os.environ.get('OWUI_SRC', '')
_CANDIDATES = [
    os.path.join(_SRC, 'open_webui', 'utils', 'model_resolution.py') if _SRC else '',
    os.path.join(os.path.dirname(__file__), '..', '..', 'open_webui', 'utils', 'model_resolution.py'),
]
_path = next((p for p in _CANDIDATES if p and os.path.isfile(p)), None)
assert _path, 'model_resolution.py not found'

_spec = importlib.util.spec_from_file_location('model_resolution', _path)
_m = importlib.util.module_from_spec(_spec)
sys.modules['model_resolution'] = _m
_spec.loader.exec_module(_m)

Resolution = _m.Resolution
Candidate = _m.Candidate
resolve_model = _m.resolve_model


def run(coro):
    return asyncio.run(coro)


# ── Resolution shape ────────────────────────────────────────────────────────
def test_empty_resolution_is_not_found():
    r = Resolution(model_id='x')
    assert not r.found
    assert not r.ambiguous
    assert r.best is None


def test_single_candidate_is_not_ambiguous():
    r = Resolution(model_id='x', candidates=[Candidate(0, 'http://a', 'declared')])
    assert r.found
    assert not r.ambiguous
    assert r.best.idx == 0


def test_two_candidates_is_ambiguous():
    r = Resolution(
        model_id='x',
        candidates=[Candidate(0, 'http://a', 'declared'), Candidate(3, 'http://b', 'declared')],
    )
    assert r.ambiguous
    assert r.found


def test_declared_wins_over_advertised():
    """A connection with model_ids never consults /v1/models, so its word is final."""
    r = Resolution(
        model_id='x',
        candidates=[Candidate(0, 'http://advertised', 'advertised'), Candidate(2, 'http://declared', 'declared')],
    )
    assert r.best.via == 'declared'
    assert r.best.idx == 2


def test_lowest_index_wins_among_equals():
    """Matches the merge order in get_all_models(), where the first insert wins."""
    r = Resolution(
        model_id='x',
        candidates=[Candidate(3, 'http://c', 'declared'), Candidate(1, 'http://a', 'declared')],
    )
    assert r.best.idx == 1


def test_to_dict_is_json_safe():
    import json

    r = Resolution(model_id='x', candidates=[Candidate(0, 'http://a', 'declared')])
    assert 'x' in json.dumps(r.to_dict())


# ── resolve_model, no network needed ────────────────────────────────────────
def test_declared_model_is_found_without_probing():
    r = run(
        resolve_model(
            'glm-5.3-flash',
            base_urls=['http://rotator/v1', 'http://other/v1'],
            api_configs={'0': {'model_ids': ['glm-5.3-flash']}, '1': {'model_ids': ['other-model']}},
            keys=['k0', 'k1'],
            probe_advertised=False,
        )
    )
    assert r.found
    assert r.best.idx == 0
    assert r.best.via == 'declared'


def test_disabled_connection_is_skipped():
    r = run(
        resolve_model(
            'm',
            base_urls=['http://disabled/v1'],
            api_configs={'0': {'enable': False, 'model_ids': ['m']}},
            keys=['k'],
            probe_advertised=False,
        )
    )
    assert not r.found


def test_model_on_two_connections_is_ambiguous():
    r = run(
        resolve_model(
            'bansos/glm-5.3-flash',
            base_urls=['http://a/v1', 'http://b/v1'],
            api_configs={
                '0': {'model_ids': ['bansos/glm-5.3-flash']},
                '1': {'model_ids': ['bansos/glm-5.3-flash']},
            },
            keys=['k', 'k'],
            probe_advertised=False,
        )
    )
    assert r.ambiguous
    assert len(r.candidates) == 2


def test_unknown_model_is_not_found():
    r = run(
        resolve_model(
            'nope',
            base_urls=['http://a/v1'],
            api_configs={'0': {'model_ids': ['m']}},
            keys=['k'],
            probe_advertised=False,
        )
    )
    assert not r.found


def test_empty_config_is_handled():
    r = run(resolve_model('m', base_urls=[], api_configs={}, keys=[], probe_advertised=False))
    assert not r.found


def test_missing_key_does_not_raise():
    """keys shorter than base_urls must not index out of range."""
    r = run(
        resolve_model(
            'm',
            base_urls=['http://a/v1', 'http://b/v1'],
            api_configs={'0': {'model_ids': ['m']}},
            keys=[],
            probe_advertised=False,
        )
    )
    assert r.found


# ── resolve_model with an injected probe context ────────────────────────────
class _FakeResponse:
    status = 200
    headers = {'Content-Type': 'application/json'}

    async def text(self):
        return '{"data": [{"id": "m"}]}'

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self):
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _FakeResponse()


def test_probe_context_supplies_session_and_headers():
    """Probes must reach a connection the way chat does (proxy, auth_type, User-Agent)."""
    session = _FakeSession()
    seen = []

    async def probe_context(idx, url, key, config):
        seen.append((idx, url, key, config))
        return session, {'headers': {'User-Agent': 'ua/1', 'x-api-key': key}, 'proxy': 'http://p:8080'}

    r = run(
        resolve_model(
            'm',
            base_urls=['http://a/v1'],
            api_configs={'0': {'auth_type': 'none'}},
            keys=['k0'],
            probe_context=probe_context,
        )
    )
    assert r.found and r.best.via == 'advertised'
    assert seen == [(0, 'http://a/v1', 'k0', {'auth_type': 'none'})]
    url, kwargs = session.calls[0]
    assert url == 'http://a/v1/models'
    assert kwargs['headers']['User-Agent'] == 'ua/1'
    assert kwargs['proxy'] == 'http://p:8080'
