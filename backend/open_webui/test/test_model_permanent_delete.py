"""Permanent model deletion strips the id from connections and writes a backup first."""

import asyncio
import json

import pytest
from fastapi import HTTPException
from open_webui.routers import models as models_router
from open_webui.routers import openai as openai_router


class _Model:
    name = 'Glm'

    def model_dump(self, mode=None):
        return {'id': 'glm', 'name': 'Glm'}


@pytest.fixture
def fake_store(monkeypatch, tmp_path):
    state = {
        'configs': {'0': {'model_ids': ['glm', 'other']}, '1': {'model_ids': ['other']}},
        'model': _Model(),
        'deleted': [],
        'cache_cleared': 0,
    }

    async def get_config(key, default=None, **_):
        assert key == 'openai.api_configs'
        return state['configs']

    async def upsert(updates, **_):
        state['configs'] = updates['openai.api_configs']

    async def get_model_by_id(model_id, db=None):
        return state['model'] if model_id == 'glm' else None

    async def delete_model_by_id(model_id, db=None):
        state['deleted'].append(model_id)
        return True

    async def publish_event(*args, **kwargs):
        return None

    async def clear_models_cache(request):
        state['cache_cleared'] += 1

    monkeypatch.setattr(models_router.Config, 'get', get_config)
    monkeypatch.setattr(models_router.Config, 'upsert', upsert)
    monkeypatch.setattr(models_router.Models, 'get_model_by_id', get_model_by_id)
    monkeypatch.setattr(models_router.Models, 'delete_model_by_id', delete_model_by_id)
    monkeypatch.setattr(models_router, 'publish_event', publish_event)
    monkeypatch.setattr(models_router, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(openai_router, 'clear_models_cache', clear_models_cache)
    return state


def _delete(model_id):
    form = models_router.ModelIdForm(id=model_id)
    return asyncio.run(models_router.delete_model_permanently(None, form, user=None, db=None))


def test_removes_from_connections_and_backs_up(fake_store):
    result = _delete('glm')

    assert result['ok'] is True
    assert result['removed_from_model_ids'] == ['0']
    assert fake_store['configs']['0']['model_ids'] == ['other']
    assert fake_store['deleted'] == ['glm']
    assert fake_store['cache_cleared'] == 1

    backup = json.loads(open(result['backup']).read())
    assert backup['previous_model_ids'] == {'0': ['glm', 'other']}
    assert backup['model']['id'] == 'glm'


def test_unknown_model_is_404(fake_store):
    with pytest.raises(HTTPException) as error:
        _delete('missing')
    assert error.value.status_code == 404
