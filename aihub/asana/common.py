"""Shared constants, errors and time helpers."""
import datetime as dt
import re

from .. import registry


try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None


ASANA_API = 'https://app.asana.com/api/1.0'
TERMINAL = ('completed', 'failed', 'cancelled')
COMMENT_LIMIT = 6000
STORY_FIELDS = 'resource_subtype,created_at,text,created_by.gid,is_edited,new_section.gid,new_section.name,old_section.name'
TASK_FIELDS = 'name,notes,permalink_url,start_at,start_on,completed,workspace.gid,memberships.project.gid,memberships.section.gid,dependencies.gid'


from ..directives import GATE_KEYS, ROUTING_KEYS, TRAILING_DIRECTIVE, directive_lines, note_directive  # noqa: F401 - re-exported
# Integration labels only. Local-only execution needs coordinator-owned grants; ssh:* labels are routing hints.
INTEGRATION_REQUIREMENTS = registry.INTEGRATION_REQUIREMENTS


AGENTS = ('auto', 'claude', 'codex')
ACCESS_LEVELS = ('read-only', 'workspace-write', 'live-change')
CONTINUATION = re.compile(r'(-[cwa]\d+)+$')  # suffix of a linked successor assignment's request key
# Converging deployments (worker_client.CONVERGING_HOOKS): hook -> target whose running revision Coordinator reads.
APPROVAL_ID = re.compile(r'^[A-Za-z0-9_-]{1,32}$')
DECISIONS = {'approve': 'approved', 'reject': 'rejected', 'changes': 'changes requested', 'revoke': 'revoked'}


class AdapterError(Exception):
    """Temporary failure (Asana, Coordinator, network): leave the task where it is and retry next poll."""


class ConfigError(AdapterError):
    """Fixable task configuration error (bad notes metadata): the owner must edit the task."""



def parse_time(value):
    return dt.datetime.fromisoformat(value.replace('Z', '+00:00'))


def utc_now():
    return dt.datetime.now(dt.timezone.utc)

