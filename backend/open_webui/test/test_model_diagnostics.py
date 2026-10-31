"""Tests for the model connection diagnostics.

The point of this module is that three faults used to produce the same opaque
message. These tests pin the classification that tells them apart, because a
regression here silently returns the UI to "HTTP 403" for everything.
"""

import importlib.util
import json
import os
import sys

import pytest

# model_diagnostics.py has no internal imports, so it is loaded straight from
# the source file. Importing open_webui would pull in typer and the whole app.
_SRC = os.environ.get('OWUI_SRC', '')
_CANDIDATES = [
    os.path.join(_SRC, 'open_webui', 'utils', 'model_diagnostics.py') if _SRC else '',
    os.path.join(os.path.dirname(__file__), '..', '..', 'open_webui', 'utils', 'model_diagnostics.py'),
]
_path = next((p for p in _CANDIDATES if p and os.path.isfile(p)), None)
assert _path, 'model_diagnostics.py not found'

_spec = importlib.util.spec_from_file_location('model_diagnostics', _path)
_m = importlib.util.module_from_spec(_spec)
# dataclasses resolves the defining module through sys.modules, so the module
# must be registered before exec or @dataclass raises AttributeError.
sys.modules['model_diagnostics'] = _m
_spec.loader.exec_module(_m)

AUTH = _m.AUTH
BLOCKED = _m.BLOCKED
NON_JSON = _m.NON_JSON
NOT_FOUND = _m.NOT_FOUND
OK = _m.OK
RATE_LIMIT = _m.RATE_LIMIT
UNREACHABLE = _m.UNREACHABLE
UPSTREAM_ERROR = _m.UPSTREAM_ERROR
classify = _m.classify
endpoint_label = _m.endpoint_label
looks_like_challenge = _m.looks_like_challenge
classify_text = _m.classify_text
explain_unlisted = _m.explain_unlisted

CLOUDFLARE_HTML = (
    '<!DOCTYPE html><html lang="en-US"><head><title>Just a moment...</title>'
    '<meta http-equiv="Content-Security-Policy" content="script-src '
    'https://challenges.cloudflare.com"></head><body></body></html>'
)


def test_cloudflare_challenge_is_not_reported_as_auth_failure():
    """A 403 carrying a bot wall is a blocking problem, not a key problem.

    This is the exact case that produced 'HTTP 403' for bansos/glm-5.3-flash.
    """
    d = classify(
        status=403,
        content_type='text/html; charset=utf-8',
        body=CLOUDFLARE_HTML,
        endpoint='https://cartethyia-dev.risun.web.id/v1',
        requested_model='bansos/glm-5.3-flash',
    )
    assert d.code == BLOCKED
    assert not d.ok
    assert 'tantangan' in d.summary.lower()
    assert d.http_status == 403


def test_json_403_is_auth_failure():
    d = classify(
        status=403,
        content_type='application/json',
        body='{"error":{"message":"invalid api key"}}',
        endpoint='https://x/v1',
        requested_model='m',
    )
    assert d.code == AUTH


def test_401_is_auth_failure():
    d = classify(
        status=401,
        content_type='application/json',
        body='{"error":"API key required"}',
        endpoint='https://x/v1',
        requested_model='m',
    )
    assert d.code == AUTH


def test_404_is_model_not_found_and_hints_about_prefix():
    d = classify(
        status=404,
        content_type='application/json',
        body='{"error":{"message":"No active credentials for provider: bansos"}}',
        endpoint='https://x/v1',
        requested_model='bansos/glm-5.3-flash',
    )
    assert d.code == NOT_FOUND
    assert 'prefix' in d.hint.lower()


def test_404_mentions_the_alternate_name_when_tried():
    d = classify(
        status=404,
        content_type='application/json',
        body='{}',
        endpoint='https://x/v1',
        requested_model='bansos/glm-5.3-flash',
        upstream_model='glm-5.3-flash',
    )
    assert 'glm-5.3-flash' in d.hint


def test_429_is_rate_limit():
    d = classify(
        status=429,
        content_type='application/json',
        body='{"error":"rate limited"}',
        endpoint='https://x/v1',
        requested_model='m',
    )
    assert d.code == RATE_LIMIT


def test_unreachable_when_no_status():
    d = classify(
        status=None,
        content_type='',
        body='ClientConnectorError: cannot connect',
        endpoint='https://x/v1',
        requested_model='m',
    )
    assert d.code == UNREACHABLE


def test_html_without_known_marker_is_non_json():
    d = classify(
        status=200,
        content_type='text/html',
        body='<html><body>hello</body></html>',
        endpoint='https://x/v1',
        requested_model='m',
    )
    assert d.code == NON_JSON


def test_500_is_upstream_error():
    d = classify(
        status=500,
        content_type='application/json',
        body='{"error":{"message":"boom"}}',
        endpoint='https://x/v1',
        requested_model='m',
    )
    assert d.code == UPSTREAM_ERROR
    assert 'boom' in d.hint


def test_success_is_ok():
    d = classify(
        status=200,
        content_type='application/json',
        body='{"choices":[]}',
        endpoint='https://x/v1',
        requested_model='m',
    )
    assert d.ok
    assert d.code == OK


def test_classification_never_raises_on_garbage():
    for status in (None, 0, 200, 403, 999):
        for body in ('', 'not json', '{"a":1}', CLOUDFLARE_HTML, 'x' * 10000):
            d = classify(
                status=status,
                content_type='application/json',
                body=body,
                endpoint='https://x/v1',
                requested_model='m',
            )
            assert d.code


def test_challenge_detector_matches_known_markers():
    assert looks_like_challenge('text/html', CLOUDFLARE_HTML)
    assert looks_like_challenge('text/html', '<html>Attention Required! | Cloudflare</html>')
    assert not looks_like_challenge('application/json', '{"error":"x"}')


def test_html_body_is_collapsed_to_its_title():
    d = classify(
        status=403,
        content_type='text/html',
        body=CLOUDFLARE_HTML,
        endpoint='https://x/v1',
        requested_model='m',
    )
    assert '<title>' not in d.body_excerpt
    assert 'Just a moment' in d.body_excerpt
    assert len(d.body_excerpt) < 200


def test_endpoint_label_strips_scheme_and_path():
    assert endpoint_label('https://cartethyia-dev.risun.web.id/v1') == 'cartethyia-dev.risun.web.id'
    assert endpoint_label('http://model-rotator:8891/v1') == 'model-rotator:8891'


def test_to_dict_is_json_serialisable():
    d = classify(
        status=403,
        content_type='text/html',
        body=CLOUDFLARE_HTML,
        endpoint='https://x/v1',
        requested_model='m',
    )
    payload = json.dumps(d.to_dict())
    assert 'blocked_by_challenge' in payload


# ── messages with no HTTP status (proxy raises a plain exception) ────────────
def test_model_not_found_message_is_not_unreachable():
    """The proxy raises 'Model not found' with no status.

    Treating that as unreachable sends the user to check DNS when the real
    answer is that the model name is wrong. This was a real regression.
    """
    d = classify_text('Model not found', endpoint='http://model-rotator:8891/v1', requested_model='glm-5.3-flash')
    assert d.code == NOT_FOUND
    assert not d.ok


def test_no_active_credentials_message_is_model_not_found():
    d = classify_text('No active credentials for provider: bansos')
    assert d.code == NOT_FOUND


def test_connection_refused_is_unreachable():
    d = classify_text('ClientConnectorError: Cannot connect to host model-rotator:8891')
    assert d.code == UNREACHABLE


def test_dns_failure_is_unreachable():
    d = classify_text('[Errno -2] Name or service not known')
    assert d.code == UNREACHABLE


def test_timeout_is_unreachable():
    d = classify_text('asyncio.TimeoutError: timed out')
    assert d.code == UNREACHABLE


def test_auth_message_without_status_is_auth():
    d = classify_text('401 Unauthorized: invalid api key')
    assert d.code == AUTH


def test_unknown_message_falls_back_to_upstream_error():
    d = classify_text('something odd happened')
    assert d.code == UPSTREAM_ERROR


def test_classify_text_never_raises():
    for msg in ('', 'x' * 5000, None, 'Model not found', 'timed out'):
        d = classify_text(msg or '')
        assert d.code


# ── explaining an absent model ──────────────────────────────────────────────
def test_unlisted_disabled_workspace_row_is_named():
    """The real case: declared on a healthy connection, hidden by is_active=0."""
    summary, hint = explain_unlisted(
        'glm-5.3-flash',
        declared_on=['model-rotator:8891'],
        workspace_exists=True,
        workspace_active=False,
    )
    assert 'workspace' in summary.lower()
    assert 'is_active=0' in hint
    assert 'model-rotator:8891' in hint


def test_unlisted_declared_but_not_pooled():
    summary, hint = explain_unlisted(
        'x', declared_on=['a:1'], workspace_exists=False
    )
    assert 'pool' in summary.lower() or 'pool' in hint.lower()
    assert 'a:1' in hint


def test_unlisted_nothing_declares_it():
    summary, hint = explain_unlisted('x')
    assert 'tidak ada koneksi' in summary.lower()


def test_unlisted_active_workspace_row_is_not_blamed():
    """An active row is not the problem, so it must not be named as one."""
    summary, hint = explain_unlisted(
        'x', declared_on=['a:1'], workspace_exists=True, workspace_active=True
    )
    assert 'is_active=0' not in hint


def test_unlisted_handles_empty_declared_list():
    summary, hint = explain_unlisted('x', declared_on=[], workspace_exists=False)
    assert summary and hint
