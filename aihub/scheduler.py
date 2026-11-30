"""Universal Scheduler core: scripts, agents and bounded workflows on one cadence engine.

Designed to be called from the existing Coordinator coordinator poll: ``Scheduler.tick(now)``.
No daemon, timers or workflow engine. State is one small SQLite file (or ``:memory:``).
External writers (Asana, private Git) are injected; this module never talks to a network.
Coordinator runtime adapters connect bounded agent actions to the existing Ready dispatcher.
"""
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
KINDS = ('script', 'agent', 'workflow')
CADENCES = ('interval', 'daily', 'weekly', 'annual')
WEEKDAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
NEEDS = {'planning': 'create_planning', 'ready': 'create_ready', 'context': 'write_context'}
MAX_HISTORY = 50
SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules(id TEXT PRIMARY KEY, version INTEGER, definition TEXT, status TEXT,
  stop_reason TEXT, last_slot TEXT, cursor TEXT, checkpoint TEXT, failures INTEGER DEFAULT 0, last_result TEXT);
CREATE TABLE IF NOT EXISTS claims(schedule TEXT, version INTEGER, slot TEXT, state TEXT, started TEXT,
  PRIMARY KEY(schedule, version, slot));
CREATE TABLE IF NOT EXISTS actions(key TEXT PRIMARY KEY, schedule TEXT, slot TEXT, kind TEXT, state TEXT, ref TEXT);
CREATE TABLE IF NOT EXISTS history(n INTEGER PRIMARY KEY AUTOINCREMENT, schedule TEXT, slot TEXT, outcome TEXT, note TEXT);
"""


class SchedulerError(Exception):
    pass


@dataclass
class Context:
    definition: dict
    slot: str
    now: datetime
    cursor: object
    checkpoint: object
    missed: int = 0


@dataclass
class Result:
    match: bool = False
    changed: bool = False
    report_link: str = None
    summary: str = ''
    actions: list = field(default_factory=list)
    cursor: object = None
    checkpoint: object = None


@dataclass
class Action:
    kind: str                    # planning | ready | context
    dedup_key: str               # stable per logical effect, e.g. a topic key
    title: str = ''
    body: str = ''
    target: str = ''             # Asana project GID for tasks
    allowed_actions: tuple = ()  # for Ready children: what the child may do
    path: str = ''               # repo path for context writes
    content: str = ''
    risky: bool = False          # live/destructive/public/unexpected-cost -> never Ready
    from_scheduler: bool = False  # triggered by an item the Scheduler itself created


def _utc(value, tz):
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return (dt.replace(tzinfo=ZoneInfo(tz)) if dt.tzinfo is None else dt).astimezone(UTC)


def _span(d):
    return _utc(d['start'], d['timezone']), (_utc(d['end'], d['timezone']) if d.get('end') else None)


def _at(day, hhmm, tz):
    # Naive local time resolved with fold=0: a DST gap lands on the first valid instant, a fold runs once.
    return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=ZoneInfo(tz)).astimezone(UTC)


def next_after(d, after):
    """Next nominal slot strictly after ``after`` (None = from start). Anchored to start, never to finish time."""
    start, _ = _span(d)
    c, tz = d['cadence'], d['timezone']
    if c['type'] == 'interval':
        if after is None or after < start:
            return start
        return start + timedelta(seconds=c['every_seconds'] * (int((after - start).total_seconds() // c['every_seconds']) + 1))
    ref = max(after, start - timedelta(microseconds=1)) if after else start - timedelta(microseconds=1)
    local = ref.astimezone(ZoneInfo(tz)).date()
    if c['type'] == 'daily':
        candidates = (_at(local + timedelta(days=i), c['at'], tz) for i in range(-1, 4))
    elif c['type'] == 'weekly':
        day = local + timedelta(days=(WEEKDAYS.index(c['weekday']) - local.weekday()) % 7)
        candidates = (_at(day + timedelta(days=7 * i), c['at'], tz) for i in range(2))
    else:
        def annual(year):
            try:
                day = date(year, c['month'], c['day'])
            except ValueError:  # 29 Feb in a common year
                day = date(year, c['month'], c['day'] - 1)
            return _at(day, c['at'], tz)
        candidates = (annual(local.year + i) for i in range(-1, 3))
    for cand in candidates:
        if cand > ref and cand >= start:
            return cand
    raise SchedulerError('No next slot found')


def due_slots(d, last, now):
    """(latest due nominal slot, number of earlier missed slots) or (None, 0)."""
    _, end = _span(d)
    now = min(now, end) if end else now
    nxt = next_after(d, last)
    if nxt > now:
        return None, 0
    if d['cadence']['type'] == 'interval':
        start, step = _span(d)[0], d['cadence']['every_seconds']
        k = lambda t: int((t - start).total_seconds() // step)
        return start + timedelta(seconds=step * k(now)), k(now) - k(nxt)
    latest, missed = nxt, 0
    while (n := next_after(d, latest)) <= now:
        latest, missed = n, missed + 1
    return latest, missed


def validate(d):
    for key in ('id', 'version', 'executor', 'start', 'cadence', 'timezone', 'approval'):
        if key not in d:
            raise SchedulerError(f'Definition lacks {key}')
    ZoneInfo(d['timezone'])  # IANA name or ZoneInfoNotFoundError
    ex, c = d['executor'], d['cadence']
    if ex.get('kind') not in KINDS or not ex.get('handler') or 'version' not in ex:
        raise SchedulerError('Executor needs kind, handler and version')
    if c.get('type') not in CADENCES:
        raise SchedulerError('Unknown cadence')
    if c['type'] == 'interval' and c.get('every_seconds', 0) < 1:
        raise SchedulerError('Interval needs every_seconds')
    if c['type'] != 'interval' and 'at' not in c:
        raise SchedulerError('Cadence needs at=HH:MM')
    if c['type'] == 'weekly' and c.get('weekday') not in WEEKDAYS:
        raise SchedulerError('Weekly cadence needs a lowercase weekday')
    if c['type'] == 'annual' and not (c.get('month') and c.get('day')):
        raise SchedulerError('Annual cadence needs month and day')
    if not d['approval'].get('approver') or not d['approval'].get('source'):
        raise SchedulerError('Activation needs a recorded owner approval (source and approver)')
    start, end = _span(d)
    if end and end <= start:
        raise SchedulerError('End must follow start')
    if d.get('missed', 'coalesce') not in ('coalesce', 'skip'):
        raise SchedulerError('Unknown missed-run policy')


class Scheduler:
    def __init__(self, asana, git, db=':memory:'):
        self.asana, self.git = asana, git
        self.db = sqlite3.connect(db, isolation_level=None)
        self.db.executescript(SCHEMA)
        self.registry = {}

    # -- definitions -----------------------------------------------------------------------
    def register(self, kind, name, version, fn):
        self.registry[(kind, name, version)] = fn

    def activate(self, d):
        validate(d)
        ex = d['executor']
        if (ex['kind'], ex['handler'], ex['version']) not in self.registry:
            raise SchedulerError('Unknown handler/version')
        row = self.db.execute('SELECT version FROM schedules WHERE id=?', (d['id'],)).fetchone()
        blob = json.dumps(d, sort_keys=True)
        if row is None:
            self.db.execute("INSERT INTO schedules(id,version,definition,status) VALUES(?,?,?,'active')", (d['id'], d['version'], blob))
        elif d['version'] > row[0]:  # new version keeps cursor/checkpoint; status must be re-set explicitly if revoked
            self.db.execute("UPDATE schedules SET version=?, definition=? WHERE id=?", (d['version'], blob, d['id']))
        else:
            raise SchedulerError('Version must increase')

    def _set_status(self, sid, status, reason=None):
        self.db.execute('UPDATE schedules SET status=?, stop_reason=? WHERE id=?', (status, reason, sid))

    def pause(self, sid):
        self._set_status(sid, 'paused')

    def resume(self, sid):
        if self.status(sid)['status'] != 'paused':
            raise SchedulerError('Only a paused schedule can resume')
        self._set_status(sid, 'active')

    def revoke(self, sid):
        self._set_status(sid, 'revoked', 'manual_stop')

    def stop(self, sid):
        self._set_status(sid, 'stopped', 'manual_stop')

    def status(self, sid):
        r = self.db.execute('SELECT status, stop_reason, failures, last_result, cursor, checkpoint, last_slot FROM schedules WHERE id=?', (sid,)).fetchone()
        return dict(zip(('status', 'stop_reason', 'failures', 'last_result', 'cursor', 'checkpoint', 'last_slot'),
                        (*r[:4], json.loads(r[4]) if r[4] else None, json.loads(r[5]) if r[5] else None, r[6]), strict=True))

    def actions(self, sid):
        return self.db.execute('SELECT key, kind, state, ref FROM actions WHERE schedule=? ORDER BY rowid', (sid,)).fetchall()

    def history(self, sid):
        return self.db.execute('SELECT slot, outcome, note FROM history WHERE schedule=? ORDER BY n', (sid,)).fetchall()

    # -- coordinator entry point -------------------------------------------------------------
    def tick(self, now, definition_filter=None):
        """Run what is due at ``now`` (aware datetime). Safe to call every poll; returns outcomes of this tick."""
        out = []
        for sid, blob in self.db.execute("SELECT id, definition FROM schedules WHERE status='active'").fetchall():
            d = json.loads(blob)
            if definition_filter and not definition_filter(d):
                continue
            self._reconcile(sid)
            _, end = _span(d)
            if end and now > end and self.status(sid)['status'] == 'active':
                self._finish(d, 'expired', '', 'End deadline passed without a goal match', None)
                out.append((sid, 'expired'))
            else:
                out.extend(self._run_due(d, now.astimezone(UTC)))
        return out

    def _run_due(self, d, now):
        sid, ver = d['id'], d['version']
        if _span(d)[0] > now:
            return []
        if self.db.execute("SELECT 1 FROM claims WHERE schedule=? AND state='unknown'", (sid,)).fetchone():
            return []  # unknown handler effects need explicit reconciliation
        if self.db.execute("SELECT 1 FROM actions WHERE schedule=? AND state IN ('pending','unknown')", (sid,)).fetchone():
            return []
        stale = self.db.execute("SELECT slot, started FROM claims WHERE schedule=? AND state='running'", (sid,)).fetchall()
        for slot, started in stale:
            if now - datetime.fromisoformat(started) <= timedelta(seconds=d.get('max_runtime_seconds', 600)):
                return []  # no overlap
            self.db.execute("UPDATE claims SET state='unknown' WHERE schedule=? AND slot=?", (sid, slot))
            self._history(sid, slot, 'unknown', 'Run exceeded runtime bound; effects unverified, not retried')
            return []
        st = self.status(sid)
        latest, missed = due_slots(d, datetime.fromisoformat(st['last_slot']) if st['last_slot'] else None, now)
        if latest is None:
            return []
        slot = latest.isoformat()
        self.db.execute('UPDATE schedules SET last_slot=? WHERE id=?', (slot, sid))  # nominal cursor advances once
        if missed and d.get('missed', 'coalesce') == 'skip' and (now - latest).total_seconds() > d.get('grace_seconds', 0):
            self._history(sid, slot, 'skipped', f'{missed + 1} missed slots skipped')
            return [(sid, 'skipped')]
        try:
            self.db.execute("INSERT INTO claims VALUES(?,?,?,'running',?)", (sid, ver, slot, now.isoformat()))
        except sqlite3.IntegrityError:
            return []  # another coordinator already holds this (schedule, version, slot)
        outcome = self._execute(d, slot, now, missed)
        return [(sid, outcome)]

    def _execute(self, d, slot, now, missed):
        sid, ex = d['id'], d['executor']
        st = self.status(sid)
        ctx = Context(d, slot, now, st['cursor'], st['checkpoint'], missed)
        try:
            res = self.registry[(ex['kind'], ex['handler'], ex['version'])](ctx)
        except Exception as exc:  # unknown effects of the handler itself are never retried within the slot
            self.db.execute("UPDATE claims SET state='unknown' WHERE schedule=? AND version=? AND slot=?", (sid, d['version'], slot))
            failures = st['failures'] + 1
            self.db.execute('UPDATE schedules SET failures=? WHERE id=?', (failures, sid))
            self._history(sid, slot, 'failed', type(exc).__name__)
            if failures >= d.get('max_failures', 3):
                self._finish(d, 'failed', slot, f'{type(exc).__name__} after {failures} consecutive failures', None)
            return 'failed'
        created = []
        for act in res.actions[:d.get('grant', {}).get('max_actions', 5)]:
            created.append(self._act(d, slot, act))
        self.db.execute('UPDATE schedules SET failures=0, cursor=?, checkpoint=?, last_result=? WHERE id=?',
                        (json.dumps(res.cursor if res.cursor is not None else st['cursor']),
                         json.dumps(res.checkpoint if res.checkpoint is not None else st['checkpoint']),
                         res.summary[:200], sid))
        self.db.execute("UPDATE claims SET state='done' WHERE schedule=? AND version=? AND slot=?", (sid, d['version'], slot))
        self._history(sid, slot, 'match' if res.match else 'changed' if res.changed else 'nochange', res.summary[:120])
        if res.match and all(c in ('done', 'duplicate') for c in created) and d.get('stop_on_match') and self.status(sid)['status'] == 'active':
            self._finish(d, 'goal_met', slot, res.summary, res.report_link)
        elif res.changed or any(c in ('denied', 'unknown') for c in created):
            self._notify(d, slot, res.summary, res.report_link, extra=[c for c in created if c in ('denied', 'unknown')])
        return 'match' if res.match else 'changed' if res.changed else 'nochange'

    # -- permission boundary ---------------------------------------------------------------------
    def _authorize(self, d, act):
        """Return (kind, reason). kind may be downgraded ready->planning; kind None means denied."""
        if self.status(d['id'])['status'] != 'active':
            return None, 'schedule paused or revoked'
        if getattr(self, 'active_check', None):
            try:
                self.active_check(d)
            except Exception:
                return None, 'schedule no longer active or scope changed'
        grant = d.get('grant') or {}
        if act.kind not in NEEDS:
            return None, 'unknown action kind'
        if act.from_scheduler:
            return None, 'recursion: triggered by a Scheduler-created item'
        kind = act.kind
        if kind == 'ready' and act.risky:
            kind = 'planning'  # live/destructive/public/paid work stays a non-executable proposal
        if NEEDS[kind] not in grant.get('actions', ()):
            return None, f'grant lacks {NEEDS[kind]}'
        if kind == 'context':
            if not any(act.path.startswith(p) for p in grant.get('paths', ())) or '..' in act.path:
                return None, 'path outside grant'
            return kind, ''
        if act.target not in grant.get('targets', ()):
            return None, 'target outside grant'
        if kind == 'ready':
            auth = grant.get('ready_authorization') or {}
            if not auth.get('id') or not set(act.allowed_actions) <= set(auth.get('allowed_actions', ())):
                return None, 'Ready needs an execution authorization covering the child actions'
        return kind, ''

    def _provenance(self, d, slot, act, kind):
        grant, scope = d.get('grant') or {}, dict(title=act.title, body=act.body, target=act.target, allowed_actions=sorted(act.allowed_actions))
        prov = dict(scheduler_origin=True, schedule=d['id'], schedule_version=d['version'], occurrence=slot,
                    owner_source=d['approval']['source'], approver=d['approval']['approver'], target=act.target,
                    allowed_actions=sorted(act.allowed_actions) if kind == 'ready' else [],
                    scope_sha256=hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest(), executable=kind == 'ready')
        if kind == 'ready':  # each Ready child consumes its own authorization occurrence; the writer enforces consumption
            prov['authorization_ref'] = f"{grant['ready_authorization']['id']}#{slot}"
        return prov

    # -- effects with stable keys, readback and no blind retry ---------------------------------------
    def _key(self, d, act):
        return hashlib.sha256(f"{d['id']}:{act.kind if act.kind != 'ready' else 'task'}:{act.dedup_key}".encode()).hexdigest()[:16]

    def _act(self, d, slot, act):
        key, sid = self._key(d, act), d['id']
        row = self.db.execute('SELECT state FROM actions WHERE key=?', (key,)).fetchone()
        if row:  # the logical effect already exists, is denied before, or awaits reconciliation: never repeat
            return 'duplicate' if row[0] == 'done' else row[0]
        kind, reason = self._authorize(d, act)
        if kind is None:
            self.db.execute("INSERT INTO actions VALUES(?,?,?,?,'denied',?)", (key, sid, slot, act.kind, reason))
            return 'denied'
        title = act.title if kind == act.kind else '[NON-EXECUTABLE PROPOSAL] ' + act.title
        if kind == 'context':
            marker = f'<!-- hub-scheduler:{key} -->'
            return self._effect(key, sid, slot, 'context', lambda: self.git.find(act.path, marker),
                                lambda: self.git.append(act.path, f'{marker}\n{act.content}\n'))
        prov = self._provenance(d, slot, act, kind)
        return self._effect(key, sid, slot, kind, lambda: self.asana.find(key),
                            lambda: self.asana.create(kind, key, title, act.body, prov))

    def _effect(self, key, sid, slot, kind, find, do):
        self.db.execute("INSERT INTO actions VALUES(?,?,?,?,'pending',NULL)", (key, sid, slot, kind))
        try:
            ref = find() or do()  # readback first: the effect may already exist
        except Exception:  # lost response: effect may or may not exist; reconcile later by readback only
            self.db.execute("UPDATE actions SET state='unknown' WHERE key=?", (key,))
            return 'unknown'
        self.db.execute("UPDATE actions SET state='done', ref=? WHERE key=?", (str(ref), key))
        return 'done'

    def _reconcile(self, sid):
        for key, kind, _state in self.db.execute("SELECT key, kind, state FROM actions WHERE schedule=? AND state IN ('pending','unknown')", (sid,)).fetchall():
            ref = None
            try:
                ref = self.git.find_key(key) if kind == 'context' else self.asana.find_comment(key) if kind == 'notify' else self.asana.find(key)
            except Exception:
                continue
            if ref:
                self.db.execute("UPDATE actions SET state='done', ref=? WHERE key=?", (str(ref), key))

    # -- notifications (Asana comment v1; meaningful events only) ----------------------------------------
    def _notify(self, d, slot, summary, link, extra=()):
        marker = f"[hub-scheduler:{d['id']}:v{d['version']}:{slot}]"
        text = f"{marker} {summary[:300]}" + (f' Report: {link}' if link else '') + (f' Needs attention: {", ".join(extra)}' if extra else '')
        if not self.db.execute('SELECT 1 FROM actions WHERE key=?', (marker,)).fetchone():
            self._effect(marker, d['id'], slot, 'notify', lambda: self.asana.find_comment(marker),
                         lambda: self.asana.comment(d.get('parent_task', ''), marker, text))

    def _finish(self, d, reason, slot, summary, link):
        self._set_status(d['id'], 'finished', reason)
        self._history(d['id'], slot, reason, summary[:120])
        self._notify(d, f'final-{reason}', f'Final: {reason}. {summary}', link)

    def _history(self, sid, slot, outcome, note):
        self.db.execute('INSERT INTO history(schedule,slot,outcome,note) VALUES(?,?,?,?)', (sid, slot, outcome, note))
        self.db.execute('DELETE FROM history WHERE schedule=? AND n NOT IN (SELECT n FROM history WHERE schedule=? ORDER BY n DESC LIMIT ?)', (sid, sid, MAX_HISTORY))
