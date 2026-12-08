"""Tests for local Whisper in routers/audio: warmup/lazy loading and the
fallback-language retry for unconvincing auto-detected decodes."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import open_webui.routers.audio as audio
import pytest


def cfg(values):
    async def fake_get(k, *a, **kw):
        return values.get(k)

    return fake_get


@pytest.mark.asyncio
async def test_ensure_loads_once_under_concurrency():
    app = SimpleNamespace(state=SimpleNamespace(faster_whisper_model=None))
    calls = []

    def fake_set(model, auto_update=False):
        calls.append(model)
        time.sleep(0.2)
        return object()

    with (
        patch.object(audio, 'set_faster_whisper_model', fake_set),
        patch.object(audio.Config, 'get', cfg({'audio.stt.whisper_model': 'base'})),
    ):
        a, b = await asyncio.gather(audio.ensure_faster_whisper_model(app), audio.ensure_faster_whisper_model(app))
    assert a is b and calls == ['base']


@pytest.mark.asyncio
async def test_warmup_skips_when_external_engine_and_never_raises():
    app = SimpleNamespace(state=SimpleNamespace(faster_whisper_model=None))
    with patch.object(audio.Config, 'get', cfg({'audio.stt.engine': 'openai', 'audio.stt.whisper_model': 'base'})):
        await audio.warm_faster_whisper_model(app)
    assert app.state.faster_whisper_model is None

    def boom(*a, **k):
        raise RuntimeError('no model')

    with (
        patch.object(audio, 'USE_SLIM', False),
        patch.object(audio, 'set_faster_whisper_model', boom),
        patch.object(audio.Config, 'get', cfg({'audio.stt.engine': '', 'audio.stt.whisper_model': 'base'})),
    ):
        await audio.warm_faster_whisper_model(app)
    assert app.state.faster_whisper_model is None


@pytest.mark.asyncio
async def test_warmup_loads_model_and_vad():
    app = SimpleNamespace(state=SimpleNamespace(faster_whisper_model=None))
    sentinel = object()
    vad_calls = []
    with (
        patch.object(audio, 'USE_SLIM', False),
        patch.object(audio, 'WHISPER_VAD_FILTER', True),
        patch.object(audio, 'set_faster_whisper_model', lambda m, a=False: sentinel),
        patch('faster_whisper.vad.get_vad_model', lambda: vad_calls.append(1)),
        patch.object(audio.Config, 'get', cfg({'audio.stt.engine': '', 'audio.stt.whisper_model': 'base'})),
    ):
        await audio.warm_faster_whisper_model(app)
    assert app.state.faster_whisper_model is sentinel and vad_calls == [1]


class FakeModel:
    def __init__(self, table):
        self.table = table  # language -> (text, logprob, detected)
        self.calls = []

    def transcribe(self, path, **kw):
        lang = kw['language']
        self.calls.append((lang, kw['temperature'], kw['condition_on_previous_text']))
        text, lp, det = self.table[lang]
        segs = [] if lp is None else [SimpleNamespace(text=text, avg_logprob=lp)]
        return iter(segs), SimpleNamespace(language=det, language_probability=0.9)


async def run(model, requested, fallback, tmp_path):
    app = SimpleNamespace(state=SimpleNamespace(faster_whisper_model=model))
    req = SimpleNamespace(app=app)
    with (
        patch.object(audio, 'WHISPER_LANGUAGE_FALLBACK', fallback),
        patch.object(audio, 'WHISPER_LANGUAGE_RETRY_LOGPROB', -0.4),
    ):
        return (await audio._transcribe_whisper(req, 'f.wav', [requested, None], str(tmp_path), 'x'))['text']


@pytest.mark.asyncio
async def test_retry_replaces_unconvincing_decode(tmp_path):
    m = FakeModel({None: ('Bisa kita berbual', -0.93, 'id'), 'en': ('Can we just chat', -0.26, 'en')})
    assert await run(m, None, ['en'], tmp_path) == 'Can we just chat'
    assert m.calls == [(None, 0.0, False), ('en', 0.0, False)]


@pytest.mark.asyncio
async def test_no_retry_when_confident_pinned_or_detected_same(tmp_path):
    m = FakeModel({None: ('Hello', -0.2, 'en'), 'en': ('Hello', -0.2, 'en')})
    assert await run(m, None, ['en'], tmp_path) == 'Hello' and len(m.calls) == 1
    m = FakeModel({'en': ('Hello', -0.9, 'en')})
    assert await run(m, 'en', ['id'], tmp_path) == 'Hello' and len(m.calls) == 1
    m = FakeModel({None: ('Hello', -0.9, 'en')})
    assert await run(m, None, ['en'], tmp_path) == 'Hello' and len(m.calls) == 1


@pytest.mark.asyncio
async def test_keep_original_when_retry_worse_or_silent(tmp_path):
    m = FakeModel({None: ('Hello', -0.6, 'en'), 'id': ('Halo', -0.8, 'id')})
    assert await run(m, None, ['id'], tmp_path) == 'Hello'
    m = FakeModel({None: ('', None, 'en')})
    assert await run(m, None, ['id'], tmp_path) == ''
