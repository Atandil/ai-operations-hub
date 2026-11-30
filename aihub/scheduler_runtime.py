""" schedule discovery in Asana; execution through the existing Coordinator poll."""
import fcntl
import hashlib
import re
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from aihub.scheduler import Action, Result, Scheduler

SCHEDULE_FIELDS = 'notes,completed,memberships.project.gid,memberships.section.gid'


class AsanaWriter:
    def __init__(self, adapter, definitions=None):
        self.definitions = definitions or []
        self.adapter = adapter
        self.api = adapter.asana
        self.project = adapter.project
        self.recovery_keys = None

    def check_active(self, sid):
        d = next(d for d in self.definitions if d['id'] == sid)
        info = self.api.task(d['parent_task'], fresh=True)
        if not in_scheduler(info, self.adapter) or definition_hash(info.get('notes') or '') != d['notes_sha256']:
            raise ValueError('Schedule paused, removed, completed or changed; no new actions released')
        return True

    def find(self, key):
        if self.recovery_keys is not None and key not in self.recovery_keys:
            return None  # fresh journal key: no historical Asana scan before creation
        # New actions are children of their definition: bounded recovery, including completed children.
        tasks = [task for d in self.definitions
                 for task in self.api.subtasks(d['parent_task'])]
        # Legacy definitions used project-level tasks. Only those definitions need recovery scans.
        if any(not d.get('source_project_gid') for d in self.definitions):
            tasks += self.api.get_all(f'/projects/{self.project}/tasks', opt_fields='gid,notes')
        for task in tasks:
            notes = task.get('notes') or ''
            if f'[hub-scheduler-action:{key}]' not in notes:
                continue
            provenance = json.loads(notes.split('Scheduler provenance: ', 1)[1])
            if provenance['executable']:
                stories = self.api.stories(task['gid'])
                if not any(s.get('resource_subtype') == 'section_changed'
                           and (s.get('new_section') or {}).get('gid') == self.adapter.sections['ready']
                           for s in stories):
                    raise ValueError('Ready task exists but release outcome requires reconciliation')
            return task['gid']
        return None

    def create(self, kind, key, title, body, provenance):
        if provenance['target'] != self.project:
            raise ValueError('Unsupported target project')
        self.check_active(provenance['schedule'])
        notes = f'[hub-scheduler-action:{key}]\n{body}\nScheduler provenance: ' + json.dumps(provenance, sort_keys=True)
        # Create in Planning first: an ambiguous response must never release executable work.
        task = self.api._call('POST', '/tasks', body={'data': {
            'name': title, 'notes': notes, 'parent': next(d['parent_task'] for d in self.definitions if d['id'] == provenance['schedule']), 'projects': [self.project],
            'memberships': [{'project': self.project, 'section': self.adapter.sections['planning']}]}})['data']['gid']
        if kind == 'ready':
            info = self.api.task(task)
            scope = {k: info.get(k) for k in ('gid', 'name', 'notes', 'workspace', 'permalink_url')}
            # Snapshot before Ready. The normal dispatcher consumes the actual Ready story once.
            snapshot = '[hub-scheduler-scope] ' + json.dumps(scope, sort_keys=True)
            if len(snapshot) > 6000:
                raise ValueError('Ready scope snapshot exceeds Asana comment limit; task held in Planning')
            self.api.comment(task, snapshot)
            self.check_active(provenance['schedule'])
            self.api.move(task, self.adapter.sections['ready'])
        return task

    def find_comment(self, key):
        for definition in self.definitions:
            parent = definition['parent_task']
            found = next((s['gid'] for s in self.api.stories(parent) if key in (s.get('text') or '')), None)
            if found:
                return found
        return None

    def comment(self, parent, marker, text):
        if parent not in {d['parent_task'] for d in self.definitions}:
            raise ValueError('Notification parent outside configured scope')
        self.api.comment(parent, text)
        return self.find_comment(marker)


class DisabledGitWriter:
    """Context writes are held until an explicit private Git delivery adapter is configured."""
    def find(self, *args):
        raise ValueError('Live context writer not configured')
    find_key = find
    append = find


def bounded_job(ctx):
    """Deterministic actions from an owner-approved definition; agents use normal Ready dispatch."""
    d = ctx.definition
    return Result(match=d.get('stop_on_match', False), changed=bool(d.get('actions')),
                  summary=d.get('summary', 'Scheduled bounded job'), report_link=d.get('report_link'),
                  actions=[Action(**a) for a in d.get('actions', [])])



TRANSIENT = re.compile(r'unreachable|HTTP (429|5\d\d)|timed out')


def is_transient(exc):
    """Connectivity-type failure (Asana/coordinator unreachable, timeout, 429/5xx): retried next cycle."""
    return isinstance(exc, OSError) or bool(TRANSIENT.search(str(exc)))


def definition_hash(notes):
    return hashlib.sha256(notes.encode()).hexdigest()


def parse_definition(info):
    """One JSON object after HQ-Schedule: in ordinary task notes; no custom fields."""
    notes = info.get('notes') or ''
    if 'HQ-Schedule:' not in notes:
        raise ValueError('Schedule task needs its agreed definition after HQ-Schedule:')
    definition, _ = json.JSONDecoder().raw_decode(notes.split('HQ-Schedule:', 1)[1].lstrip())
    if not isinstance(definition, dict):
        raise ValueError('HQ-Schedule must contain an object')
    return definition


def in_scheduler(info, adapter):
    return not info.get('completed') and any(
        str((m.get('project') or {}).get('gid')) == adapter.project
        and str((m.get('section') or {}).get('gid')) == adapter.sections['scheduler']
        for m in info.get('memberships', []))


def discover(adapter, scheduler, errors=None, parked=None):
    """Capture an owner Scheduler entry once. Later note edits cannot expand that grant.

    With `errors`, an entry that cannot run (changed notes, invalid definition, no owner entry move,
    finished) is moved to Review with one comment saying why, recorded in `parked`, and the other
    schedules still run; a failed move is reported in `errors`. Without `errors` the first failure is raised."""
    active = set()
    for item in adapter.asana.section_tasks(adapter.sections['scheduler'], SCHEDULE_FIELDS):
        try:
            reason = discover_one(adapter, scheduler, item, active)
        except Exception as error:  # noqa: BLE001 - isolate every schedule-specific failure
            if errors is None:
                raise
            if is_transient(error):  # connectivity is not a schedule fault: keep it active, retry next cycle
                errors.append({'scheduler': f'transient failure on {item["gid"]}: {str(error)[:200]}'})
                active.add('asana:' + item['gid'])
                continue
            reason = type(error).__name__ + ': ' + str(error)[:200]
        if reason and errors is not None:
            try:
                park(adapter, item['gid'], reason)
                _record_park(scheduler, 'asana:' + item['gid'])
                if parked is not None:
                    parked.append(('asana:' + item['gid'], 'review'))
            except Exception as error:  # noqa: BLE001
                errors.append({'scheduler': f'{reason} (not moved to Review: {type(error).__name__}: {error})'[:300]})
    for sid, blob in scheduler.db.execute("SELECT id, definition FROM schedules WHERE status='active'").fetchall():
        if belongs_to_project(json.loads(blob), adapter) and sid not in active:
            scheduler.pause(sid)  # no cascade to independently authorized children
    return [d for row in scheduler.db.execute('SELECT definition FROM schedules')
            if belongs_to_project(d := json.loads(row[0]), adapter)]


PARKS = 'CREATE TABLE IF NOT EXISTS scheduler_parks(id TEXT PRIMARY KEY, count INTEGER NOT NULL)'


def _record_park(scheduler, sid):
    """Remember a completed move into Review. The park and the owner share one Asana identity, and Asana
    deletes both stories when the task goes straight back, so the return is only visible here."""
    scheduler.db.execute(PARKS)
    scheduler.db.execute('INSERT INTO scheduler_parks VALUES (?, 1) ON CONFLICT(id) DO UPDATE SET count=count+1', (sid,))
    scheduler.db.commit()


def _parks(scheduler, sid):
    scheduler.db.execute(PARKS)
    row = scheduler.db.execute('SELECT count FROM scheduler_parks WHERE id=?', (sid,)).fetchone()
    return row[0] if row else None


def park(adapter, task, reason):
    """Leave a Scheduler entry that does not run for the owner: one comment, then Review.
    Moving it back from Review is a new owner entry, which approves the then-current notes."""
    adapter.asana.comment(task, f'[hq-schedule:review] This schedule is in Scheduler but does not run: {reason} '
                                'Moved to Review. To run it, agree the description and move the task back to Scheduler; '
                                'that move approves the current definition.')
    adapter.asana.move(task, adapter.sections['review'])


def _owner_entry(adapter, stories):
    """Latest owner move into Scheduler after `since`, or None."""
    from aihub.asana_adapter import parse_time
    entries = [story for story in stories if story.get('resource_subtype') == 'section_changed'
               and str((story.get('new_section') or {}).get('gid')) == adapter.sections['scheduler']
               and str((story.get('created_by') or {}).get('gid')) == str(adapter.config['owner_gid'])
               and parse_time(story['created_at']) >= adapter.since]
    return max(entries, key=lambda story: parse_time(story['created_at'])) if entries else None


def _new_definition(adapter, info, event, previous, sid, digest):
    """Validated definition for a fresh owner activation event."""
    d = parse_definition(info)
    if any(str(target) != adapter.project for target in d.get('grant', {}).get('targets', [])):
        raise ValueError('Schedule targets must belong to its configured source project')
    d.update(id=sid, source_project_gid=adapter.project, project_tag=adapter.project_tag, parent_task=info['gid'], version=(previous['version'] + 1 if previous else 1),
             notes_sha256=digest, approval={'approver': adapter.config['owner_gid'],
                'source': f'Asana Scheduler entry {event["gid"]}', 'event': event['gid']})
    if 'write_context' in d.get('grant', {}).get('actions', []):
        raise ValueError('Live context writes require a configured private Git writer')
    if d.get('grant', {}).get('ready_authorization'):
        d['grant']['ready_authorization']['id'] = f'{sid}:v{d["version"]}:{event["gid"]}'
    return d


def discover_one(adapter, scheduler, info, active):
    """Discover one Scheduler entry; adds its id to `active` when it may run, else returns why it does not."""
    if not in_scheduler(info, adapter):
        return
    event = _owner_entry(adapter, adapter.asana.stories(info['gid']))
    if event is None:  # presence alone is not an owner/delegated activation event
        return 'no owner move into Scheduler was recorded (Asana drops a move straight back into the section it just left).'
    sid = 'asana:' + info['gid']
    row = scheduler.db.execute('SELECT definition FROM schedules WHERE id=?', (sid,)).fetchone()
    previous = json.loads(row[0]) if row else None
    if previous and not belongs_to_project(previous, adapter):
        raise ValueError('Schedule already belongs to another source project')
    digest = definition_hash(info.get('notes') or '')
    parks = _parks(scheduler, sid)
    if parks is not None:  # found in Scheduler after its N-th completed park: the owner's N-th re-entry
        event = dict(event, gid=f'{event["gid"]}-r{parks}')
    if previous and previous['approval']['event'] == event['gid']:
        if previous['notes_sha256'] != digest:
            scheduler.pause(sid)
            raise ValueError(f'Schedule {info["gid"]} changed; approved snapshot retained. Agree scope and re-enter Scheduler.')
        active.add(sid)
        status = scheduler.status(sid)
        if status['status'] == 'finished':
            return f'it finished ({status["stop_reason"] or "no reason recorded"}).'
        return None
    scheduler.activate(_new_definition(adapter, info, event, previous, sid, digest))
    # A new explicit owner entry may resume a paused/revoked/finished definition;
    # existing claims/actions are retained, so this cannot replay unknown effects.
    scheduler._set_status(sid, 'active')
    active.add(sid)


def belongs_to_project(definition, adapter):
    # Existing untagged schedules were exclusively HQ; retain their immutable definitions.
    return definition.get('source_project_gid', adapter.project) == adapter.project


def tick(adapter, errors=None):
    state = adapter.config.get('scheduler_state')
    if not state or adapter.dry_run:
        return []
    Path(state).parent.mkdir(parents=True, exist_ok=True)
    with open(state + '.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        writer = AsanaWriter(adapter)
        scheduler = Scheduler(writer, DisabledGitWriter(), state)
        try:
            for kind in ('script', 'agent', 'workflow'):
                scheduler.register(kind, 'bounded', 1, bounded_job)
            writer.recovery_keys = {row[0] for row in scheduler.db.execute(
                "SELECT key FROM actions WHERE state IN ('pending','unknown')")}
            parked = []
            stats = getattr(adapter.asana, 'stats', None)
            requests_before = stats['requests'] if stats is not None else 0
            started = time.monotonic()
            try:
                writer.definitions = discover(adapter, scheduler, errors, parked)
            finally:
                if stats is not None:
                    stats['scheduler_discovery_requests'] = (
                        stats.get('scheduler_discovery_requests', 0) + stats['requests'] - requests_before)
                    stats['scheduler_discovery_seconds'] = round(
                        stats.get('scheduler_discovery_seconds', 0) + time.monotonic() - started, 3)
            scheduler.active_check = lambda d: writer.check_active(d['id'])
            return parked + scheduler.tick(datetime.now(timezone.utc), lambda d: belongs_to_project(d, adapter))
        finally:
            scheduler.db.close()
