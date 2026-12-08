"""Tests for image previews of tool results and machine (filesystem) uploads."""

import asyncio
import base64

import open_webui.utils.machines as machines
import pytest
from open_webui.utils.middleware import is_image_file_url, normalize_tool_result_files

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16


def test_is_image_file_url():
    assert is_image_file_url('/api/v1/files/abc/plot.PNG?download=1')
    assert not is_image_file_url('/api/v1/machines/m/files/view?path=/home/u/plot.png')
    assert is_image_file_url('https://example.com/a.webp#frag')
    assert is_image_file_url('data:image/png;base64,AAAA')
    assert not is_image_file_url('/home/u/report.pdf')
    assert not is_image_file_url(None)


def test_tool_result_files_are_marked_as_images():
    files = normalize_tool_result_files(
        [
            {'type': 'file', 'url': '/files/plot.png'},
            {'type': 'file', 'name': 'chart.jpg', 'url': '/files/download?id=1'},
            {'type': 'file', 'url': '/files/report.pdf'},
            {'type': 'file', 'url': '/x', 'content_type': 'image/gif'},
            'junk',
        ]
    )
    assert files[0] == {'type': 'image', 'url': '/files/plot.png', 'content_type': 'image/png'}
    assert files[1]['type'] == 'image'
    assert files[2]['type'] == 'file'
    assert files[3] == {'type': 'image', 'url': '/x', 'content_type': 'image/gif'}


@pytest.fixture
def machine(monkeypatch):
    calls = []

    async def fake_json(request, user, metadata, path, *args, **kwargs):
        return {'home': '/home/u', 'cwd': '/home/u/work'}

    async def fake_file(request, user, metadata, path, *, max_bytes):
        calls.append((metadata['machine_id'], path, max_bytes))
        return files[path]

    async def fake_folder(metadata):
        return '/srv/project'

    files = {'/home/u/plot.png': PNG, '/home/u/fake.png': b'<html>', '/srv/project/a.png': PNG}
    monkeypatch.setattr(machines, 'ENABLE_TOOL_SERVERS', True)
    monkeypatch.setattr(machines, 'get_machine_json', fake_json)
    monkeypatch.setattr(machines, 'get_machine_file', fake_file)
    monkeypatch.setattr(machines, 'get_chat_folder_directory', fake_folder)
    return calls


def read(path, metadata=None):
    return asyncio.run(
        machines.get_machine_image_data_uri(None, None, {'machine_id': 'm1'} if metadata is None else metadata, path)
    )


def test_machine_image_is_inlined(machine):
    assert read('/home/u/plot.png') == 'data:image/png;base64,' + base64.b64encode(PNG).decode()
    assert machine == [('m1', '/home/u/plot.png', machines.MACHINE_IMAGE_MAX_BYTES)]


def test_machine_image_in_the_chat_folder_is_inlined(machine):
    assert read('/srv/project/a.png').startswith('data:image/png;base64,')


def test_machine_image_outside_home_or_folder_is_refused(machine):
    assert read('/etc/../home/other/plot.png') is None
    assert read('/home/u/../../etc/plot.png') is None
    assert read('relative/plot.png') is None
    assert machine == []


def test_machine_file_that_is_not_the_claimed_image_is_refused(machine):
    assert read('/home/u/fake.png') is None


def test_machine_image_needs_an_image_extension_and_a_machine(machine):
    assert read('/home/u/notes.txt') is None
    assert read('/home/u/plot.png', metadata={}) is None
    assert machine == []


def test_machine_read_errors_do_not_raise(machine, monkeypatch):
    async def broken(*args, **kwargs):
        raise ValueError('File exceeds the limit.')

    monkeypatch.setattr(machines, 'get_machine_file', broken)
    assert read('/home/u/plot.png') is None
