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

Milestone 1 closes TD018 for cooperative transports. GitHub teardown shares a
bounded deadline across SDK shutdown, session DELETE and HTTP client closure.
Caller cancellation skips a pending DELETE and interrupts an active DELETE.
Repeated cancellation leaves local cleanup running and preserves the primary
analysis outcome. The application removes the default authorization header
before closing the per-run client. If a third-party worker resists cancellation,
the app can stop waiting and track it until it exits. The worker can retain
copies of already-built request headers or other state. A cancelled or failed
DELETE leaves remote session expiry to the service, and an uncooperative
worker can delay Python event-loop shutdown.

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

Live Milestone 2 onboarding verified GitHub MCP reads and scoped search after
the connectivity fix. Keep both checks in the live onboarding retest.

## Model availability and usage

The development gateway returned HTTP 503 for Gemini during Milestone 2.
LiteLLM made two retries and had no fallback. The OpenAI client also allowed
two retries. The Jira assignment failed after about 263 seconds. PreFlight now
owns the alternate-attempt policy. The checked-in gateway disables retries.

The checked-in OpenRouter aliases passed deterministic privacy flag forwarding,
mixed-model tool history and `usage.cost` checks on the pinned LiteLLM LTS
image and an isolated install of `1.114.0.dev2`. Re-run the interception test
after gateway or routing changes. Endpoint availability and retention still
depend on OpenRouter settings and eligible providers. The 429 policy depends
on the structured error fields and Retry-After reaching PreFlight through the
gateway.

The application estimates input using serialized request data and a framing
allowance. This can overestimate short requests, and routed tokenizers and
provider-side framing can differ. It caps the next request using those
estimates and reconciles reported usage when available. An upstream response
can exceed a projection. If the valid final response has already arrived, the
application can return it even when its reported usage takes the round above a
limit. Future calls in that round are blocked when their projected usage would
exceed budget.

When billed usage is unavailable, PreFlight prices the estimated consumption
using operator-configured rates. This can exceed actual cost for requests
rejected early or understate it if the provider charges more than the estimates.
The application allowance cannot guarantee provider-side billing, particularly
after a request times out or is interrupted. Local filesystem work and MCP
teardown can extend wall-clock time after cancellation. The single-worker
limit is per process. Spending across rounds, installations or gateway clients
is outside the application budget.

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

The SDK's active executor and send-stream queues are process-local. Managed
subscriptions read committed task snapshots once a second and may coalesce
intermediate updates. There is no durable streaming event log. Clients use a
fresh request to retrieve repaired snapshots after restart. Task deletion is
internal and cascades to the association and reply IDs. Workflow snapshots
remain for retention.

The database holds requirements, answers, analysis and protobuf task history.
Configure database access, backups, retention and database-side error logging
for that data. Workflow JSONB requires valid Unicode and rejects the NUL
character.

## Managed authorization and consent

Managed authorization checks public task access before the SDK reads protocol
state. Every new task request uses a fresh Jira issue check. A send stream uses
the Jira decision from the opening request with a bounded lifetime and checks
the current repository grant before each event. A subscription authorization
is valid for at most 30 seconds from the start of its issue check, bounded by
the FIT expiry. The backend consumes the Jira token at admission and a new
request renews Jira permissions. Consent and repository binding are checked
before each subscription event. `ListTasks` remains disabled because
installation membership alone grants no issue-level access.

Consent and current connection identity are read atomically. Jira permissions
and PostgreSQL configuration can change after a successful check. Changes take
effect at the next applicable check. Working runs can finish internally and
responses already delivered cannot be recalled. Authorization uses the
configured GitHub owner and name. A remote rename, transfer or reuse can change
what GitHub resolves at that name. An immutable GitHub repository identity
would require verification beyond the current MCP request boundary.

The Forge settings page uses the signed frontend FIT project context and the
app-user token for live Jira identity and permission checks. Milestone 2 verified
settings, consent and assignment on the development installation. Retest Jira
reconnects with that installation, including whether Jira applies a terminal
`GetTask` result after the initial stream closes. An uninstall or reinstall
does not clean up the retired installation's records. The new installation
starts disconnected under its new ARI.

## Managed credential encryption

- One active key can encrypt credentials across tenants. A compromised key
  exposes every credential encrypted under that key to anyone with its ciphertext,
  including credentials in backups. AAD binds records to their identities but
  does not prevent replay of an older valid ciphertext for the same identity.
  Consider envelope encryption with per-tenant or per-credential data keys and
  an external key management service to reduce the scope of key compromise.
- Operators distribute key versions and select the active version manually.
  Existing rows stay on their stored key version until explicitly replaced.
  Future automated rotation should coordinate distribution, re-encryption and
  retirement, handle concurrent writes and retries, and account for backups.
  Revoking exposed PATs requires a separate incident response.
- Back up historical keys separately from database backups, restrict and audit
  access, and regularly test restoring them together. Key loss makes the
  associated database rows and backups unusable for credential recovery. The
  environment-backed provider retains decoded keys for its lifetime. Process
  inspection, crash dumps and diagnostics that capture locals may expose
  credentials or keys. Python cannot guarantee memory zeroization.
- Random 96-bit nonces have a nonzero collision probability. Never reuse a
  nonce with the same actual key. Keep aggregate encryptions well below the
  2³² upper bound per key across all processes, replicas, retries and restarts.
  The service does not enforce a global usage count. Track usage operationally,
  retire keys from writes before reaching the limit, and use distinct key
  material for every version. See [NIST SP 800-38D, sections 8.2–8.3](https://csrc.nist.gov/pubs/sp/800/38/d/final).

## Release dependency review

The v0.3.0 review retained MCP SDK 2.3.0 and removed the unused CLI extra.
The hashed runtime and development dependency audit reported no known
vulnerabilities on the review environment.

The Day 10 Phase 1 and Phase 2 hashed audits reported no known vulnerabilities in the
locked runtime and development dependencies on macOS with Python 3.12.
The Day 10 Phase 3 hashed audit reported no known vulnerabilities on the same
platform and Python version.

The Day 11 Phase 3 hashed audit reported no known vulnerabilities on macOS
with Python 3.12. This phase declares the already locked cryptography 51.0.1
as a direct runtime dependency.

The Milestone 1 hashed runtime and development audit reported no known
vulnerabilities on macOS with Python 3.12.16.

The Milestone 2 hashed Python audit reported no known vulnerabilities. The
Forge SDK pulled in versions of `prosemirror-view` affected by a paste-handler
XSS advisory. The Forge package overrides that dependency to 1.42.3, and the
resulting npm audit reports no known vulnerabilities. Remove the override
when the Forge SDK resolves a patched release independently.
[GitHub security advisory](https://github.com/advisories/GHSA-c8x8-7fp4-3x9w)

The live reliability patch's hashed Python dependency audit reported no known
vulnerabilities on macOS with Python 3.12.16. LiteLLM runs separately from the
locked Python environment.

Step 49.7B repeated the hashed runtime and development audit on macOS with
Python 3.12.16. pip-audit reported no known vulnerabilities. The Forge runtime
`npm audit --omit=dev` also reported zero vulnerabilities. The pinned LiteLLM
image is separate from these two audits.

The v0.9.0 release candidate's hashed runtime and development audit reported no
known vulnerabilities on macOS with Python 3.12.16. The root Railway SDK audit
and Forge runtime audit also reported zero vulnerabilities. These dependency
audits cover the checked-in Python and npm locks. LiteLLM uses a separate image.
