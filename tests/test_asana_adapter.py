"""Asana REST client request shapes (no network). Dispatcher behaviour against the real
Coordinator API is covered in test_worker_protocol.py (test_asana_*)."""
import io
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

from aihub import asana_adapter


class Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class AsanaClientTests(unittest.TestCase):
    def test_pagination_auth_and_fields(self):
        pages = [{'data': [{'gid': '1'}], 'next_page': {'offset': 'abc'}}, {'data': [{'gid': '2'}], 'next_page': None}]
        seen = []

        def fake(request, timeout):
            seen.append(request)
            return Response(json.dumps(pages[len(seen) - 1]).encode())
        with patch('urllib.request.urlopen', fake):
            items = asana_adapter.Asana('tok').stories('42')
        self.assertEqual([i['gid'] for i in items], ['1', '2'])
        self.assertEqual(seen[0].get_header('Authorization'), 'Bearer tok')
        self.assertIn('/tasks/42/stories?', seen[0].full_url)
        self.assertIn('new_section.gid', seen[0].full_url)
        self.assertIn('offset=abc', seen[1].full_url)

    def test_repeated_reads_are_cached_until_a_write(self):
        seen = []

        def fake(request, timeout):
            seen.append(request.get_method())
            return Response(b'{"data": [{"gid": "1"}]}')
        with patch('urllib.request.urlopen', fake):
            client = asana_adapter.Asana('tok')
            first = client.stories('42')
            first.append('mutated')  # callers cannot corrupt the cache
            self.assertEqual(client.stories('42'), [{'gid': '1'}])
            client.comment('42', 'x')
            client.stories('42')
        self.assertEqual(seen, ['GET', 'POST', 'GET'])
        self.assertEqual(client.stats['cache_hits'], 1)

    def test_scheduler_rechecks_parent_after_it_leaves_scheduler(self):
        from aihub.scheduler_runtime import AsanaWriter, definition_hash

        def task_in(section):
            return Response(json.dumps({'data': {'notes': 'approved', 'completed': False, 'memberships': [
                {'project': {'gid': 'project'}, 'section': {'gid': section}},
            ]}}).encode())

        client = asana_adapter.Asana('tok')
        adapter = SimpleNamespace(asana=client, project='project', sections={'scheduler': 'scheduler'})
        writer = AsanaWriter(adapter, [{'id': 'schedule', 'parent_task': '42',
                                        'notes_sha256': definition_hash('approved')}])
        with patch('urllib.request.urlopen', side_effect=[task_in('scheduler'), task_in('review')]) as fetch:
            client.task('42')
            with self.assertRaisesRegex(ValueError, 'no new actions released'):
                writer.check_active('schedule')
        self.assertEqual(fetch.call_count, 2)

    def test_writes_use_documented_endpoints(self):
        seen = []

        def fake(request, timeout):
            seen.append(request)
            return Response(b'{"data": {}}')
        with patch('urllib.request.urlopen', fake):
            client = asana_adapter.Asana('tok')
            client.move('42', '7')
            client.comment('42', 'hello')
            client.attach('42', 'hq-a1-report.md', b'full report', 'text/markdown')
            client.complete('42')
        self.assertTrue(seen[0].full_url.endswith('/sections/7/addTask'))
        self.assertEqual(json.loads(seen[0].data), {'data': {'task': '42'}})
        self.assertTrue(seen[1].full_url.endswith('/tasks/42/stories'))
        self.assertEqual(json.loads(seen[1].data), {'data': {'text': 'hello'}})
        self.assertTrue(seen[2].full_url.endswith('/attachments'))
        self.assertIn('multipart/form-data; boundary=', seen[2].get_header('Content-type'))
        self.assertIn(b'name="parent"\r\n\r\n42', seen[2].data)
        self.assertIn(b'filename="hq-a1-report.md"', seen[2].data)
        self.assertIn(b'full report', seen[2].data)
        self.assertEqual(seen[3].method, 'PUT')
        self.assertEqual(json.loads(seen[3].data), {'data': {'completed': True}})

    def test_http_errors_raise_without_leaking_the_token(self):
        import urllib.error

        def fake(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 401, 'x', {}, io.BytesIO(b'{"errors":[{"message":"Not Authorized"}]}'))
        with patch('urllib.request.urlopen', fake):
            with self.assertRaises(asana_adapter.AdapterError) as caught:
                asana_adapter.Asana('secret-token').sections('1')
        self.assertIn('401', str(caught.exception))
        self.assertNotIn('secret-token', str(caught.exception))

    def test_since_requires_timezone(self):
        with self.assertRaises(asana_adapter.AdapterError):
            asana_adapter.Adapter(None, None, {'project_gid': '1', 'since': '2026-10-26T00:00:00'})


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.asana, self.hub = Mock(), Mock()
        self.asana.task.return_value = {"notes": "Original scope"}
        self.adapter = asana_adapter.Adapter(self.asana, self.hub,
            {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z'})
        self.adapter.sections = {'ready': 'r', 'running': 'run', 'review': 'v', 'failed': 'f'}
        self.asana.sections.return_value = [{'name': n, 'gid': g} for n, g in
            [('Ready', 'r'), ('Review', 'v'), ('Done', 'd'), ('Failed', 'f')]]
        self.asana.task.return_value = {'name': 'Draft', 'notes': 'Original scope',
            'memberships': [{'project': {'gid': 'p'}, 'section': {'gid': 'v'}}]}
        self.asana.stories.return_value = []
        self.adapter.assignments = Mock(return_value=[{'id': 1, 'state': 'completed'}])
        self.adapter.attempt_artifacts = Mock(return_value=({}, {'report.md': (None, b'HQ-Outcome: {"status":"success"}')}))

    def test_bare_hq_delivery_integrate_is_not_malformed_evidence(self):
        """A596: `HQ-Delivery: integrate` (bare word) was integrated by the wrapper but failed completion as 'malformed'."""
        delivery = {'committed': True, 'pushed': True, 'remote_verified': True, 'changed_files': ['a']}
        merged = {'integrated': True, 'remote_main_verified': True, 'main_sha': 'a' * 40, 'deployments': [], 'pushes': []}

        def check(line):
            self.adapter.__dict__.pop('_artifact_cache', None)
            self.adapter.attempt_artifacts = lambda a: ({}, {
                'report.md': (None, (line + '\nHQ-Outcome: {"status":"success"}').encode()),
                'delivery.json': ({'id': 1}, json.dumps(delivery).encode()),
                'integration.json': ({'id': 2}, json.dumps(merged).encode())})
            return self.adapter.completion_error(1)
        for line in ('HQ-Delivery: integrate', 'HQ-Delivery: integrate main', 'HQ-Delivery: {"integrate":"main"}'):
            self.assertIsNone(check(line), line)
        self.assertIn('not valid JSON', check('HQ-Delivery: push the thing'))  # actionable, names the line
        self.assertIn('push the thing', check('HQ-Delivery: push the thing'))

    def test_running_names_actual_worker_and_agent_once(self):
        self.hub.call.return_value = (200, {'attempts': [
            {'attempt_id': 7, 'worker': 'worker-2', 'provider': 'codex'}]})
        self.adapter.sync('t', 'ready', [], {'id': 1, 'state': 'leased'})
        self.asana.move.assert_called_once_with('t', 'run')
        self.asana.comment.assert_not_called()  # the Running move is the start signal
        self.hub.call.assert_not_called()
        self.adapter.sync('t', 'running', [], {'id': 1, 'state': 'leased'})
        self.asana.move.assert_called_once_with('t', 'run')
        self.asana.comment.assert_not_called()

    def test_moving_an_active_task_out_of_running_cancels_it(self):
        self.adapter.sections.update(planning='pl')
        self.adapter.names = {'ready': 'Ready', 'running': 'Running', 'review': 'Review', 'planning': 'Planning'}
        rows = [{'id': 5, 'state': 'leased', 'request_key': 'asana:11:ready:s1'},
                {'id': 6, 'state': 'leased', 'request_key': 'asana:12:ready:s1'},
                {'id': 7, 'state': 'unknown', 'request_key': 'asana:13:ready:s1'},
                {'id': 8, 'state': 'queued', 'request_key': 'asana:14:ready:s1'}]
        tasks = {'11': {'memberships': [{'project': {'gid': 'p'}, 'section': {'gid': 'v'}}]},
                 '13': {'memberships': [{'project': {'gid': 'p'}, 'section': {'gid': 'v'}}]},
                 '14': {'memberships': [{'project': {'gid': 'q'}, 'section': {'gid': 'v'}}]}}
        self.asana.task.side_effect = lambda gid: tasks[gid]
        self.hub.call.side_effect = lambda m, path, body=None: (200, {'assignments': rows}) if m == 'GET' else (200, {})
        self.adapter.cancel_moved({'12'})
        posts = [c.args[1] for c in self.hub.call.call_args_list if c.args[0] == 'POST']
        self.assertEqual(posts, ['/v1/assignments/5/cancel'])
        comments = [c.args[1] for c in self.asana.comment.call_args_list]
        self.assertIn('[hq-a5:cancelled]', comments[0])
        self.assertIn('moved to Review', comments[0])
        self.assertIn('[hq-a7:stop-unknown]', comments[1])  # unknown effects: reported, never cancelled or replayed
        # A failed section listing this cycle never reads as "moved away".
        self.hub.call.reset_mock()
        self.adapter.errors = [{'section': 'running', 'error': 'x'}]
        self.adapter.cancel_moved(set())
        self.hub.call.assert_not_called()

    def test_failure_routes_and_quota_unknown_safety(self):
        self.adapter.review = Mock()
        self.asana.task.return_value['memberships'][0]['section']['gid'] = 'run'
        self.hub.call.return_value = (200, {'assignment': {'state': 'deferred', 'brief': 'Original scope'}})
        for state, reason, target in [('failed', 'Content acceptance failed', 'f'),
                                     ('failed', 'Quota exhausted after launch', 'f'),
                                     ('unknown', 'Lease expired', 'f'),
                                     ('completed', None, 'f'), ('deferred', 'rate limit', None)]:
            with self.subTest(state=state, reason=reason):
                self.asana.move.reset_mock()
                self.asana.comment.reset_mock()
                self.adapter.sync('t', 'ready', [], {'id': 1, 'state': state, 'state_reason': reason})
                retained = any('[hq-a1:retained]' in call.args[1] for call in self.asana.comment.call_args_list)
                self.assertEqual(retained, state == 'unknown' or state == 'failed' and 'Quota' in reason)
                if target:
                    self.asana.move.assert_called_once_with('t', target)
                else:
                    self.asana.move.assert_not_called()

    def test_owner_commands_and_guards(self):
        self.adapter.command('t', 'done', 'Owner OK after checking report and artifacts')
        self.asana.move.assert_called_with('t', 'd')
        self.asana.complete.assert_called_once_with('t')
        with self.assertRaises(asana_adapter.AdapterError):
            self.adapter.command('t', 'done')
        self.adapter.command('t', 'failed', 'Content is unsupported by the cited sources')
        self.asana.move.assert_called_with('t', 'f')
        self.assertIn('[hq-a1:content-failed]', self.asana.comment.call_args.args[1])
        self.adapter.assignments.return_value = [{'id': 1, 'state': 'unknown'}]
        with self.assertRaises(asana_adapter.AdapterError):
            self.adapter.command('t', 'ready')
        self.adapter.assignments.return_value = []
        self.adapter.command('t', 'ready')
        self.asana.move.assert_called_with('t', 'r')

    def test_dependency_uses_success_before_done_and_pinned_git(self):
        import base64
        self.hub.call.side_effect = [
            (200, {'attempts': [{'attempt_id': 9, 'report_id': 'HUB-T1-A9'}],
                   'artifacts': [{'name': 'delivery.json', 'attempt_id': 9, 'id': 4}]}),
            (200, {'content_base64': base64.b64encode(json.dumps(
                {'committed': True, 'pushed': True, 'head_commit': 'abc', 'branch': 'hq/a1'}).encode()).decode()})]
        sources = self.adapter.dependency_sources({'dependencies': [{'gid': 'pre'}]})
        self.assertIn('HUB-T1-A9', sources[0])
        self.hub.call.side_effect = None
        self.hub.call.return_value = (200, {'attempts': [{'attempt_id': 9, 'report_id': 'HUB-T1-A9'}], 'artifacts': []})
        self.adapter.attempt_artifacts.return_value = ({}, {'report.md': (None, b'HQ-Outcome: {"status":"incomplete"}')})
        self.assertIsNone(self.adapter.dependency_sources({'dependencies': [{'gid': 'pre'}]}))  # exit 0 alone
        self.assertIn('Git commit abc', sources[1])
        self.asana.complete.assert_not_called()
        for state in ['failed', 'unknown', 'leased', 'deferred', 'queued']:
            self.adapter.assignments.return_value = [{'id': 1, 'state': state}]
            self.assertIsNone(self.adapter.dependency_sources({'dependencies': [{'gid': 'pre'}]}))

    def test_dependency_wait_keeps_identity_and_uses_latest_scope(self):
        info = {'name': 'Draft', 'notes': 'Original scope', 'dependencies': [{'gid': 'pre'}]}
        self.asana.task.return_value = info
        self.adapter.dependency_sources = Mock(return_value=None)
        event = {'gid': 'e', 'created_at': '2026-10-26T00:01:00Z'}
        stories = []
        self.adapter.authorize('t', stories, event, 'asana:t:ready:e', None)
        self.hub.call.assert_not_called()
        self.asana.task.return_value = {'name': 'Changed', 'notes': 'Expanded scope', 'dependencies': []}
        self.adapter.dependency_sources.return_value = ['Prerequisite report pinned']
        self.hub.call.side_effect = [(201, {'task_id': 2}), (201, {'assignment_id': 3})]
        self.adapter.authorize('t', stories, event, 'asana:t:ready:e', None)
        body = self.hub.call.call_args.args[2]
        self.assertEqual(body['request_key'], 'asana:t:ready:e')
        # The wait keeps dependency identity but the owner's latest description is the scope (Ready authorises the task).
        self.assertIn('Expanded scope', body['brief'])
        self.assertNotIn('Original scope', body['brief'])
        self.assertIn('Prerequisite report pinned', body['brief'])

    def test_free_plan_dependency_metadata(self):
        self.assertEqual(self.adapter.dependencies({'notes': 'HQ-Depends-On: 123, 456 123'}), ['123', '456'])
        with self.assertRaises(asana_adapter.AdapterError):
            self.adapter.dependencies({'notes': 'HQ-Depends-On: not-a-gid'})

    def test_content_rejection_blocks_dependency(self):
        self.hub.call.return_value = (200, {'attempts': [{'attempt_id': 9, 'report_id': 'r'}]})
        self.asana.stories.return_value = [{'text': '[hq-a1:content-failed] unsupported claims'}]
        self.assertIsNone(self.adapter.dependency_sources({'dependencies': [{'gid': 'pre'}]}))


class GateTests(unittest.TestCase):
    """Time, approval and combined gates; Coordinator and Asana faked."""
    EVENT = {'gid': 'e', 'created_at': '2026-10-26T00:01:00Z'}
    OWNER = 'u1'

    def setUp(self):
        import datetime as dt
        self.clock = dt.datetime(2026, 10, 27, 7, 59, 59, tzinfo=dt.timezone.utc)
        self.asana, self.hub = Mock(), Mock()
        self.asana.task.return_value = {"notes": "Original scope"}
        self.adapter = asana_adapter.Adapter(self.asana, self.hub,
            {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z', 'owner_gid': self.OWNER}, now=lambda: self.clock)
        self.hub.call.side_effect = lambda m, path, body=None: (201, {'task_id': 2, 'assignment_id': 3})
        self.stories = []

    def run_gate(self, notes, **extra):
        self.asana.task.return_value = {'name': 'T', 'notes': notes, **extra}
        self.hub.call.reset_mock()
        self.asana.comment.reset_mock()
        self.adapter.authorize('t', self.stories, self.EVENT, 'asana:t:ready:e', None)
        return [c.args[1] for c in self.asana.comment.call_args_list]

    def posted(self):
        return [c for c in self.hub.call.call_args_list if c.args[1] == '/v1/assignments']

    def decision(self, text, gid='s1', user=OWNER, **extra):
        return {'gid': gid, 'resource_subtype': 'comment_added', 'text': text, 'created_at': '2026-10-26T10:00:00Z',
                'created_by': {'gid': user}, **extra}

    def test_not_before_boundary_and_offsets(self):
        notes = 'HQ-Not-Before: 2026-10-27T09:00:00+01:00\nscope'  # 08:00:00Z
        comments = self.run_gate(notes)
        self.assertEqual(self.posted(), [])
        self.assertTrue(any('NOT executable' in c for c in comments))
        self.run_gate(notes)  # repeated poll: no duplicate gate comment, still nothing started
        self.assertEqual(self.posted(), [])
        self.assertEqual(sum('NOT executable' in c['text'] for c in self.stories), 1)
        import datetime as dt
        self.clock += dt.timedelta(seconds=1)  # exactly at the boundary
        self.run_gate(notes)
        body = self.posted()[0].args[2]
        self.assertEqual(body['not_before'], '2026-10-27T09:00:00+01:00')
        self.assertIn('HQ-Not-Before', body['brief'])

    def test_time_wait_does_not_repeat_comments_as_clock_advances(self):
        import datetime as dt
        notes = 'HQ-Not-Before: 2026-10-28T09:00:00+01:00'
        self.run_gate(notes)
        self.clock += dt.timedelta(minutes=1)
        self.run_gate(notes)
        self.assertEqual(self.posted(), [])
        self.assertEqual(sum('NOT executable' in c['text'] for c in self.stories), 1)

    def test_invalid_time_never_executes(self):
        for value in ['2026-10-27T09:00:00', '2026-10-27', 'tomorrow', '']:
            with self.subTest(value=value):
                self.stories.clear()
                comments = self.run_gate(f'HQ-Not-Before: {value}')
                self.assertEqual(self.posted(), [])
                self.assertTrue(any('invalid task metadata' in c for c in comments))
        self.stories.clear()
        comments = self.run_gate('HQ-Not-Befor: 2026-10-27T09:00:00Z')  # typo must not run early
        self.assertEqual(self.posted(), [])
        self.assertTrue(any('Unknown HQ directive' in c for c in comments))

    def test_large_snapshot_is_lossless_across_wait(self):
        notes = 'HQ-Depends-On: 55\n' + ('Long scope \"quoted\" \u0142\n' * 700)
        self.adapter.dependency_sources = Mock(return_value=None)
        self.run_gate(notes)
        self.assertEqual(self.posted(), [])
        self.assertTrue(all(len(s['text']) <= 6000 for s in self.stories))
        self.assertTrue(any('snapshot_parts' in s['text'] for s in self.stories))
        count = len(self.stories)
        self.run_gate('Changed scope')
        self.assertEqual(len(self.stories), count)
        self.adapter.dependency_sources.return_value = ['Prerequisite ok']
        self.run_gate('Changed scope')
        self.assertIn('Changed scope', self.posted()[0].args[2]['brief'])
        self.assertNotIn(notes.strip(), self.posted()[0].args[2]['brief'])

    def test_snapshot_part_write_failure_never_authorizes(self):
        self.asana.comment.side_effect = [None, asana_adapter.AdapterError('temporary outage')]
        with self.assertRaises(asana_adapter.AdapterError):
            self.run_gate('HQ-Depends-On: 55\n' + 'x' * 14000)
        self.assertEqual(self.posted(), [])
        self.assertFalse(any('snapshot_parts' in s['text'] for s in self.stories))
        self.asana.comment.side_effect = None
        self.adapter.dependency_sources = Mock(return_value=['Prerequisite ok'])
        self.run_gate('HQ-Depends-On: 55\n' + 'x' * 14000)
        self.assertEqual(len(self.posted()), 1)
        # an immediate dispatch keeps the scope on Coordinator only; no snapshot comments.
        self.assertFalse(any('hq-snapshot' in s['text'] for s in self.stories))

    def test_missing_or_corrupt_snapshot_part_cannot_dispatch(self):
        self.adapter.dependency_sources = Mock(return_value=None)
        self.run_gate('HQ-Depends-On: 55\n' + 'x' * 8000)
        original = list(self.stories)
        self.stories.pop(0)
        with self.assertRaises(asana_adapter.AdapterError):
            self.run_gate('Changed scope')
        self.assertEqual(self.posted(), [])
        self.stories[:] = original
        self.stories[0] = {'text': self.stories[0]['text'] + 'corruption'}
        with self.assertRaises(asana_adapter.AdapterError):
            self.run_gate('Changed scope')
        self.assertEqual(self.posted(), [])

    def test_owner_comments_and_previous_outcome_reach_the_brief(self):
        self.stories[:] = [
            self.decision('OWNER UPDATE: order 53104 exists; the hook skipped pending orders.', gid='c1',
                          created_at='2026-10-26T00:00:30Z'),
            self.decision('[hq-a2:review] HQ assignment 2: incomplete.', gid='c2', created_at='2026-10-26T00:00:40Z'),
            self.decision('Someone else', gid='c3', user='u9', created_at='2026-10-26T00:00:41Z'),
            self.decision('Too old', gid='c4', created_at='2026-10-22T00:00:00Z'),
            self.decision('After the move', gid='c5', created_at='2026-10-26T00:05:00Z')]
        self.adapter.attempt_artifacts = Mock(return_value=({}, {'report.md': (None, b'Did X.\nHQ-Outcome: {"status":"incomplete"}')}))
        self.asana.task.return_value = {'name': 'T', 'notes': 'Scope'}
        self.adapter.authorize('t', self.stories, self.EVENT, 'asana:t:ready:e', {'id': 2, 'state': 'completed'})
        brief = self.posted()[0].args[2]['brief']
        self.assertTrue(brief.index('Scope') < brief.index('Context before this Ready move'))
        self.assertIn('order 53104 exists', brief)
        self.assertIn('Previous assignment 2 (completed)', brief)
        self.assertIn('HQ-Outcome: {"status":"incomplete"}', brief)
        for absent in ('[hq-a2:review]', 'Someone else', 'Too old', 'After the move'):
            self.assertNotIn(absent, brief)

    def test_plain_task_unchanged(self):
        self.run_gate('Just scope. mention.\nHQ-WORKFLOW-02: not a directive')
        self.assertEqual(len(self.posted()), 1)
        self.assertFalse(any('hq-snapshot' in s['text'] for s in self.stories))

    def test_approval_lifecycle(self):
        notes = 'HQ-Approval: deploy1 | Deploy build X to staging only\nbody'
        comments = self.run_gate(notes)
        self.assertEqual(self.posted(), [])
        self.assertTrue(any('hq-approval-request:deploy1:' in c for c in comments))
        digest = self.adapter.approval_hash('deploy1', 'Deploy build X to staging only')
        head = f'HQ-APPROVAL-DECISION deploy1 {digest}'
        cases = [  # (story overrides, executes?)
            (self.decision(f'{head} approve: ok'), True),
            (self.decision(f'{head} approve: ok', user='someone-else'), False),
            (self.decision(f'{head} approve: ok', is_edited=True), False),
            (self.decision(f'{head} approve: ok', resource_subtype='section_changed'), False),
            (self.decision('HQ-APPROVAL-DECISION deploy1 000000000000 approve: other scope'), False),
            (self.decision(f'{head} reject: no'), False),
            (self.decision(f'{head} changes: narrow it'), False)]
        for story, executes in cases:
            with self.subTest(text=story['text'], user=story['created_by']['gid']):
                self.stories[:] = [story]
                messages = self.run_gate(notes)
                self.assertEqual(len(self.posted()), 1 if executes else 0)
                if executes:
                    self.assertFalse(any('hq-approval-request:' in text for text in messages))
        # revoke after approve wins; later re-approve wins again
        first = self.decision(f'{head} approve: ok', gid='a')
        revoke = self.decision(f'{head} revoke: changed my mind', gid='b', created_at='2026-10-26T11:00:00Z')
        self.stories[:] = [first, revoke]
        self.run_gate(notes)
        self.assertEqual(self.posted(), [])
        self.stories.append(self.decision(f'{head} approve: again', gid='c', created_at='2026-10-26T12:00:00Z'))
        self.run_gate(notes)
        self.assertEqual(len(self.posted()), 1)

    def test_approval_requires_configured_owner(self):
        self.adapter.config.pop('owner_gid')
        notes = 'HQ-Approval: a | scope'
        digest = self.adapter.approval_hash('a', 'scope')
        self.stories[:] = [self.decision(f'HQ-APPROVAL-DECISION a {digest} approve: ok')]
        self.run_gate(notes)
        self.assertEqual(self.posted(), [])


    def test_combined_gates_all_required(self):
        notes = 'HQ-Depends-On: 55\nHQ-Not-Before: 2026-10-27T08:00:00Z\nHQ-Approval: a | scope'
        digest = self.adapter.approval_hash('a', 'scope')
        approve = self.decision(f'HQ-APPROVAL-DECISION a {digest} approve: ok')
        self.adapter.dependency_sources = Mock(return_value=None)
        self.stories[:] = [approve]
        self.clock = self.clock.replace(hour=9)
        self.run_gate(notes)
        self.assertEqual(self.posted(), [])  # dependency missing
        self.adapter.dependency_sources.return_value = ['Prerequisite ok']
        self.clock = self.clock.replace(hour=7)
        self.run_gate(notes)
        self.assertEqual(self.posted(), [])  # too early (snapshot keeps the notes)
        self.clock = self.clock.replace(hour=9)
        self.stories[:] = [s for s in self.stories if s is not approve]
        self.run_gate(notes)
        self.assertEqual(self.posted(), [])  # approval missing
        self.stories.append(approve)
        self.run_gate(notes)
        self.assertEqual(len(self.posted()), 1)
        self.assertIn('Prerequisite ok', self.posted()[0].args[2]['brief'])
        self.assertIn('Owner approval a', self.posted()[0].args[2]['brief'])

    def test_failed_quota_unknown_prerequisites_do_not_unblock(self):
        self.stories[:] = []
        for state in ['failed', 'unknown', 'deferred', 'cancelled']:
            with self.subTest(state=state):
                self.adapter.assignments = Mock(return_value=[{'id': 1, 'state': state, 'state_reason': 'quota'}])
                self.run_gate('HQ-Depends-On: 55')
                self.assertEqual(self.posted(), [])

    def test_decision_command_records_owner_comment(self):
        self.asana.me.return_value = {'gid': self.OWNER}
        self.asana.task.return_value = {'notes': 'HQ-Approval: a | scope'}
        self.adapter.command('t', 'approve', 'Owner confirmed in chat', 'a')
        digest = self.adapter.approval_hash('a', 'scope')
        self.asana.comment.assert_called_once_with('t', f'HQ-APPROVAL-DECISION a {digest} approve: Owner confirmed in chat')
        self.asana.me.return_value = {'gid': 'other'}
        with self.assertRaises(asana_adapter.AdapterError):
            self.adapter.command('t', 'approve', 'x', 'a')
        self.asana.me.return_value = {'gid': self.OWNER}
        for args in [('t', 'approve', '', 'a'), ('t', 'approve', 'x', 'missing')]:
            with self.assertRaises(asana_adapter.AdapterError):
                self.adapter.command(*args)


class FollowUpTests(unittest.TestCase):
    def test_follow_up_created_once_in_planning(self):
        from types import SimpleNamespace
        from aihub.asana_adapter import Adapter
        made = []

        class Fake:
            def subtasks(self, task):
                return [{'gid': g, 'notes': f'{k}\n...'} for g, k in made]

            def create_follow_up(self, parent, project, section, key, name, notes):
                made.append((str(100 + len(made)), key))
                return made[-1][0]
        adapter = SimpleNamespace(asana=Fake(), project='p', sections={'planning': 'plan'}, dry_run=False, actions=[])
        report = 'Audit done.\nHQ-Follow-Up: {"name": "Simplify prompts", "notes": "Proposal"}\n'
        first = Adapter.follow_ups(adapter, '9', 40, report)
        second = Adapter.follow_ups(adapter, '9', 40, report)
        self.assertEqual(len(made), 1)
        self.assertEqual(first, second)
        self.assertIn('100', first[0])


class PlanningUpdateTests(unittest.TestCase):
    def test_planning_description_replaced_once_and_only_in_planning(self):
        from types import SimpleNamespace
        from aihub.asana_adapter import Adapter
        sets, comments = [], []
        sections = {'7': 'plan', '8': 'ready'}

        class Fake:
            def task(self, gid):
                return {'notes': 'old', 'memberships': [{'project': {'gid': 'p'}, 'section': {'gid': sections[gid]}}]}

            def stories(self, gid):
                return [{'text': c} for g, c in comments if g == gid]

            def comment(self, gid, text):
                comments.append((gid, text))

            def set_notes(self, gid, notes):
                sets.append((gid, notes))
        adapter = SimpleNamespace(asana=Fake(), project='p', sections={'planning': 'plan'}, dry_run=False, actions=[],
                                  has_marker=Adapter.has_marker)
        adapter.comment_once = lambda *a: Adapter.comment_once(adapter, *a)
        adapter.act = lambda kind, task, info, fn: fn()
        report = ('HQ-Planning-Update: {"task": "7", "notes": "new"}\n'
                  'HQ-Planning-Update: {"task": "8", "notes": "x"}\n')
        Adapter.planning_updates(adapter, '1', 5, report)
        Adapter.planning_updates(adapter, '1', 5, report)
        self.assertEqual(sets, [('7', 'new')])  # once, Planning only; Ready target refused


class DirectDoneTests(unittest.TestCase):
    def test_verified_success_reaches_configured_outcome_without_hq_done(self):
        from unittest.mock import Mock
        from aihub.asana_adapter import Adapter
        merged = {'integrated': True, 'remote_main_verified': True, 'deployments': [{'deployed': True}]}

        def resolve(report, integration=merged, outcome='Done', delivery=None):
            adapter = Adapter(Mock(), Mock(), {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z', 'accepted_outcome': outcome})
            adapter.sections = {'done': 'd', 'to_settle': 't', 'review': 'r'}
            contents = {'report.md': (None, report.encode())}
            if integration is not None:
                contents['integration.json'] = (None, json.dumps(integration).encode())
            if delivery is not None:
                contents['delivery.json'] = (None, json.dumps(delivery).encode())
            adapter.attempt_artifacts = lambda aid: ({}, contents)
            return adapter.completion_target(1)
        ok = '\nHQ-Outcome: {"status":"success"}\n'
        self.assertIsNone(resolve('Fixed.\n'))  # exit 0 without a success claim never closes
        self.assertIsNone(resolve('Analysis only.\nHQ-Outcome: {"status":"incomplete","error":"x"}\n', integration=None))
        self.assertEqual(resolve('Fixed.' + ok), 'done')  # trusted delivery evidence, no HQ-Done needed
        self.assertEqual(resolve('Report only.' + ok, integration=None), 'done')  # completed read-only task
        self.assertIsNone(resolve('Branch only.' + ok, integration=None,
                                  delivery={'committed': True, 'remote_verified': True}))
        self.assertEqual(resolve('Fixed.' + ok, outcome='To Settle'), 'to_settle')
        self.assertEqual(resolve('Fixed.\nHQ-Done: {"risk":"low","check":"x"}' + ok), 'done')
        self.assertEqual(resolve('Fixed.\nHQ-Done: {"risk":"medium","check":"x"}' + ok), 'done')  # self-reported risk never parks
        self.assertEqual(resolve('Fixed.' + ok, {**merged, 'deployments': [{'deployed': False, 'converging': True}]}), 'done')
        self.assertIsNone(resolve('Needs a look.\nHQ-Review: owner decides the wording' + ok))
        self.assertIsNone(resolve('x\nHQ-Outcome: {"status":"blocked"}\n'))
        self.assertIsNone(resolve('Fixed.' + ok, {**merged, 'deployments': [{'deployed': False}]}))
        self.assertIsNone(resolve('Fixed.' + ok, delivery={'read_only_violation': True}))
        self.assertIsNone(resolve('Fixed.' + ok, delivery={'committed': True, 'remote_verified': False}))

    def test_no_diff_continuation_with_reused_predecessor_evidence_completes(self):
        from unittest.mock import Mock
        from aihub.asana_adapter import Adapter
        sha = '2705abb1d0ea106dae6303c98ae9da2f0327b715'
        names = ['hub-adapter', 'hub-worker']
        merged = {'integrated': True, 'remote_main_verified': True, 'main_sha': sha, 'deployed': True, 'pushes': [],
                  'deploy_requested': names, 'deployments': [{'name': n, 'deployed': True} for n in names],
                  'reused_from': {'assignment': 367}}
        adapter = Adapter(Mock(), Mock(), {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z', 'accepted_outcome': 'Done'})
        adapter.sections = {'done': 'd', 'to_settle': 't', 'review': 'r'}
        contents = {'report.md': (None, b'No change.\nHQ-Outcome: {"status":"success"}\n'),
                    'delivery.json': (None, json.dumps({'committed': False, 'changed_files': []}).encode()),
                    'integration.json': (None, json.dumps(merged).encode())}
        adapter.attempt_artifacts = lambda aid: ({}, contents)
        self.assertEqual(adapter.completion_target(1), 'done')


    def test_finish_retries_completion_before_move(self):
        from aihub.asana_adapter import Adapter
        asana = Mock()
        adapter = Adapter(asana, Mock(), {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z'})
        adapter.sections = {'to_settle': 't'}
        asana.complete.side_effect = [RuntimeError('temporary'), None]
        with self.assertRaises(RuntimeError):
            adapter.finish('task', 1, 'to_settle')
        asana.move.assert_not_called()
        adapter.finish('task', 1, 'to_settle')
        asana.move.assert_called_once_with('task', 't')
        self.assertEqual(asana.complete.call_count, 2)

    def test_finish_completes_done_and_to_settle(self):
        from unittest.mock import Mock
        from aihub.asana_adapter import Adapter
        for key, completed in (('done', True), ('to_settle', True)):
            asana = Mock()
            adapter = Adapter(asana, Mock(), {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z'})
            adapter.sections = {'done': 'd', 'to_settle': 't'}
            adapter.finish('task', 1, key)
            asana.move.assert_called_once_with('task', adapter.sections[key])
            self.assertEqual(asana.complete.called, completed)


class ContinuationFixture(unittest.TestCase):
    """exit 0 + incomplete continues once per distinct error; everything else stays in Review."""
    def setUp(self):
        self.asana, self.hub = Mock(), Mock()
        self.asana.task.return_value = {"notes": "Original scope"}
        self.adapter = asana_adapter.Adapter(self.asana, self.hub, {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z'})
        self.adapter.sections = {'ready': 'r', 'running': 'run', 'review': 'v', 'failed': 'f', 'done': 'd'}
        self.adapter.review = Mock()
        self.stories = []
        self.asana.comment.side_effect = lambda task, text: None
        self.created = []
        self.reports = {}

        def call(method, path, body=None):
            if method == 'POST':
                self.created.append(body)
                return 201, {'assignment_id': 100 + len(self.created)}
            # Any later assignment carries the newest continuation brief and key (enough for these checks).
            last = self.created[-1] if self.created else {'request_key': 'asana:t:ready:s1', 'brief': 'Original scope'}
            return 200, {'assignment': {'request_key': last['request_key'], 'task_id': 5, 'brief': last['brief'],
                                        'providers': ['codex'], 'requirements': ['worker:worker-1'],
                                        'access': 'workspace-write', 'timeout_seconds': 3600}}
        self.hub.call.side_effect = call

    def run_attempt(self, aid, report):
        self.adapter.__dict__.pop('_artifact_cache', None)
        self.reports[aid] = report
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, self.reports.get(a, '').encode())})
        self.asana.move.reset_mock()
        before = len(self.created)
        self.adapter.sync('t', 'running', self.stories, {'id': aid, 'state': 'completed'})
        return len(self.created) > before

    @staticmethod
    def incomplete(error, completed, effects='none'):
        return 'Partial.\nHQ-Outcome: ' + json.dumps({'status': 'incomplete', 'error': error, 'completed': completed,
                                                       'pending': ['rest'], 'effects': effects})


class ContinuationTests(ContinuationFixture):
    def test_missing_prior_error_identity_is_a_marker_not_a_stop(self):
        self.assertTrue(self.run_attempt(1, self.incomplete('Pytest import error', ['step 1'])))
        self.reports[1] = 'Partial.\nHQ-Outcome: {"status":"incomplete","completed":["step 1"],"pending":["rest"],"effects":"none"}'
        self.assertTrue(self.run_attempt(101, self.incomplete('deploy hook timeout', ['step 1', 'step 2'])))
        self.assertEqual(self.created[-1]['request_key'], 'asana:t:ready:s1-c1-c101')
        self.assertNotIn('unavailable', json.dumps(self.adapter.review.call_args.args[4]))

    def test_one_continuation_per_ready_move(self):
        self.assertTrue(self.run_attempt(1, self.incomplete('Pytest import error', ['step 1'])))
        self.asana.move.assert_not_called()  # stays Running for the continuation
        first = self.created[-1]
        self.assertIn('execute the first Pending step now', first['brief'])
        self.assertEqual(first['request_key'], 'asana:t:ready:s1-c1')
        self.assertEqual(first['previous_assignment_id'], 1)
        self.assertTrue(first['brief'].startswith('Original scope'))
        self.assertIn('never repeat a commit, deployment or external write', first['brief'])
        self.assertEqual(self.adapter.review.call_args.args[3], 'incomplete')
        self.assertIn('Continuing automatically', self.adapter.review.call_args.args[4][0])
        self.asana.comment.assert_not_called()  # the decision is a line of the review comment only
        # A distinct failure may continue; an already continued failure may not.
        self.assertTrue(self.run_attempt(101, self.incomplete('deploy hook timeout', ['step 1', 'step 2'])))
        self.assertEqual(self.created[-1]['request_key'], 'asana:t:ready:s1-c1-c101')
        self.assertFalse(self.run_attempt(102, self.incomplete('pytest import error', ['step 1', 'step 2'])))
        self.asana.move.assert_called_once_with('t', 'f')
        self.assertIn('already continued', self.adapter.review.call_args.args[4][-1])

    def test_technical_owner_action_is_failed_not_review(self):
        report = 'x\nHQ-Outcome: ' + json.dumps({'status': 'incomplete', 'error': 'pixel id missing', 'completed': ['s'],
                                                  'pending': ['p'], 'effects': 'known',
                                                  'owner_action': 'Create the Pixel ID in Ads Manager'})
        self.assertFalse(self.run_attempt(1, report))
        self.asana.move.assert_called_once_with('t', 'f')
        extra = self.adapter.review.call_args.args[4]
        self.assertIn('Create the Pixel ID in Ads Manager', extra[0])
        self.assertNotIn('Your action:', extra[0])

    def test_owner_amendment_reconciles_blocker_in_bounded_continuation(self):
        self.asana.task.return_value = {'notes': 'Public delivery is authorised.'}
        report = 'HQ-Outcome: ' + json.dumps({'status': 'incomplete', 'error': 'visibility',
            'completed': ['candidate'], 'pending': ['deliver and verify'], 'effects': 'known',
            'owner_action': 'Make repository private'})
        self.assertTrue(self.run_attempt(1, report))
        brief = self.created[-1]['brief']
        self.assertIn('Public delivery is authorised.', brief)
        self.assertIn('First reconcile the reported owner action', brief)
        self.assertIn('Never waive acceptance', brief)
        self.asana.move.assert_not_called()

    def scoped_run(self, notes, state='failed', report='Readback clean.\nHQ-Outcome: {"status":"success"}',
                   error='Requested deployment requires a verified Hub integration.', integration=None, delivery=None):
        """One finished attempt against the current owner description `notes` (the brief is the same text)."""
        self.asana.task.return_value = {'notes': notes}
        self.created[:] = [{'request_key': 'asana:t:ready:s1', 'brief': notes}]
        contents = {'report.md': (None, report.encode()),
                    'delivery.json': (None, json.dumps(delivery if delivery is not None else {'changed_files': []}).encode())}
        if integration is not None:
            contents['integration.json'] = (None, json.dumps(integration).encode())
        self.adapter.__dict__.pop('_artifact_cache', None)
        self.adapter.attempt_artifacts = lambda a: ({'error_summary': error}, contents)
        self.asana.move.reset_mock()
        self.asana.complete.reset_mock()
        self.adapter.sync('t', 'running', self.stories, {'id': 7, 'state': state})

    def test_no_change_run_closes_when_current_scope_no_longer_requires_deploy(self):
        self.scoped_run('Fresh readback only; deploy only if production is stale.')
        self.asana.move.assert_called_once_with('t', 'd')
        self.asana.complete.assert_called_once_with('t')
        self.assertEqual(self.adapter.review.call_args.args[3], 'completed')
        self.assertIn('no longer requires', self.adapter.review.call_args.args[4][0])

    def test_failed_no_change_run_stays_failed_when_scope_still_requires_deploy_or_agent_asks_for_it(self):
        self.scoped_run('HQ-Deploy: hub-adapter\nRead back.')
        self.asana.move.assert_called_once_with('t', 'f')
        self.asana.complete.assert_not_called()
        self.scoped_run('Read back only.', report='x\nHQ-Delivery: {"integrate":"main","deploy":["hub-adapter"]}\nHQ-Outcome: {"status":"success"}')
        self.asana.move.assert_called_once_with('t', 'f')
        self.scoped_run('Read back only.', report='x\nHQ-Outcome: {"status":"incomplete"}')
        self.asana.move.assert_called_once_with('t', 'f')
        self.scoped_run('Read back only.', delivery={'changed_files': ['a.py'], 'committed': True})
        self.asana.move.assert_called_once_with('t', 'f')
        self.scoped_run('Read back only.', error='Deployment or acceptance check failed; see integration.json.')
        self.asana.move.assert_called_once_with('t', 'f')

    def test_superseded_deploy_failure_fails_closed_when_scope_unavailable(self):
        from aihub.asana.common import AdapterError
        self.asana.task.side_effect = AdapterError('unavailable')
        self.adapter.attempt_artifacts = lambda a: ({'error_summary': 'Requested deployment requires a verified Hub integration.'},
            {'report.md': (None, b'HQ-Outcome: {"status":"success"}'), 'delivery.json': (None, b'{"changed_files": []}')})
        with self.assertRaises(AdapterError):
            self.adapter.sync('t', 'running', self.stories, {'id': 7, 'state': 'failed'})
        self.asana.move.assert_not_called()

    def test_completed_run_needs_receipt_for_deploy_the_current_scope_requires(self):
        scope = 'HQ-Deploy: hub-adapter\nPublish the change.'
        merged = {'integrated': True, 'remote_main_verified': True, 'deploy_requested': [], 'deployments': []}
        self.scoped_run(scope, state='completed', integration=merged)  # brief never named the target: no receipt
        self.asana.move.assert_called_once_with('t', 'f')
        self.assertIn('without trusted evidence: hub-adapter', self.adapter.review.call_args.args[4][0])
        self.scoped_run(scope, state='completed', integration=dict(merged, deployments=[{'name': 'other', 'deployed': True}]))
        self.asana.move.assert_called_once_with('t', 'f')
        self.scoped_run(scope, state='completed', integration=dict(merged, deploy_requested=['hub-adapter'],
                                                                   deployments=[{'name': 'hub-adapter', 'deployed': True}]))
        self.asana.move.assert_called_once_with('t', 'd')
        self.scoped_run('Publish nothing.', state='completed')  # nothing owed: unchanged behaviour
        self.asana.move.assert_called_once_with('t', 'd')

    def test_owner_blocker_fails_closed_when_current_scope_unavailable(self):
        from aihub.asana.common import AdapterError
        self.asana.task.side_effect = AdapterError('unavailable')
        report = 'HQ-Outcome: ' + json.dumps({'status': 'incomplete', 'error': 'visibility',
            'completed': ['candidate'], 'pending': ['deliver'], 'effects': 'known',
            'owner_action': 'Make repository private'})
        with self.assertRaises(AdapterError):
            self.run_attempt(1, report)
        self.assertFalse(self.created)
        self.asana.move.assert_not_called()

    def test_stops_without_progress_unknown_effects_review_or_missing_outcome(self):
        self.assertTrue(self.run_attempt(1, self.incomplete('a', ['step 1'])))
        self.created.clear()  # a fresh Ready move (no continuation suffix) for each case below
        cases = [self.incomplete('b', []),                              # no completed step
                 self.incomplete('d', ['step 3']) + '\nHQ-Review: owner must choose the vendor',  # genuine Review
                 'Done, I think.',                                     # exit 0 without an outcome
                 'x\nHQ-Outcome: {"status":"incomplete","completed":["s"],"effects":"none"}']  # no error key
        for n, report in enumerate(cases, 2):
            with self.subTest(report=report[-60:]):
                self.assertFalse(self.run_attempt(n, report))
                # Only the agent's explicit HQ-Review is a decision; every technical stop is Failed.
                self.asana.move.assert_called_once_with('t', 'v' if 'HQ-Review' in report else 'f')
        self.assertEqual(self.adapter.review.call_args_list[2].args[3], 'completed')  # HQ-Review is not "incomplete"

    def test_success_claim_closes_and_post_retry_is_idempotent(self):
        self.assertFalse(self.run_attempt(1, 'All done.\nHQ-Outcome: {"status":"success"}'))
        self.asana.move.assert_called_once_with('t', 'd')
        self.asana.complete.assert_called_once_with('t')
        # A success claim whose trusted delivery failed stays a plain Review, never "incomplete" or continued.
        failed = json.dumps({'integrated': True, 'remote_main_verified': True, 'deployments': [{'deployed': False}]})
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, b'HQ-Outcome: {"status":"success"}'),
                                                         'integration.json': (None, failed.encode())})
        self.asana.move.reset_mock()
        self.adapter.sync('t', 'running', self.stories, {'id': 2, 'state': 'completed'})
        self.asana.move.assert_called_once_with('t', 'f')
        self.assertEqual(self.adapter.review.call_args.args[3], 'completed')
        self.assertEqual(self.created, [])
        # A Coordinator failure after the allowance marker is recorded retries the same continuation, not a "recurrence".
        self.stories.clear()
        calls = self.hub.call.side_effect
        self.hub.call.side_effect = lambda m, p, b=None: (503, {}) if m == 'POST' else calls(m, p, b)
        with self.assertRaises(asana_adapter.AdapterError):
            self.run_attempt(7, self.incomplete('flaky', ['s']))
        self.hub.call.side_effect = calls
        self.assertTrue(self.run_attempt(7, self.incomplete('flaky', ['s'])))


class ContinuationRoutingTests(ContinuationFixture):
    """Needs routing, concrete owner action and trusted delivery in the single continuation."""
    WORKERS = [{'worker_key': 'worker-1', 'capabilities': ['sudo:worker-1:root', 'repo:x']},
               {'worker_key': 'mac', 'capabilities': ['ssh:host-b:alex', 'repo:x']}]

    def setUp(self):
        super().setUp()
        base = self.hub.call.side_effect
        self.workers = json.loads(json.dumps(self.WORKERS))
        self.reqs = ['worker:worker-1']

        def call(method, path, body=None):
            if path == '/v1/workers':
                return 200, {'workers': self.workers}
            status, reply = base(method, path, body)
            if method == 'GET' and not self.created:
                reply['assignment']['requirements'] = self.reqs
            return status, reply
        self.hub.call.side_effect = call
        self.hub.url = 'https://coordinator'

    def report(self, **claim):
        return 'x\nHQ-Outcome: ' + json.dumps({'status': 'incomplete', 'error': 'e', 'completed': ['s'],
                                               'pending': ['rest'], 'effects': 'none', **claim})

    def test_needs_added_when_compatible_pin_kept(self):
        self.assertTrue(self.run_attempt(1, self.report(needs=['sudo:worker-1:root', 'repo:x'])))
        self.assertEqual(self.created[-1]['requirements'], ['worker:worker-1', 'sudo:worker-1:root', 'repo:x'])

    def test_full_sudo_covers_scoped_need(self):
        self.reqs = ['worker:worker-1', 'sudo:worker-1:root']
        self.assertTrue(self.run_attempt(1, self.report(needs=['sudo:worker-1:root:deploy'])))
        self.assertEqual(self.created[-1]['requirements'], ['worker:worker-1', 'sudo:worker-1:root'])

    def test_scoped_sudo_never_satisfies_full(self):
        self.workers[0]['capabilities'] = ['sudo:worker-1:root:deploy']
        self.assertFalse(self.run_attempt(1, self.report(needs=['sudo:worker-1:root'])))
        self.assertIn('sudo:worker-1:root', self.adapter.review.call_args.args[4][0])

    def test_unpinned_routing_and_incompatible_pin(self):
        self.reqs = []
        self.assertTrue(self.run_attempt(1, self.report(needs=['ssh:host-b:alex'])))
        self.created.clear()
        self.reqs = ['worker:worker-1']
        self.assertFalse(self.run_attempt(2, self.report(needs=['ssh:host-b:alex'])))
        extra = self.adapter.review.call_args.args[4]
        self.assertIn('the pin worker:worker-1 prevents the remaining work', extra[0])
        self.asana.move.assert_called_once_with('t', 'f')

    def test_disjoint_workers_report_no_feasible_route(self):
        self.assertFalse(self.run_attempt(1, self.report(needs=['sudo:worker-1:root', 'ssh:host-b:alex'])))
        self.assertIn('no registered worker offers all of', self.adapter.review.call_args.args[4][0])
        self.assertEqual(self.created, [])

    def test_unavailable_worker_is_temporary(self):
        self.workers[0].update(last_seen_at='2020-01-01T00:00:00Z')  # stale, but registered with the capability
        self.assertTrue(self.run_attempt(1, self.report(needs=['sudo:worker-1:root'])))
        self.workers.clear()  # worker list empty/unavailable: Coordinator matches at claim time
        self.created.clear()
        self.assertTrue(self.run_attempt(2, self.report(needs=['sudo:worker-1:root'])))

    def test_invalid_needs_stop_not_retry_unchanged(self):
        for needs in ('repo:x, git-worktree', 'need ssh access', '', '  ', {'a': 1}, [['repo:x']], [5], ['made-up'], ['repo:a'] * 9):
            with self.subTest(needs=needs):
                self.assertFalse(self.run_attempt(1, self.report(needs=needs)))
                self.assertIn('malformed or unregistered needs', self.adapter.review.call_args.args[4][-1])
                self.assertEqual(self.created, [])

    def test_string_and_list_needs_route_to_ssh_worker(self):
        """a single canonical string equals a one-element list; one continuation each."""
        self.reqs = ['repo:ai-ops-hub', 'git-worktree']
        self.workers[0]['capabilities'] = ['repo:ai-ops-hub', 'git-worktree', 'ssh:host-b:alex']
        for n, needs in enumerate(('ssh:host-b:alex', ['ssh:host-b:alex']), 1):
            with self.subTest(needs=needs):
                self.created.clear()
                self.assertTrue(self.run_attempt(n, self.report(needs=needs)))
                self.assertEqual(len(self.created), 1)
                self.assertEqual(self.created[0]['requirements'],
                                 ['repo:ai-ops-hub', 'git-worktree', 'ssh:host-b:alex'])

    def test_conclusive_needs_reroute_without_progress_or_model(self):
        """effects none, completed [], needs ssh:... that a worker offers is rerouted once, no AI, no progress."""
        self.reqs = ['repo:ai-ops-hub', 'git-worktree']
        self.workers[0]['capabilities'] = ['repo:ai-ops-hub', 'git-worktree', 'ssh:host-b:alex']
        self.adapter.advise = Mock(side_effect=AssertionError('no model call for a conclusive reroute'))
        self.assertTrue(self.run_attempt(1, self.report(error='missing_ssh_host_access', completed=[],
                                                        needs=['ssh:host-b:alex'])))
        self.assertEqual(self.created[-1]['requirements'], ['repo:ai-ops-hub', 'git-worktree', 'ssh:host-b:alex'])
        self.assertEqual(len(self.created), 1)

    def test_omitted_needs_inferred_from_evidence_and_offered_label(self):
        """No `needs` key, but the error names a canonical label a registered worker offers: one reroute, no progress, no model."""
        self.reqs = ['repo:ai-ops-hub']
        self.workers[0]['capabilities'] = ['repo:ai-ops-hub', 'ssh:host-b:alex']
        self.adapter.advise = Mock(side_effect=AssertionError('no model call for a conclusive reroute'))
        self.assertTrue(self.run_attempt(1, self.report(error='ssh:host-b:alex access denied', completed=[])))
        self.assertEqual(self.created[-1]['requirements'], ['repo:ai-ops-hub', 'ssh:host-b:alex'])
        # A label no registered worker offers is never inferred into a requirement.
        self.created.clear()
        self.adapter.advise = Mock(return_value=([], False))
        self.assertFalse(self.run_attempt(2, self.report(error='ssh:nowhere:root access denied', completed=[])))
        self.assertEqual(self.created, [])

    def test_same_error_on_a_new_validated_route_is_not_an_identical_retry(self):
        self.assertTrue(self.run_attempt(1, self.report(error='handler missing', completed=['s'])))
        self.assertFalse(self.run_attempt(101, self.report(error='handler missing', completed=['s'])))  # same method
        self.assertIn('already continued', self.adapter.review.call_args.args[4][-1])
        self.assertTrue(self.run_attempt(102, self.report(error='handler missing', completed=['s'], needs=['sudo:worker-1:root'])))
        self.assertEqual(self.created[-1]['requirements'], ['worker:worker-1', 'sudo:worker-1:root'])
        view = self.adapter.assignment_view  # the route is now the task's own: repeating it is identical
        self.adapter.assignment_view = lambda a: (lambda v: {**v, 'assignment': {
            **v['assignment'], 'requirements': ['worker:worker-1', 'sudo:worker-1:root']}})(view(a))
        self.assertFalse(self.run_attempt(103, self.report(error='handler missing', completed=['s'], needs=['sudo:worker-1:root'])))

    def test_needs_already_required_is_not_a_reroute(self):
        self.reqs = ['worker:worker-1', 'sudo:worker-1:root']
        self.assertFalse(self.run_attempt(1, self.report(completed=[], needs=['sudo:worker-1:root'])))
        self.assertEqual(self.created, [])

    def test_stops_preserved_with_needs(self):
        self.assertFalse(self.run_attempt(2, self.report(completed=[])))  # no progress and no routing gap: still stops
        self.assertFalse(self.run_attempt(3, self.report(needs=['repo:x'], owner_action='Do it')))
        self.assertEqual(self.created, [])

    def test_verified_delivery_replaces_stale_pending(self):
        merged = {'integrated': True, 'remote_main_verified': True, 'main_sha': 'a' * 40,
                  'deployments': [{'name': 'hub-worker', 'deployed': True, 'deploy_proof': {'deployed_sha': 'a' * 40}},
                                  {'name': 'hub-adapter', 'converging': True}]}
        text = self.report(pending=['Merge to main', 'Deploy hub-worker', 'Deploy hub-adapter',
                                    'Run the regression tests', 'Deploy other-worker'])
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, text.encode()),
                                                         'integration.json': ({'id': 2025}, json.dumps(merged).encode())})
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp:
            marker = Path(tmp, 'DEPLOYED_SHA')
            self.adapter.config['deployed_sha_file'] = str(marker)
            self.adapter.sync('t', 'running', self.stories, {'id': 1, 'state': 'completed'})
            self.assertEqual(self.created, [])  # still converging: hold, no new assignment
            marker.write_text('a' * 40)
            self.adapter.sync('t', 'running', self.stories, {'id': 1, 'state': 'completed'})
        brief = self.created[-1]['brief']
        self.assertIn('private main ' + 'a' * 40, brief)
        self.assertIn('/v1/artifacts/2025', brief)
        self.assertIn('verified running hub-adapter', brief)
        self.assertIn('Pending: ["Run the regression tests", "Deploy other-worker"]', brief)

    def test_unverified_delivery_keeps_pending(self):
        merged = {'integrated': True, 'remote_main_verified': False, 'deployments': [{'name': 'hub-worker', 'deployed': False}]}
        text = self.report(pending=['Merge to main', 'Deploy hub-worker', 'Verify hub-worker'])
        self.adapter.attempt_artifacts = lambda a: ({}, {'report.md': (None, text.encode()),
                                                         'integration.json': (None, json.dumps(merged).encode())})
        self.adapter.sync('t', 'running', self.stories, {'id': 1, 'state': 'completed'})
        self.assertIn('Pending: ["Merge to main", "Deploy hub-worker", "Verify hub-worker"]', self.created[-1]['brief'])


class RetryAuthorizationTests(unittest.TestCase):
    def test_retry_parks_and_preserves_dependency_notes(self):
        from unittest import mock
        asana, hub = mock.Mock(), mock.Mock()
        asana.sections.return_value = [{'name': n, 'gid': n.lower()} for n in
                                       ('Ready', 'Running', 'Review', 'Planning')]
        asana.task.return_value = {'notes': 'HQ-Access: read-only\nHQ-Depends-On: 77\n',
                                   'memberships': [{'project': {'gid': 'p'}, 'section': {'gid': 'ready'}}]}
        asana.stories.return_value = [{'gid': 's1', 'resource_subtype': 'section_changed', 'text': '',
                                       'created_at': '2026-10-27T00:00:00Z', 'new_section': {'gid': 'ready'}}]
        hub.call.return_value = (200, {'assignments': [{'id': 40, 'state': 'failed', 'request_key': 'asana:t:ready:s1'}]})
        adapter = asana_adapter.Adapter(asana, hub, {'project_gid': 'p', 'workspace_gid': 'w',
                                                     'since': '2026-01-01T00:00:00Z'})
        adapter.command('t', 'ready', 'Owner: resume after blocker')
        asana.set_notes.assert_not_called()
        asana.subtasks.assert_not_called()
        comments = [c.args[1] for c in asana.comment.call_args_list]
        self.assertTrue(any(c.startswith('[hq-parked:s1]') for c in comments))
        self.assertEqual([c.args[1] for c in asana.move.call_args_list], ['planning', 'ready'])
        stories = asana.stories.return_value + [{'text': c} for c in comments]
        self.assertEqual(adapter.fresh_event(stories, stories[0])['gid'], 's1-r1')



if __name__ == '__main__':
    unittest.main()


class RoutingTests(unittest.TestCase):
    """Provider routing, access levels, error isolation and Planning transitions; Asana and Coordinator faked."""
    EVENT = {'gid': 'e', 'created_at': '2026-10-26T00:01:00Z'}

    def setUp(self):
        self.asana, self.hub = Mock(), Mock()
        self.asana.task.return_value = {"notes": "Original scope"}
        self.adapter = asana_adapter.Adapter(self.asana, self.hub, {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z',
                                                                    'owner_gid': 'u1'})
        self.adapter.sections = {'ready': 'r', 'running': 'run', 'review': 'v', 'failed': 'f', 'planning': 'pl'}
        self.hub.call.side_effect = lambda m, path, body=None: (201, {'task_id': 2, 'assignment_id': 3})
        self.stories = []

    def config_comments(self):
        return [c.args[1] for c in self.asana.comment.call_args_list if '[hq-config:' in c.args[1]]

    def authorize(self, notes):
        self.stories.clear()  # each call is a fresh Ready event without an earlier snapshot
        self.asana.task.return_value = {'name': 'T', 'notes': notes}
        self.hub.call.reset_mock()
        self.asana.comment.reset_mock()
        self.asana.move.reset_mock()
        self.adapter.authorize('t', self.stories, self.EVENT, 'asana:t:ready:e', None)
        posted = [c.args[2] for c in self.hub.call.call_args_list if c.args[1] == '/v1/assignments']
        return posted[0] if posted else None

    def test_agent_selection(self):
        cases = [('', ['claude', 'codex']), ('HQ-Agent: auto', ['claude', 'codex']),
                 ('HQ-Agent: codex', ['codex', 'claude']), ('HQ-Agent: claude', ['claude', 'codex']),
                 ('HQ-Agent: codex\nHQ-Agent-Strict: true', ['codex']),
                 ('HQ-Agent: claude\nHQ-Agent-Strict: true', ['claude']),
                 ('HQ-Agent: Codex\nHQ-Agent-Strict: false', ['codex', 'claude']),
                 ('Preferred executor: Codex', ['claude', 'codex'])]  # prose is not routing
        for notes, providers in cases:
            with self.subTest(notes=notes):
                self.assertEqual(self.authorize(notes)['providers'], providers)

    def test_invalid_routing_is_a_config_error(self):
        for notes in ['HQ-Agent: gemini', 'HQ-Agent-Strict: maybe', 'HQ-Agent-Strict: true', 'HQ-Agent: codex\nHQ-Agent: claude',
                      'HQ-Access: root', 'HQ-Live-Change: deploy | prod | x | today | none']:
            with self.subTest(notes=notes), self.assertRaises(asana_adapter.ConfigError):
                self.adapter.routing({'notes': notes}, {'approvals': {}})
        self.adapter.defaults['providers'] = ['claude']
        with self.assertRaises(asana_adapter.ConfigError):
            self.adapter.routing({'notes': 'HQ-Agent: codex'}, {'approvals': {}})

    def test_identical_duplicate_directives_are_collapsed_once_with_a_note(self):
        single = 'HQ-Agent: codex\nHQ-Access: workspace-write\nHQ-Requires: api:github\nHQ-Worker: worker-1\nHQ-Integrate: main'
        base = self.authorize(single)
        posted = self.authorize(single + '\n' + single.replace('codex', 'Codex ').replace('worker-1', 'WORKER-1'))
        self.assertIsNotNone(posted)
        for field in ('providers', 'access', 'requirements'):
            self.assertEqual(posted[field], base[field])
        self.assertEqual(self.config_comments(), [])
        self.asana.move.assert_not_called()
        notes = [c.args[1] for c in self.asana.comment.call_args_list if '[hq-normalised:e]' in c.args[1]]
        self.assertEqual(len(notes), 1)
        self.assertIn('HQ-Agent', notes[0])
        self.assertIn('Ignored identical duplicate', posted['brief'])
        # raw owner text is untouched in the brief; a second poll with the marker posts no second note
        self.assertEqual(posted['brief'].count('HQ-Worker: WORKER-1'), 1)
        self.asana.comment.reset_mock()
        self.adapter.authorize('t', self.stories, self.EVENT, 'asana:t:ready:e', None)
        self.assertFalse([c for c in self.asana.comment.call_args_list if '[hq-normalised' in c.args[1]])

    def test_unnormalised_duplicates_still_park(self):
        for notes in ['HQ-Agent: codex\nHQ-Agent: claude', 'HQ-Requires: api:github\nHQ-Requires: API:github',
                      'HQ-Requires: api:github\nHQ-Requires: api:github web:search', 'HQ-Integrate: main\nHQ-Integrate: MAIN',
                      'HQ-Not-Before: 2030-01-01T00:00:00Z\nHQ-Not-Before: 2030-01-02T00:00:00Z',
                      'HQ-Approval: a1 | scope one\nHQ-Approval: a1 | scope two',
                      'HQ-Approval: a1 | scope one\nHQ-Approval: a1 | Scope one',
                      'HQ-Agent: codex\nHQ-Agent: codex\nHQ-Typo: x', 'HQ-Agent: codex\nHQ-Agent: codex\nHQ-Access: root']:
            with self.subTest(notes=notes):
                self.assertIsNone(self.authorize(notes))
                self.assertEqual(len(self.config_comments()), 1)

    def test_duplicate_gates_identical_accepted_distinct_approvals_kept(self):
        gates = self.adapter.gates({'notes': 'HQ-Not-Before: 2030-01-01T00:00:00Z\nHQ-Not-Before: 2030-01-01T00:00:00Z\n'
                                             'HQ-Approval: a1 | do x\nHQ-Approval:  a1 |  do x \nHQ-Approval: a2 | do y'})
        self.assertEqual(gates['approvals'], {'a1': 'do x', 'a2': 'do y'})
        self.assertEqual(gates['normalised'], ['HQ-Not-Before', 'HQ-Approval a1'])
        self.assertEqual(self.adapter.gates({'notes': 'HQ-Approval: a1 | x'})['normalised'], [])

    def test_known_site_capability_is_routed_from_the_start_only_when_a_worker_offers_it(self):
        label = 'ssh:host-b:alex'
        self.adapter.config['site_requirements'] = {'shop.example.org': label}
        route = lambda notes: self.adapter.routing({'name': 'Fix', 'notes': notes}, {'approvals': {}})  # noqa: E731
        self.hub.call.side_effect = lambda m, p, b=None: (200, {'workers': [{'worker_key': 'worker-1', 'capabilities': [label, 'repo:ai-ops-hub', 'git-worktree']}]})
        self.assertIn(label, route('Site: https://shop.example.org/')['requirements'])
        self.assertNotIn(label, route('Site: https://example.org/')['requirements'])
        self.hub.call.side_effect = lambda m, p, b=None: (200, {'workers': [{'worker_key': 'worker-1', 'capabilities': ['repo:ai-ops-hub', 'git-worktree']}]})
        self.assertNotIn(label, route('Site: https://shop.example.org/')['requirements'])  # no gap is created

    def test_hq_deploy_routes_to_a_worker_with_the_hook_only_when_one_offers_it(self):
        hook = 'deploy:production'
        route = lambda notes: self.adapter.routing({'name': 'Fix', 'notes': notes}, {'approvals': {}})  # noqa: E731
        base = ['repo:ai-ops-hub', 'git-worktree']
        self.hub.call.side_effect = lambda m, p, b=None: (200, {'workers': [
            {'worker_key': 'worker-1', 'capabilities': base + [hook, 'deploy:staging']}, {'worker_key': 'worker-2', 'capabilities': base}]})
        self.assertIn(hook, route('HQ-Deploy: staging, Production')['requirements'])
        self.assertNotIn(hook, route('No deploy here')['requirements'])
        self.hub.call.side_effect = lambda m, p, b=None: (200, {'workers': [{'worker_key': 'worker-2', 'capabilities': base}]})
        self.assertNotIn(hook, route('HQ-Deploy: production')['requirements'])  # no gap is created

    def test_hq_worker_selects_host_independently_of_agent(self):
        route = lambda notes: self.adapter.routing({'notes': notes}, {'approvals': {}})  # noqa: E731
        plain = route('')
        self.assertFalse([r for r in plain['requirements'] if r.startswith('worker:')], 'no directive: automatic selection')
        worker_1 = route('HQ-Worker: worker-1')
        self.assertEqual(worker_1['requirements'], plain['requirements'] + ['worker:worker-1'])
        self.assertEqual(worker_1['providers'], plain['providers'])
        both = route('HQ-Worker: worker-1\nHQ-Agent: codex\nHQ-Agent-Strict: true')
        self.assertEqual((both['providers'], both['requirements'][-1]), (['codex'], 'worker:worker-1'))
        self.assertIn('worker worker-1', both['line'][0])
        with self.assertRaisesRegex(asana_adapter.ConfigError, 'not a registered worker; known: worker-1, worker-2'):
            route('HQ-Worker: nowhere')
        with self.assertRaises(asana_adapter.ConfigError):
            route('HQ-Worker: worker-1\nHQ-Worker: worker-2')
        self.assertEqual(route('HQ-Worker: worker-1\nHQ-Worker: worker-1')['requirements'], worker_1['requirements'])

    def test_hq_worker_trailing_sentence_mark_is_tolerated_only_for_exact_ids(self):
        route = lambda notes: self.adapter.routing({'notes': notes}, {'approvals': {}})  # noqa: E731
        for notes in ('HQ-Worker: worker-1.', 'HQ-Worker: worker-1,', 'HQ-Worker: worker-1'):
            self.assertEqual(route(notes)['requirements'][-1], 'worker:worker-1')
        for notes in ('HQ-Worker: worker-1o.', 'HQ-Worker: worker-1..', 'HQ-Worker: .', 'HQ-Worker: worker-1;'):
            with self.assertRaisesRegex(asana_adapter.ConfigError, 'not a registered worker'):
                route(notes)

    def test_hq_worker_missing_provider_capability_is_reported(self):
        self.adapter.config['workers'] = {'worker-1': {'providers': ['claude']}, 'edge': {}}
        route = lambda notes: self.adapter.routing({'notes': notes}, {'approvals': {}})  # noqa: E731
        with self.assertRaisesRegex(asana_adapter.ConfigError, 'HQ-Worker worker-1 lacks capability cli:codex'):
            route('HQ-Worker: worker-1\nHQ-Agent: codex\nHQ-Agent-Strict: true')
        self.assertEqual(route('HQ-Worker: worker-1\nHQ-Agent: codex')['providers'], ['codex', 'claude'])  # fallback stays on worker-1
        self.assertEqual(route('HQ-Worker: edge')['requirements'][-1], 'worker:edge')

    def test_directive_trailing_a_sentence_is_honoured(self):
        # Assignment 192: the pin ended the last paragraph and was ignored, so the task ran on worker-2.
        notes = 'Wynik po polsku: odnośnik.\n\nNie modyfikować środowisk ani innych gałęzi. HQ-Worker: worker-1'
        self.assertEqual(self.authorize(notes)['requirements'][-1], 'worker:worker-1')
        route = lambda notes: self.adapter.routing({'notes': notes}, {'approvals': {}})  # noqa: E731
        self.assertEqual(route('Done! HQ-Agent: codex\nHQ-Agent-Strict: true')['providers'], ['codex'])
        for prose in ('Add HQ-Worker: worker-1 to pin it.', 'Pin with `HQ-Worker: worker-1`.', 'x.HQ-Worker: worker-1'):
            with self.subTest(prose=prose):  # prose mentioning a directive mid-sentence stays prose
                self.assertFalse([r for r in route(prose)['requirements'] if r.startswith('worker:')])
        with self.assertRaisesRegex(asana_adapter.ConfigError, 'not a registered worker'):
            route('Pinned. HQ-Worker: nowhere')  # an invalid trailing pin fails loudly instead of being ignored
        with self.assertRaisesRegex(asana_adapter.ConfigError, 'HQ-Not-Before'):
            self.adapter.gates({'notes': 'Later. HQ-Not-Before: tomorrow'})

    def test_hq_worker_unavailable_waits_and_gates_accept_directive(self):
        self.assertEqual(self.authorize('HQ-Worker: worker-1')['requirements'][-1], 'worker:worker-1')

    def test_ready_authorizes_live_change_without_extra_metadata_or_approval(self):
        self.assertEqual(self.authorize('')['access'], 'workspace-write')
        self.assertEqual(self.authorize('HQ-Access: read-only')['access'], 'read-only')
        live = 'HQ-Access: live-change\nHQ-Live-Change: restart | coordinator | hub-asana.timer | 2026-10-27 | tests green'
        self.stories.clear()
        self.assertEqual(self.authorize(live)['access'], 'workspace-write')
        self.stories.clear()
        self.assertEqual(self.authorize('HQ-Access: live-change')['access'], 'workspace-write')
        self.stories.clear()
        self.assertIsNone(self.authorize('HQ-Access: live-change\nHQ-Approval: ok | restart timer'), 'explicit approval gate is preserved')
        # With record and approval the owner decision gate still holds the dispatch.
        self.stories.clear()
        self.assertIsNone(self.authorize(live + '\nHQ-Approval: ok | restart hub-asana.timer on coordinator'))
        self.assertIn('approval ok', ' '.join(c.args[1] for c in self.asana.comment.call_args_list))

    def test_config_error_comments_once_and_moves_to_planning(self):
        self.assertIsNone(self.authorize('HQ-Depends-On: abc'))
        self.assertEqual(len(self.config_comments()), 1)
        text = self.config_comments()[-1]
        self.assertIn('HQ-Depends-On requires numeric', text)
        self.assertIn('[hq-config:e]', text)
        self.asana.move.assert_called_once_with('t', 'pl')
        self.assertEqual([c for c in self.hub.call.call_args_list if c.args[1] == '/v1/assignments'], [])

    def test_planning_move_failure_retries_without_duplicate_comment(self):
        self.asana.move.side_effect = asana_adapter.AdapterError('Asana POST: HTTP 500')
        self.asana.task.return_value = {'name': 'T', 'notes': 'HQ-Not-Before: tomorrow'}
        with self.assertRaises(asana_adapter.AdapterError):
            self.adapter.authorize('t', self.stories, self.EVENT, 'k', None)
        self.assertEqual(len(self.config_comments()), 1)
        # Next poll: handle() sees the marker, retries only the move.
        self.adapter.assignments = Mock(return_value=[])
        self.asana.stories.return_value = self.stories
        self.asana.move.side_effect = None
        self.stories.append({'resource_subtype': 'section_changed', 'gid': 'e', 'created_at': self.EVENT['created_at'],
                             'new_section': {'gid': 'r'}})
        self.adapter.handle('t', 'ready')
        self.assertEqual(len(self.config_comments()), 1)
        self.asana.move.assert_called_with('t', 'pl')
        self.assertEqual(self.asana.move.call_count, 2)

    def test_reentry_after_config_error_is_a_fresh_authorization(self):
        """HQ-DISPATCH-04: the owner's corrected re-entry may be coalesced into the old Ready story."""
        self.adapter.since = asana_adapter.parse_time('2026-10-26T00:00:00Z')
        self.stories[:] = [{'resource_subtype': 'section_changed', 'gid': 'e', 'created_at': self.EVENT['created_at'],
                            'new_section': {'gid': 'r'}}]
        notes = {'v': 'HQ-Agent: nonsense'}
        self.asana.task.side_effect = lambda *a, **k: {'name': 'T', 'notes': notes['v']}
        self.asana.stories.return_value = self.stories
        assignments = []
        self.adapter.assignments = Mock(side_effect=lambda t: list(assignments))
        poll = lambda: self.adapter.handle('t', 'ready')  # noqa: E731
        poll()  # original invalid config: one comment, one move, one park marker
        self.assertEqual((len(self.config_comments()), self.asana.move.call_count), (1, 1))
        self.assertIn('[hq-config:e]', self.config_comments()[0])
        self.asana.move.reset_mock(); self.asana.comment.reset_mock()
        # Unchanged old authorization re-polled while still in Ready (failed-move case): no new comment, no dispatch.
        self.stories[:] = [s for s in self.stories if '[hq-parked' not in s.get('text', '')]
        poll()
        self.assertEqual(self.config_comments(), [])  # only the missing park marker is posted
        self.assertEqual([c for c in self.hub.call.call_args_list if c.args[1] == '/v1/tasks'], [])
        self.asana.move.reset_mock(); self.asana.comment.reset_mock()
        # Owner corrects the notes and moves it to Ready; Asana reports the same story: dispatches once.
        notes['v'] = 'HQ-Agent: claude\nHQ-Agent-Strict: true\nHQ-Access: workspace-write'
        poll()
        self.asana.move.assert_not_called()
        created = [c for c in self.hub.call.call_args_list if c.args[1] == '/v1/assignments' and c.args[0] == 'POST']
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].args[2]['request_key'], 'asana:t:ready:e-r1')
        assignments.append({'id': 3, 'request_key': 'asana:t:ready:e-r1', 'state': 'queued'})
        self.hub.call.side_effect = lambda m, path, body=None: (200, {'assignment': {
            'state': 'queued', 'brief': created[0].args[2]['brief']}}) if m == 'GET' else (201, {'assignment_id': 3})
        for _ in range(2):  # duplicate polls: same authorization, no second attempt
            poll()
        self.assertEqual(len([c for c in self.hub.call.call_args_list
                              if c.args[1] == '/v1/assignments' and c.args[0] == 'POST']), 1)
        self.asana.move.assert_not_called()

    def refuse(self, error, status=409):
        def call(method, path, body=None):
            if path == '/v1/tasks':
                return 201, {'task_id': 2}
            return status, {'error': error}
        self.hub.call.side_effect = call

    def test_permanent_blocks_move_to_planning_once(self):
        cases = [('completed', {'completed': True}, None),
                 ('oversize', {'notes': 'x' * 33000}, None),
                 ('reconcile', {}, 'reconcile_required'), ('closed', {}, 'open_task_not_found'),
                 ('refused', {}, 'bad_request')]
        for name, info, error in cases:
            with self.subTest(name):
                self.stories.clear()
                self.asana.comment.reset_mock()
                self.asana.move.reset_mock()
                self.asana.task.return_value = {'name': 'T', 'notes': '', **info}
                if error:
                    self.refuse(error)
                self.adapter.authorize('t', self.stories, self.EVENT, 'k', {'id': 1})
                self.assertEqual(len(self.config_comments()), 1)
                self.assertIn('[hq-config:e]', self.config_comments()[-1])
                self.asana.move.assert_called_once_with('t', 'pl')

    def test_permanent_block_move_retried_without_new_attempt_or_comment(self):
        self.refuse('reconcile_required')
        self.asana.task.return_value = {'name': 'T', 'notes': ''}
        self.asana.move.side_effect = asana_adapter.AdapterError('Asana POST: HTTP 500')
        with self.assertRaises(asana_adapter.AdapterError):
            self.adapter.authorize('t', self.stories, self.EVENT, 'k', {'id': 1})
        self.hub.call.reset_mock()
        self.adapter.assignments = Mock(return_value=[])
        self.asana.stories.return_value = self.stories
        self.asana.move.side_effect = None
        self.stories.append({'resource_subtype': 'section_changed', 'gid': 'e', 'created_at': self.EVENT['created_at'],
                             'new_section': {'gid': 'r'}})
        self.adapter.handle('t', 'ready')
        self.assertEqual(len(self.config_comments()), 1)
        self.assertEqual(self.hub.call.call_count, 0)  # no new task or assignment
        self.assertEqual(self.asana.move.call_count, 2)  # 1 failed + retry; a later Ready is a fresh authorization

    def test_previous_assignment_active_waits_in_ready(self):
        self.refuse('previous_assignment_active')
        self.asana.task.return_value = {'name': 'T', 'notes': ''}
        self.adapter.authorize('t', self.stories, self.EVENT, 'k', {'id': 1})
        self.adapter.authorize('t', self.stories, self.EVENT, 'k', {'id': 1})
        self.assertEqual(self.asana.comment.call_count, 1)
        self.assertIn('[hq-waiting:e]', self.asana.comment.call_args.args[1])
        self.asana.move.assert_not_called()

    def test_coordinator_transport_failure_stays_in_ready(self):
        self.hub.call.side_effect = lambda m, p, b=None: (503, {})
        self.asana.task.return_value = {'name': 'T', 'notes': ''}
        with self.assertRaises(asana_adapter.AdapterError):
            self.adapter.authorize('t', self.stories, self.EVENT, 'k', None)
        self.asana.move.assert_not_called()
        self.asana.comment.assert_not_called()

    def cycle(self, tasks, handler):
        self.asana.sections.return_value = [{'name': n, 'gid': g} for n, g in
                                            [('Ready', 'r'), ('Running', 'run'), ('Review', 'v'), ('Planning', 'pl')]]
        self.asana.section_tasks.side_effect = lambda s: [{'gid': g} for g in tasks.get(s, [])]
        self.adapter.handle = Mock(side_effect=handler)
        return self.adapter.run_once()

    def test_one_bad_task_does_not_abort_the_cycle(self):
        seen = []

        def handler(task, section):
            seen.append((task, section))
            if task == 'bad':
                raise asana_adapter.AdapterError('Coordinator GET /v1/assignments: HTTP 503')
            if task == 'weird':
                raise KeyError('x')
        self.cycle({'r': ['bad', 'weird', 'good'], 'run': ['active']}, handler)
        self.assertEqual(seen, [('bad', 'ready'), ('weird', 'ready'), ('good', 'ready'), ('active', 'running')])
        self.assertEqual([e['task'] for e in self.adapter.errors], ['bad', 'weird'])
        self.asana.move.assert_not_called()  # transient errors never move tasks or spend authorization

    def test_section_listing_outage_still_processes_running(self):
        seen = []
        self.asana.sections.return_value = [{'name': n, 'gid': g} for n, g in
                                            [('Ready', 'r'), ('Running', 'run'), ('Review', 'v')]]

        def tasks(section):
            if section == 'r':
                raise asana_adapter.AdapterError('Asana unreachable')
            return [{'gid': 'active'}]
        self.asana.section_tasks.side_effect = tasks
        self.adapter.handle = Mock(side_effect=lambda t, s: seen.append((t, s)))
        self.adapter.run_once()
        self.assertEqual(seen, [('active', 'running')])
        self.assertEqual(self.adapter.errors[0]['section'], 'ready')

    def test_transient_error_leaves_task_in_ready(self):
        self.asana.task.side_effect = asana_adapter.AdapterError('Asana unreachable: URLError')
        with self.assertRaises(asana_adapter.AdapterError) as caught:
            self.adapter.authorize('t', self.stories, self.EVENT, 'k', None)
        self.assertNotIsInstance(caught.exception, asana_adapter.ConfigError)
        self.asana.move.assert_not_called()
        self.asana.comment.assert_not_called()

    def test_unavailable_provider_waits_in_coordinator(self):
        """Strict routing sends one provider only; Coordinator's `no_available_provider` leaves it queued (see protocol tests)."""
        body = self.authorize('HQ-Agent: codex\nHQ-Agent-Strict: true')
        self.assertEqual(body['providers'], ['codex'])
        self.assertIn('Routing: agent codex (strict)', body['brief'])


class CapabilityRequirementTests(unittest.TestCase):
    """HQ-Requires routes between workers; an invalid label parks the task in Planning."""

    setUp = RoutingTests.setUp
    authorize = RoutingTests.authorize
    EVENT = RoutingTests.EVENT

    def test_hq_requires_routes_and_invalid_labels_park_in_planning(self):
        original = list(self.adapter.defaults['requirements'])
        self.assertEqual(self.authorize('HQ-Requires: github-api, ssh:boiler:u1 api:github')['requirements'],
                         original + ['api:github', 'ssh:boiler:u1'])
        for value in ('', ',', 'Asana', 'root', 'api:madeup'):
            self.asana.move.reset_mock()
            self.assertIsNone(self.authorize('HQ-Requires: ' + value))
            self.asana.move.assert_called_once_with('t', 'pl')
        self.assertEqual(self.authorize('ordinary task')['requirements'], original)




def test_verification_only_pending_closes_on_trusted_deploy_evidence():
    import json
    from aihub.asana.completion import CompletionMixin as C
    claim = {'status': 'incomplete', 'effects': 'known', 'pending': ['Post-deploy verification of the rollout']}
    ok = {'integration.json': (None, json.dumps({'deployments': [
        {'name': 'coordinator', 'deployed': True, 'deploy_proof': {'deployed_sha': 'a' * 40}},
    ]}).encode())}
    assert C.verification_only(claim, ok)
    for bad in ({'deployments': [{'name': 'coordinator', 'deployed': False, 'converging': True}]},
                {'deployments': [{'name': 'coordinator', 'deployed': True}], 'deploy_error': 'x'}, {}):
        assert not C.verification_only(claim, {'integration.json': (None, json.dumps(bad).encode())})
    assert not C.verification_only(claim, {})
    assert not C.verification_only(dict(claim, pending=['Fix the bug']), ok)
    assert not C.verification_only(dict(claim, effects='unknown'), ok)
    assert not C.verification_only(dict(claim, owner_action='Approve deployment'), ok)
    assert not C.verification_only(claim, {'integration.json': (
        None, json.dumps({'deployments': [{'name': 'coordinator', 'deployed': True}]}).encode())})


def _pending_run(pending, deployments, sha='2705abb1d0ea106dae6303c98ae9da2f0327b715'):
    import json
    from aihub.asana.completion import CompletionMixin as C
    merged = {'integrated': True, 'remote_main_verified': True, 'main_sha': sha, 'deployments': deployments}
    contents = {'integration.json': (None, json.dumps(merged).encode()),
                'delivery.json': (None, json.dumps({'committed': True, 'pushed': True, 'remote_verified': True}).encode())}
    claim = {'status': 'incomplete', 'effects': 'known', 'pending': pending}
    return C, claim, contents


def test_remaining_integration_and_deploy_pending_is_covered():
    sha = '2705abb1d0ea106dae6303c98ae9da2f0327b715'
    deployed = [{'name': n, 'deployed': True, 'deploy_proof': {'deployed_sha': sha}} for n in ('hub-adapter', 'hub-worker')]
    C, claim, contents = _pending_run(['wrapper integration into private main',
                                       'deploy hub-adapter and hub-worker and verify SHA'], deployed)
    assert C.verification_only(claim, contents)
    assert C.reconcile_pending(claim['pending'], contents)[1] == []


def test_proven_worker_delivery_leaves_second_host_check_and_functional_acceptance_pending():
    sha = '2705abb1d0ea106dae6303c98ae9da2f0327b715'
    C, claim, contents = _pending_run(
        ['Merge into main', 'Deploy hub-worker', 'Verify deployment on Worker2', 'Functional acceptance of the new routing',
         'Deploy hub-worker at ' + '0' * 12, 'Merge into main and deploy hub-worker-2', 'Merge into release',
         'Verify that routing selects the correct worker', 'verify one scheduled run on Coordinator',
         'Verify deployed completion behavior with isolated fixtures'],
        [{'name': 'hub-worker', 'deployed': True, 'deploy_proof': {'deployed_sha': sha}}])
    assert not C.verification_only(claim, contents)
    assert C.reconcile_pending(claim['pending'], contents)[1] == claim['pending'][2:]
    _, converging = _pending_run(['Deploy hub-worker'], [{'name': 'hub-worker', 'deployed': False, 'converging': True}])[1:]
    assert C.reconcile_pending(['Deploy hub-worker'], converging)[1] == ['Deploy hub-worker']


def test_deploy_proof_revision_must_match_the_requested_target():
    sha = '2705abb1d0ea106dae6303c98ae9da2f0327b715'
    C, claim, contents = _pending_run(
        ['Deploy hub-worker at ' + sha[:12]],
        [{'name': 'hub-worker', 'deployed': True, 'deploy_proof': {'deployed_sha': 'a' * 40}},
         {'name': 'hub-adapter', 'deployed': True, 'deploy_proof': {'deployed_sha': sha}}])
    assert not C.verification_only(claim, contents)


def test_legacy_wrapper_error_gets_no_keyword_promotion():
    """The coarse keyword match is gone: `delivery_pending_wrapper` is judged like any other legacy pending list."""
    sha = 'b16914cc7e811291bf4628efa895aa3776872cc0'
    dep = [{'name': 'hub-adapter', 'deployed': True, 'deploy_proof': {'deployed_sha': sha}}]
    C, claim, contents = _pending_run(['merge into main', 'deploy to hub-adapter'], dep, sha)
    claim = dict(claim, error='delivery_pending_wrapper')
    assert C.verification_only(claim, contents)  # explicit receipts-covered wording (reconcile_pending)
    for item in ('Fix the deploy script, then deploy', 'merge conflict repair in main', 'wrapper to converge'):
        assert not C.verification_only(dict(claim, pending=[item]), contents)
    assert not C.verification_only(dict(claim, pending=claim['pending'] + ['fix failing tests']), contents)
    assert not C.verification_only(dict(claim, effects='unknown'), contents)
    assert not C.verification_only(dict(claim, owner_action='approve'), contents)


class SyncBoundaryTests(unittest.TestCase):
    """Real `sync` path with disposable fixtures: no live writes, assignments counted."""
    SHA = 'c' * 40

    def run_sync(self, report, merged, delivery=None, deployed_sha=None, state='completed', workers=None):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock
        from aihub.asana_adapter import Adapter
        asana, hub = Mock(), Mock()
        config = {'project_gid': 'p', 'since': '2026-10-26T00:00:00Z', 'accepted_outcome': 'Done'}
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        if deployed_sha is not None:
            Path(tmp.name, 'DEPLOYED_SHA').write_text(deployed_sha)
            config['deployed_sha_file'] = str(Path(tmp.name, 'DEPLOYED_SHA'))
        a = Adapter(asana, hub, config)
        a.sections = {'done': 'd', 'to_settle': 't', 'review': 'r', 'running': 'x', 'failed': 'f'}
        a.names = {}
        contents = {'report.md': (None, report.encode())}
        if merged is not None:
            contents['integration.json'] = (None, json.dumps(merged).encode())
        contents['delivery.json'] = (None, json.dumps(delivery or {}).encode())
        a.attempt_artifacts = lambda aid: ({}, contents)
        a.delta_continuation = lambda *args: False
        a.advisor_outcome = lambda *args: None
        a.advise = lambda *args: ([], False)
        a.advisor_digest = lambda aid, final: []
        a.continue_assignment = Mock(return_value=None)
        a.hub_call = Mock(return_value=(200, {'assignment': {'request_key': 'k', 'brief': 'Original scope'}}))
        asana.task.return_value = {'notes': 'Original scope'}
        a.continuation_stop = Mock(return_value='stop')
        a.review = Mock()
        a.registered_workers = lambda: workers or []
        a.sync('t1', 'running', [], {'id': 7, 'state': state})
        return a, asana

    ok = '\nHQ-Outcome: {"status":"success"}\n'

    def merged(self, **more):
        dep = {'name': 'hub-adapter', 'deployed': True, 'deploy_proof': {'deployed_sha': self.SHA, 'acceptance': 'x'}}
        return {'integrated': True, 'remote_main_verified': True, 'main_sha': self.SHA, 'deployments': [dep], **more}

    def test_structured_success_with_receipts_closes_without_new_assignment(self):
        a, asana = self.run_sync('Done.' + self.ok, self.merged())
        asana.complete.assert_called_once()
        asana.move.assert_called_once()
        a.continue_assignment.assert_not_called()
        a.sync('t1', 'done', [], {'id': 7, 'state': 'completed'})  # duplicate poll: Asana-side move/complete are idempotent
        a.continue_assignment.assert_not_called()

    def test_converging_coordinator_waits_running_then_closes(self):
        converging = self.merged(deployments=[{'name': 'hub-adapter', 'deployed': False, 'converging': True}])
        a, asana = self.run_sync('Done.' + self.ok, converging, deployed_sha='d' * 40)
        asana.complete.assert_not_called(); asana.move.assert_not_called(); a.continue_assignment.assert_not_called()
        a.review.assert_not_called()
        a, asana = self.run_sync('Done.' + self.ok, converging, deployed_sha=self.SHA)
        asana.complete.assert_called_once()

    def test_converging_workers_wait_for_reported_code_then_close(self):
        conv = self.merged(deployments=[{'name': 'hub-worker', 'deployed': False, 'converging': True}])

        def fleet(*codes, main=None):
            def w(i, code):
                labels = ['deploy:hub-worker', f'health:v1:ts:{int(time.time())}'] + ([f'health:v1:code:{code}'] if code else []) \
                    + ([f'health:v1:main:{main}'] if main else [])
                return {'worker_key': f'w{i}', 'capabilities': labels}
            return [w(i, c) for i, c in enumerate(codes)] + [{'worker_key': 'other', 'capabilities': ['repo:x']}]
        new, old = self.SHA[:12], 'd' * 12
        for workers in ([], fleet(new, None), fleet(new, old), fleet(old, new)):  # missing, silent, stale: wait, no new attempt
            a, asana = self.run_sync('Done.' + self.ok, conv, workers=workers)
            asana.complete.assert_not_called(); a.continue_assignment.assert_not_called(); a.review.assert_not_called()
        for workers in (fleet(new, new), fleet('e' * 12, 'e' * 12, main='e' * 12)):  # exact, or a later main already running
            a, asana = self.run_sync('Done.' + self.ok, conv, workers=workers)
            asana.complete.assert_called_once()

    def test_stale_registration_or_malformed_receipt_holds_and_revision_label_proves_convergence(self):
        conv = self.merged(deployments=[{'name': 'hub-worker', 'deployed': False, 'converging': True}])
        now = int(time.time())
        fleet = lambda ts, labels: [{'worker_key': 'w', 'capabilities': ['deploy:hub-worker', f'health:v1:ts:{ts}', *labels]}]
        code = f'health:v1:code:{self.SHA[:12]}'
        for workers in (fleet(now - 3600, [code]), fleet(now, [])):  # stale ts, no revision: cannot prove convergence
            a, asana = self.run_sync('Done.' + self.ok, conv, workers=workers)
            asana.complete.assert_not_called()
        revision = [f'health:v1:revision:{now}.{self.SHA}']  # one compact label carries timestamp and revision
        a, asana = self.run_sync('Done.' + self.ok, conv, workers=[
            {'worker_key': 'w', 'capabilities': ['deploy:hub-worker', *revision]}])
        asana.complete.assert_called_once()
        _, asana = self.run_sync('Done.' + self.ok, {'deployments': 'x', 'integrated': True})  # malformed: hold, never close
        asana.complete.assert_not_called()

    def test_expired_convergence_fails_actionably_and_converged_pending_verification_closes(self):
        conv = self.merged(deployments=[{'name': 'hub-worker', 'deployed': False, 'converging': True}])
        a, asana = self.run_sync('Done.' + self.ok, conv, workers=[])
        a.convergence_expired = lambda aid: True
        a.move_terminal = Mock()
        a.review = Mock()
        a.sync('t', 'running', [], {'id': 1, 'state': 'completed'})
        a.move_terminal.assert_called_once_with('t', 1, 'failed')
        a.review.assert_called_once()
        # An incomplete run whose only pending item is the verification of a target that has since converged is a success.
        claim = {'status': 'incomplete', 'effects': 'known', 'pending': ['Deploy hub-worker']}
        contents = {'integration.json': (None, json.dumps(conv).encode()), 'delivery.json': (None, b'{}')}
        self.assertFalse(a.verification_only(claim, contents))
        self.assertTrue(a.verification_only(claim, contents, converged=True))

    def test_converging_coordinator_requires_readable_marker(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as tmp:
            self.adapter = asana_adapter.Adapter(Mock(), Mock(), {
                'project_gid': 'p', 'since': '2026-10-26T00:00:00Z',
                'deployed_sha_file': str(Path(tmp) / 'missing')})
            merged = self.merged(deployments=[{'name': 'hub-adapter', 'converging': True}])
            self.adapter.attempt_artifacts = Mock(return_value=({}, {
                'integration.json': (None, json.dumps(merged).encode())}))
            self.assertTrue(self.adapter.convergence_pending(1))

    def test_bad_receipts_never_close(self):
        for merged in (self.merged(deployments=[{'name': 'hub-adapter', 'deployed': False}]),
                       self.merged(deploy_error='x'), self.merged(remote_main_verified=False)):
            _, asana = self.run_sync('Done.' + self.ok, merged)
            asana.complete.assert_not_called()

    def test_mixed_pending_with_deploy_words_is_not_promoted(self):
        report = ('x\nHQ-Outcome: {"status":"incomplete","error":"delivery_pending_wrapper","completed":["a"],'
                  '"pending":["fix the deploy hook and merge the retry"],"effects":"known"}\n')
        a, asana = self.run_sync(report, self.merged())
        asana.complete.assert_not_called()
        a.continuation_stop.assert_called()

    def test_owner_action_and_unknown_effects_stay_blocking(self):
        for extra in ('"owner_action":"approve"', '"effects":"unknown"'):
            report = ('x\nHQ-Outcome: {"status":"incomplete","error":"e","completed":["a"],'
                      f'"pending":["merge into main"],"effects":"known",{extra}}}\n')
            _, asana = self.run_sync(report, self.merged())
            asana.complete.assert_not_called()


class JobClaimTest(unittest.TestCase):
    """A report-less script job's own result.json is the outcome claim."""
    DOC = {'job': 'selftest.echo', 'exit_code': 0, 'status': 'complete', 'summary': 'ok', 'artifacts': [],
           'cost_class': 'script', 'detail': {}}

    def claim(self, **change):
        from aihub.asana.completion import CompletionMixin
        return CompletionMixin.job_claim({'result.json': ({}, json.dumps({**self.DOC, **change}).encode())})

    def test_complete_exit_zero_is_success(self):
        self.assertEqual(self.claim()['status'], 'success')

    def test_failures_and_malformed_results_give_no_claim(self):
        for change in ({'status': 'incomplete'}, {'status': 'blocked'}, {'exit_code': 1}, {'job': 'unknown.job'}, {'status': 'weird'}):
            self.assertEqual(self.claim(**change), {}, change)
        from aihub.asana.completion import CompletionMixin
        self.assertEqual(CompletionMixin.job_claim({}), {})
