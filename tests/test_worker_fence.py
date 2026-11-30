"""Worker self-fencing: silent lease expiry stops the agent; stale tokens cannot deliver."""
import tempfile
import threading
import unittest
from unittest.mock import patch

from aihub import worker_client


class FakeApi:
    def __init__(self, reply):
        self.reply, self.calls = reply, 0
        self.base_url, self.token = 'https://hub.example', 'fixture-token'

    def post(self, path, body):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class FenceTest(unittest.TestCase):
    def worker(self, tmp, api, run):
        return worker_client.Worker(api, tmp + '/state', tmp, [], ['codex'], heartbeat_seconds=0.05,
                                    lease_seconds=0.2, preflight=lambda p: None, run=run)

    def test_silent_lease_expiry_kills_agent_and_blocks_delivery(self):
        killed = threading.Event()

        def run(args, cwd, env, timeout, on_start=None):
            on_start(object())
            self.assertTrue(killed.wait(5))
            return -9, '', '', False
        claim = {'assignment': {'access': 'read-only', 'brief': 'x', 'task_id': 1, 'id': 1, 'timeout_seconds': 60,
                                'brief_sha256': 'a'}, 'provider': 'codex', 'attempt_id': 1, 'fencing_token': 't'}
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker_client.dispatch, '_kill_group',
                                                                  lambda p: killed.set()):
            worker = self.worker(tmp, FakeApi(worker_client.TransportError('down')), run)
            result = worker.execute(claim)
        self.assertTrue(killed.is_set())
        self.assertEqual(result['body']['outcome'], 'failed')
        self.assertIn('self-fenced', result['body']['error'])

    def test_heartbeat_continues_through_long_synchronous_delivery(self):
        import time
        api = FakeApi((200, {}))
        seen = {}

        def deliver(*args, **kwargs):
            before = api.calls
            time.sleep(0.3)
            seen['beats'] = api.calls - before
            return 'completed', None, []
        claim = {'assignment': {'access': 'workspace-write', 'brief': 'x', 'task_id': 1, 'id': 1, 'timeout_seconds': 60,
                                'brief_sha256': 'a'}, 'provider': 'codex', 'attempt_id': 1, 'fencing_token': 't'}
        with tempfile.TemporaryDirectory() as tmp:
            def run(args, cwd, env, timeout, on_start=None):
                on_start(object())
                return 0, '', '', False
            worker = self.worker(tmp, api, run)
            worker.push = True
            git = {'branch': 'b', 'head_commit': 'h'}
            with patch.object(worker, 'prepare_workspace', lambda a, n: (tmp, git)), \
                    patch.object(worker, 'finish_workspace', lambda *a: [worker._artifact('delivery.json', '{}', 'application/json')]), \
                    patch.object(worker, 'deliver', deliver):
                result = worker.execute(claim)
        self.assertGreaterEqual(seen['beats'], 3)  # beats every 0.05 s while delivery runs, after the agent exited
        self.assertEqual(result['body']['outcome'], 'completed')

    def test_agent_env_carries_worker_api_for_history_reads(self):
        seen = {}

        def run(args, cwd, env, timeout, on_start=None):
            seen.update(env)
            return 0, '', '', False
        claim = {'assignment': {'access': 'read-only', 'brief': 'x', 'task_id': 1, 'id': 1, 'timeout_seconds': 60,
                                'brief_sha256': 'a'}, 'provider': 'codex', 'attempt_id': 1, 'fencing_token': 't'}
        api = FakeApi((200, {}))
        with tempfile.TemporaryDirectory() as tmp:
            self.worker(tmp, api, run).execute(claim)
        self.assertEqual((seen.get('HQ_WORKER_URL'), seen.get('HQ_WORKER_TOKEN')), ('https://hub.example', 'fixture-token'))


if __name__ == '__main__':
    unittest.main()
