"""HQ-GIT-01: trusted worker-side integration to private main and deployment hook (no network, no PHP)."""
import base64
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from aihub import dispatch, worker_client as wc

ENV = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@x', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@x')


def git(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True).stdout.strip()


class GitDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.origin, seed, self.clone = root / 'origin.git', root / 'seed', root / 'repo'
        git('init', '--quiet', '--bare', '-b', 'main', str(self.origin))
        git('init', '--quiet', '-b', 'main', str(seed))
        (seed / 'README.md').write_text('hub\n')
        git('add', '.', cwd=seed)
        git('commit', '--quiet', '-m', 'init', cwd=seed)
        git('push', '--quiet', str(self.origin), 'main', cwd=seed)
        git('clone', '--quiet', str(self.origin), str(self.clone))
        (root / 'work').mkdir()
        self.worker = wc.Worker(wc.Api('http://x', 't', allow_http=True), root / 'state', root / 'work', ['claude'],
                                repo=self.clone, push=True, preflight=lambda p: None)
        # A live lease: every external write is preceded by the authorisation heartbeat (see tests/test_delivery_guard.py).
        self.worker.fence, self.worker.fence_flags = (3, 'tok'), {'cancelled': False, 'fenced': False}
        self.worker.api.post = lambda path, body, method='POST': (200, {'state': 'leased', 'cancel_requested': False})
        self.assignment = {'id': 7, 'task_id': 9, 'brief': 'HQ-Integrate: main', 'brief_sha256': 'a' * 64,
                           'timeout_seconds': 30, 'request_key': 'asana:123:ready:456'}

    def task_branch(self, name='docs/new.md', text='new\n'):
        """Do what the wrapper does for an attempt: worktree, change, commit, push the hq/ branch."""
        wd = self.worker
        workdir, info = wd.prepare_workspace(self.assignment, 3)
        (workdir / name).parent.mkdir(exist_ok=True)
        (workdir / name).write_text(text)
        artifacts = wd.finish_workspace(workdir, info, self.assignment, 3, True)
        return workdir, artifacts

    def test_project_git_does_not_inherit_hub_ssh_override(self):
        with patch.dict(os.environ, {'GIT_SSH_COMMAND': 'false'}):
            # A false SSH command would make an SSH operation fail; inspect the exact subprocess environment.
            with patch('aihub.worker_client.subprocess.run') as run:
                run.return_value.returncode = 0
                run.return_value.stdout = ''
                self.worker._git('ls-remote', 'example', hub_key=False)
                self.assertNotIn('GIT_SSH_COMMAND', run.call_args.kwargs['env'])
                self.worker._git('ls-remote', 'origin')
                self.assertEqual(run.call_args.kwargs['env']['GIT_SSH_COMMAND'], 'false')

    def test_prestart_quota_is_recognised_only_for_an_untouched_workspace(self):
        workdir, info = self.worker.prepare_workspace(self.assignment, 3)
        self.assertTrue(self.worker._untouched(workdir, info))
        (workdir / 'a.md').write_text('x\n')
        self.assertFalse(self.worker._untouched(workdir, info), 'an edit means work started')
        git('add', '.', cwd=workdir)
        git('commit', '--quiet', '-m', 'agent', cwd=workdir)
        self.assertFalse(self.worker._untouched(workdir, info), 'a commit means work started')

    def test_agent_own_commit_is_delivered(self):
        workdir, info = self.worker.prepare_workspace(self.assignment, 3)
        (workdir / 'a.md').write_text('x\n')
        git('add', '.', cwd=workdir)
        git('commit', '--quiet', '-m', 'agent', cwd=workdir)
        art = self.worker.finish_workspace(workdir, info, self.assignment, 3, True)
        d = json.loads(base64.b64decode(next(a for a in art if a['name'] == 'delivery.json')['content_base64']))
        self.assertEqual(d['changed_files'], ['a.md'])
        self.assertTrue(d['remote_verified'])

    def test_successful_live_change_does_not_invent_deployment_blocker(self):
        self.assignment.update(access='workspace-write', timeout_seconds=30,
            brief='HQ-Access: live-change\nHQ-Live-Change: harden | client server | nginx | today | rollback\n'
                  'HQ-Approval: owner\nHQ-Review: backup requires owner judgment')
        def run(args, cwd, env, timeout, on_start=None):
            self.assertNotIn('GIT_SSH_COMMAND', env)
            Path(args[args.index('-o') + 1]).write_text('nginx changed; nginx -t passed; HTTP 404 verified.\n'
                                                       'HQ-Review: backup requires owner judgment')
            return 0, 'checked', 'checked', False
        self.worker.run = run
        with patch.dict(os.environ, {'GIT_SSH_COMMAND': 'false'}):
            result = self.worker.execute(dict(assignment=self.assignment, provider='codex',
                                             attempt_id=3, fencing_token='fixture'))
        self.assertEqual(result['body']['outcome'], 'completed')
        self.assertNotIn('incomplete-work.json', [a['name'] for a in result['artifacts']])
        report = next(a for a in result['artifacts'] if a['name'] == 'report.md')
        self.assertIn('HQ-Review: backup', base64.b64decode(report['content_base64']).decode())

    def main(self):
        return git('rev-parse', 'main', cwd=self.origin)

    def other_commit(self, name, text):
        other = Path(self.tmp.name) / 'other'
        if not other.exists():
            git('clone', '--quiet', str(self.origin), str(other))
        (other / name).write_text(text)
        git('add', '.', cwd=other)
        git('commit', '--quiet', '-m', 'other', cwd=other)
        git('push', '--quiet', 'origin', 'main', cwd=other)

    def deliver(self, workdir, artifacts):
        return self.worker.deliver(workdir, self.assignment, 3, artifacts)

    def record(self, extra):
        return json.loads(base64.b64decode(extra[0]['content_base64']))

    def test_merges_branch_into_main_and_reads_back_remote(self):
        workdir, artifacts = self.task_branch()
        before = self.main()
        status, error, extra = self.deliver(workdir, artifacts)
        self.assertEqual((status, error), ('completed', None))
        record = self.record(extra)
        self.assertTrue(record['integrated'] and record['remote_main_verified'])
        self.assertEqual(record['main_sha'], self.main())
        self.assertNotEqual(before, self.main())
        self.assertEqual(git('show', 'main:docs/new.md', cwd=self.origin), 'new')
        self.assertEqual(git('rev-list', '--count', f'{before}..main', cwd=self.origin), '1')  # one commit per change
        self.assertIn(f"HQ-Attempt-Head: {json.loads(base64.b64decode(artifacts[-1]['content_base64']))['head_commit']}",
                      git('log', '-1', '--format=%B', 'main', cwd=self.origin))

    def test_read_only_audit_delivers_own_report_but_not_target_changes(self):
        workdir, info = self.worker.prepare_workspace(self.assignment, 3)
        own = workdir / 'reports/hq-attempts/HUB-T9-A3'
        own.mkdir(parents=True)
        (own / 'report.md').write_text('audit\n')
        (workdir / 'README.md').write_text('tampered\n')  # inspected source must stay untouched
        artifacts = self.worker.finish_workspace(workdir, info, self.assignment, 3, False)
        delivery = json.loads(base64.b64decode(next(a['content_base64'] for a in artifacts if a['name'] == 'delivery.json')))
        self.assertTrue(delivery['committed'] and delivery['remote_verified'] and delivery['read_only_violation'])
        self.assertEqual(delivery['changed_files'], ['reports/hq-attempts/HUB-T9-A3/report.md'])
        status, error, extra = self.deliver_ro(workdir, artifacts)
        self.assertEqual((status, error), ('completed', None))
        self.assertEqual(git('show', 'main:reports/hq-attempts/HUB-T9-A3/report.md', cwd=self.origin), 'audit')
        self.assertEqual(git('show', 'main:README.md', cwd=self.origin), 'hub')

    def test_read_only_never_deploys(self):
        self.assignment['brief'] = 'HQ-Integrate: main\nHQ-Deploy: worker-1'
        workdir, info = self.worker.prepare_workspace(self.assignment, 3)
        (workdir / 'reports/hq-attempts/HUB-T9-A3').mkdir(parents=True)
        (workdir / 'reports/hq-attempts/HUB-T9-A3/report.md').write_text('x\n')
        artifacts = self.worker.finish_workspace(workdir, info, self.assignment, 3, False)
        status, error, extra = self.deliver_ro(workdir, artifacts)
        self.assertEqual((status, error), ('completed', None))
        self.assertFalse(self.record(extra)['deploy_requested'])

    def deliver_ro(self, workdir, artifacts):
        return self.worker.deliver(workdir, self.assignment, 3, artifacts, write=False)

    def test_is_idempotent_when_main_already_contains_branch(self):
        workdir, artifacts = self.task_branch()
        self.deliver(workdir, artifacts)
        first = self.main()
        status, _, extra = self.deliver(workdir, artifacts)
        self.assertEqual(status, 'completed')
        self.assertTrue(self.record(extra)['idempotent'])
        self.assertEqual(self.main(), first)

    def test_preserves_newer_unrelated_main_work(self):
        workdir, artifacts = self.task_branch()
        self.other_commit('newer.md', 'x\n')
        self.assertEqual(self.deliver(workdir, artifacts)[0], 'completed')
        files = git('ls-tree', '-r', '--name-only', 'main', cwd=self.origin)
        self.assertIn('newer.md', files)
        self.assertIn('docs/new.md', files)

    def test_conflict_leaves_main_unchanged_and_requests_blocker(self):
        workdir, artifacts = self.task_branch('README.md', 'task side\n')
        self.other_commit('README.md', 'main side\n')
        before = self.main()
        status, error, extra = self.deliver(workdir, artifacts)
        self.assertEqual(status, 'failed')
        self.assertIn('conflict', self.record(extra)['integration_error'])
        self.assertEqual(self.main(), before)

    def test_lint_findings_never_block_integration(self):
        self.worker.pre_integration_check = True
        workdir, artifacts = self.task_branch('aihub/bad.py', 'import os\nprint(undefined_name)\n')
        self.assertEqual(self.deliver(workdir, artifacts)[:2], ('completed', None))

    def test_syntax_error_is_refused_and_main_unchanged(self):
        workdir, artifacts = self.task_branch('aihub/broken.py', 'def f(:\n')
        before = self.main()
        status, error, extra = self.deliver(workdir, artifacts)
        self.assertEqual(status, 'failed')
        self.assertIn('SyntaxError', self.record(extra)['integration_error'])
        self.assertEqual(self.main(), before)

    BAD_TEST = 'import unittest\n\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.fail("boom")\n'

    def test_failing_changed_test_is_ignored_unless_check_enabled(self):
        workdir, artifacts = self.task_branch('tests/test_bad.py', self.BAD_TEST)
        self.assertEqual(self.deliver(workdir, artifacts)[:2], ('completed', None))

    def test_failing_changed_test_blocks_when_check_enabled(self):
        self.worker.pre_integration_check = True
        workdir, artifacts = self.task_branch('tests/test_bad.py', self.BAD_TEST)
        before = self.main()
        status, error, extra = self.deliver(workdir, artifacts)
        self.assertEqual(status, 'failed')
        self.assertIn('boom', self.record(extra)['integration_error'])
        self.assertEqual(self.main(), before)

    def test_integrate_off_never_touches_main(self):
        workdir, artifacts = self.task_branch()
        before = self.main()
        self.assignment['brief'] = 'HQ-Integrate: off'
        self.assertEqual(self.deliver(workdir, artifacts)[:3], ('completed', None, []))
        self.assertEqual(self.main(), before)

    def test_changeset_mismatch_is_refused(self):
        workdir, artifacts = self.task_branch()
        delivery = json.loads(base64.b64decode(artifacts[-1]['content_base64']))
        delivery['changed_files'].append('docs/other.md')
        forged = [wc.Worker._artifact('delivery.json', json.dumps(delivery), 'application/json')]
        before = self.main()
        status, _, extra = self.deliver(workdir, forged)
        self.assertEqual(status, 'failed')
        self.assertEqual(self.main(), before)

    def hook(self, body):
        path = Path(self.tmp.name) / 'hook.sh'
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(0o755)
        return str(path)

    def test_deploy_requires_matching_sha_proof_and_acceptance(self):
        self.assignment['brief'] = 'HQ-Integrate: main\nHQ-Deploy: coordinator-test'
        workdir, artifacts = self.task_branch()
        self.worker.deploy_hooks = {'coordinator-test': self.hook(
            'echo noise\necho "{\\"deployed_sha\\": \\"$1\\", \\"acceptance\\": \\"version endpoint\\"}"\n')}
        status, error, extra = self.deliver(workdir, artifacts)
        self.assertEqual((status, error), ('completed', None))
        record = self.record(extra)
        self.assertTrue(record['deployed'])
        self.assertEqual(record['deploy_proof']['deployed_sha'], self.main())

    def test_wrong_deploy_proof_or_missing_hook_fails_after_integration(self):
        self.assignment['brief'] = 'HQ-Integrate: main\nHQ-Deploy: coordinator-test'
        workdir, artifacts = self.task_branch()
        status, _, extra = self.deliver(workdir, artifacts)  # no hook installed
        self.assertEqual(status, 'failed')
        self.assertTrue(self.record(extra)['integrated'])
        self.worker.deploy_hooks = {'coordinator-test': self.hook('echo \'{"deployed_sha": "bad", "acceptance": "x"}\'\n')}
        status, _, extra = self.deliver(workdir, artifacts)
        self.assertEqual(status, 'failed')
        self.assertFalse(self.record(extra)['deployed'])

    def test_agent_delivery_request_integrates_and_deploys_without_brief_directive(self):
        self.assignment['brief'] = 'Owner authorises integration and deployment.'
        workdir, artifacts = self.task_branch()
        self.worker.deploy_hooks = {'hub-worker': self.hook(
            'echo "{\\"deployed_sha\\": \\"$1\\", \\"acceptance\\": \\"checkout HEAD\\"}"\n')}
        report = 'Done.\nHQ-Delivery: {"integrate": "main", "deploy": ["hub-worker"]}'
        status, error, extra = self.worker.deliver(workdir, self.assignment, 3, artifacts, report=report)
        self.assertEqual((status, error), ('completed', None))
        self.assertEqual(self.record(extra)['deployments'][0]['deploy_proof']['deployed_sha'], self.main())

    def continuation(self, tweak=None, deploy='coordinator-test, hub-worker'):
        """Attempt 3 integrated and deployed; the linked continuation (attempt 4) changes nothing."""
        self.assignment['brief'] = f'HQ-Integrate: main\nHQ-Deploy: {deploy}'
        workdir, artifacts = self.task_branch()
        ok = self.hook('echo "{\\"deployed_sha\\": \\"$1\\", \\"acceptance\\": \\"checked\\"}"\n')
        self.worker.deploy_hooks = {'coordinator-test': ok, 'hub-worker': ok}
        status, _, extra = self.deliver(workdir, artifacts)
        self.assertEqual(status, 'completed')
        stored = {'delivery.json': artifacts[-1], 'integration.json': extra[0]}
        docs = {n: json.loads(base64.b64decode(a['content_base64'])) for n, a in stored.items()}
        if tweak:
            tweak(docs)
        arts = {}
        for i, (name, doc) in enumerate(docs.items(), 100):
            raw = json.dumps(doc).encode()
            arts[i] = {'id': i, 'attempt_id': 3, 'name': name, 'sha256': hashlib.sha256(raw).hexdigest(),
                       'content_base64': base64.b64encode(raw).decode()}
        view = {'assignment': {'id': 7, 'task_id': '9', 'request_key': 'asana:123:ready:456'},
                'artifacts': [{k: v for k, v in a.items() if k != 'content_base64'} for a in arts.values()]}
        self.worker.api.get = lambda path: (200, view if '/assignments/' in path else arts.get(int(path.rsplit('/', 1)[1])))
        self.assignment = {**self.assignment, 'id': 8, 'previous_assignment_id': 7,
                           'request_key': 'asana:123:ready:456-c7'}
        workdir, info = self.worker.prepare_workspace(self.assignment, 4)
        return workdir, self.worker.finish_workspace(workdir, info, self.assignment, 4, True)

    def deliver_again(self, workdir, artifacts):
        before = self.main()
        self.worker.deploy_hooks = {'coordinator-test': self.hook('exit 1\n'), 'hub-worker': self.hook('exit 1\n')}  # must not run
        out = self.worker.deliver(workdir, self.assignment, 4, artifacts)
        self.assertEqual(self.main(), before)
        return out

    def test_new_ready_authorisation_reuses_trusted_predecessor_integration(self):
        workdir, artifacts = self.continuation()
        self.assignment['request_key'] = 'asana:123:ready:789'
        status, error, extra = self.deliver_again(workdir, artifacts)
        self.assertEqual((status, error), ('completed', None))
        record = self.record(extra)
        self.assertTrue(record['integrated'] and record['deployed'] and record['remote_main_verified'])
        self.assertEqual(record['main_sha'], self.main())
        self.assertEqual([d['name'] for d in record['deployments']], ['coordinator-test', 'hub-worker'])
        self.assertEqual(record['reused_from']['assignment'], 7)

    def test_no_diff_continuation_with_untrusted_predecessor_chain_fails(self):
        cases = [lambda d: d['integration.json'].update(deploy_error='x'),
                 lambda d: d['integration.json'].update(integrated=False),
                 lambda d: d['delivery.json'].update(remote_verified=False)]
        for tweak in cases:
            with self.subTest(tweak=tweak):
                self.setUp()
                status, error, _ = self.deliver_again(*self.continuation(tweak))
                self.assertEqual(status, 'failed')
                self.assertIn('Requested deployment requires a verified Hub integration.', error)

    def test_no_diff_continuation_deploys_only_targets_the_verified_chain_left_undeployed(self):
        """A577 -> A587 -> A641: main was integrated earlier but never deployed; a deploy-only run deploys it once."""
        def forged(docs):
            docs['integration.json']['deployments'][1]['converging'] = True
        def stopped_before_deploy(docs):
            integration = docs['integration.json']
            integration['deploy_error'] = 'Project repository unavailable'
            integration['deployments'][1].update(deployed=False, deploy_proof={'preflight_failed': True})
        cases = [lambda d: d['integration.json']['deployments'].pop(), forged, stopped_before_deploy,
                 lambda d: d['integration.json']['deployments'][0]['deploy_proof'].update(deployed_sha='0' * 40)]
        for tweak in cases:
            with self.subTest(tweak=tweak):
                self.setUp()
                workdir, artifacts = self.continuation(tweak)
                before = self.main()
                self.worker.deploy_hooks = {n: self.hook(f'echo {n} >> {self.tmp.name}/ran\n'
                                                         'echo "{\\"deployed_sha\\": \\"$1\\", \\"acceptance\\": \\"ok\\"}"\n')
                                            for n in ('coordinator-test', 'hub-worker')}
                status, error, extra = self.worker.deliver(workdir, self.assignment, 4, artifacts)
                self.assertEqual((status, error, self.main()), ('completed', None, before))
                record = self.record(extra)
                self.assertTrue(record['deployed'] and 'deploy_pending' not in record)
                self.assertEqual(record['main_sha'], before)
                self.assertEqual(len(record['deployments']), 2)
                ran = Path(self.tmp.name) / 'ran'
                self.assertEqual(len(ran.read_text().splitlines()), 1)

    def test_deploy_only_continuation_refuses_when_main_moved_or_hook_fails(self):
        workdir, artifacts = self.continuation(lambda d: d['integration.json']['deployments'].pop())
        self.worker.deploy_hooks = {'coordinator-test': self.hook('exit 1\n'), 'hub-worker': self.hook('exit 1\n')}
        status, error, extra = self.worker.deliver(workdir, self.assignment, 4, artifacts)
        self.assertEqual((status, error), ('failed', 'Deployment or acceptance check failed; see integration.json.'))
        self.assertFalse(self.record(extra)['deployed'])
        self.other_commit('later.md', 'x\n')  # remote main is no longer the verified checkout head
        self.assertEqual(self.deliver_again(workdir, artifacts)[0], 'failed')

    def test_fresh_or_unlinked_no_diff_deployment_request_still_fails(self):
        workdir, artifacts = self.continuation()
        for change in ({'previous_assignment_id': None}, {'request_key': 'asana:123:ready:456-c9'}):
            self.assignment.update(change)
            self.assertEqual(self.deliver_again(workdir, artifacts)[0], 'failed')

    def test_tampered_predecessor_artifact_digest_fails(self):
        workdir, artifacts = self.continuation()
        get = self.worker.api.get
        def tampered(path):
            status, body = get(path)
            return status, dict(body, sha256='0' * 64) if '/artifacts/' in path else body
        self.worker.api.get = lambda path: (200, tampered(path)[1])
        self.assertEqual(self.deliver_again(workdir, artifacts)[0], 'failed')

    def project(self):
        """A registered project repo (branch release) and an agent clone holding one new commit on top."""
        root = Path(self.tmp.name)
        proj, agent = root / 'proj.git', root / 'agent-clone'
        git('init', '--quiet', '--bare', '-b', 'release', str(proj))
        git('clone', '--quiet', str(proj), str(agent))
        git('checkout', '--quiet', '-b', 'release', cwd=agent)
        (agent / 'a.php').write_text('<?php\n')
        git('add', '.', cwd=agent)
        git('commit', '--quiet', '-m', 'base', cwd=agent)
        git('push', '--quiet', 'origin', 'release', cwd=agent)
        (agent / 'b.php').write_text('<?php\n')
        git('add', '.', cwd=agent)
        git('commit', '--quiet', '-m', 'merge', cwd=agent)
        self.worker.registry = dict(self.worker.registry, repos={'proj': {'url': str(proj), 'refs': ['release']}})
        return proj, agent, git('rev-parse', 'HEAD', cwd=agent)

    def push_line(self, sha, agent, ref='release', repo='proj'):
        return 'Done.\nHQ-Delivery: ' + json.dumps({'integrate': 'main', 'push': [
            {'repo': repo, 'ref': ref, 'sha': sha, 'from': str(agent)}]})

    def test_registered_project_branch_is_fast_forwarded_and_read_back(self):
        proj, agent, sha = self.project()
        workdir, artifacts = self.task_branch()
        status, error, extra = self.worker.deliver(workdir, self.assignment, 3, artifacts,
                                                   report=self.push_line(sha, agent))
        self.assertEqual((status, error), ('completed', None))
        self.assertEqual(git('rev-parse', 'release', cwd=proj), sha)
        push = self.record(extra)['pushes'][0]
        self.assertTrue(push['pushed'] and push['remote_verified'])

    def test_project_push_refuses_unregistered_ref_and_non_fast_forward(self):
        proj, agent, sha = self.project()
        base = git('rev-parse', 'release', cwd=proj)
        workdir, artifacts = self.task_branch()
        status, error, extra = self.worker.deliver(workdir, self.assignment, 3, artifacts, {'gap': None, 'done': []},
                                                   report=self.push_line(sha, agent, ref='main'))
        self.assertEqual(status, 'failed')
        self.assertIn('not a registered', self.record(extra)['push_error'])
        git('checkout', '--quiet', '--orphan', 'other', cwd=agent)  # unrelated history: cannot be merged
        git('commit', '--quiet', '-m', 'unrelated', cwd=agent)
        status, _, extra = self.worker.deliver(workdir, self.assignment, 3, artifacts,
                                               report=self.push_line(git('rev-parse', 'HEAD', cwd=agent), agent))
        self.assertEqual(status, 'failed')
        self.assertIn('Merge conflict', self.record(extra)['push_error'])
        self.assertEqual(git('rev-parse', 'release', cwd=proj), base)

    def advance_remote(self, proj, name, text):
        other = Path(self.tmp.name) / ('other-' + name)
        git('clone', '--quiet', '--branch', 'release', str(proj), str(other))
        (other / name).write_text(text)
        git('add', '.', cwd=other)
        git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '--quiet', '-m', 'moved ' + name, cwd=other)
        git('push', '--quiet', 'origin', 'release', cwd=other)
        return git('rev-parse', 'HEAD', cwd=other)

    def test_project_push_merges_a_moved_remote_without_conflicts(self):
        proj, agent, sha = self.project()
        moved = self.advance_remote(proj, 'c.php', '<?php // c\n')
        workdir, artifacts = self.task_branch()
        status, error, extra = self.worker.deliver(workdir, self.assignment, 3, artifacts,
                                                   report=self.push_line(sha, agent))
        self.assertEqual((status, error), ('completed', None))
        merged = git('rev-parse', 'release', cwd=proj)
        self.assertNotIn(merged, (sha, moved))
        for parent in (sha, moved):
            git('merge-base', '--is-ancestor', parent, merged, cwd=proj)
        push = self.record(extra)['pushes'][0]
        self.assertEqual((push['sha'], push['previous'], push['pushed']), (merged, moved, True))

    def test_project_push_stops_on_a_real_conflict_and_pushes_nothing(self):
        proj, agent, sha = self.project()
        moved = self.advance_remote(proj, 'b.php', '<?php // other\n')
        workdir, artifacts = self.task_branch()
        status, _, extra = self.worker.deliver(workdir, self.assignment, 3, artifacts,
                                               report=self.push_line(sha, agent))
        self.assertEqual(status, 'failed')
        self.assertIn('Merge conflict', self.record(extra)['push_error'])
        self.assertEqual(git('rev-parse', 'release', cwd=proj), moved)

    def test_worker_without_converging_hook_delivers_and_leaves_deploy_to_convergence(self):
        self.assignment['brief'] = 'HQ-Integrate: main\nHQ-Deploy: hub-worker'
        workdir, artifacts = self.task_branch()
        status, error, extra = self.deliver(workdir, artifacts)  # e.g. Worker2: no hub-worker hook
        self.assertEqual((status, error), ('completed', None))
        record = self.record(extra)
        self.assertTrue(record['integrated'] and record['main_ts'] > 0)
        self.assertFalse(record['deployed'])
        self.assertEqual(record['deployments'], [{'name': 'hub-worker', 'deployed': False, 'converging': True}])

    def test_failed_registration_still_converges_and_does_not_claim(self):
        worker = self.worker
        with patch.object(worker, 'register', side_effect=dispatch.Error('Registration failed: 400 invalid_facts')), \
                patch.object(worker, '_claim') as claim, \
                patch.object(worker, 'converge', return_value={'hub-worker': {'deployed': False}}) as converge:
            self.assertEqual(worker.run_once(), 'register_failed')
            converge.assert_called_once()
            claim.assert_not_called()
        with patch.object(worker, 'register', side_effect=dispatch.Error('x')), \
                patch.object(worker, 'converge', return_value={'hub-worker': {'deployed': True}}):
            self.assertEqual(worker.run_once(), 'worker_updated')

    def test_idle_convergence_runs_each_hook_once_per_main_and_retries_busy(self):
        root, calls = Path(self.tmp.name), Path(self.tmp.name) / 'calls'

        def script(name, body):
            (root / name).write_text('#!/bin/sh\n' + body)
            (root / name).chmod(0o755)
            return str(root / name)
        ok = script('ok.sh', f'echo "$1" >> {calls}\necho "{{\\"deployed_sha\\": \\"$1\\", \\"acceptance\\": \\"ok\\"}}"\n')
        self.worker.deploy_hooks = {'hub-worker': ok, 'coordinator-test': script('no.sh', 'exit 1\n')}  # coordinator-test: not converging
        self.assertTrue(self.worker.converge()['hub-worker']['deployed'])
        first = self.main()
        self.assertEqual(self.worker.converge(), {})  # same main: nothing to do
        self.other_commit('x.md', 'x\n')
        self.assertTrue(self.worker.converge()['hub-worker']['deployed'])
        self.assertEqual(calls.read_text().split(), [first, self.main()])
        self.worker.deploy_hooks = {'hub-adapter': script('busy.sh', 'exit 75\n')}
        self.assertEqual(self.worker.converge()['hub-adapter']['deploy_exit_code'], wc.BUSY_EXIT)
        self.assertIn('hub-adapter', self.worker.converge())  # busy target is retried on the next idle cycle

    def test_convergence_holds_other_hooks_while_hub_worker_is_not_deployed(self):
        root, calls = Path(self.tmp.name), Path(self.tmp.name) / 'calls'

        def script(name, body):
            (root / name).write_text('#!/bin/sh\n' + body)
            (root / name).chmod(0o755)
            return str(root / name)
        ok = script('ok.sh', f'echo "$1" >> {calls}\necho "{{\\"deployed_sha\\": \\"$1\\", \\"acceptance\\": \\"ok\\"}}"\n')
        self.worker.deploy_hooks = {'hub-worker': script('fail.sh', 'exit 1\n'), 'hub-adapter': ok}
        self.assertEqual(list(self.worker.converge()), ['hub-worker'])  # hub-adapter not run from a stale checkout
        self.assertEqual(self.worker.converge(), {})  # failed sha is not retried and still holds the others
        self.assertFalse(calls.exists())
        self.other_commit('y.md', 'y\n')
        self.worker.deploy_hooks['hub-worker'] = ok
        self.assertEqual(sorted(self.worker.converge()), ['hub-adapter', 'hub-worker'])
        self.assertEqual(calls.read_text().split(), [self.main(), self.main()])

    def test_refused_push_is_reported_at_once_not_as_a_moving_main(self):
        hook, count = self.origin / 'hooks' / 'pre-receive', Path(self.tmp.name) / 'pushes'
        # Refuse only main (as a deploy key without write access to main would); the hq/ branch push succeeds.
        hook.write_text(f'#!/bin/sh\nwhile read old new ref; do [ "$ref" = refs/heads/main ] && {{ echo x >> {count}; '
                        'echo "ERROR: Permission to repo denied to deploy key" >&2; exit 1; }; done\nexit 0\n')
        hook.chmod(0o755)
        workdir, artifacts = self.task_branch()
        status, error, extra = self.deliver(workdir, artifacts)
        self.assertEqual(status, 'failed')
        record = self.record(extra)
        # integration_error keeps only the last 300 characters of git's stderr, so a long temp path can cut the hook's own
        # line; the refusal itself is always in the tail.
        self.assertIn('[remote rejected]', record['integration_error'])
        self.assertIn('pre-receive hook declined', record['integration_error'])
        self.assertNotIn('kept moving', record['integration_error'])
        self.assertEqual(count.read_text().split(), ['x'])  # one push, no blind retries

    def test_prune_deletes_only_branches_already_in_main(self):
        self.worker.git_ssh_key = '/dev/null'  # push-capable trusted worker; the local origin ignores the key
        self.other_commit('a.md', 'a\n')
        other = Path(self.tmp.name) / 'other'
        git('push', '--quiet', 'origin', 'HEAD:refs/heads/hq/merged', cwd=other)
        git('push', '--quiet', 'origin', 'HEAD:refs/heads/hq/in-use', cwd=other)
        git('fetch', '--quiet', 'origin', 'hq/in-use:hq/in-use', cwd=self.clone)
        git('worktree', 'add', '--quiet', str(Path(self.tmp.name) / 'active'), 'hq/in-use', cwd=self.clone)
        git('checkout', '--quiet', '-b', 'side', 'HEAD~1', cwd=other)
        git('commit', '--quiet', '--allow-empty', '-m', 'unmerged', cwd=other)
        git('push', '--quiet', 'origin', 'HEAD:refs/heads/hq/unmerged', cwd=other)
        git('checkout', '--quiet', 'main', cwd=other)
        self.other_commit('b.md', 'b\n')  # main moves past hq/merged
        self.assertEqual(self.worker.prune_merged_branches(self.main(), min_age_seconds=0), ['hq/merged'])
        heads = git('ls-remote', '--heads', str(self.origin))
        self.assertIn('refs/heads/hq/unmerged', heads)
        self.assertIn('refs/heads/hq/in-use', heads)
        self.assertNotIn('refs/heads/hq/merged', heads)
        self.assertEqual(self.worker.prune_merged_branches(self.main(), min_age_seconds=0), [])  # once a day


if __name__ == '__main__':
    unittest.main()
