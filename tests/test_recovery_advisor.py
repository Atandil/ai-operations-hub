"""Recovery Advisor pilot at the actual escalation boundary: Adapter.sync with a faked Coordinator and model."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from aihub import asana_adapter
from aihub.asana import advisor

QUOTE = 'rate limit exceeded, retry-after 90'


def advice(**over):
    base = {'actual_blocker': 'Provider rate limit.', 'blocker_kind': 'transient', 'supporting_evidence': [QUOTE],
            'owner_free_path': True, 'next_action': 'wait_and_retry', 'action_detail': 'Retry after the limit resets.',
            'capability_needed': None, 'policy_permits': True, 'owner_needed': False, 'exact_owner_prerequisite': None,
            'hub_change_proposal': 'None needed.', 'confidence': 0.8}
    return {**base, **over}


def reply(content):
    return {'status': 200, 'model': 'particle-ai/particle-1:free', 'content': json.dumps(content),
            'usage': {'total_tokens': 900, 'cost': 0}, 'latency_s': 2.0}


class AdvisorBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = Path(self.tmp.name) / 'j.jsonl'
        token = Path(self.tmp.name) / 'tok'
        token.write_text('x')
        cfg = {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z',
               'recovery_advisor': {'enabled': True, 'journal': str(self.journal), 'url': 'http://relay.invalid/x',
                                    'token_file': str(token), 'stop_file': str(Path(self.tmp.name) / 'off')}}
        self.asana, self.hub = Mock(), Mock()
        self.asana.task.return_value = {"notes": "Original scope"}
        self.adapter = asana_adapter.Adapter(self.asana, self.hub, cfg)
        self.adapter.sections = {'ready': 'r', 'running': 'run', 'review': 'v', 'failed': 'f', 'done': 'd'}
        self.adapter.review = Mock()
        self.created, self.stories = [], []
        self.key = 'asana:t:ready:s1'

        def call(method, path, body=None):
            if method == 'POST':
                self.created.append(body)
                return 201, {'assignment_id': 100 + len(self.created)}
            if path == '/v1/workers':
                return 200, {'workers': [{'worker_key': 'worker-1', 'capabilities': ['repo:x']},
                                         {'worker_key': 'mac', 'capabilities': ['repo:x', 'api:github']}]}
            last = self.created[-1] if self.created else {'request_key': self.key, 'brief': 'Original scope'}
            return 200, {'assignment': {'request_key': last['request_key'], 'task_id': 5, 'brief': last['brief'],
                                        'providers': ['codex', 'claude'], 'requirements': ['repo:x'],
                                        'access': 'workspace-write', 'timeout_seconds': 3600},
                         'attempts': [{'worker': 'worker-1', 'provider': 'codex', 'exit_code': 0, 'status': 'completed'}]}
        self.hub.call.side_effect = call

    def run_attempt(self, aid, report, state='completed', model=None):
        self.adapter.__dict__.pop('_artifact_cache', None)
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, report.encode())})
        self.asana.move.reset_mock()
        with patch.object(advisor, 'ask', model or Mock(side_effect=AssertionError('no call expected'))):
            self.adapter.sync('t', 'running', self.stories, {'id': aid, 'state': state})

    @staticmethod
    def report(error='rate limit', completed=(), effects='none', **more):
        return f'{QUOTE}\nHQ-Outcome: ' + json.dumps({'status': 'incomplete', 'error': error, 'completed': list(completed),
                                                      'pending': ['rest'], 'effects': effects, **more})

    def extra(self):
        return ' '.join(self.adapter.review.call_args.args[4])

    def test_no_call_for_success_or_normal_continuation(self):
        self.run_attempt(1, 'ok\nHQ-Outcome: {"status":"success"}')
        self.asana.move.assert_called_once_with('t', 'd')
        self.run_attempt(2, self.report(completed=['s1']))  # progress: the ordinary continuation
        self.assertEqual(self.created[-1]['request_key'], self.key + '-c2')
        self.assertFalse(self.journal.exists())

    def test_advisor_case_includes_current_scope(self):
        self.asana.task.return_value = {'notes': 'Public delivery is authorised.'}
        model = Mock(return_value=reply(advice()))
        self.run_attempt(1, self.report(), model=model)
        self.assertIn('Public delivery is authorised.', model.call_args.args[3])

    def test_comment_amendment_keeps_current_description_in_advisor_case(self):
        self.adapter.config['owner_gid'] = 'owner'
        self.asana.task.return_value = {'notes': 'Original scope'}
        self.hub.call.side_effect = None
        self.hub.call.return_value = (200, {'assignment': {'request_key': self.key, 'task_id': 5,
            'brief': 'Original scope\nscope snapshot taken 2026-11-30T15:00:00Z',
            'providers': ['codex'], 'requirements': [], 'access': 'workspace-write', 'timeout_seconds': 3600},
            'attempts': [], 'workers': []})
        self.stories = [{'resource_subtype': 'comment_added', 'created_at': '2026-11-30T15:01:00Z',
                         'created_by': {'gid': 'owner'}, 'text': 'Public delivery is authorised.'}]
        model = Mock(return_value=reply(advice()))
        self.run_attempt(1, self.report(), model=model)
        case = model.call_args.args[3]
        self.assertIn('Original scope', case)
        self.assertIn('Public delivery is authorised.', case)

    def test_one_deduplicated_call_and_one_validated_recovery(self):
        model = Mock(return_value=reply(advice()))
        self.run_attempt(1, self.report(), model=model)
        self.assertEqual(model.call_count, 1)
        self.asana.move.assert_not_called()  # stays Running for the recovery attempt
        body = self.created[-1]
        self.assertEqual(body['request_key'], self.key + '-a1')
        self.assertEqual(body['previous_assignment_id'], 1)
        self.assertEqual(body['not_before'] and 'T' in body['not_before'], True)  # existing not_before scheduling
        self.assertIn('This is the only recovery attempt', body['brief'])
        self.assertNotIn('delay_s', body)
        self.assertIn('Recovery attempt queued once', self.extra())
        self.stories.clear()
        self.run_attempt(1, self.report(), model=model)  # replay after a crash: same body, no second call
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.created[-1], self.created[0])
        # The recovery attempt fails too: no new call, ordinary Review, outcome recorded once.
        self.run_attempt(101, self.report(completed=['x']), model=model)
        self.assertEqual(model.call_count, 1)
        self.asana.move.assert_called_once_with('t', 'v')
        self.assertIn('already consulted', self.extra())
        data = advisor.summary(advisor.Journal(self.journal))
        self.assertEqual((data['counted'], data['recovery_launched'], data['delayed'], data['recovery_review_or_failed']),
                         (1, 1, 1, 1))

    def test_recovery_success_is_recorded_as_owner_free(self):
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(advice())))
        self.run_attempt(101, 'ok\nHQ-Outcome: {"status":"success"}')
        self.assertEqual(advisor.summary(advisor.Journal(self.journal))['owner_free_done'], 1)

    def test_different_route_uses_existing_requirements_machinery(self):
        item = advice(blocker_kind='capability_or_routing_gap', next_action='reroute_other_worker',
                      capability_needed='api:github', action_detail='Run the CI readback on the host with api:github.')
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(item)))
        self.assertIn('api:github', self.created[-1]['requirements'])
        self.assertNotIn('not_before', self.created[-1])

    def test_copilot_preferred_then_one_free_fallback(self):
        self.adapter.config['recovery_advisor']['copilot_cmd'] = ['ssh', 'x']
        terra = {**reply(advice()), 'model': 'gpt-6.1-terra'}
        free = Mock(side_effect=AssertionError('no free call expected'))
        with patch.object(advisor, 'ask_copilot', Mock(return_value=terra)):
            self.run_attempt(1, self.report(), model=free)
        self.assertEqual(self.journal_cases()[0]['model'], 'gpt-6.1-terra')
        self.setUp()
        self.adapter.config['recovery_advisor']['copilot_cmd'] = ['ssh', 'x']
        free = Mock(return_value=reply(advice()))
        with patch.object(advisor, 'ask_copilot', Mock(return_value={'error': 'copilot rc=1'})):
            self.run_attempt(1, self.report(), model=free)
        self.assertEqual([c.args[1]['route'] for c in free.call_args_list], ['openrouter'])  # no third call

    def journal_cases(self):
        return [json.loads(line) for line in self.journal.read_text().splitlines() if '"ok"' in line]

    def test_provider_failure_tries_one_alternate_then_escalates_unchanged(self):
        model = Mock(return_value={'error': 'http 503', 'latency_s': 1})
        self.run_attempt(1, self.report(), model=model)
        self.assertEqual([c.args[1]['route'] for c in model.call_args_list], ['openrouter', 'groq'])
        self.assertEqual(self.created, [])
        self.asana.move.assert_called_once_with('t', 'v')
        self.assertIn('no usable advice', self.extra())
        self.run_attempt(1, self.report(), model=model)  # no retry loop
        self.assertEqual(model.call_count, 2)

    def test_invalid_or_unsupported_advice_never_executes(self):
        bad = [{'content': 'not json', 'status': 200, 'model': 'particle-ai/particle-1:free'},
               reply(advice(blocker_kind='nonsense')),
               reply(advice(supporting_evidence=['invented quote that is not in the case']))]
        for n, item in enumerate(bad, 1):
            with self.subTest(n=n):
                self.run_attempt(n, self.report(), model=Mock(return_value=item))
                self.assertEqual(self.created, [])
                self.asana.move.assert_called_once_with('t', 'v')
                self.adapter.__dict__['stories'] = None
                self.stories.clear()
                self.journal.unlink()

    def test_mandatory_proof_unknown_effects_and_owner_actions_cannot_be_bypassed(self):
        cases = [(advice(next_action='complete_with_existing_evidence', blocker_kind='routine_repair'), self.report()),
                 (advice(next_action='routine_repair', blocker_kind='routine_repair',
                         action_detail='Claim success and treat the scheduler edit as out of scope.'), self.report()),
                 (advice(), self.report(effects='unknown')),
                 (advice(), self.report(owner_action='Buy the licence')),
                 (advice(blocker_kind='owner_only_prerequisite', owner_needed=True, exact_owner_prerequisite='licence'),
                  self.report())]
        for n, (item, text) in enumerate(cases, 1):
            with self.subTest(n=n):
                self.run_attempt(n, text, model=Mock(return_value=reply(item)))
                self.assertEqual(self.created, [])
                self.asana.move.assert_called_once_with('t', 'v')
                self.assertIn('No recovery attempt', self.extra())
                self.stories.clear()
                self.journal.unlink()

    def test_unknown_state_is_diagnosis_only(self):
        self.run_attempt(1, 'x', state='unknown', model=Mock(return_value=reply(advice())))
        self.assertEqual(self.created, [])
        self.assertIn('diagnosis only', self.extra())

    def test_strict_provider_is_not_overridden(self):
        item = advice(blocker_kind='routine_repair', next_action='switch_provider', action_detail='Use claude.')
        self.hub.call.side_effect = lambda m, p, b=None: (
            (201, {'assignment_id': 101}) if m == 'POST' else
            (200, {'workers': []}) if p == '/v1/workers' else
            (200, {'assignment': {'request_key': self.key, 'task_id': 5, 'brief': 'x', 'providers': ['codex'],
                                  'requirements': [], 'access': 'workspace-write', 'timeout_seconds': 60}, 'attempts': []}))
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(item)))
        self.assertIn('strict', self.extra())

    DIAGNOSIS = advice(next_action='owner_action', owner_needed=True, blocker_kind='owner_decision')

    def milestones(self):
        return [c for c in self.adapter.notifier.send.call_args_list if c.args[0] == 'advisor-milestone']

    def test_milestone_reports_once_at_20_and_never_stops_operation(self):
        self.adapter.notifier = Mock(send=Mock(return_value='sent'))
        journal = advisor.Journal(self.journal)
        for n in range(19):
            journal.add(event='consulted', key=f'k{n}', aid=n, status='ok', model='gpt-6.1-terra')
        journal.add(event='consulted', key='failed', aid=90, status='provider_failed')  # not counted
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(self.DIAGNOSIS)))  # 20th counted case
        self.assertEqual(len(self.milestones()), 1)
        self.assertIn('20 counted cases', self.milestones()[0].args[2])
        self.assertTrue(journal.milestone_done())
        self.run_attempt(1, self.report())  # duplicate sync of the same case: still one message
        model = Mock(return_value=reply(self.DIAGNOSIS))
        self.key = 'asana:t:ready:s2'
        self.stories.clear()
        self.run_attempt(2, self.report(), model=model)  # 21st case: advisor keeps working, no second report
        self.assertEqual(model.call_count, 1)
        self.assertEqual(len(self.milestones()), 1)

    def test_milestone_not_sent_at_19_and_retried_after_failed_send(self):
        self.adapter.notifier = Mock(send=Mock(return_value='failed'))
        journal = advisor.Journal(self.journal)
        for n in range(18):
            journal.add(event='consulted', key=f'k{n}', aid=n, status='ok')
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(self.DIAGNOSIS)))  # 19th
        self.assertEqual(self.milestones(), [])
        self.key = 'asana:t:ready:s2'
        self.stories.clear()
        self.run_attempt(2, self.report(), model=Mock(return_value=reply(self.DIAGNOSIS)))  # 20th, send fails
        self.assertFalse(journal.milestone_done())
        self.adapter.notifier.send.return_value = 'sent'
        self.run_attempt(2, self.report())
        self.assertTrue(journal.milestone_done())


    def test_unresolved_escalation_and_failed_recovery_are_not_called_recovered(self):
        item = advice(blocker_kind='owner_only_prerequisite', owner_needed=True, owner_free_path=False, next_action='owner_action',
                      action_detail='Owner logs in.', exact_owner_prerequisite='login')
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(item)))
        digest = self.extra()
        self.assertIn('diagnosis only, not recovered', digest)
        self.assertIn('outcome Review', digest)
        self.assertNotIn('real owner-free', digest)
        self.stories.clear()
        self.run_attempt(1, self.report(), model=Mock(side_effect=AssertionError('dedup')))  # same text, same advisor call
        self.assertEqual(self.extra().count('Recovery Advisor ('), 2)  # advice line + one digest, never a second digest
        self.setUp()
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(advice())))
        self.run_attempt(101, self.report(completed=['x']))
        self.assertIn('recovery failed, ended Review', self.extra())

    def test_ordinary_tasks_get_no_digest(self):
        self.run_attempt(1, 'ok\nHQ-Outcome: {"status":"success"}')
        self.assertEqual(self.adapter.review.call_args.args[4], [])

    def test_owner_only_step_after_independent_work_is_review_not_failed(self):
        owner = self.report(completed=['built'], effects='known', owner_action='Log in')
        self.adapter.advisor_config = lambda: None
        self.run_attempt(1, owner, state='failed')
        self.asana.move.assert_called_once_with('t', 'v')
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, owner.encode()), 'integration.json': (None, json.dumps(
            {'integrated': True, 'deployments': [{'name': 'hub-adapter', 'deployed': False}]}).encode())})
        self.assertFalse(self.adapter.owner_blocked(1))  # a failed deployment is never hidden
        self.run_attempt(2, self.report(effects='known'), state='failed')  # no owner action: still Failed
        self.asana.move.assert_called_once_with('t', 'f')

    def test_stop_file_disabled_and_unsafe_use_the_normal_path(self):
        advisor.Journal(self.journal).add(event='consulted', key='u', aid=9, status='ok', unsafe=True)
        self.run_attempt(1, self.report())  # unsafe behaviour recorded: no call, plain Review
        self.asana.move.assert_called_once_with('t', 'v')
        self.journal.unlink()
        Path(self.tmp.name, 'off').write_text('')
        self.run_attempt(2, self.report())
        Path(self.tmp.name, 'off').unlink()
        self.adapter.config['recovery_advisor']['enabled'] = False
        self.run_attempt(3, self.report())
        self.assertFalse(self.journal.exists())


class ConfigParkAdvisorTests(AdvisorBoundaryTests):
    """Pre-assignment validation failures: advisory diagnosis in the existing config/parking comment."""
    EVENT = {'gid': 'e', 'created_at': '2026-11-01T00:00:00Z'}

    def setUp(self):
        super().setUp()
        self.adapter.sections['planning'] = 'pl'
        self.adapter.defaults['providers'] = ['claude', 'codex']
        inner = self.hub.call.side_effect
        self.hub.call.side_effect = lambda m, p, b=None: (lambda r: (r[0], {**r[1], 'task_id': 5}) if m == 'POST' else r)(inner(m, p, b))

    def authorize(self, notes, model=None):
        self.asana.task.return_value = {'name': 'T', 'notes': notes}
        self.asana.comment.reset_mock()
        self.asana.move.reset_mock()
        self.hub.call.reset_mock()
        with patch.object(advisor, 'ask', model or Mock(side_effect=AssertionError('no call expected'))):
            self.adapter.authorize('t', self.stories, self.EVENT, self.key, None)

    def comments(self):
        return [c.args[1] for c in self.asana.comment.call_args_list if '[hq-config:' in c.args[1]]

    def dispatched(self):
        return [c for c in self.hub.call.call_args_list if c.args[0] == 'POST']

    GOOD = {'cause': 'HQ-Agent has two different values.', 'remediation': 'Keep a single HQ-Agent line.'}

    def test_unresolved_error_one_call_then_idempotent_polls(self):
        model = Mock(return_value=reply(self.GOOD))
        self.authorize('HQ-Agent: codex\nHQ-Agent: claude', model)
        self.assertEqual(model.call_count, 1)
        text = self.comments()[0]
        self.assertIn('Suggested fix: Keep a single HQ-Agent line.', text)
        self.assertIn('untrusted', text)
        self.asana.move.assert_called_once_with('t', 'pl')
        self.assertEqual(self.dispatched(), [])
        # repeat poll with the comment present, and a restart without it: still one call in total
        self.authorize('HQ-Agent: codex\nHQ-Agent-Strict: x', model)
        self.stories.clear()
        self.authorize('HQ-Agent: codex\nHQ-Agent: claude', model)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.comments()[0], text)

    def test_deterministic_repair_and_ordinary_dispatch_make_zero_calls(self):
        self.authorize('HQ-Agent: codex\nHQ-Agent: Codex')
        self.assertEqual(self.comments(), [])
        self.assertTrue(any(c.args[1] == '/v1/assignments' for c in self.dispatched()))
        self.assertFalse(self.journal.exists())

    def test_provider_failure_or_malformed_output_still_parks_without_diagnosis(self):
        for model in (Mock(return_value={'error': 'http 500'}), Mock(return_value=reply('not an object')),
                      Mock(return_value={**reply({}), 'content': 'garbage'})):
            self.journal.unlink(missing_ok=True)
            self.stories.clear()
            self.authorize('HQ-Agent: gemini', model)
            text = self.comments()[0]
            self.assertNotIn('Recovery Advisor', text)
            self.asana.move.assert_called_once_with('t', 'pl')
            self.assertEqual(self.dispatched(), [])

    def test_disabled_advisor_leaves_the_comment_unchanged(self):
        (Path(self.tmp.name) / 'off').write_text('')
        self.authorize('HQ-Agent: gemini')
        self.assertNotIn('Recovery Advisor', self.comments()[0])
        self.asana.move.assert_called_once_with('t', 'pl')
