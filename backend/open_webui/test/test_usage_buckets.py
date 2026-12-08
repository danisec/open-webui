"""Tests for the Settings -> Usage period rollup, cache rate and coverage.

The pure helpers pin what is easy to get subtly wrong: ISO week and month
boundaries, cache being part of the input rather than extra, providers that
report cache reads outside the input, and zero denominators. One test runs the
query against a real (migrated, SQLite) database to pin the row filters.

Run with DATA_DIR pointing at a scratch directory: importing the app config
creates and migrates the database there.
"""

import asyncio
import time
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from open_webui.models.chat_messages import cached_token_split
from open_webui.routers.users import (
    _cache_stats,
    _coverage,
    _first_usage_timestamp,
    _messages_with_usage,
    _rollup_buckets,
    _week_start,
)

rollup = _rollup_buckets
cache_stats = _cache_stats
week_start = _week_start
messages_with_usage = _messages_with_usage
first_usage_ts = _first_usage_timestamp


def day(date, *, msgs=1, asst=1, with_usage=1, chats=1, inp=100, out=10, cached=0, prompt=None):
    return {
        'date': date,
        'messages': msgs,
        'assistant_messages': asst,
        'assistant_messages_with_usage': with_usage,
        'chats': chats,
        'input_tokens': inp,
        'output_tokens': out,
        'cached_tokens': cached,
        'prompt_tokens': inp if prompt is None else prompt,
        'tokens': inp + out,
    }


# ── weekly ───────────────────────────────────────────────────────────────────
def test_weekly_groups_monday_to_sunday():
    # 2026-10-26 is a Monday; 2026-11-01 the Sunday that closes that week.
    rows = [day('2026-10-26'), day('2026-10-28'), day('2026-11-01')]
    out = rollup(rows, 'weekly')
    assert len(out) == 1
    assert out[0]['key'] == '2026-10-26'
    assert out[0]['messages'] == 3


def test_weekly_splits_across_week_boundary():
    rows = [day('2026-11-01'), day('2026-11-02')]  # Sunday then Monday
    out = rollup(rows, 'weekly')
    assert [b['key'] for b in out] == ['2026-10-26', '2026-11-02']


def test_weekly_start_is_a_monday():
    out = rollup([day('2026-10-30')], 'weekly')
    start = datetime.strptime(out[0]['key'], '%Y-%m-%d')
    assert start.weekday() == 0


def test_week_start_helper_matches_rollup():
    d = datetime(2026, 10, 30)  # a Friday
    assert week_start(d) == datetime(2026, 10, 26)


# ── monthly ──────────────────────────────────────────────────────────────────
def test_monthly_groups_by_calendar_month():
    rows = [day('2026-09-01'), day('2026-09-30'), day('2026-10-01')]
    out = rollup(rows, 'monthly')
    assert [b['key'] for b in out] == ['2026-09', '2026-10']
    assert out[0]['messages'] == 2
    assert out[1]['messages'] == 1


def test_monthly_handles_february_leap_year():
    rows = [day('2028-02-01'), day('2028-02-29'), day('2028-03-01')]
    out = rollup(rows, 'monthly')
    assert [b['key'] for b in out] == ['2028-02', '2028-03']
    assert out[0]['messages'] == 2


def test_monthly_end_date_is_last_day_of_month():
    out = rollup([day('2026-02-10')], 'monthly')
    end = datetime.fromtimestamp(out[0]['end_date'], tz=UTC)
    assert end.strftime('%Y-%m-%d %H:%M:%S') == '2026-02-28 23:59:59'


def test_monthly_end_date_leap_february():
    out = rollup([day('2028-02-10')], 'monthly')
    end = datetime.fromtimestamp(out[0]['end_date'], tz=UTC)
    assert end.strftime('%Y-%m-%d') == '2028-02-29'


def test_bounds_follow_the_user_timezone():
    """Day keys are computed in the user's timezone, so the bounds must be too."""
    tz = ZoneInfo('Asia/Jakarta')  # UTC+7
    out = rollup([day('2026-10-26')], 'daily', tz)
    start = datetime.fromtimestamp(out[0]['start_date'], tz=tz)
    end = datetime.fromtimestamp(out[0]['end_date'], tz=tz)
    assert start.strftime('%Y-%m-%d %H:%M:%S') == '2026-10-26 00:00:00'
    assert end.strftime('%Y-%m-%d %H:%M:%S') == '2026-10-26 23:59:59'


def test_bounds_survive_a_dst_change():
    # Europe/Berlin leaves summer time on 2026-10-25, a 25-hour day.
    tz = ZoneInfo('Europe/Berlin')
    out = rollup([day('2026-10-25')], 'daily', tz)
    assert out[0]['end_date'] - out[0]['start_date'] + 1 == 25 * 3600


# ── aggregation maths ────────────────────────────────────────────────────────
def test_totals_sum_across_days():
    rows = [day('2026-10-26', inp=100, out=10), day('2026-10-27', inp=200, out=20)]
    out = rollup(rows, 'weekly')
    assert out[0]['input_tokens'] == 300
    assert out[0]['output_tokens'] == 30
    assert out[0]['total_tokens'] == 330


def test_total_equals_input_plus_output_per_bucket():
    rows = [day('2026-10-26', inp=7, out=3, cached=5)]
    out = rollup(rows, 'daily')
    assert out[0]['total_tokens'] == out[0]['input_tokens'] + out[0]['output_tokens']


def test_cached_is_not_added_to_total():
    """Cached tokens are a subset of input; adding them would double count."""
    rows = [day('2026-10-26', inp=1000, out=100, cached=800)]
    out = rollup(rows, 'daily')
    assert out[0]['total_tokens'] == 1100
    assert out[0]['cached_tokens'] == 800


def test_daily_granularity_is_identity():
    """Daily keeps one bucket per day, in the same normalised shape as week/month."""
    rows = [day('2026-10-26'), day('2026-10-27')]
    out = rollup(rows, 'daily')
    assert [b['key'] for b in out] == ['2026-10-26', '2026-10-27']
    assert all('total_tokens' in b for b in out)


def test_buckets_are_sorted():
    rows = [day('2026-11-02'), day('2026-10-26'), day('2026-10-28')]
    out = rollup(rows, 'weekly')
    keys = [b['key'] for b in out]
    assert keys == sorted(keys)


def test_unknown_granularity_raises():
    with pytest.raises(ValueError):
        rollup([day('2026-10-26')], 'yearly')


def test_empty_input_returns_empty():
    assert rollup([], 'weekly') == []
    assert rollup([], 'monthly') == []


# ── cache stats ──────────────────────────────────────────────────────────────
def test_cache_ratio_basic():
    rows = [day('2026-10-26', inp=1000, cached=250)]
    out = cache_stats(rows)
    assert out['hit_ratio'] == 25.0
    assert out['tokens_saved'] == 250


def test_cache_ratio_sums_across_days():
    rows = [day('2026-10-26', inp=1000, cached=500), day('2026-10-27', inp=1000, cached=500)]
    assert cache_stats(rows)['hit_ratio'] == 50.0


def test_cache_ratio_zero_input_does_not_divide():
    rows = [day('2026-10-26', inp=0, out=50, cached=0)]
    out = cache_stats(rows)
    assert out['hit_ratio'] == 0
    assert out['input_tokens'] == 0


def test_cache_ratio_empty_rows():
    assert cache_stats([])['hit_ratio'] == 0


def test_cache_ratio_uses_prompt_including_cache():
    # Anthropic-style day: 100 fresh input tokens, 900 read from cache.
    rows = [day('2026-10-26', inp=100, cached=900, prompt=1000)]
    out = cache_stats(rows)
    assert out['hit_ratio'] == 90.0
    assert out['input_tokens'] == 1000


def test_cache_ratio_never_exceeds_100():
    rows = [day('2026-10-26', inp=100, cached=500, prompt=100)]
    assert cache_stats(rows)['hit_ratio'] == 100.0


def test_rows_without_prompt_fall_back_to_input():
    row = day('2026-10-26', inp=1000, cached=250)
    del row['prompt_tokens']
    assert cache_stats([row])['hit_ratio'] == 25.0


# ── per-message cache split ──────────────────────────────────────────────────
def test_split_openai_cache_is_inside_prompt():
    usage = {'input_tokens': 1000, 'prompt_tokens': 1000, 'prompt_tokens_details': {'cached_tokens': 800}}
    assert cached_token_split(usage) == (800, 1000)


def test_split_anthropic_cache_is_outside_input():
    usage = {'input_tokens': 50, 'output_tokens': 10, 'cache_read_input_tokens': 900, 'cache_creation_input_tokens': 50}
    assert cached_token_split(usage) == (900, 1000)


def test_split_proxy_sending_prompt_and_cache_read_counts_cache_once():
    # LiteLLM-style: prompt_tokens already include the cache read it also reports.
    usage = {'input_tokens': 1000, 'prompt_tokens': 1000, 'cache_read_input_tokens': 600}
    assert cached_token_split(usage) == (600, 1000)


def test_split_flat_cached_tokens_key():
    assert cached_token_split({'input_tokens': 400, 'cached_tokens': 100}) == (100, 400)


def test_split_clamps_and_ignores_junk():
    assert cached_token_split({'input_tokens': 10, 'cached_tokens': 50}) == (10, 10)
    assert cached_token_split({'input_tokens': 'x', 'cached_tokens': -3}) == (0, 0)
    assert cached_token_split(None) == (0, 0)


# ── coverage ─────────────────────────────────────────────────────────────────
def test_messages_with_usage_sums():
    rows = [day('2026-10-26', with_usage=3), day('2026-10-27', with_usage=2)]
    assert messages_with_usage(rows) == 5


def test_first_usage_timestamp_is_earliest_day_with_usage():
    rows = [day('2026-10-26', with_usage=0), day('2026-10-27', with_usage=2)]
    ts = first_usage_ts(rows)
    assert datetime.fromtimestamp(ts, tz=UTC).strftime('%Y-%m-%d') == '2026-10-27'


def test_first_usage_timestamp_none_when_no_usage():
    rows = [day('2026-10-26', with_usage=0)]
    assert first_usage_ts(rows) is None


def test_coverage_ratio_reflects_real_share():
    rows = [
        day('2026-10-26', asst=10, with_usage=1),
        day('2026-10-27', asst=10, with_usage=2),
    ]
    out = _coverage(rows)
    assert out['assistant_messages_with_usage'] == 3
    assert out['assistant_messages'] == 20
    assert out['coverage_ratio'] == 15.0


def test_coverage_without_replies_does_not_divide():
    assert _coverage([day('2026-10-26', asst=0, with_usage=0)])['coverage_ratio'] == 0


def test_tokens_are_zero_when_no_row_has_usage():
    rows = [day('2026-10-26', with_usage=0, inp=0, out=0)]
    assert sum(r['input_tokens'] for r in rows) == 0
    assert cache_stats(rows)['hit_ratio'] == 0


# ── the query, against a migrated database ───────────────────────────────────
def test_usage_buckets_query_filters_rows():
    """Legacy `null` usage is not coverage, created_at = 0 rows are skipped."""
    import open_webui.config  # noqa: F401  (creates and migrates the database)
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.chat_messages import ChatMessage, ChatMessages

    user_id = f'usage-test-{uuid.uuid4().hex}'
    chat_id = f'chat-{uuid.uuid4().hex}'
    now = int(time.time())

    def message(role, usage, created_at):
        return ChatMessage(
            id=f'{chat_id}-{uuid.uuid4().hex}',
            chat_id=chat_id,
            user_id=user_id,
            role=role,
            usage=usage,
            created_at=created_at,
            updated_at=created_at,
        )

    async def run():
        async with get_async_db_context() as db:
            db.add_all(
                [
                    message('user', None, now),
                    message('assistant', None, now),  # stored as JSON null
                    message(
                        'assistant',
                        {'input_tokens': 100, 'output_tokens': 10, 'cache_read_input_tokens': 300},
                        now,
                    ),
                    message(
                        'assistant',
                        {'input_tokens': 200, 'prompt_tokens': 200, 'prompt_tokens_details': {'cached_tokens': 50}},
                        now,
                    ),
                    message('assistant', {'input_tokens': 999, 'output_tokens': 999}, 0),
                ]
            )
            await db.commit()
        return await ChatMessages.get_user_usage_buckets(user_id, now - 86400, now + 60)

    rows = asyncio.run(run())
    assert sum(r['messages'] for r in rows) == 4
    assert sum(r['assistant_messages'] for r in rows) == 3
    assert sum(r['assistant_messages_with_usage'] for r in rows) == 2
    assert sum(r['input_tokens'] for r in rows) == 300
    assert sum(r['output_tokens'] for r in rows) == 10
    assert sum(r['cached_tokens'] for r in rows) == 350
    assert sum(r['prompt_tokens'] for r in rows) == 600
    assert cache_stats(rows)['hit_ratio'] == round(350 / 600 * 100, 1)
