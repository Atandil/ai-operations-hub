"""Pure parsing helpers for worker attempts: delivery requests and required files."""
import hashlib
import json
from pathlib import Path
import re

from .directives import directive_lines

NO_INTEGRATION_ERROR = 'Requested deployment requires a verified Hub integration.'


def parse_outcome(report):
    """Return the last JSON object in an HQ-Outcome line and any explicit HQ-Review hold."""
    claim, review = {}, False
    for line in report.splitlines():
        head, _, rest = line.partition(':')
        if head == 'HQ-Review' and rest.strip():
            review = True
        elif head == 'HQ-Outcome':
            try:
                value = json.loads(rest)
            except ValueError:
                continue
            if isinstance(value, dict):
                claim = value
    return claim, review


def requested_delivery(brief, report=None):
    """Delivery stages for the trusted worker (HQ-GIT-01, HQ-ACCESS).

    Write tasks merge the verified task branch into private main by default; `HQ-Integrate: off` keeps one branch-only.
    `HQ-Deploy: <name>[, <name>]` additionally runs the worker-side hooks of those names (`--deploy-hook NAME=PATH`).
    The agent may request the same stages for its authorised scope with one final-message line
    `HQ-Delivery: {"integrate": "main", "deploy": ["<name>"]}`; the sandboxed agent never runs them itself.
    """
    # Amendment blocks retain the historical brief as evidence.  A replacement
    # description supersedes its delivery directives, including removed ones.
    # Comment-only amendments do not replace the last description.
    description_header = ('The owner changed the task description; this is now the current scope and supersedes the '
                          'description above (narrowed or removed requirements and stops apply):\n')
    scope = brief
    for block in brief.split('\n\n--- HQ owner amendment ---\n')[1:]:
        if description_header in block:
            scope = block.split(description_header, 1)[1]
            scope = re.split(r'\n(?:Owner comment \d{4}-\d\d-\d\d |Amendments considered up to |\n--- HQ automatic continuation ---)', scope, 1)[0]
    values = {}
    for line in directive_lines(scope):
        key, _, value = line.partition(':')
        if key in ('HQ-Integrate', 'HQ-Deploy'):
            values.setdefault(key, value.strip())
    deploy = [d for d in re.split(r'[,\s]+', values.get('HQ-Deploy') or '') if d]
    integrate = values.get('HQ-Integrate', 'main') != 'off'
    asked = parse_delivery(report)
    if asked:
        integrate = integrate or asked['integrate']
        deploy += [d for d in asked['deploy'] if d not in deploy]
    deploy = [d for d in deploy if re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,40}', d)][:4]
    return {'integrate': integrate or bool(deploy), 'deploy': deploy, 'push': (asked or {}).get('push', [])}


PUSH_KEYS = {'repo': r'[a-z0-9][a-z0-9._-]{0,63}', 'ref': r'[A-Za-z0-9][A-Za-z0-9._/-]{0,99}',
             'sha': r'[0-9a-f]{40}', 'from': r'/[^\0\n]{1,400}'}


BARE_DELIVERY = ('integrate', 'integrate main', 'main')  # the unambiguous bare forms of {"integrate":"main"}


def parse_delivery(text):
    """Last `HQ-Delivery: {json}` line of the final report, or None.

    `push` lists fast-forward updates of registered project repositories the agent prepared in a local clone:
    [{"repo": "<registry name>", "ref": "<branch>", "sha": "<40-hex commit>", "from": "<absolute clone path>"}].
    """
    found = None
    for line in (text or '').splitlines():
        if line.startswith('HQ-Delivery:'):
            raw = line.partition(':')[2]
            try:
                found = {'integrate': 'main'} if raw.strip().lower() in BARE_DELIVERY else json.loads(raw)
            except ValueError:
                found = None
    if not isinstance(found, dict):
        return None
    deploy = found.get('deploy') or []
    deploy = [deploy] if isinstance(deploy, str) else [d for d in deploy if isinstance(d, str)]
    push = [p for p in (found.get('push') if isinstance(found.get('push'), list) else [])
            if isinstance(p, dict) and all(isinstance(p.get(k), str) and re.fullmatch(v, p[k]) and '..' not in p[k]
                                           for k, v in PUSH_KEYS.items())][:4]
    return {'integrate': found.get('integrate') == 'main' or bool(deploy), 'deploy': deploy, 'push': push}


# Hooks whose owner host (Worker) converges its target to origin/main on every idle cycle (`Worker.converge`).
# A worker without the hook records such a deployment as `converging`; Done does not wait for confirmation.
CONVERGING_HOOKS = {'hub-worker', 'hub-adapter'}
BUSY_EXIT = 75  # hook exit code: target busy (e.g. an attempt is running there), retry on a later cycle


def validate_required_files(workdir, brief):
    """Explicit immutable brief contract; missing, unsafe or incorrect files fail closed."""
    results = []
    root = Path(workdir).resolve()
    for line in brief.splitlines():
        if not line.startswith('HQ-Required-File:'):
            continue
        item = {'valid': False}
        try:
            spec = json.loads(line.partition(':')[2])
            name, expected = spec['path'], spec['sha256']
            target = root / name
            if (Path(name).is_absolute() or '..' in Path(name).parts
                    or not target.resolve().is_relative_to(root)
                    or not re.fullmatch(r'[0-9a-f]{64}', expected)):
                raise ValueError('unsafe path or invalid sha256')
            item['path'] = name
            data = target.read_bytes()
            item.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
            item['valid'] = item['sha256'] == expected
        except (ValueError, KeyError, TypeError, OSError):
            item['error'] = 'Invalid contract or required file missing/unreadable'
        results.append(item)
    return results
