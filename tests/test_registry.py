""": static registry, HQ-Job routing and the common job result (no database, no agent)."""
import base64
import json
import subprocess
import shutil
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from aihub import asana_adapter, dispatch, registry, worker_client


class RegistryTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('php'), 'PHP CLI is unavailable')
    def test_coordinator_claim_and_python_routing_agree_on_sudo_scope(self):
        from pathlib import Path
        path = str(Path(__file__).resolve().parents[1] / 'api/src/worker.php')
        cases = [
            ('sudo:worker-1:root:apt', ['sudo:worker-1:root']),
            ('sudo:worker-1:root', ['sudo:worker-1:root:apt']),
            ('sudo:other:root:apt', ['sudo:worker-1:root']),
            ('sudo:worker-1:root:apt', ['sudo:worker-1:root:hq-root']),
            ('sudo:worker-1:root:apt', ['sudo:worker-1:root:apt']),
        ]
        script = ('require ' + json.dumps(path) + '; $cases=json_decode($argv[1],true); '
                  'echo json_encode(array_map(fn($c)=>wcapability_satisfied($c[0],$c[1]),$cases));')
        result = subprocess.run(['php', '-r', script, json.dumps(cases)],
                                capture_output=True, text=True, check=True)
        expected = [True, False, False, False, True]
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual([registry.capability_satisfied(*case) for case in cases], expected)

    def test_typed_requirements_and_legacy_fallback_do_not_invent_access(self):
        for old, new in (('github-api', 'api:github'), ('github-api', 'api:github'),
                         ('github-api', 'api:github')):
            for label in (old, new):
                advertised = registry.advertised_capabilities([label])
                self.assertIn(old, advertised)
                self.assertIn(new, advertised)
                self.assertNotIn('jira:write', advertised)
        self.assertNotIn('api:github', registry.advertised_capabilities(['os:linux']))
        self.assertNotIn('sudo:host-a:alex', registry.advertised_capabilities(['ssh:host-a:alex']))
        scoped = registry.advertised_capabilities(['sudo:worker-1:root:apt'])
        self.assertNotIn('sudo:worker-1:root', scoped)

    def test_worker_respects_explicit_sudo_configuration_without_hidden_rewriting(self):
        worker = self.worker()
        worker.capabilities = ['sudo:worker-1:root', 'github-api']
        labels = worker.detected_capabilities()
        self.assertIn('sudo:worker-1:root', labels)
        self.assertNotIn('sudo:worker-1:root:hq-root', labels)
        self.assertIn('api:github', labels)
        self.assertIn('github-api', labels)
        self.assertTrue(registry.capability_satisfied('sudo:worker-1:root:apt', labels))
        self.assertFalse(registry.capability_satisfied('sudo:worker-1:root', ['sudo:worker-1:root:apt']))
        worker.registry['jobs']['selftest.echo']['requires'] = [
            f'runtime:python:{sys.version_info.major}.{sys.version_info.minor}']
        self.assertIn('job:selftest.echo', worker.detected_capabilities())

    def setUp(self):
        self.registry = registry.load()
        self.adapter = asana_adapter.Adapter(Mock(), Mock(), {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z'})
        self.route = lambda notes: self.adapter.routing({'notes': notes}, {'approvals': {}})  # noqa: E731

    def test_job_routing_adds_labels_and_leaves_plain_tasks_unchanged(self):
        plain = self.route('')
        job = self.route('HQ-Job: selftest.echo')
        self.assertEqual(job['requirements'], plain['requirements'] + ['job:selftest.echo', 'executor:python'])
        self.assertEqual((job['providers'], job['access']), (plain['providers'], plain['access']))
        self.assertEqual(self.route('HQ-Executor: python')['requirements'][-1], 'executor:python')
        self.assertEqual(self.route('HQ-Worker: worker-2\nHQ-Job: selftest.echo')['requirements'], plain['requirements'] + ['worker:worker-2', 'job:selftest.echo', 'executor:python'])
        with self.assertRaises(asana_adapter.ConfigError):
            self.route('HQ-Worker: worker-2')  # no AI provider on the Mac mini
        for notes in ['HQ-Job: nope', 'HQ-Job: selftest.echo\nHQ-Executor: claude', 'HQ-Executor: gemini']:
            with self.subTest(notes=notes), self.assertRaises(asana_adapter.ConfigError):
                self.route(notes)

    def test_result_normalisation_never_invents_completion(self):
        self.assertEqual(registry.normalize_result({'status': 'complete', 'summary': 's'})['status'], 'complete')
        for bad in (None, 'x', {'status': 'done'}, {}):
            self.assertEqual(registry.normalize_result(bad)['status'], 'incomplete')

    def worker(self, run=None):
        with tempfile.TemporaryDirectory() as tmp:
            return worker_client.Worker(Mock(), tmp, tmp, ['os:linux'], ['claude'], run=run)

    def claim_job(self, worker):
        assignment = {'id': 5, 'task_id': 6, 'brief': 'x\nHQ-Job: selftest.echo\n', 'access': 'workspace-write',
                      'timeout_seconds': 60}
        return worker.execute({'assignment': assignment, 'provider': 'claude', 'attempt_id': 7, 'fencing_token': 't'})

    def test_web_capabilities_are_default_and_hq_web_is_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            on = worker_client.Worker(Mock(), tmp, tmp, ['os:linux'], ['claude']).detected_capabilities()
            off = worker_client.Worker(Mock(), tmp, tmp, ['os:linux'], ['claude'], web=False).detected_capabilities()
        self.assertTrue({'web:search', 'web:fetch'} <= set(on))
        self.assertFalse({'web:search', 'web:fetch'} & set(off))
        self.route('HQ-Web: off')
        self.route('HQ-Web: on')
        with self.assertRaises(asana_adapter.ConfigError):
            self.route('HQ-Web: maybe')

    def test_github_token_file_offers_api_github_only_when_non_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / 'github-token'
            caps = lambda path: worker_client.Worker(Mock(), tmp, tmp, ['os:linux'], ['claude'],
                                                     github_token_file=path).detected_capabilities()
            self.assertNotIn('api:github', caps(None))
            self.assertNotIn('api:github', caps(token))  # missing file
            token.write_text('\n')
            self.assertNotIn('api:github', caps(token))  # empty placeholder
            token.write_text('github_pat_test\n')
            self.assertIn('api:github', caps(token))

    def test_openrouter_key_file_offers_api_openrouter_only_when_non_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / 'openrouter-key'
            worker = lambda path: worker_client.Worker(Mock(), tmp, tmp, ['os:linux'], ['claude'], openrouter_key_file=path)
            self.assertNotIn('api:openrouter', worker(key).detected_capabilities())  # missing file
            key.write_text('\n')
            self.assertNotIn('api:openrouter', worker(key).detected_capabilities())  # empty placeholder
            key.write_text('sk-or-test\n')
            self.assertIn('api:openrouter', worker(key).detected_capabilities())
            self.assertEqual(worker(key).openrouter_key(), 'sk-or-test')

    def test_worker_offers_and_runs_the_script_job(self):
        worker = self.worker(run=dispatch._run)
        self.assertIn('job:selftest.echo', worker.detected_capabilities())
        entry = self.claim_job(worker)
        self.assertEqual(entry['body']['outcome'], 'completed')
        result = json.loads(base64.b64decode(next(a for a in entry['artifacts'] if a['name'] == 'result.json')['content_base64']))
        self.assertEqual((result['status'], result['cost_class'], result['job']), ('complete', 'script', 'selftest.echo'))

    def test_failing_or_garbled_job_is_not_complete(self):
        for output in [(0, '', 'not json\n', False), (1, 'boom', '', False)]:
            entry = self.claim_job(self.worker(run=lambda *a, _o=output, **k: _o))
            self.assertEqual(entry['body']['outcome'], 'failed')

    def test_worker_without_the_requirements_does_not_start_the_job(self):
        worker = self.worker()
        worker.registry['jobs']['selftest.echo']['requires'] = ['os:darwin']
        self.assertEqual(self.claim_job(worker)['body']['outcome'], 'not_started')


if __name__ == '__main__':
    unittest.main()
