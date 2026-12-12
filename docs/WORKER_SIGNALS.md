# Worker final-message signals

An agent ends its final message with exactly one `HQ-Outcome` line. Exit code 0 alone never closes a task.

* Success: `HQ-Outcome: {"status":"success"}`
* Otherwise: `HQ-Outcome: {"status":"incomplete","error":"<stable key>","completed":[...],"pending":[...],"effects":"none|known|unknown"}`
  with optional `"owner_action":"<one line>"` (an unverified claim: the Hub tries authorised routes first, and if none works the task ends **Failed** with that blocker) and `"needs":["<capability label>"]` (canonical labels; a denied or missing ssh/sudo/api access is a `needs` label, not an `owner_action`).

Other signals: `HQ-Delivery: integrate|deploy|push …` requests wrapper-performed delivery within the task scope;
`HQ-Follow-Up` asks for a separate task; `HQ-Review: <reason>` holds the task in **Review** and is only for a genuine owner decision (give the question, options and a recommendation). A bare `HQ-Delivery: integrate` means `{"integrate":"main"}`. The wrapper performs
merges, deployments and read-back; agents must not list those as `pending`.

An incomplete run that made progress with `none` or `known` effects is continued automatically once per distinct `error`
key; a repeated identical error on the same route (a newly validated capability route is a different method) or no progress ends Failed, `HQ-Review` goes to Review. Unknown effects queue one
non-mutating reconciliation (state is read back, nothing is replayed); unresolved unknown effects end Failed and are re-armed by a new Ready move.

A continuation brief carries a `Handover` line naming the predecessor's verified branch; the worker restores that branch (an attempt branch whose tip equals the stated commit) merged onto the current main, or starts from main on a conflict. A run that ended because the model's context or output limit was reached is continued the same way. A reconciliation cut short by a provider limit is retried after the cooldown, at most three times per lineage.
