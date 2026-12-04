"""Authorisation guard before every external write: lease, token, cancel, Hub reachability, local flags."""
import base64
import json

from aihub import worker_client as wc
from tests import test_git_delivery as base

git = base.git

LIVE = (200, {'state': 'leased', 'cancel_requested': False})


class DeliveryGuard(base.GitDelivery):
    def reply(self, *replies):
        """Heartbeat replies in order (last repeats); an Exception instance is raised as a transport failure."""
        seq, calls = list(replies), []

        def post(path, body, method='POST'):
            calls.append((path, body))
            item = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(item, Exception):
                raise item
            return item
        self.worker.api.post = post
        self.worker.auth_retry_delay = 0
        return calls

    def branch_pushed(self):
        return bool(git('ls-remote', 'origin', 'refs/heads/hq/a7-t9-attempt-3', cwd=self.clone))

    def test_valid_lease_delivers_and_checks_the_exact_attempt(self):
        calls = self.reply(LIVE)
        workdir, artifacts = self.task_branch()
        status, _, _ = self.deliver(workdir, artifacts)
        self.assertEqual(status, 'completed')
        self.assertEqual(calls[0], ('/v1/worker/attempts/3/heartbeat', {'fencing_token': 'tok'}))
        self.assertGreaterEqual(len(calls), 2)  # branch push and main push each re-check

    def assert_blocked_branch(self, *replies, flags=None):
        self.reply(*replies)
        self.worker.fence_flags.update(flags or {})
        workdir, info = self.worker.prepare_workspace(self.assignment, 3)
        (workdir / 'a.md').write_text('x\n')
        arts = self.worker.finish_workspace(workdir, info, self.assignment, 3, True)
        delivery = json.loads(base64.b64decode(next(a for a in arts if a['name'] == 'delivery.json')['content_base64']))
        self.assertTrue(delivery['committed'])  # local work preserved
        self.assertFalse(delivery['pushed'])
        self.assertIn('Authorisation lost', delivery['push_error'])
        self.assertFalse(self.branch_pushed())
        self.assertEqual(git('log', '-1', '--format=%H', cwd=workdir), delivery['head_commit'])

    def test_stale_token_blocks_branch_push(self):
        self.assert_blocked_branch((409, {'error': 'stale_fencing_token'}))

    def test_lost_lease_blocks_branch_push(self):
        self.assert_blocked_branch((409, {'error': 'lease_lost'}))

    def test_cancel_requested_with_http_200_blocks(self):
        self.assert_blocked_branch((200, {'state': 'leased', 'cancel_requested': True}))

    def test_missing_cancel_field_or_state_fails_closed(self):
        self.assert_blocked_branch((200, {'state': 'leased'}))

    def test_hub_unavailable_fails_closed_after_one_check_retry(self):
        self.assert_blocked_branch(wc.TransportError('down'))
        # a single blip is absorbed by the bounded retry
        self.reply(wc.TransportError('blip'), LIVE)
        self.assertIsNone(self.worker.authorization_lost())

    def test_local_flags_block_without_asking_the_hub(self):
        for flag in ('cancelled', 'fenced'):
            calls = self.reply(LIVE)
            self.worker.fence_flags[flag] = True
            self.assertIsNotNone(self.worker.authorization_lost())
            self.assertEqual(calls, [])
            self.worker.fence_flags[flag] = False

    def test_loss_before_main_push_keeps_branch_and_leaves_main(self):
        workdir, artifacts = self.task_branch()
        before = self.main()
        self.reply(wc.TransportError('down'))
        status, error, extra = self.deliver(workdir, artifacts)
        record = self.record(extra)
        self.assertEqual(status, 'failed')
        self.assertFalse(record['integrated'])
        self.assertIn('Authorisation lost', record['integration_error'])
        self.assertEqual(self.main(), before)

    def test_loss_between_integration_and_deploy_reports_partial_receipt(self):
        workdir, artifacts = self.task_branch()
        self.assignment['brief'] = 'HQ-Integrate: main\nHQ-Deploy: example-worker'
        ran = []
        self.worker.deploy_hooks = {'example-worker': '/bin/true'}
        self.worker.deploy = lambda *a: ran.append(a) or {'deployed': True}
        # live for branch+main push, then the lease is lost at the deploy check
        self.reply(LIVE, (409, {'error': 'lease_lost'}))
        orig = self.worker.integrate

        def integrate(*a):
            out = orig(*a)
            self.worker.api.post = lambda *x, **k: (409, {'error': 'lease_lost'})
            return out
        self.worker.integrate = integrate
        status, error, extra = self.deliver(workdir, artifacts)
        record = self.record(extra)
        self.assertEqual(status, 'failed')
        self.assertTrue(record['integrated'])
        self.assertFalse(record['deployed'])
        self.assertEqual(ran, [])
        self.assertIn('Authorisation lost', record['deploy_error'])
        self.assertEqual(record['main_sha'], self.main())

    def test_no_attempt_context_fails_closed(self):
        self.worker.fence = None
        self.assertEqual(self.worker.authorization_lost(), 'no attempt lease context')


# Inherited fixtures only; the base class' own tests run in test_git_delivery.
for _name in [n for n in dir(base.GitDelivery) if n.startswith('test_')]:
    setattr(DeliveryGuard, _name, None)


# Inherited tests already run in their own module; this class only adds its own.
for _name in [n for n in dir(base.GitDelivery) if n.startswith('test_')]:
    setattr(DeliveryGuard, _name, None)
