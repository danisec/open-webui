"""Periodic cleanup for the speech cache.

Every synthesized utterance is written to ``data/cache/audio/speech`` and was
never removed: no TTL, no size cap, no admin endpoint. With heavy Read Aloud use
the directory grew by 25-50 MB a day.

An entry is all files sharing one cache key (the part of the name before the
first dot):

- ``<key>.mp3`` - audio (most engines)
- ``<key>.wav`` - audio (``openai-realtime``)
- ``<key>.json`` - the request payload
- ``<key>.mime`` - the upstream content type (``USE_SLIM``, needed to serve it)

The cache is a pure performance shortcut: a missing entry costs one synthesis
(~1.9s) instead of a cache hit (~0.015s) and nothing else, so evicting entries
is always safe. Two bounds are applied, least recently used first:

1. age  - drop entries not used for ``audio.tts.cache_max_age_days``
2. size - while the cache exceeds ``audio.tts.cache_max_size_mb``, drop the
          least recently used entries

A cache hit refreshes the audio file's mtime (``touch_speech_cache_entry``), and
an entry's age is its newest file, so audio that is still being replayed stays.
Files of an entry are always removed together so no orphan sidecar is left.
``*.tmp`` files left by an interrupted ``openai-realtime`` write are removed
once they are an hour old.

Every worker process runs the loop; a non-blocking ``flock`` on a lock file in
the cache directory lets only one of them sweep at a time, and every filesystem
operation tolerates files vanishing underneath it.
"""

import asyncio
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path

from open_webui.config import CACHE_DIR
from open_webui.models.config import Config

try:
    import fcntl
except ImportError:  # Windows: no flock, sweeps may overlap (still safe).
    fcntl = None

log = logging.getLogger(__name__)

SPEECH_CACHE_DIR = CACHE_DIR / 'audio' / 'speech'

# Hourly: a single scandir is cheap, and frequent enough that a busy hour cannot
# overshoot the size bound by much.
CLEANUP_INTERVAL_SECONDS = int(os.getenv('SPEECH_CACHE_CLEANUP_INTERVAL', '3600'))
# Let the app finish starting before walking a possibly large directory.
INITIAL_DELAY_SECONDS = int(os.getenv('SPEECH_CACHE_CLEANUP_INITIAL_DELAY', '300'))

DEFAULT_MAX_AGE_DAYS = 14
DEFAULT_MAX_SIZE_MB = 500

ENTRY_SUFFIXES = frozenset({'.mp3', '.wav', '.json', '.mime'})
TEMP_SUFFIX = '.tmp'
TEMP_MAX_AGE_SECONDS = 3600
LOCK_FILE_NAME = '.cleanup.lock'


def touch_speech_cache_entry(path: Path) -> None:
    """Mark a cache entry as used now. Best effort: a failure only shortens its life."""
    try:
        os.utime(path)
    except OSError:
        pass


def _stat(path: Path):
    try:
        return path.stat()
    except OSError:
        return None


def _scan(cache_dir: Path) -> tuple[list[tuple[float, int, list[Path]]], list[Path]]:
    """Return (entries, temp_files); entries are (mtime, size, files), least recently used first."""
    try:
        paths = [p for p in cache_dir.iterdir() if p.is_file()]
    except OSError:
        return [], []

    grouped: dict[str, list[Path]] = {}
    temp_files: list[Path] = []
    for path in paths:
        if path.name.endswith(TEMP_SUFFIX):
            temp_files.append(path)
        elif path.suffix in ENTRY_SUFFIXES and not path.name.startswith('.'):
            grouped.setdefault(path.name.split('.', 1)[0], []).append(path)

    entries = []
    for files in grouped.values():
        stats = [st for st in (_stat(f) for f in files) if st is not None]
        if not stats:
            continue
        entries.append(
            (
                max(st.st_mtime for st in stats),
                sum(st.st_size for st in stats),
                files,
            )
        )

    entries.sort(key=lambda entry: entry[0])
    return entries, temp_files


def _remove(files: list[Path]) -> int:
    removed = 0
    for path in files:
        try:
            path.unlink()
            removed += 1
        except FileNotFoundError:
            # Another worker (or a concurrent sweep) got there first.
            pass
        except OSError as e:
            log.debug('Could not remove speech cache file %s: %s', path, e)
    return removed


def prune_speech_cache_sync(max_age_days: int, max_size_mb: int, cache_dir: Path | None = None) -> dict:
    """Apply the age and size bounds once. Returns a summary for logging."""
    cache_dir = cache_dir or SPEECH_CACHE_DIR
    entries, temp_files = _scan(cache_dir)

    now = time.time()
    max_age_seconds = max(0, max_age_days) * 86400
    max_size_bytes = max(0, max_size_mb) * 1024 * 1024

    removed_files = 0
    freed_bytes = 0

    stale_temp = [p for p in temp_files if (st := _stat(p)) is not None and now - st.st_mtime > TEMP_MAX_AGE_SECONDS]
    removed_files += _remove(stale_temp)

    if max_age_seconds > 0:
        survivors = []
        for mtime, size, files in entries:
            if now - mtime > max_age_seconds:
                removed_files += _remove(files)
                freed_bytes += size
            else:
                survivors.append((mtime, size, files))
        entries = survivors

    if max_size_bytes > 0:
        total = sum(size for _, size, _ in entries)
        index = 0
        while total > max_size_bytes and index < len(entries):
            _, size, files = entries[index]
            removed_files += _remove(files)
            total -= size
            freed_bytes += size
            index += 1
        entries = entries[index:]

    return {
        'entries': len(entries),
        'removed_files': removed_files,
        'freed_mb': round(freed_bytes / 1024 / 1024, 1),
        'remaining_mb': round(sum(size for _, size, _ in entries) / 1024 / 1024, 1),
    }


@contextmanager
def _sweep_lock(cache_dir: Path):
    """Yield True when this process may sweep; False when another worker holds the lock."""
    if fcntl is None:
        yield True
        return
    try:
        handle = open(cache_dir / LOCK_FILE_NAME, 'a+')
    except OSError:
        yield True
        return
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _locked_prune(max_age_days: int, max_size_mb: int) -> dict | None:
    with _sweep_lock(SPEECH_CACHE_DIR) as acquired:
        if not acquired:
            return None
        return prune_speech_cache_sync(max_age_days, max_size_mb)


def _as_int(value, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


async def prune_speech_cache_once() -> dict | None:
    """Read the configured bounds and prune once; None when another worker is sweeping."""
    max_age_days = _as_int(await Config.get('audio.tts.cache_max_age_days'), DEFAULT_MAX_AGE_DAYS)
    max_size_mb = _as_int(await Config.get('audio.tts.cache_max_size_mb'), DEFAULT_MAX_SIZE_MB)

    # Zero (or negative) disables a bound; both zero keeps everything.
    if max_age_days <= 0 and max_size_mb <= 0:
        return {'entries': 0, 'removed_files': 0, 'freed_mb': 0.0, 'remaining_mb': 0.0}
    return await asyncio.to_thread(_locked_prune, max_age_days, max_size_mb)


async def periodic_speech_cache_cleanup():
    """Background loop, started from the main.py lifespan of every worker."""
    await asyncio.sleep(INITIAL_DELAY_SECONDS)
    while True:
        try:
            summary = await prune_speech_cache_once()
            if summary is None:
                log.debug('Speech cache prune skipped: another worker is sweeping')
            elif summary['removed_files']:
                log.info(
                    'Speech cache pruned: removed %s file(s), freed %s MB, %s MB remaining',
                    summary['removed_files'],
                    summary['freed_mb'],
                    summary['remaining_mb'],
                )
            else:
                log.debug('Speech cache prune: nothing to remove (%s MB)', summary['remaining_mb'])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('Speech cache cleanup failed')
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
