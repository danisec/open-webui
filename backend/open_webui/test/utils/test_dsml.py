import asyncio
import json

from open_webui.utils.dsml import DSMLStreamNormalizer, normalize_dsml_response, normalize_dsml_stream, parse_dsml

BAR = '｜'
MULTI_CALL = (
    'Let me check.\n'
    f'<{BAR}DSML{BAR}function_calls>\n'
    f'<{BAR}DSML{BAR}invoke name="run_command">\n'
    f'<{BAR}DSML{BAR}parameter name="command" string="true">pwd</{BAR}DSML{BAR}parameter>\n'
    f'</{BAR}DSML{BAR}invoke>\n'
    f'<{BAR}DSML{BAR}invoke name="read_file">\n'
    f'<{BAR}DSML{BAR}parameter name="path" string="true">a.txt</{BAR}DSML{BAR}parameter>\n'
    f'<{BAR}DSML{BAR}parameter name="limit" string="false">20</{BAR}DSML{BAR}parameter>\n'
    f'</{BAR}DSML{BAR}invoke>\n'
    f'</{BAR}DSML{BAR}function_calls>'
)


def test_parse_multi_call_block():
    clean, calls = parse_dsml(MULTI_CALL)
    assert clean == 'Let me check.'
    assert [call['function']['name'] for call in calls] == ['run_command', 'read_file']
    assert json.loads(calls[0]['function']['arguments']) == {'command': 'pwd'}
    assert json.loads(calls[1]['function']['arguments']) == {'path': 'a.txt', 'limit': 20}
    assert len({call['id'] for call in calls}) == 2


def test_parse_ascii_double_bar_calls_wrapper():
    text = (
        '<||DSML|| calls>\n<||DSML|| invoke name="f">\n'
        '<||DSML|| parameter name="x" string="true">1</||DSML|| parameter>\n'
        '</||DSML|| invoke>\n</||DSML|| calls>'
    )
    clean, calls = parse_dsml(text)
    assert clean == ''
    assert json.loads(calls[0]['function']['arguments']) == {'x': '1'}


def test_plain_text_untouched():
    assert parse_dsml('a < b and c | d') == ('a < b and c | d', [])


def test_stream_normalizer_indexes_each_call_and_waits_for_block_end():
    normalizer = DSMLStreamNormalizer()
    content, calls = '', []
    for start in range(0, len(MULTI_CALL), 7):
        piece_content, piece_calls = normalizer.feed(MULTI_CALL[start : start + 7])
        content += piece_content
        if not piece_calls:
            assert not calls, 'calls must only be emitted once the block is complete'
        calls += piece_calls
    piece_content, piece_calls = normalizer.feed('', final=True)
    content += piece_content
    calls += piece_calls
    assert content.strip() == 'Let me check.'
    assert [call['index'] for call in calls] == [0, 1]
    assert [call['function']['name'] for call in calls] == ['run_command', 'read_file']


def test_stream_normalizer_releases_unfinished_markup_at_end():
    normalizer = DSMLStreamNormalizer()
    assert normalizer.feed('x <') == ('x ', [])
    assert normalizer.feed('b') == ('<b', [])


def _sse_lines(contents, finish='stop'):
    lines = []
    for content in contents:
        lines.append(f'data: {json.dumps({"id": "c", "choices": [{"index": 0, "delta": {"content": content}}]})}\n')
        lines.append('\n')
    lines.append(f'data: {json.dumps({"id": "c", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})}\n')
    lines.append('\n')
    lines.append('data: [DONE]\n')
    return [line.encode() for line in lines]


async def _collect(lines):
    async def source():
        for line in lines:
            yield line

    return [event async for event in normalize_dsml_stream(source())]


def test_stream_emits_distinct_tool_call_indexes():
    pieces = [MULTI_CALL[i : i + 11] for i in range(0, len(MULTI_CALL), 11)]
    events = asyncio.run(_collect(_sse_lines(pieces)))
    chunks = [
        json.loads(event.decode()[5:])
        for event in events
        if event.startswith(b'data:') and not event.startswith(b'data: [DONE]')
    ]
    tool_calls = [call for chunk in chunks for call in chunk['choices'][0]['delta'].get('tool_calls', [])]
    content = ''.join(chunk['choices'][0]['delta'].get('content', '') for chunk in chunks)
    assert [call['index'] for call in tool_calls] == [0, 1]
    assert 'DSML' not in content
    assert chunks[-1]['choices'][0]['finish_reason'] == 'tool_calls'
    assert events[-1].startswith(b'data: [DONE]')


def test_stream_without_dsml_keeps_content():
    events = asyncio.run(_collect(_sse_lines(['Hello', ' <world>', ' done'])))
    text = b''.join(events).decode()
    content = ''.join(
        json.loads(line[5:])['choices'][0]['delta'].get('content', '')
        for line in text.splitlines()
        if line.startswith('data:') and '[DONE]' not in line
    )
    assert content == 'Hello <world> done'
    assert '"tool_calls"' not in text


def test_non_streaming_response():
    response = {
        'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': MULTI_CALL}, 'finish_reason': 'stop'}]
    }
    normalize_dsml_response(response)
    message = response['choices'][0]['message']
    assert message['content'] == 'Let me check.'
    assert len(message['tool_calls']) == 2
    assert response['choices'][0]['finish_reason'] == 'tool_calls'
