"""Anthropic's Claude API as a JSON-producing LLM provider.

Every caller hands over a JSON Schema (as for Infomaniak), and the answer is
constrained to it with structured outputs (`output_config.format`), so what
comes back always parses. The schemas here are written loosely - objects
without `additionalProperties`, `minimum` / `maximum` bounds - so a strict
copy is made for the API (`strict_schema`).

Set in .env to enable:
    ANTHROPIC_API_KEY=...        from platform.claude.com
    CLAUDE_MODELS=...            optional, default claude-opus-5-5
    CLAUDE_MODELS_SCORING=...    optional, for scoring jobs (else CLAUDE_MODELS)
    CLAUDE_MODELS_WRITING=...    optional, for CVs, letters and translation
    CLAUDE_EFFORT=...            optional: low | medium (default) | high | xhigh | max,
                                 and CLAUDE_EFFORT_SCORING / _WRITING per task
(model_settings.py; CLAUDE_MODEL, CLAUDE_MODEL_SCORING and _WRITING, the
older names, still work.) Only the first model of a list is asked: the
SDK retries on its own, and the next provider is the fallback.

Prompt caching: a caller may name the start of its prompt that is the same
for every job (`cache_prefix` - the candidate's CV and dossier). That part
is sent as its own block marked for caching, so the next request within five
minutes reads it from the cache at a tenth of the input price or less. A
batch of jobs scored back to back pays for the dossier once. `USAGE` adds up
the tokens per model, cache reads and writes included.

The SDK retries 408/409/429/5xx and connection errors itself. With no key
the helpers return None and the callers fall through to the next provider.
"""

import json
import os
import threading

import model_settings

DEFAULT_MODEL = 'claude-opus-5-5'
DEFAULT_EFFORT = 'medium'
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
MAX_TOKENS = 32000
TIMEOUT = 600
RETRIES = 4
# Keywords structured outputs does not accept; the prompts state any bound.
UNSUPPORTED = {'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf',
               'minLength', 'maxLength', 'minItems', 'maxItems', 'uniqueItems', 'pattern'}

_client = None
# model -> {'requests', 'input_tokens', 'cache_creation_input_tokens',
#           'cache_read_input_tokens', 'output_tokens'}
USAGE = {}
_last = threading.local()


def last_model():
    """The model that gave this thread's last answer."""
    return getattr(_last, 'model', None)


def get_config(task=None):
    """(api key, model, effort) or None when not configured. `task`
    ('scoring', 'writing') picks that task's model and effort when set."""
    key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    if not key:
        return None
    model = model_settings.models('claude', task, [DEFAULT_MODEL])[0]
    effort = model_settings.effort_for(EFFORTS, model_settings.effort('claude', task, DEFAULT_EFFORT))
    return key, model, effort


def _record(model, usage):
    totals = USAGE.setdefault(model, {'requests': 0, 'input_tokens': 0, 'cache_creation_input_tokens': 0,
                                      'cache_read_input_tokens': 0, 'output_tokens': 0})
    totals['requests'] += 1
    for field in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens', 'output_tokens'):
        totals[field] += getattr(usage, field, 0) or 0


def content_blocks(prompt, cache_prefix=None):
    """The prompt as one text block, or two with the shared start marked for
    caching - only when the prompt really starts with it."""
    if cache_prefix and len(cache_prefix) < len(prompt) and prompt.startswith(cache_prefix):
        return [{'type': 'text', 'text': cache_prefix, 'cache_control': {'type': 'ephemeral'}},
                {'type': 'text', 'text': prompt[len(cache_prefix):]}]
    return [{'type': 'text', 'text': prompt}]


def strict_schema(schema):
    """A copy of `schema` that structured outputs accepts: every object closed
    with additionalProperties: false, unsupported constraints removed."""
    if isinstance(schema, list):
        return [strict_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key in ('properties', '$defs', 'definitions') and isinstance(value, dict):
            # Field names, not keywords: a field may be called "pattern".
            out[key] = {name: strict_schema(sub) for name, sub in value.items()}
        elif key not in UNSUPPORTED:
            out[key] = strict_schema(value)
    types = out.get('type')
    if types == 'object' or (isinstance(types, list) and 'object' in types) or \
            isinstance(out.get('properties'), dict):
        out['additionalProperties'] = False
    return out


def _get_client(key):
    global _client
    if _client is None or _client.api_key != key:
        import anthropic
        _client = anthropic.Anthropic(api_key=key, timeout=TIMEOUT, max_retries=RETRIES)
    return _client


def chat_json(prompt, schema, temperature=None, models=None, task=None, cache_prefix=None, effort=None):
    """Ask Claude for an object matching `schema` (a JSON Schema dict).

    `temperature` is accepted for the callers' sake and not sent: current
    Claude models reject sampling parameters. `models` overrides the model
    (first entry) and `effort` the effort; `task` picks the task's settings;
    `cache_prefix` is the start of `prompt` to cache. Returns None if
    unconfigured or on failure.
    """
    config = get_config(task)
    if not config:
        return None
    key, model, task_effort = config
    model = (models or [model])[0]
    effort = model_settings.effort_for(EFFORTS, effort) or task_effort
    import anthropic
    try:
        # Streamed: a generator answer with thinking can run long, and the
        # SDK refuses large max_tokens on a plain request.
        with _get_client(key).beta.messages.stream(
            model=model,
            max_tokens=MAX_TOKENS,
            messages=[{'role': 'user', 'content': content_blocks(prompt, cache_prefix)}],
            output_config={'effort': effort,
                           'format': {'type': 'json_schema', 'schema': strict_schema(schema)}},
            # A safety classifier's false positive is re-run on the
            # recommended fallback model instead of failing the job.
            betas=['server-side-fallback-2026-07-01'],
            fallbacks='default',
        ) as stream:
            message = stream.get_final_message()
    except anthropic.APIStatusError as e:
        print(f'  -> Claude {model} failed: HTTP {e.status_code} {e.message}')
        return None
    except anthropic.APIConnectionError as e:
        print(f'  -> Claude {model} unreachable: {e}')
        return None
    _record(model, message.usage)
    if message.stop_reason == 'refusal':
        print(f'  -> Claude {model} declined the request')
        return None
    if message.stop_reason == 'max_tokens':
        print(f'  -> Claude {model} ran out of output tokens')
        return None
    text = next((block.text for block in message.content if block.type == 'text'), '')
    _last.model = getattr(message, 'model', None) or model
    try:
        return json.loads(text)
    except ValueError as e:
        print(f'  -> Claude {model} returned unparseable JSON: {e}')
        return None


if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
    if not get_config():
        print('Not configured: set ANTHROPIC_API_KEY in .env')
        raise SystemExit(1)
    print('Model:', get_config()[1], '- effort:', get_config()[2])
    print('JSON round-trip:', chat_json(
        'Score this job 1-10 and say why in one sentence: "Fractional CTO, remote".',
        {'type': 'object',
         'properties': {'score': {'type': 'integer'},
                        'reasoning': {'type': 'string'}},
         'required': ['score', 'reasoning']}))
