"""Recording of token usage for every completed upstream model call.

WHY THIS EXISTS
`Settings -> Usage` read only `chat_message`, which is written by the chat
middleware. A request through the OpenAI-compatible API (`/api/chat/completions`
with an Open WebUI API key) never reaches that middleware, so it left no record
at all -- measured: one such request returned `total_tokens: 3503` and changed
zero rows in every table.

The consequence was that the panel under-reported real spend by however much
the API key was used, and no amount of SQL could recover it because the data was
never written.

DESIGN NOTES

* One row per call, not per chat. An API client has no chat, so `chat_message`
  could never hold this: its `chat_id` is a foreign key into `chat`.
* `source` says how the call arrived: 'api' (an Open WebUI API key), 'machine'
  (a program on a machine, through its tunnel) or 'chat'. Live chat traffic is
  NOT written here -- it already lands in `chat_message` and would be counted
  twice; the 'chat' rows are the migration's one-time backfill of that history.
* Cached tokens are stored separately and never added to `total_tokens`. They
  are clamped to the prompt the model read (see `cached_token_split`).
* Recording must never break the response. Every write is wrapped so a database
  problem degrades to a log line, not a failed completion.
"""

import logging
import time
from typing import Optional
from uuid import uuid4

from open_webui.internal.db import Base, get_async_db_context
from open_webui.models.chat_messages import cached_token_split
from pydantic import BaseModel, ConfigDict
from sqlalchemy import JSON, BigInteger, Column, Index, Integer, Text, func, select
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)


####################
# DB Schema
####################


class ApiUsageRow(Base):
    __tablename__ = 'api_usage'

    id = Column(Text, primary_key=True)
    user_id = Column(Text, nullable=False)
    # 'chat' for the UI path, 'api' for an API key.
    source = Column(Text, nullable=False, default='api')
    model_id = Column(Text, nullable=True)
    provider = Column(Text, nullable=True)
    endpoint = Column(Text, nullable=True)
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    cached_tokens = Column(Integer, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)
    status = Column(Text, nullable=False, default='ok')
    error = Column(Text, nullable=True)
    usage = Column(JSON, nullable=True)
    created_at = Column(BigInteger, nullable=False)
    latency_ms = Column(Integer, nullable=True)

    __table_args__ = (
        Index('ix_api_usage_user_created', 'user_id', 'created_at'),
        Index('ix_api_usage_created', 'created_at'),
        Index('ix_api_usage_source', 'source'),
    )


####################
# Pydantic Models
####################


class ApiUsageForm(BaseModel):
    user_id: str
    source: str = 'api'
    model_id: Optional[str] = None
    provider: Optional[str] = None
    endpoint: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    status: str = 'ok'
    error: Optional[str] = None
    usage: Optional[dict] = None
    latency_ms: Optional[int] = None


class ApiUsageModel(ApiUsageForm):
    model_config = ConfigDict(from_attributes=True)

    id: str
    created_at: int


####################
# Token extraction
####################


def extract_token_counts(usage: Optional[dict]) -> dict:
    """Pull input/output/cached/total out of a provider usage object.

    Providers disagree on key names, and the same provider can send different
    shapes for streaming and non-streaming. All known spellings are read here so
    a caller never has to care which one arrived.

    Cached tokens follow `cached_token_split`, the same rule the chat panel
    uses, so a provider that reports cache reads outside the input cannot make
    the cache figure larger than the prompt.
    """
    if not isinstance(usage, dict):
        return {'input_tokens': 0, 'output_tokens': 0, 'cached_tokens': 0, 'total_tokens': 0}

    def as_int(*values) -> int:
        for value in values:
            if value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
        return 0

    input_tokens = as_int(usage.get('input_tokens'), usage.get('prompt_tokens'))
    output_tokens = as_int(usage.get('output_tokens'), usage.get('completion_tokens'))

    cached_tokens, _prompt = cached_token_split(usage)

    total_tokens = as_int(usage.get('total_tokens'))
    # Some providers omit total. Deriving it keeps the column trustworthy, and
    # matches how the rest of the app treats it (input + output, cache included
    # in input already).
    if not total_tokens:
        total_tokens = input_tokens + output_tokens

    return {
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'cached_tokens': cached_tokens,
        'total_tokens': total_tokens,
    }


####################
# Table operations
####################


class ApiUsageTable:
    async def insert(
        self,
        form: ApiUsageForm,
        db: Optional[AsyncSession] = None,
    ) -> Optional[ApiUsageModel]:
        """Record one call. Returns None on failure instead of raising.

        Usage accounting is diagnostic, not part of the response contract. A
        failed insert must not turn a successful completion into a 500.
        """
        async with get_async_db_context(db) as db:
            try:
                row = ApiUsageRow(
                    id=str(uuid4()),
                    created_at=int(time.time()),
                    **form.model_dump(exclude={'usage'}),
                    usage=form.usage,
                )
                db.add(row)
                await db.commit()
                await db.refresh(row)
                return ApiUsageModel.model_validate(row)
            except Exception as exc:
                log.warning(f'failed to record api usage: {exc}')
                try:
                    await db.rollback()
                except Exception:
                    pass
                return None

    async def get_user_daily(
        self,
        user_id: str,
        start_date: int,
        end_date: int,
        timezone: str = 'UTC',
        db: Optional[AsyncSession] = None,
    ) -> list[dict]:
        """Per-day totals, split by source.

        Grouping happens in Python rather than SQL because the day boundary has
        to follow the user's timezone, and SQLite's date functions only do UTC.
        The row count per user is small enough (one row per call) that this is
        cheaper than a join against a timezone table.
        """
        from datetime import datetime
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            tz = ZoneInfo(timezone or 'UTC')
        except (ZoneInfoNotFoundError, ValueError):
            tz = ZoneInfo('UTC')

        async with get_async_db_context(db) as db:
            result = await db.execute(
                select(
                    ApiUsageRow.created_at,
                    ApiUsageRow.source,
                    ApiUsageRow.input_tokens,
                    ApiUsageRow.output_tokens,
                    ApiUsageRow.cached_tokens,
                    ApiUsageRow.total_tokens,
                ).filter(
                    ApiUsageRow.user_id == user_id,
                    ApiUsageRow.created_at >= start_date,
                    ApiUsageRow.created_at <= end_date,
                )
            )
            rows = result.all()

        days: dict[str, dict] = {}
        for row in rows:
            key = datetime.fromtimestamp(row.created_at, tz=tz).strftime('%Y-%m-%d')
            entry = days.setdefault(
                key,
                {
                    'date': key,
                    'requests': 0,
                    'input_tokens': 0,
                    'output_tokens': 0,
                    'cached_tokens': 0,
                    'total_tokens': 0,
                    'by_source': {},
                },
            )
            entry['requests'] += 1
            entry['input_tokens'] += int(row.input_tokens or 0)
            entry['output_tokens'] += int(row.output_tokens or 0)
            entry['cached_tokens'] += int(row.cached_tokens or 0)
            entry['total_tokens'] += int(row.total_tokens or 0)

            src = entry['by_source'].setdefault(row.source or 'api', {'requests': 0, 'total_tokens': 0})
            src['requests'] += 1
            src['total_tokens'] += int(row.total_tokens or 0)

        return [days[key] for key in sorted(days)]

    async def get_user_totals(
        self,
        user_id: str,
        start_date: Optional[int] = None,
        end_date: Optional[int] = None,
        db: Optional[AsyncSession] = None,
    ) -> dict:
        """Lifetime or windowed totals, with the chat/api split."""
        async with get_async_db_context(db) as db:
            stmt = select(
                ApiUsageRow.source,
                func.count(ApiUsageRow.id).label('requests'),
                func.coalesce(func.sum(ApiUsageRow.input_tokens), 0).label('input_tokens'),
                func.coalesce(func.sum(ApiUsageRow.output_tokens), 0).label('output_tokens'),
                func.coalesce(func.sum(ApiUsageRow.cached_tokens), 0).label('cached_tokens'),
                func.coalesce(func.sum(ApiUsageRow.total_tokens), 0).label('total_tokens'),
            ).filter(ApiUsageRow.user_id == user_id)
            if start_date:
                stmt = stmt.filter(ApiUsageRow.created_at >= start_date)
            if end_date:
                stmt = stmt.filter(ApiUsageRow.created_at <= end_date)

            result = await db.execute(stmt.group_by(ApiUsageRow.source))
            rows = result.all()

        totals = {
            'requests': 0,
            'input_tokens': 0,
            'output_tokens': 0,
            'cached_tokens': 0,
            'total_tokens': 0,
            'by_source': {},
        }
        for row in rows:
            totals['requests'] += int(row.requests or 0)
            totals['input_tokens'] += int(row.input_tokens or 0)
            totals['output_tokens'] += int(row.output_tokens or 0)
            totals['cached_tokens'] += int(row.cached_tokens or 0)
            totals['total_tokens'] += int(row.total_tokens or 0)
            totals['by_source'][row.source or 'api'] = {
                'requests': int(row.requests or 0),
                'input_tokens': int(row.input_tokens or 0),
                'output_tokens': int(row.output_tokens or 0),
                'cached_tokens': int(row.cached_tokens or 0),
                'total_tokens': int(row.total_tokens or 0),
            }
        return totals


ApiUsage = ApiUsageTable()
