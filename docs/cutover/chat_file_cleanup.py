"""
title: Chat File Cleanup
author: dani
version: 1.4.0
license: MIT
description: Saat chat dihapus, hapus file unggahannya di Open WebUI DAN salinan di workspace terminal (via API terminal), termasuk upload mode filesystem yang tercatat di tabel terminal_upload, serta dokumen terkait di LightRAG.
"""

import asyncio
import logging
import os
import urllib.parse

log = logging.getLogger(__name__)


class Event:
    async def _terminal_connection(self, owner_id: str):
        """Return {url, key} for the terminal connection granted to owner_id."""
        try:
            from open_webui.models.config import Config

            # Open WebUI >= 0.13.5 renamed Terminals to Machines and moves the stored
            # key to machines.connections on startup; older versions keep the old key.
            conns = (
                await Config.get('machines.connections', [])
                or await Config.get('terminal_server.connections', [])
                or []
            )
        except Exception:
            log.exception('chat_file_cleanup: config lookup failed')
            return None

        for c in conns:
            if not c.get('enabled', True):
                continue
            for g in (c.get('config') or {}).get('access_grants') or []:
                if g.get('principal_type') == 'user' and g.get('principal_id') in (owner_id, '*'):
                    return {'url': str(c.get('url') or '').rstrip('/'), 'key': c.get('key') or ''}
        return None

    async def _terminal_delete(self, conn: dict, path: str) -> bool:
        if not conn or not conn.get('url'):
            return False
        try:
            import aiohttp

            url = f"{conn['url']}/files/delete?path={urllib.parse.quote(path, safe='')}"
            headers = {'Authorization': f"Bearer {conn['key']}"}
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
                async with s.delete(url, headers=headers) as r:
                    return r.status in (200, 404)
        except Exception:
            log.warning('chat_file_cleanup: terminal delete failed for %s', path)
            return False

    async def _lightrag_delete(self, workspace: str, path: str) -> bool:
        """Remove a workspace file's document from LightRAG, matched by filename.

        The workspace is the owner's user id, the same key the indexing hook uses.
        A missing document is not an error: the file may never have been indexed.
        """
        url = os.environ.get('LIGHTRAG_INDEX_URL', '').rstrip('/')
        if not url or not workspace or not path:
            return False

        filename = path.rstrip('/').rsplit('/', 1)[-1]
        if not filename:
            return False

        headers = {'Accept': 'application/json', 'LIGHTRAG-WORKSPACE': workspace}
        token = os.environ.get('LIGHTRAG_INDEX_TOKEN', '')
        if token:
            headers['Authorization'] = f'Bearer {token}'

        try:
            import aiohttp

            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                async with s.post(f'{url}/documents/paginated', json={}, headers=headers) as r:
                    if r.status >= 300:
                        return False
                    payload = await r.json()

                docs = payload.get('documents') if isinstance(payload, dict) else payload
                ids = [
                    d.get('id')
                    for d in (docs or [])
                    if isinstance(d, dict)
                    and d.get('id')
                    and str(d.get('file_path') or '').rstrip('/').rsplit('/', 1)[-1] == filename
                ]
                if not ids:
                    return False

                async with s.delete(
                    f'{url}/documents/delete_document', json={'doc_ids': ids, 'delete_llm_cache': True}, headers=headers
                ) as r:
                    if r.status < 300:
                        log.info('chat_file_cleanup: LightRAG removed %s (workspace %s)', filename, workspace)
                        return True
                    return False
        except Exception:
            log.exception('chat_file_cleanup: LightRAG delete failed for %s', filename)
            return False

    async def event(self, event: dict = None, __event_name__: str = None, **kwargs) -> None:
        if __event_name__ != 'chat.deleted':
            return

        chat_id = ((event or {}).get('subject') or {}).get('id')
        owner_id = ((event or {}).get('data') or {}).get('owner_id') or (
            ((event or {}).get('actor') or {}).get('id')
        )
        if not chat_id:
            return

        try:
            from sqlalchemy import delete, select, text

            from open_webui.internal.db import get_async_db_context
            from open_webui.models.chats import Chat, ChatFile
            from open_webui.models.files import Files
            from open_webui.storage.provider import Storage
        except Exception:
            log.exception('chat_file_cleanup: imports failed')
            return

        conn = await self._terminal_connection(owner_id) if owner_id else None

        # 1) Open WebUI files linked to the deleted chat
        try:
            async with get_async_db_context() as db:
                res = await db.execute(select(ChatFile.file_id).filter_by(chat_id=chat_id))
                file_ids = sorted({fid for fid in res.scalars().all() if fid})
        except Exception:
            log.exception('chat_file_cleanup: lookup failed for chat %s', chat_id)
            file_ids = []

        for file_id in file_ids:
            try:
                async with get_async_db_context() as db:
                    res = await db.execute(
                        select(ChatFile.chat_id)
                        .join(Chat, Chat.id == ChatFile.chat_id)
                        .filter(ChatFile.file_id == file_id)
                    )
                    other_live = [cid for cid in res.scalars().all() if cid and cid != chat_id]
                if other_live:
                    continue

                file = await Files.get_file_by_id(file_id)
                if not file:
                    continue

                if file.path:
                    try:
                        await asyncio.to_thread(Storage.delete_file, file.path)
                    except Exception:
                        log.warning('chat_file_cleanup: storage delete failed for %s', file.path)

                if conn and file.filename:
                    await self._terminal_delete(conn, f'/workspace/{file_id}_{file.filename}')
                    await self._lightrag_delete(owner_id, f'{file_id}_{file.filename}')

                await Files.delete_file_by_id(file_id)
                log.info('chat_file_cleanup: deleted file %s (%s)', file_id, file.filename)
            except Exception:
                log.exception('chat_file_cleanup: failed to delete file %s', file_id)

        # 2) filesystem uploads: from the registry AND from the chat's own messages
        paths = set()
        try:
            async with get_async_db_context() as db:
                res = await db.execute(
                    text('select path from terminal_upload where chat_id = :c'), {'c': chat_id}
                )
                paths.update(p for p in res.scalars().all() if p)
        except Exception:
            log.exception('chat_file_cleanup: registry lookup failed')

        # The chat-deleted event carries paths harvested from the chat messages,
        # which covers uploads made before the chat was ever saved.
        for p in ((event or {}).get('data') or {}).get('terminal_paths') or []:
            if isinstance(p, str) and p.startswith('/'):
                paths.add(p)

        for p in sorted(paths):
            if conn:
                await self._terminal_delete(conn, p)
            await self._lightrag_delete(owner_id, p)
            log.info('chat_file_cleanup: removed workspace upload %s', p)

        # 3) cleanup rows
        try:
            async with get_async_db_context() as db:
                await db.execute(delete(ChatFile).filter_by(chat_id=chat_id))
                await db.execute(text('delete from terminal_upload where chat_id = :c'), {'c': chat_id})
                await db.commit()
        except Exception:
            log.exception('chat_file_cleanup: prune failed for chat %s', chat_id)

