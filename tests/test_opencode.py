"""OpenCode provider: command, event parsing, private-file hiding, routing eligibility. No CLI or network is used."""
import importlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

dispatch = importlib.import_module('aihub.dispatch')
opencode = importlib.import_module('aihub.opencode')

WORKER_A = {'worker_key': 'worker-1', 'capabilities': ['repo:example', 'git-worktree', 'cli:opencode']}
WORKER_B = {'worker_key': 'worker-2', 'capabilities': ['repo:example', 'git-worktree']}
EVENTS = '\n'.join(json.dumps(e) for e in (
    {'type': 'step_start', 'part': {}},
    {'type': 'text', 'part': {'text': 'Reading.'}},
    {'type': 'tool_use', 'part': {'tool': 'read'}},
    {'type': 'step_finish', 'part': {'cost': 0.001, 'tokens': {'total': 100, 'input': 80, 'output': 20}}},
    {'type': 'text', 'part': {'text': 'Fixed add().\nHQ-Outcome: {"status":"success"}'}},
    {'type': 'step_finish', 'part': {'cost': 0.0005, 'tokens': {'total': 50, 'input': 40, 'output': 10}}}))


class ProviderTests(unittest.TestCase):
    def test_command_is_noninteractive_json_with_the_pinned_model(self):
        cmd = dispatch.command('opencode', 'P', Path('/r'), None, shell=True, web=True, extra_dirs=['/w'])
        self.assertEqual(cmd[:4], ['opencode', 'run', '--format', 'json'])
        self.assertEqual(cmd[cmd.index('-m') + 1], 'openrouter/' + opencode.DEFAULT_MODEL)
        cmd = dispatch.command('opencode', 'P', Path('/r'), None, model='google/gemini-3.5-flash-lite')
        self.assertEqual(cmd[cmd.index('-m') + 1], 'openrouter/google/gemini-3.5-flash-lite')
        self.assertEqual(cmd[-1], 'P')
        self.assertEqual(opencode.config(opencode.DEFAULT_MODEL)['permission']['webfetch'], 'deny')
        self.assertEqual(opencode.config(opencode.DEFAULT_MODEL, web=True)['permission']['webfetch'], 'allow')

    def test_parse_result_and_usage(self):
        status, summary, error = dispatch.parse_result('opencode', 0, False, EVENTS, EVENTS, None)
        self.assertEqual((status, error), ('completed', None))
        self.assertTrue(summary.startswith('Fixed add()'))
        usage = dispatch.parse_usage('opencode', EVENTS)
        self.assertEqual((usage['steps'], usage['tool_calls'], usage['total_tokens'], usage['cost_usd']), (2, 1, 150, 0.0015))
        error_event = json.dumps({'type': 'error', 'error': {'name': 'APIError', 'data': {'message': 'boom'}}})
        self.assertEqual(dispatch.parse_result('opencode', 1, False, error_event, error_event, None)[::2], ('failed', 'boom'))
        self.assertEqual(dispatch.parse_result('opencode', 0, False, '', '', None)[0], 'failed')

    def test_environment_carries_no_worker_or_github_token(self):
        env = opencode.env({'PATH': '/bin', 'HOME': '/h', 'HQ_WORKER_TOKEN': 't', 'GH_TOKEN': 'g', 'ANTHROPIC_API_KEY': 'a'}, 'k')
        self.assertEqual(set(env) - {'PATH', 'HOME'}, {'OPENROUTER_API_KEY', 'OPENCODE_CONFIG_CONTENT', 'OPENCODE_DISABLE_AUTOUPDATE'})

    def test_budget_reserve(self):
        self.assertIsNotNone(opencode.budget_error({'limit': 5, 'usage': 4.6}, 'deepseek/deepseek-v4-flash'))
        self.assertIsNone(opencode.budget_error({'limit': 5, 'usage': 1}, 'deepseek/deepseek-v4-flash'))
        self.assertIsNone(opencode.budget_error({'limit': None, 'usage': 99}, 'deepseek/deepseek-v4-flash'))
        low = {'limit': 5, 'usage': 4.9}
        self.assertIsNotNone(opencode.budget_error(low, 'deepseek/deepseek-v4-flash'))
        for free_or_byok in (opencode.DEFAULT_MODEL, 'google/gemini-3.5-flash-lite'):
            self.assertIsNone(opencode.budget_error(low, free_or_byok))

    def test_model_selection_and_bounded_free_fallback(self):
        self.assertEqual(opencode.select_model('x', {}), opencode.DEFAULT_MODEL)
        self.assertEqual(opencode.select_model('Fix.\nHQ-Model: openrouter/deepseek/deepseek-v4-flash', {}), 'deepseek/deepseek-v4-flash')
        self.assertEqual(opencode.select_model('x', {'HQ_OPENCODE_MODEL': 'z-ai/glm-5.3:free'}), 'z-ai/glm-5.3:free')
        self.assertEqual(opencode.select_model('HQ-Model: bad model!', {}), opencode.DEFAULT_MODEL)
        free = opencode.config(opencode.DEFAULT_MODEL)['provider']['openrouter']['models'][opencode.DEFAULT_MODEL]['options']
        self.assertTrue(free['models'] and all(m.endswith(':free') for m in free['models']))
        self.assertEqual(opencode.fallbacks('deepseek/deepseek-v4-flash', {}), [])  # no silent paid fallback or substitution
        self.assertEqual(opencode.fallbacks(opencode.DEFAULT_MODEL, {'HQ_OPENCODE_FALLBACKS': ''}), [])
        byok = opencode.config('google/gemini-3.5-flash-lite')['provider']['openrouter']['models']['google/gemini-3.5-flash-lite']
        self.assertEqual(byok['options']['provider']['only'], ['google-ai-studio'])


class HidingTests(unittest.TestCase):
    def test_private_paths_are_hidden_without_a_committable_deletion_and_restored(self):
        for path in ('aihub/dispatch.py', 'tests/test_x.py', 'config/job_intel_profile.json', 'aihub/sample_digest.py',
                     'contexts/a.md', 'README.md', 'config/worker-grants.json', 'deploy/x.sh'):
            self.assertEqual(opencode.exposed(path), path in ('aihub/dispatch.py', 'tests/test_x.py', 'README.md', 'aihub/sample_digest.py', 'deploy/x.sh'), path)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = lambda *a, cwd=None: subprocess.run(['git', *a], cwd=cwd or root, check=True, capture_output=True, text=True).stdout.strip()
            git('init', '-q')
            for rel in ('aihub/a.py', 'config/job_intel_profile.json', 'config/worker-grants.json'):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text('x')
            git('add', '-A')
            git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'i')
            hidden = opencode.hide_private(git, root)
            self.assertEqual(sorted(hidden), ['config/job_intel_profile.json', 'config/worker-grants.json'])
            self.assertFalse((root / 'config/job_intel_profile.json').exists())
            self.assertEqual(git('status', '--porcelain'), '')
            opencode.restore_private(git, root, hidden)
            self.assertTrue((root / 'config/job_intel_profile.json').exists())
            self.assertEqual(git('status', '--porcelain'), '')


class RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.asana_adapter = importlib.import_module('aihub.asana_adapter')
        except ImportError:
            raise unittest.SkipTest('aihub.asana_adapter cannot be imported (missing dependencies)')

    def setUp(self):
        self.hub = Mock()
        self.workers = [WORKER_A, WORKER_B]
        self.hub.call.side_effect = lambda m, p, b=None: (200, {'workers': self.workers})
        self.adapter = self.asana_adapter.Adapter(Mock(), self.hub, {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z',
                                                   'defaults': {'providers': ['claude', 'codex', 'opencode'], 'access': 'workspace-write',
                                                                'requirements': ['repo:example', 'git-worktree'], 'timeout_seconds': 3600}})

    def route(self, notes, name='Task'):
        return self.adapter.routing({'name': name, 'notes': notes}, {'approvals': {}})

    def test_simple_coding_task_goes_to_opencode_with_premium_fallback(self):
        for notes in ('Add a helper.\nHQ-Complexity: simple', 'Rotate credentials docs.\nHQ-Complexity: simple\nHQ-Deploy: x'):
            route = self.route(notes)
            self.assertEqual(route['providers'], ['opencode', 'claude', 'codex'], notes)
            self.assertNotIn('cli:opencode', route['requirements'])

    def test_protected_pinned_and_complex_tasks_keep_their_routes(self):
        for notes in ('Fix a bug.\nHQ-Agent: claude', 'Fix a bug.\nHQ-Agent: codex', 'Fix a bug.\nHQ-Agent: claude\nHQ-Agent-Strict: true',
                      'Fix a bug.\nHQ-Complexity: standard', 'Fix a bug.\nHQ-Job: selftest.echo', 'Design a new architecture.'):
            route = self.route(notes)
            self.assertNotIn('opencode', route['providers'], notes)
            self.assertNotIn('cli:opencode', route['requirements'], notes)

    def test_no_worker_offering_opencode_leaves_the_premium_route(self):
        self.workers = [WORKER_B]
        route = self.route('Fix a bug.\nHQ-Complexity: simple')
        self.assertEqual((route['providers'], 'cli:opencode' in route['requirements']), (['claude', 'codex'], False))

    def test_explicit_opencode_pin_is_never_substituted(self):
        notes = 'Fix a small parser bug.\nHQ-Agent: opencode'
        for extra in ('', '\nHQ-Agent-Strict: true', '\nHQ-Complexity: standard'):
            route = self.route(notes + extra)
            self.assertEqual(route['providers'], ['opencode'], extra)
            self.assertIn('cli:opencode', route['requirements'])
        # Regression (CWI task 863): safety wording, deployment, extra capabilities no longer reject an explicit pin.
        route = self.route('Update the credentials safety notes and deploy.\nHQ-Agent: opencode\nHQ-Complexity: standard\n'
                           'HQ-Requires: api:n8n\nHQ-Deploy: x\nHQ-Web: on')
        self.assertEqual(route['providers'], ['opencode'])
        self.workers = [WORKER_B]  # no listed worker offers it: still pinned, waits for cli:opencode (never another agent)
        self.assertEqual(self.route(notes)['providers'], ['opencode'])

    def test_worker_pin_with_opencode(self):
        self.workers = [WORKER_A]
        route = self.route('Fix a parser bug.\nHQ-Agent: opencode\nHQ-Worker: worker-1')
        self.assertEqual(route['providers'], ['opencode'])
        self.assertIn('worker:worker-1', route['requirements'])


class ParseTests(unittest.TestCase):
    def test_error_event_returns_its_message(self):
        text, usage, error = opencode.parse(
            json.dumps({'type': 'error', 'error': {'name': 'APIError', 'data': {'message': 'boom'}}}))
        self.assertEqual(error, 'boom')
        self.assertEqual(text, '')
        self.assertEqual(usage['steps'], 0)

    def test_error_event_falls_back_to_error_name_when_no_message(self):
        text, usage, error = opencode.parse(
            json.dumps({'type': 'error', 'error': {'name': 'RateLimited'}}))
        self.assertEqual(error, 'RateLimited')

    def test_non_json_lines_are_ignored(self):
        text, usage, error = opencode.parse(
            'not json\n{also not}\n')
        self.assertEqual((text, usage['steps'], error), ('', 0, None))

    def test_non_object_json_lines_are_ignored(self):
        text, usage, error = opencode.parse(
            json.dumps([1, 2]) + '\n' + json.dumps('hello') + '\n' + json.dumps(42) + '\n' + json.dumps(None) + '\n')
        self.assertEqual((text, usage['steps'], error), ('', 0, None))

    def test_non_object_lines_mixed_with_valid_text_event(self):
        lines = [
            json.dumps([1, 2]),
            json.dumps({'type': 'text', 'part': {'text': 'hello'}}),
            json.dumps(42),
        ]
        text, usage, error = opencode.parse('\n'.join(lines))
        self.assertEqual(text, 'hello')

    def test_blank_lines_are_ignored(self):
        text, usage, error = opencode.parse('\n\n')
        self.assertEqual((text, usage['steps'], error), ('', 0, None))

    def test_usage_totals_over_two_step_finish_events(self):
        events = '\n'.join(json.dumps(e) for e in (
            {'type': 'step_finish', 'part': {'cost': 0.001, 'tokens': {'total': 100, 'input': 80, 'output': 20}}},
            {'type': 'tool_use', 'part': {'tool': 'read'}},
            {'type': 'step_finish', 'part': {'cost': 0.0005, 'tokens': {'total': 50, 'input': 40, 'output': 10}}},
        ))
        text, usage, error = opencode.parse(events)
        self.assertEqual(usage['steps'], 2)
        self.assertEqual(usage['tool_calls'], 1)
        self.assertEqual(usage['total_tokens'], 150)
        self.assertEqual(usage['input_tokens'], 120)
        self.assertEqual(usage['output_tokens'], 30)
        self.assertEqual(usage['cost_usd'], 0.0015)


if __name__ == '__main__':
    unittest.main()