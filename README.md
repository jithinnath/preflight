# PreFlight

**Turn an incomplete Jira work item into a repository-aware engineering plan.**

PreFlight is a Jira Cloud agent built for Codegeist 2026. Assign it a work item and it investigates the connected GitHub repository, asks about decisions that block implementation, and returns a structured analysis in Jira. Version **0.9.3** is deployed for Codegeist evaluation.

## The problem

Engineering teams often receive requirements that describe the desired outcome but leave out the rules, edge cases, and constraints that determine how to build it. The existing behavior lives in source files, tests, and documentation. Before implementation can begin, someone has to connect that evidence to the work item and get answers from the people who own the requirement.

## How it works

1. **Assign the work item.** Select PreFlight from the work item's **Agents** picker. PreFlight checks Jira issue access and resolves the GitHub repository that the project administrator connected and authorized.
2. **Investigate the repository.** PreFlight reads relevant files and directories and searches code through GitHub's official Model Context Protocol (MCP) server. Those tools are read-only and scoped to the connected repository.
3. **Clarify blocking decisions.** When the available evidence leaves a decision that materially affects implementation, PreFlight pauses and asks. Reply in the same agent session to continue with the original requirement and your answers.
4. **Review the analysis.** A separate model request produces a schema-validated result. Jira displays the summary, assumptions, implementation steps, acceptance criteria, edge cases, and draft test scenarios in the agent session.

## What's implemented in v0.9.3

- **Project-level onboarding.** Jira project administrators can test and save a GitHub connection, grant or withdraw consent, rotate the token, and disconnect the repository. PreFlight encrypts saved tokens and scopes connections to the Forge installation and Jira project.
- **Multi-round clarification.** Up to two rounds of blocking questions can pause and resume the same task. If blockers remain at the limit, the provisional analysis lists them.
- **Persistent Jira task state.** The Forge connector streams status and results over Agent2Agent (A2A) 1.0. PostgreSQL stores task state and clarification history so Jira can retrieve saved outcomes and pending questions.
- **Bounded model requests.** Investigation and finalization share per-round limits for time and inference usage. An alternate model can handle eligible transient failures.

## Production architecture

```mermaid
flowchart LR
    subgraph Atlassian["Atlassian Cloud"]
        Jira["Jira Cloud and Rovo"]
        Forge["Forge agent connector and project settings"]
        Jira <-->|"Assignments, replies, results, settings"| Forge
    end

    subgraph Railway["Railway production"]
        API["PreFlight API<br/>A2A and repository settings"]
        DB[("PostgreSQL<br/>Encrypted PATs, consent, tasks and workflows")]
        Gateway["LiteLLM gateway"]
        API <-->|"Private network"| DB
        API <-->|"Private network"| Gateway
    end

    Forge <-->|"HTTPS and signed Forge requests"| API
    API -->|"Permission checks"| Jira
    API <-->|"Repository connection validation"| REST["GitHub REST API"]
    API <-->|"Read-only file lookup and scoped code search"| MCP["GitHub MCP server"]
    Gateway <-->|"Analysis requests and responses"| Router["OpenRouter"]
    Router <--> Primary["DeepSeek V4.1 Flash"]
    Router <-->|"Eligible fallback requests"| Fallback["OpenAI GPT-5 Nano"]
```

## Quick start for Codegeist judges

1. On a commercial Jira Cloud site with Rovo and external agents available, have a site administrator open the Forge installation link supplied in the **Devpost submission** and install PreFlight for Jira.
2. As a project administrator, open **Project settings → Apps → PreFlight repository**. Enter a non-sensitive demo repository and a fine-grained GitHub PAT scoped to that repository with read-only **Contents** and **Metadata** permissions. Select **Test connection**, accept the consent, and select **Save connection**.
3. Create a work item, select **Agents → PreFlight**, and use its agent session to answer any clarification questions and review the final analysis.

[Full judge setup, example work items, and troubleshooting](docs/judge-setup.md)

## Engineering evidence

| v0.9.3 validation | Observed result |
| --- | --- |
| Automated tests | 890 passed with 94.06% coverage |

| v0.9.2 validation | Observed result |
| --- | --- |
| Quality and security checks | Ruff, Pyright, Bandit, and dependency audits passed |
| Production Jira workflow | End-to-end clarification and completion validated |
| Model requests in that workflow | 18 successful requests across two analysis rounds |
| Active processing in that workflow | Approximately 129.64 seconds, excluding human response time |
| Reported inference cost for that workflow | Approximately $0.01475, excluding infrastructure and previous runs |

The timing and inference cost describe one successful production workflow. Runtime and cost vary with the requirement, repository, and provider conditions. Independent installation on an external Jira site remains unverified.

## Current limitations

- Hosted analysis uses one GitHub repository per Jira project. GitHub indexing and repository permissions affect available evidence. Investigation limits can leave the analysis provisional.
- PreFlight produces planning and test drafts for human review. Code changes, pull requests, and test execution are outside the current workflow.
- Requirements, replies, and repository evidence can reach upstream model providers. Retention depends on provider and workspace settings. The hosted release stores workflow records without a scheduled purge. Use non-sensitive evaluation data. [Privacy policy](PRIVACY.md)

## Future roadmap

- Evaluate clarification quality on a wider range of requirements, including when to pause and whether to reuse question IDs across rounds.
- Improve lifecycle controls for stored workflow records and automate credential key rotation.
- Strengthen repository identity checks so connections can detect when a GitHub owner and repository name resolve to a different repository.

## Documentation and license

- [Judge setup guide](docs/judge-setup.md)
- [Repository onboarding and administration runbook](notes/repository-onboarding.md)
- [Developer guide for local setup, CLI, A2A, architecture, and quality checks](docs/developer-guide.md)
- [Production deployment runbook](notes/railway-deployment.md)
- [Technical limitations and follow-up work](notes/technical-debt.md)
- [Privacy policy](PRIVACY.md)
- [Apache License 2.0](LICENSE) and [third-party notices](docs/developer-guide.md#third-party-material)
