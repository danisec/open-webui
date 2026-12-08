import { describe, expect, it } from 'vitest';
import type { UserUsageBucketEntry, UserUsageResponse } from '$lib/apis/users';

import {
	cacheRate,
	currentPeriodKey,
	periodBuckets,
	sourceSplit,
	sumBuckets,
	weekStartKey
} from './usagePeriods';

const bucket = (key: string, tokens: number, extra: Partial<UserUsageBucketEntry> = {}) => ({
	key,
	start_date: 0,
	end_date: 0,
	messages: 1,
	assistant_messages: 1,
	assistant_messages_with_usage: 1,
	chats: 1,
	input_tokens: tokens,
	output_tokens: 0,
	cached_tokens: 0,
	prompt_tokens: tokens,
	total_tokens: tokens,
	...extra
});

const usageWith = (buckets: UserUsageResponse['buckets']) =>
	({ buckets }) as unknown as UserUsageResponse;

// A Wednesday, local time.
const NOW = new Date(2026, 9, 28, 15, 0, 0);

describe('period keys', () => {
	it('uses the Monday of the current week', () => {
		expect(weekStartKey('2026-10-28')).toBe('2026-10-26');
		expect(weekStartKey('2026-11-01')).toBe('2026-10-26');
		expect(currentPeriodKey('week', NOW)).toBe('2026-10-26');
	});

	it('uses the calendar month and day', () => {
		expect(currentPeriodKey('month', NOW)).toBe('2026-10');
		expect(currentPeriodKey('today', NOW)).toBe('2026-10-28');
	});
});

describe('periodBuckets', () => {
	it('returns null when the server sent no rollup', () => {
		expect(periodBuckets('today', null, NOW)).toBeNull();
		expect(periodBuckets('today', {} as UserUsageResponse, NOW)).toBeNull();
	});

	it('picks today, not the last day that had activity', () => {
		const data = usageWith({
			daily: [bucket('2026-10-20', 50), bucket('2026-10-21', 70)],
			weekly: [],
			monthly: []
		});
		const rows = periodBuckets('today', data, NOW)!;
		expect(rows).toHaveLength(1);
		expect(rows[0].key).toBe('2026-10-28');
		expect(rows[0].total_tokens).toBe(0);
	});

	it('picks the current week and month by key', () => {
		const data = usageWith({
			daily: [],
			weekly: [bucket('2026-10-19', 5), bucket('2026-10-26', 9)],
			monthly: [bucket('2026-09', 3), bucket('2026-10', 14)]
		});
		expect(periodBuckets('week', data, NOW)![0].total_tokens).toBe(9);
		expect(periodBuckets('month', data, NOW)![0].total_tokens).toBe(14);
	});

	it('sums every month for all time', () => {
		const data = usageWith({
			daily: [],
			weekly: [],
			monthly: [bucket('2026-09', 3), bucket('2026-10', 14)]
		});
		expect(sumBuckets(periodBuckets('all', data, NOW)!).total_tokens).toBe(17);
	});
});

describe('cacheRate', () => {
	it('divides cache by the prompt, which includes it', () => {
		const totals = sumBuckets([bucket('k', 100, { cached_tokens: 900, prompt_tokens: 1000 })]);
		expect(cacheRate(totals)).toBe(90);
	});

	it('never exceeds 100% and has no rate without input', () => {
		expect(cacheRate(sumBuckets([bucket('k', 10, { cached_tokens: 50 })]))).toBe(100);
		expect(cacheRate(sumBuckets([]))).toBeNull();
	});

	it('falls back to input tokens when prompt_tokens is missing', () => {
		const row = bucket('k', 400, { cached_tokens: 100 }) as Partial<UserUsageBucketEntry>;
		delete row.prompt_tokens;
		expect(cacheRate(sumBuckets([row as UserUsageBucketEntry]))).toBe(25);
	});
});

describe('sourceSplit', () => {
	const apiDay = (date: string, bySource: Record<string, number>) => ({
		date,
		requests: 0,
		input_tokens: 0,
		output_tokens: 0,
		cached_tokens: 0,
		total_tokens: 0,
		by_source: Object.fromEntries(
			Object.entries(bySource).map(([source, tokens]) => [
				source,
				{ requests: 1, total_tokens: tokens }
			])
		)
	});

	const data = {
		buckets: {
			daily: [bucket('2026-10-28', 40)],
			weekly: [bucket('2026-10-26', 90)],
			monthly: [bucket('2026-10', 200)]
		},
		api_usage: {
			daily: [
				apiDay('2026-09-30', { api: 1000, chat: 7 }),
				apiDay('2026-10-21', { api: 100 }),
				apiDay('2026-10-27', { api: 10, machine: 5, chat: 999 }),
				apiDay('2026-10-28', { api: 1 })
			]
		}
	} as unknown as UserUsageResponse;

	it('keeps only days inside the period and takes chat from the buckets', () => {
		expect(sourceSplit('week', data, NOW)).toEqual({
			api: { requests: 2, total_tokens: 11 },
			machine: { requests: 1, total_tokens: 5 },
			chat: { requests: 1, total_tokens: 90 }
		});
		expect(sourceSplit('today', data, NOW)?.api.total_tokens).toBe(1);
		expect(sourceSplit('month', data, NOW)?.api.total_tokens).toBe(111);
		expect(sourceSplit('all', data, NOW)?.api.total_tokens).toBe(1111);
	});

	it('is null when only chat was used', () => {
		const chatOnly = {
			...data,
			api_usage: { daily: [apiDay('2026-10-28', { chat: 5 })] }
		} as unknown as UserUsageResponse;
		expect(sourceSplit('today', chatOnly, NOW)).toBeNull();
		expect(sourceSplit('today', null, NOW)).toBeNull();
	});
});
