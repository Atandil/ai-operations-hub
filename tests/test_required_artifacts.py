"""Regression for historical Codex task 26 / assignment 17 / attempt 20."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from aihub.worker_client import Worker, validate_required_files

class RequiredArtifactsTests(unittest.TestCase):
    def test_attempt20_exit_zero_missing_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            brief = 'HQ-Required-File: ' + json.dumps({'path':'required.txt','sha256':hashlib.sha256(b'OK\n').hexdigest()})
            api = SimpleNamespace(base_url='https://worker.invalid', token='test')
            worker = Worker(api, Path(tmp)/'state', tmp, [], ['codex'], preflight=lambda p:None,
                            run=lambda *a, **kw:(0, 'Tools failed: ENOENT', '', False))
            result = worker.execute({'assignment':{'access':'workspace-write','task_id':26,'id':17,
                'brief':brief,'timeout_seconds':5},'provider':'codex','attempt_id':20,'fencing_token':'test'})
            self.assertEqual(result['body']['outcome'], 'failed')
            self.assertEqual(result['body']['exit_code'], 0)
    def test_exact_bytes_and_unsafe_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp,'required.txt').write_bytes(b'OK\n')
            for name, digest, valid in [('required.txt',hashlib.sha256(b'OK\n').hexdigest(),True),
                    ('required.txt',hashlib.sha256(b'wrong').hexdigest(),False),('../escape','0'*64,False)]:
                brief='HQ-Required-File: '+json.dumps({'path':name,'sha256':digest})
                self.assertEqual(validate_required_files(tmp,brief)[0]['valid'],valid)
    def test_invalid_contract_fails(self):
        self.assertFalse(validate_required_files('.', 'HQ-Required-File: bad')[0]['valid'])
    def test_legacy_brief_compatible(self):
        self.assertEqual(validate_required_files('.', 'Legacy task'), [])
