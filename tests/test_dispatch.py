"""Dispatcher tests. No agent CLI is ever launched: _run and preflight are mocked."""
import json
import os
from pathlib import Path
import subprocess
import signal
import threading
import time
import unittest
from unittest.mock import patch

from aihub import dispatch


class PureTests(unittest.TestCase):
    def test_every_task_launches_in_normal_execution_never_plan_or_read_only(self):
        codex = dispatch.command('codex', 'P', Path('/r'), '/tmp/m')
        self.assertEqual(codex[codex.index('-s') + 1], 'workspace-write')
        claude = dispatch.command('claude', 'P', Path('/r'), None)
        self.assertEqual(claude[claude.index('--permission-mode') + 1], 'acceptEdits')
        self.assertFalse({'--dangerously-bypass-approvals-and-sandbox', 'bypassPermissions'} & set(codex + claude))
        self.assertIn('Analysis scope', dispatch.rules(False)[0])  # scope text stays; the launch mode does not follow it

    def test_trusted_worker_runs_without_agent_sandbox(self):
        claude = dispatch.command('claude', 'P', Path('/r'), None, shell=True, extra_dirs=['/w'])
        self.assertEqual(claude[claude.index('--permission-mode') + 1], 'bypassPermissions')
        self.assertEqual(claude[claude.index('--add-dir') + 1], '/w')
        self.assertFalse({'--allowedTools', '--disallowedTools'} & set(claude))
        codex = dispatch.command('codex', 'P', Path('/r'), '/m', shell=True)
        self.assertEqual(codex[codex.index('-s') + 1], 'danger-full-access')
        self.assertNotIn('--allowedTools', dispatch.command('claude', 'P', Path('/r'), None))

    def test_web_access_is_explicit_and_brief_can_opt_out(self):
        self.assertNotIn('--search', dispatch.command('codex', 'P', Path('/r'), '/m'))
        self.assertNotIn('--allowedTools', dispatch.command('claude', 'P', Path('/r'), None))
        rw = dispatch.command('codex', 'P', Path('/r'), '/m', web=True)
        self.assertLess(rw.index('--search'), rw.index('exec'))  # top-level flag, not an exec option
        self.assertIn('sandbox_workspace_write.network_access=true', rw)
        # trusted Worker write runs bypass permissions with no allow/deny lists; sandboxed writes list web tools.
        full = dispatch.command('claude', 'P', Path('/r'), None, shell=True, web=True)
        self.assertIn('bypassPermissions', full)
        self.assertNotIn('--allowedTools', full)
        self.assertNotIn('--disallowedTools', full)
        claude = dispatch.command('claude', 'P', Path('/r'), None, web=True)
        self.assertEqual(claude[claude.index('--allowedTools') + 1:], ['WebSearch', 'WebFetch'])
        self.assertTrue(dispatch.brief_web('Goal\nHQ-Access: read-only'))
        self.assertFalse(dispatch.brief_web('Goal\nHQ-Web: off'))
        self.assertTrue(dispatch.brief_web('HQ-Web: on'))

    def test_api_keys_are_stripped_from_child_environment(self):
        with patch.dict(os.environ, {key: 'secret' for key in dispatch.API_ENV}):
            self.assertFalse(set(dispatch.child_env()) & set(dispatch.API_ENV))

    def test_usage_metrics(self):
        out = json.dumps({'result': 'x', 'usage': {'input_tokens': 5, 'output_tokens': 7}, 'num_turns': 2})
        self.assertEqual(dispatch.parse_usage('claude', out), {'input_tokens': 5, 'output_tokens': 7, 'num_turns': 2})
        self.assertEqual(dispatch.parse_usage('claude', 'not json'), {})
        self.assertEqual(dispatch.parse_usage('codex', '', 'tokens used\n12,345\n'), {'total_tokens': 12345})
        self.assertEqual(dispatch.metrics('codex', '', '', 'abc', time.monotonic())['prompt_bytes'], 3)

    def test_claude_result_must_be_text(self):
        for payload in ('{"result":123}', '{"result":{}}', '{"result":null}'):
            with self.subTest(payload=payload):
                self.assertEqual(dispatch.parse_result('claude', 0, False, payload, payload, None),
                                 ('failed', None, 'Could not parse Claude Code JSON output.'))

    def test_worker_can_keep_full_claude_report(self):
        report = 'x' * dispatch.SUMMARY_LIMIT + '\nHQ-Review: observed risk'
        payload = json.dumps({'result': report})
        args = ('claude', 0, False, payload, payload, None)
        self.assertEqual(dispatch.parse_result(*args)[1], report[:dispatch.SUMMARY_LIMIT])
        self.assertEqual(dispatch.parse_result(*args, summary_limit=None)[1], report)

    def test_parse_results(self):
        ok = json.dumps({'result': 'did it', 'is_error': False})
        self.assertEqual(dispatch.parse_result('claude', 0, False, ok, ok, None), ('completed', 'did it', None))
        bad = json.dumps({'result': 'quota', 'is_error': True})
        self.assertEqual(dispatch.parse_result('claude', 1, False, bad, bad, None)[::2], ('failed', 'quota'))
        self.assertEqual(dispatch.parse_result('claude', 0, False, 'not json', 'not json', None)[0], 'failed')
        self.assertEqual(dispatch.parse_result('codex', 0, False, '', 'log', ' final ')[:2], ('completed', 'final'))
        self.assertEqual(dispatch.parse_result('codex', 2, False, '', 'boom', None)[::2], ('failed', 'boom'))
        self.assertEqual(dispatch.parse_result('codex', -9, True, '', '', None)[0], 'failed')

    def test_interrupt_kills_and_reaps_the_child_process_group(self):
        started = []
        popen = subprocess.Popen
        def spy(*args, **kwargs):
            started.append(popen(*args, **kwargs))
            return started[-1]
        timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT))
        begin = time.monotonic()
        with patch('aihub.dispatch.subprocess.Popen', spy):
            timer.start()
            try:
                with self.assertRaises(KeyboardInterrupt):
                    dispatch._run(['sleep', '30'], '/tmp', os.environ.copy(), 60)
            finally:
                timer.cancel()
        self.assertLess(time.monotonic() - begin, 10)  # killed, not waited out
        self.assertIsNotNone(started[0].returncode)  # reaped
        with self.assertRaises(ProcessLookupError):
            os.killpg(started[0].pid, 0)

    def test_preflight_requires_subscription_login(self):
        with patch('aihub.dispatch._capture', return_value='{"authMethod": "api_key"}'):
            with self.assertRaises(dispatch.Error):
                dispatch.preflight('claude')
        with patch('aihub.dispatch._capture', return_value='Logged in using an API key'):
            with self.assertRaises(dispatch.Error):
                dispatch.preflight('codex')
        with patch('aihub.dispatch._capture', return_value='{"authMethod": "claude.ai"}'):
            dispatch.preflight('claude')
        with patch('aihub.dispatch._capture', return_value='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}'):
            dispatch.preflight('claude')  # long-lived subscription token from `claude setup-token`
        for rejected in ('{"loggedIn": false, "authMethod": "claude.ai"}',
                         '{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "bedrock"}', '[]'):
            with patch('aihub.dispatch._capture', return_value=rejected):
                with self.assertRaises(dispatch.Error):
                    dispatch.preflight('claude')
        with patch('aihub.dispatch._capture', return_value='Logged in using ChatGPT'):
            dispatch.preflight('codex')

class ResourceLineTests(unittest.TestCase):
    def test_line_splits_phases_and_marks_unknowns(self):
        from aihub import resource
        line = resource.resource_line({'wall_seconds': 30, 'agent_seconds': 25, 'admin_pre_seconds': 2,
                                       'admin_post_seconds': 3, 'output_tokens': 10, 'prompt_bytes': 100,
                                       'brief_bytes': 40, 'autoload_bytes': 500}, {'requests': 4, 'reads': 3, 'writes': 1, 'cache_hits': 2})
        for text in ('execution 25s + admin 5s', 'out 10', 'in ?', 'cost not reported', 'worker prompt 100 B (brief 40 B, wrapper text 60 B)',
                     '4 requests (3 read, 1 write, 2 cache hits)'):
            self.assertIn(text, line)
        self.assertNotIn('500 B', line)
        self.assertIn('no in/out/cache split', resource.resource_line({'total_tokens': 5}))


if __name__ == '__main__':
    unittest.main()


class AccessModeTests(unittest.TestCase):
    def test_read_only_rules_allow_own_report_delivery(self):
        from aihub import dispatch
        text = dispatch.rules(False)[0]
        self.assertIn('leave the inspected source and production unchanged', text)
        self.assertIn('The wrapper publishes your report', ' '.join(dispatch.rules(False)))

    def test_outcome_guidance_requires_actual_impediment(self):
        from aihub import dispatch
        for write in (True, False):
            prompt = ' '.join(dispatch.rules(write))
            self.assertIn('remaining scope alone is not an impediment', prompt)
            self.assertIn('concrete evidenced cause', prompt)
            self.assertIn('do not invent a cause', prompt)
            self.assertIn('"owner_action"', prompt)
