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
            outcome = self.completion_target(aid) if state == 'completed' else None
            if outcome and self.convergence_pending(aid):
                return  # trusted receipts so far are complete; wait for Coordinator to converge (no AI, no new assignment)
            # Process exit 0 without a verified success claim is `incomplete`, not completed.
            claim, held = self.claimed_outcome(aid) if state == 'completed' else ({}, False)
            shown = 'incomplete' if state == 'completed' and not held and claim.get('status') not in SUCCESS else state
            reason = (summary.get('state_reason') or '').lower()
            quota = any(term in reason for term in ('quota', 'rate limit', 'rate_limit', 'rate-limit', '429'))
            # A failed run that ended on a genuine owner-only step after independent work is Review, not a failure.
            target = 'failed' if state == 'failed' and not quota and not self.owner_blocked(aid) else 'review'
            final = 'Done' if outcome else target.capitalize()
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
                    action = str(claim.get('owner_action') or '').strip() \
                        or self.__dict__.get('routes', {}).get(aid, {}).get('action', '')
                    advice, recovering = self.advise(task, aid, state, claim, stop, held, stories)
                    advice += [] if recovering else self.advisor_digest(aid, final)
                    self.review(task, stories, aid, shown,
                                ([f'Your action: {action[:300]}'] if action else [])
                                + [f'Not continued automatically: {stop}. Move the task to Ready to re-arm it.'] + advice)
                    if recovering:
                        return  # stays Running for the one recovery attempt
            else:
                if (state == 'unknown' or quota) and not outcome and not held:
                    stop = self.reconcile_unknown(task, stories, aid, claim)
                    if stop is None:
                        self.review(task, stories, aid, shown, ['Effects are unknown: a non-mutating reconciliation attempt was '
                                                                'queued under the same authorisation; nothing is replayed.'])
                        return
                    unreconciled = [f'Unknown effects not auto-reconciled: {stop}.']
                else:
                    unreconciled = []
                advice, recovering = ([], False) if outcome or state == 'cancelled' else self.advise(task, aid, state, claim, None, held, stories)
                advice = unreconciled + advice
                advice += [] if recovering else self.advisor_digest(aid, final)
                self.review(task, stories, aid, shown, advice)
                if recovering:
                    return
            # Backend read-only quota interruptions historically use state=failed.
            if state == 'unknown' or quota:
                self.comment_once(task, stories, f'[hq-a{aid}:retained]',
                    'Review required. Unknown effects require reconciliation; a launched quota '
                    'interruption consumes the attempt. Nothing was replayed; owner reconciliation is needed.')
                self.advisor_outcome(aid, 'unknown', state)
                if section != 'review':
                    self.act('move', task, {'to': 'Review', 'assignment': aid},
                             lambda: self.asana.move(task, self.sections['review']))
                return
            if outcome:
                if self.delta_continuation(task, stories, aid):
                    return  # newer owner scope: stays Running for the delta assignment
                self.advisor_outcome(aid, 'done', state)
                self.finish(task, aid, outcome)
                return
            self.advisor_outcome(aid, target, state)
            label = 'Failed' if target == 'failed' and self.sections[target] != self.sections['review'] else 'Review'
            self.act('move', task, {'to': label, 'assignment': aid},
                     lambda: self.asana.move(task, self.sections[target]))

    def reconcile_unknown(self, task, stories, aid, claim):
        """None when the one non-mutating reconciliation continuation is queued, else the reason it is not.

        Deterministic receipts were already tried (claimed_outcome / trusted_delivery); this is the scoped verification
        attempt for what they cannot establish. A run that is itself a continuation or recovery is not reconciled again.
        """
        try:
            if re.search(r'-[ca]\d+$', self.assignment_view(aid)['assignment']['request_key']):
                return 'a recovery or reconciliation already ran in this Ready move'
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
