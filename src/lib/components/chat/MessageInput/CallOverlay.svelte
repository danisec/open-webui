<script lang="ts">
	import { config, settings, voiceCall, TTSWorker } from '$lib/stores';
	import { onMount, tick, getContext, onDestroy, createEventDispatcher } from 'svelte';

	const dispatch = createEventDispatcher();

	import { blobToFile } from '$lib/utils';
	import { generateEmoji } from '$lib/apis';
	import { synthesizeOpenAISpeech, transcribeAudio } from '$lib/apis/audio';

	import { toast } from 'svelte-sonner';

	import Tooltip from '$lib/components/common/Tooltip.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import VideoInputMenu from './CallOverlay/VideoInputMenu.svelte';
	import { KokoroWorker } from '$lib/workers/KokoroWorker';
	import { WEBUI_API_BASE_URL } from '$lib/constants';
	import type { RealtimeCall } from '$lib/utils/realtime';
	import VoiceAvatar from './CallOverlay/VoiceAvatar.svelte';
	import VoiceAvatarLive2D from './CallOverlay/VoiceAvatarLive2D.svelte';
	import {
		checkTextureBudget,
		filesFromZip,
		maxTextureSize,
		type Live2DModelSource
	} from '$lib/utils/live2d-model-files';
	import { moodFromEmoji, resolveExpressionName } from '$lib/utils/live2d-expressions';
	import { clearStoredAvatar, loadStoredAvatar, storeAvatar } from '$lib/utils/avatar-storage';
	import { PlaybackLevelMeter } from '$lib/utils/audio-level';
	import type { AvatarAnimationCommand } from '$lib/utils/voice-avatar';
	import { getChatContext } from '$lib/components/chat/context';

	const { models } = getChatContext();

	const i18n: any = getContext('i18n');

	export let eventTarget: EventTarget;
	export let submitPrompt: Function;
	export let stopResponse: Function;
	export let files;
	export let chatId;
	export let modelId;
	export let bridge: RealtimeCall | undefined = undefined;

	let model = null;

	let loading = false;
	let confirmed = false;
	let interrupted = false;
	let assistantSpeaking = false;
	let muted = false;

	let emoji = null;
	let camera = false;
	let cameraStream = null;

	let chatStreaming = false;
	let rmsLevel = 0;
	let hasStartedSpeaking = false;
	let mediaRecorder: MediaRecorder | false | undefined;
	let audioStream: MediaStream | null = null;
	let audioContext: AudioContext | undefined;
	let audioChunks = [];
	let destroyed = false;
	let avatarView: VoiceAvatar | undefined;
	let failedAvatar = '';
	let readyAvatar = '';
	let avatarSpeaking = false;
	let outputLevel = 0;
	let callAudioElement: HTMLAudioElement;
	// One playback meter (one AudioContext + analyser) per call, shared by both avatars.
	let playbackMeter: PlaybackLevelMeter | undefined;
	let playbackFrame = 0;

	// ── Local Live2D avatar ───────────────────────────────────────────────
	// Chosen by the user, unpacked in the browser and kept in IndexedDB. It is never
	// uploaded, so the server stores nothing and the model's redistribution terms
	// are never engaged. It is a separate path from the per-model VRM avatar: when
	// the user has loaded a Live2D model it replaces the VRM avatar (only one is
	// rendered), and removing it brings the VRM avatar back.
	let live2dModel: Live2DModelSource | null = null;
	let live2dName = '';
	let live2dError = '';
	let live2dBusy = false;
	let live2dFailed = false;
	let live2dComponent: VoiceAvatarLive2D | undefined;
	/** Expression names the loaded rig declares; empty when it declares none. */
	let live2dExpressions: string[] = [];
	/**
	 * Whether `on:ready` fired for the current model. The component handle exists as
	 * soon as it mounts, long before the rig is unpacked, so without this an empty
	 * expression list during load is indistinguishable from a rig that has none.
	 */
	let live2dReady = false;
	/** Last expression applied, so an unchanged mood is not re-applied every chunk. */
	let live2dExpression: string | null = null;
	/** Latest mood that arrived before the rig was ready; replayed on `ready`. */
	let pendingMoodEmoji: string | null = null;

	$: avatar = ($models ?? []).find((m) => m.id === modelId)?.info?.meta?.voice_avatar;
	$: showLive2D = !!live2dModel && !live2dFailed && !bridge;
	$: showAvatar = !!avatar?.file_id && failedAvatar !== avatar.file_id && !showLive2D;
	$: if (camera) {
		avatarView?.cancelAnimation();
		readyAvatar = '';
	}

	const resetAvatarPlayback = () => {
		cancelAnimationFrame(playbackFrame);
		playbackFrame = 0;
		avatarSpeaking = false;
		outputLevel = 0;
	};
	const cancelAvatarAnimation = () => {
		interrupted = true;
		avatarView?.cancelAnimation();
	};
	const playAvatarAnimation = (event: Event) => {
		const command = (event as CustomEvent<AvatarAnimationCommand>).detail;
		if (interrupted || command.messageId !== currentMessageId) {
			command.result = { status: 'cancelled' };
		} else if (
			!destroyed &&
			$voiceCall &&
			showAvatar &&
			!camera &&
			readyAvatar === avatar?.file_id
		) {
			command.result = { status: avatarView?.playAnimation(command.name) ?? 'unavailable' };
		}
	};

	const analysePlayback = async (audio: HTMLAudioElement) => {
		resetAvatarPlayback();
		avatarSpeaking = true;
		if (!showAvatar && !showLive2D) return;
		try {
			playbackMeter ??= new PlaybackLevelMeter(audio);
			if (!(await playbackMeter.start())) return;
			if (destroyed || audio.paused || audio.ended) return;
			cancelAnimationFrame(playbackFrame);
			const meter = playbackMeter;
			const sample = () => {
				if (destroyed || audio.paused || audio.ended) {
					resetAvatarPlayback();
					return;
				}
				outputLevel = meter.level();
				playbackFrame = requestAnimationFrame(sample);
			};
			sample();
		} catch (error) {
			console.error('Could not analyse avatar playback:', error);
			outputLevel = 0;
		}
	};

	/**
	 * Push the mood carried by a reply chunk's emoji onto the Live2D face.
	 *
	 * The emoji task already asks the model to read the emotion of each chunk, so
	 * this reuses that signal instead of adding another call. A mood that arrives
	 * before the rig is ready is held and replayed; a rig that declares no
	 * expressions, or an emoji with no known mood, leaves the face as it is.
	 */
	const applyMoodExpression = (emojiForChunk: string | null) => {
		if (!showLive2D) return;
		if (!live2dComponent || !live2dReady) {
			pendingMoodEmoji = emojiForChunk;
			return;
		}
		pendingMoodEmoji = null;
		if (!live2dExpressions.length) return;

		const mood = moodFromEmoji(emojiForChunk);
		const name = mood ? resolveExpressionName(mood, live2dExpressions) : null;

		// `null` clears back to the default face, so a happy reply does not leave a
		// smile latched on for the next one.
		if (name === live2dExpression) return;
		live2dExpression = name;
		console.debug(
			`[live2d] mood: emoji=${JSON.stringify(emojiForChunk)} mood=${mood} name=${JSON.stringify(name)}`
		);
		live2dComponent.setExpression(name);
	};

	const adoptLive2D = async (file: File, remember: boolean) => {
		live2dBusy = true;
		live2dError = '';
		try {
			const unpacked = await filesFromZip(file, file.name);
			try {
				checkTextureBudget(unpacked.textureEdge, maxTextureSize());
			} catch (error) {
				// The archive is fine but this device cannot hold its textures.
				unpacked.dispose();
				throw error;
			}

			if (destroyed) {
				unpacked.dispose();
				return;
			}

			const previous = live2dModel;
			live2dModel = unpacked;
			live2dName = file.name;
			live2dFailed = false;
			// A different rig declares different expressions; `on:ready` repopulates.
			live2dExpressions = [];
			live2dReady = false;
			live2dExpression = null;
			// Object URLs belong to the source, so the replaced one is released here.
			previous?.dispose();

			if (remember && !(await storeAvatar(file))) {
				// Storage is a convenience; the model still works for this call.
				console.info('Avatar could not be stored locally; it will need picking again.');
			}
		} catch (error) {
			// Keep whatever was already loaded; only report the new failure.
			live2dError = error instanceof Error ? error.message : $i18n.t('Could not read this model.');
		} finally {
			live2dBusy = false;
		}
	};

	const pickLive2D = async (event: Event) => {
		const input = event.currentTarget as HTMLInputElement;
		const file = input.files?.[0];
		// Allow picking the same file again after a failure.
		input.value = '';
		if (file) await adoptLive2D(file, true);
	};

	const forgetLive2D = async () => {
		live2dModel?.dispose();
		live2dModel = null;
		live2dName = '';
		live2dFailed = false;
		live2dExpressions = [];
		live2dReady = false;
		live2dExpression = null;
		pendingMoodEmoji = null;
		live2dError = '';
		await clearStoredAvatar();
	};

	let videoInputDevices = [];
	let selectedVideoInputDeviceId = null;

	$: if (bridge) {
		assistantSpeaking = bridge.speaking;
		muted = bridge.muted;
		loading = bridge.connecting || (bridge.working && !bridge.speaking);
		model = ($models ?? []).find((m) => m.id === modelId);
	}

	const getVideoInputDevices = async () => {
		const devices = await navigator.mediaDevices.enumerateDevices();
		videoInputDevices = devices.filter((device) => device.kind === 'videoinput');

		if (!!navigator.mediaDevices.getDisplayMedia) {
			videoInputDevices = [
				...videoInputDevices,
				{
					deviceId: 'screen',
					label: ''
				}
			];
		}

		console.log(videoInputDevices);
		if (selectedVideoInputDeviceId === null && videoInputDevices.length > 0) {
			const savedDeviceId = localStorage.getItem('selectedVideoInputDeviceId');
			if (savedDeviceId && videoInputDevices.some((d) => d.deviceId === savedDeviceId)) {
				selectedVideoInputDeviceId = savedDeviceId;
			} else {
				selectedVideoInputDeviceId = videoInputDevices[0].deviceId;
			}
		}
	};

	const startCamera = async () => {
		await getVideoInputDevices();

		if (cameraStream === null) {
			camera = true;
			await tick();
			try {
				await startVideoStream();
			} catch (err) {
				console.error('Error accessing webcam: ', err);
			}
		}
	};

	const startVideoStream = async () => {
		const video = document.getElementById('camera-feed');
		if (video) {
			if (selectedVideoInputDeviceId === 'screen') {
				cameraStream = await navigator.mediaDevices.getDisplayMedia({
					video: {
						cursor: 'always'
					},
					audio: false
				});
			} else {
				cameraStream = await navigator.mediaDevices.getUserMedia({
					video: {
						deviceId: selectedVideoInputDeviceId ? { exact: selectedVideoInputDeviceId } : undefined
					}
				});
			}

			if (cameraStream) {
				await getVideoInputDevices();
				video.srcObject = cameraStream;
				await video.play();
			}
		}
	};

	const stopVideoStream = async () => {
		if (cameraStream) {
			const tracks = cameraStream.getTracks();
			tracks.forEach((track) => track.stop());
		}

		cameraStream = null;
	};

	const takeScreenshot = () => {
		const video = document.getElementById('camera-feed');
		const canvas = document.getElementById('camera-canvas');

		if (!canvas) {
			return;
		}

		const context = canvas.getContext('2d');

		// Make the canvas match the video dimensions
		canvas.width = video.videoWidth;
		canvas.height = video.videoHeight;

		// Draw the image from the video onto the canvas
		context.drawImage(video, 0, 0, video.videoWidth, video.videoHeight);

		// Convert the canvas to a data base64 URL and console log it
		const dataURL = canvas.toDataURL('image/png');
		console.log(dataURL);

		return dataURL;
	};

	const stopCamera = async () => {
		await stopVideoStream();
		camera = false;
	};

	// ── Voice activity detection ──────────────────────────────────────────
	// Detection used to be `domainData.some((value) => value > 0)` with the analyser
	// floor at -55 dB. Room tone, fans and laptop hum sit above that floor, so a noisy
	// room refreshed the "last sound" timestamp forever and the turn never ended,
	// while a quiet room never triggered. Detection now compares the RMS level in
	// dBFS against a real threshold, and a turn needs both a minimum length (a click
	// is not a sentence) and a maximum (a noisy room cannot record forever).
	const DEFAULT_VAD = {
		thresholdDb: -45, // dBFS; speech must be louder than this
		minSpeechMs: 300, // sustained voice before a turn counts as speech
		silenceMs: 1200, // quiet after which the turn is submitted
		maxUtteranceMs: 30000 // hard cap on a single turn
	};

	// Read per frame so tuning takes effect without restarting the call.
	const vadConfig = () => ({
		thresholdDb: $settings?.voiceThresholdDb ?? DEFAULT_VAD.thresholdDb,
		minSpeechMs: $settings?.voiceMinSpeechMs ?? DEFAULT_VAD.minSpeechMs,
		silenceMs: $settings?.voiceSilenceMs ?? DEFAULT_VAD.silenceMs,
		maxUtteranceMs: $settings?.voiceMaxUtteranceMs ?? DEFAULT_VAD.maxUtteranceMs
	});

	// One microphone analyser and one frame loop per call, not per turn.
	let vadSource: MediaStreamAudioSourceNode | null = null;
	let vadAnalyser: AnalyserNode | null = null;
	let timeDomainData: Uint8Array<ArrayBuffer> | null = null;
	let vadFrame = 0;
	let vadRunning = false;

	// Turn state, reset by stopRecordingCallback.
	let speechSince = 0;
	let lastVoiceTime = 0;
	let turnStart = 0;
	let turnEnding = false;

	const transcribeHandler = async (audioBlob) => {
		// Create a blob from the audio chunks
		if (!audioBlob || audioBlob.size < 100) {
			console.log('Audio blob too small or empty, skipping transcription');
			return;
		}

		await tick();
		const file = blobToFile(audioBlob, 'recording.wav');

		const res = await transcribeAudio(
			localStorage.token,
			file,
			$settings?.audio?.stt?.language
		).catch((error) => {
			toast.error(`${error}`);
			return null;
		});

		if (res) {
			console.log(res.text);

			if (res.text !== '') {
				const _responses = await submitPrompt(res.text, { _raw: true });
				console.log(_responses);
			}
		}
	};

	const stopRecordingCallback = async (_continue = true) => {
		// $voiceCall stays true when the chat page unmounts
		if ($voiceCall && !destroyed) {
			// deep copy the audioChunks array
			const _audioChunks = audioChunks.slice(0);

			audioChunks = [];
			mediaRecorder = false;

			// Reset the turn state before the next recorder exists. Leaving it behind
			// made the detector end the following turn immediately, because its
			// timestamps still pointed at the previous utterance.
			hasStartedSpeaking = false;
			speechSince = 0;
			lastVoiceTime = 0;
			turnStart = 0;
			turnEnding = false;

			if (_continue) {
				createRecorder();
			}

			if (confirmed) {
				loading = true;
				emoji = null;

				if (cameraStream) {
					const imageUrl = takeScreenshot();

					files = [
						{
							type: 'image',
							url: imageUrl
						}
					];
				}

				const audioBlob = new Blob(_audioChunks, { type: 'audio/wav' });
				await transcribeHandler(audioBlob);

				confirmed = false;
				loading = false;
			}
		} else {
			audioChunks = [];
			mediaRecorder = false;
			hasStartedSpeaking = false;
			confirmed = false;
			turnEnding = false;

			stopVadLoop();

			if (audioStream) {
				const tracks = audioStream.getTracks();
				tracks.forEach((track) => track.stop());
			}
			audioStream = null;
		}
	};

	const startRecording = async () => {
		if (!$voiceCall || destroyed) return;

		if (!audioStream) {
			audioStream = await navigator.mediaDevices.getUserMedia({
				audio: {
					echoCancellation: true,
					noiseSuppression: true,
					autoGainControl: true
				}
			});
		}

		if (!audioStream) return;

		// One AudioContext and one frame loop for the whole call. The old loop never
		// exited: `mediaRecorder` is reassigned in the same synchronous block, so a
		// pending frame never saw it falsy and every turn added another loop calling
		// start()/stop() on the current recorder.
		if (!audioContext) {
			audioContext = new AudioContext();
			vadSource = audioContext.createMediaStreamSource(audioStream);
			vadAnalyser = audioContext.createAnalyser();
			vadAnalyser.fftSize = 2048;
			vadSource.connect(vadAnalyser);
			timeDomainData = new Uint8Array(vadAnalyser.fftSize);
		}

		startVadLoop();
		createRecorder();
	};

	const createRecorder = () => {
		if (!audioStream || destroyed) return;
		if (mediaRecorder && mediaRecorder.state !== 'inactive') return;

		mediaRecorder = new MediaRecorder(audioStream);

		mediaRecorder.onstart = () => {
			audioChunks = [];
		};

		mediaRecorder.ondataavailable = (event) => {
			if (hasStartedSpeaking) {
				audioChunks.push(event.data);
			}
		};

		mediaRecorder.onstop = () => {
			stopRecordingCallback();
		};
	};

	const stopAudioStream = async () => {
		stopVadLoop();

		try {
			if (mediaRecorder) {
				// Detach first: the handler would otherwise create a fresh recorder
				// while the call is being torn down.
				mediaRecorder.onstop = null;
				mediaRecorder.stop();
			}
		} catch (error) {
			console.log('Error stopping audio stream:', error);
		}

		mediaRecorder = false;

		if (!audioStream) return;

		audioStream.getAudioTracks().forEach(function (track) {
			track.stop();
		});

		audioStream = null;
	};

	// Function to calculate the RMS level from time domain data
	const calculateRMS = (data: Uint8Array) => {
		let sumSquares = 0;
		for (let i = 0; i < data.length; i++) {
			const normalizedValue = (data[i] - 128) / 128; // Normalize the data
			sumSquares += normalizedValue * normalizedValue;
		}
		return Math.sqrt(sumSquares / data.length);
	};

	const startVadLoop = () => {
		if (vadRunning) return;
		vadRunning = true;

		const frame = () => {
			if (!vadRunning || destroyed || !$voiceCall || !vadAnalyser || !timeDomainData) {
				vadRunning = false;
				return;
			}

			const gated = muted || (assistantSpeaking && !($settings?.voiceInterruption ?? false));

			if (gated) {
				// The mic is intentionally closed. Drop any turn in progress and clear
				// the timestamps, otherwise the silence timer from the previous
				// utterance expires while the assistant talks and a silent blob is
				// submitted as a user turn.
				rmsLevel = 0;
				speechSince = 0;
				lastVoiceTime = 0;

				if (mediaRecorder && mediaRecorder.state === 'recording') {
					// Discard the turn (or the onset still being measured); the stop
					// handler resets the turn state and arms a fresh recorder.
					hasStartedSpeaking = false;
					confirmed = false;
					turnEnding = true;
					mediaRecorder.stop();
				}

				vadFrame = requestAnimationFrame(frame);
				return;
			}

			if (turnEnding) {
				vadFrame = requestAnimationFrame(frame);
				return;
			}

			vadAnalyser.getByteTimeDomainData(timeDomainData);

			const rms = calculateRMS(timeDomainData);
			const db = rms > 0 ? 20 * Math.log10(rms) : -100;
			const config = vadConfig();
			const now = performance.now();

			rmsLevel = rms;

			if (db > config.thresholdDb) {
				lastVoiceTime = now;

				if (!speechSince) {
					speechSince = now;

					// Capture from the first loud frame so the onset is not clipped; the
					// minimum-length check still decides whether the turn counts.
					if (mediaRecorder && mediaRecorder.state === 'inactive') {
						mediaRecorder.start();
					}
				}

				if (!hasStartedSpeaking && now - speechSince >= config.minSpeechMs) {
					hasStartedSpeaking = true;
					turnStart = now;
					// The user is talking over the assistant: stop playback.
					stopAllAudio();
				}
			} else if (!hasStartedSpeaking && speechSince && now - lastVoiceTime > 250) {
				// A click or a door, not a sentence. Stop and discard.
				speechSince = 0;

				if (mediaRecorder && mediaRecorder.state === 'recording') {
					mediaRecorder.stop();
				}
			}

			if (hasStartedSpeaking) {
				const silentFor = now - lastVoiceTime;
				const turnFor = now - turnStart;

				if (silentFor >= config.silenceMs || turnFor >= config.maxUtteranceMs) {
					confirmed = true;
					turnEnding = true;

					if (mediaRecorder && mediaRecorder.state === 'recording') {
						mediaRecorder.stop();
					}
				}
			}

			vadFrame = requestAnimationFrame(frame);
		};

		vadFrame = requestAnimationFrame(frame);
	};

	// Chrome on Android caps open audio outputs at 10, so the context is closed
	// whenever the loop stops instead of being left for garbage collection.
	const stopVadLoop = () => {
		vadRunning = false;

		if (vadFrame) {
			cancelAnimationFrame(vadFrame);
			vadFrame = 0;
		}

		if (vadSource) {
			try {
				vadSource.disconnect();
			} catch (error) {
				console.log('Error disconnecting audio source:', error);
			}
			vadSource = null;
		}

		void audioContext?.close().catch((error) => console.log('Error closing AudioContext:', error));
		audioContext = undefined;

		vadAnalyser = null;
		timeDomainData = null;
		rmsLevel = 0;
	};

	let finishedMessages: Record<string, boolean> = {};
	let failedMessages: Record<string, boolean> = {};
	let currentMessageId = '';
	let currentUtterance: SpeechSynthesisUtterance | null = null;

	// Get voice: model-specific > user settings > config default
	const getVoiceId = () => {
		// Check for model-specific TTS voice first
		if (model?.info?.meta?.tts?.voice) {
			return model.info.meta.tts.voice;
		}
		// Fall back to user settings or config default
		if ($settings?.audio?.tts?.defaultVoice === $config.audio.tts.voice) {
			return $settings?.audio?.tts?.voice ?? $config?.audio?.tts?.voice;
		}
		return $config?.audio?.tts?.voice;
	};

	const speakSpeechSynthesisHandler = (content) => {
		if (!$voiceCall) return Promise.resolve();
		const signal = audioAbortController.signal;
		return new Promise<void>((resolve) => {
			let utterance: SpeechSynthesisUtterance | null = null;
			const finish = () => {
				clearInterval(getVoicesLoop);
				signal.removeEventListener('abort', finish);
				if (currentUtterance === utterance) {
					resetAvatarPlayback();
					currentUtterance = null;
				}
				resolve();
			};
			const getVoicesLoop = setInterval(() => {
				const voices = speechSynthesis.getVoices();
				if (!voices.length) return;
				clearInterval(getVoicesLoop);
				utterance = new SpeechSynthesisUtterance(content);
				currentUtterance = utterance;
				utterance.rate = $settings.audio?.tts?.playbackRate ?? 1;
				const voice = voices.find((v) => v.voiceURI === getVoiceId());
				if (voice) utterance.voice = voice;
				utterance.onstart = utterance.onresume = () => {
					if (currentUtterance === utterance && !signal.aborted) avatarSpeaking = true;
				};
				utterance.onpause = () => {
					if (currentUtterance === utterance) resetAvatarPlayback();
				};
				utterance.onend = utterance.onerror = finish;
				speechSynthesis.speak(utterance);
			}, 100);
			signal.addEventListener('abort', finish, { once: true });
			if (signal.aborted) finish();
		});
	};

	const playAudio = (audio: HTMLAudioElement) => {
		if ($voiceCall) {
			return new Promise((resolve) => {
				const audioElement = callAudioElement;
				if (!audioElement) {
					resolve(null);
					return;
				}

				let settled = false;
				const finish = (e: Event | Error | null = null) => {
					if (settled) {
						return;
					}

					settled = true;
					resetAvatarPlayback();
					audioElement.onplaying = null;
					audioElement.onwaiting = null;
					audioElement.onended = null;
					audioElement.onerror = null;
					audioElement.onpause = null;

					resolve(e);
				};

				audioElement.src = audio.src;
				// stopAllAudio mutes it; unmuting after play() outside a gesture makes WebKit pause it
				audioElement.muted = false;
				audioElement.playbackRate = $settings.audio?.tts?.playbackRate ?? 1;
				audioElement.onplaying = () => analysePlayback(audioElement);
				audioElement.onwaiting = resetAvatarPlayback;
				audioElement.onended = finish;
				audioElement.onerror = () => finish();
				audioElement.onpause = finish;

				audioElement.play().catch((error) => {
					console.error(error);
					finish(error);
				});
			});
		} else {
			return Promise.resolve();
		}
	};

	const stopAllAudio = async (stopChat = true) => {
		if (bridge) return bridge.stopSpeaking();
		assistantSpeaking = false;
		resetAvatarPlayback();
		cancelAvatarAnimation();
		const utterance = currentUtterance;
		audioAbortController.abort();

		if (stopChat && chatStreaming) {
			stopResponse();
		}

		if (utterance) {
			speechSynthesis.cancel();
			currentUtterance = null;
		}

		const audioElement = callAudioElement;
		if (audioElement) {
			audioElement.muted = true;
			audioElement.pause();
			audioElement.currentTime = 0;
		}
	};

	let audioAbortController = new AbortController();

	// Audio cache map where key is the content and value is the Audio object.
	const audioCache = new Map();
	const emojiCache = new Map();

	const fetchAudio = async (content) => {
		const id = currentMessageId;

		if (!audioCache.has(content) && !failedMessages[id]) {
			try {
				// The emoji is drawn when `showEmojiInCall` is on, and it is also the
				// Live2D avatar's reading of the reply's mood, so either needs it.
				if (($settings?.showEmojiInCall ?? false) || showLive2D) {
					const emoji = await generateEmoji(localStorage.token, modelId, content, chatId).catch(
						(error) => {
							console.error(error);
							return null;
						}
					);
					if (emoji) {
						emojiCache.set(content, emoji);
						// The audio can be ready before the emoji: apply it on arrival too,
						// or a chunk whose emoji lands late never gets an expression.
						applyMoodExpression(emoji);
					}
				}

				if ($settings.audio?.tts?.engine === 'browser-kokoro') {
					const url = await $TTSWorker
						.generate({
							text: content,
							voice: getVoiceId()
						})
						.catch((error) => {
							console.error(error);
							toast.error(`${error}`);
						});

					if (url) {
						audioCache.set(content, new Audio(url));
					}
				} else if ($config.audio.tts.engine !== '') {
					const res = await synthesizeOpenAISpeech(localStorage.token, getVoiceId(), content).catch(
						(error) => {
							console.error(error);
							if (!failedMessages[id]) {
								failedMessages[id] = true;
								toast.error(`${error}`);
							}
							return null;
						}
					);

					if (res) {
						const blob = await res.blob();
						const blobUrl = URL.createObjectURL(blob);
						audioCache.set(content, new Audio(blobUrl));
					}
				} else {
					audioCache.set(content, true);
				}
			} catch (error) {
				console.error('Error synthesizing speech:', error);
			}

			if (!audioCache.has(content)) {
				failedMessages[id] = true;
			}
		}

		return audioCache.get(content);
	};

	let messages: Record<string, string[]> = {};

	const monitorAndPlayAudio = async (id, signal) => {
		while (!signal.aborted) {
			if (messages[id] && messages[id].length > 0) {
				// Retrieve the next content string from the queue
				const content = messages[id].shift(); // Dequeues the content for playing

				if (audioCache.has(content)) {
					// If content is available in the cache, play it

					// Set the emoji for the content if available
					if (($settings?.showEmojiInCall ?? false) && emojiCache.has(content)) {
						emoji = emojiCache.get(content);
					} else {
						emoji = null;
					}

					// The face follows the sentence being heard, whether or not the glyph is
					// drawn. Playback never waits for the emoji task.
					applyMoodExpression(emojiCache.get(content) ?? null);

					if ($settings.audio?.tts?.engine === 'browser-kokoro' || !!$config?.audio?.tts?.engine) {
						try {
							console.log(
								'%c%s',
								'color: red; font-size: 20px;',
								`Playing audio for content: ${content}`
							);

							const audio = audioCache.get(content);
							await playAudio(audio); // Here ensure that playAudio is indeed correct method to execute
							console.log(`Played audio for content: ${content}`);
						} catch (error) {
							console.error('Error playing audio:', error);
						}
					} else {
						await speakSpeechSynthesisHandler(content);
					}
				} else if (!failedMessages[id]) {
					// If not available in the cache, push it back to the queue and delay
					messages[id].unshift(content); // Re-queue the content at the start
					console.log(`Audio for "${content}" not yet available in the cache, re-queued...`);
					await new Promise((resolve) => setTimeout(resolve, 200)); // Wait before retrying to reduce tight loop
				}
			} else if (finishedMessages[id] && (messages[id]?.length ?? 0) === 0) {
				// A response that failed before producing any text has no queue at all,
				// so a missing queue must also end the turn.
				// If the message is finished and there are no more messages to process, break the loop
				assistantSpeaking = false;
				break;
			} else {
				// No messages to process, sleep for a bit
				await new Promise((resolve) => setTimeout(resolve, 200));
			}
		}
		console.log(`Audio monitoring and playing stopped for message ID ${id}`);
	};

	const chatStartHandler = async (e) => {
		const { id } = e.detail;

		chatStreaming = true;

		if (currentMessageId !== id) {
			console.log(`Received chat start event for message ID ${id}`);

			void stopAllAudio(false);
			currentMessageId = id;
			interrupted = false;
			audioAbortController = new AbortController();

			assistantSpeaking = true;
			// Start monitoring and playing audio for the message ID
			monitorAndPlayAudio(id, audioAbortController.signal);
		}
	};

	const chatEventHandler = async (e) => {
		const { id, content } = e.detail;
		// Collect assistant sentences only for the active message ID.

		if (currentMessageId === id) {
			console.log(`Received chat event for message ID ${id}: ${content}`);

			try {
				if (messages[id] === undefined) {
					messages[id] = [content];
				} else {
					messages[id].push(content);
				}

				console.log(content);

				fetchAudio(content);
			} catch (error) {
				console.error('Failed to fetch or play audio:', error);
			}
		}
	};

	const chatFinishHandler = async (e) => {
		const { id, content } = e.detail;
		// "content" here is the entire message from the assistant
		finishedMessages[id] = true;

		chatStreaming = false;
	};

	const toggleMute = () => {
		if (bridge) return bridge.mute();
		muted = !muted;
		if (muted && hasStartedSpeaking) {
			// Abort the ongoing recording so it doesn't accidentally send a partial sentence
			hasStartedSpeaking = false;
			confirmed = false;
			audioChunks = [];
			if (mediaRecorder && mediaRecorder.state === 'recording') {
				mediaRecorder.stop();
			}
		}
	};

	let wasAssistantSpeaking = false;
	$: if (!bridge) {
		if (assistantSpeaking && !wasAssistantSpeaking) {
			wasAssistantSpeaking = true;
		} else if (!assistantSpeaking && wasAssistantSpeaking) {
			wasAssistantSpeaking = false;
			// Auto unmute when AI finishes speaking
			if (muted) {
				muted = false;
			}
		}
	}

	const handleKeydown = (e: KeyboardEvent) => {
		// Only handle M key when not typing in an input/textarea
		if (e.key === 'm' || e.key === 'M') {
			const target = e.target as HTMLElement;
			if (
				target.tagName !== 'INPUT' &&
				target.tagName !== 'TEXTAREA' &&
				!target.isContentEditable
			) {
				e.preventDefault();
				toggleMute();
			}
		}
	};

	onMount(() => {
		eventTarget.addEventListener('voice:play_animation', playAvatarAnimation);
		eventTarget.addEventListener('voice:cancel_animation', cancelAvatarAnimation);
		return () => {
			eventTarget.removeEventListener('voice:play_animation', playAvatarAnimation);
			eventTarget.removeEventListener('voice:cancel_animation', cancelAvatarAnimation);
		};
	});

	onMount(async () => {
		if (bridge) {
			document.addEventListener('keydown', handleKeydown);
			return;
		}
		model = ($models ?? []).find((m) => m.id === modelId);

		// Restore a previously picked Live2D model. Local only: no request is made, and
		// a failure (private browsing, cleared storage) is silent because the user can
		// simply pick the file again.
		void (async () => {
			const stored = await loadStoredAvatar();
			if (stored && !destroyed) await adoptLive2D(stored, false);
		})();

		if ($settings.audio?.tts?.engine === 'browser-kokoro' && !$TTSWorker) {
			try {
				await TTSWorker.set(
					new KokoroWorker({
						dtype: $settings.audio?.tts?.engineConfig?.dtype ?? 'fp32'
					})
				);

				await $TTSWorker.init();
			} catch (error) {
				console.error(error);
				toast.error(`${error}`);
			}
		}

		startRecording();

		eventTarget.addEventListener('chat:start', chatStartHandler);
		eventTarget.addEventListener('chat', chatEventHandler);
		eventTarget.addEventListener('chat:finish', chatFinishHandler);

		document.addEventListener('keydown', handleKeydown);

		return async () => {
			await stopAllAudio();

			stopAudioStream();

			eventTarget.removeEventListener('chat:start', chatStartHandler);
			eventTarget.removeEventListener('chat', chatEventHandler);
			eventTarget.removeEventListener('chat:finish', chatFinishHandler);

			document.removeEventListener('keydown', handleKeydown);

			audioAbortController.abort();
			await tick();

			await stopAllAudio();

			await stopRecordingCallback(false);
			await stopCamera();
		};
	});

	onDestroy(async () => {
		if (bridge) {
			document.removeEventListener('keydown', handleKeydown);
			return;
		}
		destroyed = true;
		resetAvatarPlayback();
		playbackMeter?.dispose();
		playbackMeter = undefined;
		live2dModel?.dispose();
		live2dModel = null;
		await stopAllAudio();
		await stopRecordingCallback(false);
		await stopCamera();

		await stopAudioStream();
		eventTarget.removeEventListener('chat:start', chatStartHandler);
		eventTarget.removeEventListener('chat', chatEventHandler);
		eventTarget.removeEventListener('chat:finish', chatFinishHandler);

		document.removeEventListener('keydown', handleKeydown);

		audioAbortController.abort();

		await tick();

		await stopAllAudio();
	});
</script>

{#if $voiceCall}
	<!-- A media element can only have one Web Audio source, even after its context closes. -->
	<audio bind:this={callAudioElement} class="hidden"></audio>
	<div
		class="max-w-lg w-full h-full max-h-[100dvh] flex flex-col justify-between px-3 pb-3 md:px-6 md:pb-6"
	>
		{#if camera}
			<button
				type="button"
				class="flex justify-center items-center w-full h-20 min-h-20"
				on:click={() => {
					if (assistantSpeaking) {
						stopAllAudio();
					}
				}}
			>
				{#if emoji}
					<div
						class="  transition-all rounded-full"
						style="font-size:{rmsLevel * 100 > 4
							? '4.5'
							: rmsLevel * 100 > 2
								? '4.25'
								: rmsLevel * 100 > 1
									? '3.75'
									: '3.5'}rem;width: 100%; text-align:center;"
					>
						{emoji}
					</div>
				{:else if loading || assistantSpeaking}
					<svg
						class="size-12 text-base-900 dark:text-base-400"
						viewBox="0 0 24 24"
						fill="currentColor"
						xmlns="http://www.w3.org/2000/svg"
						><style>
							.spinner_qM83 {
								animation: spinner_8HQG 1.05s infinite;
							}
							.spinner_oXPr {
								animation-delay: 0.1s;
							}
							.spinner_ZTLf {
								animation-delay: 0.2s;
							}
							@keyframes spinner_8HQG {
								0%,
								57.14% {
									animation-timing-function: cubic-bezier(0.33, 0.66, 0.66, 1);
									transform: translate(0);
								}
								28.57% {
									animation-timing-function: cubic-bezier(0.33, 0, 0.66, 0.33);
									transform: translateY(-6px);
								}
								100% {
									transform: translate(0);
								}
							}
						</style><circle class="spinner_qM83" cx="4" cy="12" r="3" /><circle
							class="spinner_qM83 spinner_oXPr"
							cx="12"
							cy="12"
							r="3"
						/><circle class="spinner_qM83 spinner_ZTLf" cx="20" cy="12" r="3" /></svg
					>
				{:else}
					<div
						class=" {rmsLevel * 100 > 4
							? ' size-[4.5rem]'
							: rmsLevel * 100 > 2
								? ' size-16'
								: rmsLevel * 100 > 1
									? 'size-14'
									: 'size-12'}  transition-all rounded-[25%] bg-cover bg-center bg-no-repeat"
						style={`background-image: url('${WEBUI_API_BASE_URL}/models/model/profile/image?id=${model?.id}&lang=${$i18n.language}&voice=true&v=${model?.info?.updated_at}');`}
					/>
				{/if}
				<!-- navbar -->
			</button>
		{/if}

		<div class="flex justify-center items-center flex-1 h-full w-full max-h-full">
			{#if !camera}
				<button
					type="button"
					class={showAvatar || showLive2D
						? 'relative w-full h-full min-h-64 flex items-center justify-center'
						: ''}
					aria-label={assistantSpeaking ? $i18n.t('Stop speaking') : $i18n.t('Voice call')}
					on:click={() => {
						if (assistantSpeaking) {
							stopAllAudio();
						}
					}}
				>
					{#if showLive2D && live2dModel}
						{#key live2dModel}
							<div class="absolute inset-0">
								<VoiceAvatarLive2D
									bind:this={live2dComponent}
									source={live2dModel}
									speaking={avatarSpeaking}
									listening={hasStartedSpeaking && !muted && !avatarSpeaking}
									level={outputLevel}
									active={!destroyed && $voiceCall}
									on:ready={(event) => {
										const declared = event.detail?.expressions;
										live2dExpressions = Array.isArray(declared) ? declared : [];
										live2dExpression = null;
										live2dReady = true;
										// Replay a mood that arrived while the rig was loading.
										if (pendingMoodEmoji !== null) {
											const replay = pendingMoodEmoji;
											pendingMoodEmoji = null;
											applyMoodExpression(replay);
										}
									}}
									on:error={(event) => {
										// Fall back to the model's own avatar (or the default view).
										live2dFailed = true;
										live2dError =
											event.detail?.message ??
											$i18n.t('Avatar could not be rendered on this device.');
									}}
								/>
							</div>
						{/key}
					{/if}
					{#if showAvatar && avatar}
						{@const selectedAvatar = avatar}
						{#key selectedAvatar.file_id}
							<div
								class="absolute inset-0"
								class:invisible={readyAvatar !== selectedAvatar.file_id}
							>
								<VoiceAvatar
									bind:this={avatarView}
									config={selectedAvatar}
									speaking={avatarSpeaking}
									listening={hasStartedSpeaking && !muted && !avatarSpeaking}
									level={outputLevel}
									active={!destroyed && $voiceCall}
									on:ready={() => {
										readyAvatar = selectedAvatar.file_id;
									}}
									on:error={() => {
										failedAvatar = selectedAvatar.file_id;
									}}
								/>
							</div>
						{/key}
					{/if}
					{#if showAvatar && readyAvatar !== avatar?.file_id}
						<div class="absolute inset-0 grid place-items-center" role="status">
							<Spinner className="size-6 text-base-400 dark:text-base-500" />
							<span class="sr-only">{$i18n.t('Loading avatar...')}</span>
						</div>
					{:else if !showAvatar && !showLive2D}
						{#if emoji}
							<div
								class="  transition-all rounded-full"
								style="font-size:{rmsLevel * 100 > 4
									? '13'
									: rmsLevel * 100 > 2
										? '12'
										: rmsLevel * 100 > 1
											? '11.5'
											: '11'}rem;width:100%;text-align:center;"
							>
								{emoji}
							</div>
						{:else if loading || assistantSpeaking}
							<svg
								class="size-44 text-base-900 dark:text-base-400"
								viewBox="0 0 24 24"
								fill="currentColor"
								xmlns="http://www.w3.org/2000/svg"
								><style>
									.spinner_qM83 {
										animation: spinner_8HQG 1.05s infinite;
									}
									.spinner_oXPr {
										animation-delay: 0.1s;
									}
									.spinner_ZTLf {
										animation-delay: 0.2s;
									}
									@keyframes spinner_8HQG {
										0%,
										57.14% {
											animation-timing-function: cubic-bezier(0.33, 0.66, 0.66, 1);
											transform: translate(0);
										}
										28.57% {
											animation-timing-function: cubic-bezier(0.33, 0, 0.66, 0.33);
											transform: translateY(-6px);
										}
										100% {
											transform: translate(0);
										}
									}
								</style><circle class="spinner_qM83" cx="4" cy="12" r="3" /><circle
									class="spinner_qM83 spinner_oXPr"
									cx="12"
									cy="12"
									r="3"
								/><circle class="spinner_qM83 spinner_ZTLf" cx="20" cy="12" r="3" /></svg
							>
						{:else}
							<div
								class=" {rmsLevel * 100 > 4
									? ' size-52'
									: rmsLevel * 100 > 2
										? 'size-48'
										: rmsLevel * 100 > 1
											? 'size-44'
											: 'size-40'} transition-all rounded-[25%] bg-cover bg-center bg-no-repeat"
								style={`background-image: url('${WEBUI_API_BASE_URL}/models/model/profile/image?id=${model?.id}&lang=${$i18n.language}&voice=true&v=${model?.info?.updated_at}');`}
							/>
						{/if}
					{/if}
				</button>
			{:else}
				<div class="relative flex video-container w-full max-h-full pt-2 pb-4 md:py-6 px-2 h-full">
					<!-- svelte-ignore a11y-media-has-caption -->
					<video
						id="camera-feed"
						autoplay
						class="rounded-2xl h-full min-w-full object-cover object-center"
						playsinline
					/>

					<canvas id="camera-canvas" style="display:none;" />

					<div class=" absolute top-4 md:top-8 start-4">
						<button
							type="button"
							aria-label={$i18n.t('Stop camera')}
							class="p-1.5 text-white cursor-pointer backdrop-blur-xl bg-base-1000/10 rounded-full"
							on:click={() => {
								stopCamera();
							}}
						>
							<svg
								xmlns="http://www.w3.org/2000/svg"
								viewBox="0 0 16 16"
								fill="currentColor"
								class="size-6"
							>
								<path
									d="M5.28 4.22a.75.75 0 0 0-1.06 1.06L6.94 8l-2.72 2.72a.75.75 0 1 0 1.06 1.06L8 9.06l2.72 2.72a.75.75 0 1 0 1.06-1.06L9.06 8l2.72-2.72a.75.75 0 0 0-1.06-1.06L8 6.94 5.28 4.22Z"
								/>
							</svg>
						</button>
					</div>
				</div>
			{/if}
		</div>

		<div class="flex flex-col items-center gap-4 pb-4 w-full">
			{#if live2dError}
				<div class="z-10 max-w-xs text-center text-xs break-words text-red-500" role="alert">
					{live2dError}
				</div>
			{/if}
			<div class="z-10 line-clamp-1 text-sm font-normal" role="status" aria-live="polite">
				<button
					type="button"
					on:click={() => {
						if (assistantSpeaking) {
							stopAllAudio();
						}
					}}
				>
					{#if bridge?.connecting}
						{$i18n.t('Connecting')}
					{:else if bridge?.approval}
						{$i18n.t('Waiting for approval')}
					{:else if loading}
						{$i18n.t('Thinking...')}
					{:else if muted}
						{$i18n.t('Muted')}
					{:else if assistantSpeaking}
						{$i18n.t('Tap to interrupt')}
					{:else}
						{$i18n.t('Listening...')}
					{/if}
				</button>
			</div>

			<div class="flex items-center justify-center gap-4 z-10">
				{#if camera}
					<VideoInputMenu
						devices={videoInputDevices.map((device) =>
							device.deviceId === 'screen' ? { ...device, label: $i18n.t('Screen Share') } : device
						)}
						on:change={async (e) => {
							console.log(e.detail);
							selectedVideoInputDeviceId = e.detail;
							localStorage.setItem('selectedVideoInputDeviceId', e.detail);
							await stopVideoStream();
							await startVideoStream();
						}}
					>
						<button
							aria-label={$i18n.t('Switch camera')}
							class="p-3 rounded-full bg-base-50 dark:bg-base-900"
							type="button"
						>
							<svg
								xmlns="http://www.w3.org/2000/svg"
								viewBox="0 0 20 20"
								fill="currentColor"
								class="size-5"
							>
								<path
									fill-rule="evenodd"
									d="M15.312 11.424a5.5 5.5 0 0 1-9.201 2.466l-.312-.311h2.433a.75.75 0 0 0 0-1.5H3.989a.75.75 0 0 0-.75.75v4.242a.75.75 0 0 0 1.5 0v-2.43l.31.31a7 7 0 0 0 11.712-3.138.75.75 0 0 0-1.449-.39Zm1.23-3.723a.75.75 0 0 0 .219-.53V2.929a.75.75 0 0 0-1.5 0V5.36l-.31-.31A7 7 0 0 0 3.239 8.188a.75.75 0 1 0 1.448.389A5.5 5.5 0 0 1 13.89 6.11l.311.31h-2.432a.75.75 0 0 0 0 1.5h4.243a.75.75 0 0 0 .53-.219Z"
									clip-rule="evenodd"
								/>
							</svg>
						</button>
					</VideoInputMenu>
				{:else if !bridge}
					<Tooltip content={$i18n.t('Camera')}>
						<button
							aria-label={$i18n.t('Camera')}
							class="p-3 rounded-full bg-base-50 dark:bg-base-900"
							type="button"
							on:click={async () => {
								await navigator.mediaDevices.getUserMedia({ video: true });
								startCamera();
							}}
						>
							<svg
								xmlns="http://www.w3.org/2000/svg"
								fill="none"
								viewBox="0 0 24 24"
								stroke-width="1.5"
								stroke="currentColor"
								class="size-5"
							>
								<path
									stroke-linecap="round"
									stroke-linejoin="round"
									d="M6.827 6.175A2.31 2.31 0 0 1 5.186 7.23c-.38.054-.757.112-1.134.175C2.999 7.58 2.25 8.507 2.25 9.574V18a2.25 2.25 0 0 0 2.25 2.25h15A2.25 2.25 0 0 0 21.75 18V9.574c0-1.067-.75-1.994-1.802-2.169a47.865 47.865 0 0 0-1.134-.175 2.31 2.31 0 0 1-1.64-1.055l-.822-1.316a2.192 2.192 0 0 0-1.736-1.039 48.774 48.774 0 0 0-5.232 0 2.192 2.192 0 0 0-1.736 1.039l-.821 1.316Z"
								/>
								<path
									stroke-linecap="round"
									stroke-linejoin="round"
									d="M16.5 12.75a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0ZM18.75 10.5h.008v.008h-.008V10.5Z"
								/>
							</svg>
						</button>
					</Tooltip>
				{/if}

				{#if !bridge}
					<Tooltip content={live2dModel ? $i18n.t('Change avatar') : $i18n.t('Load avatar')}>
						<label
							class="p-3 rounded-full bg-base-50 dark:bg-base-900 cursor-pointer {live2dError
								? 'text-red-500'
								: ''}"
							aria-label={live2dModel ? $i18n.t('Change avatar') : $i18n.t('Load avatar')}
							title={live2dError || live2dName || undefined}
						>
							<input
								type="file"
								accept=".zip,application/zip"
								class="sr-only"
								disabled={live2dBusy}
								on:change={pickLive2D}
							/>
							{#if live2dBusy}
								<Spinner className="size-5" />
							{:else}
								<svg
									xmlns="http://www.w3.org/2000/svg"
									fill="none"
									viewBox="0 0 24 24"
									stroke-width="1.5"
									stroke="currentColor"
									class="size-5"
									aria-hidden="true"
								>
									<path
										stroke-linecap="round"
										stroke-linejoin="round"
										d="M15.182 15.182a4.5 4.5 0 0 1-6.364 0M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM9.75 9.75c0 .414-.168.75-.375.75S9 10.164 9 9.75s.168-.75.375-.75.375.336.375.75Zm-.375 0h.008v.015h-.008V9.75Zm5.625 0c0 .414-.168.75-.375.75s-.375-.336-.375-.75.168-.75.375-.75.375.336.375.75Zm-.375 0h.008v.015h-.008V9.75Z"
									/>
								</svg>
							{/if}
						</label>
					</Tooltip>

					{#if live2dModel}
						<Tooltip content={$i18n.t('Remove avatar')}>
							<button
								aria-label={$i18n.t('Remove avatar')}
								class="p-3 rounded-full bg-base-50 dark:bg-base-900"
								type="button"
								on:click={forgetLive2D}
							>
								<svg
									xmlns="http://www.w3.org/2000/svg"
									fill="none"
									viewBox="0 0 24 24"
									stroke-width="1.5"
									stroke="currentColor"
									class="size-5"
									aria-hidden="true"
								>
									<path
										stroke-linecap="round"
										stroke-linejoin="round"
										d="m14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 0 1-2.244 2.077H8.084a2.25 2.25 0 0 1-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 0 0-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 0 1 3.478-.397m7.5 0v-.916c0-1.18-.94-2.164-2.09-2.201a51.964 51.964 0 0 0-3.32 0c-1.15.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 0 0-7.5 0"
									/>
								</svg>
							</button>
						</Tooltip>
					{/if}
				{/if}

				<Tooltip content={muted ? $i18n.t('Unmute') + ' (M)' : $i18n.t('Mute') + ' (M)'}>
					<button
						class="p-3 rounded-full transition-colors duration-200 {muted
							? 'bg-red-500 text-white'
							: 'bg-base-50 dark:bg-base-900'}"
						type="button"
						aria-label={muted ? $i18n.t('Unmute') : $i18n.t('Mute')}
						on:click={toggleMute}
					>
						{#if muted}
							<!-- Mic Off icon -->
							<svg
								xmlns="http://www.w3.org/2000/svg"
								fill="none"
								viewBox="0 0 24 24"
								stroke-width="1.5"
								stroke="currentColor"
								class="size-5"
							>
								<path
									stroke-linecap="round"
									stroke-linejoin="round"
									d="M12 18.75a6 6 0 0 0 6-6v-1.5m-6 7.5a6 6 0 0 1-6-6v-1.5m6 7.5v3.75m-3.75 0h7.5M12 15.75a3 3 0 0 1-3-3V4.5a3 3 0 1 1 6 0v8.25a3 3 0 0 1-3 3Z"
								/>
								<line
									x1="3"
									y1="3"
									x2="21"
									y2="21"
									stroke="currentColor"
									stroke-width="1.5"
									stroke-linecap="round"
								/>
							</svg>
						{:else}
							<!-- Mic On icon -->
							<svg
								xmlns="http://www.w3.org/2000/svg"
								fill="none"
								viewBox="0 0 24 24"
								stroke-width="1.5"
								stroke="currentColor"
								class="size-5"
							>
								<path
									stroke-linecap="round"
									stroke-linejoin="round"
									d="M12 18.75a6 6 0 0 0 6-6v-1.5m-6 7.5a6 6 0 0 1-6-6v-1.5m6 7.5v3.75m-3.75 0h7.5M12 15.75a3 3 0 0 1-3-3V4.5a3 3 0 1 1 6 0v8.25a3 3 0 0 1-3 3Z"
								/>
							</svg>
						{/if}
					</button>
				</Tooltip>

				{#if bridge?.working}
					<Tooltip content={$i18n.t('Stop')}>
						<button
							type="button"
							aria-label={$i18n.t('Stop')}
							class="p-3 rounded-full bg-base-50 dark:bg-base-900"
							on:click={() => bridge?.stopBackend()}
						>
							<svg class="size-5" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
								<rect x="4" y="4" width="12" height="12" rx="2" />
							</svg>
						</button>
					</Tooltip>
				{/if}

				<button
					aria-label={$i18n.t('End call')}
					class="p-3 rounded-full bg-base-50 dark:bg-base-900"
					on:click={async () => {
						if (bridge) bridge.end();
						else {
							await stopAudioStream();
							await stopVideoStream();
						}

						voiceCall.set(false);
						dispatch('close');
					}}
					type="button"
				>
					<svg
						xmlns="http://www.w3.org/2000/svg"
						viewBox="0 0 20 20"
						fill="currentColor"
						class="size-5"
					>
						<path
							d="M6.28 5.22a.75.75 0 0 0-1.06 1.06L8.94 10l-3.72 3.72a.75.75 0 1 0 1.06 1.06L10 11.06l3.72 3.72a.75.75 0 1 0 1.06-1.06L11.06 10l3.72-3.72a.75.75 0 0 0-1.06-1.06L10 8.94 6.28 5.22Z"
						/>
					</svg>
				</button>
			</div>
		</div>
	</div>
{/if}
