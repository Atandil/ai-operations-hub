"""Assignment sync: report a finished attempt and move the task to its outcome section."""
import base64
import json
import re

from .common import AdapterError, TERMINAL
from .completion import SUCCESS


class HandoffMixin:
    def sync(self, task, section, stories, summary):
        state, aid = summary['state'], summary['id']
        if state in ('queued', 'deferred'):
            if self.refresh_unstarted(task, stories, summary):
                return
            if state == 'deferred' and summary.get('state_reason'):
                self.comment_once(task, stories, f'[hq-a{aid}:waiting]',
                                  f'HQ assignment {aid} is waiting: {summary["state_reason"]}'
                                  + (f' Recheck after {summary["recheck_after"]}.' if summary.get('recheck_after') else ''))
            return
        if state == 'leased':
            # The move into Running is the start signal; no separate "started" comment.
            if section == 'ready':
                self.act('move', task, {'to': 'Running', 'assignment': aid},
                         lambda: self.asana.move(task, self.sections['running']))
            return
        if state == 'cancelled' and self.has_marker(stories, f'[hq-a{aid}:amended]') \
                and self.retry_replacement(task, stories, summary):
            return
        if state in TERMINAL or state == 'unknown':
            if state != 'cancelled' and self.revoked(task):
                return  # owner stop since this cycle began: no continuation, recovery or outcome move (cancel_moved reports)
            superseded = state == 'failed' and self.superseded_deploy_failure(task, aid, summary)
            outcome = self.completion_target(aid) if state == 'completed' or superseded else None
            gap = self.delivery_gap(task, aid) if outcome else []
            if gap:
                outcome = None  # the latest owner scope requires a deployment the trusted receipts do not show
            claim, held = self.claimed_outcome(aid) if state != 'cancelled' else ({}, False)
            residual = claim.get('status') == 'incomplete' and claim.get('effects') in ('known', 'none')
            if not held and (outcome or residual) and self.convergence_pending(aid):
                if self.convergence_expired(aid):  # bounded: an actionable failure, not an endless hold
                    self.review(task, stories, aid, 'delivery failed', ['Required target did not converge before timeout.'])
                    self.move_terminal(task, aid, 'failed')
                return  # trusted receipts so far are complete; wait for Coordinator to converge (no AI, no new assignment)
            # Process exit 0 without a verified success claim is `incomplete`, not completed.
            shown = 'incomplete' if (state == 'completed' and not held and claim.get('status') not in SUCCESS) or claim.get('synthetic') else state
            if superseded and outcome:
                shown = 'completed'
            reason = (summary.get('state_reason') or '').lower()
            quota = any(term in reason for term in ('quota', 'rate limit', 'rate_limit', 'rate-limit', '429'))
            # Review is only for a genuine owner decision (the agent's HQ-Review or an advisor-confirmed decision);
            # every technical stop after feasible recovery is Failed. Settled again after the advisor below.
            target = 'failed'
            final = 'Done' if outcome else 'Failed'
            if shown == 'incomplete':
                # One comment per assignment: the continuation decision is a line of its review comment.
                delta = None
                if claim.get('owner_action'):
                    old = self.assignment_view(aid)['assignment']
                    delta = self.amendments(task, stories, old['brief'])  # fresh read; errors fail closed
                stop = self.continuation_stop(aid, reconcile_owner=True) if delta else self.continuation_stop(aid)
                if stop is None:
                    self.review(task, stories, aid, shown,
                                ['Continuing automatically for this distinct error.'])
                    stop = self.continue_assignment(aid, task, stories, delta)  # Coordinator errors retry on the next poll
                    if stop is None or stop == 'waiting for amended task gates or valid routing':
                        return
                    self.comment_once(task, stories, f'[hq-a{aid}:no-continue]',
                                      f'Not continued: {stop}. Move the task to Ready to re-arm it.')
                else:
                    advice, recovering = self.advise(task, aid, state, claim, stop, held, stories)
                    target = self.escalation_target(aid, held)
                    advice += [] if recovering else self.advisor_digest(aid, target.capitalize())
                    self.review(task, stories, aid, shown,
                                [f'Deterministic continuation withheld: {stop}.'] + advice)
                    if recovering:
                        return  # stays Running for the one recovery attempt
            else:
                if (state == 'unknown' or quota) and not outcome and not held:
                    stop = self.reconcile_unknown(task, stories, aid, claim, quota)
                    if stop is None:
                        self.review(task, stories, aid, shown, ['Effects are unknown: a non-mutating reconciliation attempt was '
                                                                'queued under the same authorisation; nothing is replayed.'])
                        return
                    unreconciled = [f'Unknown effects not auto-reconciled: {stop}.']
                else:
                    unreconciled = []
                advice, recovering = ([], False) if outcome or state == 'cancelled' else self.advise(task, aid, 'unknown' if quota else state, claim, None, held, stories)
                advice = unreconciled + advice
                if gap:
                    advice.insert(0, f'Current owner scope requires deployment without trusted evidence: {", ".join(gap)}.')
                if superseded and outcome:
                    advice.insert(0, 'The latest owner scope no longer requires the deployment the brief named; '
                                     'the verified no-change run is accepted.')
                target = self.escalation_target(aid, held)
                final = 'Done' if outcome else target.capitalize()
                advice += [] if recovering else self.advisor_digest(aid, final)
                self.review(task, stories, aid, shown, advice)
                if recovering:
                    return
            # Backend read-only quota interruptions historically use state=failed.
            if state == 'unknown' or quota:
                self.comment_once(task, stories, f'[hq-a{aid}:retained]',
                    'Effects are unknown or a launched quota interruption consumed the attempt, and the non-mutating '
                    'reconciliation is exhausted or unavailable. Nothing was replayed. Move the task to Ready to '
                    're-arm it once the cause is resolved.')
                self.advisor_outcome(aid, 'unknown', state)
                if section != target:
                    self.move_terminal(task, aid, target)
                return
            if outcome:
                if self.delta_continuation(task, stories, aid):
                    return  # newer owner scope: stays Running for the delta assignment
                self.advisor_outcome(aid, 'done', state)
                self.finish(task, aid, outcome)
                return
            self.advisor_outcome(aid, target, state)
            self.move_terminal(task, aid, target)

    def move_terminal(self, task, aid, target):
        label = 'Failed' if target == 'failed' and self.sections[target] != self.sections['review'] else 'Review'
        self.act('move', task, {'to': label, 'assignment': aid},
                 lambda: self.asana.move(task, self.sections[target]))

    def escalation_target(self, aid, held):
        """`review` only for a genuine owner decision, else `failed`.

        A decision is the agent's explicit HQ-Review, an owner review of a pushed branch when no integration was
        requested, or a Recovery Advisor verdict of `owner_decision` that names
        the prerequisite. A model or worker `owner_action` alone is a claim about a technical step (access, session,
        quota, a manual run), not a decision: after recovery it is Failed with the precise blocker.
        """
        return 'review' if held or self.advisor_decision(aid) or self.branch_only_success(aid) else 'failed'

    def reconcile_unknown(self, task, stories, aid, claim, quota=False):
        """None when the one non-mutating reconciliation continuation is queued, else the reason it is not.

        Deterministic receipts were already tried (claimed_outcome / trusted_delivery); this is the scoped verification
        attempt for what they cannot establish. A run that is itself a continuation or recovery is not reconciled again.
        """
        try:
            old = self.assignment_view(aid)['assignment']
            # Only a run that was itself the non-mutating reconciliation (its newest note says the effects were
            # UNKNOWN) is not reconciled again; an unrelated earlier recovery or continuation does not count.
            tail = re.split(r'--- HQ recovery attempt ---|--- HQ automatic continuation ---', old.get('brief') or '')[-1]
            if re.search(r'-[ca]\d+$', old['request_key']) and re.search(r'effects of (?:that run|the earlier attempt) are UNKNOWN', tail, re.I):
                # A reconciliation attempt that a provider limit cut short (readbacks only by instruction) is retried
                # after the cooldown, at most three times per lineage; any other end is not reconciled again.
                if not (quota and len(re.findall(r'-c\d+', old['request_key'])) < 3):
                    return 'the non-mutating reconciliation already ran for these unknown effects'
            return self.continue_assignment(aid, task, stories)
        except (AdapterError, KeyError, TypeError, ValueError) as error:
            return f'reconciliation could not be queued ({error.__class__.__name__})'

    def follow_ups(self, task, aid, report):
        """Create each `HQ-Follow-Up: {"name": ..., "notes": ...}` line of a completed report once (max 3).

        The Coordinator adapter holds the Asana token, so the sandboxed agent never needs asana:write.
        Idempotent by a key on the child's first note line; the child grants no execution authority.
        """
        wanted = []
        for line in report.splitlines():
            if line.startswith('HQ-Follow-Up:'):
                try:
                    item = json.loads(line.partition(':')[2])
                except ValueError:
                    continue
                if isinstance(item, dict) and isinstance(item.get('name'), str) and item['name'].strip():
                    wanted.append(item)
        if not wanted:
            return []
        existing = {(s.get('notes') or '').split('\n', 1)[0]: s['gid'] for s in self.asana.subtasks(task)}
        links = []
        for n, item in enumerate(wanted[:3], 1):
            key = f'hq-follow-up:a{aid}:{n}'
            gid = existing.get(key)
            if not gid:
                notes = (f'Follow-up requested by HQ assignment {aid} of Asana task {task}. Planning only: an owner '
                         f'Ready move authorises execution.\n\n' + str(item.get('notes') or '')[:20000])
                self.actions.append({'action': 'follow_up', 'task': task, 'key': key})
                if self.dry_run:
                    continue
                gid = self.asana.create_follow_up(task, self.project, self.sections['planning'], key,
                                                  item['name'].strip(), notes)
            links.append(f'Follow-up task in Planning: {gid} https://app.asana.com/0/0/{gid}')
        return links

    def planning_updates(self, task, aid, report):
        """Apply each `HQ-Planning-Update: {"task": "<gid>", "notes": "..."}` line of a completed report (max 3).

        Replaces the description of a task in this project's Planning section only. Planning grants no
        execution authority and Ready/Running scope stays immutable, so the sandboxed agent needs no asana:write.
        Idempotent per assignment and target; the previous description is kept in a comment.
        """
        done = []
        for line in report.splitlines():
            if not line.startswith('HQ-Planning-Update:'):
                continue
            try:
                item = json.loads(line.partition(':')[2])
            except ValueError:
                continue
            gid, notes = str(item.get('task', '')) if isinstance(item, dict) else '', item.get('notes') if isinstance(item, dict) else None
            if not gid.isdigit() or not isinstance(notes, str) or not notes.strip() or len(done) >= 3:
                continue
            target = self.asana.task(gid)
            in_planning = any((m.get('project') or {}).get('gid') == self.project
                              and (m.get('section') or {}).get('gid') == self.sections['planning']
                              for m in target.get('memberships') or [])
            if not in_planning or gid == str(task):
                done.append(f'Planning update skipped: task {gid} is not in this project\'s Planning section.')
                continue
            marker = f'[hq-a{aid}:planning-update:{gid}]'
            stories = self.asana.stories(gid)
            if not self.has_marker(stories, marker):
                self.actions.append({'action': 'planning_update', 'task': gid, 'key': marker})
                if not self.dry_run:
                    self.comment_once(gid, stories, marker,
                                      'Description replaced by HQ assignment %s of task %s. Previous text:\n\n%s'
                                      % (aid, task, (target.get('notes') or '')[:15000]))
                    self.asana.set_notes(gid, notes[:60000])
            done.append(f'Planning task {gid} description updated: https://app.asana.com/0/0/{gid}')
        return done

    def attempt_artifacts(self, aid):
        """Latest attempt of an assignment and its artifacts as {name: (meta, bytes)}; read once per cycle."""
        cache = self.__dict__.setdefault('_artifact_cache', {})
        if aid not in cache:
            cache[aid] = self._read_attempt_artifacts(aid)
        return cache[aid]

    def _read_attempt_artifacts(self, aid):
        status, view = self.hub_call('GET', f'/v1/assignments/{aid}')
        if status != 200:
            raise AdapterError(f'Coordinator assignment {aid}: HTTP {status}')
        attempt = (view.get('attempts') or [{}])[-1]
        contents = {}
        for meta in view.get('artifacts', []):
            if str(meta.get('attempt_id')) != str(attempt.get('attempt_id')):
                continue
            status, art = self.hub_call('GET', f'/v1/artifacts/{meta["id"]}')
            if status == 200:
                contents[meta['name']] = (meta, base64.b64decode(art['content_base64']))
        return attempt, contents

    def outcome_key(self):
        """Section key of the project's configured successful outcome: `done`, or `to_settle`."""
        key = 'done' if self.accepted_outcome == 'Done' else 'to_settle'
        return key if self.sections.get(key) else None
