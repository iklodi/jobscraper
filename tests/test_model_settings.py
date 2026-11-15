"""Per-task models and effort, the same settings for every provider: no network."""

import types

import pytest

import claude
import infomaniak
import llm
import model_settings

SCHEMA = {'type': 'object', 'properties': {'score': {'type': 'integer'}}, 'required': ['score']}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    import os
    for name in list(os.environ):
        if name.split('_')[0] in ('CLAUDE', 'INFOMANIAK', 'GEMINI', 'GROQ') and ('MODEL' in name or 'EFFORT' in name):
            monkeypatch.delenv(name)
    monkeypatch.setattr(infomaniak, '_NO_EFFORT', set())


def test_a_task_setting_wins_over_the_general_one_and_the_default(monkeypatch):
    assert model_settings.models('infomaniak', 'scoring', ['default']) == ['default']
    monkeypatch.setenv('INFOMANIAK_MODELS', 'general-a, general-b')
    monkeypatch.setenv('INFOMANIAK_MODELS_SCORING', 'mistral')
    assert model_settings.models('infomaniak', 'scoring', ['default']) == ['mistral']
    assert model_settings.models('infomaniak', 'writing', ['default']) == ['general-a', 'general-b']
    assert model_settings.models('infomaniak', None, ['default']) == ['general-a', 'general-b']
    monkeypatch.setenv('GEMINI_EFFORT', 'low')
    monkeypatch.setenv('GEMINI_EFFORT_WRITING', 'HIGH')
    assert model_settings.effort('gemini', 'writing') == 'high'
    assert model_settings.effort('gemini', 'scoring') == 'low'
    assert model_settings.effort('groq', 'scoring', 'medium') == 'medium'


def test_claudes_older_names_still_work_and_the_new_ones_win(monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'k')
    monkeypatch.setenv('CLAUDE_MODEL', 'old-general')
    monkeypatch.setenv('CLAUDE_MODEL_SCORING', 'old-scoring')
    assert claude.get_config('scoring')[1] == 'old-scoring'
    assert claude.get_config('writing')[1] == 'old-general'
    monkeypatch.setenv('CLAUDE_MODELS_SCORING', 'new-scoring')
    monkeypatch.setenv('CLAUDE_EFFORT_SCORING', 'low')
    assert claude.get_config('scoring')[1:] == ('new-scoring', 'low')
    assert claude.get_config('writing')[2] == 'medium', 'Claude keeps its default effort'


def test_an_effort_a_provider_lacks_becomes_its_nearest_level(monkeypatch):
    assert model_settings.effort_for(('low', 'medium', 'high'), 'max') == 'high'
    assert model_settings.effort_for(('low', 'medium', 'high'), 'minimal') == 'low'
    assert model_settings.effort_for(('minimal', 'low', 'medium', 'high'), 'minimal') == 'minimal'
    assert model_settings.effort_for(('low', 'medium', 'high'), None) is None
    monkeypatch.setenv('GROQ_EFFORT', 'extreme')
    assert model_settings.effort('groq') is None, 'an unknown word is ignored'


def test_every_provider_is_handed_the_task(monkeypatch):
    seen = {}

    def provider(name):
        def chat_json(prompt, schema, **kw):
            seen[name] = kw.get('task')
            return None
        return chat_json
    monkeypatch.setattr(infomaniak, 'get_config', lambda *a: ('t', 'p', ['m']))
    monkeypatch.setattr(claude, 'get_config', lambda *a: ('k', 'm', 'medium'))
    monkeypatch.setenv('GEMINI_API_KEY', 'g')
    monkeypatch.setenv('GROQ_API_KEY', 'q')
    monkeypatch.setenv('LLM_PROVIDERS', 'claude,infomaniak,gemini,groq')
    monkeypatch.setattr(claude, 'chat_json', provider('claude'))
    monkeypatch.setattr(infomaniak, 'chat_json', provider('infomaniak'))
    monkeypatch.setattr(llm.Gemini, 'chat_json', provider('gemini'))
    monkeypatch.setattr(llm.Groq, 'chat_json', provider('groq'))
    llm.chat_json('x', SCHEMA, task='writing')
    assert seen == {'claude': 'writing', 'infomaniak': 'writing', 'gemini': 'writing', 'groq': 'writing'}


class FakeResponse:
    def __init__(self, status, content='{"score": 7}'):
        self.status_code, self.headers, self._content = status, {}, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')

    def json(self):
        return {'choices': [{'message': {'content': self._content}}]}


def test_infomaniak_uses_the_tasks_models_and_effort(monkeypatch):
    monkeypatch.setenv('INFOMANIAK_API_TOKEN', 't')
    monkeypatch.setenv('INFOMANIAK_PRODUCT_ID', 'p')
    monkeypatch.setenv('INFOMANIAK_MODELS_SCORING', 'mistral')
    monkeypatch.setenv('INFOMANIAK_MODELS_WRITING', 'gemma')
    monkeypatch.setenv('INFOMANIAK_EFFORT_WRITING', 'max')
    bodies = []
    monkeypatch.setattr(infomaniak.requests, 'post', lambda url, json=None, **kw: bodies.append(json) or FakeResponse(200))
    assert infomaniak.chat_json('x', SCHEMA, task='scoring') == {'score': 7}
    assert infomaniak.chat_json('x', SCHEMA, task='writing') == {'score': 7}
    assert bodies[0]['model'] == 'mistral' and 'reasoning_effort' not in bodies[0], 'no effort set for scoring'
    assert bodies[1]['model'] == 'gemma' and bodies[1]['reasoning_effort'] == 'high', 'max is its highest level'


def test_a_model_that_refuses_the_effort_is_asked_without_it(monkeypatch):
    monkeypatch.setenv('INFOMANIAK_API_TOKEN', 't')
    monkeypatch.setenv('INFOMANIAK_PRODUCT_ID', 'p')
    monkeypatch.setenv('INFOMANIAK_MODELS', 'plain-model')
    monkeypatch.setenv('INFOMANIAK_EFFORT', 'low')
    bodies = []

    def post(url, json=None, **kw):
        bodies.append(dict(json))
        return FakeResponse(400 if 'reasoning_effort' in json else 200)
    monkeypatch.setattr(infomaniak.requests, 'post', post)
    assert infomaniak.chat_json('x', SCHEMA) == {'score': 7}
    assert infomaniak.chat_json('x', SCHEMA) == {'score': 7}
    assert ['reasoning_effort' in b for b in bodies] == [True, False, False], 'and not sent it again'


def test_gemini_sends_the_effort_as_its_thinking_level(monkeypatch):
    monkeypatch.setenv('GEMINI_API_KEY', 'g')
    monkeypatch.setenv('GEMINI_MODELS_SCORING', 'model-s')
    monkeypatch.setenv('GEMINI_MODELS_WRITING', 'model-w')
    monkeypatch.setenv('GEMINI_EFFORT_WRITING', 'high')
    calls = []

    def generate_content(model, contents, config):
        calls.append((model, config.thinking_config and config.thinking_config.thinking_level))
        return types.SimpleNamespace(text='{"score": 4}')
    fake = types.SimpleNamespace(models=types.SimpleNamespace(generate_content=generate_content))
    monkeypatch.setattr(llm.Gemini, '_clients', {'g': fake})
    assert llm.Gemini.chat_json('x', SCHEMA, task='scoring') == {'score': 4}
    assert llm.Gemini.chat_json('x', SCHEMA, task='writing') == {'score': 4}
    assert calls[0] == ('model-s', None)
    assert calls[1][0] == 'model-w' and str(calls[1][1]).upper().endswith('HIGH')
