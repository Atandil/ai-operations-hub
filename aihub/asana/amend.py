"""Owner amendments: Ready authorises the task, not a frozen version of its description.

The assignment brief stays an immutable record of what an attempt received. Before unstarted work is leased and before
an active task is closed, the latest description and new owner comments are compared with that brief (one task read;
the stories were already read). A change creates one linked assignment `<key>-w<id>`: a replacement of provably
unstarted queued work, or a delta continuation carrying the verified prior progress. Nothing started is replayed.
"""
import datetime as dt
import hashlib
import json
import re

from .common import AdapterError, ConfigError, GATE_KEYS, ROUTING_KEYS, directive_lines, parse_time
from .completion import CONTINUATION_NOTE

AMEND_NOTE = '\n\n--- HQ owner amendment ---\n'
BASELINE = re.compile(r'(?:scope snapshot taken|Amendments considered up to) (\d{4}-\d\d-\d\dT[\d:.]+Z)')
DESCRIPTION_SHA = re.compile(r'Description-SHA: ([0-9a-f]{16})')
# Hub markers, commands, Hub-written texts and quotes; worker reports are never scope even under the owner's GID.
MACHINE_TEXT = ('[', 'HQ-', 'Result notification not sent', '>')


def _sha(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()[:16]


class AmendMixin:
    def amendments(self, task, stories, brief):
        """Owner changes since `brief`, or None: {'description', 'comments', 'boundary', 'held'}.

        Only the current description and comments by the configured owner count. Hub markers, commands, quoted text
        and anything carrying a worker `HQ-Outcome` are excluded, so a report written under the owner's identity
        (the adapter's own comments are marked) never becomes scope. Workers hold no Asana token.
        """
        info = self.asana.task(task, fresh=True)
        if not isinstance(info, dict) or not isinstance(info.get('notes'), str):
            raise AdapterError('Current task scope unavailable')
        notes = info.get('notes') if isinstance(info, dict) else None
        notes = notes.strip() if isinstance(notes, str) else ''
        if '[hub-scheduler-action:' in notes:
            notes = ''  # scheduler children keep their owner-authored snapshot
        marks = DESCRIPTION_SHA.findall(brief)
        changed = bool(notes) and (_sha(notes) != marks[-1] if marks else notes not in brief)
        baseline_text = (BASELINE.findall(brief) or [None])[-1]
        owner = str(self.config.get('owner_gid') or '')
        comments = []
        if baseline_text and owner:
            baseline = parse_time(baseline_text)
            for story in stories:
                text = (story.get('text') or '').strip()
                try:
                    at = parse_time(story['created_at'])
                except (KeyError, TypeError, ValueError):
                    continue
                if (story.get('resource_subtype') == 'comment_added' and text and at > baseline
                        and str((story.get('created_by') or {}).get('gid')) == owner
                        and not text.startswith(MACHINE_TEXT) and '[hq-' not in text and 'HQ-Outcome' not in text):
                    comments.append((at, text))
        if not changed and not comments:
            return None
        comments.sort()
        boundary = max([at for at, _ in comments], default=parse_time(baseline_text) if baseline_text else None)
        prior = brief.split(CONTINUATION_NOTE, 1)[0].split(AMEND_NOTE)[-1]
        relevant = lambda text: {line.strip() for line in directive_lines(text) if line.partition(':')[0] in GATE_KEYS + ROUTING_KEYS}
        directives_changed = changed and relevant(notes) != relevant(prior)
        return {'description': notes if changed else None, 'current_description': notes,
                'comments': comments, 'boundary': boundary, 'directives_changed': directives_changed}

    @staticmethod
    def amendment_block(delta):
        lines = []
        if delta['description']:
            lines += [f'Description-SHA: {_sha(delta["description"])}',
                      'The owner changed the task description; this is now the current scope and supersedes the '
                      'description above (narrowed or removed requirements and stops apply):',
                      delta['description']]
        for at, text in delta['comments']:
            lines.append(f'Owner comment {at.strftime("%Y-%m-%d %H:%M:%S")} UTC (actionable, newer than the brief):\n{text}')
        if delta['boundary']:
            stamp = delta['boundary'].astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f') + 'Z'
            lines.append(f'Amendments considered up to {stamp}')
        return AMEND_NOTE + '\n'.join(lines)

    def amended_brief(self, brief, delta, tail=''):
        """Original brief (historical record kept) + amendment block + optional continuation note, within 32,000 bytes."""
        base = brief.split(CONTINUATION_NOTE, 1)[0]  # earlier amendment blocks stay; the latest wins
        block = self.amendment_block(delta) + tail
        if len(base.encode()) + len(block.encode()) > 32000:
            base = base.split('\n\nContext before this Ready move', 1)[0]
        if len(block.encode()) > 32000:
            raise AdapterError('Current owner amendment exceeds the assignment brief limit')
        base = base.encode()[:32000 - len(block.encode())].decode(errors='ignore')
        return base + block

    def amendment_needed(self, task, stories, brief):
        """Return current owner scope changes, including routing and gate changes."""
        return self.amendments(task, stories, brief)

    def amendment_route(self, task, stories, delta):
        """Re-evaluate current directives before replacing or continuing work; wait without closing on a gate."""
        info = self.asana.task(task, fresh=True)
        try:
            gates = self.gates(info)
            route = self.routing(info, gates)
            pending = self.gate_status(task, stories, gates)
            if self.dependency_sources(info) is None:
                pending.append('prerequisite results')
            not_before, _ = self.not_before(info)
            if not_before and parse_time(not_before) > self.now():
                pending.append(f'time: not before {not_before}')
        except ConfigError as error:
            pending = [f'invalid task metadata: {error}']
            route = None
        if pending:
            self.actions.append({'action': 'amendment-wait', 'task': task, 'pending': pending})
            digest = hashlib.sha256('\n'.join(pending).encode()).hexdigest()[:12]
            self.comment_once(task, stories, f'[hq-amendment-wait:{digest}]',
                              'Owner amendment retained; waiting before further work or closure: ' + '; '.join(pending))
            return None
        return route

    def linked_assignment(self, old, body_extra, brief, aid):
        """Create `<key>-w<aid>` from `old`'s route; idempotent through Coordinator. Returns None or the refusal reason."""
        body = {'request_key': f'{old["request_key"]}-w{aid}', 'task_id': int(old['task_id']), 'brief': brief,
                'providers': old['providers'], 'requirements': old['requirements'], 'access': old['access'],
                'timeout_seconds': int(old['timeout_seconds']), 'previous_assignment_id': int(aid), **body_extra}
        self.actions.append({'action': 'amend', 'request_key': body['request_key']})
        if self.dry_run:
            return None
        status, reply = self.hub_call('POST', '/v1/assignments', body)
        # A replayed key with a later-grown amendment is the same, already created assignment.
        if status in (200, 201) or reply.get('error') == 'request_key_conflict':
            return None
        return f'Coordinator refused the amendment ({reply.get("error", status)})'

    def delta_continuation(self, task, stories, aid):
        """A verified-complete active task with newer owner scope: one linked delta assignment, or None."""
        old = self.assignment_view(aid)['assignment']
        delta = self.amendment_needed(task, stories, old['brief'])
        if not delta:
            return None
        claim, _ = self.claimed_outcome(aid)
        verified, _ = self.trusted_delivery(aid, [])
        tail = (f'{CONTINUATION_NOTE}Owner amendment after assignment {aid} finished (verified): the owner changed the '
                'requirements while the task was active. Completed work below is verified: do not repeat it or any '
                'commit, deployment or external write. Do only what the amendment adds or changes; if scope was '
                'narrowed or a requirement removed, do not execute the removed part, and stop at once on an '
                'explicit stop.\n'
                f'Completed: {json.dumps(claim.get("completed") or [])[:4000]}\n'
                + (f'Trusted delivery (wrapper evidence, not the agent claim): {verified}\n' if verified else ''))
        route = self.amendment_route(task, stories, delta)
        if route is None:
            return True
        extra = ({k: route[k] for k in ('providers', 'requirements', 'access')} if delta['directives_changed'] else {})
        reason = self.linked_assignment(old, extra, self.amended_brief(old['brief'], delta, tail), aid)
        if reason:
            raise AdapterError(reason)
        return True

    def refresh_unstarted(self, task, stories, summary):
        """Queued/deferred (never leased) assignment whose scope changed: replace it, nothing started is touched."""
        aid = summary['id']
        try:
            old = self.assignment_view(aid)['assignment']
        except AdapterError:
            return False  # the refresh is optional; the normal sync continues
        if old['state'] not in ('queued', 'deferred'):
            return False
        delta = self.amendment_needed(task, stories, old['brief'])
        if not delta:
            return False
        extra = {}
        if old.get('not_before'):
            try:  # keep the time gate; if it cannot be carried over exactly, leave the assignment unchanged
                extra['not_before'] = parse_time(str(old['not_before']).replace(' ', 'T')).isoformat()
            except ValueError:
                return False
        replacement = self.amended_brief(old['brief'], delta)
        self.comment_once(task, stories, f'[hq-a{aid}:amended]',
                          f'Owner amendment before start: assignment {aid} is replaced by one with the current scope '
                          '(routing is re-evaluated) unless it has started meanwhile.')
        if self.dry_run:
            return True
        status, reply = self.hub_call('POST', f'/v1/assignments/{aid}/cancel', {})
        if status != 200 or reply.get('state') != 'cancelled':
            return False  # leased meanwhile: it runs as started; the amendment is handled at its boundary
        self.finish_replacement(old, extra, replacement, aid, task, stories, delta)
        return True

    def finish_replacement(self, old, extra, brief, aid, task, stories, delta):
        route = self.amendment_route(task, stories, delta)
        if route is None:
            return
        if delta and delta['directives_changed']:
            extra.update(providers=route['providers'], requirements=route['requirements'], access=route['access'])
            extra.pop('not_before', None)
        reason = self.linked_assignment(old, extra, brief, aid)
        if reason:
            raise AdapterError(reason)

    def retry_replacement(self, task, stories, summary):
        """A cancelled assignment with its `[hq-a<id>:amended]` marker but no successor: finish the replacement."""
        aid = summary['id']
        old = self.assignment_view(aid)['assignment']
        if old.get('state_reason') != 'Cancelled before execution.':
            return False
        delta = self.amendments(task, stories, old['brief'])
        extra = {}
        if old.get('not_before'):
            try:
                extra['not_before'] = parse_time(str(old['not_before']).replace(' ', 'T')).isoformat()
            except ValueError:
                return False
        self.finish_replacement(old, extra, self.amended_brief(old['brief'], delta) if delta else old['brief'], aid, task, stories, delta)
        return True

