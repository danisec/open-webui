"""Unit tests for the API usage recorder.

Covers the two places a token figure can go wrong: reading a provider's usage
object (key spellings differ, cache is a subset), and scanning a stream for the
final usage chunk (providers emit it in different positions, or not at all).
"""

import json

import pytest


def _load(mod_path, names):
    import ast
    import pathlib

    here = pathlib.Path(__file__).resolve()
    src = None
    import os

    override = os.environ.get('OWUI_SRC')
    if override:
        cand = pathlib.Path(override) / mod_path
        if cand.is_file():
            src = cand
    if src is None:
        for parent in here.parents:
            for prefix in ('', 'backend/'):
                cand = parent / prefix / mod_path
                if cand.is_file():
                    src = cand
                    break
            if src:
                break
    assert src is not None, f'{mod_path} not found above {here}'

    tree = ast.parse(src.read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in names]
    ns = {'json': json, 'time': __import__('time'), 'Optional': __import__('typing').Optional,
          'log': __import__('logging').getLogger('t')}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(src), 'exec'), ns)
    return ns


H = _load('open_webui/models/api_usage.py', {'extract_token_counts'})
extract = H['extract_token_counts']

R = _load('open_webui/utils/usage_recorder.py', {'usage_from_sse_line', 'UsageCollector'})
sse_usage = R['usage_from_sse_line']
Collector = R['UsageCollector']


# ── token extraction ─────────────────────────────────────────────────────────
def test_openai_style_keys():
    out = extract({'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120})
    assert out == {'input_tokens': 100, 'output_tokens': 20, 'cached_tokens': 0, 'total_tokens': 120}


def test_normalized_keys_win_over_legacy():
    out = extract({'input_tokens': 500, 'prompt_tokens': 100, 'output_tokens': 50, 'completion_tokens': 5})
    assert out['input_tokens'] == 500
    assert out['output_tokens'] == 50


def test_cached_tokens_from_top_level():
    out = extract({'input_tokens': 1000, 'output_tokens': 10, 'cached_tokens': 800})
    assert out['cached_tokens'] == 800
    # cache is a subset, so it must not change the total
    assert out['total_tokens'] == 1010


def test_cached_tokens_from_anthropic_style():
    out = extract({'input_tokens': 1000, 'output_tokens': 10, 'cache_read_input_tokens': 600})
    assert out['cached_tokens'] == 600


def test_cached_tokens_from_nested_details():
    out = extract({
        'input_tokens': 1000,
        'output_tokens': 10,
        'prompt_tokens_details': {'cached_tokens': 250},
    })
    assert out['cached_tokens'] == 250


def test_total_is_derived_when_provider_omits_it():
    out = extract({'prompt_tokens': 30, 'completion_tokens': 12})
    assert out['total_tokens'] == 42


def test_empty_and_none_are_safe():
    for value in (None, {}, 'garbage', 0, []):
        out = extract(value)
        assert out == {'input_tokens': 0, 'output_tokens': 0, 'cached_tokens': 0, 'total_tokens': 0}


def test_string_numbers_are_coerced():
    out = extract({'prompt_tokens': '150', 'completion_tokens': '25', 'total_tokens': '175'})
    assert out['input_tokens'] == 150
    assert out['output_tokens'] == 25


def test_missing_input_does_not_crash_on_details_only():
    out = extract({'prompt_tokens_details': {'cached_tokens': 10}})
    assert out['input_tokens'] == 0
    assert out['cached_tokens'] == 10


# ── SSE scanning ────────────────────────────────────────────────────────────
def test_sse_line_with_usage_is_extracted():
    line = b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}'
    out = sse_usage(line)
    assert out == {'prompt_tokens': 10, 'completion_tokens': 2}


def test_sse_done_marker_is_ignored():
    assert sse_usage(b'data: [DONE]') is None


def test_sse_line_without_usage_is_ignored():
    assert sse_usage(b'data: {"choices":[{"delta":{"content":"hi"}}]}') is None


def test_sse_non_data_line_is_ignored():
    assert sse_usage(b': keepalive') is None
    assert sse_usage(b'event: message') is None


def test_sse_empty_usage_object_is_ignored():
    # Some providers send "usage":{} on every chunk; it carries no information.
    assert sse_usage(b'data: {"choices":[],"usage":{}}') is None


def test_sse_malformed_json_is_ignored():
    assert sse_usage(b'data: {not json') is None


def test_sse_empty_line_is_ignored():
    assert sse_usage(b'') is None


# ── collector ───────────────────────────────────────────────────────────────
def test_collector_picks_up_usage_from_chunk():
    c = Collector()
    c.feed(b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n')
    assert c.usage is None
    c.feed(b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":1}}\n\n')
    assert c.usage == {'prompt_tokens': 5, 'completion_tokens': 1}


def test_collector_last_usage_wins():
    c = Collector()
    c.feed(b'data: {"usage":{"total_tokens":10}}\n')
    c.feed(b'data: {"usage":{"total_tokens":99}}\n')
    assert c.usage['total_tokens'] == 99


def test_collector_handles_multiple_lines_in_one_chunk():
    c = Collector()
    c.feed(
        b'data: {"choices":[{"delta":{"content":"x"}}]}\n'
        b'data: {"usage":{"prompt_tokens":7,"completion_tokens":3}}\n'
    )
    assert c.usage == {'prompt_tokens': 7, 'completion_tokens': 3}


def test_collector_stays_empty_without_usage():
    c = Collector()
    c.feed(b'data: {"choices":[{"delta":{"content":"a"}}]}\n')
    c.feed(b'data: [DONE]\n')
    assert c.usage is None


def test_collector_latency_is_non_negative():
    c = Collector()
    assert c.latency_ms() >= 0
