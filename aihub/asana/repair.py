"""Pre-dispatch repair of unambiguous metadata-format errors in the task notes (existing Ready authorisation).

Only the VALUE of one HQ-Worker / HQ-Agent / HQ-Access line may change, and only to a registered value. Deterministic
repair comes first (no model); otherwise the Recovery Advisor may propose `{key, value}` which is validated here, never
trusted. Trailing prose is kept on the next line, so scope, access and host requirements keep their original meaning.
"""
import difflib
import re

from .common import ACCESS_LEVELS, AGENTS, AdapterError, ConfigError

REPAIRABLE = ('HQ-Worker', 'HQ-Agent', 'HQ-Access')
LINE = re.compile(r'^(HQ-Worker|HQ-Agent|HQ-Access):[ \t]*(.*)$')
WORD = re.compile(r'[A-Za-z][\w-]*')


def lead_split(value, allowed):
    """(token, prose) when `value` starts with one registered token followed by prose, else None (ambiguous)."""
    match = WORD.match(value.strip())
    if not match or match.group().lower() not in allowed:
        return None
    rest = value.strip()[match.end():]
    if not rest or not (rest[0].isspace() or rest[0] in '.,;:(—–'):
        return None
    prose = rest.lstrip('.,;: \t—–').strip()
    others = {w.lower() for w in WORD.findall(prose)} & set(allowed) - {match.group().lower()}
    if not prose or others:
        return None  # nothing to repair, or a second registered candidate in the text
    return match.group().lower(), prose


def advisor_pick(value, wanted, allowed):
    """True when the advisor's `wanted` is the one registered value the malformed `value` clearly names."""
    words = [w.lower() for w in WORD.findall(value)]
    hits = {w for w in words if w in allowed}
    if hits:
        return hits == {wanted}
    close = {m for w in words for m in difflib.get_close_matches(w, allowed, n=1, cutoff=0.8)}
    return close == {wanted}


def rewrite(notes, allowed, patch=None):
    """Notes with exactly the repaired line(s), or None. `patch` = {'key', 'value'} from the advisor, else deterministic."""
    out, changed = [], []
    lines = (notes or '').split('\n')
    if patch:
        key = patch.get('key')
        if key not in REPAIRABLE or sum(1 for ln in lines if ln.startswith(key + ':')) != 1:
            return None
    for ln in lines:
        match = LINE.match(ln)
        if not match or (patch and match.group(1) != patch['key']):
            out.append(ln)
            continue
        key, value = match.groups()
        options = allowed[key]
        if value.strip().lower().rstrip('.,') in options:
            out.append(ln)
            continue
        if patch:
            wanted = str(patch.get('value', '')).strip().lower()
            if wanted not in options or not advisor_pick(value, wanted, options):
                return None
            out += [f'{key}: {wanted}', f'(original value: {value.strip()})']
        else:
            split = lead_split(value, options)
            if not split:
                out.append(ln)  # unrepairable here; the parser reports it
                continue
            out += [f'{key}: {split[0]}', split[1]]
        changed.append(key)
    return '\n'.join(out) if changed else None


class RepairMixin:
    def repair_values(self):
        known = self.config.get('workers') or self.registry['workers'] or {'worker-1': {}}
        return {'HQ-Worker': tuple(known), 'HQ-Agent': AGENTS, 'HQ-Access': ACCESS_LEVELS}

    def parses(self, info):
        try:
            self.routing(info, self.gates(info))
        except ConfigError:
            return False
        return True

    def repair_notes(self, task, stories, event, info, error):
        """Repaired `info` (notes written back and one comment) or None when a deterministic or validated repair is impossible.

        Re-reads the live notes first: a concurrent owner edit is never overwritten (an already-valid edit just proceeds).
        """
        try:
            live = self.asana.task(task, fresh=True)
            notes = live.get('notes')
            if not isinstance(notes, str):
                return None
            if notes != info.get('notes') and self.parses({**info, 'notes': notes}):
                return {**info, 'notes': notes}
            allowed = self.repair_values()
            fixed, diagnosis = rewrite(notes, allowed), ''
            if fixed is None or not self.parses({**info, 'notes': fixed}):
                advice = self.config_advice(task, event, error, {**info, 'notes': notes}, allowed)
                patch = (advice or {}).get('patch')
                fixed = rewrite(notes, allowed, patch) if patch else None
                if fixed is None or not self.parses({**info, 'notes': fixed}):
                    return None
                diagnosis = f' Advisor diagnosis: {advice["cause"]}'
            changed = [ln for ln in fixed.split('\n') if ln not in notes.split('\n')]
            if self.dry_run:
                return None
            self.act('repair-notes', task, {'event': event['gid']}, lambda: self.asana.set_notes(task, fixed))
            self.comment_once(task, stories, f'[hq-repaired:{event["gid"]}]',
                              'Task notes repaired automatically (metadata format only; scope, access and host requirements '
                              f'unchanged): {"; ".join(changed)[:300]}.{diagnosis} Dispatching under the existing Ready authorisation.')
            return {**info, 'notes': fixed}
        except (AdapterError, OSError, KeyError, TypeError, AttributeError, ValueError):
            return None
