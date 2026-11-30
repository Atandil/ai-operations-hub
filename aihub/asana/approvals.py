"""HQ-Approval state and owner commands."""
import hashlib
import re

from .common import (AdapterError, parse_time, TERMINAL,
                     DECISIONS)


class ApprovalsMixin:
    @staticmethod
    def approval_hash(approval_id, scope):
        return hashlib.sha256(f'{approval_id}\n{scope}'.encode()).hexdigest()[:12]

    def approval_state(self, stories, approval_id, scope):
        """('approved'|'rejected'|'changes requested'|'revoked'|'pending', decision story or None).

        A decision counts only if it is an unedited human comment by `config.owner_gid`, starts with
        `HQ-APPROVAL-DECISION <id> <scope-hash> <decision>:` and names the current scope hash; the latest
        one wins (so revoke/reject override an earlier approve). Without `owner_gid` nothing is approved.
        """
        owner = self.config.get('owner_gid')
        digest = self.approval_hash(approval_id, scope)
        found = []
        for story in stories:
            match = re.match(r'HQ-APPROVAL-DECISION (\S+) (\S+) (approve|reject|changes|revoke): \S',
                             story.get('text') or '')
            if (owner and match and match.group(1) == approval_id and match.group(2) == digest
                    and story.get('resource_subtype') == 'comment_added' and not story.get('is_edited')
                    and (story.get('created_by') or {}).get('gid') == str(owner)):
                found.append((parse_time(story['created_at']), story, match.group(3)))
        if not found:
            return 'pending', None
        _, story, decision = max(found, key=lambda item: item[0])
        return DECISIONS[decision], story

    def gate_status(self, task, stories, gates):
        """Pending time/approval gates as human-readable lines (empty when all pass)."""
        pending = []
        if gates['not_before'] and self.now() < gates['not_before']:
            pending.append(f'time: not before {gates["not_before"].isoformat()}')
        for approval_id, scope in gates['approvals'].items():
            state, story = self.approval_state(stories, approval_id, scope)
            if state != 'approved':
                pending.append(f'approval {approval_id} [{self.approval_hash(approval_id, scope)}]: {state}'
                               + (f' (story {story["gid"]})' if story else '') + f' - {scope}')
        return pending

    def decide(self, task, command, approval_id, reason):
        """Record an owner approval decision as an Asana comment (explicit owner instruction only)."""
        owner = self.config.get('owner_gid')
        if not owner or str(self.asana.me()['gid']) != str(owner):
            raise AdapterError('config.owner_gid must be set and match the Asana user making the decision.')
        if not approval_id or not (reason or '').strip():
            raise AdapterError('--approval and --evidence (decision reason or evidence) are required.')
        gates = self.gates(self.asana.task(task))
        if approval_id not in gates['approvals']:
            raise AdapterError(f'Task has no HQ-Approval {approval_id}.')
        digest = self.approval_hash(approval_id, gates['approvals'][approval_id])
        text = f'HQ-APPROVAL-DECISION {approval_id} {digest} {command}: {reason.strip()}'
        self.act('approval', task, {'approval': approval_id, 'decision': command}, lambda: self.asana.comment(task, text))
        return self.actions

    def command(self, task, command, evidence=None, approval=None):
        """Called only for an explicit owner chat instruction, never by the poll loop."""
        if command in ('approve', 'reject', 'changes', 'revoke'):
            return self.decide(task, command, approval, evidence)
        if command not in ('ready', 'done', 'accept', 'failed', 'reconcile'):
            raise AdapterError('Unsupported owner command.')
        by_name = {s['name']: s['gid'] for s in self.asana.sections(self.project)}
        self.sections = self.sections or {**{k: by_name.get(n) for k, n in self.names.items()},
                                          'planning': by_name.get('Planning')}
        info = self.asana.task(task)
        memberships = info.get('memberships') or []
        member = next((m for m in memberships if (m.get('project') or {}).get('gid') == self.project), None)
        if member is None:
            raise AdapterError('Selected task does not belong to the configured project.')
        current = (member.get('section') or {}).get('gid')
        assignments = self.assignments(task)
        latest = assignments[0] if assignments else None
        if command == 'reconcile':
            # Owner decision on an `unknown` outcome (expired lease): close it as failed on Coordinator, no replay.
            if not latest or latest['state'] != 'unknown' or not evidence:
                raise AdapterError('An unknown latest assignment and an owner reconciliation note are required.')
            aid = latest['id']
            self.act('reconcile', task, {'assignment': aid}, lambda: self._reconcile(task, aid, evidence))
            return self.actions
        if command == 'ready':
            if info.get('completed'):
                raise AdapterError('Completed task must be explicitly reopened before Ready.')
            if latest and latest['state'] not in TERMINAL:
                raise AdapterError('Active or unknown assignment: reconcile before a new Ready authorization.')
            if current == by_name['Ready']:
                if not latest or not evidence:
                    return []  # repeated chat request does not authorize a second attempt
                # An explicit new-attempt command may release a consumed terminal hold;
                # a status return to Ready never does. Unknown was rejected above.
                stories = self.asana.stories(task)
                self.comment_once(task, stories, f'[hq-a{latest["id"]}:retry-authorized]', evidence)
                if 'Planning' not in by_name:
                    raise AdapterError('Planning section required before a new Ready authorization')
                # Asana coalesces this quick Planning -> Ready pair into the old Ready story; the park
                # marker gives the re-entry its own identity (`fresh_event`), as for a config park.
                entries = self.ready_entries(stories)
                if entries:
                    self.park(task, stories, self.fresh_event(stories, max(entries, key=lambda s: parse_time(s['created_at']))))
                else:
                    self.act('move', task, {'to': 'Planning'}, lambda: self.asana.move(task, by_name['Planning']))
            target = 'Ready'
        else:
            if current != by_name['Review'] or not latest or latest['state'] != 'completed' or not evidence:
                raise AdapterError('Review, successful assignment and owner review evidence are required.')
            target = self.accepted_outcome if command == 'accept' else 'Done' if command == 'done' else 'Failed'
            if target not in by_name:
                raise AdapterError(f'Project section missing: {target}')
            marker = f'[hq-a{latest["id"]}:content-failed]' if command == 'failed' else f'[hq-a{latest["id"]}:approved]'
            self.comment_once(task, self.asana.stories(task), marker, evidence)
        self.act('move', task, {'to': target}, lambda: self.asana.move(task, by_name[target]))
        if command in ('done', 'accept') and target == 'Done':
            self.act('complete', task, {}, lambda: self.asana.complete(task))
        return self.actions

    def _reconcile(self, task, aid, note):
        status, reply = self.hub_call('POST', f'/v1/assignments/{aid}/reconcile', {'decision': 'failed', 'note': note[:1000]})
        if status not in (200, 201):
            raise AdapterError(f'Coordinator reconcile {aid}: {reply.get("error", status)}')
        self.comment_once(task, self.asana.stories(task), f'[hq-a{aid}:reconciled]',
                          f'HQ assignment {aid} reconciled by the owner as failed: {note[:500]}')
