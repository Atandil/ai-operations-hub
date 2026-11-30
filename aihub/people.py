"""Task author and result recipient (known people from config/people.json).

The author is whoever commissioned the task, not the technical account that created the Asana entry. The result
recipient defaults to the author and is replaced by an explicit "notify X". Names are resolved only against the
known people; an unknown name is never guessed. `chat_id` is an optional recipient
address for a notification integration (none is shipped). Both are stored as plain lines in the immutable assignment brief, so handoffs, retries and
successors keep them; briefs without them fall back to the default author.
"""
import json
import re
from pathlib import Path

from .directives import directive_lines

_CONFIG = Path(__file__).resolve().parent.parent / 'config'
# config/people.json is the operator's own (git-ignored) file; the shipped example is the fallback.
PEOPLE_FILE = _CONFIG / 'people.json' if (_CONFIG / 'people.json').exists() else _CONFIG / 'people.example.json'
NAME = r'([^\W\d_][\w-]*)'
AUTHOR_LINE = re.compile(rf'^\s*(?:HQ-Author\s*:|(?:autor(?:\s+zlecenia)?|zleca|zlecający|author|requested by)\b\s*:?)\s*{NAME}', re.I)
# The word boundary belongs to the prose forms only: after "HQ-Notify:" it rejected the canonical "HQ-Notify: X".
NOTIFY_LINE = re.compile(rf'^\s*(?:HQ-Notify\s*:|(?:powiadom|notify)(?:\s+o\s+wyniku|\s+of\s+the\s+result)?\b)\s*{NAME}', re.I)
PREFIX_LINE = re.compile(rf'^\s*{NAME}\s*:\s*\S')
BRIEF_AUTHOR = re.compile(r'^Requested by: (.+)$', re.M)
BRIEF_NOTIFY = re.compile(r'^Result notification: (.+)$', re.M)


def load(path=PEOPLE_FILE):
    return json.loads(Path(path).read_text())


def find(config, name):
    """Person key for a name or alias (case-insensitive), else None."""
    wanted = str(name or '').strip().lower()
    for key, person in config['people'].items():
        if wanted == key or wanted in [a.lower() for a in person.get('aliases', [])]:
            return key
    return None


def by_chat_id(config, chat_id):
    """Person key for a verified sender chat id, else None."""
    for key, person in config['people'].items():
        if person.get('chat_id') and str(person['chat_id']) == str(chat_id):
            return key
    return None


def parse(config, text, source_author=None):
    """(author_key, recipient_key, unresolved) from task text; `source_author` is a person the source identified.

    Only line-anchored forms count ("HQ-Author: X", "autor X", "zleca X", "X: do ...", "powiadom [o wyniku] X"),
    so prose that merely mentions a name changes nothing. `unresolved` lists explicit recipient names that match nobody
    (unrecognised authors fall back to the source author or the default).
    """
    author = recipient = None
    unresolved = []
    lines = [line for line in directive_lines(text) if line.strip()]
    for number, line in enumerate(lines):
        for pattern, slot in ((AUTHOR_LINE, 'author'), (NOTIFY_LINE, 'recipient')):
            match = pattern.match(line)
            if not match:
                continue
            key = find(config, match.group(1))
            if key is None:
                if slot == 'recipient':  # an unknown author falls back to the default; an unknown recipient is never guessed
                    unresolved.append(match.group(1))
            elif slot == 'author' and author is None:
                author = key
            elif slot == 'recipient' and recipient is None:
                recipient = key
        match = PREFIX_LINE.match(line) if number == 0 else None
        if match and author is None and find(config, match.group(1)):
            author = find(config, match.group(1))
    author = author or source_author or config['default_author']
    return author, recipient or author, unresolved


def brief_lines(config, author, recipient, unresolved=()):
    lines = [f'Requested by: {config["people"][author]["name"]}']
    if unresolved:
        lines.append(f'Result notification: UNRESOLVED ({", ".join(unresolved)[:80]}); no message is sent until a known recipient is named')
    else:
        lines.append(f'Result notification: {config["people"][recipient]["name"]}')
    return lines


def from_brief(config, brief):
    """(author_key, recipient_key or None when unresolved). Briefs without the lines fall back to the default author."""
    default = config['default_author']
    author_m, notify_m = BRIEF_AUTHOR.search(brief or ''), BRIEF_NOTIFY.search(brief or '')
    author = find(config, author_m.group(1)) if author_m else None
    author = author or default
    if not notify_m:
        return author, author
    if notify_m.group(1).startswith('UNRESOLVED'):
        return author, None
    return author, find(config, notify_m.group(1)) or None


def chat_id(config, key):
    """Chat id of a person, or None. Raises KeyError for an unknown person."""
    return config['people'][key].get('chat_id')
