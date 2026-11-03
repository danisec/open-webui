import { describe, it, expect } from 'vitest';
import type { UserUsageBucketEntry } from '$lib/apis/users';

/**
 * These mirror the helpers in Settings/Usage.svelte. They are copied rather than
 * imported because the component does not export them; the point of this test is
 * to pin the *selection rule* (pick the window that contains now), which is the
 * part that was wrong. If the component logic changes, this test must change
 * with it.
 */

const weekStart = (dateString: string) => {
	const date = new Date(`${dateString}T00:00:00`);
	const daysSinceMonday = (date.getDay() + 6) % 7;
	date.setDate(date.getDate() - daysSinceMonday);
	const month = `${date.getMonth() + 1}`.padStart(2, '0');
	const day = `${date.getDate()}`.padStart(2, '0');
	return `${date.getFullYear()}-${month}-${day}`;
};

const toDateKey = (date: Date) => {
	const month = `${date.getMonth() + 1}`.padStart(2, '0');
	const day = `${date.getDate()}`.padStart(2, '0');
	return `${date.getFullYear()}-${month}-${day}`;
};

const bucket = (key: string, start: number, end: number, tokens: number): UserUsageBucketEntry => ({
	key,
	start_date: start,
	end_date: end,
	messages: 1,
	assistant_messages: 1,
	assistant_messages_with_usage: 1,
	chats: 1,
	input_tokens: tokens,
	output_tokens: 0,
	cached_tokens: 0,
	total_tokens: tokens
});

const pick = (rows: UserUsageBucketEntry[], now: number) =>
	rows.find((row) => now >= row.start_date && now <= row.end_date) ?? null;

describe('usage period selection', () => {
	// 2026-11-03 04:48 UTC == 11:48 Asia/Jakarta
	const now = Math.floor(Date.UTC(2026, 10, 3, 4, 48) / 1000);

	it('picks the day that contains now, not the last row with activity', () => {
		// The server omits empty days, so the last row can be older than today.
		const rows = [
			bucket('2026-10-30', Math.floor(Date.UTC(2026, 9, 30) / 1000), Math.floor(Date.UTC(2026, 9, 30) / 1000) + 86399, 100),
			bucket('2026-10-31', Math.floor(Date.UTC(2026, 9, 31) / 1000), Math.floor(Date.UTC(2026, 9, 31) / 1000) + 86399, 200),
			bucket('2026-11-03', Math.floor(Date.UTC(2026, 10, 3) / 1000), Math.floor(Date.UTC(2026, 10, 3) / 1000) + 86399, 300)
		];
		expect(pick(rows, now)?.key).toBe('2026-11-03');
		expect(pick(rows, now)?.total_tokens).toBe(300);
	});

	it('returns null (not yesterday) when today has no row', () => {
		const rows = [
			bucket('2026-10-30', Math.floor(Date.UTC(2026, 9, 30) / 1000), Math.floor(Date.UTC(2026, 9, 30) / 1000) + 86399, 100),
			bucket('2026-10-31', Math.floor(Date.UTC(2026, 9, 31) / 1000), Math.floor(Date.UTC(2026, 9, 31) / 1000) + 86399, 200)
		];
		// slice(-1) would have returned 2026-10-31 here, showing yesterday as "Today".
		expect(pick(rows, now)).toBeNull();
	});

	it('selects the current week window', () => {
		const weekStartTs = Math.floor(Date.UTC(2026, 10, 2) / 1000); // Monday 2026-11-02
		const rows = [
			bucket('2026-10-26', weekStartTs - 604800, weekStartTs - 1, 400),
			bucket('2026-11-02', weekStartTs, weekStartTs + 604800 - 1, 500)
		];
		expect(pick(rows, now)?.key).toBe('2026-11-02');
		expect(pick(rows, now)?.total_tokens).toBe(500);
	});

	it('selects the current month window', () => {
		const monthStartTs = Math.floor(Date.UTC(2026, 10, 1) / 1000);
		const rows = [
			bucket('2026-10', monthStartTs - 2678400, monthStartTs - 1, 900),
			bucket('2026-11', monthStartTs, monthStartTs + 2592000, 700)
		];
		expect(pick(rows, now)?.key).toBe('2026-11');
		expect(pick(rows, now)?.total_tokens).toBe(700);
	});

	it('currentPeriodKey matches the weekStart helper used by the heatmap', () => {
		// 2026-11-03 is a Tuesday; the week starts Monday 2026-11-02.
		expect(weekStart('2026-11-03')).toBe('2026-11-02');
		expect(weekStart('2026-11-02')).toBe('2026-11-02');
		expect(weekStart('2026-11-08')).toBe('2026-11-02'); // Sunday belongs to the same week
		expect(weekStart('2026-11-09')).toBe('2026-11-09');
		expect(toDateKey(new Date(2026, 10, 3))).toBe('2026-11-03');
		expect(toDateKey(new Date(2026, 0, 9))).toBe('2026-01-09');
	});
});
