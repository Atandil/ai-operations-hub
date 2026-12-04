"""Ready authorization: one observed move into Ready creates one assignment."""
import datetime as dt
import hashlib
import json

from .. import people
from .common import (AdapterError, ConfigError, COMMENT_LIMIT, TERMINAL,
                     ROUTING_KEYS, directive_lines, parse_time)


class AuthorizeMixin:
    def authorize(self, task, stories, event, key, previous):
        info = live = self.asana.task(task)
        # Permanent block that needs correction: one comment, park in Planning (retried by `handle`). Transient
        # waits (gates, dependencies, previous assignment active) never come through here and stay in Ready.
        blocked = lambda reason: self.config_error(  # noqa: E731
            task, stories, event, reason, fix='Resolve this')
        if info.get('completed'):
            return blocked('the task is marked complete.')
        scheduler_snapshot = next((s.get('text', '') for s in stories
                                   if s.get('text', '').startswith('[hub-scheduler-scope] ')
                                   and str((s.get('created_by') or {}).get('gid')) == str(self.config.get('owner_gid'))), None)
        if '[hub-scheduler-action:' in (info.get('notes') or '') and not scheduler_snapshot:
            return blocked('Scheduler child lacks an owner-authored immutable scope snapshot.')
        if scheduler_snapshot:
            info = json.loads(scheduler_snapshot[len('[hub-scheduler-scope] '):])
        # A gate wait must not silently expand the authorized scope on later polls.
        snapshot_marker = f'[hq-snapshot:{event["gid"]}]'
        # the scope snapshot is written to Asana only when dispatch has to wait (gates, dependencies, a
        # previous active assignment, a Coordinator error); an immediate dispatch keeps the brief on Coordinator only.
        persist = lambda: None  # noqa: E731
        snapshot = next((s.get('text', '') for s in stories
                         if s.get('text', '').startswith(snapshot_marker + ' ')), None)
        if snapshot and not scheduler_snapshot:
            info = json.loads(snapshot[len(snapshot_marker) + 1:])
            if 'snapshot_parts' in info:
                chunks = []
                for index in range(info['snapshot_parts']):
                    marker = f'[hq-snapshot-part:{event["gid"]}:{info["sha256"]}:{index}] '
                    part = next((s.get('text', '')[len(marker):] for s in stories
                                 if s.get('text', '').startswith(marker)), None)
                    if part is None:
                        raise AdapterError('Incomplete scope snapshot; reconcile missing parts before dispatch.')
                    chunks.append(part)
                payload = ''.join(chunks)
                if hashlib.sha256(payload.encode()).hexdigest() != info['sha256']:
                    raise AdapterError('Scope snapshot digest mismatch; reconcile before dispatch.')
                info = json.loads(payload)
            # The wait keeps dependency and gate identity; the description is the owner's latest (Ready authorises the task).
            if '[hub-scheduler-action:' not in (info.get('notes') or '') and isinstance(live.get('notes'), str) and live['notes'].strip():
                info = {**info, 'name': live.get('name') or info.get('name'), 'notes': live['notes']}
        else:
            try:
                configured = self.gates(info)
                self.routing(info, configured)
            except ConfigError as error:
                fixed = None if scheduler_snapshot else self.repair_notes(task, stories, event, info, error)
                if fixed is None:
                    return self.config_error(task, stories, event, f'invalid task metadata: {error}', info=info)
                info = live = fixed
                configured = self.gates(info)
                self.routing(info, configured)
            if (configured['dependencies'] or configured['not_before'] or configured['approvals']
                    or any(line.partition(':')[0] in ROUTING_KEYS for line in directive_lines(info.get('notes')))):
                frozen = info
                persist = lambda: self.persist_snapshot(task, stories, snapshot_marker, event, frozen)  # noqa: E731
        if info.get('completed'):
            return blocked('the task is marked complete.')
        try:
            gates = self.gates(info)
            route = self.routing(info, gates)
        except ConfigError as error:
            return self.config_error(task, stories, event, f'invalid task metadata: {error}', info=info)
        normalised = sorted(set(gates['normalised'] + route['normalised']))
        if normalised:
            note = f'Ignored identical duplicate directives ({", ".join(normalised)}); dispatching. Conflicting values would have been rejected.'
            self.comment_once(task, stories, f'[hq-normalised:{event["gid"]}]', note)
            route['line'].append(note)
        sources = self.dependency_sources(info)
        if sources is None:
            persist()
            self.comment_once(task, stories, f'[hq-dependencies:{event["gid"]}]',
                              'Waiting for successful prerequisite reports and pushed artifacts '
                              f'({", ".join(gates["dependencies"])}); the Ready authorization and scope are retained. '
                              'Review to Done is not required.')
            return
        pending = self.gate_status(task, stories, gates)
        for approval_id, scope in gates['approvals'].items():
            if self.approval_state(stories, approval_id, scope)[0] == 'approved':
                continue
            digest = self.approval_hash(approval_id, scope)
            self.comment_once(task, stories, f'[hq-approval-request:{approval_id}:{digest}]',
                              f'Authorization record required for: {scope}\nUse the existing owner instruction under AGENTS.md; '
                              'record a decision with `--command approve|reject|changes|revoke '
                              f'--approval {approval_id}` (comment starting `HQ-APPROVAL-DECISION {approval_id} {digest} <decision>: <reason>`).')
        if pending:
            persist()
            status = hashlib.sha256('\n'.join(pending).encode()).hexdigest()[:8]
            self.comment_once(task, stories, f'[hq-gate:{event["gid"]}:{status}]',
                              'Ready authorization retained but NOT executable yet; no attempt started. Pending gates:\n'
                              + '\n'.join(f'- {line}' for line in pending))
            return
        not_before, nb_line = self.not_before(info)
        if not not_before and gates['not_before']:
            not_before = gates['not_before'].isoformat()
            nb_line = f'not_before: {not_before} (HQ-Not-Before)'
        approvals = [f'Owner approval {i} [{self.approval_hash(i, sc)}] granted for: {sc}' for i, sc in gates['approvals'].items()]
        sources = sources + approvals + route['line']
        author, recipient, unresolved = people.parse(self.people, info.get('notes'), self.source_author(info, event))
        sources = sources + people.brief_lines(self.people, author, recipient, unresolved)
        brief = '\n'.join(line for line in [
            f'Asana task {task}: {info.get("name", "").strip()}',
            f'URL: {info.get("permalink_url", "")}',
            f'Source project: {self.project_tag} ({self.project}); accepted outcome: {self.accepted_outcome}.',
            f'Authorization: moved into Ready at {event["created_at"]} (story {event["gid"]}); '
            f'scope snapshot taken {self.now().strftime("%Y-%m-%dT%H:%M:%SZ")}. Later owner edits are applied before start or before the task closes; this brief is the record of what this attempt received.',
            nb_line, '', (info.get('notes') or '').strip() or '(no description)', *sources] if line is not None)
        if len(brief.encode()) <= 32000:
            context = self.owner_context(stories, event, previous, 31000 - len(brief.encode()))
            brief = brief + ('\n\n' + context if context else '')
        if len(brief.encode()) > 32000:
            return blocked('the task description exceeds the 32,000-byte brief limit, so its scope cannot be '
                           'snapshotted without truncation. Shorten it or move detail into an attachment.')
        workspace = (info.get('workspace') or {}).get('gid') or self.config.get('workspace_gid', 'unknown')
        body = {'request_key': key, 'brief': brief, 'timeout_seconds': self.defaults['timeout_seconds'],
                'requirements': route['requirements'],
                'providers': route['providers'], 'access': route['access']}
        if not_before:
            body['not_before'] = not_before
        if previous:
            body['previous_assignment_id'] = int(previous['id'])
        targets = [r for r in route['requirements'] if r.startswith(('worker:', 'ssh:'))]
        gap = self.capability_gap(targets) if targets else None
        if gap:  # an explicit target (pin, `ssh:` access) no registered worker offers must not run elsewhere: park, one comment
            return self.config_error(task, stories, event, f'{gap["stop"]}.', fix=gap['action'].rsplit(', then', 1)[0])
        self.actions.append({'action': 'authorize', 'task': task, 'request_key': key,
                             'previous_assignment_id': body.get('previous_assignment_id'), 'not_before': not_before})
        if self.dry_run:
            return
        try:
            waiting = self.submit(task, stories, event, body, route, not_before, workspace, blocked) == 'wait'
        except AdapterError:
            persist()  # a retried poll must dispatch the same scope
            raise
        if waiting:
            persist()

    def persist_snapshot(self, task, stories, marker, event, info):
        """Write the immutable scope snapshot (split losslessly when large; manifest only after all parts)."""
        payload = json.dumps(info, ensure_ascii=True, separators=(',', ':'))
        if len(marker + ' ' + payload) > COMMENT_LIMIT:
            digest = hashlib.sha256(payload.encode()).hexdigest()
            chunks = [payload[i:i + 5500] for i in range(0, len(payload), 5500)]
            for index, chunk in enumerate(chunks):
                self.comment_once(task, stories, f'[hq-snapshot-part:{event["gid"]}:{digest}:{index}]', chunk)
            payload = json.dumps({'snapshot_parts': len(chunks), 'sha256': digest})
        self.comment_once(task, stories, marker, payload)

    OWNER_CONTEXT_HOURS = 72
    NOT_OWNER_TEXT = ('[', 'HQ-', 'Result notification not sent')

    def owner_context(self, stories, event, previous, budget):
        """owner comments before this Ready move and the previous assignment's outcome, as brief context.

        Only comments by the configured owner, written in the 72 h before the Ready move, that are not Hub
        markers or commands; newest first, within `budget` bytes. Stable across polls (bounded by the move time).
        The description stays the authorized scope; these lines are context only.
        """
        if budget < 500:
            return ''
        try:
            moved = parse_time(event['created_at'])
        except (KeyError, TypeError, ValueError):
            moved = self.now()
        owner = str(self.config.get('owner_gid') or '')
        notes = []
        for story in stories:
            text = (story.get('text') or '').strip()
            if (not owner or story.get('resource_subtype') != 'comment_added' or not text
                    or str((story.get('created_by') or {}).get('gid')) != owner or text.startswith(self.NOT_OWNER_TEXT)):
                continue
            try:
                at = parse_time(story['created_at'])
            except (KeyError, TypeError, ValueError):
                continue
            if moved - dt.timedelta(hours=self.OWNER_CONTEXT_HOURS) <= at <= moved:
                notes.append((at, text))
        parts = []
        if previous and previous.get('state') in TERMINAL:
            try:
                _, contents = self.attempt_artifacts(previous['id'])
                report = contents.get('report.md', (None, b''))[1].decode(errors='replace').strip()
            except (AdapterError, KeyError, TypeError):
                report = ''
            if report:
                parts.append(f'Previous assignment {previous["id"]} ({previous["state"]}), end of its report:\n'
                             + report[-2000:])
        for at, text in sorted(notes, reverse=True):
            parts.append(f'Owner comment {at.strftime("%Y-%m-%d %H:%M")} UTC:\n{text[:3000]}')
        out, used = [], 0
        head = ('Context before this Ready move (owner comments newest first, previous outcome). The description '
                'above is the authorized scope; use this to avoid repeating diagnosed or completed work.')
        for part in parts:
            size = len(part.encode()) + 2
            if used + size + len(head) > budget:
                break
            out.append(part)
            used += size
        return '\n\n'.join([head, *out]) if out else ''

    def submit(self, task, stories, event, body, route, not_before, workspace, blocked):
        if self.revoked(task):
            return 'stopped'  # stopped since this cycle began: nothing is queued; a new Ready move authorises again
        status, created = self.hub_call('POST', '/v1/tasks', {'capture_key': f'asana:{workspace}:{task}',
                                                               'title': f'Asana task {task}'})
        if status not in (200, 201):
            return blocked(f'Coordinator refused the Hub task ({created.get("error", status)}).')
        body['task_id'] = int(created['task_id'])
        status, reply = self.hub_call('POST', '/v1/assignments', body)
        if status in (200, 201):
            assignment = reply['assignment_id']
            self.comment_once(task, stories, f'[hq-a{assignment}:authorized]',
                              f'HQ assignment {assignment} authorized by Ready move {event["gid"]} '
                              f'(providers {", ".join(route["providers"])}, {route["access"]}'
                              + (f', not before {not_before}' if not_before else '') + '). Waiting for a worker with requirements: ' + ', '.join(route['requirements'])
                              + '.')
            return
        reasons = {'reconcile_required': f'previous assignment {body.get("previous_assignment_id")} has an unknown '
                                         'outcome and must be reconciled first.',
                   'open_task_not_found': 'the Hub task is closed.'}
        error = reply.get('error', f'HTTP {status}')
        if error == 'previous_assignment_active':
            # Transient: stays in Ready, one comment, retried on later polls under the same Ready event.
            self.comment_once(task, stories, f'[hq-waiting:{event["gid"]}]',
                              f'Previous assignment {body.get("previous_assignment_id")} is still active; the Ready '
                              'authorization is retained and dispatch is retried when it finishes. No attempt started.')
            return 'wait'
        blocked(reasons.get(error, f'Coordinator refused the assignment ({error}).'))
