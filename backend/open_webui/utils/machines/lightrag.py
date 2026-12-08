"""LightRAG auto-indexing of files uploaded into a machine's workspace.

A file a user uploads through the machine proxy (`POST .../files/upload`) is
forwarded to LightRAG in the background, in a workspace named after the
uploader's user id, and removed again when it is deleted through the proxy
(`DELETE .../files/delete`). Uploads tied to a saved chat are also remembered in
the `terminal_upload` registry, which the chat-delete cleanup and the bridge
sweep read. See docs/lightrag-autoindex.md.

The upload body streams to the machine; `UploadCopy` keeps a copy of it on the
way (in memory, spilling to a temporary file) so it can be forwarded once the
machine has accepted it. Every step here only logs on failure: indexing is a
side effect and must never fail the upload.
"""

import asyncio
import logging
import posixpath
import tempfile
import time
from collections.abc import AsyncIterator
from typing import Optional

import aiohttp
from open_webui.env import (
    LIGHTRAG_INDEX_EXTS,
    LIGHTRAG_INDEX_MAX_MB,
    LIGHTRAG_INDEX_TIMEOUT,
    LIGHTRAG_INDEX_TOKEN,
    LIGHTRAG_INDEX_URL,
    LIGHTRAG_SKIP_KG_OVER_MB,
)
from open_webui.utils.chat_id import is_saved_chat_id
from open_webui.utils.json_codec import JSONCodec
from starlette.background import BackgroundTask

log = logging.getLogger(__name__)

MB = 1024 * 1024
UPLOAD_COPY_MEMORY_BYTES = 8 * MB
READ_CHUNK_BYTES = 256 * 1024


def _headers(workspace: str) -> dict:
    headers = {'Accept': 'application/json', 'LIGHTRAG-WORKSPACE': workspace}
    if LIGHTRAG_INDEX_TOKEN:
        headers['Authorization'] = f'Bearer {LIGHTRAG_INDEX_TOKEN}'
    return headers


def _is_upload(request, safe_path: str) -> bool:
    return request.method == 'POST' and safe_path.endswith('files/upload')


class UploadCopy:
    """A copy of an upload body, taken while it streams to the machine."""

    def __init__(self, limit: int) -> None:
        self.file = tempfile.SpooledTemporaryFile(max_size=UPLOAD_COPY_MEMORY_BYTES)
        self.limit = limit
        self.size = 0
        self.complete = True

    async def tee(self, stream: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in stream:
            if self.complete:
                if self.size + len(chunk) > self.limit:
                    # Too large to index; keep streaming to the machine, drop the copy.
                    self.complete = False
                    self.file.close()
                else:
                    await asyncio.to_thread(self.file.write, chunk)
            self.size += len(chunk)
            yield chunk

    def close(self) -> None:
        self.file.close()


def capture_upload(request, safe_path: str) -> Optional[UploadCopy]:
    """An UploadCopy for an upload LightRAG should index, else None."""
    if not LIGHTRAG_INDEX_URL or not _is_upload(request, safe_path):
        return None
    limit = int(LIGHTRAG_INDEX_MAX_MB * MB)
    try:
        if int(request.headers.get('content-length') or 0) > limit:
            return None
    except ValueError:
        pass
    return UploadCopy(limit)


async def after_proxy(
    request,
    safe_path: str,
    status_code: int,
    response_body: bytes,
    *,
    user_id: str,
    chat_id: Optional[str],
    upload: Optional[UploadCopy],
) -> Optional[BackgroundTask]:
    """Side effects of a proxied machine request; returns the task to run after the response.

    A successful upload is recorded for the chat and forwarded to LightRAG. A
    successful file delete removes the document from LightRAG. Deleting a
    directory is left to the bridge's reconciliation sweep, which still knows
    which files were inside.
    """
    if _is_upload(request, safe_path) and status_code == 200:
        uploaded_path = None
        try:
            uploaded = JSONCodec.loads(response_body)
            uploaded_path = uploaded.get('path') if isinstance(uploaded, dict) else None
        except Exception:
            log.debug('Could not read machine upload response for chat %s', chat_id)

        if isinstance(uploaded_path, str) and uploaded_path.startswith('/'):
            if is_saved_chat_id(chat_id):
                await record_machine_upload(chat_id, user_id, uploaded_path)
            if upload and upload.complete:
                return BackgroundTask(
                    forward_upload_to_lightrag,
                    upload,
                    request.headers.get('content-type'),
                    user_id,
                    posixpath.basename(uploaded_path),
                )

    if upload:
        upload.close()

    if LIGHTRAG_INDEX_URL and status_code < 300 and request.method == 'DELETE' and safe_path.endswith('files/delete'):
        deleted_path = (request.query_params.get('path') or '').strip()
        if deleted_path.startswith('/'):
            return BackgroundTask(delete_upload_from_lightrag, user_id, deleted_path)
    return None


async def record_machine_upload(chat_id: str, user_id: str, path: str) -> None:
    """Remember a file uploaded into a machine workspace, keyed by chat.

    Uploads with chat_uploads=filesystem bypass Open WebUI's file table, so this
    registry is what lets the cleanup find the workspace copy later.
    """
    from open_webui.internal.db import get_async_db_context
    from sqlalchemy import text

    if not chat_id or not path:
        return
    try:
        async with get_async_db_context() as db:
            await db.execute(
                text(
                    'INSERT INTO terminal_upload (id, chat_id, user_id, path, created_at) '
                    'SELECT :id, :chat_id, :user_id, :path, :ts '
                    'WHERE NOT EXISTS (SELECT 1 FROM terminal_upload WHERE chat_id = :chat_id AND path = :path)'
                ),
                {
                    'id': f'{chat_id}:{path}',
                    'chat_id': chat_id,
                    'user_id': user_id or '',
                    'path': path,
                    'ts': int(time.time()),
                },
            )
            await db.commit()
    except Exception:
        log.exception('Failed to record machine upload for chat %s', chat_id)


def skip_kg_filename(filename: str) -> Optional[str]:
    """The filename carrying LightRAG's skip-KG hint (``name.[-!].ext``), or None."""
    stem, ext = posixpath.splitext(filename)
    if not stem or stem.endswith('.[-!]'):
        return None
    return f'{stem}.[-!]{ext}'


async def _read_copy(upload: UploadCopy, replace: Optional[tuple[bytes, bytes]]) -> AsyncIterator[bytes]:
    await asyncio.to_thread(upload.file.seek, 0)
    first = True
    while chunk := await asyncio.to_thread(upload.file.read, READ_CHUNK_BYTES):
        if first and replace:
            chunk = chunk.replace(*replace, 1)
        first = False
        yield chunk


async def forward_upload_to_lightrag(
    upload: UploadCopy, content_type: Optional[str], workspace: str, filename: str
) -> None:
    """Index an uploaded file in LightRAG, in the uploader's own workspace.

    The client's multipart body is forwarded as it was: the machine upload and
    LightRAG's ``/documents/upload`` both take a single ``file`` part. Files at
    or above LIGHTRAG_SKIP_KG_OVER_MB get LightRAG's skip-KG filename hint,
    which it reads from the filename since the endpoint takes no option for it.
    A 409 means the workspace already holds that filename: a success here.
    """
    try:
        if not LIGHTRAG_INDEX_URL or not upload.size or not workspace:
            return
        ext = posixpath.splitext(filename)[1].lower().lstrip('.')
        if LIGHTRAG_INDEX_EXTS and ext not in LIGHTRAG_INDEX_EXTS:
            log.debug('LightRAG index skipped for %s: extension not indexed', filename)
            return

        replace = None
        size_mb = upload.size / MB
        hinted = skip_kg_filename(filename)
        if LIGHTRAG_SKIP_KG_OVER_MB and size_mb >= LIGHTRAG_SKIP_KG_OVER_MB and hinted:
            # The hint goes into the part's Content-Disposition, near the start of the body.
            await asyncio.to_thread(upload.file.seek, 0)
            head = await asyncio.to_thread(upload.file.read, READ_CHUNK_BYTES)
            old = f'filename="{filename}"'.encode()
            if old in head:
                replace = (old, f'filename="{hinted}"'.encode())
                log.info('LightRAG: %s is %.1f MB, indexing without knowledge-graph extraction', filename, size_mb)

        headers = _headers(workspace)
        if content_type:
            headers['Content-Type'] = content_type
        headers['Content-Length'] = str(upload.size + (len(replace[1]) - len(replace[0]) if replace else 0))

        timeout = aiohttp.ClientTimeout(total=LIGHTRAG_INDEX_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.post(
                f'{LIGHTRAG_INDEX_URL}/documents/upload', data=_read_copy(upload, replace), headers=headers
            ) as response:
                if response.status == 409:
                    log.info('LightRAG already holds %s (workspace %s)', filename, workspace)
                elif response.status >= 300:
                    detail = (await response.text())[:200]
                    log.warning(
                        'LightRAG index failed for %s (workspace %s): HTTP %s %s',
                        filename,
                        workspace,
                        response.status,
                        detail,
                    )
                else:
                    log.info('LightRAG indexed %s into workspace %s', filename, workspace)
    except Exception:
        log.exception('LightRAG index request failed for %s', filename)
    finally:
        upload.close()


async def _list_documents(session: aiohttp.ClientSession, workspace: str) -> Optional[list]:
    async with session.post(
        f'{LIGHTRAG_INDEX_URL}/documents/paginated', json={}, headers=_headers(workspace)
    ) as response:
        if response.status >= 300:
            log.warning('LightRAG lookup failed (workspace %s): HTTP %s', workspace, response.status)
            return None
        payload = await response.json()
    docs = payload.get('documents') if isinstance(payload, dict) else payload
    return [doc for doc in docs or [] if isinstance(doc, dict)]


async def lightrag_status_for_paths(workspace: str, paths: list[str]) -> dict[str, dict]:
    """Indexing status per uploaded path, read-only.

    Keys are the requested paths; a path LightRAG has no document for is absent
    from the result, so the caller can tell "not indexed yet" from "failed".
    """
    if not LIGHTRAG_INDEX_URL or not workspace or not paths:
        return {}
    try:
        timeout = aiohttp.ClientTimeout(total=min(LIGHTRAG_INDEX_TIMEOUT, 15))
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            docs = await _list_documents(session, workspace)
    except Exception:
        log.warning('LightRAG status lookup failed (workspace %s)', workspace)
        return {}

    by_name = {posixpath.basename(str(doc.get('file_path') or '')): doc for doc in docs or []}
    result: dict[str, dict] = {}
    for path in paths:
        doc = by_name.get(posixpath.basename(path))
        if doc is None:
            continue
        result[path] = {
            'status': str(doc.get('status') or ''),
            'chunks': doc.get('chunks_count'),
            'error': doc.get('error_msg') or None,
            'updated_at': doc.get('updated_at'),
        }
    return result


async def delete_upload_from_lightrag(workspace: str, path: str) -> None:
    """Drop a deleted workspace file from LightRAG, matched by filename.

    The workspace copy is already gone, and the filename is what LightRAG keeps
    as a document's ``file_path``. A path with no document is not an error: the
    file may never have been indexed.
    """
    filename = posixpath.basename((path or '').rstrip('/'))
    if not LIGHTRAG_INDEX_URL or not workspace or not filename:
        return
    try:
        timeout = aiohttp.ClientTimeout(total=LIGHTRAG_INDEX_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            docs = await _list_documents(session, workspace)
            doc_ids = [
                doc['id']
                for doc in docs or []
                if doc.get('id') and posixpath.basename(str(doc.get('file_path') or '')) == filename
            ]
            if not doc_ids:
                return
            async with session.delete(
                f'{LIGHTRAG_INDEX_URL}/documents/delete_document',
                json={'doc_ids': doc_ids, 'delete_llm_cache': True},
                headers=_headers(workspace),
            ) as response:
                if response.status >= 300:
                    detail = (await response.text())[:200]
                    log.warning(
                        'LightRAG delete failed for %s (workspace %s): HTTP %s %s',
                        filename,
                        workspace,
                        response.status,
                        detail,
                    )
                else:
                    log.info('LightRAG removed %s from workspace %s', filename, workspace)
    except Exception:
        log.exception('LightRAG delete request failed for %s', filename)


def filesystem_upload_paths(messages) -> list[str]:
    """Workspace paths of machine (filesystem) uploads attached to these messages.

    Accepts chat_message rows or message dicts. Such uploads live only in the
    user's machine workspace, so the chat-deleted handlers need these paths to
    clean up.
    """
    paths: set[str] = set()
    for message in messages or []:
        files = message.get('files') if isinstance(message, dict) else getattr(message, 'files', None)
        for item in files or []:
            if not isinstance(item, dict) or item.get('type') != 'filesystem':
                continue
            nested = item.get('file') if isinstance(item.get('file'), dict) else {}
            for candidate in (item.get('path'), nested.get('path'), item.get('url'), item.get('id')):
                if isinstance(candidate, str) and candidate.startswith('/'):
                    paths.add(candidate)
                    break
    return sorted(paths)
