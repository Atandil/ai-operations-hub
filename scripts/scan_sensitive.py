#!/usr/bin/env python3
"""Pre-release sensitive-content scan of a directory or the files of a Git ref (stdlib only).

    python3 scripts/scan_sensitive.py [--denylist FILE] [--ref REV] [PATH]

Generic checks: private-key headers, token-shaped strings, e-mail addresses, IPv4 addresses, home-directory
paths, 15+ digit identifiers, forbidden file names. `--denylist` is a private file of one case-insensitive
literal per line (names, domains, hosts, account ids): keep it OUTSIDE the repository. Exit 1 on any finding.
A clean result is not a client-confidentiality review and does not replace a secret scanner.
"""
import argparse
import pathlib
import re
import subprocess
import sys

PATTERNS = {
    'private-key': re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
    'token-shape': re.compile(r'\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|xox[abp]-[A-Za-z0-9-]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,})\b'),
    'email': re.compile(r'\b[\w.+-]+@(?!example\.(?:com|org|invalid)\b)(?!localhost\b)[\w-]+\.[\w.-]+\b'),
    'ipv4': re.compile(r'\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b'),
    'home-path': re.compile(r'/(?:home|Users)/[A-Za-z0-9_.-]+'),
    'long-id': re.compile(r'\b(?!9223372036854775807\b)\d{15,}\b'),
}
BAD_NAMES = re.compile(r'(^|/)(\.env(\..*)?|id_rsa|id_ed25519|.*\.pem|.*\.key|credentials\.json|token\.json)$')
ALLOWED_EMAIL = {'hq-worker@localhost'}


def files(path, ref):
    if ref:
        names = subprocess.run(['git', '-C', path, 'ls-tree', '-r', '--name-only', ref], capture_output=True, text=True, check=True).stdout.split('\n')
        for name in filter(None, names):
            blob = subprocess.run(['git', '-C', path, 'show', f'{ref}:{name}'], capture_output=True, check=True).stdout
            yield name, blob
    else:
        root = pathlib.Path(path)
        for item in sorted(root.rglob('*')):
            if item.is_file() and '.git' not in item.relative_to(root).parts and '__pycache__' not in item.parts:
                yield str(item.relative_to(root)), item.read_bytes()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('path', nargs='?', default='.')
    parser.add_argument('--denylist')
    parser.add_argument('--ref')
    args = parser.parse_args(argv)
    deny = []
    if args.denylist:
        deny = [line.strip().lower() for line in pathlib.Path(args.denylist).read_text().splitlines() if line.strip() and not line.startswith('#')]
    findings = []
    for name, blob in files(args.path, args.ref):
        if BAD_NAMES.search(name):
            findings.append((name, 0, 'forbidden-name', name))
        try:
            text = blob.decode()
        except UnicodeDecodeError:
            findings.append((name, 0, 'binary', 'binary file needs manual review'))
            continue
        for number, line in enumerate(text.split('\n'), 1):
            low = line.lower()
            for label, pattern in PATTERNS.items():
                for match in pattern.finditer(line):
                    if label == 'email' and match.group(0) in ALLOWED_EMAIL:
                        continue
                    if label == 'long-id' and re.fullmatch(r'[0-9a-f]{15,}', match.group(0)) is None and len(set(match.group(0))) < 3:
                        continue
                    findings.append((name, number, label, match.group(0)[:6] + '…'))  # never echo the full value
            findings += [(name, number, 'denylist', '<denylisted literal>') for word in deny if word in low]
    for name, number, label, sample in findings:
        print(f'{name}:{number}: {label}: {sample}')
    print(f'{len(findings)} finding(s)')
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
