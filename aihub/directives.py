"""One HQ-* directive grammar for the Asana dispatcher and the worker (both read the same task notes / brief).

Standard library only; imported by `aihub.asana` and by the worker modules.
"""
import re

GATE_KEYS = ('HQ-Depends-On', 'HQ-Not-Before', 'HQ-Approval')
ROUTING_KEYS = ('HQ-Agent', 'HQ-Agent-Strict', 'HQ-Access', 'HQ-Live-Change', 'HQ-Requires', 'HQ-Executor', 'HQ-Job',
                'HQ-Worker', 'HQ-Integrate', 'HQ-Deploy', 'HQ-Web', 'HQ-Complexity', 'HQ-Model')
# A gate/routing directive that ends a prose line after a full stop ("... on the branch. HQ-Worker: worker-1"), as Asana
# and generated briefs often write it. Read only at line start it was silently ignored (assignment 192 ran off its pin).
PEOPLE_KEYS = ('HQ-Author', 'HQ-Notify')  # aihub/people.py: requester and result recipient
TRAILING_DIRECTIVE = re.compile(r'(?<=[.!?])\s+((?:' + '|'.join(GATE_KEYS + ROUTING_KEYS + PEOPLE_KEYS) + r'):.*)$')


def directive_lines(text):
    """Text lines, with a trailing gate/routing/people directive split onto its own line (see TRAILING_DIRECTIVE)."""
    for line in (text or '').splitlines():
        match = None if re.match(r'HQ-[A-Za-z-]+:', line) else TRAILING_DIRECTIVE.search(line)
        if match:
            yield line[:match.start()]
            yield match.group(1)
        else:
            yield line


# Values the existing parsers read case-insensitively (`.lower()` in routing()); every other repeated value must match exactly.
CASE_INSENSITIVE_KEYS = ('HQ-Agent', 'HQ-Agent-Strict', 'HQ-Access', 'HQ-Web', 'HQ-Executor', 'HQ-Job', 'HQ-Worker', 'HQ-Complexity', 'HQ-Model')


def note_directive(seen, collapsed, key, value, ident=None):
    """Record one directive value in `seen`; return False on a conflicting repeat (caller raises).

    An identical repeat (same value after strip, and lower() only for CASE_INSENSITIVE_KEYS) is collapsed: the first
    value is kept and `key` is appended to `collapsed` for the audit note. `ident` distinguishes HQ-Approval ids.
    """
    value = value.strip()
    slot = (key, ident)
    if slot not in seen:
        seen[slot] = value
        return True
    fold = (lambda v: v.lower()) if key in CASE_INSENSITIVE_KEYS else (lambda v: v)
    if fold(seen[slot]) != fold(value):
        return False
    collapsed.append(key if ident is None else f'{key} {ident}')
    return True
