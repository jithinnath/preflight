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

## Release dependency review

The v0.3.0 review retained MCP SDK 2.3.0 and removed the unused CLI extra.
The hashed runtime and development dependency audit reported no known
vulnerabilities on the review environment.
