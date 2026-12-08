"""Normalize DeepSeek DSML tool-call text into OpenAI-style tool_calls.

Some DeepSeek deployments emit tool calls as plain text in a proprietary
markup instead of native ``tool_calls``. The markup looks like::

    <||DSML||function_calls>
    <||DSML||invoke name="run_command">
    <||DSML||parameter name="command" string="true">pwd</||DSML||parameter>
    </||DSML||invoke>
    </||DSML||function_calls>

The bars are ASCII (``|``) or fullwidth (``\\uff5c``), single or doubled, and the
wrapper is ``calls`` or ``function_calls``. This module extracts the invocations
as OpenAI ``tool_calls`` so the normal tool loop executes them, keeping any
surrounding prose.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

from open_webui.utils.json_codec import JSONCodec

_BAR = r'(?:\|{1,2}|｜{1,2})'
_TAG = rf'\s*{_BAR}\s*DSML\s*{_BAR}\s*'
_CALLS_OPEN = re.compile(rf'<{_TAG}(?:function_)?calls\s*>')
_CALLS_CLOSE = re.compile(rf'</{_TAG}(?:function_)?calls\s*>')
_INVOKE_OPEN = re.compile(rf'<{_TAG}invoke\s+name="([^"]+)"\s*>')
_INVOKE_CLOSE = re.compile(rf'</{_TAG}invoke\s*>')
_PARAM = re.compile(
    rf'<{_TAG}parameter\s+name="([^"]+)"(?:\s+string="(true|false)")?\s*>(.*?)</{_TAG}parameter\s*>',
    re.DOTALL,
)
_ANY_TAG = re.compile(rf'<\s*/?{_TAG}[^>]*>')
_MARKER_START = re.compile(rf'<\s*/?{_TAG}')
_DSML_HINT = re.compile(rf'{_BAR}\s*DSML\s*{_BAR}')
# Longest prefix of a marker that may still be arriving, e.g. '<｜｜DS'.
_MAX_PARTIAL_MARKER = 16


def contains_dsml(text: str | None) -> bool:
    return bool(text) and bool(_DSML_HINT.search(text))


def _coerce(value: str, is_string: str | None) -> Any:
    """Type non-string parameters (numbers, booleans, JSON) like the native tool call would."""
    if is_string == 'true':
        return value
    stripped = value.strip()
    if not stripped:
        return value
    try:
        return JSONCodec.loads(stripped)
    except Exception:
        return value


def _tool_call(name: str, body: str) -> dict:
    arguments = {match.group(1).strip(): _coerce(match.group(3), match.group(2)) for match in _PARAM.finditer(body)}
    return {
        'id': f'call_{uuid.uuid4().hex[:24]}',
        'type': 'function',
        'function': {'name': name, 'arguments': JSONCodec.dumps(arguments)},
    }


def parse_dsml(text: str | None) -> tuple[str, list[dict]]:
    """
    Split ``text`` into (clean_text, tool_calls).

    ``tool_calls`` is empty when no DSML invocation is present, and the text is
    then returned unchanged.
    """
    text = text or ''
    if not contains_dsml(text):
        return text, []

    tool_calls = []
    for invoke in _INVOKE_OPEN.finditer(text):
        end = _INVOKE_CLOSE.search(text, invoke.end())
        next_invoke = _INVOKE_OPEN.search(text, invoke.end())
        stop = end.start() if end else len(text)
        if next_invoke and next_invoke.start() < stop:
            stop = next_invoke.start()
        tool_calls.append(_tool_call(invoke.group(1).strip(), text[invoke.end() : stop]))
    if not tool_calls:
        return text, []

    clean = _PARAM.sub('', text)
    clean = _ANY_TAG.sub('', clean)
    clean = re.sub(r'\n{3,}', '\n\n', clean).strip()
    return clean, tool_calls


def _partial_marker_length(buffer: str) -> int:
    """Length of a trailing fragment that may grow into a DSML marker."""
    start = buffer.rfind('<')
    if start == -1 or len(buffer) - start > _MAX_PARTIAL_MARKER:
        return 0
    fragment = re.sub(r'\s', '', buffer[start + 1 :]).lstrip('/').replace('｜', '|')
    if any(marker.startswith(fragment) for marker in ('||DSML||', '|DSML|')):
        return len(buffer) - start
    return 0


class DSMLStreamNormalizer:
    """
    Incrementally split streamed assistant content into prose and DSML tool calls.

    ``feed`` returns the prose that is safe to emit plus any completed tool calls.
    Text from the first DSML marker on is held until its block closes (or the
    stream ends), so a half-streamed invocation is never executed.
    """

    def __init__(self):
        self.buffer = ''
        self.call_count = 0

    def _calls(self, calls: list[dict]) -> list[dict]:
        # The middleware merges streamed tool calls by index, so each call needs its own.
        indexed = [{'index': self.call_count + position, **call} for position, call in enumerate(calls)]
        self.call_count += len(calls)
        return indexed

    def feed(self, text: str, final: bool = False) -> tuple[str, list[dict]]:
        self.buffer += text
        content, calls = [], []
        while self.buffer:
            marker = _MARKER_START.search(self.buffer)
            if not marker:
                hold = 0 if final else _partial_marker_length(self.buffer)
                content.append(self.buffer[: len(self.buffer) - hold])
                self.buffer = self.buffer[len(self.buffer) - hold :]
                break

            content.append(self.buffer[: marker.start()])
            self.buffer = self.buffer[marker.start() :]
            close_pattern = _CALLS_CLOSE if _CALLS_OPEN.match(self.buffer) else _INVOKE_CLOSE
            close = close_pattern.search(self.buffer)
            if close:
                block, self.buffer = self.buffer[: close.end()], self.buffer[close.end() :]
            elif final:
                block, self.buffer = self.buffer, ''
            else:
                break

            clean, block_calls = parse_dsml(block)
            content.append(clean)
            calls.extend(self._calls(block_calls))
        return ''.join(content), calls


def normalize_dsml_response(response: Any) -> Any:
    """Turn DSML in a non-streaming Chat Completions response into tool_calls."""
    if not isinstance(response, dict):
        return response
    for choice in response.get('choices') or []:
        message = choice.get('message') if isinstance(choice, dict) else None
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, str) or message.get('tool_calls'):
            continue
        clean, calls = parse_dsml(content)
        if calls:
            message['content'] = clean or None
            message['tool_calls'] = calls
            if choice.get('finish_reason') in (None, 'stop'):
                choice['finish_reason'] = 'tool_calls'
    return response


def _sse(data: dict) -> bytes:
    return f'data: {JSONCodec.dumps(data)}\n\n'.encode()


def _parse_data_line(line: bytes) -> dict | str | None:
    """The JSON chunk of an SSE data line, '[DONE]', or None for anything else."""
    text = line.decode('utf-8', 'replace').strip()
    if not text.startswith('data:'):
        return None
    payload = text[5:].strip()
    if payload == '[DONE]':
        return payload
    try:
        chunk = JSONCodec.loads(payload)
    except Exception:
        return None
    return chunk if isinstance(chunk, dict) else None


class _DSMLStreamRewriter:
    def __init__(self):
        self.normalizer = DSMLStreamNormalizer()
        self.base: dict = {}

    def events(self, content: str, calls: list[dict]) -> list[bytes]:
        events = []
        if content:
            events.append(_sse({**self.base, 'choices': [{'index': 0, 'delta': {'content': content}}]}))
        if calls:
            events.append(_sse({**self.base, 'choices': [{'index': 0, 'delta': {'tool_calls': calls}}]}))
        return events

    def flush(self) -> list[bytes]:
        return self.events(*self.normalizer.feed('', final=True))

    def rewrite(self, line: bytes) -> list[bytes]:
        chunk = _parse_data_line(line)
        if chunk == '[DONE]':
            return [*self.flush(), line]
        choices = chunk.get('choices') if isinstance(chunk, dict) else None
        if not choices or not isinstance(choices[0], dict):
            return [line]
        choice = choices[0]
        delta = choice.get('delta') if isinstance(choice.get('delta'), dict) else {}
        finish = choice.get('finish_reason')
        streamed = delta.get('content') if isinstance(delta.get('content'), str) else ''
        if not streamed and not finish:
            return [line]

        self.base = {key: chunk[key] for key in ('id', 'object', 'created', 'model') if key in chunk}
        # A finish event ends the answer, so held text is released before it.
        content, calls = self.normalizer.feed(streamed, final=bool(finish))
        delta.pop('content', None)
        events = self.events(content, calls) if calls else []
        if content and not calls:
            delta['content'] = content
        if finish == 'stop' and self.normalizer.call_count:
            choice['finish_reason'] = 'tool_calls'
        if delta or finish or chunk.get('usage'):
            events.append(_sse(chunk))
        return events


async def normalize_dsml_stream(stream: AsyncIterator) -> AsyncIterator[bytes]:
    """
    Rewrite DSML text tool calls in a Chat Completions SSE stream to tool_calls deltas.

    Other events (Responses API events, usage, reasoning) pass through untouched.
    """
    rewriter = _DSMLStreamRewriter()
    pending = b''
    try:
        async for raw in stream:
            pending += raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode()
            *lines, pending = pending.split(b'\n')
            for line in lines:
                for event in rewriter.rewrite(line + b'\n'):
                    yield event
        for event in [*(rewriter.rewrite(pending) if pending else []), *rewriter.flush()]:
            yield event
    finally:
        # Close the upstream iterator so its response cleanup runs on client disconnect too.
        aclose = getattr(stream, 'aclose', None)
        if aclose:
            await aclose()
