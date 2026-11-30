"""Small helpers shared by the worker client modules."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile

from . import version


class TransportError(Exception):
    """The coordinator could not be reached; the request may or may not have arrived."""



def code_version():
    """Concise running-code identity (HQ-VERSION-01): checkout commit if any, plus a digest of the worker files."""
    report = version.local_report('hub-worker', Path(__file__).resolve().parent.parent)
    digest = hashlib.sha256(json.dumps(report['files'], sort_keys=True).encode()).hexdigest()[:12]
    return {'commit': report['commit'], 'files_sha256': digest, 'root_is_checkout': report['root_is_checkout']}


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(moment):
    return moment.isoformat(timespec='seconds')


def clip(text, max_bytes, tail=False):
    """Trim to at most max_bytes of UTF-8 without splitting a character."""
    data = text.encode()
    if len(data) <= max_bytes:
        return text
    data = data[-max_bytes:] if tail else data[:max_bytes]
    return data.decode(errors='ignore')


def _write_private(path, data):
    """Atomic 0600 JSON write; the spool is the worker's durable delivery queue."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.tmp-')
    with os.fdopen(fd, 'w') as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temp, 0o600)
    os.replace(temp, path)
