"""worker protocol tests.

Runs the real Coordinator PHP front controller under `php -S` against a disposable local
PostgreSQL cluster created in a temporary directory, with migrations 001-005 plus
database/migrations/006. No agent CLI, production host or paid API is touched.
Skips when php (with pdo_pgsql) or PostgreSQL server binaries are unavailable.
"""
import base64
import datetime
import glob
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import uuid

from aihub import asana_adapter, dispatch, worker_client
from aihub.asana import advisor

ROOT = Path(__file__).resolve().parents[1]


def _pg_bin():
    found = shutil.which('initdb')
    if found:
        return Path(found).parent
    candidates = sorted(glob.glob('/usr/lib/postgresql/*/bin/initdb'))
    return Path(candidates[-1]).parent if candidates else None


def _available():
    if not shutil.which('php') or not _pg_bin():
        return False
    modules = subprocess.run(['php', '-m'], capture_output=True, text=True).stdout
    return 'pdo_pgsql' in modules


def _port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class FakeAsana:
    """In-memory stand-in for the Asana REST calls the adapter makes."""
    SECTIONS = ['Backlog', 'Planning', 'Ready', 'Running', 'Review', 'Done', 'Settled', 'Failed']

    def __init__(self):
        self.sections_by_name = {name: f'9{i}' for i, name in enumerate(self.SECTIONS)}
        self.tasks, self.story_log, self.files, self.writes = {}, {}, {}, []
        self.clock = 0

    def add(self, gid, name, notes, section='Planning', **fields):
        self.tasks[gid] = {'gid': gid, 'name': name, 'notes': notes, 'section': section, 'completed': False,
                           'workspace': {'gid': '777'}, 'permalink_url': f'https://asana.test/{gid}', **fields}
        self.story_log[gid], self.files[gid] = [], []

    def stamp(self, offset=0):
        self.clock += 1
        return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(time.time() + offset)) + f'.{self.clock:03d}Z'

    def owner_move(self, gid, section, offset=0):
        old, self.tasks[gid]['section'] = self.tasks[gid]['section'], section
        story = {'gid': uuid.uuid4().hex[:12], 'resource_subtype': 'section_changed', 'created_at': self.stamp(offset),
                 'text': f'moved from {old} to {section}', 'new_section': {'gid': self.sections_by_name[section]}}
        self.story_log[gid].append(story)
        return story['gid']

    # adapter-facing API
    def sections(self, project):
        return [{'gid': g, 'name': n} for n, g in self.sections_by_name.items()]

    def section_tasks(self, section):
        name = next(n for n, g in self.sections_by_name.items() if g == section)
        return [{'gid': t['gid']} for t in self.tasks.values() if t['section'] == name]

    def stories(self, task):
        return [dict(s) for s in self.story_log[task]]

    def task(self, task, fresh=False):
        return {k: v for k, v in self.tasks[task].items() if k != 'section'}

    def attachments(self, task):
        return [{'name': n} for n, _ in self.files[task]]

    def comment(self, task, text):
        self.writes.append(('comment', task))
        self.story_log[task].append({'gid': uuid.uuid4().hex[:12], 'resource_subtype': 'comment_added',
                                     'created_at': self.stamp(), 'text': text})

    def move(self, task, section):
        name = next(n for n, g in self.sections_by_name.items() if g == section)
        self.writes.append(('move', task, name))
        self.owner_move(task, name)  # Asana records the adapter's move as a story too

    def complete(self, task):
        self.writes.append(('complete', task))
        self.tasks[task]['completed'] = True

    def attach(self, task, name, content, media_type):
        self.writes.append(('attach', task, name))
        self.files[task].append((name, content))

    def comments(self, task, marker=''):
        return [s['text'] for s in self.story_log[task] if s['resource_subtype'] == 'comment_added' and marker in s['text']]


@unittest.skipUnless(sys.platform.startswith('linux') and _available(),
                     'Run the PostgreSQL worker protocol tests on Linux (Worker or Docker).')
class WorkerProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='hub-worker-')
        cls.addClassCleanup(cls.cleanup_fixture)
        # The production rollout uses GNU --reference; macOS supplies BSD utilities.
        # Adapt only the disposable fixture's PATH, never the live rollout scripts.
        cls.fixture_env = dict(os.environ)
        pg, cls.sock, cls.pgport = _pg_bin(), cls.tmp, _port()
        cls.pg = pg
        data = os.path.join(cls.tmp, 'pg')
        subprocess.run([pg / 'initdb', '-D', data, '-U', 'hub', '-A', 'trust', '--no-locale', '-E', 'UTF8'],
                       check=True, capture_output=True)
        subprocess.run([pg / 'pg_ctl', '-D', data, '-w', '-l', os.path.join(cls.tmp, 'pg.log'), '-o',
                        f"-k {cls.sock} -p {cls.pgport} -c listen_addresses=''", 'start'], check=True, capture_output=True)
        cls.psql_base = ['psql', '-h', cls.sock, '-p', str(cls.pgport), '-U', 'hub', '-v', 'ON_ERROR_STOP=1', '-qtA']
        cls.tokens = {name: secrets.token_urlsafe(32) for name in ('hq', 'worker-2')}
        cls.rehearse_coordinator_deployment()
        cls.task_id = int(cls.sql("""INSERT INTO hub.project_groups (key,name,category) VALUES ('wt','Worker tests','personal');
            INSERT INTO hub.projects (group_id,key,name) SELECT id,'p','Tests' FROM hub.project_groups WHERE key='wt';
            INSERT INTO hub.tasks (capture_key,project_id,title) SELECT 'asana:test:1', id, 'Fixture task'
              FROM hub.projects WHERE key='p' RETURNING id""").split()[-1])

    @classmethod
    def rehearse_coordinator_deployment(cls):
        """Run the real deploy/init.php against an empty database, twice, then serve the API with `php -S`."""
        subprocess.run(cls.psql_base + ['-d', 'postgres', '-c', 'CREATE DATABASE hub_test'], check=True, capture_output=True)
        secrets_dir = Path(cls.tmp) / 'secrets'
        grants = Path(cls.tmp) / 'worker-grants.json'
        grants.write_text(json.dumps({'workers': {
            'worker-1': {'grants': ['api:github', 'repo:ai-ops-hub', 'ssh:host-b:alex', 'ssh:dev:root', 'ssh:coordinator:root']},
            'worker-2': {'grants': ['ssh:coordinator:root', 'local-model']}}}))
        init_env = dict(cls.fixture_env, HUB_WORKER_GRANTS=str(grants), HUB_DB_HOST=cls.sock, HUB_DB_PORT=str(cls.pgport), HUB_DB_NAME='hub_test',
                        HUB_DB_ADMIN_USER='hub', HUB_DB_ADMIN_PASSWORD='', HUB_SECRETS_DIR=str(secrets_dir),
                        HUB_WORKERS='worker-1,worker-2')
        init = ['php', str(ROOT / 'deploy/init.php')]
        cls.first_output = subprocess.run(init, env=init_env, check=True, capture_output=True, text=True).stdout
        cls.config_path = secrets_dir / 'config.json'
        cls.tokens = {'hq': (secrets_dir / 'hq-token').read_text().strip(),
                      'worker-1': (secrets_dir / 'worker-token-worker-1').read_text().strip(),
                      'worker-2': (secrets_dir / 'worker-token-worker-2').read_text().strip()}
        cls.port = _port()
        env = dict(os.environ, HUB_CONFIG=str(cls.config_path), PHP_CLI_SERVER_WORKERS='4')
        cls.php = subprocess.Popen(['php', '-S', f'127.0.0.1:{cls.port}', str(ROOT / 'tests/fixtures/https_router.php')],
                                   cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f'http://127.0.0.1:{cls.port}'
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + '/health', timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        cls.rerun_output = subprocess.run(init, env=init_env, check=True, capture_output=True, text=True).stdout

    @classmethod
    def sql_as(cls, role, query):
        base = [arg if arg != 'hub' else role for arg in cls.psql_base]
        return subprocess.run(base + ['-d', 'hub_test', '-c', query], check=True,
                              capture_output=True, text=True).stdout.strip()

    @classmethod
    def sql_db(cls, database, query):
        return subprocess.run(cls.psql_base + ['-d', database, '-c', query], check=True,
                              capture_output=True, text=True).stdout.strip()

    @classmethod
    def cleanup_fixture(cls):
        if hasattr(cls, 'php'):
            cls.php.terminate()
            cls.php.wait(timeout=10)
        if hasattr(cls, 'pg'):
            subprocess.run([cls.pg / 'pg_ctl', '-D', os.path.join(cls.tmp, 'pg'), '-m', 'immediate', 'stop'],
                           capture_output=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def sql(cls, query):
        return cls.sql_db('hub_test', query)

    def call(self, who, method, path, body=None):
        headers = {'Authorization': f'Bearer {self.tokens[who]}'} if who else {}
        data = None
        if body is not None:
            data, headers['Content-Type'] = json.dumps(body).encode(), 'application/json'
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as r:
                return r.status, json.loads(r.read() or b'null')
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'null')

    @staticmethod
    def now(offset=0):
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + offset))

    def providers(self, who, **states):
        items = [{'provider': p, 'state': s, 'evidence': 'observed', 'source': 'test', 'observed_at': self.now()}
                 for p, s in states.items()]
        status, _ = self.call(who, 'POST', '/v1/worker/providers', {'providers': items})
        self.assertEqual(status, 200)

    def setUp(self):
        for who, caps in (('worker-1', ['os:linux', 'repo:ai-ops-hub']), ('worker-2', ['os:macos', 'local-model'])):
            status, _ = self.call(who, 'POST', '/v1/worker/register', {'facts': caps})
            self.assertEqual(status, 200)
            self.providers(who, codex='available', claude='available')

    def tearDown(self):
        # Disposable DB: close leftovers so the next test starts with an empty queue.
        self.sql("""UPDATE hub.task_attempts SET status='failed', finished_at=clock_timestamp(), error_summary='test cleanup'
                    WHERE status='running';
                    UPDATE hub.assignments SET state='cancelled', fencing_token=NULL, lease_expires_at=NULL
                    WHERE state IN ('queued','deferred','leased','unknown')""")

    def assign(self, **extra):
        body = {'request_key': f'test:{uuid.uuid4()}', 'task_id': self.task_id, 'brief': 'Summarise the repository.',
                'providers': ['codex'], **extra}
        status, reply = self.call('hq', 'POST', '/v1/assignments', body)
        self.assertEqual(status, 201, reply)
        return reply['assignment_id'], body

    def claim(self, who, request_id=None):
        status, reply = self.call(who, 'POST', '/v1/worker/claim', {'request_id': request_id or uuid.uuid4().hex})
        self.assertEqual(status, 200, reply)
        return reply

    def complete(self, who, claim, outcome='completed', key=None, **extra):
        body = {'fencing_token': claim['fencing_token'], 'submission_key': key or f"attempt-{claim['attempt_id']}",
                'outcome': outcome, 'exit_code': 0 if outcome == 'completed' else 1, 'summary': f'{outcome} run', **extra}
        return self.call(who, 'POST', f"/v1/worker/attempts/{claim['attempt_id']}/complete", body)

    def get(self, assignment):
        status, reply = self.call('hq', 'GET', f'/v1/assignments/{assignment}')
        self.assertEqual(status, 200)
        return reply

    # --- deployment rehearsal ---------------------------------------------------------
    def test_init_script_deploys_once_and_runtime_role_is_restricted(self):
        self.assertEqual(self.first_output.count('Applied:'), 11)
        for expected in ('Runtime role: created.', 'Grants applied.', 'Coordinator API token written to',
                         'Worker token for worker-1 written to', 'Worker token for worker-2 written to'):
            self.assertIn(expected, self.first_output)
        for token in self.tokens.values():
            self.assertNotIn(token, self.first_output)
        self.assertEqual(self.rerun_output.count('Applied:'), 0)
        self.assertEqual(self.rerun_output.count('Unchanged:'), 11)
        self.assertIn('Runtime role: kept.', self.rerun_output)
        self.assertIn('Worker token for worker-1: kept.', self.rerun_output)
        self.assertEqual(oct(self.config_path.stat().st_mode & 0o777), '0o600')
        self.assertEqual(oct((self.config_path.parent / 'hq-token').stat().st_mode & 0o777), '0o600')
        self.assertNotIn(self.tokens['hq'], self.config_path.read_text())  # only hashes are stored
        role = self.sql("SELECT rolsuper, rolcreaterole, rolbypassrls FROM pg_roles WHERE rolname='hub_runtime'")
        self.assertEqual(role, 'f|f|f')
        # A clean install starts with the capability model: grants synced from the file, no stored capability list.
        self.assertEqual(self.sql("SELECT string_agg(label, ' ' ORDER BY label) FROM hub.worker_grants WHERE worker_key='worker-1'"), 'api:github repo:ai-ops-hub ssh:coordinator:root ssh:dev:root ssh:host-b:alex')
        self.assertEqual(self.sql("""SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns
            WHERE table_schema='hub' AND table_name='workers' AND column_name IN ('capabilities','reported','denied','health','ungranted')"""),
            'denied,health,reported')
        self.assertEqual(self.sql("SELECT has_table_privilege('hub_runtime','hub.artifacts','DELETE')"), 'f')
        self.assertEqual(self.sql("SELECT has_table_privilege('hub_runtime','hub.worker_grants','INSERT')"), 'f')
        self.assertEqual(self.sql("SELECT has_table_privilege('hub_runtime','hub.tasks','DELETE')"), 'f')
        self.assertEqual(self.sql("SELECT has_schema_privilege('hub_runtime','public','CREATE')"), 'f')

    def grant(self, worker, label):
        if self.sql(f"INSERT INTO hub.worker_grants VALUES ('{worker}', '{label}') ON CONFLICT DO NOTHING RETURNING 1"):
            self.addCleanup(self.sql, f"DELETE FROM hub.worker_grants WHERE worker_key='{worker}' AND label='{label}'")

    def effective(self, worker):
        workers = {w['worker_key']: w for w in self.call('hq', 'GET', '/v1/workers')[1]['workers']}
        return workers[worker]

    def regrant(self, worker, labels):
        self.sql(f"DELETE FROM hub.worker_grants WHERE worker_key='{worker}'")
        for label in labels:
            self.sql(f"INSERT INTO hub.worker_grants VALUES ('{worker}', '{label}')")

    # --- capability model: grants, facts, health ---------------------------------------
    def test_enforced_grants_drop_self_declared_permissions_and_revocation_is_immediate(self):
        self.regrant('worker-2', ['api:github', 'repo:ai-ops-hub', 'sudo:host-a:root'])
        status, reply = self.call('worker-2', 'POST', '/v1/worker/register', {'facts': [
            'os:linux', 'cli:codex', 'api:github', 'ssh:coordinator:root', 'api:asana', 'repo:ai-ops-hub']})
        self.assertEqual(status, 200)
        self.assertEqual(sorted(reply['ungranted']), ['api:asana', 'ssh:coordinator:root'])
        self.assertEqual(sorted(reply['capabilities']), sorted(
            ['os:linux', 'cli:codex', 'api:github', 'sudo:host-a:root', 'repo:ai-ops-hub', 'worker:worker-2']))
        ssh = self.assign(requirements=['ssh:coordinator:root'])[0]
        self.assertIn({'assignment_id': str(ssh), 'reason': 'missing_capabilities'}, self.claim('worker-2')['skipped'])
        sudo = self.assign(requirements=['sudo:host-a:root:apt'])[0]  # a granted full sudo covers its scopes
        self.assertEqual(self.claim('worker-2')['assignment']['id'], str(sudo))
        self.sql("DELETE FROM hub.worker_grants WHERE worker_key='worker-2' AND label='sudo:host-a:root'")  # revocation, no re-register
        self.assertNotIn('sudo:host-a:root', self.effective('worker-2')['capabilities'])
        self.regrant('worker-2', ['ssh:coordinator:root', 'local-model'])

    def test_worker_without_a_grant_set_holds_only_its_facts(self):
        self.sql("DELETE FROM hub.worker_grant_sets WHERE worker_key='worker-2'")
        self.addCleanup(self.sql, "INSERT INTO hub.worker_grant_sets (worker_key) VALUES ('worker-2') ON CONFLICT DO NOTHING")
        _, reply = self.call('worker-2', 'POST', '/v1/worker/register', {'facts': ['os:linux', 'sudo:host-a:root']})
        self.assertEqual(sorted(reply['capabilities']), ['os:linux', 'worker:worker-2'])
        self.assertEqual(reply['ungranted'], ['sudo:host-a:root'])

    def test_grants_minus_denied_plus_facts_and_separate_health(self):
        self.regrant('worker-2', ['api:github', 'git:push', 'web:fetch', 'ssh:coordinator:root'])
        health = {'ts': '1766000000', 'running': '0', 'disk_free_gb': 12.5}
        status, reply = self.call('worker-2', 'POST', '/v1/worker/register', {
            'facts': ['os:linux', 'cli:codex', 'sudo:host-a:root', 'web:fetch'], 'denied': ['ssh:coordinator:root'], 'health': health})
        self.assertEqual(status, 200, reply)
        self.assertEqual(sorted(reply['capabilities']), ['cli:codex', 'os:linux', 'web:fetch', 'worker:worker-2'])  # api:github and git:push are granted but not observed
        self.assertEqual(reply['ungranted'], ['sudo:host-a:root'])
        self.assertEqual(self.effective('worker-2')['health'], health)
        bad = self.call('worker-2', 'POST', '/v1/worker/register', {'facts': ['os:linux'], 'health': {'Bad Key': 1}})[1]
        self.assertEqual((bad['health_rejected'].split(':')[0]), 'bad_entry')  # never a registration error
        self.assertEqual(self.call('worker-2', 'POST', '/v1/worker/register', {'capabilities': ['os:linux']})[0], 400)
        self.regrant('worker-2', ['ssh:coordinator:root', 'local-model'])

    def test_register_failures_are_attributed(self):
        status, reply = self.call('worker-2', 'POST', '/v1/worker/register', {'facts': [f'os:l{i}' for i in range(301)]})
        self.assertEqual((status, reply['reason'], reply['count'], reply['max']), (400, 'too_many', 301, 300))
        status, reply = self.call('worker-2', 'POST', '/v1/worker/register', {'facts': ['os:linux', 'Bad Label']})
        self.assertEqual((status, reply['reason'], reply['index'], reply['label']), (400, 'bad_label', 1, 'Bad Label'))
        status, _ = self.call('worker-2', 'POST', '/v1/worker/register', {'facts': [f'os:l{i}' for i in range(150)]})
        self.assertEqual(status, 200)  # no label-count ceiling below the body limit

    # --- authentication and identity -------------------------------------------------
    def test_tokens_are_scoped_and_requests_are_idempotent(self):
        self.assertEqual(self.call('hq', 'POST', '/v1/worker/claim', {'request_id': 'x'})[0], 401)
        self.assertEqual(self.call('worker-1', 'POST', '/v1/assignments', {})[0], 401)
        self.assertEqual(self.call(None, 'GET', '/v1/workers')[0], 401)
        self.assertEqual(self.call(None, 'GET', '/v1/worker/assignments/1')[0], 401)
        assignment, body = self.assign()
        self.assertEqual(self.call('worker-1', 'GET', f'/v1/worker/assignments/{assignment}')[1]['assignment']['id'], str(assignment))
        self.assertEqual(self.call('worker-1', 'GET', '/v1/worker/artifacts/999999')[0], 404)
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', body), (200, {'assignment_id': assignment, 'replayed': True}))
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', {**body, 'brief': 'Different'})[0], 409)
        workers = {w['worker_key']: w for w in self.call('hq', 'GET', '/v1/workers')[1]['workers']}
        self.assertLessEqual({'os:linux', 'repo:ai-ops-hub', 'worker:worker-1'}, set(workers['worker-1']['capabilities']))
        self.assertEqual({p['provider'] for p in workers['worker-1']['providers']}, {'codex', 'claude'})

    def test_lost_claim_response_replays_same_lease(self):
        assignment, _ = self.assign()
        first = self.claim('worker-1', 'req-replay')
        again = self.claim('worker-1', 'req-replay')
        self.assertEqual((first['attempt_id'], first['fencing_token']), (again['attempt_id'], again['fencing_token']))
        self.assertTrue(again['replayed'])
        self.assertEqual(len(self.get(assignment)['attempts']), 1)

    # --- required simulation 1: two workers compete for the same task ---------------
    def test_two_workers_competing_for_one_assignment_get_exactly_one_lease(self):
        for _ in range(8):
            assignment, _ = self.assign()
            barrier, results = threading.Barrier(2), {}

            def race(who, barrier=barrier, results=results):
                barrier.wait()
                results[who] = self.claim(who)
            threads = [threading.Thread(target=race, args=(w,)) for w in ('worker-1', 'worker-2')]
            [t.start() for t in threads]
            [t.join() for t in threads]
            winners = {w: r for w, r in results.items() if r['assignment']}
            self.assertEqual(len(winners), 1, results)
            (who, claim), = winners.items()
            self.assertEqual(self.get(assignment)['assignment']['worker'], who)
            self.assertEqual(len(self.get(assignment)['attempts']), 1)
            self.assertEqual(self.complete(who, claim)[0], 201)

    def test_explicit_boiler_requirement_excludes_worker_without_it(self):
        self.call('worker-1', 'POST', '/v1/worker/register',
                  {'facts': ['os:linux', 'repo:ai-ops-hub', 'ssh:host-b:alex']})
        assignment, _ = self.assign(requirements=['ssh:host-b:alex'])
        self.assertIn({'assignment_id': str(assignment), 'reason': 'missing_capabilities'}, self.claim('worker-2')['skipped'])
        claim = self.claim('worker-1')
        self.assertTrue(claim['assignment'])
        self.assertEqual(self.get(assignment)['assignment']['worker'], 'worker-1')
        self.assertEqual(self.complete('worker-1', claim)[0], 201)
        # No HQ-Requires: ordinary routing, any eligible worker may claim.
        plain, _ = self.assign()
        self.assertTrue(self.claim('worker-2')['assignment'])
        self.assertEqual(self.get(plain)['assignment']['worker'], 'worker-2')

    def test_capabilities_and_provider_state_gate_claims(self):
        assignment, _ = self.assign(requirements=['local-model'])
        reply = self.claim('worker-1')
        self.assertIsNone(reply['assignment'])
        self.assertIn({'assignment_id': str(assignment), 'reason': 'missing_capabilities'}, reply['skipped'])
        self.sql(f"UPDATE hub.assignments SET state='cancelled' WHERE id={assignment}")
        assignment, _ = self.assign(providers=['claude', 'codex'])
        for blocked in ('rate_limited', 'auth_required', 'unknown'):
            self.providers('worker-1', codex=blocked, claude=blocked)
            self.assertIsNone(self.claim('worker-1')['assignment'], blocked)
        stale = [{'provider': p, 'state': 'available', 'evidence': 'observed', 'source': 'test',
                  'observed_at': self.now(-7200)} for p in ('codex', 'claude')]
        self.sql('DELETE FROM hub.worker_provider_status')
        self.call('worker-1', 'POST', '/v1/worker/providers', {'providers': stale})
        self.assertIsNone(self.claim('worker-1')['assignment'], 'stale evidence must count as unknown')
        self.providers('worker-1', claude='low_quota', codex='available')
        claim = self.claim('worker-1')
        self.assertEqual(claim['provider'], 'codex', 'available capacity is preferred over low quota')

    def test_future_provider_evidence_cannot_pin_state(self):
        ahead = [{'provider': p, 'state': 'auth_required', 'evidence': 'observed', 'source': 'test',
                  'observed_at': self.now(86400)} for p in ('codex', 'claude')]
        self.assertEqual(self.call('worker-1', 'POST', '/v1/worker/providers', {'providers': ahead})[0], 200)
        self.assertEqual(self.sql("SELECT count(*) FROM hub.worker_provider_status WHERE observed_at > now() + interval '1 hour'"), '0')
        self.sql("UPDATE hub.worker_provider_status SET observed_at=now() + interval '1 day'")  # a row stored before the clamp
        self.providers('worker-1', codex='available', claude='available')
        assignment, _ = self.assign(providers=['codex'])
        self.assertEqual(self.claim('worker-1')['assignment']['id'], assignment)

    def test_cap_integration_requirements_wait_without_creating_attempts(self):
        aid, body = self.assign(requirements=['repo:ai-ops-hub', 'api:asana', 'api:github'])
        before = self.sql('SELECT count(*) FROM hub.task_attempts')
        for _ in range(3):
            self.assertIsNone(self.claim('worker-1')['assignment'])
        self.assertEqual(self.sql('SELECT count(*) FROM hub.task_attempts'), before)
        self.assertEqual(self.get(aid)['assignment']['state'], 'queued')
        status, replay = self.call('hq', 'POST', '/v1/assignments', body)
        self.assertEqual(status, 200)
        self.assertEqual(str(replay['assignment_id']), str(aid))
        self.grant('worker-1', 'api:asana')  # the owner adds the grant; no re-register
        self.call('worker-1', 'POST', '/v1/worker/register', {'facts': ['repo:ai-ops-hub']})
        self.assertIsNone(self.claim('worker-1')['assignment'])  # api:github is observed evidence: reported by the worker or absent
        self.call('worker-1', 'POST', '/v1/worker/register', {'facts': ['repo:ai-ops-hub', 'api:github']})
        first = self.claim('worker-1', 'cap-selected-request')
        second = self.claim('worker-1', 'cap-selected-request')
        self.assertEqual(str(first['assignment']['id']), str(aid))
        self.assertEqual(first['attempt_id'], second['attempt_id'])
        self.assertEqual(int(self.sql('SELECT count(*) FROM hub.task_attempts')), int(before) + 1)

    def test_local_only_assignments_cannot_be_claimed_or_replayed(self):
        caps = ['executor:local-only', 'ssh:coordinator:root']
        aid, body = self.assign(requirements=caps)
        sha = hashlib.sha256(body['brief'].encode()).hexdigest()
        before = self.sql('SELECT count(*) FROM hub.task_attempts')
        self.call('worker-1', 'POST', '/v1/worker/register', {'facts': caps})
        claim = self.claim('worker-1')
        self.assertIsNone(claim['assignment'])
        self.assertIn({'assignment_id': str(aid), 'reason': 'local_execution_retired'}, claim['skipped'])
        status, _ = self.call('worker-1', 'POST', '/v1/worker/claim', {
            'request_id': 'selected-local', 'assignment_id': int(aid), 'brief_sha256': sha,
        })
        self.assertEqual(status, 400)
        self.assertEqual(self.sql('SELECT count(*) FROM hub.task_attempts'), before)

        leased_id, _ = self.assign()
        self.assertEqual(str(self.claim('worker-1', 'old-local-lease')['assignment']['id']), str(leased_id))
        self.sql(f"""UPDATE hub.assignments SET requirements='["executor:local-only"]'::jsonb
                     WHERE id={int(leased_id)}""")
        status, reply = self.call('worker-1', 'POST', '/v1/worker/claim', {'request_id': 'old-local-lease'})
        self.assertEqual((status, reply['error']), (409, 'local_execution_retired'))

    def test_routed_ssh_requirement_is_a_routing_hint_without_probe(self):
        aid, _ = self.assign(requirements=['ssh:dev:root'])
        before = self.sql('SELECT count(*) FROM hub.task_attempts')
        self.assertIn({'assignment_id': str(aid), 'reason': 'missing_capabilities'}, self.claim('worker-2')['skipped'])
        self.call('worker-1', 'POST', '/v1/worker/register',
                  {'facts': ['os:linux', 'repo:ai-ops-hub', 'ssh:dev:root']})
        first = self.claim('worker-1', 'ssh-routed')
        second = self.claim('worker-1', 'ssh-routed')
        self.assertEqual(str(first['assignment']['id']), str(aid))
        self.assertEqual(first['attempt_id'], second['attempt_id'], 'replayed poll must not start a second attempt')
        self.assertEqual(int(self.sql('SELECT count(*) FROM hub.task_attempts')), int(before) + 1)

    def test_quota_before_launch_waits_for_known_reset_without_spending_authorization(self):
        assignment, _ = self.assign()
        first = self.claim('worker-1')
        status, reply = self.complete('worker-1', first, 'not_started', error='usage limit still active', provider_state={
            'provider': 'codex', 'state': 'rate_limited', 'evidence': 'observed', 'source': 'cli error',
            'observed_at': self.now(), 'reset_at': self.now(2)})
        self.assertEqual((status, reply['assignment_state']), (201, 'deferred'))
        self.assertIsNotNone(self.get(assignment)['assignment']['recheck_after'])
        self.providers('worker-2', codex='rate_limited', claude='rate_limited')
        self.assertIsNone(self.claim('worker-1')['assignment'], 'deferred until the known reset time')
        time.sleep(2.5)
        self.assertIsNone(self.claim('worker-1')['assignment'], 'a reset time is only a recheck, not availability')
        self.providers('worker-1', codex='available')
        second = self.claim('worker-1')
        self.assertEqual(second['assignment']['id'], str(assignment), 'same unspent authorization')
        self.assertEqual(self.complete('worker-1', second)[0], 201)
        history = self.get(assignment)
        self.assertEqual([a['status'] for a in history['attempts']], ['failed', 'completed'])
        self.assertTrue(all(a['report_id'] for a in history['attempts']))
        self.assertEqual(history['assignment']['state'], 'completed')

    def test_quota_after_launch_spends_authorization_and_needs_new_linked_ready(self):
        assignment, body = self.assign()
        claim = self.claim('worker-1')
        reply = self.complete('worker-1', claim, 'quota_exhausted', error='rate limit', provider_state={
            'provider': 'codex', 'state': 'rate_limited', 'evidence': 'observed', 'source': 'cli error',
            'observed_at': self.now()})[1]
        self.assertEqual(reply['assignment_state'], 'failed')
        self.assertIsNone(self.claim('worker-1')['assignment'])
        self.providers('worker-1', codex='available')
        self.assertIsNone(self.claim('worker-1')['assignment'], 'no automatic replay of a launched attempt')
        retry, _ = self.assign(previous_assignment_id=int(assignment))
        claimed = self.claim('worker-1')['assignment']
        self.assertEqual((claimed['id'], str(claimed['previous_assignment_id'])), (str(retry), str(assignment)))  # predecessor_proof needs it
        self.assertEqual(len(self.get(assignment)['attempts']), 1)
        self.assertEqual(self.get(retry)['assignment']['previous_assignment_id'], str(assignment))

    def test_quota_interruption_of_write_capable_run_requires_reconciliation(self):
        assignment, _ = self.assign(access='workspace-write')
        claim = self.claim('worker-1')
        self.assertEqual(self.complete('worker-1', claim, 'quota_exhausted', error='rate limit')[1]['assignment_state'], 'unknown')
        self.assertIsNone(self.claim('worker-2')['assignment'])
        linked = {'request_key': f'test:{uuid.uuid4()}', 'task_id': self.task_id, 'brief': 'Retry', 'providers': ['codex'],
                  'previous_assignment_id': int(assignment)}
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', linked)[1]['error'], 'reconcile_required')
        self.assertEqual(self.call('hq', 'POST', f'/v1/assignments/{assignment}/reconcile',
                                   {'decision': 'requeue', 'note': 'x'})[0], 400)
        self.assertEqual(self.call('hq', 'POST', f'/v1/assignments/{assignment}/reconcile',
                                   {'decision': 'failed', 'note': 'workspace inspected; no partial edits'})[0], 200)
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', linked)[0], 201)
        self.assertIsNotNone(self.claim('worker-1')['assignment'])

    def test_reconcile_previous_closes_unknown_atomically_and_fences_the_old_attempt(self):
        assignment, _ = self.assign(access='workspace-write')
        old = self.claim('worker-1')
        self.sql(f"UPDATE hub.assignments SET lease_expires_at=clock_timestamp() - interval '1 second' WHERE id={assignment}")
        linked = {'request_key': f'test:{uuid.uuid4()}', 'task_id': self.task_id, 'brief': 'Reconcile', 'providers': ['codex'],
                  'previous_assignment_id': int(assignment)}
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', linked)[1]['error'], 'reconcile_required')
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', {**linked, 'reconcile_previous': True})[0], 201)
        self.assertEqual(self.get(assignment)['assignment']['state'], 'failed')
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', {**linked, 'reconcile_previous': True})[1]['replayed'], True)
        self.assertEqual(self.complete('worker-1', old)[1]['error'], 'stale_fencing_token')  # no replay or double writer
        self.assertEqual(self.claim('worker-1')['assignment']['previous_assignment_id'], str(assignment))
        # A still-active predecessor is never closed by the flag.
        other, _ = self.assign()
        self.claim('worker-2')
        busy = {**linked, 'request_key': f'test:{uuid.uuid4()}', 'previous_assignment_id': int(other), 'reconcile_previous': True}
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', busy)[1]['error'], 'previous_assignment_active')

    def test_not_before_delays_dispatch_without_new_authorization(self):
        assignment, body = self.assign(not_before=self.now(2))
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', body)[1]['replayed'], True)
        self.assertIsNone(self.claim('worker-1')['assignment'])
        time.sleep(2.5)
        self.assertEqual(self.claim('worker-1')['assignment']['id'], str(assignment))

    # --- required simulation 3: interrupted execution --------------------------------
    def test_expired_lease_becomes_unknown_and_is_never_reclaimed_automatically(self):
        assignment, _ = self.assign()
        claim = self.claim('worker-1')
        self.sql(f"UPDATE hub.assignments SET lease_expires_at=clock_timestamp() - interval '1 second' WHERE id={assignment}")
        history = self.get(assignment)
        self.assertEqual(history['assignment']['state'], 'unknown')
        self.assertEqual(history['attempts'][0]['status'], 'unknown')
        self.assertIsNone(self.claim('worker-2')['assignment'])
        self.assertIsNone(self.claim('worker-1')['assignment'])
        beat = self.call('worker-1', 'POST', f"/v1/worker/attempts/{claim['attempt_id']}/heartbeat",
                         {'fencing_token': claim['fencing_token']})
        self.assertEqual((beat[0], beat[1]['error']), (409, 'lease_lost'))
        # A late result from the same attempt is evidence, not a rerun: it resolves unknown.
        self.assertEqual(self.complete('worker-1', claim)[1]['assignment_state'], 'completed')
        self.assertEqual(self.get(assignment)['attempts'][0]['status'], 'completed')

    def test_reconciliation_closes_unknown_and_fences_out_the_old_attempt(self):
        assignment, _ = self.assign()
        old = self.claim('worker-1')
        self.sql(f"UPDATE hub.assignments SET lease_expires_at=clock_timestamp() - interval '1 second' WHERE id={assignment}")
        self.assertEqual(self.call('hq', 'POST', f'/v1/assignments/{assignment}/cancel', {})[1]['error'], 'reconcile_required')
        self.assertEqual(self.call('hq', 'POST', f'/v1/assignments/{assignment}/reconcile',
                                   {'decision': 'failed', 'note': 'worker-1 rebooted; no side effects found'})[0], 200)
        self.assertEqual(self.complete('worker-1', old)[1]['error'], 'stale_fencing_token')
        retry, _ = self.assign(previous_assignment_id=int(assignment))
        new = self.claim('worker-2')
        self.assertEqual(new['assignment']['id'], str(retry))
        self.assertEqual(self.complete('worker-2', new)[0], 201)
        self.assertEqual([a['status'] for a in self.get(assignment)['attempts']], ['unknown'])
        self.assertEqual([a['status'] for a in self.get(retry)['attempts']], ['completed'])

    # --- required simulation 4: retry of report delivery ----------------------------
    def test_report_delivery_retry_is_idempotent_and_full_report_is_preserved(self):
        assignment, _ = self.assign()
        claim = self.claim('worker-1')
        full = ('# Full report\n' + 'detail line\n' * 3000).encode()
        art = {'fencing_token': claim['fencing_token'], 'name': 'report.md', 'media_type': 'text/markdown',
               'sha256': hashlib.sha256(full).hexdigest(), 'content_base64': base64.b64encode(full).decode()}
        path = f"/v1/worker/attempts/{claim['attempt_id']}/artifacts"
        self.assertEqual(self.call('worker-1', 'POST', path, art)[0], 201)
        self.assertEqual(self.call('worker-1', 'POST', path, art)[1]['replayed'], True)
        other = b'tampered'
        self.assertEqual(self.call('worker-1', 'POST', path, {**art, 'sha256': hashlib.sha256(other).hexdigest(),
                                                           'content_base64': base64.b64encode(other).decode()})[0], 409)
        first = self.complete('worker-1', claim, artifacts=['report.md'])
        replay = self.complete('worker-1', claim, artifacts=['report.md'])
        self.assertEqual(first[0], 201)
        self.assertEqual((replay[0], replay[1]['report_id'], replay[1]['replayed']), (200, first[1]['report_id'], True))
        self.assertEqual(self.complete('worker-1', claim, artifacts=['report.md'], summary='changed')[0], 409)
        self.assertEqual(self.sql(f"SELECT count(*) FROM hub.reports WHERE attempt_id={claim['attempt_id']}"), '1')
        artifact = self.get(assignment)['artifacts'][0]
        status, stored = self.call('hq', 'GET', f"/v1/artifacts/{artifact['id']}")
        self.assertEqual(base64.b64decode(stored['content_base64']), full)
        status, report = self.call('hq', 'GET', f"/v1/reports/{first[1]['report_id']}")
        self.assertEqual(report['report']['artifacts'][0]['sha256'], hashlib.sha256(full).hexdigest())
        self.assertLess(len(report['report']['summary']), 4001)

    def test_cancel_requested_reaches_worker_through_heartbeat(self):
        assignment, _ = self.assign()
        claim = self.claim('worker-1')
        self.assertTrue(self.call('hq', 'POST', f'/v1/assignments/{assignment}/cancel', {})[1]['cancel_requested'])
        beat = self.call('worker-1', 'POST', f"/v1/worker/attempts/{claim['attempt_id']}/heartbeat",
                         {'fencing_token': claim['fencing_token'], 'event_key': f'hb-{uuid.uuid4()}', 'message': 'running'})
        self.assertTrue(beat[1]['cancel_requested'])
        self.assertEqual(self.complete('worker-1', claim, 'cancelled')[1]['assignment_state'], 'cancelled')

    def test_completion_racing_a_stop_ends_cancelled_with_the_report_kept(self):
        assignment, _ = self.assign()
        claim = self.claim('worker-1')
        cancel = f'/v1/assignments/{assignment}/cancel'
        self.assertTrue(self.call('hq', 'POST', cancel, {})[1]['cancel_requested'])
        # A new authorisation for the same task is refused while the stop is pending (no queued continuation).
        status, reply = self.call('hq', 'POST', '/v1/assignments', {'request_key': f'test:{uuid.uuid4()}', 'task_id': self.task_id,
                                                                   'brief': 'Continue.', 'providers': ['codex']})
        self.assertEqual((status, reply['error']), (409, 'stop_pending'))
        # The worker finished before its next heartbeat: the report is stored, but the assignment ends cancelled.
        done = self.complete('worker-1', claim, 'completed')
        self.assertEqual((done[0], done[1]['assignment_state']), (201, 'cancelled'))
        view = self.get(assignment)
        self.assertEqual(view['assignment']['state'], 'cancelled')
        self.assertEqual(self.sql(f"SELECT count(*) FROM hub.reports WHERE attempt_id={claim['attempt_id']}"), '1')
        # Repeated stop is a no-op, and once the stop is final a fresh authorisation is accepted.
        self.assertEqual(self.call('hq', 'POST', cancel, {})[0], 200)
        self.assertEqual(self.call('hq', 'POST', '/v1/assignments', {'request_key': f'test:{uuid.uuid4()}', 'task_id': self.task_id,
                                                                    'brief': 'Fresh Ready.', 'providers': ['codex']})[0], 201)

    def test_queued_stop_is_immediate_and_idempotent(self):
        assignment, _ = self.assign()
        cancel = f'/v1/assignments/{assignment}/cancel'
        self.assertEqual(self.call('hq', 'POST', cancel, {})[1]['state'], 'cancelled')
        self.assertEqual(self.call('hq', 'POST', cancel, {})[1]['state'], 'cancelled')

    # --- the Python worker client against the real coordinator -----------------------
    def worker(self, tmp, run):
        api = worker_client.Api(self.base, self.tokens['worker-1'], allow_http=True)
        return worker_client.Worker(api, Path(tmp) / 'state', tmp, ['codex'],
                                    heartbeat_seconds=1, preflight=lambda provider: None, run=run)

    def test_worker_client_spools_and_redelivers_full_report(self):
        assignment, _ = self.assign()
        long_report = 'Final report\n' + 'x' * 9000

        def fake_run(args, cwd, env, timeout, on_start=None):
            Path(args[args.index('-o') + 1]).write_text(long_report)
            return 0, 'log output', 'log output', False
        with tempfile.TemporaryDirectory() as tmp:
            worker = self.worker(tmp, fake_run)
            real_post, failures = worker.api.post, {'n': 0}

            def flaky(path, body):
                if path.endswith('/complete') and failures['n'] == 0:
                    failures['n'] += 1
                    raise worker_client.TransportError('ConnectionResetError')
                return real_post(path, body)
            with patch.object(worker.api, 'post', side_effect=flaky):
                self.assertEqual(worker.run_once(), 'delivery_pending')
            self.assertEqual(len(list((Path(tmp) / 'state/pending').glob('*.json'))), 1)
            self.assertEqual(worker.run_once(), 'idle')
            self.assertEqual(list((Path(tmp) / 'state/pending').glob('*.json')), [])
        history = self.get(assignment)
        self.assertEqual(history['assignment']['state'], 'completed')
        report = next(a for a in history['artifacts'] if a['name'] == 'report.md')
        stored = base64.b64decode(self.call('hq', 'GET', f"/v1/artifacts/{report['id']}")[1]['content_base64'])
        self.assertEqual(stored.decode(), long_report)

    def test_worker_client_reports_quota_and_never_reruns_after_crash(self):
        assignment, _ = self.assign()

        def quota_run(args, cwd, env, timeout, on_start=None):
            return 1, 'Error: usage limit reached, try again later', '', False
        with tempfile.TemporaryDirectory() as tmp:
            worker = self.worker(tmp, quota_run)
            self.assertEqual(worker.run_once(), 'quota_exhausted')
            self.assertEqual(self.get(assignment)['assignment']['state'], 'failed', 'launched attempt spends authorization')
            self.assertEqual(worker.provider_states()[0]['state'], 'rate_limited')
            # Simulated crash: a live-lease marker left behind is archived, never re-executed.
            marker = Path(tmp) / 'state/current.json'
            marker.write_text(json.dumps({'attempt_id': '999', 'fencing_token': 'a' * 48}))
            calls = []
            worker.run = lambda *a, **k: calls.append(a) or (0, '', '', False)
            self.assertEqual(worker.run_once(), 'idle')
            self.assertFalse(marker.exists())
            self.assertEqual(len(list((Path(tmp) / 'state/interrupted').glob('*.json'))), 1)
            self.assertEqual(calls, [])

    def test_limit_classification_reset_and_handover_without_false_positives(self):
        from types import SimpleNamespace
        from aihub.asana.completion import CompletionMixin
        from aihub.worker_client import QUOTA_PATTERN, Worker
        for text in ('GET /x returned 429 in the fixture', 'the quota module is documented', 'rate limiting design notes'):
            self.assertIsNone(QUOTA_PATTERN.search(text), text)
        for text in ("You've hit your usage limit", 'Error: 429 Too Many Requests', 'quota exceeded', 'rate limit reached'):
            self.assertTrue(QUOTA_PATTERN.search(text), text)
        self.assertIsNotNone(Worker._reset_at('usage limit. Try again in 3 hours.'))
        self.assertIsNone(Worker._reset_at('usage limit, try again later'))
        delivery = {'branch': 'hq/a1-t2-attempt-3', 'base_commit': 'a' * 40, 'head_commit': 'b' * 40, 'committed': True,
                    'remote_verified': True, 'changed_files': ['x.md']}
        stub = lambda contents: SimpleNamespace(attempt_artifacts=lambda aid: ({}, contents))
        text = CompletionMixin.handover(stub({'delivery.json': ({}, json.dumps(delivery).encode())}), 1)
        self.assertIn('hq/a1-t2-attempt-3 at ' + 'b' * 40, text)
        self.assertIn('no pushed work', CompletionMixin.handover(stub({}), 1))

    def test_abrupt_kill_preserves_partial_git_work_for_the_successor(self):
        assignment, _ = self.assign(access='workspace-write')

        def killed(args, cwd, env, timeout, on_start=None):
            (Path(cwd) / 'partial.md').write_text('half done\n')
            raise KeyboardInterrupt  # process dies: no completion, no finish_workspace
        with tempfile.TemporaryDirectory() as tmp:
            _, clone = self.git_origin(tmp)
            worker = self.dev_worker(tmp, clone, killed)
            with self.assertRaises(KeyboardInterrupt):
                worker.run_once()
            self.assertTrue((Path(tmp) / 'state/current.json').exists())
            self.assertEqual(worker.recover(), True)
            self.assertFalse((Path(tmp) / 'state/current.json').exists())
        delivery = json.loads(base64.b64decode(next(
            self.call('hq', 'GET', f"/v1/artifacts/{a['id']}")[1]['content_base64']
            for a in self.get(assignment)['artifacts'] if a['name'] == 'delivery.json')))
        self.assertEqual((delivery['pushed'], delivery['changed_files']), (True, ['partial.md']))
        # Cross-worker continuation: a second worker with its own clone restores the verified branch (not just text),
        # merged with a main that moved meanwhile; a marker whose commit does not match the branch tip restores nothing.
        from types import SimpleNamespace
        from aihub.asana.completion import CompletionMixin
        text = CompletionMixin.handover(SimpleNamespace(attempt_artifacts=lambda aid: ({}, {'delivery.json': ({}, json.dumps(delivery).encode())})), 1)
        self.assertIn('HQ-Resume: ', text)
        with tempfile.TemporaryDirectory() as tmp2:
            origin, clone2 = self.git_origin(tmp2)
            env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@x', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@x')
            git = lambda *a: subprocess.run(['git', *a], cwd=clone2, env=env, check=True, capture_output=True, text=True).stdout.strip()
            # The shared origin holds the predecessor's pushed branch and a main that moved meanwhile.
            git('checkout', '-q', '-b', delivery['branch'])
            (Path(clone2) / 'partial.md').write_text('half done\n')
            git('add', '.'), git('commit', '-q', '-m', 'predecessor')
            head = git('rev-parse', 'HEAD')
            git('push', '-q', 'origin', f"HEAD:refs/heads/{delivery['branch']}")
            git('checkout', '-q', 'main'), (Path(clone2) / 'newer.md').write_text('main moved\n')
            git('add', '.'), git('commit', '-q', '-m', 'main moved'), git('push', '-q', 'origin', 'main')
            resumed = lambda commit: f"Continue. HQ-Resume: {json.dumps({'branch': delivery['branch'], 'commit': commit})}"
            self.sql(f"UPDATE hub.assignments SET lease_expires_at=clock_timestamp() - interval '1 second' WHERE id={assignment}")
            self.assign(brief=resumed(head), access='workspace-write', previous_assignment_id=int(assignment),
                        reconcile_previous=True)
            seen = {}

            def second(args, cwd, env, timeout, on_start=None):
                seen['files'] = sorted(p.name for p in Path(cwd).iterdir() if not p.name.startswith('.'))
                return 0, 'ok', 'ok', False
            worker2 = self.dev_worker(tmp2, clone2, second)
            worker2.run_once()
            self.assertEqual(seen['files'], ['README.md', 'newer.md', 'partial.md'])
            fresh = Path(tmp2) / 'fresh'
            git('worktree', 'add', '-q', str(fresh), 'origin/main')
            before = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=fresh, capture_output=True, text=True).stdout
            self.assertFalse(worker2._restore_predecessor(resumed('0' * 40), fresh))
            self.assertEqual(subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=fresh, capture_output=True, text=True).stdout, before)

    def test_multibyte_provider_output_is_clipped_by_bytes_and_accepted(self):
        """Live Worker bug: Codex's "You’ve hit your usage limit" made error[-1000:] exceed 1000 bytes."""
        assignment, _ = self.assign()
        text = 'x' * 5000 + ' You’ve hit your usage limit. ’' * 200

        def quota_run(args, cwd, env, timeout, on_start=None):
            return 1, text, '', False
        with tempfile.TemporaryDirectory() as tmp:
            worker = self.worker(tmp, quota_run)
            self.assertEqual(worker.run_once(), 'quota_exhausted')
            self.assertEqual(list((Path(tmp) / 'state/rejected').glob('*.json')), [])
            self.assertEqual(self.get(assignment)['assignment']['state'], 'failed')

    def test_worker_client_reports_missing_login_without_starting(self):
        assignment, _ = self.assign()
        with tempfile.TemporaryDirectory() as tmp:
            worker = self.worker(tmp, lambda *a, **k: self.fail('must not launch'))
            states = iter([None])

            def preflight(provider):
                # Passes at registration, fails at launch time.
                if next(states, 'fail') == 'fail':
                    raise dispatch.Error('Codex CLI is not logged in with a ChatGPT subscription account.')
            worker.preflight = preflight
            self.assertEqual(worker.run_once(), 'not_started')
        history = self.get(assignment)
        self.assertEqual(history['assignment']['state'], 'deferred')
        self.assertIn('Not started', history['assignment']['state_reason'])


    # --- pre-start access denial: one atomic reroute ---------------------
    def denial_setup(self, **extra):
        for who in ('worker-2', 'worker-1'):
            self.call(who, 'POST', '/v1/worker/register', {'facts': ['os:linux', 'ssh:coordinator:root']})
            self.providers(who, codex='available', claude='available')
        aid, _ = self.assign(requirements=['ssh:coordinator:root'], **extra)
        return aid

    def denied(self, who, claim, key=None, label='ssh:coordinator:root'):
        return self.complete(who, claim, 'not_started', key=key, access_denied=label, error='denied')

    def test_prestart_denial_reroutes_once_and_only_the_substitute_executes(self):
        aid = self.denial_setup()
        first = self.claim('worker-2')
        self.assertEqual(str(first['assignment']['id']), str(aid))
        status, reply = self.denied('worker-2', first)
        self.assertEqual((status, reply['assignment_state']), (201, 'queued'))
        self.assertEqual(self.call('worker-2', 'POST', '/v1/worker/claim', {'request_id': 'again'})[1]['assignment'], None)
        # Duplicate and stale submissions from the denied worker change nothing.
        self.assertEqual(self.denied('worker-2', first)[1]['replayed'], True)
        stale = self.complete('worker-2', first, 'completed', key='late')
        self.assertEqual((stale[0], stale[1]['error']), (409, 'stale_fencing_token'))
        self.assertEqual(self.claim('worker-2', 'x2')['assignment'], None)
        second = self.claim('worker-1', 'rr')
        self.assertEqual(str(second['assignment']['id']), str(aid))
        self.assertNotEqual(second['attempt_id'], first['attempt_id'])
        self.assertEqual(self.claim('worker-1', 'rr')['attempt_id'], second['attempt_id'])
        self.assertEqual(int(self.sql(f'SELECT count(*) FROM hub.assignment_attempts WHERE assignment_id={aid}')), 2)
        self.assertEqual(int(self.sql(f"SELECT count(*) FROM hub.progress_events e JOIN hub.assignment_attempts x ON x.attempt_id=e.attempt_id "
                                 f"WHERE e.kind='reroute' AND x.assignment_id={aid}")), 1)
        self.assertEqual(self.complete('worker-1', second)[1]['assignment_state'], 'completed')

    def test_prestart_denial_is_not_rerouted_when_unsafe_or_unavailable(self):
        # Second denial: the single reroute is spent.
        self.denial_setup()
        self.denied('worker-2', self.claim('worker-2'))
        again = self.claim('worker-1')
        self.assertEqual(self.denied('worker-1', again)[1]['assignment_state'], 'failed')
        # Host pin is honoured.
        self.call('worker-2', 'POST', '/v1/worker/register', {'facts': ['ssh:coordinator:root']})
        pin, _ = self.assign(requirements=['ssh:coordinator:root', 'worker:worker-2'])
        self.assertEqual(self.denied('worker-2', self.claim('worker-2'))[1]['assignment_state'], 'failed')
        # No eligible substitute (worker-1 lacks the capability).
        self.sql("DELETE FROM hub.worker_grants WHERE worker_key='worker-1' AND label='ssh:coordinator:root'")
        self.addCleanup(self.sql, "INSERT INTO hub.worker_grants VALUES ('worker-1', 'ssh:coordinator:root')")
        self.assign(requirements=['ssh:coordinator:root'])
        self.assertEqual(self.denied('worker-2', self.claim('worker-2'))[1]['assignment_state'], 'failed')

    def test_no_reroute_after_execution_started_or_for_untrusted_signal(self):
        self.denial_setup()
        claim = self.claim('worker-2')
        self.call('worker-2', 'POST', f"/v1/worker/attempts/{claim['attempt_id']}/heartbeat",
                  {'fencing_token': claim['fencing_token'], 'event_key': f"hb-{claim['attempt_id']}", 'message': 'started'})
        self.assertEqual(self.denied('worker-2', claim)[1]['assignment_state'], 'failed')
        self.assertEqual(int(self.sql(f"SELECT count(*) FROM hub.progress_events e WHERE e.kind='reroute' AND e.attempt_id={claim['attempt_id']}")), 0)
        # A denial claimed with another outcome, or for a capability that is not required, is rejected or ignored.
        self.denial_setup()
        claim = self.claim('worker-2')
        self.assertEqual(self.complete('worker-2', claim, 'failed', access_denied='ssh:coordinator:root')[0], 400)
        self.assertEqual(self.denied('worker-2', claim, label='ssh:other:root')[1]['assignment_state'], 'failed')
        self.assertIsNone(self.claim('worker-1')['assignment'])

    def test_prestart_denial_cannot_requeue_an_expired_lease(self):
        aid = self.denial_setup()
        claim = self.claim('worker-2')
        self.sql(f"UPDATE hub.assignments SET lease_expires_at=clock_timestamp() - interval '1 second' WHERE id={aid}")
        status, reply = self.denied('worker-2', claim)
        self.assertEqual((status, reply['error']), (409, 'lease_lost'))
        self.assertEqual(self.get(aid)['assignment']['state'], 'unknown')
        self.assertIsNone(self.claim('worker-1')['assignment'])

    def test_worker_client_reports_prestart_denial_without_launching(self):
        aid = self.denial_setup()
        with tempfile.TemporaryDirectory() as tmp:
            worker = self.worker(tmp, lambda *a, **k: self.fail('must not launch'))
            worker.access_denied = lambda label: label == 'ssh:coordinator:root'
            worker.detected_capabilities = lambda: ['os:linux', 'ssh:coordinator:root']
            self.assertEqual(worker.run_once(), 'not_started')
        self.assertEqual(self.get(aid)['assignment']['state'], 'queued')

    # --- development tasks: worktree, task branch push, complete change set -----------
    def git_origin(self, tmp):
        """A bare repository standing in for GitHub, with one commit on main."""
        env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@x', GIT_COMMITTER_NAME='t',
                   GIT_COMMITTER_EMAIL='t@x')
        origin, seed, clone = Path(tmp) / 'origin.git', Path(tmp) / 'seed', Path(tmp) / 'clone'
        run = lambda *a, cwd=None: subprocess.run(['git', *a], cwd=cwd, env=env, check=True, capture_output=True)
        run('init', '--quiet', '--bare', '-b', 'main', str(origin))
        run('init', '--quiet', '-b', 'main', str(seed))
        (seed / 'README.md').write_text('hub\n')
        run('add', '.', cwd=seed)
        run('commit', '--quiet', '-m', 'init', cwd=seed)
        run('push', '--quiet', str(origin), 'main', cwd=seed)
        run('clone', '--quiet', str(origin), str(clone))
        return origin, clone

    def dev_worker(self, tmp, clone, fake_run):
        api = worker_client.Api(self.base, self.tokens['worker-1'], allow_http=True)
        worker = worker_client.Worker(api, Path(tmp) / 'state', Path(tmp) / 'work', ['claude'],
                                      heartbeat_seconds=1, preflight=lambda provider: None, run=fake_run,
                                      repo=clone, push=True)
        detected = worker.detected_capabilities  # the test host has no claude binary: report the fact, as a real host would
        worker.detected_capabilities = lambda: sorted({*detected(), 'cli:claude'})
        return worker

    def artifact_text(self, assignment, name):
        art = next(a for a in self.get(assignment)['artifacts'] if a['name'] == name)
        return base64.b64decode(self.call('hq', 'GET', f"/v1/artifacts/{art['id']}")[1]['content_base64']).decode()

    def test_development_task_pushes_task_branch_and_preserves_full_change_set(self):
        nonce = uuid.uuid4().hex
        # integrates write tasks into main by default; this test covers the branch-only opt-out.
        assignment, _ = self.assign(providers=['claude'], access='workspace-write', brief='Add a doc.\nHQ-Integrate: off',
                                    requirements=['repo:ai-ops-hub', 'git-worktree'])

        def fake_claude(args, cwd, env, timeout, on_start=None):
            self.assertNotIn('GIT_SSH_COMMAND', env)
            (Path(cwd) / 'docs').mkdir(exist_ok=True)
            (Path(cwd) / 'docs' / 'acceptance.md').write_text(f'nonce {nonce}\n')
            result = json.dumps({'result': f'Added docs/acceptance.md with nonce {nonce}.', 'is_error': False})
            return 0, result, result, False
        with tempfile.TemporaryDirectory() as tmp:
            origin, clone = self.git_origin(tmp)
            main_before = subprocess.run(['git', 'rev-parse', 'main'], cwd=origin, capture_output=True, text=True).stdout
            self.assertEqual(self.dev_worker(tmp, clone, fake_claude).run_once(), 'completed')
            delivery = json.loads(self.artifact_text(assignment, 'delivery.json'))
            self.assertTrue(delivery['pushed'] and delivery['committed'])
            self.assertEqual(delivery['changed_files'], ['docs/acceptance.md'])  # report/result live on Coordinator
            self.assertIn('"metrics"', self.artifact_text(assignment, 'result.json'))
            self.assertTrue(self.artifact_text(assignment, 'report.md'))
            remote = subprocess.run(['git', 'rev-parse', delivery['branch']], cwd=origin, capture_output=True, text=True).stdout.strip()
            self.assertEqual(remote, delivery['head_commit'])
            self.assertTrue(delivery['branch'].startswith(f'hq/a{assignment}-'))
            shown = subprocess.run(['git', 'show', f"{delivery['branch']}:docs/acceptance.md"], cwd=origin,
                                   capture_output=True, text=True).stdout
            self.assertIn(nonce, shown)
            self.assertEqual(subprocess.run(['git', 'rev-parse', 'main'], cwd=origin, capture_output=True, text=True).stdout,
                             main_before, 'HQ-Integrate: off: main is not pushed by the worker')
        self.assertIn(nonce, self.artifact_text(assignment, 'changes.patch'))
        self.assertIn(nonce, self.artifact_text(assignment, 'report.md'))

    def test_read_only_task_changes_are_reported_not_committed(self):
        assignment, _ = self.assign(providers=['claude'])

        def stray_claude(args, cwd, env, timeout, on_start=None):
            (Path(cwd) / 'stray.txt').write_text('should not be committed\n')
            result = json.dumps({'result': 'Reviewed repository.', 'is_error': False})
            return 0, result, result, False
        with tempfile.TemporaryDirectory() as tmp:
            origin, clone = self.git_origin(tmp)
            self.assertEqual(self.dev_worker(tmp, clone, stray_claude).run_once(), 'completed')
            delivery = json.loads(self.artifact_text(assignment, 'delivery.json'))
            self.assertTrue(delivery['read_only_violation'])
            # read-only commits only the attempt's own report directory, never other changes.
            self.assertNotIn('stray.txt', delivery['changed_files'])
            self.assertTrue(all(f.startswith('reports/hq-attempts/') for f in delivery['changed_files']))


    def test_acceptance_script_passes_end_to_end_with_mocked_cli_only(self):
        """Exercises scripts/acceptance.py; the agent CLI is mocked, so this is NOT the real gate."""
        import importlib.util
        spec = importlib.util.spec_from_file_location('acceptance', ROOT / 'scripts/acceptance.py')
        acceptance = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(acceptance)
        nonce = uuid.uuid4().hex[:16]
        path, _ = acceptance.brief_for(nonce)

        def fake_claude(args, cwd, env, timeout, on_start=None):
            target = Path(cwd) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f'Hub worker acceptance {nonce}\n')
            result = json.dumps({'result': f'Created {path} with nonce {nonce}; no checks needed.', 'is_error': False,
                                 'permission_denials': []})
            return 0, result, result, False
        with tempfile.TemporaryDirectory() as tmp:
            origin, clone = self.git_origin(tmp)
            worker = self.dev_worker(tmp, clone, fake_claude)
            hub = acceptance.Hub(self.base, self.tokens['hq'], allow_http=True)
            ls_remote = lambda branch: subprocess.run(['git', 'rev-parse', branch], cwd=origin,
                                                      capture_output=True, text=True).stdout.strip()
            result = {}
            saved = Path(tmp) / 'saved'
            thread = threading.Thread(target=lambda: result.update(receipt=acceptance.run_acceptance(
                hub, nonce=nonce, wait=60, poll=0.2, ls_remote=ls_remote, save_dir=str(saved))))
            thread.start()
            for _ in range(100):
                if worker.run_once() == 'completed':
                    break
                time.sleep(0.2)
            thread.join(timeout=90)
            self.assertIn(nonce, next(saved.glob('*-report.md')).read_text())
        receipt = result['receipt']
        self.assertTrue(receipt['passed'], receipt['checks'])
        self.assertEqual(receipt['worker'], 'worker-1')
        # Verify-only mode re-reads the finished assignment (temporary origin is gone, so stub ls-remote).
        again = acceptance.run_acceptance(hub, nonce=nonce, wait=5, poll=0.2,
                                          ls_remote=lambda branch: receipt['delivery']['head_commit'],
                                          assignment=receipt['assignment_id'])
        self.assertTrue(again['passed'], again['checks'])
        self.assertEqual(again['assignment_id'], receipt['assignment_id'])

    def test_acceptance_cancels_only_its_own_stale_unclaimed_assignments(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('acceptance', ROOT / 'scripts/acceptance.py')
        acceptance = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(acceptance)
        stale, _ = self.assign(request_key=f'acceptance:{uuid.uuid4().hex[:16]}:ready')
        other, _ = self.assign()
        cancelled = acceptance.cancel_stale(acceptance.Hub(self.base, self.tokens['hq'], allow_http=True))
        self.assertIn(int(stale), cancelled)
        self.assertEqual(self.get(stale)['assignment']['state'], 'cancelled')
        self.assertEqual(self.get(other)['assignment']['state'], 'queued')

    # --- Asana Ready dispatcher () ------------------------------------------------

    def adapter(self, asana, **extra):
        config = {'project_gid': '1', 'since': self.now(-3600).replace('Z', '+00:00'), 'github_repo': 'o/r',
                  'defaults': {'providers': ['claude']}, **extra}
        return asana_adapter.Adapter(asana, asana_adapter.Hub(self.base, self.tokens['hq'], allow_http=True), config)

    def asana_assignments(self, gid):
        status, reply = self.call('hq', 'GET', f'/v1/assignments?request_key_prefix=asana:{gid}:')
        self.assertEqual(status, 200)
        return reply['assignments']

    def test_asana_ready_edit_before_start_replaces_the_unstarted_assignment_once(self):
        gid = uuid.uuid4().hex[:10]
        asana = FakeAsana()
        asana.add(gid, 'Edit before start', 'Original scope.\nHQ-Integrate: off')
        asana.owner_move(gid, 'Ready')
        self.adapter(asana).run_once()
        first = self.asana_assignments(gid)[0]
        asana.tasks[gid]['notes'] = 'Amended scope.\nHQ-Integrate: off'
        for _ in range(3):  # repeated polls: one replacement only
            self.adapter(asana).run_once()
        rows = self.asana_assignments(gid)
        self.assertEqual(sorted(r['state'] for r in rows), ['cancelled', 'queued'])
        newest = rows[0]
        self.assertEqual(newest['request_key'], f'{first["request_key"]}-w{first["id"]}')
        brief = self.get(newest['id'])['assignment']['brief']
        self.assertIn('Amended scope.', brief)
        self.assertIn('Original scope.', brief, 'the historical brief is kept as evidence')
        self.assertEqual(self.get(newest['id'])['assignment']['previous_assignment_id'], first['id'])

    def test_asana_ready_move_dispatches_once_and_reports_back(self):
        gid = uuid.uuid4().hex[:10]
        nonce = uuid.uuid4().hex
        asana = FakeAsana()
        asana.add(gid, 'Write nonce', f'Create docs/a.md containing {nonce}.\nHQ-Integrate: off')  # branch-only
        story = asana.owner_move(gid, 'Ready')
        dry = self.adapter(asana, dry_run=False)
        dry.dry_run = True
        # an immediate dispatch keeps the scope snapshot on Coordinator only (no Asana snapshot comment).
        self.assertEqual([a['action'] for a in dry.run_once()], ['authorize'])
        self.assertEqual(self.asana_assignments(gid), [], 'dry run writes nothing')
        actions = self.adapter(asana).run_once()
        self.assertEqual([a['action'] for a in actions], ['authorize', 'comment'])
        first = self.asana_assignments(gid)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['request_key'], f'asana:{gid}:ready:{story}')
        sha = self.get(first[0]['id'])['assignment']['brief_sha256']
        self.assertEqual(self.adapter(asana).run_once(), [], 'polling again is a no-op')
        self.assertEqual(len(self.asana_assignments(gid)), 1)
        self.assertEqual(self.get(first[0]['id'])['assignment']['brief_sha256'], sha, 'unchanged scope keeps the brief')

        seen = {}

        def fake_claude(args, cwd, env, timeout, on_start=None):
            seen['prompt'] = args[2]
            seen['during'] = self.adapter(asana).run_once()  # leased: Ready -> Running
            (Path(cwd) / 'docs').mkdir(exist_ok=True)
            (Path(cwd) / 'docs' / 'a.md').write_text(f'{nonce}\n')
            result = json.dumps({'result': f'Wrote docs/a.md with {nonce}.\nHQ-Outcome: {{"status":"success"}}', 'is_error': False, 'permission_denials': []})
            return 0, result, result, False
        with tempfile.TemporaryDirectory() as tmp:
            _, clone = self.git_origin(tmp)
            self.assertEqual(self.dev_worker(tmp, clone, fake_claude).run_once(), 'completed')
        self.assertIn(nonce, seen['prompt'])
        self.assertEqual([x for x in seen['during'] if x['action'] == 'move'],  # the Running move is the start signal
                         [{'action': 'move', 'task': gid, 'to': 'Running', 'assignment': first[0]['id']}])
        self.assertEqual(asana.tasks[gid]['section'], 'Running')

        actions = self.adapter(asana).run_once()
        aid = first[0]['id']
        self.assertEqual(asana.tasks[gid]['section'], 'Review')  # task branch only, no main integration requested
        review = asana.comments(gid, f'[hq-a{aid}:review]')
        self.assertEqual(len(review), 1)
        self.assertIn('completed', review[0])
        self.assertIn(f'hq/a{aid}-', review[0])
        self.assertIn('https://github.com/o/r/tree/hq/', review[0])
        self.assertIn(nonce, review[0], 'concise result from the full report')
        self.assertEqual(asana.files[gid], [], 'artifacts are linked on Coordinator, not attached (HQ-LEAN-02)')
        self.assertIn('Artifacts on Coordinator', review[0])
        writes = len(asana.writes)
        self.assertEqual(self.adapter(asana).run_once(), [], 'Review is left to the owner')
        self.assertEqual(len(asana.writes), writes)

        # Owner re-entry into Ready: a new authorization linked to the previous assignment.
        second_story = asana.owner_move(gid, 'Ready')
        self.adapter(asana).run_once()
        both = self.asana_assignments(gid)
        self.assertEqual([a['request_key'] for a in both][0], f'asana:{gid}:ready:{second_story}')
        self.assertEqual(int(both[0]['previous_assignment_id']), int(aid))

        # Unknown outcome (automatic lost-worker recovery off here; see test_lost_worker_recovery): reported to Review; a further Ready move is blocked until reconciled.
        claim = self.claim('worker-1')
        self.sql(f"UPDATE hub.assignments SET lease_expires_at = clock_timestamp() - interval '1 second' "
                 f"WHERE id = {int(both[0]['id'])}")
        self.adapter(asana).run_once()
        # The one non-mutating reconciliation is queued through the real coordinator guard: the unknown predecessor is
        # closed (fenced) and the successor is linked to it.
        recon = self.asana_assignments(gid)[0]
        self.assertEqual((recon['request_key'], recon['state']), (f"{both[0]['request_key']}-c{both[0]['id']}", 'queued'))
        self.assertEqual(self.get(both[0]['id'])['assignment']['state'], 'failed')
        self.assertEqual(self.complete('worker-1', claim)[1]['error'], 'stale_fencing_token')
        # It is unknown too: no second reconciliation, Failed with the evidence.
        self.claim('worker-1')
        self.sql(f"UPDATE hub.assignments SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = {int(recon['id'])}")
        self.adapter(asana).run_once()
        self.assertEqual(asana.tasks[gid]['section'], 'Failed')  # unresolved technical outcome, not an owner decision
        self.assertIn('reconcile', asana.comments(gid, f'[hq-a{recon["id"]}:review]')[0])
        third = asana.owner_move(gid, 'Ready')
        self.adapter(asana).run_once()
        self.assertEqual(len(self.asana_assignments(gid)), 3, 'no attempt while the previous outcome is unknown')
        self.assertEqual(asana.tasks[gid]['section'], 'Failed')  # unknown is not runnable; back to Failed
        self.assertIsNotNone(third)
        writes = len(asana.writes)
        self.adapter(asana, lost_worker_recovery=False).run_once()
        self.assertEqual(len(asana.writes), writes, 'a blocked authorization is reported once and not retried')
        self.assertEqual(claim['assignment']['id'], both[0]['id'])

    def test_codex_quota_claude_quota_wait_then_resume_from_preserved_work_to_done(self):
        """Acceptance: Codex quota -> Claude quota -> wait for reset -> automatic continuation from the preserved branch
        -> Done, with real adapter/coordinator/worker boundaries, simulated provider errors and clock, and a disposable CRM
        ledger that must show each write exactly once. No owner action after the single Ready move."""
        gid, asana = uuid.uuid4().hex[:10], FakeAsana()
        asana.add(gid, 'Write two leads', 'Write lead-1 and lead-2 to the CRM and record them in leads.md.')
        asana.owner_move(gid, 'Ready')
        adapter = lambda: self.adapter(asana, defaults={'providers': ['codex', 'claude']})
        adapter().run_once()
        # A strict lock never falls back: a codex-only assignment waits while codex is limited and claude is free.
        locked, _ = self.assign()
        self.providers('worker-1', codex='rate_limited', claude='available')
        self.assertIn({'assignment_id': str(locked), 'reason': 'no_available_provider'}, self.claim('worker-1')['skipped'])
        self.sql(f"UPDATE hub.assignments SET state='cancelled' WHERE id={locked}")
        self.providers('worker-1', codex='available', claude='available')
        ledger, calls = Path(self.tmp) / f'crm-{gid}.log', []

        def agent(args, cwd, env, timeout, on_start=None):
            provider, prompt = args[0], (args[2] if args[0] == 'claude' else args[-1])
            calls.append(provider)
            done = ledger.read_text().split() if ledger.exists() else []
            if len(calls) == 1:  # codex: one CRM write and partial work, then the quota wall
                ledger.write_text('lead-1\n')
                (Path(cwd) / 'leads.md').write_text('lead-1\n')
                return 1, "Error: You've hit your usage limit. Try again in 3 hours.", '', False
            if len(calls) == 2:  # claude reconciliation: restored branch + readback only, then its own limit (no reset stated)
                self.assertTrue((Path(cwd) / 'leads.md').exists(), 'predecessor branch restored, not just described')
                self.assertEqual(done, ['lead-1'])
                self.assertIn('UNKNOWN', prompt)
                return 1, 'Error: 429 Too Many Requests. rate limit reached', '', False
            self.assertEqual(done, ['lead-1'])  # resume: readback shows lead-1, so only lead-2 is written
            self.assertEqual((Path(cwd) / 'leads.md').read_text(), 'lead-1\n')
            ledger.write_text('lead-1\nlead-2\n')
            (Path(cwd) / 'leads.md').write_text('lead-1\nlead-2\n')
            message = 'Both leads written.\nHQ-Outcome: {"status":"success"}'
            if provider == 'codex':
                Path(args[args.index('-o') + 1]).write_text(message)
                return 0, message, message, False
            result = json.dumps({'result': message, 'is_error': False, 'permission_denials': []})
            return 0, result, result, False
        with tempfile.TemporaryDirectory() as tmp:
            _, clone = self.git_origin(tmp)
            worker = self.dev_worker(tmp, clone, agent)
            worker.providers = ['codex', 'claude']
            self.assertEqual(worker.run_once(), 'quota_exhausted')
            adapter().run_once()                      # unknown effects: one reconciliation continuation, no replay
            self.assertEqual(worker.run_once(), 'quota_exhausted')
            adapter().run_once()                      # the limit cut the reconciliation short: queued again, not Failed
            self.assertEqual(worker.run_once(), 'idle', 'both providers limited: bounded wait, nothing launched')
            self.assertEqual(calls, ['codex', 'claude'])
            self.assertNotIn(asana.tasks[gid]['section'], ('Failed', 'Review'))
            later = worker_client.utcnow() + datetime.timedelta(hours=4)  # simulated clock: past the stated reset and the default cooldown
            with patch.object(worker_client, 'utcnow', lambda: later):
                self.assertEqual(worker.run_once(), 'completed')
        adapter().run_once()
        self.assertEqual(len(calls), 3)
        self.assertEqual(ledger.read_text().split(), ['lead-1', 'lead-2'], 'no duplicate CRM write')
        self.assertEqual(asana.tasks[gid]['section'], 'Done')
        self.assertEqual(len(self.asana_assignments(gid)), 3)

    def test_asana_dependency_wait_and_integrated_success(self):
        asana = FakeAsana()
        pre, dep = str(int(uuid.uuid4().hex[:10], 16)), uuid.uuid4().hex[:10]
        asana.add(pre, 'Research', 'Create research.md containing evidence.')
        asana.add(dep, 'Draft', f'Use research.md to draft.\nHQ-Depends-On: {pre}')
        asana.owner_move(pre, 'Ready')
        story = asana.owner_move(dep, 'Ready')
        self.adapter(asana).run_once()
        self.assertEqual(self.asana_assignments(dep), [])
        asana.tasks[dep]['notes'] = f'Expanded scope is the owner\'s latest.\nHQ-Depends-On: {pre}'

        def fake_claude(args, cwd, env, timeout, on_start=None):
            (Path(cwd) / 'research.md').write_text('Evidence for the draft.')
            result = json.dumps({'result': 'Research delivered\nHQ-Outcome: {"status":"success"}', 'is_error': False, 'permission_denials': []})
            return 0, result, result, False
        with tempfile.TemporaryDirectory() as tmp:
            _, clone = self.git_origin(tmp)
            self.assertEqual(self.dev_worker(tmp, clone, fake_claude).run_once(), 'completed')
        self.adapter(asana).run_once()
        self.assertTrue(asana.tasks[pre]['completed'])  # trusted integration completes the prerequisite
        assignments = self.asana_assignments(dep)
        self.assertEqual(len(assignments), 1)
        self.assertEqual(assignments[0]['request_key'], f'asana:{dep}:ready:{story}')
        # The persisted brief in the real coordinator database carries the owner's latest description (Ready authorises the task).
        brief = self.sql(f"SELECT brief FROM hub.assignments WHERE id={int(assignments[0]['id'])}")
        self.assertIn('Expanded scope is the owner', brief)
        self.assertNotIn('Use research.md to draft.', brief)
        self.assertIn('Read prerequisite artifacts from Git commit', brief)
        self.adapter(asana).run_once()
        self.assertEqual(len(self.asana_assignments(dep)), 1)

    def test_recovery_corrects_placement_and_only_the_selected_worker_can_claim(self):
        # Both workers can reach the remote host. Selecting a worker is a separate dispatch constraint.
        for worker in ('worker-1', 'worker-2'):
            for label in ('repo:ai-ops-hub', 'ssh:fixture:root'):
                self.grant(worker, label)
            self.assertEqual(self.call(worker, 'POST', '/v1/worker/register',
                                       {'facts': ['repo:ai-ops-hub', 'git-worktree', 'ssh:fixture:root']})[0], 200)
        gid, asana = uuid.uuid4().hex[:10], FakeAsana()
        asana.add(gid, 'Complete remaining readback', 'Verify recorded proof.\nHQ-Integrate: off')
        asana.owner_move(gid, 'Ready')
        token = Path(self.tmp) / 'fake-advisor-token'
        token.write_text('fixture-token')
        config = {'enabled': True, 'journal': str(Path(self.tmp) / f'advisor-{gid}.jsonl'),
                  'url': 'http://fixture.invalid', 'token_file': str(token)}
        hub = self.adapter(asana, recovery_advisor=config)
        hub.run_once()
        original = self.claim('worker-1')
        self.assertIsNotNone(original.get('assignment'), original)
        hub.run_once()
        self.assertEqual(asana.tasks[gid]['section'], 'Running')

        def report(worker, ticket, text):
            content = text.encode()
            path = f"/v1/worker/attempts/{ticket['attempt_id']}/artifacts"
            artifact = {'fencing_token': ticket['fencing_token'], 'name': 'report.md', 'media_type': 'text/markdown',
                        'sha256': hashlib.sha256(content).hexdigest(), 'content_base64': base64.b64encode(content).decode()}
            self.assertEqual(self.call(worker, 'POST', path, artifact)[0], 201)
            self.assertEqual(self.complete(worker, ticket, artifacts=['report.md'])[0], 201)

        evidence = 'The current worker cannot read the target.'
        report('worker-1', original, evidence + '\nHQ-Outcome: ' + json.dumps({
            'status': 'incomplete', 'error': 'target_unreachable', 'completed': [],
            'pending': ['Verify target proof'], 'effects': 'none',
        }))
        advice = {'actual_blocker': evidence, 'blocker_kind': 'capability_or_routing_gap', 'supporting_evidence': [evidence],
                  'owner_free_path': True, 'next_action': 'routine_repair', 'action_detail': 'Use the alternate worker to verify proof.',
                  'capability_needed': 'unseen:capability', 'policy_permits': True, 'owner_needed': False, 'confidence': 0.8}
        first = {'status': 200, 'model': advisor.ROUTES[0]['model'], 'content': json.dumps(advice)}
        second = {**first, 'content': json.dumps({**advice, 'route_id': 'worker-2', 'capability_needed': 'ssh:fixture:root'})}
        with patch.object(advisor, 'ask', side_effect=[first, second]) as model:
            hub.run_once()
            hub.run_once()
        self.assertEqual(model.call_count, 2)
        self.assertEqual(len(self.asana_assignments(gid)), 2)
        self.assertEqual(asana.tasks[gid]['section'], 'Running')
        self.assertIsNone(self.claim('worker-1').get('assignment'))
        continued = self.claim('worker-2')
        body = self.get(continued['assignment']['id'])['assignment']
        self.assertEqual(body['previous_assignment_id'], original['assignment']['id'])
        self.assertIn('worker:worker-2', body['requirements'])
        self.assertIn('Pending: ["Verify target proof"]', body['brief'])
        report('worker-2', continued, 'Result verified.\nHQ-Outcome: {"status":"success"}')
        hub.run_once()
        self.assertEqual(asana.tasks[gid]['section'], 'Done')
        self.assertEqual(len(self.asana_assignments(gid)), 2)

    def test_asana_start_time_becomes_not_before(self):
        gid = uuid.uuid4().hex[:10]
        asana = FakeAsana()
        asana.add(gid, 'Later', 'Run tomorrow.', start_on='2030-01-02')
        asana.owner_move(gid, 'Ready')
        self.adapter(asana).run_once()
        assignment = self.get(self.asana_assignments(gid)[0]['id'])['assignment']
        import datetime as dt
        stored = dt.datetime.fromisoformat(assignment['not_before'].replace(' ', 'T') + ':00')
        self.assertEqual(stored, dt.datetime(2030, 1, 2, 0, 0, tzinfo=dt.timezone.utc), '00:00 UTC (default timezone)')
        self.assertIsNone(self.claim('worker-1').get('assignment'), 'not dispatched before not_before')


if __name__ == '__main__':
    unittest.main()
