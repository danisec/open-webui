"""Strip provider-injected advertising footers from model responses.

Some providers append their own advertising to completions, for example::

    <answer>
    ---
    Free plan · https://howtofix.id

or ``Free AI access by RDHX · rdhx.tech · Seen this resold? Report it on Discord: ...``.
It arrives as ordinary text in ``message.content`` / ``delta.content`` (or a Responses
``output_text``), not as metadata, so the only way to remove it is to filter the text.
On the deployment this was written for it appeared in 0.6% of messages, mostly on
tool-call turns.

Rules, each learned from a version that broke something:

1. Only the true end of a text is stripped. A message that discusses a "Free plan" in
   the middle must survive, so no pattern is compiled with re.MULTILINE, a trailing
   ``$`` is rewritten to ``\\Z`` (``$`` also matches before a final newline), and a
   pattern without an end anchor gets one.
2. Never raise on the response path: an invalid pattern is skipped with a log line and
   a failing filter leaves the text as it is.
3. Removing text is logged, so a pattern that starts over-matching is visible.
4. Patterns come from OPENAI_RESPONSE_FILTERS (a JSON array of regexes) so another
   provider can be added without a code change; ``[]`` disables filtering.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Iterable

from open_webui.utils.json_codec import JSONCodec

log = logging.getLogger(__name__)

DEFAULT_PATTERNS = [
    # api.howtofix.id: a rule line, then the footer. `\s*` between them tolerates the
    # blank line the provider sometimes emits ("---\n\nFree plan · ...").
    r'\s*\n[ \t]*-{1,}[ \t]*\s*\n[ \t]*Free plan[ \t]*[·•][ \t]*https?://howtofix\.id[ \t]*\Z',
    r'\s*\n[ \t]*Free plan[ \t]*[·•][ \t]*https?://howtofix\.id[ \t]*\Z',
    # RDHX: "Free AI access by RDHX · rdhx.tech · Seen this resold? Report it on Discord: @...",
    # optionally after a rule line, in emphasis, or with the second sentence on its own line.
    r'\s*(?:\n[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*\n)?\s*[>*_ \t]*(?i:free ai access by rdhx)\b[^\n]*'
    r'(?:\n[ \t>*_]*(?i:seen this resold)[^\n]*)?\s*\Z',
]


def compile_patterns(patterns: Iterable[str] | None = None) -> list[re.Pattern]:
    """Compile footer patterns anchored at the true end of the text; None means the defaults."""
    compiled = []
    for raw in DEFAULT_PATTERNS if patterns is None else patterns:
        if not isinstance(raw, str) or not raw.strip():
            continue
        anchored = re.sub(r'(?<!\\)\$$', r'\\Z', raw)
        if not anchored.endswith('\\Z'):
            anchored = rf'(?:{anchored})\s*\Z'
        try:
            compiled.append(re.compile(anchored))
        except re.error as error:
            log.warning('Ignoring invalid response filter pattern %r: %s', raw, error)
    return compiled


def strip_footers(text: str, patterns: list[re.Pattern], *, source: str = 'response') -> str:
    """Remove any configured footer from the end of ``text``."""
    if not isinstance(text, str) or not text:
        return text
    for pattern in patterns:
        try:
            stripped, count = pattern.subn('', text)
        except Exception as error:
            log.warning('Response filter failed (%s): %s', source, error)
            continue
        if count:
            log.info('Stripped provider footer from %s (%d -> %d chars)', source, len(text), len(stripped))
            text = stripped
    return text


def strip_output_footers(output: list | None, patterns: list[re.Pattern], *, source: str = 'output') -> bool:
    """Strip footers from the end of each assistant message item of Responses-style output, in place."""
    changed = False
    for item in output or []:
        if not isinstance(item, dict) or item.get('type') != 'message':
            continue
        parts = [part for part in item.get('content') or [] if isinstance(part, dict) and part.get('text')]
        if parts and isinstance(parts[-1]['text'], str):
            stripped = strip_footers(parts[-1]['text'], patterns, source=source)
            changed = changed or stripped != parts[-1]['text']
            parts[-1]['text'] = stripped
    return changed


def strip_response_footers(response: dict, patterns: list[re.Pattern]) -> bool:
    """Strip footers from a non-streamed Chat Completions or Responses body in place; True if changed."""
    if not patterns or not isinstance(response, dict):
        return False
    changed = False
    try:
        for choice in response.get('choices') or []:
            message = choice.get('message') if isinstance(choice, dict) else None
            if isinstance(message, dict) and isinstance(message.get('content'), str):
                stripped = strip_footers(message['content'], patterns, source='non-stream')
                changed = changed or stripped != message['content']
                message['content'] = stripped
        if isinstance(response.get('output'), list):
            changed = strip_output_footers(response['output'], patterns, source='non-stream') or changed
    except Exception as error:
        log.warning('Response filter skipped (non-stream): %s', error)
    return changed


class FooterTailBuffer:
    """
    Streaming footer stripper for text that cannot be replaced once sent.

    Holds back the last ``hold_back`` characters (the longest pattern, which is longer
    than the footer it matches) and releases everything before them; ``flush`` strips
    a footer from the held tail at the end of the response.
    """

    def __init__(self, patterns: list[re.Pattern]):
        self.patterns = patterns
        self.hold_back = max((len(pattern.pattern) for pattern in patterns), default=0)
        self.buffer = ''

    def feed(self, text: str) -> str:
        self.buffer += text
        if len(self.buffer) <= self.hold_back:
            return ''
        cut = len(self.buffer) - self.hold_back
        released, self.buffer = self.buffer[:cut], self.buffer[cut:]
        return released

    def flush(self) -> str:
        text, self.buffer = self.buffer, ''
        return strip_footers(text, self.patterns, source='stream')


def _data(line: bytes) -> dict | str | None:
    text = line.decode('utf-8', 'replace').strip()
    if not text.startswith('data:'):
        return None
    payload = text[5:].strip()
    if payload == '[DONE]':
        return payload
    try:
        data = JSONCodec.loads(payload)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _sse(data: dict) -> bytes:
    return f'data: {JSONCodec.dumps(data)}\n\n'.encode()


class _FooterStreamRewriter:
    """Applies FooterTailBuffer to Chat Completions chunks and Responses text deltas."""

    def __init__(self, patterns: list[re.Pattern]):
        self.patterns = patterns
        self.buffers: dict[tuple, FooterTailBuffer] = {}
        self.templates: dict[tuple, dict] = {}

    def _buffer(self, key: tuple, template: dict) -> FooterTailBuffer:
        self.templates[key] = template
        return self.buffers.setdefault(key, FooterTailBuffer(self.patterns))

    def _released(self, key: tuple, text: str) -> list[bytes]:
        if not text:
            return []
        template = self.templates[key]
        if key[0] == 'responses':
            return [_sse({**template, 'delta': text})]
        return [_sse({**template, 'choices': [{'index': key[1], 'delta': {'content': text}}]})]

    def flush(self, key: tuple | None = None) -> list[bytes]:
        keys = [key] if key is not None else list(self.buffers)
        events = []
        for flushed in keys:
            buffer = self.buffers.pop(flushed, None)
            if buffer is not None:
                events.extend(self._released(flushed, buffer.flush()))
        return events

    def _chat_chunk(self, line: bytes, chunk: dict) -> list[bytes]:
        choices = chunk.get('choices')
        if not isinstance(choices, list) or not choices:
            return [line]
        events, finished = [], []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            key = ('chat', choice.get('index', 0))
            delta = choice.get('delta')
            if isinstance(delta, dict) and isinstance(delta.get('content'), str) and delta['content']:
                template = {k: chunk[k] for k in ('id', 'object', 'created', 'model') if k in chunk}
                released = self._buffer(key, template).feed(delta['content'])
                if released:
                    delta['content'] = released
                else:
                    delta.pop('content')
            if choice.get('finish_reason') and key in self.buffers:
                finished.append(key)
        for key in finished:
            # The held tail goes out before the event that ends this choice.
            events.extend(self.flush(key))
        keep = any(choice.get('delta') or choice.get('finish_reason') for choice in choices if isinstance(choice, dict))
        if keep or chunk.get('usage'):
            events.append(_sse(chunk))
        return events

    def _responses_event(self, line: bytes, event: dict) -> list[bytes]:
        event_type = event.get('type')
        key = ('responses', event.get('item_id'), event.get('output_index'), event.get('content_index'))
        if event_type == 'response.output_text.delta' and isinstance(event.get('delta'), str):
            template = {k: v for k, v in event.items() if k not in ('delta', 'sequence_number')}
            released = self._buffer(key, template).feed(event['delta'])
            return self._released(key, released)
        if event_type == 'response.output_text.done':
            if isinstance(event.get('text'), str):
                event['text'] = strip_footers(event['text'], self.patterns, source='stream')
            return [*self.flush(key), _sse(event)]
        if event_type in ('response.completed', 'response.incomplete'):
            response = event.get('response')
            if isinstance(response, dict):
                strip_output_footers(response.get('output'), self.patterns, source='stream')
            return [*self.flush(), _sse(event)]
        return [line]

    def rewrite(self, line: bytes) -> list[bytes]:
        data = _data(line)
        if data == '[DONE]':
            return [*self.flush(), line]
        if not isinstance(data, dict):
            return [line]
        if str(data.get('type', '')).startswith('response.'):
            return self._responses_event(line, data)
        return self._chat_chunk(line, data)


async def filter_footer_stream(stream: AsyncIterator, patterns: list[re.Pattern]) -> AsyncIterator:
    """
    Strip footers from an SSE stream whose text cannot be replaced after it is sent
    (API clients). Without patterns the stream is passed through untouched.
    """
    if not patterns:
        async for chunk in stream:
            yield chunk
        return

    rewriter = _FooterStreamRewriter(patterns)
    pending = b''
    async for raw in stream:
        pending += raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode()
        *lines, pending = pending.split(b'\n')
        for line in lines:
            try:
                events = rewriter.rewrite(line + b'\n')
            except Exception as error:
                log.warning('Response filter skipped a stream event: %s', error)
                events = [line + b'\n']
            for event in events:
                yield event
    for event in [*(rewriter.rewrite(pending) if pending else []), *rewriter.flush()]:
        yield event
