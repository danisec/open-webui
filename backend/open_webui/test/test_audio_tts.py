"""Tests for the TTS side of routers/audio: base-URL round-robin, the canonical
speech cache key, cache-hit handling and the upstream health probe."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import open_webui.routers.audio as audio
import pytest
from aiohttp import web


def cfg(values):
    async def fake_get(k, *a, **kw):
        return values.get(k)

    return fake_get


def test_split_base_urls():
    assert audio._split_base_urls(' http://a:1/v1/, http://b:1/v1 ,http://a:1/v1,') == [
        'http://a:1/v1',
        'http://b:1/v1',
    ]
    assert audio._split_base_urls(None) == []
    assert audio._split_base_urls('') == []


@pytest.mark.asyncio
async def test_candidates_rotate():
    async def fake_get(key, *a, **k):
        return 'http://a/v1,http://b/v1,http://c/v1'

    audio._tts_rr_index = 0
    with patch.object(audio.Config, 'get', fake_get):
        firsts = [(await audio._tts_base_url_candidates()) for _ in range(4)]
    assert [c[0] for c in firsts] == ['http://a/v1', 'http://b/v1', 'http://c/v1', 'http://a/v1']
    assert firsts[1] == ['http://b/v1', 'http://c/v1', 'http://a/v1']


@pytest.mark.asyncio
async def test_single_url_no_rotation():
    async def fake_get(key, *a, **k):
        return 'http://only/v1/'

    with patch.object(audio.Config, 'get', fake_get):
        assert await audio._tts_base_url_candidates() == ['http://only/v1']
        assert await audio._tts_primary_base_url() == 'http://only/v1'


BASE = {
    'audio.tts.voice': 'alloy',
    'audio.tts.model': 'tts-1',
    'audio.tts.openai.api_base_url': 'http://a/v1,http://b/v1',
    'audio.tts.openai.params': {'response_format': 'mp3', 'speed': 1.0},
    'audio.tts.azure.speech_output_format': 'audio-24khz-160kbitrate-mono-mp3',
    'audio.tts.azure.speech_base_url': '',
    'audio.tts.azure.speech_region': 'eastus',
    'audio.tts.mistral.api_base_url': '',
}


async def key(body, engine='openai', **overrides):
    cfg = {**BASE, **overrides}

    async def fake_get(k, *a, **kw):
        return cfg.get(k)

    with patch.object(audio.Config, 'get', fake_get):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return await audio._speech_cache_name(engine, raw)


@pytest.mark.asyncio
async def test_key_ignores_formatting_and_order():
    a = await key(b'{"input":"Hi there","voice":"F1"}')
    b = await key(b'{ "voice" : "F1",\n "input": "Hi there" }')
    c = await key({'input': 'Hi there', 'voice': 'F1', 'model': 'whatever'})
    assert a == b == c


@pytest.mark.asyncio
async def test_key_folds_default_voice():
    assert await key({'input': 'x'}) == await key({'input': 'x', 'voice': 'alloy'})
    # elevenlabs/mistral do not fall back to the configured voice
    assert await key({'input': 'x'}, engine='mistral') != await key({'input': 'x', 'voice': 'alloy'}, engine='mistral')


@pytest.mark.asyncio
async def test_key_changes_with_audio_affecting_inputs():
    base = await key({'input': 'x', 'voice': 'v'})
    variants = [
        await key({'input': 'y', 'voice': 'v'}),
        await key({'input': 'x', 'voice': 'w'}),
        await key({'input': 'x', 'voice': 'v', 'speed': 1.5}),
        await key({'input': 'x', 'voice': 'v'}, engine='azure'),
        await key({'input': 'x', 'voice': 'v'}, **{'audio.tts.model': 'tts-2'}),
        await key({'input': 'x', 'voice': 'v'}, **{'audio.tts.openai.params': {'response_format': 'wav'}}),
        await key({'input': 'x', 'voice': 'v'}, **{'audio.tts.openai.api_base_url': 'http://c/v1'}),
        await key(
            {'input': 'x', 'voice': 'v'}, **{'audio.tts.azure.speech_output_format': 'riff-24khz-16bit-mono-pcm'}
        ),
        await key({'input': 'x', 'voice': 'v'}, **{'audio.tts.azure.speech_base_url': 'https://custom.example'}),
        await key({'input': 'x', 'voice': 'v'}, **{'audio.tts.azure.speech_region': 'westus'}),
        await key({'input': 'x', 'voice': 'v'}, **{'audio.tts.mistral.api_base_url': 'https://m.example/v1'}),
    ]
    assert base not in variants
    assert len(set(variants)) == len(variants)


@pytest.mark.asyncio
async def test_key_stable_for_param_order_and_url_order():
    a = await key({'input': 'x'}, **{'audio.tts.openai.params': {'a': 1, 'b': {'c': 2, 'd': 3}}})
    b = await key({'input': 'x'}, **{'audio.tts.openai.params': {'b': {'d': 3, 'c': 2}, 'a': 1}})
    assert a == b
    assert await key({'input': 'x'}, **{'audio.tts.openai.api_base_url': 'http://b/v1, http://a/v1/'}) == await key(
        {'input': 'x'}
    )


@pytest.mark.asyncio
async def test_key_tolerates_bad_body():
    assert await key(b'not json') == await key(b'')
    assert await key(b'[1,2]') == await key(b'{}')


@pytest.mark.asyncio
async def test_key_slim_flag():
    a = await key({'input': 'x'})
    with patch.object(audio, 'USE_SLIM', not audio.USE_SLIM):
        b = await key({'input': 'x'})
    assert a != b


@pytest.mark.asyncio
async def test_cached_speech_slim_needs_mime(tmp_path):
    f = tmp_path / 'k.mp3'
    assert await audio._cached_speech(f, 'openai') == (False, None)
    f.write_bytes(b'x')
    with patch.object(audio, 'USE_SLIM', True):
        assert await audio._cached_speech(f, 'openai') == (False, None)
        (tmp_path / 'k.mime').write_text('audio/ogg')
        assert await audio._cached_speech(f, 'openai') == (True, 'audio/ogg')
    with patch.object(audio, 'USE_SLIM', False):
        assert await audio._cached_speech(f, 'openai') == (True, None)
        w = tmp_path / 'k.wav'
        w.write_bytes(b'x')
        assert await audio._cached_speech(w, 'openai-realtime') == (True, 'audio/wav')


def test_classify():
    assert audio._classify_tts_probe(200, None, True)[0]
    assert audio._classify_tts_probe(405, None, True)[0]
    assert not audio._classify_tts_probe(401, None, True)[0]
    assert not audio._classify_tts_probe(404, None, True)[0]
    assert audio._classify_tts_probe(404, None, False)[0]
    assert not audio._classify_tts_probe(503, None, True)[0]
    ok, reason = audio._classify_tts_probe(None, 'connection refused', True)
    assert not ok and 'refused' in reason


@pytest.mark.asyncio
async def test_health_probe_live_server_and_dead_port():
    async def speech(request):
        return web.Response(status=405)

    app = web.Application()
    app.router.add_route('POST', '/v1/audio/speech', speech)
    app.router.add_route('OPTIONS', '/v1/audio/speech', speech)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        audio._TTS_HEALTH_CACHE.update({'at': 0.0, 'value': None})
        audio._tts_rr_index = 0
        values = {
            'audio.tts.engine': 'openai',
            'audio.tts.openai.api_base_url': f'http://127.0.0.1:1/v1,http://127.0.0.1:{port}/v1',
        }
        with patch.object(audio.Config, 'get', cfg(values)):
            admin = await audio.get_tts_health(None, SimpleNamespace(role='admin'))
            user = await audio.get_tts_health(None, SimpleNamespace(role='user'))
        assert admin['available'] and len(admin['checked']) == 2 and '127.0.0.1:1' in admin['detail']
        assert user['available'] and user['cached'] and user['checked'] == [] and '127.0.0.1' not in user['detail']
        assert audio._tts_rr_index == 0  # probe did not advance round-robin

        audio._TTS_HEALTH_CACHE.update({'at': 0.0, 'value': None})
        with patch.object(
            audio.Config, 'get', cfg({**values, 'audio.tts.openai.api_base_url': 'http://127.0.0.1:1/v1'})
        ):
            down = await audio.get_tts_health(None, SimpleNamespace(role='user'))
        assert not down['available'] and 'refused' in down['detail']

        audio._TTS_HEALTH_CACHE.update({'at': 0.0, 'value': None})
        with patch.object(audio.Config, 'get', cfg({'audio.tts.engine': 'openai-realtime'})):
            assert (await audio.get_tts_health(None, SimpleNamespace(role='user')))['available']
    finally:
        await runner.cleanup()
        audio._TTS_HEALTH_CACHE.update({'at': 0.0, 'value': None})
