"""Running-version visibility (HQ-VERSION-01). Standard library only and importable as a single file,
so it can be copied next to a single-file deployment: `python3 version.py report ...`.

  report  Read-only manifest of the code actually present under --root: component, UTC timestamp,
          git commit when a checkout exists (null for file copies) and SHA-256 of every relevant file.
  verify  Compare git main with Coordinator and Worker reports. Per component: match, mismatch or unknown.

A checkout is never assumed: file hashes decide, the commit is informational. No secrets are read;
only the files listed in COMPONENTS are hashed.
"""
import argparse
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import sys

SCHEMA = 'hq-version-v1'
# Relevant running files per component: exact paths or one-level `dir/*.ext` patterns, relative to --root.
COMPONENTS = {
    'hub-api': ('api/public/index.php', 'api/src/*.php'),
    'hub-dispatcher': ('aihub/__init__.py', 'aihub/asana_adapter.py', 'aihub/asana/*.py', 'aihub/directives.py', 'aihub/scheduler*.py'),
    'hub-worker': ('aihub/*.py',),
}
HOSTS = {'coordinator': ('hub-api', 'hub-dispatcher'), 'worker': ('hub-worker',)}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def _git(root, *args):
    done = subprocess.run(['git', '-c', 'safe.directory=*', '-C', str(root), *args],
                          capture_output=True, timeout=60)
    if done.returncode:
        raise OSError(done.stderr.decode(errors='replace').strip()[:200] or 'git failed')
    return done.stdout


def local_report(component, root, now=None):
    """Hash the relevant files under root. Never raises for missing files; they are simply absent."""
    if component not in COMPONENTS:
        raise ValueError(f'unknown component {component!r}')
    root = Path(root)
    files = {}
    for pattern in COMPONENTS[component]:
        for path in sorted(root.glob(pattern)):
            if path.is_file() and _matches(path.relative_to(root).as_posix(), component):
                files[path.relative_to(root).as_posix()] = sha256(path.read_bytes())
    commit = None
    if (root / '.git').exists():
        try:
            commit = _git(root, 'rev-parse', 'HEAD').decode().strip()
        except (OSError, subprocess.SubprocessError):
            commit = None
    return {'schema': SCHEMA, 'component': component, 'generated_at': (now or datetime.now(timezone.utc))
            .strftime('%Y-%m-%dT%H:%M:%SZ'), 'commit': commit, 'root_is_checkout': commit is not None,
            'files': files}


def _matches(path, component):
    return any(fnmatch.fnmatchcase(path, p) and (p.count('/') == path.count('/'))
               for p in COMPONENTS[component])


def main_manifest(component, repo, ref):
    """Expected hashes of the same files at a git ref of the local clone."""
    names = _git(repo, 'ls-tree', '-r', '--name-only', ref).decode().splitlines()
    return {n: sha256(_git(repo, 'cat-file', 'blob', f'{ref}:{n}')) for n in names if _matches(n, component)}


def compare(component, expected, report, main_sha):
    """One component verdict. `report` may be None or malformed: that is unknown, never a match."""
    result = {'component': component, 'status': 'unknown', 'running_commit': None, 'main_commit': main_sha,
              'generated_at': None, 'differing': [], 'missing': [], 'extra': [], 'note': '',
              'files': [{'path': n, 'status': 'unknown', 'expected_sha256': h, 'actual_sha256': None}
                        for n, h in sorted(expected.items())]}
    files = report.get('files') if isinstance(report, dict) else None
    if (not isinstance(files, dict) or report.get('schema') != SCHEMA or report.get('component') != component
            or not all(isinstance(v, str) for v in files.values())):
        result['note'] = 'no usable version report'
        return result
    result['running_commit'] = report.get('commit')
    result['generated_at'] = report.get('generated_at')
    result['files'] = [
        {'path': n, 'status': ('unknown' if n not in files else
                              'match' if n in expected and files[n] == expected[n] else 'mismatch'),
         'expected_sha256': expected.get(n), 'actual_sha256': files.get(n)}
        for n in sorted(set(expected) | set(files))]
    result['differing'] = sorted(n for n in expected if n in files and files[n] != expected[n])
    result['missing'] = sorted(n for n in expected if n not in files)
    result['extra'] = sorted(n for n in files if n not in expected)
    if result['differing'] or result['missing'] or result['extra']:
        result['status'] = 'mismatch'
        result['note'] = 'running files differ from main'
        return result
    result['status'] = 'match'
    commit = report.get('commit')
    if commit is None:
        result['note'] = 'file-level copy (no checkout); judged by file hashes only'
    elif commit != main_sha:
        result['note'] = 'pinned checkout is at another commit; relevant files are identical to main'
    return result


def verify(repo, ref, reports):
    """reports: {component: report-or-None}. Overall status: mismatch > unknown > match."""
    main_sha = _git(repo, 'rev-parse', ref).decode().strip()
    components = [compare(c, main_manifest(c, repo, ref), reports.get(c), main_sha) for c in COMPONENTS]
    statuses = {c['status'] for c in components}
    overall = 'mismatch' if 'mismatch' in statuses else 'unknown' if 'unknown' in statuses else 'match'
    return {'schema': 'hq-version-verify-v1', 'checked_at': datetime.now(timezone.utc)
            .strftime('%Y-%m-%dT%H:%M:%SZ'), 'main_ref': ref, 'main_commit': main_sha,
            'overall': overall, 'components': components}


def _load(source, command):
    """Report from a JSON file or from a command's stdout (argv list, no shell). None when unavailable."""
    try:
        if command:
            done = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=120)
            if done.returncode:
                return None
            return json.loads(done.stdout)
        return json.loads(Path(source).read_text()) if source else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def render(result):
    rows = [f"main {result['main_commit'][:12]} ({result['main_ref']})  overall: {result['overall'].upper()}"]
    for c in result['components']:
        run = (c['running_commit'] or 'no-commit')[:12]
        rows.append(f"  {c['component']:<18} {c['status'].upper():<9} commit {run}  {c['note']}")
        for key in ('differing', 'missing', 'extra'):
            for name in c[key]:
                rows.append(f'      {key}: {name}')
    return '\n'.join(rows)


def cli(argv=None):
    root = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = root.add_subparsers(dest='command', required=True)
    rep = sub.add_parser('report', help='Print the local version manifest (JSON).')
    rep.add_argument('--component', required=True, choices=sorted(COMPONENTS))
    rep.add_argument('--root', default='.', help='Directory the component runs from.')
    ver = sub.add_parser('verify', help='Compare git main with Coordinator and Worker reports.')
    ver.add_argument('--repo', default='.', help='Local clone used to read main.')
    ver.add_argument('--main-ref', default='origin/main')
    ver.add_argument('--fetch', action='store_true', help='git fetch origin main first (network).')
    for name in HOSTS:
        ver.add_argument(f'--{name}', action='append', default=[], metavar='FILE',
                         help=f'{name} report JSON file (one per component; repeatable).')
        ver.add_argument(f'--{name}-cmd', action='append', default=[], metavar='CMD',
                         help=f'Command printing a {name} report, e.g. "ssh coordinator python3 ... report ...".')
    ver.add_argument('--json', action='store_true')
    args = root.parse_args(argv)
    if args.command == 'report':
        print(json.dumps(local_report(args.component, args.root), indent=2))
        return 0
    if args.fetch:
        _git(args.repo, 'fetch', '--quiet', 'origin', 'main')
    reports = {}
    for name in HOSTS:
        for source in [(f, None) for f in getattr(args, name)] + [(None, c) for c in getattr(args, f'{name}_cmd')]:
            report = _load(*source)
            if isinstance(report, dict) and report.get('component') in HOSTS[name]:
                reports[report['component']] = report
    result = verify(args.repo, args.main_ref, reports)
    print(json.dumps(result, indent=2) if args.json else render(result))
    return {'match': 0, 'mismatch': 1, 'unknown': 2}[result['overall']]


if __name__ == '__main__':
    sys.exit(cli())
