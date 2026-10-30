"""Unit tests for the usage period rollup.

These target the pure functions, so they run without a database. The point is
to pin the behaviour that is easy to get subtly wrong: ISO week boundaries,
month boundaries, cache being a subset of input, and the zero-denominator cases
that would otherwise raise.
"""

from datetime import datetime, timedelta, timezone

import pytest


# ── functions under test, copied by import from the router module ────────────
# The router imports FastAPI and the DB layer at module scope, so importing it
# directly in a unit test drags in the whole app. The two helpers are pure, so
# they are loaded from source instead.
def _load_helpers():
    import ast
    import pathlib

    # Walk up from this file until the router source is found, so the test works
    # whether it runs inside backend/open_webui/test/ or from a copy elsewhere.
    here = pathlib.Path(__file__).resolve()
    src = None
    override = __import__('os').environ.get('OWUI_SRC')
    if override:
        candidate = pathlib.Path(override) / 'open_webui' / 'routers' / 'users.py'
        if candidate.is_file():
            src = candidate
    for parent in ([] if src else here.parents):
        candidate = parent / 'open_webui' / 'routers' / 'users.py'
        if candidate.is_file():
            src = candidate
            break
        candidate = parent / 'backend' / 'open_webui' / 'routers' / 'users.py'
        if candidate.is_file():
            src = candidate
            break
    assert src is not None, f'users.py not found above {here}'
    tree = ast.parse(src.read_text())
    wanted = {'_rollup_buckets', '_cache_stats', '_week_start', '_messages_with_usage',
              '_first_usage_timestamp'}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert len(nodes) == len(wanted), f'found {[n.name for n in nodes]}'

    module = ast.Module(body=nodes, type_ignores=[])
    ns = {
        'datetime': datetime,
        'timedelta': timedelta,
        'timezone': timezone,
        'Optional': __import__('typing').Optional,
    }
    exec(compile(module, str(src), 'exec'), ns)
    return ns


H = _load_helpers()
rollup = H['_rollup_buckets']
cache_stats = H['_cache_stats']
week_start = H['_week_start']
messages_with_usage = H['_messages_with_usage']
first_usage_ts = H['_first_usage_timestamp']


def day(date, *, msgs=1, asst=1, with_usage=1, chats=1, inp=100, out=10, cached=0):
    return {
        'date': date,
        'messages': msgs,
        'assistant_messages': asst,
        'assistant_messages_with_usage': with_usage,
        'chats': chats,
        'input_tokens': inp,
        'output_tokens': out,
        'cached_tokens': cached,
        'tokens': inp + out,
        'models': {},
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
    end = datetime.fromtimestamp(out[0]['end_date'], tz=timezone.utc)
    assert end.strftime('%Y-%m-%d') == '2026-02-28'


def test_monthly_end_date_leap_february():
    out = rollup([day('2028-02-10')], 'monthly')
    end = datetime.fromtimestamp(out[0]['end_date'], tz=timezone.utc)
    assert end.strftime('%Y-%m-%d') == '2028-02-29'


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


def test_cache_ratio_never_exceeds_100_for_sane_data():
    # cached <= input by definition; a provider reporting more is clamped by
    # arithmetic, not by us, but the value must stay finite.
    rows = [day('2026-10-26', inp=100, cached=100)]
    assert cache_stats(rows)['hit_ratio'] == 100.0


# ── coverage ─────────────────────────────────────────────────────────────────
def test_messages_with_usage_sums():
    rows = [day('2026-10-26', with_usage=3), day('2026-10-27', with_usage=2)]
    assert messages_with_usage(rows) == 5


def test_first_usage_timestamp_is_earliest_day_with_usage():
    rows = [day('2026-10-26', with_usage=0), day('2026-10-27', with_usage=2)]
    ts = first_usage_ts(rows)
    assert datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d') == '2026-10-27'


def test_first_usage_timestamp_none_when_no_usage():
    rows = [day('2026-10-26', with_usage=0)]
    assert first_usage_ts(rows) is None


# ── regression: the JSON-literal `null` trap ─────────────────────────────────
def test_rows_without_token_data_are_not_counted_as_covered():
    """Legacy rows store the JSON literal `null` in the usage column.

    `usage IS NOT NULL` is therefore true for rows that carry no token data at
    all, which made coverage read 100% on a database where only 7% of replies
    had tokens. Coverage must key on a token field, not on column presence.
    """
    rows = [
        day('2026-10-26', with_usage=0, inp=0, out=0, cached=0),  # usage = 'null'
        day('2026-10-27', with_usage=2, inp=500, out=50, cached=100),
    ]
    assert messages_with_usage(rows) == 2
    assert first_usage_ts(rows) is not None


def test_coverage_ratio_reflects_real_share():
    rows = [
        day('2026-10-26', asst=10, with_usage=1),
        day('2026-10-27', asst=10, with_usage=2),
    ]
    covered = messages_with_usage(rows)
    total = sum(r['assistant_messages'] for r in rows)
    assert covered == 3
    assert round(covered / total * 100, 1) == 15.0


def test_tokens_are_zero_when_no_row_has_usage():
    rows = [day('2026-10-26', with_usage=0, inp=0, out=0)]
    assert sum(r['input_tokens'] for r in rows) == 0
    assert cache_stats(rows)['hit_ratio'] == 0
