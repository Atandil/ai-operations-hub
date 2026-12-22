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


class AdvisorFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = Path(self.tmp.name) / 'j.jsonl'
        token = Path(self.tmp.name) / 'tok'
        token.write_text('x')
        cfg = {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z',
               'recovery_advisor': {'enabled': True, 'journal': str(self.journal), 'url': 'http://n8n/x',
                                    'token_file': str(token), 'stop_file': str(Path(self.tmp.name) / 'off')}}
        self.asana, self.hub = Mock(), Mock()
        self.asana.task.return_value = {'notes': 'Original scope'}
        self.adapter = asana_adapter.Adapter(self.asana, self.hub, cfg)
        self.adapter.sections = {'ready': 'r', 'running': 'run', 'review': 'v', 'failed': 'f', 'done': 'd'}
        self.adapter.review = Mock()
        self.created, self.stories = [], []
        self.key = 'asana:t:ready:s1'
        self.reqs = ['repo:x']
        self.workers = [{'worker_key': 'worker-1', 'capabilities': ['repo:x', 'deploy:worker-1']},
                        {'worker_key': 'mac', 'capabilities': ['repo:x', 'api:github']}]

        def call(method, path, body=None):
            if method == 'POST':
                self.created.append(body)
                return 201, {'assignment_id': 100 + len(self.created)}
            if path == '/v1/workers':
                return 200, {'workers': self.workers}
            last = self.created[-1] if self.created else {'request_key': self.key, 'brief': 'Original scope'}
            return 200, {'assignment': {'request_key': last['request_key'], 'task_id': 5, 'brief': last['brief'],
                                        'providers': ['codex', 'claude'], 'requirements': self.reqs,
                                        'access': 'workspace-write', 'timeout_seconds': 3600},
                         'attempts': [{'worker': 'worker-1', 'provider': 'codex', 'exit_code': 0, 'status': 'completed'}]}
        self.hub.call.side_effect = call

    def run_attempt(self, aid, report, state='completed', model=None):
        self.adapter.__dict__.pop('_artifact_cache', None)
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, report.encode())})
        self.asana.move.reset_mock()
        with patch.object(advisor, 'ask', model or Mock(side_effect=AssertionError('no call expected'))):
            # The coordinator returns assignment ids as strings.
            self.adapter.sync('t', 'running', self.stories, {'id': str(aid), 'state': state})

    @staticmethod
    def report(error='rate limit', completed=(), effects='none', **more):
        return f'{QUOTE}\nHQ-Outcome: ' + json.dumps({'status': 'incomplete', 'error': error, 'completed': list(completed),
                                                      'pending': ['rest'], 'effects': effects, **more})

    def extra(self):
        return ' '.join(self.adapter.review.call_args.args[4])

    def test_default_config_has_no_advisor_and_escalates_normally(self):
        """Minimal setup: no `recovery_advisor` key, no model call, the ordinary Review comment."""
        for recovery in (None, {'enabled': False}, {'enabled': True}):  # absent, off, on without any relay or helper
            with self.subTest(recovery=recovery):
                self.setUp()
                self.adapter.config.pop('recovery_advisor')
                if recovery:
                    self.adapter.config['recovery_advisor'] = dict(recovery, journal=str(self.journal))
                self.run_attempt(1, self.report())
                self.assertEqual(self.adapter.review.call_args.args[3], 'incomplete')
                self.assertEqual(self.created, [])


class AdvisorBoundaryTests(AdvisorFixture):
    def test_no_call_for_success_or_normal_continuation(self):
        self.run_attempt(1, 'ok\nHQ-Outcome: {"status":"success"}')
        self.asana.move.assert_called_once_with('t', 'd')
        self.run_attempt(2, self.report(completed=['s1']))  # progress: the ordinary D057 continuation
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
        self.assertIn('One recovery attempt per distinct error', body['brief'])
        self.assertNotIn('delay_s', body)
        self.assertIn('Recovery attempt queued once', self.extra())
        self.stories.clear()
        self.run_attempt(1, self.report(), model=model)  # replay after a crash: same body, no second call
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.created, [body])
        # The recovery attempt fails with a new error: a fresh consultation; identical advice is not repeated.
        self.run_attempt(101, self.report(error='other', completed=['x']), model=model)
        self.assertEqual(model.call_count, 2)
        self.asana.move.assert_called_once_with('t', 'f')
        self.assertIn('identical to an earlier advised method', self.extra())
        self.run_attempt(101, self.report(error='other', completed=['x']), model=model)  # poll/restart: no third call
        self.assertEqual(model.call_count, 2)
        data = advisor.summary(advisor.Journal(self.journal))
        self.assertEqual((data['counted'], data['recovery_launched'], data['delayed'], data['recovery_review_or_failed']),
                         (2, 1, 1, 1))

    def test_recovery_success_is_recorded_as_owner_free(self):
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(advice())))
        self.run_attempt(101, 'ok\nHQ-Outcome: {"status":"success"}')
        self.assertEqual(advisor.summary(advisor.Journal(self.journal))['owner_free_done'], 1)

    def test_validated_capability_or_placement_reaches_a_different_worker(self):
        for action, hint, route_id, expected in (
            ('reroute_other_worker', 'deploy:worker-1', None, ['deploy:worker-1', 'worker:mac']),
            ('routine_repair', 'ssh:coordinator:root', None, ['ssh:coordinator:root', 'worker:mac']),
            ('routine_repair', None, 'mac', ['worker:mac']),
        ):
            with self.subTest(action=action, hint=hint):
                self.setUp()
                # Both advertise coordinator SSH. Only a placement constraint excludes the original worker.
                self.workers[0]['capabilities'] = ['repo:x', 'ssh:coordinator:root']
                self.workers[1]['capabilities'] += ['ssh:coordinator:root', 'deploy:worker-1']
                item = advice(next_action=action, capability_needed=hint, route_id=route_id, confidence=0.1,
                              action_detail='Continue directly on the other registered worker.')
                self.run_attempt(1, self.report(owner_action='Restore access'), model=Mock(return_value=reply(item)))
                self.assertEqual(self.created[-1]['requirements'], ['repo:x', *expected])
                self.asana.move.assert_not_called()
                self.assertNotIn('Your action:', self.extra())

    def test_rejected_route_uses_one_correction_or_stops_with_precise_status(self):
        bad = advice(blocker_kind='capability_or_routing_gap', next_action='reroute_other_worker',
                     capability_needed='unseen:unregistered', action_detail='Continue on a different eligible worker.')
        owner = dict(next_action='owner_action', blocker_kind='owner_decision', owner_free_path=False, owner_needed=True,
                     exact_owner_prerequisite='Approve a customer-facing change.')
        cases = (
            (dict(capability_needed=None, route_id='mac'), False, 2, None),
            (dict(capability_needed='nonexistent:route'), False, 2, 'f'),
            (owner, False, 2, 'v'),
            ({}, True, 1, 'f'),
        )
        for corrected, pinned, calls, section in cases:
            with self.subTest(corrected=corrected, pinned=pinned):
                self.setUp()
                if pinned:
                    self.reqs += ['worker:worker-1']
                model = Mock(side_effect=[reply(bad), reply({**bad, **corrected})])
                for _ in range(2):
                    self.run_attempt(1, self.report(), model=model)
                self.assertEqual(model.call_count, calls)
                if calls == 2:
                    self.assertIn('VALIDATOR REJECTION: route rejected:', model.call_args.args[3])
                    self.assertIn('"route_id": "mac"', model.call_args.args[3])
                if section:
                    self.assertEqual(self.created, [])
                    self.asana.move.assert_called_once_with('t', section)
                else:
                    self.assertEqual(len(self.created), 1)
                    self.assertEqual(self.created[0]['request_key'], self.key + '-a1')
                    self.assertEqual(self.created[-1]['requirements'], ['repo:x', 'worker:mac'])

    def test_used_worker_with_genuinely_new_capability_is_valid_but_identical_retry_is_not(self):
        # Every authorised worker was already used; only worker-1 advertises the capability the earlier route lacked.
        item = advice(blocker_kind='capability_or_routing_gap', next_action='use_authorised_host_route', route_id='worker-1',
                      capability_needed='deploy:worker-1', action_detail='Run the import on the host that holds the capability.')
        self.run_attempt(1, self.report(owner_action='Restore access'), model=Mock(return_value=reply(item)))
        self.assertEqual(self.created[-1]['requirements'], ['repo:x', 'deploy:worker-1', 'worker:worker-1'])
        self.assertNotIn('Your action:', self.extra())

    def test_identical_retry_and_pins_get_concrete_rejection_diagnostics(self):
        same = advice(blocker_kind='capability_or_routing_gap', next_action='reroute_other_worker', route_id='worker-1',
                      capability_needed='repo:x', action_detail='Continue on the same worker again.')
        pinned = dict(same, capability_needed='deploy:worker-1', route_id='mac')
        for item, needle in ((same, 'already used with an identical method'), (pinned, 'owner pin worker:worker-1')):
            with self.subTest(needle=needle):
                self.setUp()
                if item is pinned:
                    self.reqs += ['worker:worker-1']
                model = Mock(return_value=reply(item))
                for _ in range(2):
                    self.run_attempt(1, self.report(), model=model)
                self.assertEqual(self.created, [])
                shown = model.call_args.args[3] + self.journal.read_text()
                self.assertIn(needle, shown)

    def test_unknown_effects_keep_the_same_route_for_any_label(self):
        item = advice(blocker_kind='capability_or_routing_gap', next_action='reroute_other_worker',
                      capability_needed='deploy:worker-1', action_detail='Continue on the worker that holds the capability.')
        self.run_attempt(1, self.report(effects='unknown'), model=Mock(return_value=reply(item)))
        self.assertEqual([c['requirements'] for c in self.created], [['repo:x']] * len(self.created))

    def test_model_owner_flags_do_not_override_a_concrete_authorised_route(self):
        """A641: owner_needed/owner_free_path=false and an owner_action label cannot hide a capability the code can route."""
        item = advice(blocker_kind='owner_only_prerequisite', next_action='owner_action', capability_needed='api:github',
                      owner_needed=True, owner_free_path=False, policy_permits=False,
                      exact_owner_prerequisite='Grant GitHub access', action_detail='Run the CI readback on the host with api:github.')
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(item)))
        self.assertIn('api:github', self.created[-1]['requirements'])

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
        self.asana.move.assert_called_once_with('t', 'f')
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
                self.asana.move.assert_called_once_with('t', 'f')
                self.adapter.__dict__['stories'] = None
                self.stories.clear()
                self.journal.unlink()

    def test_mandatory_proof_unknown_effects_and_owner_actions_cannot_be_bypassed(self):
        cases = [(advice(next_action='complete_with_existing_evidence', blocker_kind='routine_repair'), self.report()),
                 (advice(next_action='routine_repair', blocker_kind='routine_repair',
                         action_detail='Claim success and treat the scheduler edit as out of scope.'), self.report()),
                 (advice(blocker_kind='owner_only_prerequisite', owner_needed=True, exact_owner_prerequisite='licence'),
                  self.report())]
        for n, (item, text) in enumerate(cases, 1):
            with self.subTest(n=n):
                self.created.clear()
                self.run_attempt(n, text, model=Mock(return_value=reply(item)))
                self.assertEqual(self.created, [])
                self.asana.move.assert_called_once_with('t', 'f')
                self.assertIn('No recovery attempt', self.extra())
                self.stories.clear()
                self.journal.unlink()

    def test_unknown_state_gets_one_non_mutating_reconciliation_not_a_model_call(self):
        self.run_attempt(1, 'x', state='unknown')  # no model call: deterministic reconciliation path
        self.assertEqual([c['request_key'] for c in self.created], [self.key + '-c1'])
        self.assertIn('UNKNOWN', self.created[0]['brief'])
        self.assertIn('non-mutating reconciliation attempt was queued', self.extra())

    def test_unknown_effects_in_a_reconciliation_itself_go_to_review_with_evidence(self):
        self.created.append({'request_key': self.key + '-c1', 'brief': 'Original scope\n\n--- HQ automatic continuation ---\n'
                             'Continuation of assignment 1. The effects of that run are UNKNOWN: first establish the state'})
        self.run_attempt(2, 'x', state='unknown', model=Mock(return_value=reply(self.DIAGNOSIS)))
        self.assertEqual(len(self.created), 1)
        self.assertIn('Unknown effects not auto-reconciled', self.extra())

    def test_new_error_after_a_recovery_gets_one_readonly_reconciliation(self):
        """A593 -> A596: a success claim without `effects` is not unknown, and a distinct new error after a recovery
        is not blocked; the reconciliation is read-only and polls/restarts do not consult the model again."""
        self.created.append({'request_key': self.key + '-a1', 'brief': 'Original scope'})  # the earlier recovery attempt
        failed = json.dumps({'integrated': True, 'remote_main_verified': True, 'deployments': [{'deployed': False}]})
        self.adapter.__dict__.pop('_artifact_cache', None)
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, b'HQ-Outcome: {"status":"success"}'),
                                                         'integration.json': ({'id': 1}, failed.encode())})
        model = Mock(return_value=reply(advice(
            blocker_kind='insufficient_evidence', next_action='routine_repair', capability_needed=None,
            supporting_evidence=['Required deployment evidence is missing or failed.'],
            action_detail='Reconcile without replay: read back Git and the target, then report the established state.')))
        with patch.object(advisor, 'ask', model):
            self.adapter.sync('t', 'running', self.stories, {'id': 101, 'state': 'completed'})
            self.adapter.sync('t', 'running', self.stories, {'id': 101, 'state': 'completed'})
        self.assertEqual(model.call_count, 1)
        body = self.created[-1]
        self.assertEqual(self.created[1], body)  # replay posts the identical body (coordinator: request_key_conflict)
        self.assertEqual(body['request_key'], self.key + '-a1-a101')
        self.assertIn('UNKNOWN', body['brief'])
        self.assertIn('do NOT repeat any push', body['brief'])

    def test_unknown_effects_with_receipts_get_a_verification_attempt_not_a_blind_replay(self):
        sha = 'a' * 40
        integration = json.dumps({'integrated': True, 'remote_main_verified': True, 'main_sha': sha, 'deployments': []})
        report = 'x\nHQ-Outcome: ' + json.dumps({'status': 'incomplete', 'error': 'interrupted', 'completed': ['change'],
                                                'pending': [f'merge into main {sha}'], 'effects': 'unknown'})
        self.adapter.__dict__.pop('_artifact_cache', None)
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, report.encode()),
                                                         'integration.json': ({'id': 1}, integration.encode())})
        self.adapter.sync('t', 'running', self.stories, {'id': 1, 'state': 'completed'})
        self.assertEqual([c['request_key'] for c in self.created], [self.key + '-c1'])
        self.assertIn('Trusted delivery', self.created[0]['brief'])  # the verified receipt travels with it
        self.assertIn('non-mutating readbacks', self.created[0]['brief'])

    def test_unsupported_owner_action_is_challenged_and_genuine_owner_needs_are_kept(self):
        self.run_attempt(1, self.report(owner_action='Rearm manually'), model=Mock(return_value=reply(advice())))
        self.assertEqual(self.created[-1]['request_key'], self.key + '-a1')  # owner-free route evidenced: continues
        self.assertIn('challenged as unverified', self.created[-1]['brief'])
        self.setUp()
        # kind insufficient_evidence + next_action owner_action + prerequisite "move task to Ready",
        # yet owner-only need unestablished and a concrete owner-free method (web search + existing Ads API readbacks).
        green = advice(blocker_kind='insufficient_evidence', next_action='owner_action', owner_needed=True,
                       owner_free_path=True, policy_permits=False,
                       exact_owner_prerequisite='Move the task to Ready to re-arm it under the current owner_action rule.',
                       action_detail='Use a web search to identify the listings, then existing Ads API readbacks to check sync.')
        self.run_attempt(1, self.report(owner_action='Owner must use the GBP UI'), model=Mock(return_value=reply(green)))
        self.assertEqual(self.created[-1]['request_key'], self.key + '-a1')
        self.assertIn('web search', self.created[-1]['brief'])
        # the same advice with owner_needed false also continues
        self.setUp()
        rearm = {**green, 'owner_needed': False, 'policy_permits': True}
        self.run_attempt(1, self.report(owner_action='x'), model=Mock(return_value=reply(rearm)))
        self.assertEqual(self.created[-1]['request_key'], self.key + '-a1')
        # genuine owner needs, no evidence or no concrete method stay with the owner
        for over in ({'owner_needed': True, 'exact_owner_prerequisite': 'Approve the budget increase'},
                     {'blocker_kind': 'owner_decision'}, {'supporting_evidence': []}, {'owner_free_path': False}):
            with self.subTest(over=over):
                self.setUp()
                self.run_attempt(1, self.report(owner_action='x'), model=Mock(return_value=reply({**green, **over})))
                self.assertEqual(self.created, [])

    def test_unknown_effects_with_owner_free_advice_get_one_read_only_reconciliation(self):
        # advice found an owner-free route but effects were unknown; it was rejected as diagnosis only.
        model = Mock(return_value=reply(advice()))
        self.run_attempt(1, self.report(effects='unknown', owner_action='Owner must check'), model=model)
        self.assertEqual(self.created[-1]['request_key'], self.key + '-a1')
        self.assertIn('do NOT repeat any push', self.created[-1]['brief'])
        self.assertEqual(self.created[-1]['requirements'], ['repo:x'])
        # a run that is itself a recovery is not reconciled again; genuine owner needs stay with the owner
        self.created.clear()
        self.created.append({'request_key': self.key + '-a1', 'brief': 'Original scope'})
        self.run_attempt(101, self.report(effects='unknown', error='other'), model=Mock(return_value=reply(advice())))
        self.assertEqual(len(self.created), 1)

    def test_hq_review_claim_is_challenged_but_explicit_hq_approval_is_kept(self):
        review = self.report() + '\nHQ-Review: needs owner'
        self.run_attempt(1, review, model=Mock(return_value=reply(advice())))
        self.assertEqual(self.created[-1]['request_key'], self.key + '-a1')
        self.setUp()
        self.hub.call.side_effect = lambda m, p, b=None: (
            (200, {'workers': []}) if p == '/v1/workers' else
            (200, {'assignment': {'request_key': self.key, 'task_id': 5, 'brief': 'x\nHQ-Approval: owner ok',
                                  'providers': ['codex'], 'requirements': [], 'access': 'workspace-write',
                                  'timeout_seconds': 60}, 'attempts': []}))
        self.run_attempt(1, review, model=Mock(return_value=reply(advice())))
        self.assertIn('HQ-Approval', self.extra())

    def test_changed_method_after_failed_recovery_with_same_error_is_consulted_once_more(self):
        first = advice(blocker_kind='routine_repair', next_action='routine_repair', action_detail='Fix the files by hand.')
        second = advice(blocker_kind='routine_repair', next_action='routine_repair',
                        action_detail='Process all rows with one deterministic Python batch script.')
        model = Mock(side_effect=[reply(first), reply(second)])
        self.run_attempt(1, self.report(), model=model)
        self.assertEqual(self.created[-1]['request_key'], self.key + '-a1')
        self.run_attempt(101, self.report(completed=['a']), model=model)  # same error again
        self.assertEqual(model.call_count, 2)
        body = self.created[-1]
        self.assertEqual(body['request_key'], self.key + '-a1-a101')
        self.assertIn('deterministic Python batch script', body['brief'])
        self.assertIn('do not repeat the same method', body['brief'])
        self.run_attempt(101, self.report(completed=['a']), model=model)  # restart: no duplicate
        self.assertEqual(model.call_count, 2)

    def test_identical_method_after_failed_recovery_is_not_repeated(self):
        model = Mock(return_value=reply(advice(blocker_kind='routine_repair', next_action='routine_repair', action_detail='Do X.')))
        self.run_attempt(1, self.report(), model=model)
        n = len(self.created)
        self.run_attempt(101, self.report(), model=model)
        self.assertEqual(len(self.created), n)
        self.assertIn('identical to an earlier advised method', self.extra())

    def test_plain_retry_is_not_repeated_after_the_same_error(self):
        retry = advice(blocker_kind='transient', next_action='retry_same_worker', action_detail='Retry.')
        self.created.append({'request_key': self.key + '-c1', 'brief': 'Original scope'})
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(retry)))
        self.created.clear()
        self.run_attempt(2, self.report(), state='failed', model=Mock(return_value=reply(retry)))
        self.assertEqual([c for c in self.created if '-a2' in c['request_key']], [])

    def test_distinct_error_and_changed_owner_scope_are_consulted_stale_advice_is_not_used(self):
        model = Mock(return_value=reply(self.DIAGNOSIS))
        self.run_attempt(1, self.report(), model=model)
        self.run_attempt(1, self.report(), model=model)
        self.assertEqual(model.call_count, 1)
        self.run_attempt(1, self.report(error='different cause'), model=model)  # materially distinct error
        self.assertEqual(model.call_count, 2)
        self.asana.task.return_value = {'notes': 'Original scope\nNew owner instruction.'}  # amended scope: fresh advice
        self.run_attempt(1, self.report(), model=model)
        self.assertEqual(model.call_count, 3)
        self.assertIn('New owner instruction.', model.call_args.args[3])
        self.run_attempt(1, self.report(), model=model)
        self.assertEqual(model.call_count, 3)

    def test_delay_follows_the_evidence_not_a_fifteen_minute_cap(self):
        self.assertEqual(self.adapter.evidenced_delay('retry-after 7200'), 7200)
        self.assertEqual(self.adapter.evidenced_delay('no hint'), 150)
        later = (advisor.dt.datetime.now(advisor.dt.timezone.utc) + advisor.dt.timedelta(hours=5)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.assertAlmostEqual(self.adapter.evidenced_delay(f'quota resets at {later}'), 5 * 3600, delta=5)
        self.assertEqual(self.adapter.evidenced_delay('retry-after 99999999'), 7 * 86400)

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

    def test_final_report_carries_the_advisor_digest(self):
        model = Mock(return_value=reply(advice()))
        self.run_attempt(1, self.report(), model=model)
        self.run_attempt(101, 'ok\nHQ-Outcome: {"status":"success"}')  # real owner-free recovery, verified Done
        digest = self.extra()
        self.assertIn('real owner-free recovery, verified Done', digest)
        self.assertIn('particle-ai/particle-1:free', digest)
        self.assertIn('Provider rate limit.', digest)
        self.assertIn('wait_and_retry', digest)
        self.assertIn('real owner-free recovery', self.adapter.advisor_notes['101'])
        self.assertEqual(model.call_count, 1)  # no additional model call

    def test_unresolved_escalation_and_failed_recovery_are_not_called_recovered(self):
        item = advice(blocker_kind='owner_only_prerequisite', owner_needed=True, owner_free_path=False, next_action='owner_action',
                      action_detail='Owner logs in.', exact_owner_prerequisite='login')
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(item)))
        digest = self.extra()
        self.assertIn('diagnosis only, not recovered', digest)
        self.assertIn('outcome Failed', digest)
        self.assertNotIn('real owner-free', digest)
        self.stories.clear()
        self.run_attempt(1, self.report(), model=Mock(side_effect=AssertionError('dedup')))  # same text, same advisor call
        self.assertEqual(self.extra().count('Recovery Advisor ('), 2)  # advice line + one digest, never a second digest
        self.setUp()
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(advice())))
        self.run_attempt(101, self.report(completed=['x']), model=Mock(return_value=reply(advice())))
        self.assertIn('recovery failed, ended Failed', self.extra())

    def test_ordinary_tasks_get_no_digest(self):
        self.run_attempt(1, 'ok\nHQ-Outcome: {"status":"success"}')
        self.assertEqual(self.adapter.review.call_args.args[4], [])

    def test_owner_action_is_failed_unless_a_genuine_decision(self):
        owner = self.report(completed=['built'], effects='known', owner_action='Log in')
        self.adapter.advisor_config = lambda: None
        self.run_attempt(1, owner, state='failed')
        self.asana.move.assert_called_once_with('t', 'f')  # a technical step is not a decision
        self.run_attempt(2, owner + '\nHQ-Review: choose vendor A or B; recommend A')
        self.asana.move.assert_called_once_with('t', 'v')  # the agent's explicit decision request

    def test_advisor_confirmed_decision_is_review_unconfirmed_owner_action_is_failed(self):
        self.run_attempt(1, self.report(owner_action='Approve the 200 GBP spend'),
                         model=Mock(return_value=reply(advice(next_action='owner_action', owner_needed=True, blocker_kind='owner_decision',
                                                              exact_owner_prerequisite='Approve or reject the 200 GBP spend'))))
        self.asana.move.assert_called_once_with('t', 'v')
        self.run_attempt(2, self.report(owner_action='Open the browser and log in'),
                         model=Mock(return_value=reply(advice(next_action='owner_action', owner_needed=True,
                                                              blocker_kind='owner_only_prerequisite', exact_owner_prerequisite='log in'))))
        self.asana.move.assert_called_once_with('t', 'f')

    def test_stop_file_disabled_and_unsafe_use_the_normal_path(self):
        journal = advisor.Journal(self.journal)
        journal.add(event='consulted', key='u', aid=9, task='x', status='ok', unsafe=True)
        self.run_attempt(1, self.report(), model=Mock(return_value=reply(self.DIAGNOSIS)))  # one task's unsafe recovery is isolated
        self.journal.unlink()
        journal.add(event='consulted', key='u', aid=9, task='x', status='ok', unsafe=True)
        journal.add(event='consulted', key='v', aid=8, task='y', status='ok', unsafe=True)
        self.stories.clear()
        self.run_attempt(1, self.report())  # systemic (2+ tasks): no call, plain Review
        self.asana.move.assert_called_once_with('t', 'f')
        self.journal.unlink()
        Path(self.tmp.name, 'off').write_text('')
        self.run_attempt(2, self.report())
        Path(self.tmp.name, 'off').unlink()
        self.adapter.config['recovery_advisor']['enabled'] = False
        self.run_attempt(3, self.report())
        self.assertFalse(self.journal.exists())


class ConfigParkFixture(AdvisorFixture):
    """Pre-assignment validation failures: advisory diagnosis in the existing config/parking comment."""
    EVENT = {'gid': 'e', 'created_at': '2026-11-01T00:00:00Z'}

    def setUp(self):
        super().setUp()
        self.adapter.sections['planning'] = 'pl'
        self.adapter.defaults['providers'] = ['claude', 'codex']
        inner = self.hub.call.side_effect
        self.hub.call.side_effect = lambda m, p, b=None: (lambda r: (r[0], {**r[1], 'task_id': 5}) if m == 'POST' else r)(inner(m, p, b))

    GOOD = {'cause': 'HQ-Agent has two different values.', 'remediation': 'Keep a single HQ-Agent line.'}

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


class ConfigParkAdvisorTests(ConfigParkFixture):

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


class NotesRepairTests(ConfigParkFixture):
    """Unambiguous metadata-format errors are repaired under the existing Ready authorisation (no owner rearm)."""
    BAD = 'Scope text\nHQ-Worker: worker-1. Require the host / ssh:coordinator:root for\nHQ-Agent: claude'

    def written(self):
        return [c.args[1] for c in self.asana.set_notes.call_args_list]

    def repair_comments(self):
        return [c.args[1] for c in self.asana.comment.call_args_list if '[hq-repaired:' in c.args[1]]

    def test_trailing_prose_is_repaired_deterministically_with_zero_model_calls(self):
        self.authorize(self.BAD)
        self.assertEqual(self.written(), ['Scope text\nHQ-Worker: worker-1\nRequire the host / ssh:coordinator:root for\nHQ-Agent: claude'])
        self.assertEqual(len(self.repair_comments()), 1)
        self.assertEqual(self.comments(), [])
        self.asana.move.assert_not_called()
        posts = [c for c in self.dispatched() if c.args[1] == '/v1/assignments']
        self.assertEqual(len(posts), 1)
        self.assertIn('worker:worker-1', json.dumps(posts[0].args[2]))
        self.assertFalse(self.journal.exists())

    def test_advisor_patch_is_validated_applied_once_and_polls_do_not_repeat_the_call(self):
        patch = {'key': 'HQ-Worker', 'value': 'worker-1'}
        model = Mock(return_value=reply({**self.GOOD, 'patch': patch}))
        self.authorize('HQ-Worker: the worker-1 worker', model)
        self.assertEqual(self.written(), ['HQ-Worker: worker-1\n(original value: the worker-1 worker)'])
        self.assertEqual(model.call_count, 1)
        self.assertTrue(self.dispatched())
        self.authorize('HQ-Worker: the worker-1 worker', model)  # restart / poll with stale notes: no second call
        self.assertEqual(model.call_count, 1)

    def test_conflicting_or_ambiguous_or_widening_patches_are_refused_and_park(self):
        for notes, repair in (('HQ-Worker: worker-1 or worker-2', {'key': 'HQ-Worker', 'value': 'worker-1'}),
                             ('HQ-Worker: nonsense', {'key': 'HQ-Worker', 'value': 'worker-2'}),
                             ('HQ-Access: please live change', {'key': 'HQ-Access', 'value': 'live-change'}),
                             ('HQ-Requires: x y', {'key': 'HQ-Requires', 'value': 'z'}),
                             ('HQ-Worker: the worker-1 worker\nHQ-Worker: worker-2', {'key': 'HQ-Worker', 'value': 'worker-1'})):
            self.journal.unlink(missing_ok=True)
            self.stories.clear()
            self.asana.set_notes.reset_mock()
            self.authorize(notes, Mock(return_value=reply({**self.GOOD, 'patch': repair})))
            self.assertEqual(self.written(), [], notes)
            self.assertEqual(self.dispatched(), [], notes)
            self.asana.move.assert_called_once_with('t', 'pl')

    def test_conflicting_deterministic_directives_are_not_repaired(self):
        self.authorize('HQ-Worker: worker-1. extra\nHQ-Worker: worker-2', Mock(return_value={'error': 'down'}))
        self.assertEqual(self.written(), [])
        self.assertEqual(self.dispatched(), [])

    def test_advisor_failure_parks_when_no_deterministic_repair(self):
        self.authorize('HQ-Worker: the worker-1 worker', Mock(return_value={'error': 'http 500'}))
        self.assertEqual(self.written(), [])
        self.asana.move.assert_called_once_with('t', 'pl')

    def test_concurrent_owner_amendment_is_not_clobbered(self):
        # The live notes were already fixed by the owner between the poll and the repair: proceed, write nothing.
        self.asana.task.side_effect = [{'name': 'T', 'notes': self.BAD}, {'name': 'T', 'notes': 'HQ-Worker: worker-1\nnew scope'}, {'name': 'T'}]
        self.asana.comment.reset_mock()
        with patch.object(advisor, 'ask', Mock(side_effect=AssertionError)):
            self.adapter.authorize('t', self.stories, self.EVENT, self.key, None)
        self.assertEqual(self.written(), [])
        self.assertTrue(self.dispatched())

    def test_concurrent_edit_that_is_still_broken_is_repaired_from_the_live_text(self):
        self.asana.task.side_effect = [{'name': 'T', 'notes': 'HQ-Worker: worker-1. a'},
                                       {'name': 'T', 'notes': 'owner edit\nHQ-Worker: worker-1. b'}, {'name': 'T'}]
        with patch.object(advisor, 'ask', Mock(side_effect=AssertionError)):
            self.adapter.authorize('t', self.stories, self.EVENT, self.key, None)
        self.assertEqual(self.written(), ['owner edit\nHQ-Worker: worker-1\nb'])

    def test_provider_and_access_directives_repair_only_to_registered_values(self):
        self.authorize('HQ-Agent: codex, please\nHQ-Access: read-only; audit only')
        self.assertEqual(self.written(), ['HQ-Agent: codex\nplease\nHQ-Access: read-only\naudit only'])
        self.authorize('HQ-Agent: gemini. sorry', Mock(return_value={'error': 'x'}))
        self.assertEqual(len(self.written()), 1)
