"""Static worker/executor/job registry. A JSON file, no service.

`workers` extends the legacy `config.workers` shape ({id: {"providers": [...]}}); a coordinator
`config.workers` still wins. Jobs are named scripts run by the worker from its own checkout: the
brief only names a job, it never supplies a command. Common result: {status: complete|blocked|incomplete,
summary, artifacts, usage?, cost_class}.
"""
import json
from pathlib import Path
import re

from .directives import directive_lines

ROOT = Path(__file__).resolve().parent.parent
STATUSES = ('complete', 'blocked', 'incomplete')
COST_CLASSES = ('script', 'local', 'free', 'subscription', 'metered')
JOB_LINE = re.compile(r'^HQ-Job:[ \t]*(\S+)[ \t]*$')
NAME = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
INTEGRATION_REQUIREMENTS = ('api:asana', 'api:github', 'api:openrouter')
CAPABILITY_ALIASES = {
    'asana': 'api:asana', 'github-api': 'api:github',
    **{f'{service}:{operation}': target for service, target in
       (('asana', 'api:asana'), ('github', 'api:github'))
       for operation in ('read', 'write')},
}
TYPED_REQUIREMENT = re.compile(
    r'^(?:ssh:[a-z0-9][a-z0-9._-]*:[a-z0-9][a-z0-9._-]*|'
    r'sudo:[a-z0-9][a-z0-9._-]*:[a-z0-9][a-z0-9._-]*(?::[a-z0-9][a-z0-9._-]*)?|'
    r'repo:[a-z0-9][a-z0-9._-]*|runtime:(?:python|php):[0-9]+\.[0-9]+)$')


def canonical_capability(label):
    """Route configured integrations; read/write are operations, never separate grants."""
    name = label.lower()
    return CAPABILITY_ALIASES.get(name, name)


def advertised_capabilities(labels):
    """Keep old immutable assignments claimable while publishing canonical facilities."""
    canonical = {canonical_capability(label) for label in labels}
    # Operation names are accepted on input only; never advertise them as permissions.
    legacy = {old for old, new in CAPABILITY_ALIASES.items() if ':' not in old and new in canonical}
    return sorted(canonical | legacy)


def capability_satisfied(required, offered):
    """Full sudo covers a scope on that host/target; scopes never imply full sudo."""
    required = canonical_capability(required)
    have = {canonical_capability(label) for label in offered}
    return required in have or (required.startswith('sudo:') and len(required.split(':')) == 4
                               and required.rsplit(':', 1)[0] in have)


class RegistryError(ValueError):
    pass


def load(path=None):
    data = json.loads(Path(path or Path(__file__).with_name('registry.json')).read_text())
    for key in ('workers', 'executors', 'jobs'):
        if not isinstance(data.get(key), dict):
            raise RegistryError(f'registry.{key} must be an object.')
    for name, spec in data['jobs'].items():
        if not NAME.match(name) or spec.get('executor') not in data['executors']:
            raise RegistryError(f'job {name!r} needs a valid name and a registered executor.')
        if data['executors'][spec['executor']].get('kind') != 'script' or not spec.get('script'):
            raise RegistryError(f'job {name!r} must use a script executor with a script path.')
    return data


def job_from_brief(brief):
    match = next(filter(None, map(JOB_LINE.match, directive_lines(brief))), None)
    return match.group(1).lower() if match else None


def job_requirements(registry, job):
    """Labels Coordinator must match for a job: the job itself, its executor and the declared host needs."""
    spec = registry['jobs'][job]
    return [f'job:{job}', f'executor:{spec["executor"]}', *spec.get('requires', [])]


def offered_jobs(registry, capabilities):
    have = set(capabilities)
    return sorted(name for name, spec in registry['jobs'].items()
                  if all(capability_satisfied(label, have) for label in spec.get('requires', [])))


def normalize_result(raw, default_cost='script'):
    """Validate a job's result into the common shape; anything malformed is `incomplete`, never `complete`."""
    if not isinstance(raw, dict) or raw.get('status') not in STATUSES:
        return {'status': 'incomplete', 'summary': 'Job produced no valid common result.', 'artifacts': [],
                'cost_class': default_cost}
    cost = raw.get('cost_class') if raw.get('cost_class') in COST_CLASSES else default_cost
    result = {'status': raw['status'], 'summary': str(raw.get('summary') or '')[:2000],
              'artifacts': [str(a)[:200] for a in raw.get('artifacts') or []][:20], 'cost_class': cost}
    if isinstance(raw.get('usage'), dict):
        result['usage'] = raw['usage']
    if isinstance(raw.get('detail'), dict):
        result['detail'] = raw['detail']
    return result


def script_path(registry, job):
    path = (ROOT / registry['jobs'][job]['script']).resolve()
    if not path.is_relative_to(ROOT) or not path.is_file():
        raise RegistryError(f'job {job} script is missing or outside the checkout.')
    return path
