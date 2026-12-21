# Set up PreFlight for Codegeist judging

Use this guide to install the Forge app for the hosted PreFlight v0.9.3 release, connect a demonstration repository, and complete a requirements analysis in Jira.

## 1. Confirm site access and permissions

Use a **commercial Jira Cloud** site with **Rovo and Jira AI enabled** and external agents available in Jira work items. Check that the evaluation project has the **Agents** picker on a work item. If it is missing, ask your Atlassian administrator to check the site's Rovo access and Jira agent availability before proceeding. [Jira agent collaboration](https://support.atlassian.com/jira-software-cloud/docs/collaborate-on-work-items-with-ai-agents/) · [Rovo AI features in Jira](https://support.atlassian.com/organization-administration/docs/atlassian-intelligence-features-in-jira-software)

| Role | Access needed |
| --- | --- |
| Jira site administrator | Install the Forge app on the target site and review and approve the app permissions. |
| Jira project administrator | Use an active Jira account with **Administer Projects** permission for the target project. This account connects the repository and grants consent. |
| Judge running the workflow | Create or access the demonstration work item and be able to assign an agent. Use the Jira account that starts the agent session to answer its questions and review its output. |

One person can fill all three roles if they have the relevant permissions.

## 2. Install PreFlight using the Forge distribution link

1. Sign in to Atlassian as a site administrator for the target Jira site.
2. Open the **Forge installation link supplied in the Devpost submission**.
3. On the installation screen, select the target site and **Jira**. Review the requested permissions and approve installation.
4. Open the target Jira project. Under **Project settings → Apps**, look for **PreFlight repository**. Finish repository setup before assigning a work item.

[Atlassian Forge installation by distribution link](https://developer.atlassian.com/platform/forge/distribute-your-apps/)

## 3. Prepare a demonstration repository and GitHub token

Choose a small, non-sensitive GitHub repository you are authorized to use for this evaluation. It needs a default branch with content such as a README, sample source files, or tests. A disposable repository you own is a good fit. Keep credentials, proprietary code, customer data, and personal information out of both the repository and Jira work item, including your replies.

1. In GitHub, open **Settings → Developer settings → Personal access tokens → Fine-grained tokens** and select **Generate new token**.
2. Give the token a name and a short expiration appropriate for the evaluation. For **Resource owner**, select the user or organization that owns the demo repository.
3. Under **Repository access**, choose **Only select repositories** and select the demo repository.
4. Under **Repository permissions**, set **Contents** to **Read-only** and keep **Metadata** at **Read-only**. Leave other permissions disabled. If the organization requires approval, wait for the token to be approved.
5. Generate the token and copy it for entry in the PreFlight password field. GitHub shows the token at creation time.

[GitHub's fine-grained PAT instructions](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token)

## 4. Test the connection, grant consent, and save

1. As a project administrator, go to **Project settings → Apps → PreFlight repository**. Confirm the project shown at the top of the page.
2. Enter **GitHub owner** and **Repository name** separately. Paste the token into **Fine-grained GitHub PAT**.
3. Select **Test connection** and wait for success. PreFlight checks repository access and attempts read and scoped search operations. Confirm the token's full grant separately in GitHub.
4. Review the consent text and the [privacy policy](../PRIVACY.md). Consent allows Jira users who can view an issue in this project to receive repository-derived analysis using the shared project connection. Requirements, replies, and relevant repository evidence can be sent to upstream model providers.
5. Select the consent checkbox, then select **Save connection**. PreFlight tests the token again, encrypts it for storage, and clears the token field on success. Verify that the project shows the intended repository and an **Active** status.

## 5. Assign a work item to PreFlight

1. Create a work item in the connected project. Include a clear goal and any known constraints in the description. To exercise clarification, leave a decision open that materially changes the design.
2. Open the work item and select **Agents → PreFlight**. If the picker offers **Browse Agents**, search for **PreFlight** there. Complete the assignment in Jira.
3. Keep the work item open and check its **Agents** or **Agent sessions** area for PreFlight's updates. [Atlassian's work-item assignment instructions](https://support.atlassian.com/jira-software-cloud/docs/collaborate-on-work-items-with-ai-agents/#Assign-work-to-an-agent)

### Example work item — Inventory CSV export

For an inventory demo, use a repository with a simple list view or endpoint and sample active and archived items.

- **Summary** — Add CSV export to the inventory list.
- **Description** — Users should be able to export inventory items as CSV. Inspect the current list behavior and propose an implementation plan, acceptance criteria, and test scenarios. Ask about any decisions that materially change the implementation.

This leaves decisions such as archived items and active filters open. The questions depend on the selected repository and what PreFlight can infer from it.

### Alternative work item — Resume builder JSON backup and restore

Use a demo resume-builder repository with sample resume data and code that saves and loads it. Use fictional resumes for the evaluation.

- **Summary** — Add JSON backup and restore to the resume builder.
- **Description** — Users should be able to download their resume data as a JSON backup and restore it by uploading that file. Inspect the current data model and save flow. Propose an implementation plan, acceptance criteria, and test scenarios. Ask about decisions that materially affect the design.

If PreFlight asks about backup contents, how to handle existing data, or invalid uploads, adapt these sample answers to the questions and IDs shown in your session.

```text
1: Back up the current resume, including all editable sections and the selected template. Include a format version in the JSON.
2: Ask for confirmation before replacing the current resume. Canceling should leave the current resume intact.
3: Reject malformed JSON and unsupported format versions. Show an error and keep the current resume intact.
```

## 6. Answer clarifications in the same session

If PreFlight posts **Clarification needed**, open the reply prompt for that task. Jira may label the action **Refine in Chat**. Use the session opened from the work item to continue the existing analysis. [Atlassian's remote-agent assignment flow](https://developer.atlassian.com/platform/forge/remote-agents-in-jira/#assignment-flow)

- For one question, send a plain-text answer, such as `Export active items only.`
- For multiple questions, answer the full set in one message, with one answer per line. Use the numbers or IDs shown in the current prompt. For example, if the first two questions cover archived items and filtering, reply:

  ```text
  1: Omit archived items.
  2: Apply the current list filters to the export.
  ```

If the questions reappear, check that each one has a clear answer. A suggested default is a choice you can explicitly accept. PreFlight can pause up to twice. Remaining blockers at that limit appear in a provisional result.

## 7. Review the final analysis

Return to the work item's PreFlight session and open the **Requirement analysis**. Review its assumptions, implementation steps, acceptance criteria, edge cases, and draft test scenarios. If the analysis is marked **Provisional**, review the stated investigation limit or unresolved blockers before relying on it. You can share a reviewed result using Jira's output controls if you want the project team to see it. [Atlassian's output sharing instructions](https://support.atlassian.com/jira-software-cloud/docs/collaborate-on-work-items-with-ai-agents/#Share-the-output)

## Timing and troubleshooting

The hosted v0.9.3 deployment has a **240-second analysis deadline per round**. Allow a few minutes for active processing, plus time to respond to any clarification. Model availability, repository access, and Jira updates can affect when you see a result. [v0.9.3 production configuration](../notes/railway-deployment.md#v093-configuration-hotfix)

One successful v0.9.2 production workflow took approximately **129.64 seconds of active processing over two analysis rounds**, excluding the time spent waiting for a human reply. Runtime and cost vary with the requirement, repository, and provider conditions. [v0.9.2 engineering evidence](../README.md#engineering-evidence)

| If you see this | What to check |
| --- | --- |
| The installation link fails or the site is unavailable for selection | Use the link from Devpost while signed in as a site admin for a commercial Jira Cloud site with Jira available for installation. If the link is rejected, contact the submission owner. |
| PreFlight is missing from the agent picker | Confirm PreFlight is installed on this site. Ask your Atlassian administrator to verify Rovo, Jira AI, and external-agent availability for this project. |
| Repository settings are missing or access is denied | Confirm installation on the current site, open settings from the target project, and verify that your active Jira account has **Administer Projects** there. |
| **Test connection** fails | Check the exact owner and repository name, the default branch and its content, the token's expiration and organization approval, and its repository selection and read permissions. After a repository rename or transfer, connect using the new owner and name. |
| The connection shows **Consent required** | On the existing connection, review the consent text, accept it, and select **Grant consent**. For a new connection, accept consent before selecting **Save connection**. |
| PreFlight asks the same questions again | Reply to the active task with an answer to every displayed question, using one line per question for a numbered or ID-based reply. |
| A running task appears stalled | Reopen the work item and check the existing agent session for a clarification prompt, completion, or failure. If PreFlight reports a timeout or budget limit, narrow the requirement before starting a new assignment. For a temporary provider or capacity error, wait before making a new assignment. |
| A reply fails after project settings changed | Restore issue access if it changed. If the connected repository was disconnected or replaced, verify the intended connection is **Active** and start a new assignment so PreFlight can bind it to the new connection. |

For help with a persistent failure, share the step, approximate time, and sanitized error text. Keep GitHub tokens, signed installation links, Jira content, and repository data out of public reports. [Support and privacy contacts](../PRIVACY.md#support-and-privacy-requests)

After evaluation, a project administrator can use **Disconnect repository**. Revoke the evaluation PAT in GitHub when it is no longer needed. For details on saved records and copies already shared in Jira, see the [privacy policy](../PRIVACY.md#withdrawal-disconnection-and-deletion).
