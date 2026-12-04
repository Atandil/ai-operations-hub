"""The Adapter: one poll cycle (`run_once`) over Asana and Coordinator."""
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

from .. import people, registry
from .common import (AdapterError, parse_time, utc_now,
                     TERMINAL,
                     COMMENT_LIMIT,
                     CONTINUATION)
from .routing import RoutingMixin
from .approvals import ApprovalsMixin
from .authorize import AuthorizeMixin
from .handoff import HandoffMixin
from .completion import CompletionMixin
from .advisor import AdvisorMixin
from .amend import AmendMixin
from .repair import RepairMixin
from .stop import StopMixin


class Adapter(RoutingMixin, ApprovalsMixin, AuthorizeMixin, HandoffMixin, CompletionMixin, AdvisorMixin, AmendMixin,
              RepairMixin, StopMixin):
    def __init__(self, asana, hub, config, dry_run=False, now=utc_now):
        self.asana, self.hub, self.config, self.dry_run, self.now = asana, hub, config, dry_run, now
        self.project = str(config['project_gid'])
        self.project_tag = config.get('project_tag', 'hq')
        self.accepted_outcome = config.get('accepted_outcome', 'Done')
        self.since = parse_time(config['since'])
        if self.since.tzinfo is None:
            raise AdapterError('config.since must include a timezone offset.')
        self.names = {'ready': 'Ready', 'running': 'Running', 'review': 'Review', **config.get('sections', {})}
        self.defaults = {'providers': ['claude', 'codex'], 'access': 'workspace-write',
                         'requirements': ['git-worktree'], 'timeout_seconds': 3600,
                         **config.get('defaults', {})}
        self.timezone = config.get('timezone', 'UTC')
        self.github_repo = config.get('github_repo')
        self.registry = registry.load()
        self.actions, self.errors, self.sections = [], [], {}
        self.titles, self.review_states = {}, {}
        self.people = people.load(config['people_file']) if config.get('people_file') else people.load()
        self.notifier = None

    # --- helpers -------------------------------------------------------------------
    def act(self, kind, task, detail, fn):
        self.actions.append({'action': kind, 'task': task, **detail})
        if not self.dry_run:
            fn()
            if kind == 'move' and detail.get('assignment') and self.notifier:
                self.notify_outcome(task, detail['assignment'], detail.get('to'), detail.get('reason'))

    REVIEW_REASONS = {'unknown': 'outcome unknown; reconcile on Coordinator', 'failed': 'assignment failed',
                      'cancelled': 'assignment cancelled', 'completed': 'completed but not verified as done',
                      'incomplete': 'run ended incomplete; not continued automatically'}

    def notify_outcome(self, task, aid, target, reason=None):
        """Extension point after a confirmed move into Done / Review. Notifications are not part of the core."""
        return []

    def source_author(self, info, event):
        """Person identified by the source (Asana user who moved the task to Ready, if mapped), else None."""
        gid = str((event.get('created_by') or {}).get('gid') or '')
        return next((k for k, p in self.people['people'].items() if gid and str(p.get('asana_gid') or '') == gid), None)

    def result_recipient(self, task, aid):
        """Resolve the project recipient first, then fall back to the immutable brief."""
        project_recipient = self.people.get('project_result_recipients', {}).get(self.project_tag)
        if project_recipient is not None:
            chat = self.people['people'].get(project_recipient, {}).get('chat_id')
            return (project_recipient, chat) if chat else (None, None)
        brief = ''  # unreadable assignment: legacy fallback to the default author
        try:
            status, view = self.hub.call('GET', f'/v1/assignments/{aid}')
            if status == 200:
                brief = ((view or {}).get('assignment') or {}).get('brief') or ''
        except (TypeError, ValueError, OSError, AdapterError):
            pass
        _, recipient = people.from_brief(self.people, brief)
        return recipient, (people.chat_id(self.people, recipient) if recipient else None)

    def hub_call(self, method, path, body=None):
        status, reply = self.hub.call(method, path, body)
        if status >= 500 or status in (401, 403):
            raise AdapterError(f'Coordinator {method} {path.split("?")[0]}: HTTP {status}')
        return status, reply or {}

    @staticmethod
    def has_marker(stories, marker):
        return any(marker in (s.get('text') or '') for s in stories)

    def comment_once(self, task, stories, marker, text):
        if self.has_marker(stories, marker):
            return False
        body = f'{marker} {text}'
        if len(body) > COMMENT_LIMIT:
            body = body[:COMMENT_LIMIT - 40] + '\n… (truncated; full text attached)'
        self.act('comment', task, {'marker': marker}, lambda: self.asana.comment(task, body))
        stories.append({'text': body})  # later checks in this cycle see it
        return True

    # --- cycle ---------------------------------------------------------------------
    def run_once(self):
        if not self.sections:
            by_name = {s['name']: s['gid'] for s in self.asana.sections(self.project)}
            missing = [n for n in self.names.values() if n not in by_name]
            if missing:
                raise AdapterError(f'Project sections missing: {missing}')
            self.sections = {k: by_name[n] for k, n in self.names.items()}
            for key, label in (('failed', 'Failed'), ('planning', 'Planning'), ('done', 'Done'), ('scheduler', 'Scheduler')):
                self.sections.setdefault(key, by_name.get(label, self.sections['review'] if key == 'failed' else None))
        # One bad task or one failing section listing must not stop the rest of the cycle (completion
        # reporting of Running tasks included). Errors are collected for the exit status and logs.
        self.errors = []
        seen = set()
        for name in ('ready', 'running'):
            try:
                tasks = self.asana.section_tasks(self.sections[name])
            except AdapterError as error:
                self.errors.append({'section': name, 'error': str(error)})
                continue
            self.titles.update({t['gid']: t.get('name') for t in tasks if t.get('name')})
            seen.update(t['gid'] for t in tasks)
            for task in tasks:
                try:
                    self.handle(task['gid'], name)
                except Exception as error:  # noqa: BLE001 - isolate every task-specific failure
                    self.errors.append({'task': task['gid'], 'section': name,
                                        'error': f'{error.__class__.__name__}: {error}'[:300]})
        try:  # a failed section listing must never look like "moved away" (checked inside)
            self.cancel_moved(seen)
        except Exception as error:  # noqa: BLE001
            self.errors.append({'cancel': f'{error.__class__.__name__}: {error}'[:300]})
        if self.config.get('scheduler_state') and not self.dry_run:
            from aihub.scheduler_runtime import tick
            try:
                self.actions.extend({'action': 'scheduler', 'schedule': sid, 'outcome': outcome}
                                    for sid, outcome in tick(self, self.errors))
            except Exception as error:
                self.errors.append({'scheduler': type(error).__name__ + ': ' + str(error)[:200]})
        return self.actions

    ACTIVE = ('queued', 'deferred', 'leased')

    def cancel_moved(self, seen):
        """the owner moving a task out of Ready/Running stops its active assignment.

        Reads the newest Coordinator assignments once; for an active one whose task (in this project) now sits in any
        other section or is completed, requests cancellation (queued/deferred end at once; a leased attempt is killed
        at its next heartbeat) and leaves one comment. Unknown outcomes are never touched (reconcile instead).
        """
        if any(e.get('section') for e in self.errors):
            self.actions.append({'action': 'stop-skipped', 'reason': 'a Ready/Running listing failed this cycle; retried next poll'})
            return
        status, reply = self.hub_call('GET', '/v1/assignments?request_key_prefix=' + urllib.parse.quote('asana:', safe=''))
        if status != 200:
            raise AdapterError(f'Coordinator assignment lookup: HTTP {status}')
        for row in reply.get('assignments', []):
            match = re.match(r'asana:(\d+):', row.get('request_key') or '')
            tracked = self.ACTIVE + ('unknown', 'cancelled')
            if not match or row.get('state') not in tracked or match.group(1) in seen:
                continue
            task = match.group(1)
            if row['state'] == 'cancelled' and not self.recent(row):
                continue
            info = self.asana.task(task)
            member = next((m for m in info.get('memberships') or []
                           if str((m.get('project') or {}).get('gid')) == self.project), None)
            if member is None:
                continue  # another project's adapter owns it
            section = str((member.get('section') or {}).get('gid'))
            if not info.get('completed') and section in (self.sections['ready'], self.sections['running']):
                continue  # listed after this cycle's section read
            where = next((self.names.get(k, k) for k, g in self.sections.items() if g == section), 'another section')
            aid = row['id']
            if row['state'] in ('unknown', 'cancelled'):
                self.acknowledge_stop(task, row, where)
                continue
            self.actions.append({'action': 'cancel', 'task': task, 'assignment': aid})
            if self.dry_run:
                continue
            code, answer = self.hub_call('POST', f'/v1/assignments/{aid}/cancel', {})
            if code not in (200, 201, 202):
                raise AdapterError(f'Coordinator cancel {aid}: {answer.get("error", code)}')
            self.comment_once(task, self.asana.stories(task), f'[hq-a{aid}:cancelled]',
                              f'HQ assignment {aid} cancelled: the task was moved to {where} while it was {row["state"]}. '
                              'Stop requested: a running agent is stopped at its next heartbeat (a `stopped` comment follows when the coordinator '
                              'confirms) and its Git delivery is skipped; changes it already made on hosts stay. '
                              'Move the task to Ready to run it again.')

    def recent(self, row, hours=24):
        try:
            return (self.now() - parse_time(row['updated_at'])).total_seconds() < hours * 3600
        except (KeyError, TypeError, ValueError):
            return False

    def acknowledge_stop(self, task, row, where):
        """Once-only follow-up of a stop from the coordinator's state: `stopped` (final, report kept) or unknown effects."""
        aid, stories = row['id'], self.asana.stories(task)
        if row['state'] == 'unknown':
            self.comment_once(task, stories, f'[hq-a{aid}:stop-unknown]',
                              f'Could not stop HQ assignment {aid}: its effects are unknown (task is in {where}). Nothing was cancelled '
                              'or replayed; check the host and reconcile it (`--command reconcile`).')
        elif self.has_marker(stories, f'[hq-a{aid}:cancelled]'):
            self.comment_once(task, stories, f'[hq-a{aid}:stopped]',
                              f'HQ assignment {aid} stopped: state cancelled. Its report, artifacts and any changes already '
                              'made are kept; nothing continues, recovers or is delivered from it. Move the task to Ready to run it again.')

    def config_error(self, task, stories, event, error, move=True, fix='Fix this field in the task notes', info=None):
        """Fixable, unexecuted configuration error: one actionable comment, then park in Planning.

        The marker keeps the comment single; a failed move is retried on later polls (see `handle`).
        Nothing re-enters Ready automatically: the owner fixes the field and moves the task to Ready again.
        `info` (unresolved metadata errors only) lets the Recovery Advisor add one advisory diagnosis to the comment.
        """
        if info is not None and not self.has_marker(stories, f'[hq-config:{event["gid"]}]'):
            error = f'{error}{self.advise_config(task, event, error, info)}'
        self.comment_once(task, stories, f'[hq-config:{event["gid"]}]',
                          f'Not dispatched, no attempt started: {error} {fix}, then move the '
                          'task to Ready again (a new Ready move is a new authorization). Moved to Planning.'
                          if self.sections.get('planning') else
                          f'Not dispatched, no attempt started: {error} {fix}, then move '
                          'the task out of Ready and back.')
        if move and self.sections.get('planning'):
            self.park(task, stories, event)

    def park(self, task, stories, event):
        """Move to Planning and record `[hq-parked:<event>]` once the move was made.

        Asana can coalesce the owner's re-entry into the old Ready story, so the story id alone cannot
        tell a fresh move from the rejected one. The park marker can: only the owner moves a parked task
        back into Ready (see `fresh_event`).
        """
        self.act('move', task, {'to': 'Planning', 'reason': 'config'},
                 lambda: self.asana.move(task, self.sections['planning']))
        self.comment_once(task, stories, f'[hq-parked:{event["gid"]}]',
                          'Moved to Planning; a later move into Ready is a new authorization.')

    def fresh_event(self, stories, event):
        """Identity of the current authorization behind the latest Ready story.

        Each completed park of a rejected authorization (config error) increments the revision, so a task
        found in Ready again, with no new Ready story, is a fresh owner authorization with its own request
        key and markers. Old events keep their markers, so a repeat poll of the same state is idempotent.
        """
        base, revision = event['gid'], 0
        while self.has_marker(stories, f'[hq-parked:{base if not revision else f"{base}-r{revision}"}]'):
            revision += 1
        return event if not revision else {**event, 'gid': f'{base}-r{revision}'}

    def ready_entries(self, stories):
        return [s for s in stories if s.get('resource_subtype') == 'section_changed'
                and (s.get('new_section') or {}).get('gid') == self.sections['ready']
                and parse_time(s['created_at']) >= self.since]

    def revoked(self, task):
        """True when a fresh read shows the task is no longer in Ready/Running (owner stop): no new work, no handoff.

        The cycle's section read can be a minute old; dispatch, continuation, recovery and outcome handoff re-check here.
        A task of another project, or one that cannot be placed, is not treated as revoked.
        """
        info = self.asana.task(task, fresh=True)
        member = next((m for m in info.get('memberships') or []
                       if str((m.get('project') or {}).get('gid')) == self.project), None)
        if member is None:
            return False
        section = str((member.get('section') or {}).get('gid'))
        if section in (self.sections.get('ready'), self.sections.get('running')):
            return False
        self.actions.append({'action': 'stop-skip', 'task': task, 'reason': 'task is no longer in Ready/Running'})
        return True

    def assignments(self, task):
        prefix = urllib.parse.quote(f'asana:{task}:ready:', safe='')
        status, reply = self.hub_call('GET', f'/v1/assignments?request_key_prefix={prefix}')
        if status != 200:
            raise AdapterError(f'Coordinator assignment lookup: HTTP {status}')
        return reply.get('assignments', [])

    def handle(self, task, section):
        """a task in Ready with no active assignment is authorized to run; one active assignment at most.

        Any move into Ready, manual or by the adapter, counts. Running or an active (queued/deferred/leased/unknown)
        assignment is only synced, so a task is never taken by two workers. A finished assignment is first reported
        (which moves the task out of Ready unless a handoff keeps it waiting there). A task left in Ready without a
        newer Ready move gets at most one automatic follow-up run (`after-a<id>`); if that fails it goes to Failed.
        """
        stories = self.asana.stories(task)
        existing = self.assignments(task)
        latest = existing[0] if existing else None
        if section == 'running' or (latest and latest['state'] not in TERMINAL):
            if latest:
                self.sync(task, section, stories, latest)
            return
        if latest and not any(self.has_marker(stories, f'[hq-a{latest["id"]}:{kind}]')
                              for kind in ('review', 'retained', 'handoff')):
            self.sync(task, section, stories, latest)
            return
        # A move into Ready not yet used by an assignment and newer than the last used one (Asana times only).
        used = {re.sub(r'-r\d+$', '', CONTINUATION.sub('', a['request_key']).split(':ready:', 1)[-1]) for a in existing}
        moves = self.ready_entries(stories)
        last = max((parse_time(e['created_at']) for e in moves if e['gid'] in used), default=None)
        entries = [e for e in moves if e['gid'] not in used and (last is None or parse_time(e['created_at']) > last)]
        if entries:
            event = self.fresh_event(stories, max(entries, key=lambda s: parse_time(s['created_at'])))
        elif latest and ':after-a' in latest['request_key'] and latest['state'] != 'completed':
            aid = latest['id']
            self.comment_once(task, stories, f'[hq-a{aid}:no-rerun]',
                              f'Automatic follow-up assignment {aid} did not complete; not retried again. '
                              'Move the task to Ready to run it once more.')
            self.move_terminal(task, aid, 'failed')
            return
        else:
            # No recorded move (coalesced, before `since`, or left by the adapter): a stable synthetic identity.
            event = self.fresh_event(stories, {'gid': f'after-a{latest["id"]}' if latest else 'initial',
                                               'created_at': (latest or {}).get('updated_at') or 'an unrecorded time'})
        key = f'asana:{task}:ready:{event["gid"]}'
        # A linked continuation (`<key>-c<predecessor id>`) is the same authorization; newest first.
        current = next((a for a in existing if CONTINUATION.sub('', a['request_key']) == key), None)
        if current:
            self.sync(task, section, stories, current)
        elif self.has_marker(stories, f'[hq-config:{event["gid"]}]'):
            # Comment already posted; only a failed (or raced) move to Planning can still be pending.
            if self.sections.get('planning'):
                self.park(task, stories, event)
        elif not self.has_marker(stories, f'[hq-blocked:{event["gid"]}]'):
            self.authorize(task, stories, event, key, latest)
