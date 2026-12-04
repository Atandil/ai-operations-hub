"""Command line entry point."""
import argparse
import json
from pathlib import Path

from .common import AdapterError
from .adapter import Adapter
from .client import Asana, Hub


def main(argv=None):
    parser = argparse.ArgumentParser(description='Asana -> Coordinator Ready dispatcher: one poll cycle.')
    parser.add_argument('--config', required=True, help='JSON config (see docs/CONFIGURATION.md).')
    parser.add_argument('--dry-run', action='store_true', help='Read Asana and Coordinator; write nothing; print planned actions.')
    parser.add_argument('--task', help='Selected Asana task GID for an explicit owner command.')
    parser.add_argument('--command', choices=['ready', 'done', 'accept', 'failed', 'reconcile', 'approve', 'reject', 'changes', 'revoke'])
    parser.add_argument('--evidence', help='Reviewed result and owner approval or content rejection reason.')
    parser.add_argument('--approval', help='HQ-Approval id for approve/reject/changes/revoke.')
    parser.add_argument('--advisor-summary', action='store_true', help='Print the Recovery Advisor pilot summary and exit.')
    parser.add_argument('--stop', metavar='TASK|all|status', help='Owner emergency stop: one Asana task GID, `all` or `status`.')
    args = parser.parse_args(argv)
    if bool(args.task) != bool(args.command):
        parser.error('--task and --command must be supplied together')
    config = json.loads(Path(args.config).read_text())
    if args.advisor_summary:
        from .advisor import Journal, summary
        print(json.dumps(summary(Journal(config.get('recovery_advisor', {}).get('journal', 'recovery-advisor.jsonl'))), indent=1))
        return 0
    asana = Asana(Path(config['asana_token_file']).read_text().strip())
    hub = Hub(config['hq_url'], Path(config['hq_token_file']).read_text().strip())
    try:
        adapter = Adapter(asana, hub, config, dry_run=args.dry_run)
        if args.stop:
            from .stop import render, run
            results = run(adapter, args.stop)
            print(json.dumps({'ok': not any(r['state'] == 'error' for r in results), 'results': results, 'text': render(results)}))
            return 0
        if args.command:
            actions = adapter.command(args.task, args.command, args.evidence, args.approval)
        else:
            actions = adapter.run_once()
    except AdapterError as error:
        print(json.dumps({'ok': False, 'error': str(error)}))
        return 1
    errors = getattr(adapter, 'errors', [])
    print(json.dumps({'ok': not errors, 'dry_run': args.dry_run, 'actions': actions, 'asana_requests': getattr(asana, 'stats', None), **({'errors': errors} if errors else {})}))
    return 1 if errors else 0
