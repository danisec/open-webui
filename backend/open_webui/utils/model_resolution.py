"""Which connection serves a given model, and is that answer unambiguous?

WHY THIS EXISTS
Open WebUI merges every connection's model list into one dict. When two
connections advertise the same id, the first one to be merged wins silently.
That is how `bansos/glm-5.3-flash` ended up routed to a connection that is
blocked by a bot wall, while an identical working model existed on another
connection: nothing recorded the conflict, so nothing could report it.

This module answers two questions for a model id:

    resolve(model_id) -> the connection that serves it, or the list of
                         candidates when more than one claims it

It is deliberately read-only and does not change routing. Naming a conflict is
the fix; silently picking a winner is what caused the confusion.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

import aiohttp

log = logging.getLogger(__name__)

# A model list should answer quickly; a hung connection must not stall a test.
_LIST_TIMEOUT = aiohttp.ClientTimeout(total=25, connect=10)


@dataclass
class Candidate:
    """One connection that claims a model."""

    idx: int
    url: str
    via: str  # 'declared' (model_ids in config) or 'advertised' (/v1/models)
    enabled: bool = True


@dataclass
class Resolution:
    model_id: str
    candidates: list[Candidate] = field(default_factory=list)
    declared: list[Candidate] = field(default_factory=list)
    advertised: list[Candidate] = field(default_factory=list)

    @property
    def ambiguous(self) -> bool:
        return len(self.candidates) > 1

    @property
    def found(self) -> bool:
        return bool(self.candidates)

    @property
    def best(self) -> Optional[Candidate]:
        """The connection a request would actually use.

        Declared entries win over advertised ones because a connection with an
        explicit `model_ids` list does not consult `/v1/models` at all, so its
        declaration is the authoritative statement. Among equals the lowest
        index wins, matching the merge order in get_all_models().
        """
        if not self.candidates:
            return None
        declared = [c for c in self.candidates if c.via == 'declared']
        pool = declared or self.candidates
        return sorted(pool, key=lambda c: c.idx)[0]

    def to_dict(self) -> dict:
        return {
            'model_id': self.model_id,
            'found': self.found,
            'ambiguous': self.ambiguous,
            'candidates': [
                {'idx': c.idx, 'url': c.url, 'via': c.via, 'enabled': c.enabled}
                for c in self.candidates
            ],
        }


async def _fetch_advertised(session: aiohttp.ClientSession, url: str, key: str) -> tuple[Optional[set], str]:
    """Model ids a connection advertises. Returns (ids, error)."""
    try:
        async with session.get(
            f'{url.rstrip("/")}/models',
            headers={'Authorization': f'Bearer {key}'} if key else {},
            timeout=_LIST_TIMEOUT,
        ) as r:
            ctype = r.headers.get('Content-Type', '')
            text = await r.text()
            if r.status != 200:
                return None, f'HTTP {r.status}'
            if 'json' not in ctype.lower():
                return None, f'non-JSON ({ctype.split(";")[0]})'
            data = json.loads(text)
            ids = {m.get('id') for m in (data.get('data') or []) if m.get('id')}
            return ids, ''
    except Exception as exc:
        return None, f'{type(exc).__name__}: {exc}'


async def resolve_model(
    model_id: str,
    *,
    base_urls: list[str],
    api_configs: dict[str, dict],
    keys: list[str],
    probe_advertised: bool = True,
) -> Resolution:
    """Find every connection that could serve `model_id`.

    Declared `model_ids` are checked first and are authoritative: a connection
    configured that way never asks the upstream for a list. Only connections
    without a declared list are probed, and a probe failure is treated as
    "cannot confirm", never as "not found", so a flaky endpoint does not make a
    model look missing.
    """
    result = Resolution(model_id=model_id)

    for idx, url in enumerate(base_urls):
        config = api_configs.get(str(idx), api_configs.get(url, {})) or {}
        if config.get('enable') is False:
            continue
        declared_ids = config.get('model_ids') or []
        if model_id in declared_ids:
            cand = Candidate(idx=idx, url=url, via='declared')
            result.declared.append(cand)
            result.candidates.append(cand)

    if not probe_advertised:
        return result

    targets = []
    for idx, url in enumerate(base_urls):
        config = api_configs.get(str(idx), api_configs.get(url, {})) or {}
        if config.get('enable') is False:
            continue
        # A connection with an explicit list does not advertise anything.
        if config.get('model_ids'):
            continue
        targets.append((idx, url, config))

    if not targets:
        return result

    async with aiohttp.ClientSession(trust_env=True) as session:
        gathered = await asyncio.gather(
            *(
                _fetch_advertised(session, url, (keys[idx] if idx < len(keys) else '') or '')
                for idx, url, _ in targets
            ),
            return_exceptions=True,
        )

    for (idx, url, _), outcome in zip(targets, gathered):
        if isinstance(outcome, Exception):
            log.debug('model list probe failed for %s: %s', url, outcome)
            continue
        ids, err = outcome
        if ids is None:
            log.debug('model list unavailable for %s: %s', url, err)
            continue
        if model_id in ids:
            cand = Candidate(idx=idx, url=url, via='advertised')
            result.advertised.append(cand)
            if not any(c.idx == idx and c.via == 'declared' for c in result.candidates):
                result.candidates.append(cand)

    return result
