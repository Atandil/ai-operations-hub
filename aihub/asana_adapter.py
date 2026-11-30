"""Asana -> Coordinator Ready dispatcher (see docs/ARCHITECTURE.md).

One poll cycle (`run_once`), run on the coordinator host by a timer:

* A task authorizes one attempt only through an observed move **into Ready** (a
  `section_changed` story with `new_section` = Ready, created after `since`). Seeing a task
  in Ready is not an authorization. The story gid is the authorization identity:
  `request_key = asana:<task_gid>:ready:<story_gid>`, persisted by Coordinator
  (`POST /v1/assignments` is idempotent on it), so polling, restarts and duplicate reads
  resolve to the same assignment.
* At that event the task name/notes are snapshotted into the immutable `brief`. Later
  owner amendments can replace unstarted work or create a linked delta before closure; the original brief remains evidence. A re-entry into Ready is a new authorization linked through
  `previous_assignment_id` and refused by Coordinator while the previous one is active or
  `unknown` (reconcile first).
* Current routing (when enabled): leased work enters Running; unknown/quota
  outcomes retain Ready for reconciliation/waiting. The handoff path keeps incomplete
  parents Ready until missing stages are verified. Verified completed results (trusted delivery
  evidence plus an `HQ-Outcome` success claim, no `HQ-Review` hold; see `completion_target`; exit 0
  without it is `incomplete` and may be continued once per distinct error) reach the project's configured outcome,
  Done or To Settle; anything else enters Review. Genuine failures go to Failed. Legacy fallback
  behavior is in `sync`; acceptance follows the owner's criteria, not worker exit alone.
* Comments carry a marker (`[hq-...]`) and are posted at most once; Asana itself is the
  record for comment deduplication; the handoff journal preserves stage progress.

Stdlib only. Never prints tokens.

Implementation lives in the `aihub.asana` package (client, routing, approvals, authorize, handoff,
completion, adapter, cli); this module keeps the stable import path and `python -m aihub.asana_adapter`.
"""
import sys

from .asana.adapter import Adapter
from .asana.cli import main
from .asana.client import Asana, Hub, _json_request  # noqa: F401
from .asana.common import (AdapterError, ConfigError, parse_time, utc_now,  # noqa: F401
                           ASANA_API,
                           TERMINAL,
                           COMMENT_LIMIT,
                           STORY_FIELDS,
                           TASK_FIELDS,
                           GATE_KEYS,
                           ROUTING_KEYS,
                           INTEGRATION_REQUIREMENTS,
                           AGENTS,
                           ACCESS_LEVELS,
                           CONTINUATION,
                           APPROVAL_ID,
                           DECISIONS)

__all__ = ['Adapter', 'AdapterError', 'Asana', 'ConfigError', 'Hub', 'main', 'parse_time', 'utc_now']

if __name__ == '__main__':
    # Registry imports must share this module's exception and Adapter identities under -m.
    sys.modules['aihub.asana_adapter'] = sys.modules[__name__]
    sys.exit(main())
