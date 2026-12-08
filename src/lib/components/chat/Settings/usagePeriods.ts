import type { UserUsageBucketEntry, UserUsageResponse } from '$lib/apis/users';

export type PeriodKey = 'today' | 'week' | 'month' | 'all';

export type PeriodTotals = {
	messages: number;
	input_tokens: number;
	output_tokens: number;
	cached_tokens: number;
	prompt_tokens: number;
	total_tokens: number;
};

export const toDateKey = (date: Date) => {
	const month = `${date.getMonth() + 1}`.padStart(2, '0');
	const day = `${date.getDate()}`.padStart(2, '0');
	return `${date.getFullYear()}-${month}-${day}`;
};

/** Monday of the ISO week holding `dateKey`, as YYYY-MM-DD. */
export const weekStartKey = (dateKey: string) => {
	const date = new Date(`${dateKey}T00:00:00`);
	date.setDate(date.getDate() - ((date.getDay() + 6) % 7));
	return toDateKey(date);
};

/** Key of the bucket the user is in right now: the same key shape the server rolls up to. */
export const currentPeriodKey = (period: PeriodKey, now: Date = new Date()) => {
	if (period === 'month') return toDateKey(now).slice(0, 7);
	if (period === 'week') return weekStartKey(toDateKey(now));
	return toDateKey(now);
};

export const emptyBucket = (key: string): UserUsageBucketEntry => ({
	key,
	start_date: 0,
	end_date: 0,
	messages: 0,
	assistant_messages: 0,
	assistant_messages_with_usage: 0,
	chats: 0,
	input_tokens: 0,
	output_tokens: 0,
	cached_tokens: 0,
	prompt_tokens: 0,
	total_tokens: 0
});

/**
 * Buckets the selected period covers, or null when the server predates the rollup
 * (so the panel hides the cards instead of showing zeros that look measured).
 *
 * The bucket is picked by the key of the period that contains now, not by the last
 * row: the server omits idle days, so the last row is the last day with activity, and
 * "Today" would otherwise relabel an old day after a break.
 */
export const periodBuckets = (
	period: PeriodKey,
	data: UserUsageResponse | null,
	now: Date = new Date()
): UserUsageBucketEntry[] | null => {
	const buckets = data?.buckets;
	if (!buckets) return null;
	if (period === 'all') return buckets.monthly ?? [];

	const rows =
		(period === 'today' ? buckets.daily : period === 'week' ? buckets.weekly : buckets.monthly) ??
		[];
	const key = currentPeriodKey(period, now);
	return [rows.find((row) => row.key === key) ?? emptyBucket(key)];
};

export const sumBuckets = (rows: UserUsageBucketEntry[]): PeriodTotals => {
	const totals: PeriodTotals = {
		messages: 0,
		input_tokens: 0,
		output_tokens: 0,
		cached_tokens: 0,
		prompt_tokens: 0,
		total_tokens: 0
	};
	for (const row of rows) {
		totals.messages += row.messages ?? 0;
		totals.input_tokens += row.input_tokens ?? 0;
		totals.output_tokens += row.output_tokens ?? 0;
		totals.cached_tokens += row.cached_tokens ?? 0;
		// Older servers send no prompt_tokens; their input already includes the cache.
		totals.prompt_tokens += row.prompt_tokens ?? row.input_tokens ?? 0;
		totals.total_tokens += row.total_tokens ?? 0;
	}
	return totals;
};

/** Cache hit rate in percent for these totals, capped at 100, or null without input. */
export const cacheRate = (totals: PeriodTotals): number | null => {
	if (!totals.prompt_tokens) return null;
	const rate = (Math.min(totals.cached_tokens, totals.prompt_tokens) / totals.prompt_tokens) * 100;
	return Math.round(rate * 10) / 10;
};

export type SourceTotals = Record<string, { requests: number; total_tokens: number }>;

const inPeriod = (dateKey: string, period: PeriodKey, now: Date) => {
	if (period === 'all') return true;
	if (period === 'week') return weekStartKey(dateKey) === currentPeriodKey('week', now);
	if (period === 'month') return dateKey.slice(0, 7) === currentPeriodKey('month', now);
	return dateKey === currentPeriodKey('today', now);
};

/**
 * Tokens and requests per entry point for the selected period, or null when only chat was used.
 *
 * Chat comes from the period buckets (chat_message, live). The api_usage table's own
 * 'chat' rows are a one-time backfill, so they are skipped rather than shown as a
 * chat figure that stops growing after the upgrade.
 */
export const sourceSplit = (
	period: PeriodKey,
	data: UserUsageResponse | null,
	now: Date = new Date()
): SourceTotals | null => {
	const totals: SourceTotals = {};
	for (const row of data?.api_usage?.daily ?? []) {
		if (!inPeriod(row.date, period, now)) continue;
		for (const [source, value] of Object.entries(row.by_source ?? {})) {
			if (source === 'chat') continue;
			const entry = (totals[source] ??= { requests: 0, total_tokens: 0 });
			entry.requests += value.requests ?? 0;
			entry.total_tokens += value.total_tokens ?? 0;
		}
	}
	if (!Object.keys(totals).length) return null;

	const chat = periodBuckets(period, data, now);
	if (chat) {
		totals.chat = {
			requests: chat.reduce((sum, row) => sum + (row.assistant_messages ?? 0), 0),
			total_tokens: sumBuckets(chat).total_tokens
		};
	}
	return totals;
};
