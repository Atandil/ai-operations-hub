"""Trusted delivery path of the worker: commit, push, integrate into main, deploy hooks, convergence."""
import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from . import dispatch
from .worker_outcome import BUSY_EXIT, CONVERGING_HOOKS, NO_INTEGRATION_ERROR, requested_delivery
from .worker_util import TransportError, _write_private, code_version, iso, utcnow


# git push stderr when the remote tip moved after our fetch (a plain non-fast-forward rejection).
RACE_SIGNS = ('[rejected]', 'non-fast-forward', 'fetch first')


class DeliveryFenced(dispatch.Error):
    """The attempt may no longer push or deploy; local work is kept and nothing external was started."""


class DeliveryMixin:
    auth_retry_delay = 1.0

    def authorization_lost(self):
        """Deterministic guard run immediately before every external write (attempt-branch push, main push, project push, deploy).

        Returns None only with live local flags (not cancelled, not fenced) AND a fresh heartbeat reply of 200 that
        names the lease `leased` with `cancel_requested` explicitly false. Anything else (no attempt context, stale token,
        lost lease, cancel, unreachable Hub, malformed reply) is a reason string: fail closed. Only the check is retried
        once on a transport error; an external operation is never replayed. Not atomic: an operation already started
        when the lease is lost or cancelled still finishes, and is reported as it happened.
        """
        fence, flags = getattr(self, 'fence', None), getattr(self, 'fence_flags', None)
        if not fence or flags is None:
            return 'no attempt lease context'
        if flags.get('cancelled') or flags.get('fenced'):
            return 'attempt cancelled or self-fenced'
        attempt, token = fence
        for tries in (0, 1):
            try:
                status, reply = self.api.post(f'/v1/worker/attempts/{attempt}/heartbeat', {'fencing_token': token})
            except TransportError:
                if tries:
                    return 'Hub unreachable; lease not confirmed'
                time.sleep(self.auth_retry_delay)
                continue
            break
        reply = reply if isinstance(reply, dict) else {}
        if status != 200:
            return f"lease not confirmed (HTTP {status}{', ' + str(reply['error']) if reply.get('error') else ''})"
        if reply.get('cancel_requested') is not False:
            return 'cancel requested or not explicitly absent'
        if reply.get('state') != 'leased':
            return 'lease state not confirmed as leased'
        return None

    def require_authorization(self, stage):
        reason = self.authorization_lost()
        if reason:
            raise DeliveryFenced(f'Authorisation lost before {stage}: {reason}; nothing was started, local work kept.')

    def finish_workspace(self, path, git, assignment, attempt, write):
        """Capture the complete change set; commit and push a task branch only; main is handled by deliver() when the brief asks."""
        delivery = {**git, 'head_commit': git['base_commit'], 'changed_files': [], 'committed': False,
                    'pushed': False, 'push_error': None, 'read_only_violation': False,
                    'access': 'workspace-write' if write else 'read-only', 'worker_code': code_version()}
        artifacts = []
        try:
            self._git('add', '-A', cwd=path)
            # Against base_commit, so commits the agent made itself count as changes, not only uncommitted files.
            files = [f for f in self._git('diff', '--cached', '--name-only', git['base_commit'], cwd=path).splitlines() if f]
            staged = bool(self._git('diff', '--cached', '--name-only', cwd=path).strip())
            if files:
                patch = self._git('diff', '--cached', '--binary', git['base_commit'], cwd=path) + '\n'
                artifacts.append(self._artifact('changes.patch', patch, 'text/x-diff'))
            if not write:
                # Read-only protects the inspected target, not the attempt's own report/result files.
                own = f"reports/hq-attempts/HUB-T{assignment['task_id']}-A{attempt}/"
                other = [f for f in files if not f.startswith(own)]
                if other:
                    delivery['read_only_violation'] = True
                    self._git('reset', '--quiet', '--', *other, cwd=path)
                    files = [f for f in files if f.startswith(own)]
            delivery['changed_files'] = files
            if files:
                staged = bool(self._git('diff', '--cached', '--name-only', cwd=path).strip())
                if staged:  # nothing to commit when the agent already committed everything
                    self._git('-c', 'user.name=HQ Worker worker', '-c', 'user.email=hq-worker@localhost', 'commit',
                              '--quiet', '-m', f"HQ assignment {assignment['id']} attempt {attempt}: agent changes (unreviewed)\n\n"
                              f"Hub task {assignment['task_id']}; brief sha256 {assignment['brief_sha256']}.", cwd=path)
                delivery['committed'] = True
                delivery['head_commit'] = self._git('rev-parse', 'HEAD', cwd=path)
                if self.push:
                    try:
                        self.require_authorization('attempt-branch push')
                        self._git('push', '--quiet', 'origin', f"HEAD:refs/heads/{git['branch']}", cwd=path)
                        delivery['pushed'] = True
                        # Lightweight readback: the remote branch tip must equal the commit we made.
                        tip = self._git('ls-remote', 'origin', f"refs/heads/{git['branch']}", cwd=path).split()
                        delivery['remote_head'] = tip[0] if tip else None
                        delivery['remote_verified'] = bool(tip) and tip[0] == delivery['head_commit']
                    except DeliveryFenced as error:
                        delivery['push_error'] = str(error)
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                        delivery['push_error'] = f'{error.__class__.__name__}: {(getattr(error, "stderr", "") or "")[-300:]}'
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
            delivery['git_error'] = error.__class__.__name__
        artifacts.append(self._artifact('delivery.json', json.dumps(delivery, indent=2), 'application/json'))
        return artifacts

    # --- trusted delivery phase: private main integration and deployment (HQ-GIT-01) -----
    def deliver(self, workdir, assignment, attempt, artifacts, write=True, report=None):
        """Runs in the worker process after the agent exits. Returns (status, error, extra artifacts).

        Stages come from the immutable brief or the agent's `HQ-Delivery` request. Read-only runs always publish their
        own report to main and never deploy. Never force-pushes, never edits protection, and never
        repeats a consumed attempt: a failure is reported in integration.json.
        """
        wanted = requested_delivery(assignment['brief'], report)
        pushes = wanted['push'] if write else []  # read-only runs never push project repositories
        if not write:
            wanted = {'integrate': True, 'deploy': []}  # own report only; never deploy
        delivery = json.loads(base64.b64decode(next(a['content_base64'] for a in artifacts if a['name'] == 'delivery.json')))
        hub = wanted['integrate'] and delivery.get('remote_verified') and delivery.get('changed_files')
        if not hub and wanted['deploy']:
            try:
                proof = None if pushes else self.predecessor_proof(workdir, assignment, wanted['deploy'], delivery)
            except dispatch.Error as exc:
                return 'failed', f'{NO_INTEGRATION_ERROR} {exc}', []
            if not proof:
                return 'failed', NO_INTEGRATION_ERROR, []
            error = self._deploy_all(proof, proof.pop('deploy_pending', []), assignment, proof['main_sha'])
            if proof['deployments'] and not error and all(d['deployed'] for d in proof['deployments']):
                proof.update(deployed=True, deploy_proof=proof['deployments'][-1].get('deploy_proof'))
            return ('failed' if error else 'completed'), error, [self._artifact('integration.json', json.dumps(proof, indent=2), 'application/json')]
        if not hub and not pushes:
            return 'completed', None, []
        record = {'branch': delivery.get('branch'), 'head_commit': delivery.get('head_commit'), 'integrated': False,
                  'deployed': False, 'deploy_requested': wanted['deploy'] if hub else []}
        extra, error = [], None
        if hub:
            try:
                record.update(self.integrate(workdir, assignment, attempt, delivery))
                record['main_ts'] = int(self._git('log', '-1', '--format=%ct', record['main_sha'], cwd=workdir))
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, dispatch.Error) as exc:
                record['integration_error'] = f"{exc.__class__.__name__}: {(getattr(exc, 'stderr', None) or str(exc))[-300:]}"
                error = 'Integration to private main blocked; see integration.json.'
        record['deployments'] = []
        error = error or self._deploy_all(record, [] if error or not hub else wanted['deploy'], assignment, record.get('main_sha'))
        if record['deployments'] and not error and all(d['deployed'] for d in record['deployments']):
            record.update(deployed=True, deploy_proof=record['deployments'][-1].get('deploy_proof'))
        record['pushes'] = []
        for spec in ([] if error else pushes):
            try:
                record['pushes'].append(self.push_project(spec))
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, dispatch.Error) as exc:
                record['push_error'] = f"{exc.__class__.__name__}: {(getattr(exc, 'stderr', None) or str(exc))[-300:]}"
                error = 'Project repository push refused; owner review required.'
                break
        extra.append(self._artifact('integration.json', json.dumps(record, indent=2), 'application/json'))
        return ('failed' if error else 'completed'), error, extra

    def _deploy_all(self, record, names, assignment, sha):
        """Run each named deploy hook for exactly `sha`, appending to record['deployments']; the error string or None."""
        for name in names:
            hook = self.deploy_hooks.get(name)
            if not hook and name in CONVERGING_HOOKS:
                record['deployments'].append({'name': name, 'deployed': False, 'converging': True})
                continue
            if not hook:
                record['deploy_error'] = f"No worker-side deploy hook named {name} is installed."
                return 'Deployment access missing; see integration.json.'
            try:
                self.require_authorization(f'deploy {name}')
            except DeliveryFenced as exc:
                record['deploy_error'] = str(exc)
                return 'Deployment not started: authorisation lost; see integration.json.'
            result = dict(self.deploy(hook, assignment, sha), name=name)
            record['deployments'].append(result)
            if not result['deployed']:
                record['deploy_error'] = result.get('deploy_error')
                return 'Deployment or acceptance check failed; see integration.json.'
        return None

    def predecessor_proof(self, workdir, assignment, deploy, delivery):
        """integration.json for a no-diff continuation whose predecessor chain already verified the integration.

        Only linked previous assignments of the same task count (a continuation, recovery, or a fresh Asana Ready
        authorisation). Walk past a hop with no receipt pair, at most 5, and read the first pair from the coordinator
        by digest: branch pushed and read back, main merged and read back. A hook that explicitly reports it stopped
        before any deployment can be retried for that exact revision. Requested targets
        already `deployed` (not converging) at that main SHA are reused; the rest are listed in `deploy_pending` and deployed
        by the caller for the verified checkout head, which must contain that main SHA and still be the remote main tip.
        Nothing is merged or deployed twice. Returns None when there is nothing to reuse; raises `dispatch.Error` with the
        reason when the chain exists but cannot be trusted.
        """
        prev = assignment.get('previous_assignment_id')
        if delivery.get('changed_files') or not prev:
            return None
        def fetch(path):
            status, body = self.api.get(path)
            return body if status == 200 and isinstance(body, dict) else {}
        key = assignment['request_key']
        try:
            for _ in range(5):
                view = fetch(f'/v1/worker/assignments/{prev}')
                old = view['assignment']
                old_key = old['request_key']
                ready = re.fullmatch(r'(asana:[0-9]+:ready:)[0-9]+', key)
                same_asana_task = ready and re.fullmatch(rf'{re.escape(ready[1])}[0-9]+(?:-[ac][0-9]+)*', old_key)
                if (str(old['task_id']) != str(assignment['task_id']) or int(old['id']) != int(prev)
                        or (not same_asana_task and key not in (f'{old_key}-c{prev}', f'{old_key}-a{prev}'))):
                    raise dispatch.Error('The previous assignment is not linked to this authorisation.')
                found = {}
                for meta in view['artifacts']:
                    if meta['name'] in ('integration.json', 'delivery.json'):
                        found[meta['name']] = max(found.get(meta['name'], meta), meta, key=lambda m: int(m['id']))
                if len(found) == 2:
                    break
                key, prev = old['request_key'], old.get('previous_assignment_id')  # no pair here: look one hop back
                if not prev:
                    raise dispatch.Error('No linked predecessor has both delivery and integration receipts.')
            else:
                raise dispatch.Error('No delivery and integration receipt pair was found in the last five assignments.')
            if found['integration.json']['attempt_id'] != found['delivery.json']['attempt_id']:
                raise dispatch.Error('The delivery and integration receipts belong to different attempts.')
            docs = {}
            for name, meta in found.items():
                art = fetch(f"/v1/worker/artifacts/{meta['id']}")
                raw = base64.b64decode(art['content_base64'])
                if hashlib.sha256(raw).hexdigest() != meta['sha256'] or art.get('sha256') != meta['sha256']:
                    raise dispatch.Error('A predecessor receipt did not match its recorded digest.')
                docs[name] = json.loads(raw)
            old_delivery, merged = docs['delivery.json'], docs['integration.json']
            main = merged['main_sha']
            done = {d['name']: d for d in merged['deployments'] if d.get('deployed') and not d.get('converging')
                    and (d.get('deploy_proof') or {}).get('deployed_sha') == main}
            failed = [d for d in merged['deployments'] if not d.get('deployed') and not d.get('converging')]
            if (not old_delivery.get('remote_verified') or not old_delivery.get('changed_files')
                    or old_delivery.get('head_commit') != merged.get('head_commit')
                    or not merged.get('integrated') or not merged.get('remote_main_verified')
                    or merged.get('integration_error') or merged.get('push_error')
                    or not re.fullmatch(r'[0-9a-f]{40}', main)):
                raise dispatch.Error('The predecessor receipt does not verify integration to main.')
            if ((merged.get('deploy_error') and not failed)
                    or any((d.get('deploy_proof') or {}).get('preflight_failed') is not True for d in failed)):
                raise dispatch.Error('The previous deployment did not prove it stopped before changing the target.')
            head = delivery['head_commit']
            if subprocess.run(['git', 'merge-base', '--is-ancestor', main, head], cwd=workdir).returncode:
                raise dispatch.Error('The integrated revision is not an ancestor of the current checkout.')
            pending = [name for name in deploy if name not in done]
            if pending:  # deploy only what the verified chain leaves undeployed, and only the live remote main tip
                if failed and main != head:
                    raise dispatch.Error('Main has moved since the failed preflight. Verify the new revision before deploying.')
                tip = self._git('ls-remote', 'origin', 'refs/heads/main', cwd=workdir).split()
                if not tip or tip[0] != head:
                    raise dispatch.Error('The current checkout no longer matches remote main.')
                main = head
        except dispatch.Error:
            raise
        except (KeyError, ValueError, TypeError, AttributeError, TransportError, subprocess.SubprocessError) as exc:
            raise dispatch.Error('The predecessor receipts or remote main could not be read.') from exc
        return {'branch': delivery.get('branch'), 'head_commit': head, 'integrated': True,
                'remote_main_verified': True, 'main_sha': main, 'idempotent': True, 'deployed': not pending,
                'deploy_requested': deploy, 'deployments': [done[name] for name in deploy if name in done], 'pushes': [],
                'deploy_pending': pending, 'deploy_proof': done[deploy[-1]].get('deploy_proof') if not pending else None,
                'reused_from': {'assignment': int(prev), 'attempt': found['integration.json']['attempt_id'],
                                'integration_artifact': found['integration.json']['id'],
                                'sha256': found['integration.json']['sha256']}}

    def push_project(self, spec):
        """Advance a registered project repository branch to a commit the agent prepared; never force.

        Only `registry.repos.<name>.refs` may move. Objects come from the agent's local clone (`from`); the remote
        uses the worker user's own SSH configuration (not the Hub deploy key). When the remote moved on, the
        commit is merged onto the current tip in a scratch worktree; a conflict stops with nothing pushed.
        The push is always a fast-forward and the remote is read back after it.
        """
        target = (self.registry.get('repos') or {}).get(spec['repo']) or {}
        if spec['ref'] not in (target.get('refs') or []):
            raise dispatch.Error(f"{spec['repo']}:{spec['ref']} is not a registered project push target")
        url, ref, sha = target['url'], f"refs/heads/{spec['ref']}", spec['sha']
        self.require_authorization('project push')
        cache = self.workdir / 'project-repos' / f"{spec['repo']}.git"
        if not cache.exists():
            self._git('init', '--quiet', '--bare', str(cache), cwd=self.workdir, hub_key=False)
        self._git('fetch', '--quiet', spec['from'], '+refs/heads/*:refs/hq-from/*', '+HEAD:refs/hq-from/HEAD',
                  cwd=cache, hub_key=False, timeout=300)
        self._git('cat-file', '-e', f'{sha}^{{commit}}', cwd=cache, hub_key=False)
        tip = self._git('ls-remote', url, ref, cwd=cache, hub_key=False, timeout=60).split()
        if not tip:
            raise dispatch.Error(f"{spec['repo']}:{spec['ref']} does not exist on the remote; branches are never created")
        if tip[0] != sha:
            self._git('fetch', '--quiet', url, f'+{ref}:refs/hq-remote/{spec["ref"]}', cwd=cache, hub_key=False, timeout=300)
            if subprocess.run(['git', 'merge-base', '--is-ancestor', sha, tip[0]], cwd=cache).returncode == 0:
                return {'repo': spec['repo'], 'ref': spec['ref'], 'sha': tip[0], 'previous': tip[0],
                        'pushed': False, 'remote_verified': True, 'requested_sha': spec['sha']}  # remote contains the commit
            if subprocess.run(['git', 'merge-base', '--is-ancestor', tip[0], sha], cwd=cache).returncode != 0:
                sha = self._merge_onto_tip(cache, spec, tip[0], sha)
            self._git('push', '--quiet', url, f'{sha}:{ref}', cwd=cache, hub_key=False, timeout=300)
            readback = self._git('ls-remote', url, ref, cwd=cache, hub_key=False, timeout=60).split()
            if not readback or readback[0] != sha:
                raise dispatch.Error('Remote readback differs from the pushed commit')
        return {'repo': spec['repo'], 'ref': spec['ref'], 'sha': sha, 'previous': tip[0],
                'pushed': tip[0] != sha, 'remote_verified': True, 'requested_sha': spec['sha']}

    def _merge_onto_tip(self, cache, spec, tip, sha):
        """Merge the prepared commit onto the current remote tip; a conflict refuses with nothing pushed."""
        scratch = Path(tempfile.mkdtemp(prefix='merge-', dir=self.workdir))
        try:
            self._git('worktree', 'add', '--quiet', '--detach', str(scratch / 'w'), tip, cwd=cache, hub_key=False)
            try:
                self._git('-c', 'user.name=HQ worker', '-c', 'user.email=hq-worker@localhost', 'merge', '--no-edit', '-m',
                          f"Merge {sha[:12]} into {spec['ref']}", sha, cwd=scratch / 'w', hub_key=False)
            except subprocess.CalledProcessError as exc:
                raise dispatch.Error(f"Merge conflict of {sha[:12]} with {spec['repo']}:{spec['ref']} ({tip[:12]}); "
                                  'nothing pushed') from exc
            return self._git('rev-parse', 'HEAD', cwd=scratch / 'w', hub_key=False)
        finally:
            subprocess.run(['git', 'worktree', 'remove', '--force', str(scratch / 'w')], cwd=cache, capture_output=True)
            subprocess.run(['git', 'worktree', 'prune'], cwd=cache, capture_output=True)
            shutil.rmtree(scratch, ignore_errors=True)

    def check_candidate(self, tree, files, timeout=180):
        """Proportionate gate on the actual merge tree (current main + this change). Always: changed Python files must
        compile (nothing is executed). Opt-in (`--pre-integration-check`): the changed tests/test_*.py modules must pass.
        Lint is advisory only: Ruff findings are printed to stderr when ruff is installed and never block delivery.
        Nothing is pushed on failure; the bounded error feeds the normal continuation."""
        py = [f for f in files if f.endswith('.py') and (tree / f).is_file() and not (tree / f).is_symlink()]
        for name in py:
            try:
                compile((tree / name).read_bytes(), name, 'exec')
            except (SyntaxError, ValueError) as exc:
                raise dispatch.Error(f'SyntaxError in the merge with current main: {exc}; no change pushed') from None
        if not py or not getattr(self, 'pre_integration_check', False):
            return
        mods = [f'tests.{Path(f).stem}' for f in py if re.fullmatch(r'tests/test_\w+\.py', f)]
        ruff = [shutil.which('ruff')] if shutil.which('ruff') else [sys.executable, '-m', 'ruff']
        try:
            lint = subprocess.run([*ruff, 'check', *py], cwd=tree, capture_output=True, text=True, timeout=timeout)
            if lint.returncode and 'No module named ruff' not in lint.stdout + lint.stderr:
                print('advisory lint findings (not blocking):\n' + (lint.stdout + lint.stderr).strip()[-1200:], file=sys.stderr)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if mods:
            try:
                run = subprocess.run([sys.executable, '-m', 'unittest', *mods], cwd=tree, capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise dispatch.Error('Pre-integration tests timed out; no change pushed') from None
            if run.returncode:
                raise dispatch.Error('Pre-integration tests failed on the merge with current main; no change pushed:\n'
                                     + (run.stdout + run.stderr).strip()[-1200:])

    def integrate(self, workdir, assignment, attempt, delivery):
        """Merge the verified task branch into origin/main without force; read main back from the remote."""
        branch, head, base = delivery['branch'], delivery['head_commit'], delivery['base_commit']
        if branch != f"hq/a{assignment['id']}-t{assignment['task_id']}-attempt-{attempt}":
            raise dispatch.Error('Branch identity differs from this attempt')
        files = [f for f in self._git('diff', '--name-only', base, head, cwd=workdir).splitlines() if f]
        if not files or sorted(files) != sorted(delivery['changed_files']):
            raise dispatch.Error('Branch changes differ from the recorded change set; refusing to integrate')
        if any(f.startswith(('.git/', '.github/')) or '..' in Path(f).parts for f in files):
            raise dispatch.Error('Change set touches repository control paths outside task scope')
        for _ in range(3):
            self._git('fetch', '--quiet', 'origin', 'main', cwd=workdir)
            main = self._git('rev-parse', 'FETCH_HEAD', cwd=workdir)
            landed = self._git('log', '-1', '--format=%H', '--fixed-strings', f'--grep=HQ-Attempt-Head: {head}', main, cwd=workdir)
            if landed or subprocess.run(['git', 'merge-base', '--is-ancestor', head, main], cwd=workdir).returncode == 0:
                return {'integrated': True, 'main_sha': main, 'idempotent': True, 'remote_main_verified': True}
            scratch = Path(tempfile.mkdtemp(prefix='integrate-', dir=self.workdir))
            try:
                self._git('worktree', 'add', '--quiet', '--detach', str(scratch / 'w'), main)
                tree = scratch / 'w'
                try:
                    # One squashed commit per change; the pushed task branch keeps the attempt commit for provenance.
                    self._git('-c', 'user.name=HQ Worker worker', '-c', 'user.email=hq-worker@localhost', 'merge', '--squash', '--quiet', head, cwd=tree)
                    self._git('-c', 'user.name=HQ Worker worker', '-c', 'user.email=hq-worker@localhost', 'commit', '--quiet',
                              '-m', f"HQ assignment {assignment['id']} (Hub task {assignment['task_id']}, attempt {attempt}): "
                              f"{', '.join(files[:3])}{' …' if len(files) > 3 else ''}\n\nHQ-Attempt-Branch: {branch}\n"
                              f"HQ-Attempt-Head: {head}\nHQ-Brief-Sha256: {assignment['brief_sha256']}", cwd=tree)
                except subprocess.CalledProcessError as exc:
                    self._git('reset', '--hard', '--quiet', cwd=tree)
                    raise dispatch.Error('Merge conflict with current main; no change pushed') from exc
                merged = self._git('rev-parse', 'HEAD', cwd=tree)
                self.check_candidate(tree, files)
                try:
                    self.require_authorization('main integration push')
                    self._git('push', '--quiet', 'origin', f'{merged}:refs/heads/main', cwd=tree)
                except subprocess.CalledProcessError as exc:
                    # Only a lost race (main moved since the fetch) is retried; auth, deploy-key, protection or hook
                    # refusals surface at once with git's own message instead of a misleading "main kept moving".
                    if any(sign in (exc.stderr or '') for sign in RACE_SIGNS):
                        continue  # refetch and re-check, never force
                    raise
                tip = self._git('ls-remote', 'origin', 'refs/heads/main', cwd=tree).split()
                if not tip or tip[0] != merged:
                    raise dispatch.Error('Remote main readback differs from the pushed merge')
                return {'integrated': True, 'main_sha': merged, 'idempotent': False, 'remote_main_verified': True}
            finally:
                subprocess.run(['git', 'worktree', 'remove', '--force', str(scratch / 'w')], cwd=self.repo, capture_output=True)
                shutil.rmtree(scratch, ignore_errors=True)
        raise dispatch.Error('Main kept moving or push failed after 3 attempts; no change forced')

    def converge(self):
        """Between attempts, bring every installed converging hook's target to origin/main.

        Whoever changed main (any worker, the owner's Mac), Worker, Coordinator and Worker2 follow within one poll.
        Each hook proves the running revision itself; failed versions are tried once per main (busy targets are retried), so a
        broken main never loops. When this host runs hub-worker, the other hooks wait until it is deployed at this
        main (a failed hub-worker holds them until the next main). Results go to the journal and `converged.json`; Coordinator reads the running
        revisions from registrations and DEPLOYED_SHA.
        """
        hooks = {n: h for n, h in self.deploy_hooks.items() if n in CONVERGING_HOOKS}
        if not hooks or not self.repo:
            return {}
        try:
            self._git('fetch', '--quiet', 'origin', 'main', timeout=60)
            main = self._git('rev-parse', 'FETCH_HEAD')
        except (OSError, subprocess.SubprocessError):
            return {}
        self.prune_merged_branches(main)
        state = self._load('converged.json') or {}
        results = {}
        # hub-worker first: the other hooks run this checkout's deploy scripts, which must already be the new main.
        for name, hook in sorted(hooks.items(), key=lambda item: (item[0] != 'hub-worker', item[0])):
            worker_state = state.get('hub-worker') or {}
            if name != 'hub-worker' and 'hub-worker' in hooks and not (worker_state.get('sha') == main and worker_state.get('deployed')):
                # The other hooks run this checkout's deploy scripts: never from an old or failed hub-worker checkout.
                print(json.dumps({'converge': name, 'sha': main, 'skipped': 'hub-worker not deployed at this main'}), file=sys.stderr)
                break
            if state.get(name, {}).get('sha') == main:
                continue
            result = self.deploy(hook, {'timeout_seconds': 1800}, main)
            results[name] = result
            print(json.dumps({'converge': name, 'sha': main, **result})[:2000], file=sys.stderr)
            if result.get('deploy_exit_code') != BUSY_EXIT:
                state[name] = {'sha': main, 'deployed': result['deployed'], 'at': iso(utcnow())}
                _write_private(self.state / 'converged.json', state)
        return results

    def prune_merged_branches(self, main, min_age_seconds=86400):
        """Once a day: delete remote branches whose tip is already in main (no commit is lost) and is older than a day.

        Squash-integrated attempt branches are not ancestors of main and stay as provenance.
        """
        marker = self.state / 'pruned.json'
        if not (self.push and self.git_ssh_key) or (marker.exists() and time.time() - marker.stat().st_mtime < 86400):
            return []
        try:
            heads = [line.split() for line in self._git('ls-remote', '--heads', 'origin', timeout=60).splitlines()]
            self._git('fetch', '--quiet', 'origin', *(f'+{ref}:refs/hq-prune/{ref[11:]}' for _, ref in heads), timeout=300)
            in_use = {line.removeprefix('branch ') for line in self._git('worktree', 'list', '--porcelain').splitlines()
                      if line.startswith('branch ')}
            stale = []
            for sha, ref in heads:
                if ref == 'refs/heads/main' or ref in in_use or sha == main:
                    continue
                aged = time.time() - int(self._git('log', '-1', '--format=%ct', sha)) >= min_age_seconds
                if aged and subprocess.run(['git', 'merge-base', '--is-ancestor', sha, main], cwd=self.repo).returncode == 0:
                    stale.append(ref[11:])
            if stale:
                self._git('push', '--quiet', 'origin', '--delete', *stale, timeout=120)
            for _, ref in heads:
                subprocess.run(['git', 'update-ref', '-d', f'refs/hq-prune/{ref[11:]}'], cwd=self.repo, capture_output=True)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            print(json.dumps({'prune_error': str(exc)[-300:]}), file=sys.stderr)
            return []
        _write_private(marker, {'deleted': stale, 'at': iso(utcnow())})
        print(json.dumps({'pruned_branches': stale}), file=sys.stderr)
        return stale

    def deploy(self, hook, assignment, sha):
        """Run the operator-installed hook for exactly this main commit.

        Contract: `HOOK <sha>`; success is exit 0 and a last stdout line of JSON with
        deployed_sha equal to <sha> and a non-empty acceptance string produced by the hook's own check.
        """
        try:
            done = subprocess.run([hook, sha], capture_output=True, text=True, timeout=assignment['timeout_seconds'],
                                  env=dispatch.child_env(), stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return {'deployed': False, 'deploy_error': 'Hook did not run.'}
        try:
            lines = done.stdout.strip().splitlines()
            proof = json.loads(lines[-1]) if lines else {}
        except ValueError:
            proof = {}
        proof = proof if isinstance(proof, dict) else {}
        ok = done.returncode == 0 and proof.get('deployed_sha') == sha and bool(proof.get('acceptance'))
        return {'deployed': ok, 'deploy_exit_code': done.returncode, 'deploy_proof': proof,
                **({} if ok else {'deploy_error': (done.stderr or 'Proof missing or mismatched.')[-300:]})}
