/**
 * Output level of the voice-call audio element, for avatar lip-sync.
 *
 * Both call avatars (per-model VRM and the user's local Live2D model) read the
 * same meter, so a call owns exactly ONE playback AudioContext and analyser.
 * Two browser rules shape this:
 *
 * 1. `createMediaElementSource` may be called only once per element, even after
 *    its context closes, and from then on the element is audible only through
 *    the graph. The source is therefore created once and wired to `destination`.
 * 2. A context created outside a user gesture starts `suspended`, and a
 *    suspended context is silent. The element is only routed into the graph
 *    once `resume()` has put the context in `running`; until then it keeps
 *    playing normally and the level reads 0 (a closed mouth, not a muted call).
 *
 * Chrome on Android caps open audio outputs, so the owner must `dispose()` the
 * meter when the call ends instead of leaving the context open.
 */

type AudioContextCtor = typeof AudioContext;

const audioContextCtor = (): AudioContextCtor | undefined => {
	if (typeof window === 'undefined') return undefined;
	return (
		window.AudioContext ??
		(window as unknown as { webkitAudioContext?: AudioContextCtor }).webkitAudioContext
	);
};

export class PlaybackLevelMeter {
	private context: AudioContext | undefined;
	private source: MediaElementAudioSourceNode | undefined;
	private analyser: AnalyserNode | undefined;
	private samples: Float32Array<ArrayBuffer> | undefined;
	private disposed = false;

	constructor(private readonly element: HTMLAudioElement) {}

	/**
	 * Make sure the graph exists and the context runs. Returns false when the level
	 * cannot be measured right now (no Web Audio, autoplay policy, disposed).
	 */
	async start(): Promise<boolean> {
		if (this.disposed) return false;
		const Ctor = audioContextCtor();
		if (!Ctor) return false;

		if (!this.context) {
			this.context = new Ctor();
			this.analyser = this.context.createAnalyser();
			this.analyser.fftSize = 256;
			this.samples = new Float32Array(this.analyser.fftSize);
		}
		try {
			await this.context.resume();
		} catch {
			// Autoplay policy refused; the state check below decides.
		}
		if (this.disposed || this.context.state !== 'running') return false;

		if (!this.source) {
			this.source = this.context.createMediaElementSource(this.element);
			this.source.connect(this.analyser!);
			// The element is only audible through the graph from here on.
			this.analyser!.connect(this.context.destination);
		}
		return true;
	}

	/** RMS of what is playing now, 0..1; 0 when nothing plays or the graph is not up. */
	level(): number {
		const { element, analyser, samples, source } = this;
		if (!analyser || !samples || !source || element.paused || element.ended || element.muted) {
			return 0;
		}
		try {
			analyser.getFloatTimeDomainData(samples);
			let sum = 0;
			for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
			return Math.sqrt(sum / samples.length);
		} catch {
			// Lip-sync is cosmetic: degrade to a closed mouth rather than break the call.
			return 0;
		}
	}

	dispose() {
		this.disposed = true;
		this.source?.disconnect();
		this.analyser?.disconnect();
		void this.context?.close().catch(() => {});
		this.source = undefined;
		this.analyser = undefined;
		this.context = undefined;
	}
}
