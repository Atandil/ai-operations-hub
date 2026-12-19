"""Small, bounded worker health labels (`health:v1:*`), registered as the separate `health` object.

Every value is a measurement or absent; paths, logs and secrets never appear. The Coordinator reads `code:` (the revision
the worker runs) and `main:` (the main it last saw) to prove per-target convergence without any AI call.
"""
import json
from pathlib import Path
import re
import subprocess
import time

PREFIX = 'health:v1:'
MAIN_CACHE_SECONDS = 1800


def main_lookup(state_dir, git, ttl=MAIN_CACHE_SECONDS, now=None):
    """First 12 characters of origin/main via one `ls-remote`, cached so registration stays cheap."""
    now = now or time.time()
    cache = Path(state_dir) / 'health_main.json'
    try:
        saved = json.loads(cache.read_text())
        if now - saved['at'] < ttl:
            return saved.get('sha')
    except (OSError, ValueError, KeyError):
        pass
    try:
        sha = git('ls-remote', 'origin', 'refs/heads/main', timeout=20).split()[0][:12]
    except (subprocess.SubprocessError, OSError, IndexError):
        sha = None
    try:
        cache.write_text(json.dumps({'at': now, 'sha': sha}))
    except OSError:
        pass
    return sha


def health_labels(state_dir, code, git=None, running=False, now=None):
    now = now or time.time()
    labels = [f'ts:{int(now)}', f'running:{int(bool(running))}']
    sha = code.get('commit')
    labels.append(f'code:{sha[:12]}' if sha else f'codefiles:{code.get("files_sha256")}')
    if sha and re.fullmatch(r'[0-9a-f]{40}', sha):
        # Busy capability lists may leave room for just one health label: this one alone proves freshness and revision.
        labels.insert(0, f'revision:{int(now)}.{sha}')
    if git:
        main = main_lookup(state_dir, git, now=now)
        if main:
            labels.append(f'main:{main}')
    return [PREFIX + label for label in labels if re.fullmatch(r'[a-z0-9][a-z0-9:._-]{0,79}', PREFIX + label)]


def parse_labels(capabilities):
    values = {}
    for label in capabilities or []:
        if isinstance(label, str) and label.startswith(PREFIX):
            key, _, value = label[len(PREFIX):].partition(':')
            values[key] = value
    stamp, _, sha = values.get('revision', '').partition('.')
    if stamp.isdigit() and re.fullmatch(r'[0-9a-f]{40}', sha):
        values.update(ts=stamp, code=sha[:12])
    return values


def of(worker):
    """Health values of a worker listing (its versioned `health` object)."""
    health = worker.get('health')
    if not isinstance(health, dict):
        return {}
    values = {k: str(v) for k, v in health.items() if k != 'v' and v is not None}
    stamp, _, sha = values.get('revision', '').partition('.')
    if stamp.isdigit() and re.fullmatch(r'[0-9a-f]{40}', sha):
        values.update(ts=stamp, code=sha[:12])
    return values
