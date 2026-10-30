"""Guard the Alembic revision graph.

A duplicate revision id makes the whole app fail to start: Alembic reports
"Cycle is detected in revisions" and the container exits. That happened while
building this feature -- `a1b2c3d4e5f6` was already taken by an unrelated
migration -- and it is invisible in code review because the ids are opaque.

These tests fail the build instead of production.
"""

import re
from pathlib import Path

def _versions_dir() -> Path:
    """Locate the migrations directory whether run in-place or from a copy."""
    import os

    override = os.environ.get('OWUI_SRC')
    if override:
        cand = Path(override) / 'open_webui' / 'migrations' / 'versions'
        if cand.is_dir():
            return cand
    here = Path(__file__).resolve()
    for parent in here.parents:
        for prefix in ('', 'backend/'):
            cand = parent / prefix / 'open_webui' / 'migrations' / 'versions'
            if cand.is_dir():
                return cand
    raise AssertionError(f'migrations/versions not found above {here}')


VERSIONS = _versions_dir()


def parse():
    revs = {}
    for f in VERSIONS.glob('*.py'):
        text = f.read_text()
        rev = re.search(r"^revision(?::\s*str)?\s*=\s*['\"]([^'\"]+)", text, re.M)
        down = re.search(r"^down_revision(?::\s*[^=]+)?\s*=\s*['\"]([^'\"]+)", text, re.M)
        if rev:
            revs[rev.group(1)] = {
                'file': f.name,
                'down': down.group(1) if down else None,
            }
    return revs


REVS = parse()


def test_versions_dir_found():
    assert VERSIONS.is_dir(), f'not a directory: {VERSIONS}'
    assert REVS, 'no revisions parsed'


def test_no_duplicate_revision_ids():
    """Every revision id must be unique across files.

    A duplicate silently forks the graph; Alembic then reports a cycle because
    two nodes claim the same identity.
    """
    seen = {}
    dupes = []
    for f in VERSIONS.glob('*.py'):
        text = f.read_text()
        rev = re.search(r"^revision(?::\s*str)?\s*=\s*['\"]([^'\"]+)", text, re.M)
        if not rev:
            continue
        rid = rev.group(1)
        if rid in seen:
            dupes.append((rid, seen[rid], f.name))
        seen[rid] = f.name
    assert not dupes, f'duplicate revision ids: {dupes}'


def test_single_head():
    """Exactly one head, or `alembic upgrade head` is ambiguous."""
    referenced = {v['down'] for v in REVS.values() if v['down']}
    heads = [rid for rid in REVS if rid not in referenced]
    assert len(heads) == 1, f'expected 1 head, got {heads}: {[REVS[h]["file"] for h in heads]}'


def test_no_cycle_from_any_node():
    """Walking down_revision from every node must terminate."""
    for start in REVS:
        seen = set()
        cur = start
        while cur:
            assert cur not in seen, f'cycle reached from {start} at {cur}'
            seen.add(cur)
            node = REVS.get(cur)
            if not node:
                break
            cur = node['down']


def test_every_down_revision_exists():
    """A down_revision pointing at a missing id breaks the chain."""
    missing = [
        (rid, v['down'])
        for rid, v in REVS.items()
        if v['down'] and v['down'] not in REVS
    ]
    assert not missing, f'dangling down_revision: {missing}'


def test_api_usage_migration_is_present():
    """The table this feature depends on must actually ship."""
    assert 'b3c4d5e6f7a8' in REVS, 'api_usage migration missing'
    assert 'create_api_usage_table' in REVS['b3c4d5e6f7a8']['file']
