"""Record token usage for OpenAI-compatible calls that never reach chat_message.

The chat UI's usage lands in `chat_message` through the chat middleware. A call
made with an Open WebUI API key, or by a program on a machine through its
tunnel, has no chat, so before this nothing recorded it at all. `UsageRecorder`
books those calls in `api_usage`, one row per call, failures included.

The cardinal rule: recording never affects the response. Every entry point
swallows its own errors, because a lost usage row is a reporting gap while a
lost completion is a broken product.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Optional

from open_webui.models.api_usage import ApiUsage, ApiUsageForm, extract_token_counts
from open_webui.utils.chat_id import is_saved_chat_id
from open_webui.utils.response import convert_responses_usage_to_chat_completions

log = logging.getLogger(__name__)

# request.state.auth_type -> api_usage.source. Session (JWT) traffic is the chat UI.
USAGE_SOURCES = {'api_key': 'api', 'tunnel': 'machine'}

# Streamed calls are booked after the response ends, possibly after the request
# was cancelled; keep the task referenced so it is not collected half-way.
_pending: set[asyncio.Task] = set()


def usage_source(request, metadata: Optional[dict] = None) -> Optional[str]:
    """The api_usage source for this call, or None when it must not be recorded.

    A call tied to a saved chat goes through the chat middleware, which stores
    its usage in chat_message; recording it here as well would count it twice.
    """
    source = USAGE_SOURCES.get(getattr(request.state, 'auth_type', None))
    if source and is_saved_chat_id((metadata or {}).get('chat_id')):
        return None
    return source


def usage_from_sse_line(line: bytes) -> Optional[dict]:
    """The usage object an SSE `data:` line carries, if any.

    Chat Completions put it at the top level of the final chunk (with
    `stream_options.include_usage`); the Responses API nests it in the
    `response.completed` event.
    """
    if not line:
        return None
    text = line.decode('utf-8', 'replace').strip()
    if not text.startswith('data:'):
        return None
    payload = text[5:].strip()
    if not payload or payload == '[DONE]':
        return None
    try:
        obj = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    usage = obj.get('usage')
    if not usage and isinstance(obj.get('response'), dict):
        usage = convert_responses_usage_to_chat_completions(obj['response'].get('usage')) or None
    return usage if isinstance(usage, dict) and usage else None


class UsageCollector:
    """Accumulates usage seen across a streamed response.

    Chunks may split or join SSE lines, so complete lines are scanned and the
    remainder is carried over. The last usage seen wins: later chunks carry the
    running totals.
    """

    def __init__(self) -> None:
        self.usage: Optional[dict] = None
        self._buffer = b''

    def feed(self, chunk) -> None:
        if isinstance(chunk, str):
            chunk = chunk.encode()
        *lines, self._buffer = (self._buffer + chunk).split(b'\n')
        for line in lines:
            if found := usage_from_sse_line(line):
                self.usage = found
        if len(self._buffer) > 1024 * 1024:  # a "line" this long is not an SSE event
            self._buffer = b''

    def close(self) -> None:
        if found := usage_from_sse_line(self._buffer):
            self.usage = found
        self._buffer = b''


class UsageRecorder:
    """Books one upstream call in api_usage. Every method is a no-op without a source."""

    def __init__(
        self,
        request,
        user_id: str,
        *,
        model_id: Optional[str],
        provider: Optional[str],
        endpoint: Optional[str],
        metadata: Optional[dict] = None,
    ) -> None:
        self.source = usage_source(request, metadata)
        self.user_id = user_id
        self.model_id = model_id
        self.provider = provider
        self.endpoint = endpoint
        self.started_at = time.time()

    def _latency_ms(self) -> int:
        return int((time.time() - self.started_at) * 1000)

    async def record(self, usage: Optional[dict], *, status: str = 'ok', error: Optional[str] = None) -> None:
        if not self.source:
            return
        try:
            await ApiUsage.insert(
                ApiUsageForm(
                    user_id=self.user_id,
                    source=self.source,
                    model_id=self.model_id,
                    provider=self.provider,
                    endpoint=self.endpoint,
                    status=status,
                    error=(error or None),
                    usage=usage if isinstance(usage, dict) else None,
                    latency_ms=self._latency_ms(),
                    **extract_token_counts(usage),
                )
            )
        except Exception as exc:  # insert already guards; belt and braces
            log.warning(f'usage recording failed: {exc}')

    async def failure(self, error: str) -> None:
        """Book a call that produced no tokens, so failures show next to successes."""
        await self.record(None, status='error', error=error[:500])

    def wrap(self, stream: AsyncIterator) -> AsyncIterator:
        """Pass a stream through unchanged while watching it for the final usage.

        Returned as is when this call is not recorded. Otherwise the row is
        booked when the stream ends, including when the client disconnects,
        since the provider has charged for what it produced.
        """
        return self._watch(stream) if self.source else stream

    async def _watch(self, stream: AsyncIterator) -> AsyncIterator:
        collector = UsageCollector()
        try:
            async for chunk in stream:
                try:
                    collector.feed(chunk)
                except Exception as exc:  # never break the stream over accounting
                    log.debug(f'usage scan skipped: {exc}')
                yield chunk
        finally:
            collector.close()
            task = asyncio.create_task(self.record(collector.usage))
            _pending.add(task)
            task.add_done_callback(_pending.discard)
            # Close the wrapped stream now so it releases the upstream response.
            aclose = getattr(stream, 'aclose', None)
            if aclose:
                await aclose()
