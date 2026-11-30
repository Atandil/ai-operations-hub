"""End-to-end acceptance: one development task executed by a real agent CLI on a worker.

It creates one native task and one write-capable assignment through the coordinator API, waits for a
worker to run it, then independently retrieves and checks the full report, the change set, the delivery
manifest, the stored report envelope and (when a remote is given) the pushed branch. Exit 0 only if every
mandatory check passes. The receipt is the evidence file: see docs/EXAMPLE.md.

    HUB_HQ_TOKEN=... python3 scripts/acceptance.py --url https://hub.example.org \
        --out receipt.json [--git-remote /path/or/url/of/the/example/repo]
"""
import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

TERMINAL = {'completed', 'failed', 'cancelled', 'unknown'}


class Hub:
    def __init__(self, url, token, allow_http=False):
        if not (url.startswith('https://') or allow_http):
            raise SystemExit('Coordinator URL must use HTTPS.')
        self.url, self.token = url.rstrip('/'), token

    def call(self, method, path, body=None):
        headers = {'Authorization': f'Bearer {self.token}'}
        data = None
        if body is not None:
            data, headers['Content-Type'] = json.dumps(body).encode(), 'application/json'
        request = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.status, json.loads(response.read() or b'null')
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b'null')


def brief_for(nonce):
    path = f'acceptance/{nonce}.md'
    return path, (
        'Development acceptance task. Create the file '
        f'`{path}` containing exactly one line: `Hub worker acceptance {nonce}`. '
        'Do not modify, create or delete any other file. Report what you changed.')


def cancel_stale(hub, max_gap=20, limit=10000):
    """Cancel earlier acceptance assignments that were never claimed (e.g. an interrupted run).

    Only queued/deferred assignments created by this script are touched; anything a worker
    has started is left for reconciliation. Assignment ids are scanned until max_gap misses.
    """
    cancelled, gap, aid = [], 0, 0
    while gap < max_gap and aid < limit:
        aid += 1
        status, view = hub.call('GET', f'/v1/assignments/{aid}')
        if status == 404:
            gap += 1
            continue
        gap = 0
        row = (view or {}).get('assignment') or {}
        if status == 200 and str(row.get('request_key', '')).startswith('acceptance:') \
                and row.get('state') in ('queued', 'deferred'):
            status, _ = hub.call('POST', f'/v1/assignments/{aid}/cancel', {})
            if status == 200:
                cancelled.append(aid)
    return cancelled


def run_acceptance(hub, *, nonce=None, provider='claude', wait=1800, poll=15, git_remote=None,
                   ls_remote=None, save_dir=None, assignment=None):
    """Create one acceptance assignment and verify it; with `assignment` (and its nonce), only verify."""
    nonce = nonce or uuid.uuid4().hex[:16]
    path, brief = brief_for(nonce)
    checks, receipt = [], {'schema_version': 1, 'task_reference': 'acceptance', 'nonce': nonce,
                           'expected_file': path, 'provider': provider}

    def check(name, ok, evidence=''):
        checks.append({'name': name, 'result': 'passed' if ok else 'failed', 'evidence': str(evidence)[:300]})
        return ok

    if assignment is None:
        status, task = hub.call('POST', '/v1/tasks', {'capture_key': f'acceptance:{nonce}',
                                                       'title': f'Hub worker acceptance {nonce}'})
        if not check('create native task', status in (200, 201), status):
            return receipt | {'checks': checks, 'passed': False}
        receipt['task_id'] = task['task_id']
        status, created = hub.call('POST', '/v1/assignments', {
            'request_key': f'acceptance:{nonce}:ready', 'task_id': int(task['task_id']), 'brief': brief,
            'providers': [provider], 'access': 'workspace-write', 'timeout_seconds': 900,
            'requirements': [f'cli:{provider}', 'git-worktree']})
        if not check('create write-capable assignment', status in (200, 201), status):
            return receipt | {'checks': checks, 'passed': False}
        assignment = created['assignment_id']
    receipt['assignment_id'] = assignment
    deadline, view = time.time() + wait, None
    while time.time() < deadline:
        status, view = hub.call('GET', f'/v1/assignments/{assignment}')
        if status == 200 and view['assignment']['state'] in TERMINAL:
            break
        time.sleep(poll)
    state = (view or {}).get('assignment', {}).get('state')
    receipt['assignment_state'] = state
    if not check('assignment completed', state == 'completed', state):
        return receipt | {'checks': checks, 'passed': False, 'assignment': view}
    attempts = view['attempts']
    receipt['attempts'] = attempts
    check('exactly one attempt', len(attempts) == 1, len(attempts))
    check('executed by requested provider', attempts[-1]['provider'] == provider, attempts[-1]['provider'])
    receipt['worker'] = attempts[-1]['worker']
    check('executed by a registered worker', attempts[-1]['worker'] is not None, attempts[-1]['worker'])

    artifacts = {}
    for meta in view['artifacts']:
        status, art = hub.call('GET', f"/v1/artifacts/{meta['id']}")
        data = base64.b64decode(art['content_base64'])
        check(f"artifact {meta['name']} digest", hashlib.sha256(data).hexdigest() == meta['sha256'], meta['sha256'])
        artifacts[meta['name']] = data.decode(errors='replace')
        if save_dir:
            os.makedirs(save_dir, exist_ok=True)
            with open(os.path.join(save_dir, f"attempt-{meta['attempt_id']}-{meta['name']}"), 'wb') as handle:
                handle.write(data)
    receipt['artifacts'] = [{k: m[k] for k in ('id', 'name', 'sha256', 'bytes')} for m in view['artifacts']]
    report = artifacts.get('report.md', '')
    check('full report retrieved', bool(report.strip()), f'{len(report)} chars')
    check('report mentions nonce', nonce in report)
    if provider == 'claude':
        try:
            denials = json.loads(artifacts.get('output.log', '')).get('permission_denials')
        except (ValueError, AttributeError):
            denials = None
        check('agent ran its checks without permission denials', denials == [],
              [d.get('tool_input', {}).get('command', d.get('tool_name')) for d in denials or []] or denials)
    patch = artifacts.get('changes.patch', '')
    check('change set contains expected line', f'Hub worker acceptance {nonce}' in patch and path in patch)
    try:
        delivery = json.loads(artifacts.get('delivery.json', '{}'))
    except ValueError:
        delivery = {}
    receipt['delivery'] = delivery
    # REPORT-01 adds two worker-generated evidence files. Allow only their exact
    # current task/attempt paths, never arbitrary extra repository changes.
    allowed = [path]
    prefix = f"reports/hq-attempts/HUB-T{view['assignment']['task_id']}-A{attempts[-1]['attempt_id']}"
    for field, filename in (('report_path', 'report.md'), ('result_path', 'result.json')):
        if delivery.get(field) == f'{prefix}/{filename}':
            allowed.append(delivery[field])
    check('only expected content and canonical evidence changed',
          sorted(delivery.get('changed_files') or []) == sorted(allowed), delivery.get('changed_files'))
    check('task branch committed and pushed', delivery.get('committed') and delivery.get('pushed'),
          delivery.get('push_error'))
    report_id = attempts[-1].get('report_id')
    status, envelope = hub.call('GET', f'/v1/reports/{report_id}')
    refs = [a['sha256'] for a in (envelope or {}).get('report', {}).get('artifacts', [])]
    check('stored report envelope references full artifacts',
          status == 200 and {a['sha256'] for a in view['artifacts']} <= set(refs), report_id)
    if git_remote or ls_remote:
        branch = delivery.get('branch', '')
        try:
            remote_sha = ls_remote(branch) if ls_remote else subprocess.run(
                ['git', 'ls-remote', git_remote, f'refs/heads/{branch}'], capture_output=True, text=True,
                timeout=60, check=True).stdout.split()[0]
        except (OSError, subprocess.SubprocessError, IndexError) as error:
            remote_sha = f'unavailable: {error.__class__.__name__}'
        check('pushed branch readable on remote at reported commit', remote_sha == delivery.get('head_commit'),
              remote_sha)
    else:
        checks.append({'name': 'pushed branch readable on remote', 'result': 'not_run',
                       'evidence': 'no --git-remote given'})
    receipt['checks'] = checks
    receipt['passed'] = all(c['result'] == 'passed' for c in checks if c['result'] != 'not_run')
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--url', required=True)
    parser.add_argument('--out', required=True, help='Receipt JSON path.')
    parser.add_argument('--allow-loopback-http', action='store_true', help='Allow http:// for 127.0.0.1/localhost only.')
    parser.add_argument('--provider', default='claude', choices=('claude', 'codex'))
    parser.add_argument('--wait', type=int, default=1800)
    parser.add_argument('--git-remote')
    parser.add_argument('--assignment', help='Verify this existing acceptance assignment instead of creating one.')
    parser.add_argument('--nonce', help='Nonce of the existing assignment (required with --assignment).')
    parser.add_argument('--save-artifacts', help='Directory for the retrieved full report and artifacts.')
    args = parser.parse_args(argv)
    token = os.environ.get('HUB_HQ_TOKEN')
    if not token:
        raise SystemExit('Set HUB_HQ_TOKEN from private secret storage; never pass it as an argument.')
    loopback = args.allow_loopback_http and urllib.parse.urlparse(args.url).hostname in ('127.0.0.1', 'localhost', '::1')
    hub = Hub(args.url, token, allow_http=loopback)
    if args.assignment and not args.nonce:
        raise SystemExit('--assignment needs --nonce (the id in acceptance/<nonce>.md).')
    stale = [] if args.assignment else cancel_stale(hub)
    if stale:
        print(f'Cancelled stale unclaimed acceptance assignments: {stale}')
    receipt = run_acceptance(hub, provider=args.provider, wait=args.wait,
                             git_remote=args.git_remote,
                             save_dir=args.save_artifacts, assignment=args.assignment, nonce=args.nonce)
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        json.dump(receipt, handle, indent=2)
    print(json.dumps({'passed': receipt['passed'], 'assignment_id': receipt.get('assignment_id'),
                      'checks': [(c['name'], c['result']) for c in receipt.get('checks', [])]}, indent=2))
    return 0 if receipt['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
