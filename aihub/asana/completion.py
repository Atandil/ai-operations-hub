"""Completion target, converged-deployment checks and Review comments."""
import json
import re
import time
from pathlib import Path

from .. import registry
from ..worker_health import parse_labels
from ..worker_outcome import BARE_DELIVERY, NO_INTEGRATION_ERROR, parse_delivery, parse_outcome, requested_delivery
from .common import AdapterError, INTEGRATION_REQUIREMENTS


SUCCESS = ('success', 'done')
CONTINUE_EFFECTS = ('none', 'known')
CONTEXT_LIMIT = re.compile(r'context (?:window|length)|maximum context|prompt is too long|max(?:imum)?[ _]output[ _]tokens|output token limit', re.I)
REVISION = r'(?:\s+(?:at\s+)?(?P<sha>[0-9a-f]{7,40}))?'
MAIN_STEP = re.compile(r'(?:wrapper\s+)?(?:merge|integrat(?:e|es|ion))\s+(?:into|to)\s+(?:private\s+)?main' + REVISION, re.I)
DEPLOY_STEP = re.compile(r'deploy(?:s)?\s+(?:to\s+)?(?P<target>[\w-]+)' + REVISION, re.I)
DEPLOY_READBACK = re.compile(
    r'(?:verify (?:deployment|deployed revision|(?:deployed )?sha)|post[- ]deploy verification of the rollout)'
    r'(?: on (?P<target>[\w-]+))?' + REVISION, re.I)
DEPLOYED_SHA_FILE = '/srv/ai-ops-hub/DEPLOYED_SHA'  # Coordinator's own install marker, written by asana-install.sh
FRESH_SECONDS = 900  # same freshness as hub_watch.WORKER_FRESH_SECONDS
CONTINUATION_NOTE = '\n\n--- HQ automatic continuation ---\n'


def _full_sha(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}', value) is not None


MISSING_ERROR_IDENTITY = 'error-identity-not-recorded'


class CompletionMixin:
    def claimed_outcome(self, aid):
        """The report's last `HQ-Outcome` object ({} when absent or invalid) and whether it raised `HQ-Review`."""
        attempt, contents = self.attempt_artifacts(aid)
        report = contents.get('report.md', (None, b''))[1].decode(errors='replace')
        claim, review = parse_outcome(report)
        if not claim and not review and CONTEXT_LIMIT.search(str(attempt.get('error_summary') or '')[-600:]):
            # The exhausted model cannot write HQ-Outcome; the wrapper-preserved branch is the handover (not a provider
            # quota: another session with fresh context continues the same scope).
            claim = {'status': 'incomplete', 'error': 'context-or-output-limit', 'effects': 'known', 'synthetic': True,
                     'completed': ['partial work preserved by the wrapper (see Handover)'],
                     'pending': ['continue the original scope from the handover']}
        if not claim and not review:
            claim = self.job_claim(contents)
        if claim.get('status') == 'incomplete' and not review and self.verification_only(
                claim, contents, converged=not self.convergence_pending(aid)):
            claim = dict(claim, status='success')
        return claim, review

    @staticmethod
    def job_claim(contents):
        """A registry script job writes no report: its own `result.json` (known job, exit 0, valid `complete`) is the success claim.

        Any other job result (incomplete, blocked, non-zero exit, malformed) yields no claim, so a genuine failure stays a failure."""
        try:
            doc = json.loads(contents['result.json'][1])
            known = doc['job'] in registry.load()['jobs']
        except (KeyError, ValueError, TypeError, registry.RegistryError):
            return {}
        if known and doc.get('exit_code') == 0 and registry.normalize_result(doc)['status'] == 'complete':
            return {'status': 'success', 'effects': 'none', 'synthetic': True}
        return {}

    @staticmethod
    def verification_only(claim, contents, *, converged=False):
        """An incomplete run whose every Pending item the wrapper's trusted evidence already covers.

        Same conservative reconciliation as the continuation brief (`reconcile_pending`); unknown effects, no
        pending items, or any uncovered, ambiguous or conflicting item keeps the run incomplete.
        """
        pending = [str(p) for p in claim.get('pending') or []]
        return bool(pending) and not str(claim.get('owner_action') or '').strip() \
            and claim.get('effects') in CONTINUE_EFFECTS \
            and not CompletionMixin.reconcile_pending(pending, contents, converged=converged)[1]

    def convergence_pending(self, aid):
        """True while a verified success still waits on a converging target reaching the integrated main.

        The Coordinator reads its own DEPLOYED_SHA. A converging `hub-worker` deployment is read from the
        `health:v1:revision:` (or `code:`) and `main:` labels of every worker that offers the `deploy:hub-worker` hook:
        converged when each reports a fresh registration and runs the integrated main, or the current main when that has
        moved on (main only advances by fast-forward integration, so it descends from the integrated sha). A worker that
        is missing, silent or stale cannot prove convergence, and a malformed receipt holds rather than closes. The task
        stays Running and no assignment is created meanwhile; no AI call is made.
        """
        _, contents = self.attempt_artifacts(aid)
        if 'integration.json' not in contents:
            return False
        try:
            merged = json.loads(contents['integration.json'][1])
            main = merged.get('main_sha')
            names = {d.get('name') for d in merged.get('deployments') or [] if isinstance(d, dict) and d.get('converging')}
            if not names:
                return False
            if not merged.get('integrated') or not merged.get('remote_main_verified') or not _full_sha(main):
                return True
            if 'hub-adapter' in names:
                path = Path(self.config.get('deployed_sha_file') or DEPLOYED_SHA_FILE)
                try:
                    if path.read_text().strip() != main:
                        return True
                except OSError:
                    return True  # A missing or unreadable marker cannot prove convergence.
            if 'hub-worker' not in names:
                return False
            rows = [parse_labels(w.get('capabilities')) for w in self.registered_workers()
                    if 'deploy:hub-worker' in (w.get('capabilities') or [])]
            return not rows or any(
                not row.get('code') or row['code'] not in (main[:12], row.get('main'))
                or not 0 <= time.time() - int(row.get('ts') or 0) <= FRESH_SECONDS for row in rows)
        except (KeyError, ValueError, TypeError, AttributeError, OSError):
            return True

    def convergence_expired(self, aid):
        """True once the integration receipt is older than `convergence_timeout_seconds` (default 6 h)."""
        from .common import parse_time
        attempt, contents = self.attempt_artifacts(aid)
        try:
            meta, _ = contents['integration.json']
            stamp = (meta or {}).get('created_at') or attempt.get('finished_at')
            ts = parse_time(stamp or '').timestamp()
        except (KeyError, ValueError, TypeError, AttributeError):
            return False
        return time.time() - ts > int(self.config.get('convergence_timeout_seconds') or 21600)

    def continuation_stop(self, aid, reconcile_owner=False):
        """Allow one continuation for each distinct reported error, without replaying unknown effects."""
        claim, review = self.claimed_outcome(aid)
        if review:
            return 'the agent requested an owner decision (HQ-Review)'
        if claim.get('status') != 'incomplete':
            return ('no HQ-Outcome line' if not claim else f'outcome {claim.get("status")!r}') + '; not continued'
        action = str(claim.get('owner_action') or '').strip()
        if action and not reconcile_owner:
            return f'worker reported an owner prerequisite (unverified): {action[:300]}'
        if not str(claim.get('error') or '').strip():
            return 'the incomplete outcome names no underlying error'
        old = self.assignment_view(aid)['assignment']
        route = self.continuation_route(claim, aid, old)
        self.__dict__.setdefault('routes', {})[aid] = route
        if route['stop']:
            return route['stop']
        if claim.get('effects') in CONTINUE_EFFECTS and not any(str(c).strip() for c in claim.get('completed') or []) \
                and route['requirements'] == list(old['requirements']):
            return 'no completed step (no meaningful progress)'
        error = re.sub(r'[^a-z0-9]+', '-', str(claim['error']).lower()).strip('-')
        key = old['request_key']
        for previous in re.findall(r'-[ca](\d+)', key):
            prior, _ = self.claimed_outcome(int(previous))
            prior_error = re.sub(r'[^a-z0-9]+', '-', str(prior.get('error') or '').lower()).strip('-')
            # A prior run that left no error identity is stored as an explicit marker, never withholding the continuation:
            # the marker differs from every named error, so a distinct-error continuation stays eligible (once per marker).
            prior_error = prior_error or MISSING_ERROR_IDENTITY
            # The same error is a repeat only on the same route: a newly validated capability (another worker) is a different method.
            if error == prior_error \
                    and set(route['requirements']) <= set(self.assignment_view(int(previous))['assignment']['requirements']):
                return 'this error was already continued in this Ready move'
        return route['stop']

    def continuation_route(self, claim, aid, old=None):
        """Normalise capability hints, preserving the original route for unknown effects."""
        old = old if old is not None else self.assignment_view(aid)['assignment']
        reqs = list(old['requirements'])
        if claim.get('effects') not in CONTINUE_EFFECTS:
            return {'stop': None, 'requirements': reqs}
        needs = claim.get('needs')
        if needs in (None, []):
            needs = self.inferred_needs(claim, reqs)  # omitted needs: a label the evidence names and a registered worker offers
            if not needs:
                return {'stop': None, 'requirements': reqs}
            return {'stop': None, 'requirements': reqs + needs}
        if isinstance(needs, str) and needs.strip():
            needs = [needs]  # a single label string equals a one-element list; same validation follows
        workers = self.registered_workers()
        normalized = [registry.canonical_capability(n.strip()) for n in needs if isinstance(n, str)] if isinstance(needs, list) else []
        if not isinstance(needs, list) or len(needs) != len(normalized) or len(needs) > 8 or any(
                not self.routable_label(n, workers) for n in normalized):
            return {'stop': f'malformed or unregistered needs {json.dumps(needs)[:200]} in HQ-Outcome',
                    'requirements': reqs}
        reqs += [n for n in dict.fromkeys(normalized) if not registry.capability_satisfied(n, reqs)]
        if len(reqs) > 20:
            return {'stop': 'continuation requirements exceed the Coordinator limit of 20 labels',
                    'action': 'Reduce the task requirements, then move it to Ready.'}
        gap = self.capability_gap(reqs, workers)
        return {**gap, 'requirements': reqs} if gap else {'stop': None, 'requirements': reqs}

    @staticmethod
    def routable_label(label, workers):
        if not label or label.startswith(('health:', 'worker:')):
            return False
        return (label in INTEGRATION_REQUIREMENTS or bool(registry.TYPED_REQUIREMENT.fullmatch(label))
                or any(label in (w.get('capabilities') or []) for w in workers))

    def registered_workers(self):
        status, reply = self.hub_call('GET', '/v1/workers')
        workers = reply.get('workers') if status == 200 and isinstance(reply, dict) else None
        return [w for w in workers or [] if isinstance(w, dict) and w.get('worker_key')]

    @staticmethod
    def worker_capabilities(worker):
        return [*(worker.get('capabilities') or []), f'worker:{worker["worker_key"]}']

    def inferred_needs(self, claim, reqs):
        """Canonical ssh/sudo labels named in the outcome's own error/pending text that no current requirement covers and
        that a registered worker offers together with the existing requirements; never a grant, only a routing hint."""
        text = ' '.join(json.dumps(claim.get(k)) for k in ('error', 'pending', 'owner_action') if claim.get(k)).lower()
        found = [n for n in dict.fromkeys(re.findall(r'\b(?:ssh|sudo):[a-z0-9][a-z0-9._-]*:[a-z0-9][a-z0-9._-]*(?::[a-z0-9][a-z0-9._-]*)?', text))
                 if registry.TYPED_REQUIREMENT.fullmatch(n) and not registry.capability_satisfied(n, reqs)]
        if not found:
            return []
        workers = self.registered_workers()
        needs = []
        for label in found[:4]:
            if workers and not self.capability_gap(reqs + needs + [label], workers):
                needs.append(label)
        return needs

    def capability_gap(self, reqs, workers=None):
        """None, or {'stop', 'action'} when no registered worker can ever offer the full requirement set.

        Shared by the first dispatch (explicit targets such as a pin or `ssh:` access must not fall through to another
        host) and by continuations. An offline or busy worker is temporary and is not a gap.
        """
        workers = self.registered_workers() if workers is None else workers
        if not workers:
            return None  # worker list unavailable: the coordinator matches at claim time
        gaps = {}
        for w in workers:
            have = self.worker_capabilities(w)
            gaps[w['worker_key']] = [r for r in reqs if not registry.capability_satisfied(r, have)]
        if any(not g for g in gaps.values()):
            return None
        pin = next((r for r in reqs if r.startswith('worker:')), None)
        free = {k: [r for r in g if r != pin] for k, g in gaps.items()}
        other = next((k for k, g in free.items() if not g), None)
        if pin and other:
            there = f'{", ".join(gaps[pin[7:]])} missing there' if gaps.get(pin[7:]) else 'no such worker is registered or online'
            return {'stop': f'the pin {pin} prevents the remaining work ({there})',
                    'action': f'Change HQ-Worker {pin[7:]} to {other} (or drop the pin), then move the task to Ready.'}
        key, miss = min(free.items(), key=lambda kv: len(kv[1]))
        return {'stop': f'no registered worker offers all of: {", ".join(reqs)}',
                'action': f'Restore {", ".join(miss)} on worker {key} (closest match; sudo scopes never satisfy full sudo), '
                          'then move the task to Ready.'}

    def assignment_view(self, aid):
        status, view = self.hub_call('GET', f'/v1/assignments/{aid}')
        if status != 200:
            raise AdapterError(f'Coordinator assignment {aid}: HTTP {status}')
        return view

    def continue_assignment(self, aid, task=None, stories=(), delta=None):
        """Create the one linked continuation (`<key>-c<aid>`) with the predecessor's immutable brief.

        Idempotent through Coordinator: once created it is the task's latest assignment, so the predecessor is never
        synced again. Returns None, or the reason Coordinator refused it.
        """
        claim, _ = self.claimed_outcome(aid)
        old = self.assignment_view(aid)['assignment']
        route = self.__dict__.get('routes', {}).get(aid) or self.continuation_route(claim, aid)
        if route['stop']:
            return route['stop']
        error = re.sub(r'[^a-z0-9]+', '-', str(claim.get('error') or '').lower()).strip('-')[:60]
        verified, pending = self.trusted_delivery(aid, claim.get('pending') or [])
        unknown = claim.get('effects') not in CONTINUE_EFFECTS
        if unknown:
            guidance = ('The effects of that run are UNKNOWN: first establish the actual state with non-mutating readbacks (Git, '
                        'target, API, trusted receipts) and never replay a commit, deployment, send or external/client write. If '
                        'delivery is verified, report success with that evidence. Resume writes only for items the readback '
                        'proves absent; never repeat or guess an item whose effect cannot be read back (a send, CRM or client '
                        'write): end incomplete with effects unknown and the exact evidence. Completed items below are '
                        'unverified claims. ')
        else:
            guidance = ('Treat Completed as verified: do not re-audit or re-diagnose it; execute the first Pending step now. '
                        'Re-check only what that step needs or what is stale or contradicted, and never repeat a commit, '
                        'deployment or external write. If the previous method did not work, change method (for example a '
                        'deterministic script or batch instead of manual steps) rather than repeat it. ')
        note = (f'Continuation of assignment {aid} after an incomplete run; same authorized scope. '
                f'Underlying error: {error}. {guidance}'
                'Do not repeat a continuation for the same underlying error.\n'
                f'Handover: {self.handover(aid)}\n'
                f'Completed: {json.dumps(claim.get("completed") or [])[:4000]}\n'
                + (f'Trusted delivery (wrapper evidence, not the agent claim): {verified}\n' if verified else '')
                + f'Pending: {json.dumps(pending)[:4000]}')
        brief = old['brief'].split(CONTINUATION_NOTE, 1)[0]
        # Owner amendments made during the run travel with this one continuation (no extra budget, no reset).
        delta = delta or (self.amendment_needed(task, stories, old['brief']) if task else None)
        if delta:
            amended_route = self.amendment_route(task, stories, delta)
            if amended_route is None:
                return 'waiting for amended task gates or valid routing'
            if delta['directives_changed']:
                route = {**route, 'requirements': list(dict.fromkeys(amended_route['requirements'] + [r for r in route['requirements'] if r not in old['requirements']]))}
        if delta and claim.get('owner_action'):
            note += ('\nFirst reconcile the reported owner action against current owner scope. Continue only '
                     'outstanding authorised work if resolved; otherwise report the genuine owner action. '
                     'Never waive acceptance or repeat completed or unknown effects.')
        brief = (self.amended_brief(old['brief'], delta, CONTINUATION_NOTE + note) if delta
                 else (brief + CONTINUATION_NOTE + note).encode()[:32000].decode(errors='ignore'))
        body = {'request_key': f'{old["request_key"]}-c{aid}', 'task_id': int(old['task_id']), 'brief': brief,
                'providers': amended_route['providers'] if delta and delta['directives_changed'] else old['providers'], 'requirements': route['requirements'],
                'access': amended_route['access'] if delta and delta['directives_changed'] else old['access'], 'timeout_seconds': int(old['timeout_seconds']), 'previous_assignment_id': int(aid)}
        if old.get('state') == 'unknown':
            body['reconcile_previous'] = True  # this attempt is the non-mutating reconciliation (the coordinator fences the old token)
        self.actions.append({'action': 'continue', 'request_key': body['request_key'], 'error': error})
        if self.dry_run:
            return None
        status, reply = self.hub_call('POST', '/v1/assignments', body)
        if status not in (200, 201) and reply.get('error') != 'request_key_conflict':  # conflict: already created
            return f'Coordinator refused the continuation ({reply.get("error", status)})'
        return None

    def handover(self, aid):
        """Where the predecessor's verified partial work lives (its delivery.json), so a fresh session resumes from it."""
        _, contents = self.attempt_artifacts(aid)
        try:
            d = json.loads(contents['delivery.json'][1])
        except (KeyError, ValueError):
            return 'no delivery record; no pushed work is known. Start from the latest main and inspect the repository.'
        files = ', '.join(str(f) for f in (d.get('changed_files') or [])[:30])
        if d.get('committed') or d.get('head_commit') != d.get('base_commit'):
            where = (f'branch {d.get("branch")} at {d.get("head_commit")} ' + ('(pushed and verified)' if d.get('remote_verified') else '(not verified on origin)'))
            marker = ''
            if d.get('remote_verified') and re.fullmatch(r'[0-9a-f]{40}', str(d.get('head_commit'))):
                # Machine-readable: the worker restores and verifies this branch/commit itself (aihub/worker_client.py).
                marker = f' HQ-Resume: {json.dumps({"branch": d.get("branch"), "commit": d.get("head_commit")})}'
            return (f'partial work is on {where}; changed files: {files or "none recorded"}. The worker restores it into your '
                    f'workspace merged with the latest main when it can verify it; check `git log` and build on it, do not '
                    f'redo it from scratch.{marker}')
        return 'the predecessor left no changes on its branch; start from the latest main.'

    def trusted_delivery(self, aid, pending):
        """(compact verified statement, pending minus items the wrapper's evidence verifiably covers)."""
        _, contents = self.attempt_artifacts(aid)
        ref = lambda name: f' (artifact {self.hub.url}/v1/artifacts/{contents[name][0]["id"]})' \
            if name in contents and contents[name][0] else ''
        facts, open_ = self.reconcile_pending(pending, contents, converged=not self.convergence_pending(aid))
        return '; '.join(f + (ref('integration.json') if f.startswith('private main') else '') for f in facts), open_

    @staticmethod
    def reconcile_pending(pending, contents, *, converged=False):
        """(trusted facts, Pending items left open) from delivery.json / integration.json only.

        Evidence counts when it is well-formed and error-free: a merged, remote-read-back main and deployments
        that are deployed and not converging. Items are split on `;`, `,`, `and`, `then`, `+`; an item is covered
        only if every clause explicitly matches integration into main, a named deploy, or deploy readback.
        A revision must match the proof for that operation. Anything else (tests, acceptance, ambiguous items, other targets,
        missing, malformed or conflicting proof) stays open.
        """
        pending = [str(p) for p in pending]
        try:
            merged = json.loads(contents['integration.json'][1])
            delivery = json.loads(contents['delivery.json'][1]) if 'delivery.json' in contents else {}
        except (KeyError, ValueError, TypeError):
            return [], pending
        if not isinstance(merged, dict) or not isinstance(delivery, dict) or merged.get('integration_error') \
                or merged.get('push_error') or any(delivery.get(k) for k in ('git_error', 'push_error', 'read_only_violation')):
            return [], pending
        facts, done = [], {}
        main = merged.get('main_sha') or ''
        main_ok = merged.get('integrated') and merged.get('remote_main_verified') and _full_sha(main)
        if main_ok:
            facts.append(f'private main {main} remote readback OK')
        deployments = merged.get('deployments') or []
        if not isinstance(deployments, list) or any(not isinstance(d, dict) for d in deployments):
            return [], pending
        for d in deployments:
            proof = d.get('deploy_proof')
            sha = proof.get('deployed_sha') if isinstance(proof, dict) else None
            name = d.get('name')
            if (isinstance(name, str) and _full_sha(sha) and (not main_ok or sha == main)
                    and d.get('deployed') is True and not d.get('converging') and not merged.get('deploy_error')):
                done[name.lower()] = sha
                facts.append(f'deployed+verified {name} {json.dumps(proof, sort_keys=True)[:200]}')
            elif d.get('converging') and converged and main_ok and not merged.get('deploy_error'):
                done[str(name).lower()] = 'compatible'  # accepts an unspecified revision only
                facts.append(f'verified running {name} at the required revision or a compatible descendant')
            elif d.get('converging'):
                facts.append(f'{d.get("name")} still converging (not verified)')

        def covered(clause):
            if match := MAIN_STEP.fullmatch(clause):
                return bool(main_ok and main.startswith((match['sha'] or '').lower()))
            if match := DEPLOY_STEP.fullmatch(clause):
                revision = done.get(match['target'].lower())
                return bool(revision and revision.startswith((match['sha'] or '').lower()))
            if match := DEPLOY_READBACK.fullmatch(clause):
                target = (match['target'] or '').lower()
                names = [d.get('name') for d in deployments]
                if target:
                    names = [n for n in names if isinstance(n, str) and target in (n.lower(), n.lower().split('-')[0])]
                return bool(names) and all(isinstance(n, str) and n.lower() in done
                                           and done[n.lower()].startswith((match['sha'] or '').lower()) for n in names)
            return False

        def clauses(item):
            previous_deploy = False
            for part in re.split(r'\s*(?:;|,|\band\b|\bthen\b|\+)\s*', item.strip()):
                if previous_deploy and not DEPLOY_STEP.fullmatch(part) and DEPLOY_STEP.fullmatch(f'deploy {part}'):
                    part = f'deploy {part}'
                previous_deploy = bool(DEPLOY_STEP.fullmatch(part))
                yield part

        return facts, [item for item in pending if not all(covered(c) for c in clauses(item))]

    def completion_error(self, aid):
        """Return the reason trusted delivery evidence cannot establish success, or None."""
        from ..worker_outcome import parse_delivery

        _, contents = self.attempt_artifacts(aid)
        claim, review = self.claimed_outcome(aid)
        if review:
            return 'The agent requested an owner decision (HQ-Review).'
        if claim.get('status') not in SUCCESS:
            return 'A positive HQ-Outcome success claim is missing.'
        try:
            delivery = json.loads(contents['delivery.json'][1]) if 'delivery.json' in contents else {}
            merged = json.loads(contents['integration.json'][1]) if 'integration.json' in contents else None
            report = contents.get('report.md', (None, b''))[1].decode(errors='replace')
            wanted = parse_delivery(report) or {'push': [], 'deploy': []}
            pushes = wanted['push']
            lines = [line.partition(':')[2] for line in report.splitlines() if line.startswith('HQ-Delivery:')]
            if lines and lines[-1].strip().lower() not in BARE_DELIVERY:
                try:
                    raw = json.loads(lines[-1])
                except ValueError:
                    return f'HQ-Delivery line is not valid JSON (use `HQ-Delivery: {{"integrate":"main"}}`): {lines[-1].strip()[:80]!r}.'
                if not isinstance(raw, dict) or not isinstance(raw.get('push', []), list) or len(raw.get('push', [])) != len(pushes):
                    return 'Project push request is malformed.'
            if delivery.get('read_only_violation'):
                return 'Read-only access was violated.'
            if delivery.get('git_error') or delivery.get('push_error') or (delivery.get('changed_files') and not delivery.get('committed')):
                return 'Hub workspace capture or push failed.'
            if delivery.get('committed'):
                if not delivery.get('pushed') or not delivery.get('remote_verified'):
                    return 'Hub branch push or remote readback is missing.'
                if not merged or not merged.get('integrated') or not merged.get('remote_main_verified'):
                    return 'Hub main integration or remote readback is missing.'
            if merged:
                if not delivery.get('committed') and not pushes and not merged.get('integrated'):
                    return 'Hub integration evidence is missing.'
                if any(merged.get(k) for k in ('integration_error', 'deploy_error', 'push_error')):
                    return 'A trusted integration, deployment or project push failed.'
                if merged.get('integrated') and not merged.get('remote_main_verified'):
                    return 'Hub main remote readback is missing.'
                deployments = merged.get('deployments') or []
                required = list(set((merged.get('deploy_requested') or []) + wanted['deploy']))
                if any(not (d.get('deployed') or d.get('converging')) for d in deployments) or any(
                        not any(d.get('name') == name and (d.get('deployed') or d.get('converging'))
                                for d in deployments) for name in required):
                    return 'Required deployment evidence is missing or failed.'
            elif pushes or wanted['deploy']:
                return 'Trusted project push or deployment evidence is missing.'
            records = (merged or {}).get('pushes') or []
            if len(records) != len(pushes):
                return 'Project push evidence is missing or unexpected.'
            for spec, record in zip(pushes, records, strict=True):
                target = (self.registry.get('repos') or {}).get(spec['repo']) or {}
                if (spec['ref'] not in target.get('refs', []) or record.get('repo') != spec['repo']
                        or record.get('ref') != spec['ref'] or not record.get('remote_verified')
                        or record.get('requested_sha', record.get('sha')) != spec['sha']
                        or not re.fullmatch(r'[0-9a-f]{40}', record.get('sha') or '')):
                    return 'Project repository, ref, commit or remote readback does not match trusted push evidence.'
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            return f'Delivery evidence is malformed ({error.__class__.__name__}: {str(error)[:120]}).'
        return None

    def current_scope_deploy(self, task):
        """Deploy targets named by the latest owner description (fresh read), or None for a scheduler snapshot.

        The assignment brief is an immutable record; the current description is the authority. An unreadable scope
        raises, so nothing closes or fails on a guess.
        """
        info = self.asana.task(task, fresh=True)
        notes = info.get('notes') if isinstance(info, dict) else None
        if not isinstance(notes, str):
            raise AdapterError('Current task scope unavailable')
        if '[hub-scheduler-action:' in notes:
            return None
        return requested_delivery(notes)['deploy']

    def delivery_gap(self, task, aid):
        """Current-scope deployments the trusted receipts do not show (empty when none is owed)."""
        owed = self.current_scope_deploy(task)
        if not owed:
            return []
        _, contents = self.attempt_artifacts(aid)
        try:
            merged = json.loads(contents['integration.json'][1]) if 'integration.json' in contents else {}
            shown = {d.get('name') for d in merged.get('deployments') or [] if d.get('deployed') or d.get('converging')}
        except (ValueError, TypeError, AttributeError):
            shown = set()
        return [name for name in owed if name not in shown]

    def superseded_deploy_failure(self, task, aid, summary):
        """True for a failed run whose only fault is a deployment the latest owner scope no longer requires.

        Needs the worker's exact no-integration error, a verified success claim, a clean no-change workspace, no
        integration receipt and no delivery request in the report; the current description must name no deployment.
        The agent report alone never waives a requirement: the scope is read from Asana, the effects from receipts.
        """
        attempt, contents = self.attempt_artifacts(aid)
        if NO_INTEGRATION_ERROR not in f"{attempt.get('error_summary') or ''} {summary.get('state_reason') or ''}":
            return False
        claim, review = self.claimed_outcome(aid)
        try:
            delivery = json.loads(contents['delivery.json'][1]) if 'delivery.json' in contents else None
        except ValueError:
            return False
        report = contents.get('report.md', (None, b''))[1].decode(errors='replace')
        asked = parse_delivery(report) or {'deploy': [], 'push': []}
        if (review or claim.get('status') not in SUCCESS or 'integration.json' in contents or not isinstance(delivery, dict)
                or any(delivery.get(k) for k in ('changed_files', 'committed', 'git_error', 'push_error', 'read_only_violation'))
                or asked['deploy'] or asked['push']):
            return False
        return self.current_scope_deploy(task) == []

    def branch_only_success(self, aid):
        """A verified success claim whose delivery is a pushed, read-back task branch with no integration requested:
        the owner reviews the branch (an explicitly scoped observation), nothing technical failed."""
        claim, review = self.claimed_outcome(aid)
        _, contents = self.attempt_artifacts(aid)
        try:
            delivery = json.loads(contents['delivery.json'][1]) if 'delivery.json' in contents else {}
        except ValueError:
            return False
        return (claim.get('status') in SUCCESS and not review and 'integration.json' not in contents
                and bool(delivery.get('committed') and delivery.get('pushed') and delivery.get('remote_verified'))
                and not any(delivery.get(k) for k in ('git_error', 'push_error', 'read_only_violation')))

    def completion_target(self, aid):
        """Resolve a verified success to the configured project outcome."""
        key = self.outcome_key()
        return key if key and self.completion_error(aid) is None else None

    def finish(self, task, aid, key):
        """Complete before moving so a failed completion remains in a polled section."""
        if key in ('done', 'to_settle'):
            self.act('complete', task, {}, lambda: self.asana.complete(task))
        self.act('move', task, {'to': self.names.get(key) or key, 'assignment': aid},
                 lambda: self.asana.move(task, self.sections[key]))

    def review(self, task, stories, aid, state, extra=()):
        self.review_states[aid] = state
        marker = f'[hq-a{aid}:review]'
        if self.has_marker(stories, marker):
            return
        attempt, contents = self.attempt_artifacts(aid)
        lines = [f'HQ assignment {aid}: {state}.', *extra]
        if state == 'completed':
            reason = self.completion_error(aid)
            if reason:
                lines.append(f'Completion verification: {reason}')
        if attempt.get('attempt_id'):
            lines.append(f'Attempt {attempt["attempt_id"]} on worker {attempt.get("worker")} with '
                         f'{attempt.get("provider")}; exit code {attempt.get("exit_code")}; '
                         f'report {attempt.get("report_id") or "none"}.')
        if state == 'unknown':
            lines.append('The outcome is unknown: reconcile it on Coordinator before moving this task back to Ready.')
        if 'delivery.json' in contents:
            try:
                delivery = json.loads(contents['delivery.json'][1])
            except ValueError:
                delivery = {}
            if delivery.get('committed'):
                url = (f' https://github.com/{self.github_repo}/tree/{delivery["branch"]}'
                       if self.github_repo and delivery.get('pushed') else '')
                lines.append(f'Branch {delivery.get("branch")} at {str(delivery.get("head_commit"))[:12]} '
                             f'({"pushed, remote readback " + ("OK" if delivery.get("remote_verified") else "MISMATCH or missing") if delivery.get("pushed") else "not pushed"}){url}; '
                             f'changed: {", ".join(delivery.get("changed_files") or []) or "none"}. Unreviewed until merged.')
            elif delivery:
                lines.append('No repository changes.')
            if delivery.get('pushed') and delivery.get('report_path') and self.github_repo:
                lines.append(f'Canonical report: https://github.com/{self.github_repo}/blob/'
                             f'{delivery["head_commit"]}/{delivery["report_path"]}; '
                             f'commit {delivery["head_commit"]}; outcome {state}.')
                lines.append(f'Machine result: https://github.com/{self.github_repo}/blob/'
                             f'{delivery["head_commit"]}/{delivery["result_path"]}')
            if delivery.get('read_only_violation'):
                lines.append('Read-only run changed files: not committed; see changes.patch.')
            code = delivery.get('worker_code') or {}
            if code:
                lines.append(f'Worker code {str(code.get("commit") or "no checkout")[:12]}, files {code.get("files_sha256")}.')
        if contents:
            # Artifacts stay on Coordinator (execution history); Asana carries this one comment, not one upload each.
            lines.append('Artifacts on Coordinator (HQ token): ' + ', '.join(
                f'{self.hub.url}/v1/artifacts/{meta["id"]} ({n}, sha256 {meta.get("sha256", "")[:12]})'
                for n, (meta, _) in contents.items()) + '.')
        if 'integration.json' in contents:
            try:
                merged = json.loads(contents['integration.json'][1])
            except ValueError:
                merged = {}
            if merged.get('integrated'):
                lines.append(f'Integrated into private main at {merged.get("main_sha")} (remote readback '
                             f'{"OK" if merged.get("remote_main_verified") else "missing"}).')
            for done in merged.get('deployments') or []:
                if done.get('converging'):
                    lines.append(f'Deployed {done.get("name")} by convergence (the target updates itself from main).')
                    continue
                lines.append(f'Deployed {done.get("name")}: {"OK" if done.get("deployed") else "FAILED"}; '
                             f'{json.dumps(done.get("deploy_proof") or {}, sort_keys=True)[:600]}')
        if 'result.json' in contents:
            try:
                from .. import resource
                lines.append(resource.resource_line(json.loads(contents['result.json'][1]).get('metrics'),
                                                    getattr(self.asana, 'stats', None)))
            except (ValueError, AttributeError):
                pass
        report = contents.get('report.md', (None, b''))[1].decode(errors='replace').strip()
        if report and state == 'completed':
            lines += self.follow_ups(task, aid, report)
            lines += self.planning_updates(task, aid, report)
        if report:
            lines += ['', report]
        self.comment_once(task, stories, marker, '\n'.join(lines))
