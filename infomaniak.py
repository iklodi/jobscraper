"""Infomaniak AI Services as a drop-in JSON-producing LLM provider.

Infomaniak exposes an OpenAI-compatible endpoint at

    https://api.infomaniak.com/2/ai/{product_id}/openai/v1/chat/completions

with one deviation that matters here: response_format only accepts
'json_schema'. Both 'json_object' (what Gemini and Groq use) and 'text' are
rejected with a 400, so every caller has to hand over a schema. That is why
chat_json takes one instead of defaulting like the other providers.

Kept dependency-free (requests, already a dependency) rather than pulling in
the openai SDK for one call.

Set in .env to enable:
    INFOMANIAK_API_TOKEN=...     token with the 'ai-tools' scope
    INFOMANIAK_PRODUCT_ID=...    from GET https://api.infomaniak.com/1/ai
    INFOMANIAK_MODELS=a,b,c      optional, overrides the cascade below
    INFOMANIAK_MODELS_SCORING=…  optional, per task (and _WRITING)
    INFOMANIAK_EFFORT=…          optional reasoning effort, low | medium | high
                                 (and _SCORING / _WRITING); see model_settings.py
A model that rejects `reasoning_effort` is asked again without it, and
not sent it again in this process.

With no token the helpers below return None and the callers fall through to
Gemini and Groq exactly as before.
"""

import json
import os
import random
import threading
import time

import requests

import model_settings

API_ROOT = 'https://api.infomaniak.com'
# Tried in order. Timings are per real evaluation prompt (career dossier +
# job description + rules, ~10k tokens):
#
#   Mistral-Small-4-119B   1.5s
#   gemma-4-31B            4.0s
#   Apertus-v1.5-70B       4.7s
#   Kimi-K2.6             20.0s   returned unparseable JSON on 2 of 3
#   Qwen3.5-122B         129.1s   one connection timeout
#
# gemma leads despite being slower than Mistral. Scoring the same 395 jobs
# with both showed they agree on only 11% and that Mistral runs 1.59 points
# high - because it treats the hard gates in rules.md as preferences. On the
# jobs where they diverged most, gemma was the one calling "Location
# mismatch" on a Dublin hybrid, spotting a US-residents-only remote posting
# from its HIPAA mandates, and catching an "Already applied" duplicate that
# Mistral scored 8. A lenient evaluator is worse than a slow one here.
#
# Kimi and Qwen are left out: the first cannot hold the schema, the second is
# slow enough to stall a nightly run on its own.
DEFAULT_MODELS = [
    'google/gemma-4-31B-it',
    'mistralai/Mistral-Small-4-119B-2603',
    'swiss-ai/Apertus-v1.5-70B',
]
TIMEOUT = 180
RETRIES = 5
# 429 is the throttle, the 5xx family shows up as a transient under load.
RETRY_STATUS = {408, 429, 500, 502, 503, 504}
# The OpenAI-style reasoning_effort levels.
EFFORTS = ('low', 'medium', 'high')
# Models that answered 400 to reasoning_effort: not sent it again.
_NO_EFFORT = set()


def _retry_after(res, fallback):
    """Honour Retry-After when the server sends it, jittered otherwise."""
    header = res.headers.get('Retry-After')
    if header:
        try:
            return min(float(header), 60)
        except ValueError:
            pass
    return fallback + random.uniform(0, 1)


def get_config(task=None):
    """(token, product_id, [model, ...]) or None when not configured. `task`
    ('scoring', 'writing') picks that task's cascade when one is set."""
    token = os.environ.get('INFOMANIAK_API_TOKEN')
    product_id = os.environ.get('INFOMANIAK_PRODUCT_ID')
    if not token or not product_id:
        return None
    return token, product_id, model_settings.models('infomaniak', task, DEFAULT_MODELS)


def list_models():
    """Model ids the account can use - handy for picking INFOMANIAK_MODELS."""
    config = get_config()
    if not config:
        return []
    token, product_id, _ = config
    res = requests.get(f'{API_ROOT}/2/ai/{product_id}/openai/v1/models',
                       headers={'Authorization': f'Bearer {token}'}, timeout=30)
    res.raise_for_status()
    return [m['id'] for m in res.json().get('data', [])]


def _strip_fence(text):
    """Belt and braces: a model may still wrap the schema output in a fence."""
    text = text.strip()
    if text.startswith('```json'):
        text = text[7:]
    elif text.startswith('```'):
        text = text[3:]
    if text.endswith('```'):
        text = text[:-3]
    start, end = text.find('{'), text.rfind('}')
    if start != -1 and end != -1:
        text = text[start:end + 1]
    return text


_last = threading.local()


def last_model():
    """The model that gave this thread's last answer."""
    return getattr(_last, 'model', None)


def chat_json(prompt, schema, temperature=0.1, models=None, task=None, effort=None):
    """Ask Infomaniak for an object matching `schema` (a JSON Schema dict).

    `models` overrides the configured cascade, for callers that want one
    named model rather than whichever answers first; `task` picks the
    task's cascade and effort, `effort` overrides the effort.

    Returns None if unconfigured or if every model in the cascade fails, so
    the caller can fall through to its existing providers.
    """
    config = get_config(task)
    if not config:
        return None
    token, product_id, cascade = config
    models = models or cascade
    effort = model_settings.effort_for(EFFORTS, effort or model_settings.effort('infomaniak', task))
    url = f'{API_ROOT}/2/ai/{product_id}/openai/v1/chat/completions'
    headers = {'Authorization': f'Bearer {token}',
               'Content-Type': 'application/json'}
    response_format = {
        'type': 'json_schema',
        'json_schema': {'name': 'result', 'strict': True, 'schema': schema},
    }

    def body_for(model):
        body = {
            'model': model,
            'messages': [{'role': 'user', 'content': prompt}],
            'response_format': response_format,
            'temperature': temperature,
        }
        if effort and model not in _NO_EFFORT:
            body['reasoning_effort'] = effort
        return body

    for model in models:
        delay = 2
        for attempt in range(RETRIES):
            try:
                res = requests.post(url, headers=headers, timeout=TIMEOUT,
                                    json=body_for(model))
                # The API throttles hard under concurrency; back off and retry
                # rather than burning the model slot in the cascade.
                if res.status_code in RETRY_STATUS:
                    wait = _retry_after(res, delay)
                    if attempt < RETRIES - 1:
                        time.sleep(wait)
                        delay = min(delay * 2, 30)
                        continue
                if res.status_code == 400 and effort and model not in _NO_EFFORT:
                    # Not every model reasons: ask again without the effort.
                    print(f"  -> Infomaniak {model} refused reasoning_effort={effort}; asking without it")
                    _NO_EFFORT.add(model)
                    res = requests.post(url, headers=headers, timeout=TIMEOUT, json=body_for(model))
                res.raise_for_status()
                content = res.json()['choices'][0]['message']['content']
                answer = json.loads(_strip_fence(content))
                _last.model = model
                return answer
            except Exception as e:
                if attempt < RETRIES - 1:
                    time.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                print(f"  -> Infomaniak {model} failed: {e}")
    return None


if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
    if not get_config():
        print('Not configured: set INFOMANIAK_API_TOKEN and INFOMANIAK_PRODUCT_ID in .env')
        raise SystemExit(1)
    print('Models available:')
    for m in list_models():
        print('  ', m)
    print('\nCascade in use:', ', '.join(get_config()[2]))
    print('JSON round-trip:', chat_json(
        'Score this job 1-10 and say why in one sentence: "Fractional CTO, remote".',
        {'type': 'object',
         'properties': {'score': {'type': 'integer'},
                        'reasoning': {'type': 'string'}},
         'required': ['score', 'reasoning']}))
