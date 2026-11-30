"""Focused Scheduler tests: nominal scheduling, duplicate prevention, permission boundary, notifications,
mail stubs (STUBS, not live) and Career discovery (fake Asana/Git writers; no live integration)."""
import unittest
from datetime import datetime, timedelta, timezone

from aihub.scheduler import Action, Result, Scheduler, SchedulerError, next_after, due_slots, validate

T0 = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)
APPROVAL = dict(source='owner request 2026-10-26', approver='owner')


class FakeAsana:
    """Fake writer. lose_response=True stores the effect but raises, like a lost HTTP response."""
    def __init__(self, lose_response=False):
        self.tasks, self.comments, self.lose = {}, {}, lose_response

    def find(self, key):
        return self.tasks.get(key, {}).get('gid')

    def create(self, kind, key, title, body, prov):
        self.tasks[key] = dict(gid=f'gid{len(self.tasks) + 1}', kind=kind, title=title, body=body, prov=prov)
        if self.lose:
            self.lose = False
            raise TimeoutError('response lost')
        return self.tasks[key]['gid']

    def find_comment(self, marker):
        return self.comments.get(marker)

    def comment(self, parent, marker, text):
        self.comments[marker] = text
        return marker


class FakeGit:
    def __init__(self):
        self.files = {}

    def find(self, path, marker):
        return marker in self.files.get(path, '')

    def find_key(self, key):
        return any(f'hub-scheduler:{key}' in t for t in self.files.values())

    def append(self, path, text):
        self.files[path] = self.files.get(path, '') + text
        return path


def definition(**over):
    d = dict(id='s1', version=1, title='t', executor=dict(kind='script', handler='h', version=1), start='2026-11-02T09:00:00+00:00',
             cadence=dict(type='interval', every_seconds=300), timezone='UTC', approval=APPROVAL, parent_task='P1')
    d.update(over)
    return d


def make(handler, **over):
    s = Scheduler(FakeAsana(), FakeGit())
    d = definition(**over)
    s.register(d['executor']['kind'], d['executor']['handler'], d['executor']['version'], handler)
    s.activate(d)
    return s, d


class Nominal(unittest.TestCase):
    def test_cadences_follow_nominal_slots_and_future_start(self):
        d = definition(start='2026-11-03T09:00:00+00:00')
        self.assertEqual(next_after(d, None), datetime(2026, 11, 3, 9, tzinfo=timezone.utc))
        self.assertEqual(next_after(d, datetime(2026, 11, 3, 9, 7, tzinfo=timezone.utc)), datetime(2026, 11, 3, 9, 10, tzinfo=timezone.utc))
        daily = definition(cadence=dict(type='daily', at='07:30'), timezone='Europe/Berlin')
        self.assertEqual(next_after(daily, T0), datetime(2026, 11, 3, 6, 30, tzinfo=timezone.utc))
        annual = definition(cadence=dict(type='annual', month=2, day=29, at='08:00'))
        self.assertEqual(next_after(annual, T0), datetime(2027, 2, 28, 8, tzinfo=timezone.utc))

    def test_weekly_local_time_and_validation(self):
        weekly = definition(start='2026-03-23T09:00:00', timezone='Europe/London',
                            cadence=dict(type='weekly', weekday='monday', at='09:00'))
        self.assertEqual(next_after(weekly, None), datetime(2026, 3, 23, 9, tzinfo=timezone.utc))
        self.assertEqual(next_after(weekly, datetime(2026, 3, 23, 9, tzinfo=timezone.utc)),
                         datetime(2026, 3, 30, 8, tzinfo=timezone.utc))
        self.assertEqual(due_slots(weekly, None, datetime(2026, 4, 6, 8, tzinfo=timezone.utc)),
                         (datetime(2026, 4, 6, 8, tzinfo=timezone.utc), 2))
        with self.assertRaises(SchedulerError):
            validate(definition(cadence=dict(type='weekly', weekday='Monday', at='09:00')))

    def test_slots_run_once_and_late_ticks_coalesce(self):
        runs = []
        s, _ = make(lambda c: runs.append(c.slot) or Result(summary='quiet'))
        s.tick(T0 + timedelta(minutes=1))
        s.tick(T0 + timedelta(minutes=2))  # same slot: no second run
        self.assertEqual(len(runs), 1)
        s.tick(T0 + timedelta(minutes=33))  # downtime: one current run, earlier slots coalesced
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[1], (T0 + timedelta(minutes=30)).isoformat())
        self.assertEqual(s.asana.comments, {})  # no-change polls stay silent

    def test_stop_on_match_ends_but_continuous_job_continues(self):
        for stop, status in ((True, 'finished'), (False, 'active')):
            s, _ = make(lambda c: Result(match=True, changed=True, report_link='https://r/1', summary='found'), stop_on_match=stop)
            s.tick(T0)
            self.assertEqual(s.status('s1')['status'], status)
            self.assertEqual(s.status('s1')['stop_reason'], 'goal_met' if stop else None)
            self.assertIn('Report: https://r/1', next(iter(s.asana.comments.values())))

    def test_expiry_is_distinct_from_goal_met_and_runs_stop(self):
        s, _ = make(lambda c: Result(), end='2026-11-02T09:10:00+00:00')
        s.tick(T0 + timedelta(minutes=30))
        self.assertEqual((s.status('s1')['status'], s.status('s1')['stop_reason']), ('finished', 'expired'))

    def test_agent_and_workflow_executors_and_unapproved_activation(self):
        for kind in ('agent', 'workflow'):
            s, _ = make(lambda c: Result(summary='x'), executor=dict(kind=kind, handler='h', version=1))
            self.assertEqual(s.tick(T0)[0][1], 'nochange')
        with self.assertRaises(SchedulerError):
            s.activate(definition(id='s2', approval={}))


GRANT = dict(max_actions=10, actions=['create_planning', 'create_ready', 'write_context'], targets=['PROJ'], paths=['contexts/personal-brand/'],
             ready_authorization=dict(id='auth1', allowed_actions=['edit_docs']))


class Boundary(unittest.TestCase):
    def test_duplicate_actions_and_lost_response_do_not_repeat(self):
        s, _ = make(lambda c: Result(changed=True, summary='task', actions=[Action('planning', 'topicA', title='T', target='PROJ')]),
                    grant=GRANT)
        s.asana.lose = True
        s.tick(T0)  # create stored remotely, response lost -> unknown
        self.assertEqual(s.actions('s1')[0][2], 'unknown')
        s.tick(T0 + timedelta(minutes=5))  # next occurrence reconciles by readback, no second task
        self.assertEqual(len(s.asana.tasks), 1)
        self.assertEqual(s.actions('s1')[0][2], 'done')
        prov = next(iter(s.asana.tasks.values()))['prov']
        self.assertEqual((prov['schedule'], prov['schedule_version'], prov['approver']), ('s1', 1, 'owner'))
        self.assertFalse(prov['executable'])

    def test_permission_boundary(self):
        acts = [Action('planning', 'a', target='OTHER'),                                  # target outside grant
                Action('context', 'b', path='docs/DECISIONS.md', content='x'),            # path outside grant
                Action('ready', 'c', target='PROJ', allowed_actions=('deploy',)),         # beyond authorization
                Action('planning', 'd', target='PROJ', from_scheduler=True),              # recursion
                Action('ready', 'e', title='ship', target='PROJ', allowed_actions=('edit_docs',), risky=True),  # -> proposal
                Action('ready', 'f', title='doc', target='PROJ', allowed_actions=('edit_docs',))]
        s, _ = make(lambda c: Result(changed=True, summary='s', actions=acts), grant=GRANT)
        s.tick(T0)
        states = {a[0]: a[2] for a in s.actions('s1')}
        self.assertEqual(sorted(states.values()).count('denied'), 4)
        kinds = sorted((t['kind'], t['prov']['executable']) for t in s.asana.tasks.values())
        self.assertEqual(kinds, [('planning', False), ('ready', True)])
        self.assertTrue(any(t['title'].startswith('[NON-EXECUTABLE PROPOSAL]') for t in s.asana.tasks.values()))
        # bare analysis (no grant) and a paused schedule cannot write
        s2, _ = make(lambda c: Result(changed=True, actions=[Action('planning', 'x', target='PROJ')]))
        s2.tick(T0)
        self.assertEqual((s2.asana.tasks, s2.actions('s1')[0][2]), ({}, 'denied'))
        s3, _ = make(lambda c: Result(), grant=GRANT)
        s3.pause('s1')
        self.assertEqual(s3.tick(T0), [])


if __name__ == '__main__':
    unittest.main()


class RuntimeSafetyTests(unittest.TestCase):
    def test_unknown_handler_blocks_later_occurrences(self):
        calls = []
        def unknown(ctx):
            calls.append(ctx.slot)
            raise TimeoutError('unknown effects')
        s, _ = make(unknown)
        try:
            s.tick(T0)
            s.tick(T0 + timedelta(minutes=10))
            self.assertEqual(len(calls), 1)
        finally:
            s.db.close()

    def test_section_discovery_persistence_and_independent_child(self):
        import json
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from aihub.asana_adapter import parse_time
        from aihub.scheduler_runtime import tick
        d = definition(executor=dict(kind='workflow', handler='bounded', version=1),
                       start='2026-01-01T00:00:00+00:00', stop_on_match=True)
        d.pop('approval')
        d['grant'] = dict(actions=['create_ready'], targets=['project'],
                          ready_authorization=dict(allowed_actions=['read_repository']))
        d['actions'] = [dict(kind='ready', dedup_key='pilot', title='Read repository',
                             target='project', allowed_actions=['read_repository'])]

        class API:
            def __init__(self):
                self.present, self.created, self.moved = True, [], []
                self.notes = 'HQ-Schedule: ' + json.dumps(d)
                self.comments = []
                self.stats = {'requests': 0}
            def section_tasks(self, section, fields):
                self.stats['requests'] += 1
                return [self.parent()] if self.present else []
            def task(self, gid, *, fresh=False):
                self.stats['requests'] += 1
                if gid != 'parent':
                    return dict(gid=gid, name='Read repository', notes=self.created[0]['notes'])
                return self.parent()
            def parent(self):
                return dict(gid='parent', notes=self.notes, completed=False,
                            memberships=[dict(project=dict(gid='project'), section=dict(gid='scheduler'))])
            def stories(self, gid):
                self.stats['requests'] += 1
                return [dict(gid='entry', created_at='2026-10-26T00:00:00Z',
                             created_by=dict(gid='owner'), resource_subtype='section_changed',
                             new_section=dict(gid='scheduler'))] + [dict(gid=str(i), text=t) for i,t in enumerate(self.comments)]
            def subtasks(self, parent):
                return []
            def get_all(self, *args, **kwargs):
                return []
            def _call(self, method, path, body):
                self.created.append(body['data'])
                return dict(data=dict(gid='child'))
            def comment(self, parent, text):
                self.comments.append(text)
            def move(self, task, section):
                self.moved.append((task, section))

        with tempfile.TemporaryDirectory() as tmp:
            api = API()
            adapter = SimpleNamespace(dry_run=False, asana=api, project='project', project_tag='hq',
                since=parse_time('2026-01-01T00:00:00Z'), sections=dict(scheduler='scheduler', planning='planning', ready='ready'),
                config={'scheduler_state': str(Path(tmp) / 'state.sqlite'), 'owner_gid': 'owner'})
            self.assertEqual(tick(adapter), [('asana:parent', 'match')])
            self.assertEqual(api.stats['scheduler_discovery_requests'], 2)
            self.assertGreaterEqual(api.stats['scheduler_discovery_seconds'], 0)
            self.assertEqual(api.moved, [('child', 'ready')])
            self.assertEqual(tick(adapter), [])
            api.present = False
            self.assertEqual(tick(adapter), [])
            self.assertEqual(api.moved, [('child', 'ready')])  # no child cancellation on parent finish/removal
            self.assertEqual(len(api.created), 1)
            # An unfinished schedule removed from Scheduler pauses before its next slot.
            import sqlite3
            with sqlite3.connect(adapter.config['scheduler_state']) as db:
                db.execute("UPDATE schedules SET status='active', stop_reason=NULL")
            self.assertEqual(tick(adapter), [])
            with sqlite3.connect(adapter.config['scheduler_state']) as db:
                self.assertEqual(db.execute('SELECT status FROM schedules').fetchone()[0], 'paused')
            self.assertEqual(api.moved, [('child', 'ready')])

    def test_schedule_that_cannot_run_moves_to_review_and_others_still_run(self):
        import json
        import sqlite3
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from aihub.asana_adapter import parse_time
        from aihub.scheduler_runtime import tick
        d = definition(executor=dict(kind='script', handler='bounded', version=1),
                       start='2026-01-01T00:00:00+00:00', summary='ok', cadence=dict(type='interval', every_seconds=1))
        d.pop('approval')
        notes = {gid: 'HQ-Schedule: ' + json.dumps(d) for gid in ('a', 'b', 'c')}

        class API:
            def __init__(self):
                self.section = dict.fromkeys(notes, 'scheduler')
                self.comments, self.moved = [], []
            def section_tasks(self, section, fields):
                return [self.task(g) for g, sec in self.section.items() if sec == section]
            def task(self, gid, *, fresh=False):
                return dict(gid=gid, notes=notes[gid], completed=False,
                            memberships=[dict(project=dict(gid='project'), section=dict(gid=self.section[gid]))])
            def stories(self, gid):
                if gid == 'c':
                    return []
                return [dict(gid='entry-' + gid, created_at='2026-10-26T00:00:00Z', created_by=dict(gid='owner'),
                             resource_subtype='section_changed', new_section=dict(gid='scheduler'))]
            def get_all(self, *args, **kwargs):
                return []
            def comment(self, task, text):
                self.comments.append((task, text))
            def move(self, task, section):
                self.moved.append((task, section))
                self.section[task] = section

        with tempfile.TemporaryDirectory() as tmp:
            api = API()
            adapter = SimpleNamespace(dry_run=False, asana=api, project='project', project_tag='hq',
                since=parse_time('2026-01-01T00:00:00Z'),
                sections=dict(scheduler='scheduler', planning='planning', ready='ready', review='review'),
                config={'scheduler_state': str(Path(tmp) / 'state.sqlite'), 'owner_gid': 'owner'})
            errors = []
            # c sits in Scheduler without an owner entry move, so it never runs: one comment, then Review.
            outcomes = tick(adapter, errors)
            self.assertEqual(sorted(sid for sid, _ in outcomes), ['asana:a', 'asana:b', 'asana:c'])
            self.assertIn(('asana:c', 'review'), outcomes)
            self.assertEqual(api.moved, [('c', 'review')])
            self.assertIn('no owner move into Scheduler', api.comments[0][1])
            # a's notes change after approval: only a pauses and goes to Review; b keeps running.
            notes['a'] += '\nLater edit'
            time.sleep(1.1)  # the next one-second slot is due
            outcomes = tick(adapter, errors)
            self.assertEqual([sid for sid, _ in outcomes], ['asana:a', 'asana:b'])
            self.assertEqual(outcomes[0], ('asana:a', 'review'))
            self.assertEqual(errors, [])
            self.assertEqual(api.moved, [('c', 'review'), ('a', 'review')])
            self.assertIn('Schedule a changed', api.comments[1][1])
            with sqlite3.connect(adapter.config['scheduler_state']) as db:
                self.assertEqual(dict(db.execute('SELECT id, status FROM schedules')),
                                 {'asana:a': 'paused', 'asana:b': 'active'})
            self.assertEqual(len(api.comments), 2)  # Review entries are not discovered again: no repeat comments
            tick(adapter, errors)
            self.assertEqual(len(api.comments), 2)
            # The owner moves a back to Scheduler. Asana deletes both move stories (same identity as the park),
            # so the stories match the old approval, yet the completed park makes it a new owner entry.
            api.section['a'] = 'scheduler'
            tick(adapter, errors)
            self.assertEqual(len(api.comments), 2)
            with sqlite3.connect(adapter.config['scheduler_state']) as db:
                status, blob = db.execute("SELECT status, definition FROM schedules WHERE id='asana:a'").fetchone()
            self.assertEqual((status, json.loads(blob)['version'], json.loads(blob)['approval']['event']),
                             ('active', 2, 'entry-a-r1'))
            tick(adapter, errors)  # the same entry stays approved: no new version, no comment
            with sqlite3.connect(adapter.config['scheduler_state']) as db:
                self.assertEqual(db.execute("SELECT status, version FROM schedules WHERE id='asana:a'").fetchone(), ('active', 2))
            self.assertEqual(len(api.comments), 2)


class TransientDiscoveryTests(unittest.TestCase):
    def test_connectivity_error_does_not_park_schedule(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from aihub import scheduler_runtime as rt

        class API:
            moved = []
            def section_tasks(self, section, fields):
                return [{'gid': 'parent'}]
            def comment(self, *a):
                self.moved.append('comment')
            def move(self, *a):
                self.moved.append('move')
        s, _ = make(lambda ctx: None)
        adapter, errors, parked = SimpleNamespace(asana=API(), sections={'scheduler': 's', 'review': 'r'}, project='P'), [], []
        try:
            with patch.object(rt, 'discover_one', side_effect=RuntimeError('app.asana.com unreachable: URLError')):
                rt.discover(adapter, s, errors, parked)
            self.assertEqual((API.moved, parked), ([], []))
            self.assertIn('transient', errors[0]['scheduler'])
            with patch.object(rt, 'discover_one', side_effect=ValueError('bad definition')):
                rt.discover(adapter, s, errors, parked)
            self.assertEqual(parked, [('asana:parent', 'review')])  # real faults still go to Review
        finally:
            s.db.close()
