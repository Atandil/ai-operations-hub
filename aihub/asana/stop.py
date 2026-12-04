"""Owner emergency stop: one implementation behind the Asana drag to Planning and the CLI `--stop`.

A stop is a move to Planning (the existing revocation: the poll's `cancel_moved` also cancels on any drag) plus a
the coordinator cancel of every active assignment of the task, reported from the coordinator's own state: `requested` (leased, the worker
is told at its next heartbeat), `stopped` (cancelled, reports and partial effects kept), `unknown` (effects unknown,
needs owner `reconcile`, nothing touched) or `idle`. Idempotent; a new move into Ready is a fresh authorisation.
"""
import re
import urllib.parse

from .common import AdapterError

LABEL = {'requested': 'stop requested (worker stops at its next heartbeat, within about 30 s)',
         'pending': 'stop pending (worker has not confirmed yet; its lease self-fences within 120 s)',
         'stopped': 'stopped', 'unknown': 'could not stop: unknown effects, reconcile it (nothing touched)',
         'idle': 'nothing active', 'running': 'running (not stopping)'}


class StopMixin:
    def ensure_sections(self):
        if not self.sections.get('ready'):
            by_name = {s['name']: s['gid'] for s in self.asana.sections(self.project)}
            self.sections = {**{k: by_name.get(n) for k, n in self.names.items()}, 'planning': by_name.get('Planning')}

    def stop_rows(self):
        status, reply = self.hub_call('GET', '/v1/assignments?request_key_prefix=' + urllib.parse.quote('asana:', safe=''))
        if status != 200:
            raise AdapterError(f'the coordinator assignment lookup: HTTP {status}')
        return reply.get('assignments', [])

    def task_rows(self, task):
        prefix = urllib.parse.quote(f'asana:{task}:', safe='')
        status, reply = self.hub_call('GET', f'/v1/assignments?request_key_prefix={prefix}')
        if status != 200:
            raise AdapterError(f'the coordinator assignment lookup: HTTP {status}')
        return reply.get('assignments', [])

    def stop_state(self, rows, fresh):
        """Worst state over a task's assignments: unknown > requested/pending > stopped > idle."""
        state = 'idle'
        for row in rows:
            if row['state'] == 'unknown':
                return 'unknown'
            if row['state'] == 'leased':
                status, view = self.hub_call('GET', f'/v1/assignments/{row["id"]}')
                stopping = status == 200 and view['assignment'].get('cancel_requested')
                state = 'requested' if fresh else 'pending' if stopping else 'running'
            elif row['state'] in ('queued', 'deferred'):
                state = 'running'
        return state

    def stop_task(self, task, cancel=True):
        """Stop one task: move to Planning when it sits in Ready/Running, cancel its active assignments, report."""
        self.ensure_sections()
        info = self.asana.task(task, fresh=True)
        member = next((m for m in info.get('memberships') or []
                       if str((m.get('project') or {}).get('gid')) == self.project), None)
        if member is None:
            raise AdapterError('Task does not belong to the configured project.')
        section = str((member.get('section') or {}).get('gid'))
        moved = False
        if cancel and not info.get('completed') and section in (self.sections['ready'], self.sections['running']):
            if not self.sections.get('planning'):
                raise AdapterError('Planning section required for a stop.')
            self.act('move', task, {'to': 'Planning', 'reason': 'owner stop'}, lambda: self.asana.move(task, self.sections['planning']))
            moved = True
        cancelled = []
        for _ in range(2):  # a second pass catches an assignment queued by a poll racing this stop
            rows = self.task_rows(task)
            todo = [r for r in rows if r['state'] in self.ACTIVE and r['id'] not in cancelled]
            for row in todo if cancel else []:
                self.actions.append({'action': 'cancel', 'task': task, 'assignment': row['id']})
                if not self.dry_run:
                    code, answer = self.hub_call('POST', f'/v1/assignments/{row["id"]}/cancel', {})
                    if code not in (200, 201, 202):
                        raise AdapterError(f'the coordinator cancel {row["id"]}: {answer.get("error", code)}')
                cancelled.append(row['id'])
                self.comment_once(task, self.asana.stories(task), f'[hq-a{row["id"]}:cancelled]',
                                  f'HQ assignment {row["id"]} stop requested by the owner (was {row["state"]}). A running agent is stopped at its '
                                  'next heartbeat; a `stopped` comment follows when the coordinator confirms. Reports and changes already made are kept. '
                                  'Move the task to Ready to run it again.')
            if not todo:
                break
        rows = self.task_rows(task)
        live = [r for r in rows if r['state'] in self.ACTIVE + ('unknown',)]
        state = self.stop_state(live, bool(cancelled)) if live else (
            'stopped' if cancelled or rows and rows[0]['state'] == 'cancelled' else 'idle')
        return {'task': task, 'name': info.get('name') or '', 'moved': moved, 'state': state,
                'assignments': [r['id'] for r in rows if r['id'] in cancelled]}

    def stop_targets(self):
        """Tasks in Ready/Running of this project plus tasks of this project with an active or unknown assignment."""
        self.ensure_sections()
        found = {}
        for name in ('ready', 'running'):
            for t in self.asana.section_tasks(self.sections[name]):
                found[t['gid']] = True
        for row in self.stop_rows():
            match = re.match(r'asana:(\d+):', row.get('request_key') or '')
            if match and row['state'] in self.ACTIVE + ('unknown',) and match.group(1) not in found:
                info = self.asana.task(match.group(1))
                if any(str((m.get('project') or {}).get('gid')) == self.project for m in info.get('memberships') or []):
                    found[match.group(1)] = True
        return list(found)

    def stop_all(self, cancel=True):
        out = []
        for task in self.stop_targets():
            try:
                out.append(self.stop_task(task, cancel))
            except AdapterError as error:
                out.append({'task': task, 'name': '', 'moved': False, 'state': 'error', 'error': str(error)[:200], 'assignments': []})
        return out


def render(results):
    """One short owner message from stop results; the same text for the CLI."""
    if not results:
        return 'Nothing to stop: no task in Ready/Running and no active assignment.'
    lines = [f'{r["task"]} {r["name"][:50]}: ' + (LABEL.get(r['state']) or f'error: {r.get("error")}')
             + (' [moved to Planning]' if r['moved'] else '') for r in results]
    counts = {k: sum(r['state'] == k for r in results) for k in ('stopped', 'requested', 'pending', 'unknown', 'error')}
    lines.append('Total: ' + ', '.join(f'{k} {v}' for k, v in counts.items() if v)
                 + '. Reports and partial effects are kept; a new move into Ready resumes.')
    return '\n'.join(lines)


def run(adapter, target):
    """`target`: a task gid, `all` (stop everything in Ready/Running) or `status` (report without stopping)."""
    if target in ('all', 'status'):
        return adapter.stop_all(cancel=target == 'all')
    return [adapter.stop_task(target)]
