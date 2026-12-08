"""Tests for LightRAG auto-indexing of machine uploads.

Covers the copy taken while an upload streams to the machine, what is
forwarded to LightRAG (including the skip-KG filename hint), the upload
registry, and how chat deletion finds the workspace paths it reports.

Run with DATA_DIR pointing at a scratch directory: importing the app config
creates and migrates the database there.
"""

import asyncio
import uuid
from types import SimpleNamespace

from aiohttp import web
from open_webui.utils.machines import lightrag
from open_webui.utils.machines.lightrag import UploadCopy, filesystem_upload_paths, skip_kg_filename


def fake_request(method, query=None, headers=None):
    return SimpleNamespace(method=method, query_params=query or {}, headers=headers or {})


async def body_stream(*chunks):
    for chunk in chunks:
        yield chunk


def multipart(filename, payload=b'%PDF-1.4 hello'):
    return (
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="'
        + filename.encode()
        + b'"\r\nContent-Type: application/pdf\r\n\r\n'
        + payload
        + b'\r\n--b--\r\n'
    )


# ── paths a deleted chat reports ─────────────────────────────────────────────
def test_filesystem_upload_paths_reads_rows_and_dicts():
    rows = [
        SimpleNamespace(files=[{'type': 'filesystem', 'path': '/home/u/b.pdf', 'id': '/home/u/b.pdf'}]),
        {'files': [{'type': 'filesystem', 'file': {'path': '/home/u/a.txt'}}]},
        {'files': [{'type': 'filesystem', 'url': '/home/u/b.pdf'}]},
        {'files': [{'type': 'file', 'id': 'abc', 'url': '/api/v1/files/abc'}]},
        {'files': [{'type': 'filesystem', 'id': 'relative.txt'}]},
        {'files': None},
        'junk',
    ]
    assert filesystem_upload_paths(rows) == ['/home/u/a.txt', '/home/u/b.pdf']


def test_message_files_query_feeds_the_chat_delete_payload():
    import open_webui.config  # noqa: F401  (creates and migrates the database)
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.chat_messages import ChatMessage, ChatMessages

    chat_id = str(uuid.uuid4())

    async def run():
        async with get_async_db_context() as db:
            for files in (
                [{'type': 'filesystem', 'path': '/home/u/report.pdf'}],
                None,
                [{'type': 'image', 'url': 'data:image/png;base64,AAAA'}],
            ):
                db.add(
                    ChatMessage(
                        id=f'{chat_id}-{uuid.uuid4().hex}',
                        chat_id=chat_id,
                        user_id='u',
                        role='user',
                        files=files,
                        created_at=1,
                        updated_at=1,
                    )
                )
            await db.commit()
        return await ChatMessages.get_message_files_by_chat_id(chat_id)

    files = asyncio.run(run())
    assert len(files) == 2
    assert filesystem_upload_paths({'files': f} for f in files) == ['/home/u/report.pdf']


# ── the upload copy ──────────────────────────────────────────────────────────
def test_upload_copy_passes_chunks_through_and_keeps_them():
    async def run():
        copy = UploadCopy(limit=100)
        out = [chunk async for chunk in copy.tee(body_stream(b'abc', b'def'))]
        copy.file.seek(0)
        return out, copy.file.read(), copy.complete, copy.size

    out, kept, complete, size = asyncio.run(run())
    assert out == [b'abc', b'def']
    assert kept == b'abcdef'
    assert complete and size == 6


def test_upload_copy_over_the_limit_still_streams_but_is_dropped():
    async def run():
        copy = UploadCopy(limit=4)
        out = [chunk async for chunk in copy.tee(body_stream(b'abc', b'def'))]
        return out, copy.complete

    out, complete = asyncio.run(run())
    assert out == [b'abc', b'def']
    assert not complete


def test_capture_only_uploads_when_enabled(monkeypatch):
    upload = fake_request('POST', headers={'content-length': '10'})
    monkeypatch.setattr(lightrag, 'LIGHTRAG_INDEX_URL', '')
    assert lightrag.capture_upload(upload, 'files/upload') is None
    monkeypatch.setattr(lightrag, 'LIGHTRAG_INDEX_URL', 'http://lightrag')
    assert lightrag.capture_upload(upload, 'files/upload') is not None
    assert lightrag.capture_upload(fake_request('GET'), 'files/upload') is None
    assert lightrag.capture_upload(fake_request('POST'), 'files/write') is None
    monkeypatch.setattr(lightrag, 'LIGHTRAG_INDEX_MAX_MB', 0.000001)
    assert lightrag.capture_upload(upload, 'files/upload') is None


def test_skip_kg_filename():
    assert skip_kg_filename('book.pdf') == 'book.[-!].pdf'
    assert skip_kg_filename('book.[-!].pdf') is None


# ── forwarding to LightRAG ───────────────────────────────────────────────────
def test_forward_sends_body_workspace_and_skip_kg_hint(monkeypatch):
    received = {}

    async def handler(request):
        received['body'] = await request.read()
        received['workspace'] = request.headers.get('LIGHTRAG-WORKSPACE')
        received['auth'] = request.headers.get('Authorization')
        received['type'] = request.headers.get('Content-Type')
        return web.json_response({'status': 'success'})

    async def run():
        app = web.Application()
        app.router.add_post('/documents/upload', handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(lightrag, 'LIGHTRAG_INDEX_URL', f'http://127.0.0.1:{port}')
        monkeypatch.setattr(lightrag, 'LIGHTRAG_INDEX_TOKEN', 'secret')
        monkeypatch.setattr(lightrag, 'LIGHTRAG_SKIP_KG_OVER_MB', 0.000001)
        try:
            body = multipart('book.pdf')
            copy = UploadCopy(limit=1000)
            [_ async for _ in copy.tee(body_stream(body))]
            await lightrag.forward_upload_to_lightrag(copy, 'multipart/form-data; boundary=b', 'user-1', 'book.pdf')
            return body, copy
        finally:
            await runner.cleanup()

    body, copy = asyncio.run(run())
    assert received['workspace'] == 'user-1'
    assert received['auth'] == 'Bearer secret'
    assert received['type'] == 'multipart/form-data; boundary=b'
    assert received['body'] == body.replace(b'filename="book.pdf"', b'filename="book.[-!].pdf"')
    assert copy.file.closed


def test_forward_skips_extensions_not_indexed(monkeypatch):
    monkeypatch.setattr(lightrag, 'LIGHTRAG_INDEX_URL', 'http://127.0.0.1:9')

    async def run():
        copy = UploadCopy(limit=1000)
        [_ async for _ in copy.tee(body_stream(multipart('tool.exe')))]
        await lightrag.forward_upload_to_lightrag(copy, None, 'user-1', 'tool.exe')
        return copy

    assert asyncio.run(run()).file.closed


# ── after the proxied request ────────────────────────────────────────────────
def test_successful_upload_is_recorded_and_forwarded(monkeypatch):
    import open_webui.config  # noqa: F401
    from open_webui.internal.db import get_async_db_context
    from sqlalchemy import text

    monkeypatch.setattr(lightrag, 'LIGHTRAG_INDEX_URL', 'http://lightrag')
    chat_id = str(uuid.uuid4())

    async def run():
        copy = UploadCopy(limit=1000)
        [_ async for _ in copy.tee(body_stream(b'x'))]
        request = fake_request('POST', headers={'content-type': 'multipart/form-data; boundary=b'})
        task = await lightrag.after_proxy(
            request,
            'files/upload',
            200,
            b'{"path": "/home/u/report.pdf", "size": 1}',
            user_id='user-1',
            chat_id=chat_id,
            upload=copy,
        )
        skipped = await lightrag.after_proxy(
            request,
            'files/upload',
            200,
            b'{"path": "/home/u/other.pdf"}',
            user_id='user-1',
            chat_id='local:temporary',
            upload=None,
        )
        async with get_async_db_context() as db:
            rows = (
                await db.execute(
                    text('SELECT chat_id, user_id, path FROM terminal_upload WHERE chat_id = :c'), {'c': chat_id}
                )
            ).all()
        return task, skipped, rows

    task, skipped, rows = asyncio.run(run())
    assert task is not None and task.func is lightrag.forward_upload_to_lightrag
    assert task.args[2:] == ('user-1', 'report.pdf')
    assert skipped is None
    assert [tuple(row) for row in rows] == [(chat_id, 'user-1', '/home/u/report.pdf')]


def test_failed_upload_releases_the_copy_and_delete_is_forwarded(monkeypatch):
    monkeypatch.setattr(lightrag, 'LIGHTRAG_INDEX_URL', 'http://lightrag')

    async def run():
        copy = UploadCopy(limit=1000)
        failed = await lightrag.after_proxy(
            fake_request('POST'), 'files/upload', 500, b'{}', user_id='u', chat_id=None, upload=copy
        )
        delete = await lightrag.after_proxy(
            fake_request('DELETE', query={'path': '/home/u/report.pdf'}),
            'files/delete',
            200,
            b'{}',
            user_id='u',
            chat_id=None,
            upload=None,
        )
        return copy, failed, delete

    copy, failed, delete = asyncio.run(run())
    assert failed is None and copy.file.closed
    assert delete.func is lightrag.delete_upload_from_lightrag
    assert delete.args == ('u', '/home/u/report.pdf')
