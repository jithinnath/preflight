# PreFlight V2 technical debt

## MCP transport boundaries

The SDK buffers and parses stdio messages before PreFlight can enforce catalog
or result limits. A trusted server can still exhaust memory with a very large
message or delay the event loop during decoding. A future transport boundary
could enforce wire-size limits before decoding. Application deadlines cancel
awaited operations. SDK courtesy cancellation and process teardown can extend the
time until the connection closes.

PreFlight sanitizes warnings and errors from the SDK 2.3.0 stdio, session and
dispatcher loggers used by the adapter. Recheck logger names and payload-bearing
diagnostics when updating MCP. Keep the malformed-notification subprocess test
in the regression suite.

The MCP schema subset favors bounded validation. Supporting additional keywords
requires an explicit evaluation budget and compatibility checks with configured
model providers. The application resolves references offline.

## Local repository operations

Local repository tools use `asyncio.to_thread` to keep filesystem work off the
event loop. Cancelling the await cannot interrupt a worker already inside a
filesystem call. The worker releases resources when the operation returns or
reaches a cooperative deadline check, and `asyncio.run` can wait for the worker
during executor shutdown. The existing filesystem restrictions apply throughout.

## Investigation

Repository evidence status records whether an application-designated evidence
tool succeeded. The result can still be empty or insufficient. Evidence quality
and remaining gaps belong in the structured analysis. The investigation still
has no aggregate tool-call or transcript-size budget.

Live GitHub MCP runs during clarification validation encountered repeated
`github__search_code` failures. The cause remains unverified. Investigate the
failure categories and whether the runner should move sooner to file reads or
directory listings when search repeatedly fails.

## Clarification classification

Live Gemini runs through LiteLLM validated the structured question schema and
produced both blocking and non-blocking classifications. Those runs establish
schema compatibility. Classification still depends on the model's judgment of
engineering impact and whether the available evidence supports a safe default.
An overly cautious classification can consume a round unnecessarily, and a
missed blocker can let the workflow complete early. The same decision can also
be raised again after an answer. Evaluate classification and question ID reuse
against representative requirements before exposing workflow pauses to users.

## Workflow and A2A persistence

One replica and one worker may actively use the database. Replacement workers
must wait for the old worker to stop, and standalone workflow writers must use
a separate database. Startup recovery fails abandoned `ready` and `running`
workflows, including unassociated snapshots. There is no distributed recovery
lock. Startup scans the persisted task associations and interrupted workflows,
so recovery time grows with retained data.

- The SDK commits a submitted task before workflow creation. A crash can leave
  an unassociated submission or a linked `ready` workflow. Startup marks both
  failed and supplies retry guidance on the task. An interrupted `running`
  workflow also fails, including if a model finished but the result never
  committed. Recovery never starts another analysis.
- Ingress commits a reservation tied to the active prompt. Valid reply
  consumption, the optimistic workflow transition and the saved answers commit
  together. A crash before that commit leaves the reservation retryable against
  the same prompt. A crash after it can leave a `running` workflow even if the
  model never started. The SDK saves protocol history separately, so a crash
  after claim can leave the domain answers without the raw reply in task
  history. If the app cannot confirm the claim committed, it skips analysis
  and leaves startup recovery to resolve any committed `running` state.
  Legacy reply IDs remain blocked. A client that sends a fresh ID
  supplies no prompt token, so the server attributes it to the prompt active
  when the message arrives.
- The workflow outcome, prompt association and SDK projection have separate
  commits during normal execution. Startup repair uses one transaction per task
  to restore the associated prompt or terminal response and any workflow
  transition. It preserves a saved prompt ID for the current version and
  reuses a committed analysis artifact ID. A legacy unpublished retry prompt
  may be reconstructed without its retry explanation.
- Workflow cancellation can commit before the task status. Persisting task
  cancellation also cancels any linked nonterminal workflow. If a terminal
  workflow result commits first, a late protocol cancellation can leave two
  different terminal states. Recovery logs the conflict and preserves both
  records. A terminal task that conflicts with an unfinished workflow blocks
  startup for operator review. If a connection drops during commit, the caller
  can receive a failure for a write that actually committed.

The SDK's active executor, subscribers and event queues are process-local.
Polling can retrieve repaired snapshots after restart. Persisted task
reconciliation does not guarantee delivery over a previously disconnected
Jira SSE stream. There is no durable streaming event log. Task deletion is
internal and cascades to the association and reply IDs. Workflow snapshots
remain for retention.

The database holds requirements, answers, analysis and protobuf task history.
Configure database access, backups, retention and database-side error logging
for that data. Workflow JSONB requires valid Unicode and rejects the NUL
character.

## Release dependency review

The v0.3.0 review retained MCP SDK 2.3.0 and removed the unused CLI extra.
The hashed runtime and development dependency audit reported no known
vulnerabilities on the review environment.

The Day 10 Phase 1 and Phase 2 hashed audits reported no known vulnerabilities in the
locked runtime and development dependencies on macOS with Python 3.12.
The Day 10 Phase 3 hashed audit reported no known vulnerabilities on the same
platform and Python version.
