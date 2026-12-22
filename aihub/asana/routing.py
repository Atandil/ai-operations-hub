"""Directive parsing, gates, routing and scheduling windows."""
import base64
import datetime as dt
import json
import re

from .. import opencode, registry
from .common import (ACCESS_LEVELS, AGENTS, APPROVAL_ID, GATE_KEYS, ROUTING_KEYS,
                     AdapterError, ConfigError, ZoneInfo, directive_lines, note_directive, parse_time)


class RoutingMixin:
    @staticmethod
    def dependencies(info):
        """Native dependencies when available; explicit notes work on the free Asana plan."""
        gids = [d['gid'] for d in info.get('dependencies') or []]
        for line in directive_lines(info.get('notes')):
            if line.startswith('HQ-Depends-On:'):
                for gid in line.split(':', 1)[1].replace(',', ' ').split():
                    if not gid.isdigit():
                        raise ConfigError('HQ-Depends-On requires numeric Asana task GIDs.')
                    gids.append(gid)
        return list(dict.fromkeys(gids))

    def gates(self, info):
        """Parse optional gates from the notes; AdapterError names the first invalid directive.

        Only exact `HQ-Depends-On`, `HQ-Not-Before` and `HQ-Approval` lines are gates. An unknown
        `HQ-<Letters>:` directive (e.g. a typo) is invalid, so a misspelt gate can never run early.
        """
        gates = {'dependencies': self.dependencies(info), 'not_before': None, 'approvals': {}, 'normalised': []}
        seen = {}
        for line in directive_lines(info.get('notes')):
            key, sep, value = line.partition(':')
            if not sep or not re.fullmatch(r'HQ-[A-Za-z]+(-[A-Za-z]+)*', key):
                continue
            value = value.strip()
            if key == 'HQ-Not-Before':
                if not note_directive(seen, gates['normalised'], key, value):
                    raise ConfigError('HQ-Not-Before may appear only once (conflicting values).')
                if gates['not_before'] is not None:
                    continue  # identical repeat, already validated
                try:
                    moment = parse_time(value)
                except ValueError:
                    raise ConfigError(f'HQ-Not-Before is not a valid ISO 8601 timestamp: {value[:40]!r}.') from None
                if moment.tzinfo is None:
                    raise ConfigError('HQ-Not-Before must include a UTC offset (e.g. 2026-10-27T09:00:00+01:00 or Z).')
                gates['not_before'] = moment
            elif key == 'HQ-Approval':
                approval_id, bar, scope = (part.strip() for part in value.partition('|'))
                if not APPROVAL_ID.match(approval_id) or not bar or not scope or len(scope) > 300:
                    raise ConfigError('HQ-Approval must be `<id> | <scope>` (id [A-Za-z0-9_-]{1,32}, scope up to 300 characters).')
                if not note_directive(seen, gates['normalised'], key, scope, approval_id):
                    raise ConfigError(f'Duplicate HQ-Approval id {approval_id} with a different scope.')
                if approval_id in gates['approvals']:
                    continue  # identical repeat
                gates['approvals'][approval_id] = scope
            elif key == 'HQ-Stage':
                try:
                    spec = json.loads(value)
                except ValueError:
                    raise ConfigError(f'{key} requires a JSON object.') from None
                if not isinstance(spec, dict):
                    raise ConfigError(f'{key} requires a JSON object.')
            elif key not in ('HQ-Depends-On', 'HQ-Required-File', 'HQ-Author', 'HQ-Notify', *ROUTING_KEYS):
                raise ConfigError(f'Unknown HQ directive {key!r}; supported: {", ".join(GATE_KEYS + ROUTING_KEYS)}.')
        return gates

    def routing(self, info, gates):
        """Provider order and access for the assignment from `HQ-Agent`, `HQ-Agent-Strict`, `HQ-Access`.

        Only exact directive lines count (or one ending a sentence, see `directive_lines`); prose such as
        "Preferred executor: Codex" is not routing.
        `config.defaults.providers` is the authorized provider set, in priority order. An explicit provider
        goes first; when not strict the other authorized providers follow as a fallback that Coordinator applies
        only while choosing a provider for the not-yet-started attempt. Strict lists only that provider, so
        the assignment waits. `live-change` uses the task's Ready authorization and is dispatched as
        workspace-write. A legacy live-change record is optional; explicit approval gates remain effective.
        """
        values, seen, normalised = {}, {}, []
        for line in directive_lines(info.get('notes')):
            key, sep, value = line.partition(':')
            if sep and key in ROUTING_KEYS:
                if not note_directive(seen, normalised, key, value):
                    raise ConfigError(f'{key} may appear only once (conflicting values).')
                values.setdefault(key, value.strip())
        authorized = list(self.defaults['providers'])
        agent = values.get('HQ-Agent', 'auto').lower()
        if agent not in AGENTS:
            raise ConfigError(f'HQ-Agent must be one of {", ".join(AGENTS)}: {agent[:40]!r}.')
        strict = values.get('HQ-Agent-Strict', 'false').lower()
        if strict not in ('true', 'false'):
            raise ConfigError(f'HQ-Agent-Strict must be true or false: {strict[:40]!r}.')
        if values.get('HQ-Web', 'on').lower() not in ('on', 'off'):
            raise ConfigError(f"HQ-Web must be on or off: {values['HQ-Web'][:40]!r}.")
        if agent != 'auto' and agent not in authorized:
            raise ConfigError(f'HQ-Agent {agent} is not an authorized provider ({", ".join(authorized)}).')
        if agent == 'auto' and strict == 'true':
            raise ConfigError('HQ-Agent-Strict: true needs an explicit HQ-Agent (claude, codex or opencode).')
        providers = authorized if agent == 'auto' else ([agent] if strict == 'true' else
                                                         [agent] + [p for p in authorized if p != agent])
        if agent == 'opencode':
            providers = ['opencode']  # an explicit pin is never silently substituted
        elif len(providers) > 1:
            providers = [p for p in providers if p != 'opencode']  # tried first only when eligible, below
        access = values.get('HQ-Access', self.defaults['access']).lower()
        if access not in ACCESS_LEVELS:
            raise ConfigError(f'HQ-Access must be one of {", ".join(ACCESS_LEVELS)}: {access[:40]!r}.')
        live = values.get('HQ-Live-Change')
        if access == 'live-change' and live is not None:
            parts = [part.strip() for part in (live or '').split('|')]
            if len(parts) != 5 or not all(parts):
                raise ConfigError('HQ-Access: live-change needs `HQ-Live-Change: <action> | <environment> | <scope> | '
                                  '<date> | <conditions>` (all five parts).')
        elif live is not None:
            raise ConfigError('HQ-Live-Change is only valid with HQ-Access: live-change.')
        required = values.get('HQ-Requires')
        executor = values.get('HQ-Executor', '').lower()
        if executor == 'local-only':
            raise ConfigError('Local execution has been retired; prepare only.')
        if executor and executor not in self.registry['executors']:
            raise ConfigError(f'HQ-Executor must be a registered executor: '
                              f'{", ".join(sorted(self.registry["executors"]))}.')
        job = values.get('HQ-Job', '').lower() or None
        if job is not None:
            if job not in self.registry['jobs']:
                raise ConfigError(f'HQ-Job {job[:40]!r} is not a registered job; known: {", ".join(sorted(self.registry["jobs"]))}.')
            if executor and executor != self.registry['jobs'][job]['executor']:
                raise ConfigError(f'HQ-Job {job} runs on executor {self.registry["jobs"][job]["executor"]}, not {executor}.')
        requirements = list(dict.fromkeys(self.defaults['requirements']))
        worker = values.get('HQ-Worker')
        if worker is not None:
            # Registered hosts: config.workers {id: {"providers": [...]}} (optional provider list); default worker-1 only.
            known = self.config.get('workers') or self.registry['workers'] or {'worker-1': {}}
            worker = worker.lower().strip()
            # Tolerate one trailing sentence mark ("worker-1.") only when the result is an exact registered id.
            if worker not in known and worker[-1:] in ('.', ',') and worker[:-1].strip() in known:
                worker = worker[:-1].strip()
            if worker not in known:
                raise ConfigError(f'HQ-Worker {worker[:40]!r} is not a registered worker; known: {", ".join(sorted(known))}.')
            offered = (known[worker] or {}).get('providers')
            if offered is not None and not job and not set(providers) & set(offered):
                raise ConfigError(f'HQ-Worker {worker} lacks capability cli:{providers[0]} (offers: {", ".join(offered) or "none"}); '
                                  'no other host is substituted. Change HQ-Agent/HQ-Worker or drop HQ-Worker.')
            requirements.append(f'worker:{worker}')
        if required is not None:
            if required != required.lower():
                raise ConfigError('HQ-Requires labels must be lowercase.')
            labels = required.replace(',', ' ').split()
            if not labels or any(not registry.TYPED_REQUIREMENT.fullmatch(label) for label in labels):
                raise ConfigError('HQ-Requires must list capability labels: api:<name>, ssh:<host>:<account>, sudo:<host>:<target>[:<scope>], repo:<name>, '
                                  'runtime:python|php:<major.minor> (lowercase).')
            requirements = list(dict.fromkeys(requirements + labels))
        # Trusted site metadata (adapter config `site_requirements`: {"host": "ssh:<host>:<account>"}) routes a task that
        # names the site to a worker offering its access from the start; skipped when no worker can satisfy the full set.
        text = f"{info.get('name') or ''}\n{info.get('notes') or ''}".lower()
        for host, label in (self.config.get('site_requirements') or {}).items():
            if (str(host).lower() in text
                    and not registry.capability_satisfied(label, requirements)
                    and self.workers_listed() and self.capability_gap(requirements + [label]) is None):
                requirements.append(label)
        # `HQ-Deploy: NAME` can only run on a worker that registered that hook (`deploy:NAME`): route there from the start,
        # so the task is not dispatched to a host that cannot deploy. Skipped when no listed worker offers the full set.
        hooks = [f'deploy:{n.lower()}' for n in re.split(r'[,\s]+', values.get('HQ-Deploy') or '') if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', n)]
        if hooks and self.workers_listed() and self.capability_gap(list(dict.fromkeys(requirements + hooks))) is None:
            requirements = list(dict.fromkeys(requirements + hooks))
        if executor:
            requirements = list(dict.fromkeys(requirements + [f'executor:{executor}']))
        if job:
            requirements = list(dict.fromkeys(requirements + registry.job_requirements(self.registry, job)))
        # OpenCode (OpenRouter) is used when the operator lists it in `defaults.providers`: an explicit pin, or an
        # unpinned task marked `HQ-Complexity: simple`, which keeps the other providers as fallback.
        if agent == 'opencode':
            requirements = list(dict.fromkeys(requirements + ['cli:opencode']))
        elif (agent == 'auto' and strict == 'false' and 'opencode' in authorized
              and opencode.classify(info.get('name'), info.get('notes'), values, requirements)
              and (not self.workers_listed() or self.capability_gap(list(dict.fromkeys(requirements + ['cli:opencode']))) is None)):
            providers = ['opencode'] + [p for p in providers if p != 'opencode']
        if len(requirements) > 20:
            raise ConfigError('Combined assignment requirements exceed the Coordinator limit of 20 labels.')
        lines = [f'Routing: agent {agent}{" (strict)" if strict == "true" else ""}, access {access}'
                 + (f', worker {worker}.' if worker else '.')]
        if job:
            lines.append(f'Deterministic job {job} (executor {self.registry["jobs"][job]["executor"]}); no AI agent is run.')
        if access == 'live-change':
            lines.append(f'Live change authorized by Ready within task scope: {live or "see task scope"} ' +
                         '(follow AGENTS.md; report missing execution capabilities for a scoped handoff).')
        return {'providers': providers, 'access': 'workspace-write' if access == 'live-change' else access,
                'requirements': requirements, 'line': lines, 'normalised': normalised}

    def workers_listed(self):
        """True when the coordinator lists registered workers (so a capability gap check is meaningful, not skipped)."""
        status, reply = self.hub_call('GET', '/v1/workers')
        return status == 200 and bool(reply.get('workers'))

    def dependency_sources(self, info):
        """Latest successful HQ results unblock work independently of Asana completion."""
        sources = []
        for gid in self.dependencies(info):
            assignments = self.assignments(gid)
            if not assignments or assignments[0]['state'] != 'completed':
                return None
            aid = assignments[0]['id']
            status, view = self.hub_call('GET', f'/v1/assignments/{aid}')
            attempts = view.get('attempts') or []
            if status != 200 or not attempts or not attempts[-1].get('report_id'):
                return None
            # Owner rejection of content must block successors even if execution exited zero.
            if self.has_marker(self.asana.stories(gid), f'[hq-a{aid}:content-failed]'):
                return None
            if self.completion_error(aid):
                return None  # prerequisites obey the same trusted completion checks
            delivery = None
            for meta in view.get('artifacts') or []:
                if meta['name'] == 'delivery.json' and str(meta.get('attempt_id')) == str(attempts[-1]['attempt_id']):
                    code, art = self.hub_call('GET', f'/v1/artifacts/{meta["id"]}')
                    if code != 200:
                        return None
                    delivery = json.loads(base64.b64decode(art['content_base64']))
            if delivery is None or (delivery.get('committed') and not delivery.get('pushed')):
                return None
            sources.append(f'Prerequisite Asana {gid}: successful assignment {aid}, report '
                           f'{attempts[-1]["report_id"]}.')
            if delivery.get('committed'):
                sources.append(f'Read prerequisite artifacts from Git commit {delivery["head_commit"]} '
                               f'on historical branch {delivery["branch"]}. Fetch the exact commit (the branch may be deleted) and use git show '
                               '<commit>:<path>; do not assume its files are on main or merge it automatically.')
        return sources

    def not_before(self, info):
        if info.get('start_at'):
            return info['start_at'], f'not_before: {info["start_at"]} (Asana start time)'
        if info.get('start_on'):
            if ZoneInfo is None:
                raise AdapterError('Python zoneinfo is required to resolve start dates.')
            local = dt.datetime.fromisoformat(info['start_on']).replace(tzinfo=ZoneInfo(self.timezone))
            return local.isoformat(), (f'not_before: {local.isoformat()} ({self.timezone}; Asana start date '
                                       f'{info["start_on"]} interpreted as 00:00 local time)')
        return None, None
