"""Model connection diagnostics.

WHY THIS EXISTS
The Test Connection button reported `HTTP 403` for a model that failed because a
Cloudflare challenge page was returned instead of JSON. Three different faults
produced the same opaque message:

    Cloudflare challenge   -> "HTTP 403"
    key rejected           -> "HTTP 401"
    model absent upstream  -> "HTTP 404"

None of them told the user what to do, and the information needed was already in
the server log but never returned.

This module turns a raw upstream response into a classified result that names
the fault, the endpoint that produced it, and a hint that can be acted on.

DESIGN NOTES

* Classification reads the body before the status code. A 403 with an HTML
  challenge page is a different problem from a 403 with a JSON permission error,
  and only the body can tell them apart.
* `upstream_model` is reported separately from the requested id. A prefix like
  `bansos/` may be a routing hint that the upstream does not recognise as part
  of the name, which is a naming fault, not a connectivity one.
* Nothing here raises. A diagnostic that fails must still report something.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse

# Marker phrases that identify an interstitial page rather than an API answer.
# Cloudflare is the one seen in practice; the others are cheap to include and
# turn an unhelpful "HTTP 403" into "this is a bot wall" if they ever appear.
_CHALLENGE_MARKERS = (
    'just a moment',
    'challenges.cloudflare.com',
    'cf-browser-verification',
    'attention required',
    'enable javascript and cookies',
    'ddos protection by',
)

# Fault codes. Stable strings so the frontend can map them to wording without
# parsing prose.
BLOCKED = 'blocked_by_challenge'
AUTH = 'auth_rejected'
NOT_FOUND = 'model_not_found'
UNREACHABLE = 'unreachable'
NON_JSON = 'non_json_response'
RATE_LIMIT = 'rate_limited'
UPSTREAM_ERROR = 'upstream_error'
OK = 'ok'

# Phrases that identify a fault when no HTTP status is available. The proxy
# raises plain exceptions for some upstream answers, so the status regex finds
# nothing and the message is all there is to go on.
_TEXT_SIGNATURES = (
    ('model not found', NOT_FOUND),
    ('model_not_found', NOT_FOUND),
    ('no active credentials for provider', NOT_FOUND),
    ('does not exist', NOT_FOUND),
    ('not a valid model', NOT_FOUND),
    ('invalid api key', AUTH),
    ('unauthorized', AUTH),
    ('authentication failed', AUTH),
    ('forbidden', AUTH),
    ('rate limit', RATE_LIMIT),
    ('too many requests', RATE_LIMIT),
)

# Phrases that mean the transport never completed. These are the only messages
# that justify calling something unreachable.
_CONNECTION_MARKERS = (
    'clientconnectorerror',
    'cannot connect',
    'connect call failed',
    'connection refused',
    'connection reset',
    'name or service not known',
    'nodename nor servname',
    'temporary failure in name resolution',
    'timed out',
    'timeout',
    'server disconnected',
    'ssl',
)



@dataclass
class Diagnosis:
    """The outcome of one probe, in a shape a UI can render directly."""

    ok: bool
    code: str
    summary: str
    hint: str = ''
    http_status: Optional[int] = None
    endpoint: str = ''
    upstream_model: str = ''
    requested_model: str = ''
    content_type: str = ''
    body_excerpt: str = ''
    latency_ms: Optional[int] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            'ok': self.ok,
            'code': self.code,
            'summary': self.summary,
            'hint': self.hint,
            'http_status': self.http_status,
            'endpoint': self.endpoint,
            'upstream_model': self.upstream_model,
            'requested_model': self.requested_model,
            'content_type': self.content_type,
            'body_excerpt': self.body_excerpt,
            'latency_ms': self.latency_ms,
            **({'extra': self.extra} if self.extra else {}),
        }


def _excerpt(text: str, limit: int = 400) -> str:
    """Short, single-line excerpt of a body for display.

    HTML is collapsed to its title so a challenge page does not paste a page of
    markup into a toast.
    """
    if not text:
        return ''
    if '<html' in text[:400].lower():
        title = re.search(r'<title[^>]*>(.*?)</title>', text, re.I | re.S)
        if title:
            return f'<html> title: {title.group(1).strip()[:120]}'
        return '<html>'
    flat = ' '.join(text.split())
    return flat[:limit]


def looks_like_challenge(content_type: str, body: str) -> bool:
    """True when the response is a bot wall rather than an API answer.

    Requires a known marker. An HTML body with no marker is deliberately NOT
    treated as a challenge: a plain HTML page from an API URL usually means the
    base URL points at a website rather than the API, which is a different fault
    with a different fix. Conflating them sends the user looking for a proxy
    when the address is simply wrong.
    """
    low = (body or '')[:4000].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


def _provider_message(body: str) -> str:
    """Best-effort extraction of the provider's own error message."""
    try:
        data = json.loads(body)
    except Exception:
        return ''
    if not isinstance(data, dict):
        return ''
    err = data.get('error')
    if isinstance(err, dict):
        return str(err.get('message') or err.get('code') or '')[:200]
    if isinstance(err, str):
        return err[:200]
    return str(data.get('message') or data.get('detail') or '')[:200]


def explain_unlisted(
    model_id: str,
    *,
    declared_on: list[str] | None = None,
    workspace_exists: bool = False,
    workspace_active: Optional[bool] = None,
) -> tuple[str, str]:
    """Explain why a model is absent from the pool, and what to do about it.

    Three very different causes look the same from the outside:

      * nothing declares it                 -> add it to a connection's model_ids
      * a connection declares it, but a workspace row with is_active=0 shadows it
      * a connection declares it, and the connection is disabled

    The middle one is the one that wasted the most time: the model is listed on a
    working connection, so the connection looks broken, when in truth a disabled
    workspace row is hiding it.
    """
    declared_on = declared_on or []

    if workspace_exists and workspace_active is False:
        where = f' pada {", ".join(declared_on)}' if declared_on else ''
        return (
            'Model dideklarasikan pada koneksi, tetapi dinonaktifkan di workspace',
            (
                f'Model ini terdaftar{where}, namun ada baris model workspace di '
                'database dengan is_active=0. Baris itu menutupi deklarasi koneksi, '
                'sehingga model tidak masuk ke pool. Aktifkan kembali baris itu, '
                'atau hapus agar deklarasi koneksi yang dipakai.'
            ),
        )

    if declared_on:
        return (
            'Model dideklarasikan tetapi tidak masuk pool',
            (
                'Model terdaftar pada koneksi '
                + ', '.join(declared_on)
                + ', tetapi tidak muncul pada daftar model. Periksa apakah koneksi '
                'itu aktif dan apakah ada baris workspace yang menutupinya.'
            ),
        )

    return (
        'Tidak ada koneksi yang menyediakan model ini',
        (
            'Model tidak terdaftar di model_ids koneksi mana pun dan tidak '
            'diiklankan oleh endpoint mana pun. Tambahkan ke daftar model koneksi '
            'yang benar, atau periksa ejaan namanya.'
        ),
    )


def classify_text(message: str, *, endpoint: str = '', requested_model: str = '') -> Diagnosis:
    """Classify a bare error message when no HTTP status was captured.

    The proxy raises plain exceptions for some upstream answers -- "Model not
    found" arrives with no status at all. Treating every such message as
    unreachable sends the user to check DNS when the real answer is that the
    model name is wrong.
    """
    low = (message or '').lower()
    common = {
        'endpoint': endpoint,
        'requested_model': requested_model,
        'upstream_model': requested_model,
        'body_excerpt': _excerpt(message),
    }

    # A transport failure is the only thing that earns "unreachable".
    if any(marker in low for marker in _CONNECTION_MARKERS):
        return Diagnosis(
            ok=False,
            code=UNREACHABLE,
            summary='Endpoint tidak dapat dihubungi',
            hint='Periksa jaringan, DNS, atau proxy koneksi ini.',
            **common,
        )

    for phrase, code in _TEXT_SIGNATURES:
        if phrase in low:
            if code == NOT_FOUND:
                return Diagnosis(
                    ok=False,
                    code=NOT_FOUND,
                    summary='Model tidak tersedia di endpoint ini',
                    hint=(
                        'Endpoint hidup, tetapi tidak mengenali nama model ini. '
                        'Jika nama memakai prefix (mis. "bansos/"), coba tanpa prefix.'
                    ),
                    **common,
                )
            if code == AUTH:
                return Diagnosis(
                    ok=False,
                    code=AUTH,
                    summary='Kredensial ditolak endpoint ini',
                    hint='Periksa API key pada pengaturan koneksi.',
                    **common,
                )
            return Diagnosis(
                ok=False,
                code=RATE_LIMIT,
                summary='Endpoint membatasi laju permintaan',
                hint='Coba lagi nanti atau ganti koneksi.',
                **common,
            )

    return Diagnosis(
        ok=False,
        code=UPSTREAM_ERROR,
        summary='Permintaan gagal tanpa status HTTP',
        hint=(message or '')[:200],
        **common,
    )


def classify(
    *,
    status: Optional[int],
    content_type: str,
    body: str,
    endpoint: str,
    requested_model: str,
    upstream_model: str = '',
    latency_ms: Optional[int] = None,
) -> Diagnosis:
    """Map one upstream response to a fault code and an actionable hint."""
    common = {
        'http_status': status,
        'endpoint': endpoint,
        'requested_model': requested_model,
        'upstream_model': upstream_model or requested_model,
        'content_type': (content_type or '').split(';')[0],
        'body_excerpt': _excerpt(body),
        'latency_ms': latency_ms,
    }

    if status is None:
        return Diagnosis(
            ok=False,
            code=UNREACHABLE,
            summary='Endpoint tidak dapat dihubungi',
            hint='Periksa jaringan, DNS, atau proxy koneksi ini.',
            **common,
        )

    if looks_like_challenge(content_type, body):
        return Diagnosis(
            ok=False,
            code=BLOCKED,
            summary='Endpoint membalas halaman tantangan (bot wall), bukan JSON',
            hint=(
                'Server menolak permintaan otomatis sebelum sampai ke API. '
                'Pindahkan model ini ke koneksi lain, atau lewatkan permintaan '
                'melalui proxy yang tidak diblokir.'
            ),
            **common,
        )

    if status == 401 or status == 403:
        msg = _provider_message(body)
        return Diagnosis(
            ok=False,
            code=AUTH,
            summary='Kredensial ditolak endpoint ini',
            hint=(
                f'Endpoint menolak API key koneksi ini{f" ({msg})" if msg else ""}. '
                'Periksa key pada pengaturan koneksi, bukan pada model.'
            ),
            **common,
        )

    if status == 404:
        msg = _provider_message(body)
        hint = (
            'Endpoint hidup, tetapi tidak mengenali nama model ini. '
            'Jika nama memakai prefix (mis. "bansos/"), coba tanpa prefix — '
            'prefix sering dibaca sebagai nama provider, bukan bagian nama model.'
        )
        if upstream_model != requested_model:
            hint += f' Dicoba sebagai "{upstream_model}".'
        return Diagnosis(
            ok=False,
            code=NOT_FOUND,
            summary='Model tidak tersedia di endpoint ini',
            hint=hint,
            extra={'provider_message': msg} if msg else {},
            **common,
        )

    if status == 429:
        return Diagnosis(
            ok=False,
            code=RATE_LIMIT,
            summary='Endpoint membatasi laju permintaan',
            hint='Kuota endpoint sedang penuh. Coba lagi nanti atau ganti koneksi.',
            **common,
        )

    if 'json' not in (content_type or '').lower():
        return Diagnosis(
            ok=False,
            code=NON_JSON,
            summary='Endpoint membalas bukan JSON',
            hint='Kemungkinan URL dasar salah (bukan endpoint API), atau ada halaman perantara.',
            **common,
        )

    if status >= 400:
        msg = _provider_message(body)
        return Diagnosis(
            ok=False,
            code=UPSTREAM_ERROR,
            summary=f'Endpoint membalas HTTP {status}',
            hint=msg or 'Periksa log server untuk detail dari provider.',
            **common,
        )

    return Diagnosis(
        ok=True,
        code=OK,
        summary='Terhubung',
        hint='',
        **common,
    )


def endpoint_label(url: str) -> str:
    """Host of an endpoint, for a short label in a toast."""
    try:
        host = urlparse(url).hostname or url
        port = urlparse(url).port
        return f'{host}:{port}' if port else host
    except Exception:
        return url
