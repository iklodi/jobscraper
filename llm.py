"""Every model provider, asked in the candidate's order.

LLM_PROVIDERS in .env names the providers in the order they are tried: the
first is the default, the rest its fallbacks. The default order is

    infomaniak,claude,gemini,groq

and a provider missing from the setting is never asked. One that is not
configured (no key) is skipped. Each answers `chat_json(prompt, schema)`
with a dict, or None so the next one is tried:

- infomaniak, claude: the answer is constrained to the JSON Schema.
- gemini, groq: JSON mode only; the schema is not sent (as before), so the
  prompt's own description of the shape is what they follow.

`private=True` keeps text to the schema providers (Infomaniak, Claude) -
used for the decline emails, which never go to Gemini or Groq.

Every provider can split its work between models, and set how hard they
think, the same way: <P>_MODELS, <P>_MODELS_SCORING, <P>_MODELS_WRITING,
<P>_EFFORT, <P>_EFFORT_SCORING, <P>_EFFORT_WRITING (model_settings.py).
`chat_json(task=)` hands each provider the task, and it reads its own.
Effort goes to Claude as `effort`, to Infomaniak and Groq as
`reasoning_effort`, to Gemini as its thinking level; a model that refuses
it is asked again without. `python llm.py` prints what each task uses.
"""

import json
import os
import threading

import claude
import infomaniak
import model_settings

GEMINI_MODELS = [
#    'gemini-3.1-pro-preview',
    'gemini-3.5-flash',
    'gemini-3-flash-preview',
    'gemini-3.1-flash-lite',
]
GROQ_MODELS = [
    'openai/gpt-oss-120b',
    'openai/gpt-oss-20b',
]
DEFAULT_ORDER = ('infomaniak', 'claude', 'gemini', 'groq')
# The effort levels each takes (low to high); Claude's are in claude.py.
GEMINI_EFFORTS = ('minimal', 'low', 'medium', 'high')
GROQ_EFFORTS = ('low', 'medium', 'high')
PRIVATE = ('infomaniak', 'claude')


def _json_from(text):
    """The object in a reply that may be fenced or have words around it."""
    text = (text or '').strip()
    start, end = text.find('{'), text.rfind('}')
    if start != -1 and end != -1:
        text = text[start:end + 1]
    return json.loads(text)


_state = threading.local()


def answered_by():
    """(provider, model) that gave this thread's last llm.chat_json answer,
    or (None, None). The scorer picks its weight set by the model."""
    return getattr(_state, 'answered', (None, None))


class Gemini:
    _clients = {}
    _last = threading.local()

    @classmethod
    def last_model(cls):
        return getattr(cls._last, 'model', None)

    @staticmethod
    def get_config():
        return os.environ.get('GEMINI_API_KEY', '').strip() or None

    _no_effort = set()      # models that refused a thinking level

    @classmethod
    def chat_json(cls, prompt, schema, temperature=None, task=None, effort=None, models=None):
        key = cls.get_config()
        if not key:
            return None
        from google import genai
        from google.genai import types
        client = cls._clients.get(key) or cls._clients.setdefault(key, genai.Client(api_key=key))
        effort = model_settings.effort_for(GEMINI_EFFORTS, effort or model_settings.effort('gemini', task))

        def ask(model, level):
            thinking = types.ThinkingConfig(thinking_level=level.upper()) if level else None
            return client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(response_mime_type='application/json',
                                                   thinking_config=thinking))

        for model in models or model_settings.models('gemini', task, GEMINI_MODELS):
            try:
                level = effort if model not in cls._no_effort else None
                try:
                    response = ask(model, level)
                except Exception as e:
                    if not level or not ('400' in str(e) or 'invalid_argument' in str(e).lower()):
                        raise
                    print(f'  -> Gemini {model} refused thinking level {level}; asking without it')
                    cls._no_effort.add(model)
                    response = ask(model, None)
                answer = _json_from(response.text)
                cls._last.model = model
                return answer
            except Exception as e:
                text = str(e).lower()
                if '429' in text or 'resource_exhausted' in text or 'quota' in text:
                    print(f'  -> Gemini {model} rate limited. Cascading to next model...')
                elif '503' in text or 'unavailable' in text:
                    print(f'  -> Gemini {model} overloaded. Cascading to next model...')
                else:
                    print(f'  -> Gemini error on {model}: {e}')
        return None


class Groq:
    _clients = {}
    _last = threading.local()

    @classmethod
    def last_model(cls):
        return getattr(cls._last, 'model', None)

    @staticmethod
    def get_config():
        return os.environ.get('GROQ_API_KEY', '').strip() or None

    _no_effort = set()      # models that refused reasoning_effort

    @classmethod
    def chat_json(cls, prompt, schema, temperature=0.1, task=None, effort=None, models=None):
        key = cls.get_config()
        if not key:
            return None
        from groq import Groq as Client
        client = cls._clients.get(key) or cls._clients.setdefault(key, Client(api_key=key))
        effort = model_settings.effort_for(GROQ_EFFORTS, effort or model_settings.effort('groq', task))

        def ask(model, level):
            extra = {'reasoning_effort': level} if level else {}
            return client.chat.completions.create(
                model=model, messages=[{'role': 'user', 'content': prompt}],
                response_format={'type': 'json_object'},
                temperature=0.1 if temperature is None else temperature, **extra)

        for model in models or model_settings.models('groq', task, GROQ_MODELS):
            try:
                level = effort if model not in cls._no_effort else None
                try:
                    response = ask(model, level)
                except Exception as e:
                    if not level or '400' not in str(e):
                        raise
                    print(f'  -> Groq {model} refused reasoning_effort={level}; asking without it')
                    cls._no_effort.add(model)
                    response = ask(model, None)
                answer = _json_from(response.choices[0].message.content)
                cls._last.model = model
                return answer
            except Exception as e:
                text = str(e).lower()
                if '429' in text or 'rate_limit' in text:
                    print(f'  -> Groq {model} rate limited. Cascading...')
                elif '503' in text:
                    print(f'  -> Groq {model} overloaded. Cascading...')
                else:
                    print(f'  -> Groq error on {model}: {e}')
        return None


PROVIDERS = {'infomaniak': infomaniak, 'claude': claude, 'gemini': Gemini, 'groq': Groq}


def order(private=False):
    """Configured provider names, in the order they are asked."""
    setting = os.environ.get('LLM_PROVIDERS', '')
    names = [n.strip().lower() for n in setting.split(',') if n.strip()]
    unknown = [n for n in names if n not in PROVIDERS]
    if unknown:
        print(f"  -> LLM_PROVIDERS: unknown provider(s) {', '.join(unknown)} ignored "
              f"(known: {', '.join(PROVIDERS)})")
    names = list(dict.fromkeys(n for n in names if n in PROVIDERS)) or list(DEFAULT_ORDER)
    if private:
        names = [n for n in names if n in PRIVATE]
    return [n for n in names if PROVIDERS[n].get_config()]


def configured(private=False):
    return bool(order(private))


def chat_json(prompt, schema, temperature=0.1, private=False, task=None, cache_prefix=None):
    """The first answer matching `schema`, trying providers in order; None
    when none answers. `task` ('scoring', 'writing') picks each provider's
    models and effort for that task (model_settings.py); `cache_prefix`
    (the start of the prompt shared by every job) is Claude's prompt
    caching."""
    _state.answered = (None, None)
    for name in order(private):
        extra = {'task': task}
        if name == 'claude':
            extra['cache_prefix'] = cache_prefix
        provider = PROVIDERS[name]
        result = provider.chat_json(prompt, schema, temperature=temperature, **extra)
        if result:
            last = getattr(provider, 'last_model', None)
            _state.answered = (name, last() if last else None)
            return result
    return None


DEFAULTS = {'infomaniak': (infomaniak.DEFAULT_MODELS, None), 'claude': ([claude.DEFAULT_MODEL], claude.DEFAULT_EFFORT),
            'gemini': (GEMINI_MODELS, None), 'groq': (GROQ_MODELS, None)}


def describe():
    """{provider: {task: (models, effort)}} for the providers that are asked,
    in order."""
    return {name: model_settings.describe(name, *DEFAULTS[name]) for name in order()}


# Model ids that are not chat models: embeddings, speech, images, music,
# agents. Left out of `available_models`.
NOT_CHAT = ('embed', 'bge_', 'mini_lm', 'tts', 'image', 'banana', 'lyria', 'whisper', 'orpheus',
            'transcribe', 'robotics', 'computer-use', 'antigravity', 'deep-research', 'customtools',
            'guard', 'omni')


def available_models():
    """{provider: [model id, ...]}: the chat models each configured provider
    lists for this key, now (one listing call each). An error is reported
    in place of the list."""
    out = {}
    for name in [n for n in PROVIDERS if PROVIDERS[n].get_config()]:
        try:
            if name == 'infomaniak':
                ids = infomaniak.list_models()
            elif name == 'claude':
                ids = [m.id for m in claude._get_client(claude.get_config()[0]).models.list(limit=100)]
            elif name == 'gemini':
                from google import genai
                client = genai.Client(api_key=Gemini.get_config())
                ids = [m.name.removeprefix('models/') for m in client.models.list()
                       if 'generateContent' in (m.supported_actions or [])]
            else:
                from groq import Groq as Client
                ids = [m.id for m in Client(api_key=Groq.get_config()).models.list().data]
            out[name] = sorted(i for i in ids if not any(word in i.lower() for word in NOT_CHAT))
        except Exception as e:
            out[name] = [f'(could not list: {e})']
    return out


if __name__ == '__main__':
    import sys
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'), override=True)
    if '--models' in sys.argv:
        for name, ids in available_models().items():
            print(name)
            for model_id in ids:
                print('  ', model_id)
        raise SystemExit(0)
    for name, tasks in describe().items():
        print(name)
        for task, (models, effort) in tasks.items():
            print(f'  {task:8} {", ".join(models)}' + (f'  (effort {effort})' if effort else ''))
