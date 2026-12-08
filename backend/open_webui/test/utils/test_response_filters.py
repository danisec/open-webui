import asyncio
import json

from open_webui.utils.response_filters import (
    FooterTailBuffer,
    compile_patterns,
    filter_footer_stream,
    strip_footers,
    strip_response_footers,
)

PATTERNS = compile_patterns()
RDHX = 'Free AI access by RDHX · rdhx.tech · Seen this resold? Report it on Discord: @kazenokuni'
ANSWER = 'Here is the answer.\n\nIt has two paragraphs and mentions the Free plan of Cloudflare.'


def test_strip_footers_at_end_only():
    assert strip_footers(f'{ANSWER}\n\n---\n{RDHX}', PATTERNS) == ANSWER
    assert strip_footers(f'{ANSWER}\n{RDHX}\n', PATTERNS) == ANSWER
    assert strip_footers(f'{ANSWER}\n---\nFree plan · https://howtofix.id', PATTERNS) == ANSWER
    assert strip_footers(RDHX, PATTERNS) == ''
    # A footer-like line that is followed by more text is not a footer.
    middle = f'{ANSWER}\n{RDHX}\nmore text'
    assert strip_footers(middle, PATTERNS) == middle
    assert strip_footers(ANSWER, PATTERNS) == ANSWER


def test_invalid_and_unanchored_patterns():
    patterns = compile_patterns(['(unclosed', 'AD FOOTER', 'tail$'])
    assert len(patterns) == 2
    assert strip_footers('AD FOOTER in the middle', patterns) == 'AD FOOTER in the middle'
    assert strip_footers('text AD FOOTER', patterns) == 'text '
    assert strip_footers('a tail\n', patterns) == 'a tail\n'
    assert compile_patterns([]) == []


def test_hold_back_covers_the_whole_footer():
    assert FooterTailBuffer(PATTERNS).hold_back >= len(f'\n\n---\n{RDHX}')


def _feed_all(pieces):
    buffer = FooterTailBuffer(PATTERNS)
    released = [buffer.feed(piece) for piece in pieces]
    return ''.join(released) + buffer.flush(), released


def test_tail_buffer_strips_footer_split_across_chunks():
    text = f'{ANSWER}\n\n---\n{RDHX}'
    pieces = [text[i : i + 3] for i in range(0, len(text), 3)]
    result, released = _feed_all(pieces)
    assert result == ANSWER
    assert 'RDHX' not in ''.join(released)


def test_tail_buffer_without_footer_keeps_text():
    text = ANSWER * 5
    pieces = [text[i : i + 2] for i in range(0, len(text), 2)]
    result, released = _feed_all(pieces)
    assert result == text
    # Everything except the held tail streams before the end.
    assert len(''.join(released)) == len(text) - FooterTailBuffer(PATTERNS).hold_back


def _run(lines):
    async def source():
        for line in lines:
            yield line

    async def collect():
        return [event async for event in filter_footer_stream(source(), PATTERNS)]

    return asyncio.run(collect())


def _chat_lines(pieces):
    lines = []
    for piece in pieces:
        chunk = {'id': 'c', 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {'content': piece}}]}
        lines += [f'data: {json.dumps(chunk)}\n'.encode(), b'\n']
    finish = {'id': 'c', 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}
    return [*lines, f'data: {json.dumps(finish)}\n'.encode(), b'\n', b'data: [DONE]\n', b'\n']


def _content(events):
    text = ''
    for line in b''.join(events).decode().splitlines():
        if line.startswith('data:') and '[DONE]' not in line:
            data = json.loads(line[5:])
            if 'choices' in data:
                text += data['choices'][0]['delta'].get('content', '')
            elif data.get('type') == 'response.output_text.delta':
                text += data['delta']
    return text


def test_chat_stream_footer_split_across_chunks():
    text = f'{ANSWER}\n\n---\n{RDHX}'
    events = _run(_chat_lines([text[i : i + 4] for i in range(0, len(text), 4)]))
    assert _content(events) == ANSWER
    lines = b''.join(events).decode()
    assert lines.index('"finish_reason"') > lines.rindex('"content"')
    assert lines.rstrip().endswith('data: [DONE]')


def test_chat_stream_without_footer():
    text = ANSWER * 3
    events = _run(_chat_lines([text[i : i + 5] for i in range(0, len(text), 5)]))
    assert _content(events) == text


def test_responses_stream_footer():
    text = f'{ANSWER}\n{RDHX}'
    lines = []
    for i in range(0, len(text), 6):
        event = {'type': 'response.output_text.delta', 'item_id': 'm', 'output_index': 0, 'content_index': 0}
        lines.append(f'data: {json.dumps({**event, "delta": text[i : i + 6]})}\n\n'.encode())
    done = {'type': 'response.output_text.done', 'item_id': 'm', 'output_index': 0, 'content_index': 0, 'text': text}
    lines.append(f'data: {json.dumps(done)}\n\n'.encode())
    events = _run(lines)
    assert _content(events) == ANSWER
    done_event = json.loads(b''.join(events).decode().strip().splitlines()[-1][5:])
    assert done_event['text'] == ANSWER


def test_non_stream_response():
    response = {'choices': [{'message': {'content': f'{ANSWER}\n{RDHX}'}}]}
    assert strip_response_footers(response, PATTERNS)
    assert response['choices'][0]['message']['content'] == ANSWER
    assert not strip_response_footers(response, PATTERNS)
