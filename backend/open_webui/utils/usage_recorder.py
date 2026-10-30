"""Shared helper for recording API usage from the proxy paths.

Kept in its own module so both the chat-completions route and the responses
route can call it without importing each other, and so the streaming and
non-streaming paths share exactly one implementation of the extraction rules.

The cardinal rule here: recording must never affect the response. Every entry
point swallows its own errors and logs them, because losing a usage row is a
reporting gap while losing the completion is a broken product.
"""

import logging
import time
from typing import Optional

from open_webui.models.api_usage import ApiUsage, ApiUsageForm, extract_token_counts

log = logging.getLogger(__name__)


async def record_usage(
    user_id: str,
    source: str,
    model_id: Optional[str],
    usage: Optional[dict],
    *,
    provider: Optional[str] = None,
    endpoint: Optional[str] = None,
    status: str = 'ok',
    error: Optional[str] = None,
    latency_ms: Optional[int] = None,
) -> None:
    """Record one completed call. Safe to call with an empty usage object."""
    counts = extract_token_counts(usage)
    form = ApiUsageForm(
        user_id=user_id,
        source=source,
        model_id=model_id,
        provider=provider,
        endpoint=endpoint,
        status=status,
        error=(error or None),
        usage=usage if isinstance(usage, dict) else None,
        latency_ms=latency_ms,
        **counts,
    )
    try:
        await ApiUsage.insert(form)
    except Exception as exc:  # insert already guards; belt and braces
        log.warning(f'usage recording failed: {exc}')


async def record_failure(
    user_id: str,
    source: str,
    model_id: Optional[str],
    error: str,
    *,
    provider: Optional[str] = None,
    endpoint: Optional[str] = None,
    latency_ms: Optional[int] = None,
) -> None:
    """Record a call that produced no tokens, so failures are visible too."""
    await record_usage(
        user_id,
        source,
        model_id,
        None,
        provider=provider,
        endpoint=endpoint,
        status='error',
        error=error,
        latency_ms=latency_ms,
    )


def usage_from_sse_line(line: bytes) -> Optional[dict]:
    """Extract a usage object from one SSE `data:` line, if it carries one.

    Providers that support `stream_options.include_usage` send a final chunk
    whose `usage` holds the totals. Everything else is ignored.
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
        import json

        obj = json.loads(payload)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    usage = obj.get('usage')
    return usage if isinstance(usage, dict) and usage else None


class UsageCollector:
    """Accumulates usage seen across a streamed response.

    A provider may send usage once at the end, several times, or not at all.
    The last non-empty usage wins because later chunks carry the running totals;
    if none arrives the collector stays empty and nothing is recorded.
    """

    def __init__(self) -> None:
        self.usage: Optional[dict] = None
        self.started_at = time.time()

    def feed(self, chunk: bytes) -> None:
        # A chunk can hold several SSE lines; scan each.
        for line in chunk.split(b'\n'):
            found = usage_from_sse_line(line)
            if found:
                self.usage = found

    def latency_ms(self) -> int:
        return int((time.time() - self.started_at) * 1000)
