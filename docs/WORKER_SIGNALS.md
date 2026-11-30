# Worker final-message signals

An agent ends its final message with exactly one `HQ-Outcome` line. Exit code 0 alone never closes a task.

* Success: `HQ-Outcome: {"status":"success"}`
* Otherwise: `HQ-Outcome: {"status":"incomplete","error":"<stable key>","completed":[...],"pending":[...],"effects":"none|known|unknown"}`
  with optional `"owner_action":"<one line>"` (goes straight to Review) and `"needs":["<capability label>"]`.

Other signals: `HQ-Delivery: integrate|deploy|push …` requests wrapper-performed delivery within the task scope;
`HQ-Follow-Up` asks for a separate task; `HQ-Review: <reason>` holds the task for the owner. The wrapper performs
merges, deployments and read-back; agents must not list those as `pending`.

One automatic continuation per Ready move is allowed after an incomplete run that made progress with `none` or
`known` effects; a second incomplete run, unknown effects or `HQ-Review` go to Review.
