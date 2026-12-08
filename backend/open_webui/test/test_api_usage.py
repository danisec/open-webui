"""Tests for recording API-key and machine traffic in api_usage.

Covers reading a provider's usage object (key spellings differ, cache is part
of the prompt), scanning a stream for the final usage chunk, deciding which
calls are recorded, and one end-to-end write against a migrated database.

Run with DATA_DIR pointing at a scratch directory: importing the app config
creates and migrates the database there.
"""

import asyncio
import uuid
from types import SimpleNamespace

from open_webui.models.api_usage import extract_token_counts as extract
from open_webui.utils import usage_recorder
from open_webui.utils.usage_recorder import UsageCollector as Collector
from open_webui.utils.usage_recorder import UsageRecorder, usage_source
from open_webui.utils.usage_recorder import usage_from_sse_line as sse_usage


def request_with(auth_type):
    return SimpleNamespace(state=SimpleNamespace(auth_type=auth_type))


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
    # cache is part of the prompt, so it must not change the total
    assert out['total_tokens'] == 1010


def test_cached_tokens_from_anthropic_style():
    out = extract({'input_tokens': 1000, 'output_tokens': 10, 'cache_read_input_tokens': 600})
    assert out['cached_tokens'] == 600


def test_cached_tokens_from_nested_details():
    out = extract({'input_tokens': 1000, 'output_tokens': 10, 'prompt_tokens_details': {'cached_tokens': 250}})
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


def test_cache_without_input_is_clamped():
    out = extract({'prompt_tokens_details': {'cached_tokens': 10}})
    assert out['input_tokens'] == 0
    assert out['cached_tokens'] == 0


# ── SSE scanning ────────────────────────────────────────────────────────────
def test_sse_line_with_usage_is_extracted():
    line = b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}'
    assert sse_usage(line) == {'prompt_tokens': 10, 'completion_tokens': 2}


def test_sse_responses_api_completed_event():
    line = (
        b'data: {"type":"response.completed","response":{"usage":'
        b'{"input_tokens":40,"output_tokens":5,"input_tokens_details":{"cached_tokens":30}}}}'
    )
    usage = sse_usage(line)
    assert extract(usage) == {'input_tokens': 40, 'output_tokens': 5, 'cached_tokens': 30, 'total_tokens': 45}


def test_sse_lines_without_usage_are_ignored():
    assert sse_usage(b'data: [DONE]') is None
    assert sse_usage(b'data: {"choices":[{"delta":{"content":"hi"}}]}') is None
    assert sse_usage(b': keepalive') is None
    assert sse_usage(b'event: message') is None
    # Some providers send "usage":{} on every chunk; it carries no information.
    assert sse_usage(b'data: {"choices":[],"usage":{}}') is None
    assert sse_usage(b'data: {not json') is None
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
        b'data: {"choices":[{"delta":{"content":"x"}}]}\ndata: {"usage":{"prompt_tokens":7,"completion_tokens":3}}\n'
    )
    assert c.usage == {'prompt_tokens': 7, 'completion_tokens': 3}


def test_collector_joins_a_line_split_across_chunks():
    c = Collector()
    c.feed(b'data: {"usage":{"prompt_')
    c.feed(b'tokens":7}}')
    assert c.usage is None
    c.close()
    assert c.usage == {'prompt_tokens': 7}


def test_collector_stays_empty_without_usage():
    c = Collector()
    c.feed(b'data: {"choices":[{"delta":{"content":"a"}}]}\n')
    c.feed(b'data: [DONE]\n')
    c.close()
    assert c.usage is None


# ── which calls are recorded ─────────────────────────────────────────────────
def test_sources_follow_the_auth_type():
    assert usage_source(request_with('api_key')) == 'api'
    assert usage_source(request_with('tunnel')) == 'machine'
    assert usage_source(request_with('jwt')) is None
    assert usage_source(SimpleNamespace(state=SimpleNamespace())) is None


def test_calls_tied_to_a_saved_chat_are_left_to_chat_message():
    assert usage_source(request_with('api_key'), {'chat_id': str(uuid.uuid4())}) is None
    assert usage_source(request_with('api_key'), {'chat_id': 'local:abc'}) == 'api'


def test_unrecorded_streams_are_returned_untouched():
    stream = object()
    recorder = UsageRecorder(request_with('jwt'), 'u', model_id='m', provider='p', endpoint='e')
    assert recorder.wrap(stream) is stream


# ── end to end, against a migrated database ─────────────────────────────────
def test_streamed_api_key_call_is_booked():
    import open_webui.config  # noqa: F401  (creates and migrates the database)
    from open_webui.models.api_usage import ApiUsage

    user_id = f'api-usage-test-{uuid.uuid4().hex}'
    closed = []

    async def upstream():
        try:
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
            yield b'data: {"choices":[],"usage":{"prompt_tokens":120,"completion_tokens":8,'
            yield b'"prompt_tokens_details":{"cached_tokens":100}}}\n'
            yield b'data: [DONE]\n'
        finally:
            closed.append(True)

    async def run():
        recorder = UsageRecorder(
            request_with('api_key'), user_id, model_id='gpt-test', provider='example', endpoint='chat/completions'
        )
        chunks = [chunk async for chunk in recorder.wrap(upstream())]
        await asyncio.gather(*usage_recorder._pending)
        failed = UsageRecorder(request_with('tunnel'), user_id, model_id='gpt-test', provider='example', endpoint='x')
        await failed.failure('HTTP 429: rate limited')
        return chunks, await ApiUsage.get_user_totals(user_id)

    chunks, totals = asyncio.run(run())
    assert b''.join(chunks).count(b'data:') == 3
    assert closed == [True]
    assert totals['requests'] == 2
    assert totals['by_source']['api'] == {
        'requests': 1,
        'input_tokens': 120,
        'output_tokens': 8,
        'cached_tokens': 100,
        'total_tokens': 128,
    }
    assert totals['by_source']['machine']['total_tokens'] == 0
