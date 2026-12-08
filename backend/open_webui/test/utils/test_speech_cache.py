"""Tests for utils/speech_cache.py: LRU age/size pruning and the sweep lock."""

import os
import time
from unittest.mock import patch

import pytest
from open_webui.utils import speech_cache as sc

MB = 1024 * 1024


def make(d, key, exts, size=100, age_days=0.0):
    t = time.time() - age_days * 86400
    for ext in exts:
        p = d / f'{key}{ext}'
        p.write_bytes(b'x' * (size if ext in ('.mp3', '.wav') else 10))
        os.utime(p, (t, t))


def names(d):
    return sorted(p.name for p in d.iterdir())


def test_age_bound_removes_whole_entries_incl_wav_and_mime(tmp_path):
    make(tmp_path, 'old1', ['.mp3', '.json', '.mime'], age_days=20)
    make(tmp_path, 'old2', ['.wav', '.json'], age_days=20)
    make(tmp_path, 'new1', ['.mp3', '.json', '.mime'], age_days=5)
    make(tmp_path, 'new2', ['.wav', '.json'], age_days=1)
    s = sc.prune_speech_cache_sync(14, 0, tmp_path)
    assert names(tmp_path) == ['new1.json', 'new1.mime', 'new1.mp3', 'new2.json', 'new2.wav']
    assert s['removed_files'] == 5 and s['entries'] == 2


def test_size_bound_lru_first_no_orphans(tmp_path):
    for i in range(5):
        make(tmp_path, f'k{i}', ['.mp3', '.json', '.mime'], size=MB, age_days=5 - i)
    sc.prune_speech_cache_sync(0, 3, tmp_path)
    left = names(tmp_path)
    assert left == sorted(f'k{i}{e}' for i in (3, 4) for e in ('.mp3', '.json', '.mime'))


def test_touch_keeps_replayed_entry(tmp_path):
    make(tmp_path, 'hot', ['.mp3', '.json'], age_days=20)
    make(tmp_path, 'cold', ['.mp3', '.json'], age_days=20)
    sc.touch_speech_cache_entry(tmp_path / 'hot.mp3')
    sc.prune_speech_cache_sync(14, 0, tmp_path)
    assert names(tmp_path) == ['hot.json', 'hot.mp3']


def test_zero_bounds_keep_everything(tmp_path):
    make(tmp_path, 'a', ['.mp3', '.json'], age_days=400, size=MB)
    sc.prune_speech_cache_sync(0, 0, tmp_path)
    assert names(tmp_path) == ['a.json', 'a.mp3']


def test_temp_and_unknown_files(tmp_path):
    make(tmp_path, 'k', ['.wav'], age_days=1)
    stale = tmp_path / 'k.wav.abc.tmp'
    stale.write_bytes(b'x')
    old = time.time() - 7200
    os.utime(stale, (old, old))
    fresh = tmp_path / 'j.wav.def.tmp'
    fresh.write_bytes(b'x')
    other = tmp_path / 'README.txt'
    other.write_text('keep')
    os.utime(other, (0, 0))
    (tmp_path / sc.LOCK_FILE_NAME).write_text('')
    sc.prune_speech_cache_sync(14, 1, tmp_path)
    assert names(tmp_path) == sorted(['.cleanup.lock', 'README.txt', 'j.wav.def.tmp', 'k.wav'])


def test_missing_dir(tmp_path):
    assert sc.prune_speech_cache_sync(14, 500, tmp_path / 'nope')['removed_files'] == 0


def test_lock_excludes_second_sweeper(tmp_path):
    if sc.fcntl is None:
        pytest.skip('no flock')
    with sc._sweep_lock(tmp_path) as first:
        assert first is True
        # a separate open file description contends, like another worker process
        with sc._sweep_lock(tmp_path) as second:
            assert second is False
    with sc._sweep_lock(tmp_path) as again:
        assert again is True


@pytest.mark.asyncio
async def test_prune_once_reads_config(tmp_path):
    make(tmp_path, 'old', ['.mp3', '.json'], age_days=3)

    async def fake_get(k, *a, **kw):
        return {'audio.tts.cache_max_age_days': '2', 'audio.tts.cache_max_size_mb': None}.get(k)

    with patch.object(sc, 'SPEECH_CACHE_DIR', tmp_path), patch.object(sc.Config, 'get', fake_get):
        s = await sc.prune_speech_cache_once()
    assert s['removed_files'] == 2
