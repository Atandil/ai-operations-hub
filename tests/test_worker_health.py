"""Worker health labels: bounded, measurement-only, round-trip through the Coordinator parser."""
import tempfile
import unittest

from aihub import worker_health as H


class HealthLabelTests(unittest.TestCase):
    def test_labels_carry_code_and_cached_main_and_round_trip(self):
        calls = []

        def git(*args, timeout=0):
            calls.append(args)
            return 'a' * 40 + '\trefs/heads/main\n'
        with tempfile.TemporaryDirectory() as state:
            first = H.health_labels(state, {'commit': 'b' * 40}, git, running=True, now=1000)
            H.health_labels(state, {'commit': 'b' * 40}, git, now=1100)
        self.assertEqual(len(calls), 1)  # main lookup is cached
        values = H.parse_labels(['repo:x'] + first)
        self.assertEqual((values['code'], values['main'], values['running'], values['ts']), ('b' * 12, 'a' * 12, '1', '1000'))

    def test_checkout_less_worker_reports_file_digest_and_unreachable_main_is_absent(self):
        def git(*args, timeout=0):
            raise OSError('offline')
        with tempfile.TemporaryDirectory() as state:
            values = H.parse_labels(H.health_labels(state, {'commit': None, 'files_sha256': 'c' * 12}, git, now=5))
        self.assertEqual(values, {'ts': '5', 'running': '0', 'codefiles': 'c' * 12})

    def test_compact_revision_label_comes_first_and_alone_proves_code_and_freshness(self):
        labels = H.health_labels(tempfile.gettempdir(), {'commit': 'b' * 40}, None, now=1000)
        self.assertEqual(labels[0], f'health:v1:revision:1000.{"b" * 40}')
        values = H.parse_labels(labels[:1])
        self.assertEqual((values['ts'], values['code']), ('1000', 'b' * 12))
        self.assertNotIn('code', H.parse_labels(['health:v1:revision:1000.nothex']))


class HealthObjectTests(unittest.TestCase):
    def test_object_gives_values_and_derived_code(self):
        health = {'v': 1, **H.parse_labels(['health:v1:revision:1766000000.' + 'a' * 40, 'health:v1:disk_free_gb:12.5'])}
        values = H.of({'health': health})
        self.assertEqual((values['code'], values['disk_free_gb']), ('a' * 12, '12.5'))
        self.assertEqual(H.of({'health': None}), {})


if __name__ == '__main__':
    unittest.main()
