type AudioQueueEvent = 'stop' | 'empty-queue' | 'id-change' | 'error';

interface AudioQueueStopDetail {
	event: AudioQueueEvent;
	id: string | null;
}

const SILENT_WAV =
	'data:audio/wav;base64,UklGRsQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YaAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA';

export type OnStoppedCallback = (detail: AudioQueueStopDetail) => void;

export class AudioQueue {
	private audio: HTMLAudioElement;
	private queue: string[] = [];
	private current: string | null = null;
	private waiting = false;
	private producerDone = false;
	private waitTimer: ReturnType<typeof setTimeout> | null = null;
	/** How many chunks have been played out of this queue so far. */
	private playedCount = 0;
	private readonly _onEnded = () => this.next();
	private readonly _onGesture = () => this.#unlock();

	id: string | null = null;
	onStopped: OnStoppedCallback | null = null;
	/** Called with the queue position (0-based) each time a chunk starts playing. */
	onChunkStarted: ((position: number) => void) | null = null;

	/**
	 * Chunks buffered before playback starts, so a slow producer cannot starve the player.
	 * 1 is enough because synthesis runs ~3x faster than playback (RTF ~0.3): the buffer
	 * refills well before the first chunk finishes, and waiting for 2 would only add
	 * ~1.6s to time-to-first-audio.
	 */
	minBuffer = 1;
	/**
	 * How long to wait for the next chunk after playback ran dry (ms). Chunks are
	 * streamed in as they are synthesized, so a stalled producer shows up as silence
	 * mid-message; 15s rides out a slow synthesis call without leaving the user hanging.
	 */
	maxWait = 15000;

	constructor(
		audioElement: HTMLAudioElement,
		private isAutoPlaybackEnabled: () => boolean
	) {
		this.audio = audioElement;
		this.audio.addEventListener('ended', this._onEnded);
		document.addEventListener('pointerdown', this._onGesture, true);
		document.addEventListener('keydown', this._onGesture, true);
	}

	setId(newId: string) {
		if (this.id === newId) return;

		this.#halt();
		this.id = newId;
		this.onStopped?.({ event: 'id-change', id: newId });
	}

	setPlaybackRate(rate: number) {
		this.audio.defaultPlaybackRate = rate;
		this.audio.playbackRate = rate;
	}

	enqueue(url: string) {
		this.queue.push(url);

		// Resume a playback that ran dry while the producer was still working.
		if (this.waiting) {
			this.#clearWaitTimer();
			this.waiting = false;
			this.next();
			return;
		}

		// Hold playback until the buffer is filled (or nothing more is coming).
		if (
			this.audio.paused &&
			!this.current &&
			(this.queue.length >= this.minBuffer || this.producerDone)
		) {
			this.next();
		}
	}

	/** Producer finished: no more chunks will arrive for this message. */
	markProducerDone() {
		this.producerDone = true;
		this.#clearWaitTimer();

		if (this.waiting && this.queue.length === 0) {
			this.#finish('empty-queue');
			return;
		}

		if (!this.current && this.audio.paused && this.queue.length > 0) {
			this.next();
		} else if (!this.current && this.queue.length === 0 && this.audio.paused) {
			this.#finish('empty-queue');
		}
	}

	play() {
		if (!this.current && this.queue.length > 0) {
			this.next();
		} else {
			this.audio.play();
		}
	}

	/** Play silence inside the first user gesture so WebKit allows later programmatic playback. */
	#unlock() {
		if (this.current || !this.audio.paused || !this.isAutoPlaybackEnabled()) return;

		this.audio.src = SILENT_WAV;
		this.audio
			.play()
			.then(() => this.#removeGestureListeners())
			.catch(() => {})
			.finally(() => {
				if (this.current) return;

				this.audio.pause();
				if (this.queue.length) this.next();
			});
	}

	next() {
		const previous = this.current;
		this.current = this.queue.shift() ?? null;

		if (this.current) {
			const url = this.current;
			this.audio.src = url;
			this.audio.muted = false;
			// Report position so callers can follow along (e.g. highlight the
			// chapter being spoken while playback runs past the clicked one).
			const position = this.playedCount++;
			try {
				this.onChunkStarted?.(position);
			} catch {
				// A listener must never break playback.
			}
			this.audio.play().catch((error) => {
				if (this.current !== url) return;

				console.error(error);
				this.#finish('error');
			});
			this.#revoke(previous);
			return;
		}

		this.#revoke(previous);

		if (this.producerDone) {
			this.#finish('empty-queue');
		} else {
			// Audio drained but chunks are still being generated: wait for the next one.
			this.waiting = true;
			this.#startWaitTimer();
		}
	}

	stop() {
		this.#finish('stop');
	}

	destroy() {
		this.audio.removeEventListener('ended', this._onEnded);
		this.#removeGestureListeners();
		this.#halt();
		this.onStopped = null;
		this.onChunkStarted = null;
	}

	#startWaitTimer() {
		this.#clearWaitTimer();
		this.waitTimer = setTimeout(() => {
			this.waitTimer = null;
			if (!this.waiting) return;

			this.#finish('empty-queue');
		}, this.maxWait);
	}

	#clearWaitTimer() {
		if (this.waitTimer !== null) {
			clearTimeout(this.waitTimer);
			this.waitTimer = null;
		}
	}

	#removeGestureListeners() {
		document.removeEventListener('pointerdown', this._onGesture, true);
		document.removeEventListener('keydown', this._onGesture, true);
	}

	/** Release a chunk's object URL once it can no longer be played. */
	#revoke(url: string | null) {
		if (!url || !url.startsWith('blob:')) return;

		try {
			URL.revokeObjectURL(url);
		} catch {
			// ignore
		}
	}

	#finish(event: AudioQueueEvent) {
		this.#halt();
		this.onStopped?.({ event, id: this.id });
	}

	/**
	 * Pause audio and clear queue without firing onStopped.
	 * Callers that need the callback should invoke it themselves.
	 */
	#halt() {
		this.#clearWaitTimer();
		this.waiting = false;
		this.producerDone = false;
		this.playedCount = 0;

		this.audio.pause();
		this.audio.currentTime = 0;
		this.audio.removeAttribute('src');
		this.audio.load();

		this.#revoke(this.current);
		for (const url of this.queue) this.#revoke(url);

		this.queue = [];
		this.current = null;
	}
}

export const notificationSoundStyles = ['chime', 'soft', 'bell', 'tap'] as const;
export type NotificationSoundStyle = (typeof notificationSoundStyles)[number];

type NotificationTone = {
	frequency: number;
	duration: number;
	volume: number;
	delay?: number;
	endFrequency?: number;
};

const notificationTones: Record<NotificationSoundStyle, NotificationTone[]> = {
	chime: [
		{ frequency: 659.25, duration: 0.36, volume: 0.08 },
		{ frequency: 880, duration: 0.48, volume: 0.06, delay: 0.09 }
	],
	soft: [
		{ frequency: 440, duration: 0.3, volume: 0.07 },
		{ frequency: 660, duration: 0.24, volume: 0.025 }
	],
	bell: [
		{ frequency: 1046.5, duration: 0.6, volume: 0.06 },
		{ frequency: 2093, duration: 0.24, volume: 0.025 },
		{ frequency: 2900, duration: 0.13, volume: 0.012 }
	],
	tap: [{ frequency: 200, endFrequency: 90, duration: 0.07, volume: 0.16 }]
};

let notificationContext: AudioContext | null = null;
let notificationSoundEnabled = true;
const notificationVoices = new Set<{ oscillator: OscillatorNode; gain: GainNode }>();

function stopNotificationVoices() {
	if (!notificationContext) return;
	const now = notificationContext.currentTime;
	for (const { oscillator, gain } of notificationVoices) {
		gain.gain.cancelScheduledValues(now);
		gain.gain.setValueAtTime(gain.gain.value, now);
		gain.gain.linearRampToValueAtTime(0, now + 0.02);
		oscillator.stop(now + 0.02);
	}
	notificationVoices.clear();
}

export function setNotificationSoundEnabled(enabled: boolean) {
	notificationSoundEnabled = enabled;
	if (!enabled) stopNotificationVoices();
}

// Unlock inside a user gesture so later background completions can make sound.
export async function unlockNotificationAudio(): Promise<boolean> {
	if (
		!notificationSoundEnabled ||
		typeof window === 'undefined' ||
		navigator.userActivation?.hasBeenActive === false ||
		!window.AudioContext
	)
		return false;
	try {
		notificationContext ??= new AudioContext();
		if (notificationContext.state === 'suspended') await notificationContext.resume();
		return notificationContext.state === 'running';
	} catch {
		return false;
	}
}

export async function playNotificationSound(
	style: NotificationSoundStyle = 'chime'
): Promise<boolean> {
	if (!(await unlockNotificationAudio()) || !notificationSoundEnabled || !notificationContext)
		return false;
	stopNotificationVoices();
	const selected = notificationSoundStyles.includes(style) ? style : 'chime';
	for (const tone of notificationTones[selected]) {
		const oscillator = notificationContext.createOscillator();
		const gain = notificationContext.createGain();
		const start = notificationContext.currentTime + (tone.delay ?? 0);
		oscillator.frequency.setValueAtTime(tone.frequency, start);
		if (tone.endFrequency) {
			oscillator.frequency.exponentialRampToValueAtTime(tone.endFrequency, start + tone.duration);
		}
		gain.gain.setValueAtTime(0, start);
		gain.gain.linearRampToValueAtTime(tone.volume, start + (selected === 'soft' ? 0.03 : 0.005));
		gain.gain.exponentialRampToValueAtTime(0.0001, start + tone.duration);
		oscillator.connect(gain).connect(notificationContext.destination);
		const voice = { oscillator, gain };
		notificationVoices.add(voice);
		oscillator.onended = () => {
			oscillator.disconnect();
			gain.disconnect();
			notificationVoices.delete(voice);
		};
		oscillator.start(start);
		oscillator.stop(start + tone.duration + 0.02);
	}
	return true;
}
