"""Outbound-only Coordinator worker client.

One job at a time. Reuses the local dispatcher's command construction, login preflight,
environment filtering, process-group handling and result parsing. Never reruns an
attempt whose outcome is unknown: a crash leaves an interrupted marker for the owner,
and the coordinator marks the lease unknown until it is explicitly reconciled.
"""
import base64
import datetime
import hashlib
import json
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import dispatch, opencode, registry, version, worker_health

# Provider error signatures only: a bare "429" or "quota" in ordinary output (code, docs, a report) is not a limit.
QUOTA_PATTERN = re.compile(r"usage limit|hit your limit|rate.?limit(?:ed| (?:reached|exceeded|hit))|(?:exceeded|out of|exhausted)[^\n]{0,30}quota"
                           r"|quota[^\n]{0,20}(?:exceeded|exhausted|reached)|too many requests|(?:http|status|error|code)[^\n]{0,12}\b429\b|\b429\b[^\n]{0,12}too many", re.IGNORECASE)
QUOTA_TAIL = 4000  # a limit stops the run, so the signature is at the end of the output
RESET_IN = re.compile(r'(?:try again|retry|resets?)[^\n]{0,20}?\bin (\d+)\s*(second|minute|hour|day)', re.IGNORECASE)
ARTIFACT_LIMIT = 4 * 1024 * 1024
QUOTA_MEMORY_SECONDS = 3600
QUOTA_PRESTART_SECONDS = 60  # a quota error this soon with a clean workspace means no work started


from .worker_outcome import BUSY_EXIT, CONVERGING_HOOKS, requested_delivery, validate_required_files  # noqa: F401
from .worker_util import TransportError, _write_private, clip, code_version, iso, utcnow  # noqa: F401
from .worker_delivery import DeliveryMixin


SSH_LABEL = re.compile(r'^ssh:([a-z0-9][a-z0-9.-]{0,62}):([a-z_][a-z0-9_-]{0,31})$')


def ssh_denial(label, timeout=15):
    """Worker-side pre-start probe of one `ssh:<host>:<user>` requirement: True only on a conclusive
    permission denial from OpenSSH or Coordinator's forced-command policy. Transport errors are inconclusive."""
    match = SSH_LABEL.match(label)
    if not match:
        return False
    try:
        done = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', f'ConnectTimeout={timeout}', '-l', match.group(2),
                               match.group(1), 'true'], capture_output=True, text=True, timeout=timeout + 10)
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode == 255 and 'permission denied' in done.stderr.lower():
        return True
    return False


class Api:
    def __init__(self, base_url, token, timeout=30, allow_http=False):
        if not (base_url.startswith('https://') or allow_http):
            raise ValueError('Coordinator URL must use HTTPS.')
        self.base_url, self.token, self.timeout = base_url.rstrip('/'), token, timeout

    def get(self, path):
        return self.post(path, None, method='GET')

    def post(self, path, body, method='POST'):
        request = urllib.request.Request(
            self.base_url + path, data=None if body is None else json.dumps(body).encode(), method=method,
            headers={'Authorization': f'Bearer {self.token}', 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, json.loads(response.read() or b'null')
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read() or b'null')
            except ValueError:
                return error.code, None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            raise TransportError(error.__class__.__name__) from None


class Worker(DeliveryMixin):
    def __init__(self, api, state_dir, workdir, providers, *, heartbeat_seconds=30,
                 lease_seconds=120, preflight=None, access_denied=None, run=None, repo=None, push=False, git_ssh_key=None, agent_shell=False,
                 deploy_hooks=None, web=True, github_token_file=None, openrouter_key_file=None):
        self.api, self.state, self.workdir = api, Path(state_dir), Path(workdir)
        # Development tasks: each attempt gets a fresh worktree of `repo` on origin/main.
        # The worker process (never the agent) commits and pushes a task branch.
        self.repo, self.push, self.git_ssh_key = (Path(repo) if repo else None), push, git_ssh_key
        self.providers = list(providers)
        self.heartbeat_seconds, self.lease_seconds = heartbeat_seconds, lease_seconds
        self.fence = None  # (attempt, token) + local flags of the attempt being delivered; see DeliveryMixin.authorization_lost
        self.agent_shell, self.web = agent_shell, web  # web: default-on search/fetch; a brief opts out with HQ-Web: off
        self.registry = registry.load()
        self.deploy_hooks = dict(deploy_hooks or {})  # name -> executable chosen by the operator, never the brief
        self.github_token_file = Path(github_token_file) if github_token_file else None  # read-only PAT (api:github)
        self.openrouter_key_file = Path(openrouter_key_file) if openrouter_key_file else None  # capped key (api:openrouter)
        self.preflight = preflight or self._preflight
        self._budget = (0.0, None)  # (monotonic time, refusal text) of the last OpenRouter budget check
        self.access_denied = access_denied or ssh_denial
        self.run = run or dispatch._run
        for name in ('pending', 'rejected', 'interrupted'):
            (self.state / name).mkdir(parents=True, exist_ok=True, mode=0o700)

    def _preflight(self, provider, model=None):
        """Login preflight; OpenCode additionally needs the capped OpenRouter key with budget above the shared reserve."""
        dispatch.preflight(provider)
        if provider != 'opencode':
            return
        key = self.openrouter_key()
        if not key:
            raise dispatch.Error('OpenCode needs the OpenRouter key (api:openrouter) on this worker.')
        return self._reserve(opencode.select_model() if model is None else model)

    def _reserve(self, model):
        """Paid models only: the shared capped key must keep the reserve. Free and BYOK models skip the check."""
        if opencode.is_free(model) or model in opencode.BYOK_MODELS:
            return
        key = self.openrouter_key()
        checked, refusal = self._budget
        if time.monotonic() - checked > 300:
            try:
                request = urllib.request.Request('https://openrouter.ai/api/v1/key', headers={'Authorization': f'Bearer {key}'})
                with urllib.request.urlopen(request, timeout=15) as response:
                    refusal = opencode.budget_error(json.loads(response.read())['data'], model)
            except (OSError, ValueError, KeyError, TypeError):
                refusal = 'OpenRouter budget check failed; OpenCode not launched.'
            self._budget = (time.monotonic(), refusal)
        if refusal:
            raise dispatch.Error(refusal)

    # Provider availability: login is observable; remaining quota is not.
    def provider_states(self):
        quota = self._load('quota.json') or {}
        states = []
        for provider in self.providers:
            now = iso(utcnow())
            recent = quota.get(provider)
            if recent and self._quota_active(recent):
                states.append({'provider': provider, 'state': 'rate_limited', 'evidence': 'observed',
                               'source': 'provider error during last run', 'observed_at': recent['observed_at'],
                               **({'reset_at': recent['reset_at']} if recent.get('reset_at') else {})})
                continue
            try:
                self.preflight(provider)
                states.append({'provider': provider, 'state': 'available', 'evidence': 'estimated',
                               'source': 'login preflight passed; remaining quota not observable',
                               'observed_at': now})
            except dispatch.Error:
                states.append({'provider': provider, 'state': 'auth_required', 'evidence': 'observed',
                               'source': 'login preflight failed', 'observed_at': now})
        return states

    @staticmethod
    def _quota_active(entry):
        now = utcnow()
        if entry.get('reset_at'):
            return datetime.datetime.fromisoformat(entry['reset_at']) > now
        observed = datetime.datetime.fromisoformat(entry['observed_at'])
        return (now - observed).total_seconds() < QUOTA_MEMORY_SECONDS

    def _load(self, name):
        path = self.state / name
        return json.loads(path.read_text()) if path.exists() else None

    @staticmethod
    def _secret(path):
        """Operator-installed key for agents; an empty or unreadable file means not configured."""
        try:
            return path.read_text().strip() if path else ''
        except OSError:
            return ''

    def github_token(self):
        return self._secret(self.github_token_file)

    def openrouter_key(self):
        return self._secret(self.openrouter_key_file)

    def detected_capabilities(self):
        """What this host observes (facts and grant-class evidence). Permissions come from the coordinator's grants, never from here."""
        labels = [f'os:{platform.system().lower()}']
        if self.github_token():
            labels.append('api:github')
        if self.openrouter_key():
            labels.append('api:openrouter')
        labels += [f'cli:{p}' for p in self.providers if shutil.which(p) and (p != 'opencode' or self.openrouter_key())]
        if self.repo and (self.repo / '.git').exists():
            labels.append('git-worktree')
            try:  # the standard facility is derived from the configured Hub repository, not granted by hand
                remote = self._git('config', '--get', 'remote.origin.url').rstrip('/').removesuffix('.git')
                name = re.split(r'[/:]', remote)[-1].lower()
                if re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,62}', name):
                    labels.append(f'repo:{name}')
            except (OSError, subprocess.SubprocessError):
                pass
            if self.push and self.git_ssh_key:
                labels += ['git:push', 'git:integrate-main']  # performed by this trusted worker process
        if self.web:
            labels += ['web:search', 'web:fetch']
        labels += [f'deploy:{name}' for name in self.deploy_hooks]
        # Registry executors: script runtime is always present; AI executors mirror the configured providers.
        labels += ['executor:python', *(f'executor:{p}' for p in self.providers)]
        labels.append(f'runtime:python:{sys.version_info.major}.{sys.version_info.minor}')
        # Versioned PHP executables are observed facilities, not operator-granted permissions.
        labels += [f'runtime:php:{v}' for v in ('8.2', '8.3', '8.4', '8.5') if shutil.which(f'php{v}')]
        labels += [f'job:{name}' for name in registry.offered_jobs(self.registry, labels)]
        return sorted(set(labels))

    def denied_capabilities(self):
        """Grants this host conclusively cannot use; the coordinator withdraws them. None until a probe is configured."""
        return []

    def health_labels(self):
        """Running revision and last-seen main for convergence evidence; best effort, never blocks registration."""
        try:
            code = code_version()
            root = Path(__file__).resolve().parent.parent
            if not code['commit'] and (root / '.deployed-sha').is_file():
                pinned = (root / '.deployed-sha').read_text().strip()
                if re.fullmatch(r'[0-9a-f]{40}', pinned):
                    code['commit'] = pinned
            git = self._git if self.repo and (self.repo / '.git').exists() else None
            return worker_health.health_labels(self.state, code, git, running=(self.state / 'current.json').exists())
        except Exception:
            return []

    def health(self):
        """Health measurements as a versioned object (docs/CONFIGURATION.md); best effort, never blocks registration."""
        values = worker_health.parse_labels(self.health_labels())
        return {'v': 1, **values} if values else None

    def register(self):
        """Facts, denied probes and health as separate fields; health can never reject the registration."""
        payload = {'facts': self.detected_capabilities(), 'denied': self.denied_capabilities(),
                   'providers': self.provider_states()}
        health = self.health()
        if health:
            payload['health'] = health
        status, body = self.api.post('/v1/worker/register', payload)
        if status != 200:
            raise dispatch.Error(f'Registration failed: {status} {body}')
        if isinstance(body, dict) and (body.get('ungranted') or body.get('health_rejected')):
            print(json.dumps({'register_notice': {k: body.get(k) for k in ('ungranted', 'health_rejected')}}), file=sys.stderr)
        return body

    def recover(self):
        """A live-lease marker at startup means this process died mid-run. Never rerun it."""
        marker = self.state / 'current.json'
        if marker.exists():
            self.salvage(marker)
            os.replace(marker, self.state / 'interrupted' / f'{uuid.uuid4().hex}.json')
            return True
        return False

    def salvage(self, marker):
        """Best effort after an abrupt kill: keep the dead run's workspace edits on its attempt branch and give the coordinator a
        delivery.json so the reconciliation successor starts from them. Task branch only (never main), never raises."""
        try:
            entry = json.loads(marker.read_text())
            path, branch, base = Path(entry['workspace']), entry['branch'], entry['base_commit']
            delivery = {'branch': branch, 'base_commit': base, 'salvaged_after_interruption': True, 'pushed': False}
            self._git('add', '-A', cwd=path)
            if self._git('diff', '--cached', '--name-only', cwd=path).strip():
                self._git('-c', 'user.name=HQ worker', '-c', 'user.email=hq-worker@localhost', 'commit', '--quiet',
                          '-m', f"HQ attempt {entry['attempt_id']} interrupted: partial agent changes (unreviewed)", cwd=path)
            delivery['head_commit'] = self._git('rev-parse', 'HEAD', cwd=path)
            if delivery['head_commit'] != base and self.push:
                self._git('push', '--quiet', 'origin', f'HEAD:refs/heads/{branch}', cwd=path)
                tip = self._git('ls-remote', 'origin', f'refs/heads/{branch}', cwd=path).split()
                delivery['pushed'] = delivery['remote_verified'] = bool(tip) and tip[0] == delivery['head_commit']
            delivery['changed_files'] = [f for f in self._git('diff', '--name-only', base, delivery['head_commit'], cwd=path).splitlines() if f]
            artifact = self._artifact('delivery.json', json.dumps(delivery, indent=2), 'application/json')
            self.api.post(f"/v1/worker/attempts/{entry['attempt_id']}/artifacts", {'fencing_token': entry['fencing_token'], **artifact})
        except (OSError, ValueError, KeyError, TransportError, subprocess.SubprocessError):
            pass

    def flush(self):
        """Deliver spooled completions; identical replays are safe (submission_key)."""
        delivered = 0
        for path in sorted((self.state / 'pending').glob('*.json')):
            entry = json.loads(path.read_text())
            status, body = 200, None
            for artifact in entry.get('artifacts', []):
                status, body = self.api.post(f"/v1/worker/attempts/{entry['attempt_id']}/artifacts",
                                             {'fencing_token': entry['body']['fencing_token'], **artifact})
                if status not in (200, 201):
                    break
            if status in (200, 201):
                status, body = self.api.post(f"/v1/worker/attempts/{entry['attempt_id']}/complete", entry['body'])
            if status in (200, 201):
                path.unlink()
                delivered += 1
            elif status == 409 or 400 <= status < 500:
                # Keep the evidence; an operator must look at a rejected result.
                entry['rejection'] = {'status': status, 'body': body}
                _write_private(self.state / 'rejected' / path.name, entry)
                path.unlink()
            else:
                break
        return delivered

    def run_once(self):
        self.recover()
        try:
            self.flush()
        except TransportError:
            return 'coordinator_unreachable'
        if any((self.state / 'pending').glob('*.json')):
            return 'delivery_pending'
        # Registration failure must never block convergence: a rejected payload would otherwise stop every rollout.
        registered = True
        try:
            self.register()
        except (dispatch.Error, TransportError) as exc:
            registered = False
            print(json.dumps({'register_failed': str(exc)[-500:]}), file=sys.stderr)
        # Preserve a persisted claim after transport loss. Converge between jobs, even when the queue is full,
        # and reload the process after replacing its own checkout.
        if not (self.state / 'claim.json').exists():
            if self.converge().get('hub-worker', {}).get('deployed'):
                return 'worker_updated'
        if not registered:
            return 'register_failed'
        status, claim = self._claim()
        if status != 200 or not claim or not claim.get('assignment'):
            return 'idle' if status == 200 else f'claim_failed:{status}'
        _write_private(self.state / 'current.json',
                       {'attempt_id': claim['attempt_id'], 'fencing_token': claim['fencing_token']})
        (self.state / 'claim.json').unlink()
        entry = self.execute(claim)
        _write_private(self.state / 'pending' / f"attempt-{claim['attempt_id']}.json", entry)
        (self.state / 'current.json').unlink()
        try:
            self.flush()
        except TransportError:
            return 'delivery_pending'
        return entry['body']['outcome']

    def _claim(self):
        """One claim; the persisted request id makes a lost response replay the same lease."""
        claim_file = self.state / 'claim.json'
        request = self._load('claim.json') or {'request_id': uuid.uuid4().hex}
        _write_private(claim_file, request)
        status, claim = self.api.post('/v1/worker/claim', request)
        if status != 200 or not claim or not claim.get('assignment'):
            claim_file.unlink()
        return status, claim

    def _not_started(self, attempt, body, error, provider, state, source, **more):
        """Report an attempt that never launched; the Ready authorization is not spent."""
        body.update(outcome='not_started', error=error,
                    provider_state={'provider': provider, 'state': state, 'evidence': 'observed', 'source': source, **more})
        return {'attempt_id': attempt, 'body': body}

    def _heartbeat(self, process, attempt, token, stop, flags):
        """Heartbeat thread: self-fences after a full lease without success, kills the agent on cancel/stale token."""
        def beat():
            last_ok = time.monotonic()
            while not stop.wait(self.heartbeat_seconds):
                try:
                    status, reply = self.api.post(f'/v1/worker/attempts/{attempt}/heartbeat', {'fencing_token': token})
                except TransportError:
                    status, reply = None, None
                if status == 200:
                    last_ok = time.monotonic()
                elif time.monotonic() - last_ok >= self.lease_seconds:
                    # A full lease without a successful heartbeat: the coordinator has expired us. Self-fence.
                    flags['fenced'] = True
                    dispatch._kill_group(process)
                    return
                stale = status == 409 and reply and reply.get('error') == 'stale_fencing_token'
                if (reply or {}).get('cancel_requested') or stale:
                    flags['cancelled'] = True
                    dispatch._kill_group(process)
                    return
        threading.Thread(target=beat, daemon=True).start()

    @staticmethod
    def _artifact_json(artifacts, name):
        return json.loads(base64.b64decode(next(a['content_base64'] for a in artifacts if a['name'] == name)))

    def _untouched(self, workdir, git):
        """True only when the attempt workspace has no edits and no commit since it was prepared."""
        try:
            return (not self._git('status', '--porcelain', cwd=workdir, hub_key=False)
                    and self._git('rev-parse', 'HEAD', cwd=workdir, hub_key=False) == git['base_commit'])
        except (OSError, subprocess.SubprocessError):
            return False

    def _quota_hit(self, provider, body, output=''):
        observed = iso(utcnow())
        quota = self._load('quota.json') or {}
        quota[provider] = {'observed_at': observed}
        if (reset := self._reset_at(output)):
            quota[provider]['reset_at'] = reset
        _write_private(self.state / 'quota.json', quota)
        body.update(outcome='quota_exhausted',
                    provider_state={'provider': provider, 'state': 'rate_limited', 'evidence': 'observed',
                                    'source': 'provider error during run', 'observed_at': observed,
                                    **({'reset_at': quota[provider]['reset_at']} if 'reset_at' in quota[provider] else {})})

    @staticmethod
    def _reset_at(output):
        """Provider-stated reset ("try again in 3 hours") as an ISO time, else None (the default cooldown applies)."""
        found = RESET_IN.findall((output or '')[-QUOTA_TAIL:])
        if not found:
            return None
        count, unit = found[-1]
        seconds = int(count) * {'second': 1, 'minute': 60, 'hour': 3600, 'day': 86400}[unit.lower()]
        return iso(utcnow() + datetime.timedelta(seconds=min(seconds, 7 * 86400)))

    def execute(self, claim):
        """Heartbeat covers the agent AND the delivery phase (push, integrate, deploy); it stops only here."""
        self._beat_stop = threading.Event()
        try:
            return self._execute(claim)
        finally:
            self._beat_stop.set()

    def _execute(self, claim):
        began = time.monotonic()
        assignment, provider = claim['assignment'], claim['provider']
        attempt, token = claim['attempt_id'], claim['fencing_token']
        write = assignment['access'] == 'workspace-write'
        body = {'fencing_token': token, 'submission_key': f'attempt-{attempt}', 'artifacts': []}
        job = registry.job_from_brief(assignment['brief'])
        if job:
            return self.execute_job(job, assignment, attempt, body)
        known = (self._load('quota.json') or {}).get(provider)
        if known and self._quota_active(known):
            return self._not_started(attempt, body, 'Provider quota limit still active; not launched.', provider,
                                     'rate_limited', 'provider error during last run', observed_at=known['observed_at'],
                                     **({'reset_at': known['reset_at']} if known.get('reset_at') else {}))
        try:
            self.preflight(provider)
            if provider == 'opencode':
                self._reserve(opencode.select_model(assignment['brief']))  # paid models only; free/BYOK skip it
        except dispatch.Error as error:
            return self._not_started(attempt, body, clip(str(error), 1000), provider, 'auth_required',
                                     'login preflight failed', observed_at=iso(utcnow()))
        for label in assignment.get('requirements', []):
            # Trusted, conclusive and before anything ran: Coordinator may reroute once to another eligible worker.
            if label.startswith('ssh:') and self.access_denied(label):
                body.update(outcome='not_started', access_denied=label,
                            error=f'Pre-start access check denied {label} on this worker.')
                return {'attempt_id': attempt, 'body': body}
        try:
            workdir, git = self.prepare_workspace(assignment, attempt)
        except (OSError, subprocess.SubprocessError) as error:
            body.update(outcome='not_started', error=f'Workspace preparation failed: {error.__class__.__name__}.')
            return {'attempt_id': attempt, 'body': body}
        if git:
            # Record where unreviewed work lives so an interruption can be reconciled.
            _write_private(self.state / 'current.json', {'attempt_id': attempt, 'fencing_token': token,
                                                         'workspace': str(workdir), **git})
        prompt = '\n\n'.join([f"You are executing Hub task {assignment['task_id']} "
                              f"(assignment {assignment['id']}) in the current working directory.",
                              assignment['brief'], *dispatch.rules(write)])
        stop = self._beat_stop
        flags = {'cancelled': False, 'fenced': False}
        self.fence, self.fence_flags = (attempt, token), flags
        started = time.monotonic()
        timeout, hidden = assignment['timeout_seconds'], []
        if provider == 'opencode':
            # The model provider sees a worktree without private files and a minimal environment (no worker/GitHub token).
            model = opencode.select_model(assignment['brief'])
            web = self.web and dispatch.brief_web(assignment['brief'])
            child_env = opencode.env(dispatch.child_env(), self.openrouter_key(), model, web, self.agent_shell)
            timeout = min(timeout, opencode.MAX_SECONDS)
            if git:
                hidden = opencode.hide_private(lambda *a, **k: self._git(*a, hub_key=False, **k), workdir)
        else:
            child_env = {**{k: v for k, v in dispatch.child_env().items() if k != 'GIT_SSH_COMMAND'},
                         'HQ_WORKER_URL': self.api.base_url, 'HQ_WORKER_TOKEN': self.api.token,
                         **({'GH_TOKEN': gh} if (gh := self.github_token()) else {}),
                         **({'OPENROUTER_API_KEY': ork} if (ork := self.openrouter_key()) else {})}
        try:
            with tempfile.TemporaryDirectory() as scratch:
                last = Path(scratch) / 'last-message.txt'
                exit_code, output, stdout, timed_out = self.run(
                    dispatch.command(provider, prompt, workdir, last, shell=self.agent_shell,
                                     web=self.web and dispatch.brief_web(assignment['brief']),
                                     extra_dirs=[self.workdir] if self.agent_shell and provider != 'opencode' else (),
                                     model=model if provider == 'opencode' else None),
                    workdir, child_env, timeout,
                    on_start=lambda process: self._heartbeat(process, attempt, token, stop, flags))
                message = last.read_text() if last.exists() else None
        finally:
            if hidden:
                opencode.restore_private(lambda *a, **k: self._git(*a, hub_key=False, **k), workdir, hidden)
        agent_end = time.monotonic()
        status, summary, error = dispatch.parse_result(
            provider, exit_code, timed_out, stdout, output, message, summary_limit=None)
        if flags['fenced']:
            status, error = 'failed', 'Lease expired without a successful heartbeat; worker self-fenced, nothing delivered.'
        validation = validate_required_files(workdir, assignment['brief'])
        if status == 'completed' and any(not item['valid'] for item in validation):
            status, error = 'failed', 'Required artifact validation failed; see validation.json.'
        full = message or (summary if provider in ('claude', 'opencode') else None) or output
        artifacts = [self._artifact(name, text, media) for name, text, media in
                     (('report.md', full, 'text/markdown'), ('output.log', output, 'text/plain')) if text]
        artifacts.append(self._artifact('validation.json', json.dumps(validation, indent=2), 'application/json'))
        if git:
            # Read-only runs deliver their own report to Git. Write runs keep the report and result,
            # with metrics, on Coordinator as artifacts so main gets one commit holding only the change itself.
            result = {
                'task_id': assignment['task_id'], 'assignment_id': assignment['id'],
                'attempt_id': attempt, 'outcome': status, 'exit_code': exit_code,
                'error': error, 'required_files': validation, 'branch': git['branch'],
                'brief_sha256': assignment['brief_sha256'], 'worker_code': code_version(),
                'metrics': self._metrics(provider, stdout, output, prompt, assignment,
                                         began, started, agent_end, time.monotonic()),
            }
            if not write:
                report_dir = workdir / 'reports' / 'hq-attempts' / f"HUB-T{assignment['task_id']}-A{attempt}"
                report_dir.mkdir(parents=True, exist_ok=True)
                (report_dir / 'report.md').write_text(full)
                (report_dir / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
                git['report_path'] = str(report_dir.relative_to(workdir) / 'report.md')
                git['result_path'] = str(report_dir.relative_to(workdir) / 'result.json')
            artifacts += self.finish_workspace(workdir, git, assignment, attempt, write and not flags['cancelled'])
        if git and self.push and status == 'completed':
            status, error, extra = self.deliver(workdir, assignment, attempt, artifacts,
                                                write=write, report=full)
            artifacts += extra
        if git and status == 'completed' and self.push:
            delivery = self._artifact_json(artifacts, 'delivery.json')
            if delivery.get('committed') and not delivery.get('remote_verified'):
                status, error = 'failed', 'Git delivery was not independently verified; see delivery.json.'
        if git:
            # Written last so the metrics include commit/push/integrate/deploy time (report.md is already one artifact).
            result.update(outcome=status, error=error, metrics=self._metrics(
                provider, stdout, output, prompt, assignment, began, started, agent_end, time.monotonic()))
            artifacts.append(self._artifact('result.json', json.dumps(result, indent=2) + '\n', 'application/json'))
        body['artifacts'] = [a['name'] for a in artifacts]
        # The coordinator limits are in bytes (summary 4000, error 1000); provider output is often non-ASCII.
        body.update(exit_code=exit_code, summary=clip(summary or error or 'No output.', 4000))
        if error:
            body['error'] = clip(error, 1000, tail=True)
        if flags['cancelled']:
            body.update(outcome='cancelled')
        elif status == 'failed' and not timed_out and exit_code != 0 and QUOTA_PATTERN.search((output or '')[-QUOTA_TAIL:]):
            self._quota_hit(provider, body, output)
            if git and agent_end - started < QUOTA_PRESTART_SECONDS and self._untouched(workdir, git):
                # Quota at startup with an untouched workspace: nothing ran, so the authorisation is not spent and
                # the coordinator defers or switches provider instead of reconciling unknown effects.
                body.update(outcome='not_started', artifacts=[],
                            error=clip(f'Provider quota hit before any work: {error or "usage limit"}', 1000))
                return {'attempt_id': attempt, 'body': body}
        else:
            body['outcome'] = status
        return {'attempt_id': attempt, 'body': body, 'artifacts': artifacts}

    def execute_job(self, job, assignment, attempt, body):
        """Run a registry script job from this worker's own checkout; the brief only names it. No AI, no workspace."""
        if job not in self.registry['jobs'] or f'job:{job}' not in self.detected_capabilities():
            body.update(outcome='not_started', error=f'Job {job[:60]} is not offered by this worker.')
            return {'attempt_id': attempt, 'body': body}
        spec = self.registry['jobs'][job]
        timeout = min(int(spec.get('timeout_seconds', 300)), int(assignment['timeout_seconds']))
        started = time.monotonic()
        try:
            exit_code, output, stdout, timed_out = self.run(
                [sys.executable, '-I', str(registry.script_path(self.registry, job))], registry.ROOT,
                dispatch.child_env(), timeout)
        except (OSError, registry.RegistryError) as error:
            exit_code, output, stdout, timed_out = 1, str(error), '', False
        lines = (stdout or '').strip().splitlines()
        try:
            raw = json.loads(lines[-1]) if lines else None
        except ValueError:
            raw = None
        result = registry.normalize_result(raw if exit_code == 0 and not timed_out else None,
                                           default_cost=self.registry['executors'][spec['executor']].get('cost', 'script'))
        if exit_code != 0 or timed_out:
            result['summary'] = clip(f'Job {job} {"timed out" if timed_out else f"exited {exit_code}"}: {output}', 2000, tail=True)
        document = {'task_id': assignment['task_id'], 'assignment_id': assignment['id'], 'attempt_id': attempt,
                    'job': job, 'exit_code': exit_code, 'seconds': round(time.monotonic() - started, 1),
                    'worker_code': code_version(), **result}
        artifacts = [self._artifact('result.json', json.dumps(document, indent=2) + '\n', 'application/json')]
        if output:
            artifacts.append(self._artifact('output.log', output, 'text/plain'))
        completed = result['status'] == 'complete'
        body.update(outcome='completed' if completed else 'failed', exit_code=exit_code,
                    summary=clip(result['summary'] or f'Job {job}: {result["status"]}.', 4000),
                    artifacts=[a['name'] for a in artifacts])
        if not completed:
            body['error'] = clip(f'Job {job} returned {result["status"]}: {result["summary"]}', 1000, tail=True)
        return {'attempt_id': attempt, 'body': body, 'artifacts': artifacts}

    # --- git workspace for development tasks ---------------------------------------
    def _git(self, *args, cwd=None, timeout=120, hub_key=True):
        env = dict(os.environ)
        if not hub_key:
            # Project repositories select their own SSH identities; never inherit the Hub key.
            env.pop('GIT_SSH_COMMAND', None)
        elif self.git_ssh_key:
            env.setdefault('GIT_SSH_COMMAND', f'ssh -i {self.git_ssh_key} -o IdentitiesOnly=yes -o BatchMode=yes')
        done = subprocess.run(['git', *args], cwd=cwd or self.repo, env=env, capture_output=True,
                              text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if done.returncode != 0:
            raise subprocess.CalledProcessError(done.returncode, args[0], done.stdout, done.stderr)
        return done.stdout.strip()

    @staticmethod
    def _metrics(provider, stdout, output, prompt, assignment, began, started, agent_end, now):
        """Measured phases: pre-agent admin, agent execution, post-agent admin (commit, integrate, deploy)."""
        brief = len(assignment['brief'].encode())
        return dispatch.metrics(provider, stdout, output, prompt, began, agent_seconds=round(agent_end - started, 1),
                                admin_pre_seconds=round(started - began, 1), admin_post_seconds=round(now - agent_end, 1),
                                brief_bytes=brief)

    def prepare_workspace(self, assignment, attempt):
        if not self.repo:
            return self.workdir, None
        branch = f"hq/a{assignment['id']}-t{assignment['task_id']}-attempt-{attempt}"
        path = self.workdir / f'attempt-{attempt}'
        self._git('fetch', '--quiet', 'origin', 'main')
        self._git('worktree', 'add', '--quiet', '-b', branch, str(path), 'origin/main')
        base = self._git('rev-parse', 'HEAD', cwd=path)
        self._restore_predecessor(assignment['brief'], path)
        return path, {'branch': branch, 'base_commit': base}

    def _restore_predecessor(self, brief, path):
        """Bring a verified predecessor branch into the fresh worktree (works on any worker that can reach origin).

        The `HQ-Resume` marker is only a pointer: the branch must be an attempt branch and its fetched tip must equal the
        stated commit. The work is merged onto the current main; a conflict is aborted and the attempt starts from main
        (the handover text still names the branch). Never raises.
        """
        found = re.findall(r'HQ-Resume: (\{[^\n]*\})', brief)
        try:
            resume = json.loads(found[-1]) if found else None
            branch, commit = resume['branch'], resume['commit']
            if not (re.fullmatch(r'hq/a\d+-t\d+-attempt-\d+', branch) and re.fullmatch(r'[0-9a-f]{40}', commit)):
                return False
            self._git('fetch', '--quiet', 'origin', f'refs/heads/{branch}', cwd=path)
            if self._git('rev-parse', 'FETCH_HEAD', cwd=path) != commit:
                return False
            try:
                self._git('-c', 'user.name=HQ worker', '-c', 'user.email=hq-worker@localhost', 'merge', '--quiet', '--no-edit',
                          '-m', f'Restore verified predecessor work {commit[:12]}', commit, cwd=path)
            except subprocess.CalledProcessError:
                self._git('merge', '--abort', cwd=path)
                return False
            return True
        except (KeyError, ValueError, TypeError, subprocess.SubprocessError, OSError):
            return False

    @staticmethod
    def _artifact(name, text, media):
        """Complete result bytes, spooled with the completion and delivered before it."""
        data = text.encode()
        if len(data) > ARTIFACT_LIMIT:
            data = data[:ARTIFACT_LIMIT - 64] + b'\n[TRUNCATED: artifact exceeded 4 MiB limit]\n'
        return {'name': name, 'media_type': media, 'sha256': hashlib.sha256(data).hexdigest(),
                'content_base64': base64.b64encode(data).decode()}


def check(worker):
    """Local readiness report; no network calls and no claim."""
    def version(binary):
        try:
            done = subprocess.run([binary, '--version'], capture_output=True, text=True, timeout=30,
                                  env=dispatch.child_env())
            return (done.stdout or done.stderr).strip()[:200] or None
        except (OSError, subprocess.SubprocessError):
            return None
    return {'python': sys.version.split()[0], 'capabilities': worker.detected_capabilities(),
            'providers': worker.provider_states(),
            'cli_versions': {p: version(p) for p in worker.providers},
            'repo': str(worker.repo) if worker.repo else None,
            'repo_ok': bool(worker.repo and (worker.repo / '.git').exists()), 'agent_shell': worker.agent_shell}


def main(argv=None):
    """One poll cycle, e.g. from a systemd timer: python -m aihub.worker_client --url ... ."""
    import argparse
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument('--url', required=True, help='Coordinator base URL (HTTPS).')
    parser.add_argument('--token-file', required=True, help='0600 file holding this worker token.')
    parser.add_argument('--state', required=True, help='Durable spool directory.')
    parser.add_argument('--workdir', required=True, help='Directory for attempt workspaces.')
    parser.add_argument('--provider', action='append', choices=dispatch.PROVIDERS, required=True)
    parser.add_argument('--repo', help='Local clone used to create one worktree per attempt.')
    parser.add_argument('--push', action='store_true', help='Push task branches from the worker process (main only for briefs with HQ-Integrate).')
    parser.add_argument('--git-ssh-key', help='Repository-scoped deploy key used only by the worker process.')
    parser.add_argument('--agent-shell', action='store_true',
                        help='Let Claude run shell commands (tests) in write tasks; git commit/push stay denied.')
    parser.add_argument('--pre-integration-check', action='store_true',
                        help='Before merging to main, run Ruff (if installed) and the changed tests/test_*.py modules on the merge tree.')
    parser.add_argument('--no-web', action='store_true', help='Do not offer web search/fetch (default: allowed unless a brief says HQ-Web: off).')
    parser.add_argument('--deploy-hook', action='append', default=[], metavar='NAME=PATH',
                        help='Operator-installed deploy hook usable by briefs with `HQ-Deploy: NAME`.')
    parser.add_argument('--github-token-file', help='0600 file with a read-only GitHub token; offers api:github and GH_TOKEN to agents.')
    parser.add_argument('--openrouter-key-file',
                        help='0600 file with a credit-capped OpenRouter key; offers api:openrouter and OPENROUTER_API_KEY to agents.')
    parser.add_argument('--allow-loopback-http', action='store_true',
                        help='Accept a plain http:// URL for 127.0.0.1/localhost only (local evaluation); any other host must use HTTPS.')
    parser.add_argument('--check', action='store_true', help='Print local readiness JSON and exit; no network.')
    args = parser.parse_args(argv)
    token = '' if args.check else Path(args.token_file).read_text().strip()
    loopback = args.allow_loopback_http and urllib.parse.urlparse(args.url).hostname in ('127.0.0.1', 'localhost', '::1')
    worker = Worker(Api(args.url, token or 'unused', allow_http=loopback), args.state, args.workdir, args.provider,
                    repo=args.repo, push=args.push, git_ssh_key=args.git_ssh_key, agent_shell=args.agent_shell, web=not args.no_web,
                    deploy_hooks=dict(item.partition('=')[::2] for item in args.deploy_hook),
                    github_token_file=args.github_token_file, openrouter_key_file=args.openrouter_key_file)
    worker.pre_integration_check = args.pre_integration_check
    print(json.dumps(check(worker), indent=2) if args.check else worker.run_once())


if __name__ == '__main__':
    main()
