"""Version visibility: match, mismatch and missing data. Local git repositories only; no network."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from aihub import version as v

FILES = {'api/public/index.php': '<?php // index', 'api/src/worker.php': '<?php // worker',
         'aihub/__init__.py': '', 'aihub/asana_adapter.py': 'a = 1\n', 'aihub/worker_client.py': 'w = 1\n',
         'README.md': 'not relevant'}


def write(root, files):
    for name, text in files.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def git(root, *args):
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                   check=True, capture_output=True)


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        write(self.repo, FILES)
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'one')
        git(self.repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')

    def copy(self, name, files):
        root = Path(self.tmp.name) / name
        write(root, files)
        return root

    def reports(self, api_files, disp_files, worker_files):
        return {c: v.local_report(c, self.copy(c, f)) for c, f in
                (('hub-api', api_files), ('hub-dispatcher', disp_files), ('hub-worker', worker_files))}

    def test_single_file_copies_match_without_checkout(self):
        reports = self.reports({k: FILES[k] for k in ('api/public/index.php', 'api/src/worker.php')},
                               {k: FILES[k] for k in ('aihub/__init__.py', 'aihub/asana_adapter.py')},
                               {k: FILES[k] for k in FILES if k.startswith('aihub/')})
        self.assertIsNone(reports['hub-api']['commit'])
        result = v.verify(self.repo, 'origin/main', reports)
        self.assertEqual(result['overall'], 'match')
        self.assertIn('file-level', result['components'][0]['note'])

    def test_mismatch_missing_and_extra_files(self):
        reports = self.reports({'api/public/index.php': '<?php // OLD', 'api/src/extra.php': 'x'},
                               {'aihub/__init__.py': '', 'aihub/asana_adapter.py': 'a = 1\n'},
                               {k: FILES[k] for k in FILES if k.startswith('aihub/')})
        result = v.verify(self.repo, 'origin/main', reports)
        api = result['components'][0]
        self.assertEqual((result['overall'], api['status']), ('mismatch', 'mismatch'))
        self.assertEqual(api['differing'], ['api/public/index.php'])
        self.assertEqual(api['missing'], ['api/src/worker.php'])
        self.assertEqual(api['extra'], ['api/src/extra.php'])
        self.assertEqual({f['path']: f['status'] for f in api['files']},
                         {'api/public/index.php': 'mismatch', 'api/src/worker.php': 'unknown',
                          'api/src/extra.php': 'mismatch'})

    def test_missing_or_malformed_report_is_unknown_never_match(self):
        reports = self.reports({k: FILES[k] for k in ('api/public/index.php', 'api/src/worker.php')},
                               {k: FILES[k] for k in ('aihub/__init__.py', 'aihub/asana_adapter.py')}, {})
        reports['hub-worker'] = None
        reports['hub-dispatcher'] = {'schema': 'other', 'component': 'hub-dispatcher', 'files': {}}
        result = v.verify(self.repo, 'origin/main', reports)
        self.assertEqual([c['status'] for c in result['components']], ['match', 'unknown', 'unknown'])
        self.assertEqual(result['overall'], 'unknown')
        self.assertTrue(result['components'][2]['files'])
        self.assertTrue(all(f['status'] == 'unknown' for f in result['components'][2]['files']))

    def test_pinned_checkout_behind_main_but_same_files_matches_with_note(self):
        worker = Path(self.tmp.name) / 'pinned'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(worker)], check=True)
        pinned = v.local_report('hub-worker', worker)
        (self.repo / 'README.md').write_text('changed')
        git(self.repo, 'commit', '-qam', 'two')
        git(self.repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        c = v.verify(self.repo, 'origin/main', {'hub-worker': pinned})['components'][2]
        self.assertEqual(c['status'], 'match')
        self.assertNotEqual(c['running_commit'], c['main_commit'])
        self.assertIn('another commit', c['note'])

    def test_report_hashes_only_relevant_files_and_cli_exit_codes(self):
        report = v.local_report('hub-worker', self.repo)
        self.assertEqual(sorted(report['files']), ['aihub/__init__.py', 'aihub/asana_adapter.py', 'aihub/worker_client.py'])
        self.assertEqual(report['files']['aihub/worker_client.py'], v.sha256(b'w = 1\n'))
        out = Path(self.tmp.name) / 'worker.json'
        out.write_text(json.dumps(report))
        base = ['verify', '--repo', str(self.repo), '--json']
        self.assertEqual(v.cli(base + ['--worker', str(out)]), 2)  # Coordinator reports absent
        self.assertEqual(v.cli(base + ['--worker', str(out), '--coordinator', str(Path(self.tmp.name) / 'none.json')]), 2)
        stale = dict(report, files=dict(report['files'], **{'aihub/worker_client.py': '0' * 64}))
        out.write_text(json.dumps(stale))
        self.assertEqual(v.cli(base + ['--worker', str(out)]), 1)


if __name__ == '__main__':
    unittest.main()
