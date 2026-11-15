"""Which models, at what effort, each provider uses for each task.

The same settings for every provider (Claude, Infomaniak, Gemini, Groq),
named after it - `<P>` is CLAUDE, INFOMANIAK, GEMINI or GROQ:

    <P>_MODELS=a,b            the cascade for everything (tried in order)
    <P>_MODELS_SCORING=a,b    scoring jobs, and the small reads around it
    <P>_MODELS_WRITING=a,b    CVs, cover letters and their translation
    <P>_EFFORT=medium         how hard the model thinks: low, medium, high,
    <P>_EFFORT_SCORING=low      xhigh, max (each provider takes the levels
    <P>_EFFORT_WRITING=high     it has; see `effort_for`)

A task's setting wins over the general one, which wins over the provider's
own default (its module's cascade; no effort sent, except Claude's medium).
So "INFOMANIAK_MODELS_SCORING=mistralai/Mistral-Small-4-119B-2603" with
"INFOMANIAK_MODELS_WRITING=google/gemma-4-31B-it" scores with Mistral and
writes with gemma. Claude's older names still work: CLAUDE_MODEL,
CLAUDE_MODEL_SCORING and CLAUDE_MODEL_WRITING (a single model each).

Tasks a caller does not name (the applier's forms, the decline emails) use
the general settings.
"""

import os

TASKS = ('scoring', 'writing')
EFFORTS = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max')
# Older names, read after the generic ones of the same scope.
LEGACY_MODELS = {'claude': {None: 'CLAUDE_MODEL', 'scoring': 'CLAUDE_MODEL_SCORING',
                            'writing': 'CLAUDE_MODEL_WRITING'}}


def _env(name):
    return os.environ.get(name, '').strip().strip('"').strip("'")


def _names(provider, kind, task):
    """The settings to read, most specific first: the task's, then general."""
    prefix = f'{provider.upper()}_{kind}'
    scopes = ([task] if task in TASKS else []) + [None]
    names = []
    for scope in scopes:
        names.append(f'{prefix}_{scope.upper()}' if scope else prefix)
        if kind == 'MODELS' and scope in LEGACY_MODELS.get(provider, {}):
            names.append(LEGACY_MODELS[provider][scope])
    return names


def models(provider, task=None, default=None):
    """The model cascade for `provider` and `task`, as a list; `default`
    (the provider's own cascade) when nothing is set."""
    for name in _names(provider, 'MODELS', task):
        value = [m.strip() for m in _env(name).split(',') if m.strip()]
        if value:
            return value
    return list(default) if default else []


def effort(provider, task=None, default=None):
    """The effort level set for `provider` and `task` (lower case), else
    `default`. An unknown word is ignored, with a note."""
    for name in _names(provider, 'EFFORT', task):
        value = _env(name).lower()
        if value in EFFORTS:
            return value
        if value:
            print(f'  -> {name}={value!r} is not an effort level ({", ".join(EFFORTS)}); ignored')
    return default


def effort_for(levels, value):
    """`value` as one of the `levels` a provider accepts (ordered low to
    high): the same word when it has it, else the nearest one - "max" is
    "high" where there is nothing above, "minimal" is "low"."""
    if not value or not levels:
        return None
    if value in levels:
        return value
    rank = EFFORTS.index(value)
    known = [level for level in levels if level in EFFORTS]
    return min(known, key=lambda level: (abs(EFFORTS.index(level) - rank), -EFFORTS.index(level)))


def describe(provider, default_models=(), default_effort=None):
    """{task: (models, effort)} - for the dashboard and `python llm.py`."""
    return {task or 'other': (models(provider, task, default_models), effort(provider, task, default_effort))
            for task in TASKS + (None,)}
