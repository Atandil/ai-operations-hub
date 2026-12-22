"""OpenCode (OpenRouter) provider helpers: launch config, private-file hiding, output parsing, route eligibility.

The model sees only the attempt worktree, so files that may hold secrets, client data or candidate information are
removed from it (git `skip-worktree`, never a deletion in the commit) while OpenCode runs and restored afterwards.
"""
import json
import os
import re
import subprocess

VERSION = '1.19.6'  # pinned in deploy/docker-worker/Dockerfile
# Default route: free, tool-capable, 1M context (OpenRouter, verified 2026-12-21 on worker-host-2: file write via tool, 2 steps, cost 0).
# Override per worker with HQ_OPENCODE_MODEL, per task with a `HQ-Model: <openrouter id>` line in the brief.
DEFAULT_MODEL = 'nvidia/nemotron-3.5-super-vl:free'
# Native OpenRouter fallback (`models` request field), used only behind a :free primary, so a fallback is never paid.
# Override with HQ_OPENCODE_FALLBACKS (comma list; empty disables).
FREE_FALLBACKS = ('recursive/flint-v1.1:free', 'scaledown/toolcall:free')
# Models verified to bill the owner's Google AI Studio BYOK key (usage.is_byok, cost 0); they are exempt from the paid reserve.
BYOK_MODELS = ('google/gemini-3.5-flash-lite',)
RESERVE_USD = 0.5  # paid-model floor on the shared capped key; free and BYOK models are not blocked by it
MAX_SECONDS = 1800
# Provider-visible environment: nothing but what the CLI needs. No worker token, GitHub token or coordinator URL.
ENV_KEEP = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TERM', 'TMPDIR', 'USER', 'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL',
            'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL')

# Files that hold actual secrets or confidential data are removed from the provider's worktree (nothing else is gated).
PRIVATE_PATH = re.compile(r'(^|/)\.env|\.(key|pem|p12|pfx)$|(^|/)id_(rsa|ed25519)|(^|/)config/(worker-grants|job_intel_\w*profile)'
                          r'|(^|/)aihub/project_registry\.json$|^(contexts|reports)/|Career Evidence', re.IGNORECASE)
MODEL_LINE = re.compile(r'^\s*HQ-Model:\s*(\S+)\s*$', re.IGNORECASE | re.MULTILINE)


def exposed(path):
    return not PRIVATE_PATH.search(path)


def select_model(brief='', environ=None):
    """OpenRouter model id for this run: `HQ-Model:` line in the brief, else HQ_OPENCODE_MODEL, else the free default."""
    environ = os.environ if environ is None else environ
    found = MODEL_LINE.search(brief or '')
    model = (found.group(1) if found else environ.get('HQ_OPENCODE_MODEL', '')).strip() or DEFAULT_MODEL
    model = model.removeprefix('openrouter/')
    return model if re.fullmatch(r'[\w.\-]+/[\w.\-:]+', model) else DEFAULT_MODEL


def is_free(model):
    return model.endswith(':free')


def fallbacks(model, environ=None):
    environ = os.environ if environ is None else environ
    if not is_free(model):
        return []  # an explicit paid or BYOK choice is never silently replaced
    chosen = environ.get('HQ_OPENCODE_FALLBACKS')
    listed = FREE_FALLBACKS if chosen is None else [m.strip() for m in chosen.split(',') if m.strip()]
    return [m for m in listed if is_free(m) and m != model][:3]


def config(model, web=False, shell=False, environ=None):
    """Launch config. Routing options use native OpenRouter request fields (`models` fallback, `provider` pinning)."""
    options = {}
    if fallbacks(model, environ):
        options['models'] = fallbacks(model, environ)
    if model.startswith('google/'):
        options['provider'] = {'only': ['google-ai-studio'], 'allow_fallbacks': False}  # Gemini via the owner's BYOK key
    return {'$schema': 'https://opencode.ai/config.json', 'share': 'disabled', 'autoupdate': False,
            'permission': {'edit': 'allow', 'bash': 'allow', 'webfetch': 'allow' if web else 'deny',
                           'external_directory': 'allow' if shell else 'deny'},
            **({'provider': {'openrouter': {'models': {model: {'options': options}}}}} if options else {})}


def classify(name, notes, values, requirements, pinned=False):
    """True when OpenCode may be tried first. An explicit pin always qualifies; otherwise the author's
    `HQ-Complexity: simple`. Jobs and executors run scripts, not agents."""
    if values.get('HQ-Job') or values.get('HQ-Executor'):
        return pinned
    return pinned or values.get('HQ-Complexity', '').strip().lower() == 'simple'


def env(base, key, model=DEFAULT_MODEL, web=False, shell=False):
    """Minimal child environment plus the OpenRouter key and the launch config (no other secret reaches the model)."""
    out = {k: v for k, v in base.items() if k in ENV_KEEP}
    out.update(OPENROUTER_API_KEY=key, OPENCODE_CONFIG_CONTENT=json.dumps(config(model, web, shell)), OPENCODE_DISABLE_AUTOUPDATE='1')
    return out


def hide_private(git, workdir):
    """Remove unexposed tracked files from the worktree (skip-worktree, so no deletion can be committed). Returns them."""
    files = git('ls-files', '-z', cwd=workdir).split('\0')
    hidden = [f for f in files if f and not exposed(f)]
    for start in range(0, len(hidden), 500):
        git('update-index', '--skip-worktree', '--', *hidden[start:start + 500], cwd=workdir)
    for start in range(0, len(hidden), 500):
        for path in hidden[start:start + 500]:
            (workdir / path).unlink(missing_ok=True)
    return hidden


def restore_private(git, workdir, hidden):
    for start in range(0, len(hidden), 500):
        chunk = hidden[start:start + 500]
        git('update-index', '--no-skip-worktree', '--', *chunk, cwd=workdir)
        git('checkout', '--', *chunk, cwd=workdir)


def parse(stdout):
    """(final text, usage, error) from `opencode run --format json` event lines."""
    text, usage, error, last = '', {'steps': 0, 'tool_calls': 0, 'cost_usd': 0.0, 'total_tokens': 0,
                                   'input_tokens': 0, 'output_tokens': 0}, None, None
    for line in (stdout or '').splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        part = event.get('part') if isinstance(event.get('part'), dict) else {}
        kind = event.get('type')
        if kind == 'text' and isinstance(part.get('text'), str):
            if last != 'text':
                text = ''
            text += part['text']
            last = 'text'
            continue
        if kind == 'tool_use':
            usage['tool_calls'] += 1
        elif kind == 'step_finish':
            usage['steps'] += 1
            usage['cost_usd'] = round(usage['cost_usd'] + float(part.get('cost') or 0), 6)
            tokens = part.get('tokens') or {}
            usage['total_tokens'] += int(tokens.get('total') or 0)
            usage['input_tokens'] += int(tokens.get('input') or 0)
            usage['output_tokens'] += int(tokens.get('output') or 0)
        elif kind == 'error':
            err = event.get('error') or {}
            error = str((err.get('data') or {}).get('message') or err.get('message') or err.get('name') or 'OpenCode error')
        last = kind
    return text.strip(), usage, error


def budget_error(info, model=DEFAULT_MODEL):
    """Refusal text when a paid model would run on a shared key below the reserve (`info` is the /key `data`).
    Free and BYOK models spend no paid balance, so they are never blocked by it."""
    if is_free(model) or model in BYOK_MODELS:
        return None
    if info.get('limit') is not None and info['limit'] - (info.get('usage') or 0) < RESERVE_USD:
        return 'OpenRouter paid budget reserve reached; choose a free model (HQ-Model: ...:free) or top up the key.'
    return None
