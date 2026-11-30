"""Deterministic job `selftest.echo`: no network, no AI; prints the common result as one JSON line."""
import hashlib
import json
import platform

payload = 'hq-job selftest.echo'
print(json.dumps({'status': 'complete', 'summary': f'selftest.echo ok on {platform.system().lower()}',
                  'artifacts': [], 'cost_class': 'script',
                  'detail': {'sha256': hashlib.sha256(payload.encode()).hexdigest()}}))
