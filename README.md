# Personal Automation Machine

PAM is a configurable Jira application for coordinating work across projects. Define agents, identities, jobs, models, permissions and schedules in private settings. The same package runs every installation. Agent names and project keys have no special meaning.

The settings dashboard supports adding and removing agents, jobs and projects, editing instructions and models, choosing project rosters, and setting approval and meeting policies. Credentials are stored separately and never returned by the dashboard. The journal records execution, spending, approvals, PRs and meeting state across restarts.

**Install or upgrade**

Use Python 3.12 or later. Build a distribution with `python -m pip wheel --no-deps --wheel-dir dist .`. Run `python install.py --wheel dist/pam_agent-0.2.0-py3-none-any.whl --root ~/PAM --connect`. An existing installation reuses its private Python, virtual environment, identities, credentials and SQLite journal. A fresh installation starts from `pam.example.yaml` and remains paused while you configure it.

The installer has one migration path for the retired V3 pilot. It backs up the existing application environment and private data before changes, restores them if validation fails, and deletes legacy files only when their contents match the included manifest. Locally modified files are preserved. Old numbered installers are no longer runtime dependencies.

Use `~/PAM/pam` for commands. `connect` prompts privately for missing configured credentials and retains existing ones. `doctor` checks configured access without creating work. `admin-token` displays the dashboard login key in your terminal. `work` runs the worker and dashboard together. `service --start` installs one user systemd service and enables lingering so it survives logout. The dashboard listens on loopback port 8090. Use an SSH tunnel to access it from another computer.

`enable --monthly-cap 145` enables dispatch with an explicitly selected API budget. `pause` stops new dispatch. The amount is an example and is stored in your configuration. The monthly ledger persists across restarts. Subscription-backed Codex work uses its subscription allowance and agent limits separately from API dollar accounting.

**Configure the application**

| Setting | Purpose |
| --- | --- |
| `agents` | Named profiles, Jira account IDs, credential references, instructions and jobs |
| `agents.*.permissions` | Explicit capabilities such as `github.publish` |
| `models` | Provider, model ID and credential reference |
| `agents.*.jobs.*.model` | Job override, falling back to the agent and then the global model |
| `projects` | Jira routing, human reviewer, repository mappings and participating agents |
| `projects.*.planner_agent` | Coordinator who assigns work and creates human review tasks |
| `projects.*.approval_mode` | Individual task approval or approval of a coordinator's plan |
| `projects.*.require_sprint` | Whether execution tasks must belong to an active sprint |
| `projects.*.sprint_board_id` | Scrum board selected during connection setup |
| `projects.*.sprint_auto_start` | Allow the coordinator to create and start a sprint when an approved plan needs one |
| `projects.*.sprint_duration_days` | Duration of a coordinator-created sprint, default 14 days |
| `projects.*.meeting` | Coordinator, discussion job, Jira issue, time, cadence and timezone |
| `projects.*.escalation_hours` | Time before the coordinator escalates unresolved dependencies or blocked tasks |
| `projects.*.share_reviews` | Whether private review content may be posted into the project's Jira audience |
| `projects.*.wiki_pages` | Confluence page aliases within the configured space |
| `projects.*.github_reviewer` | GitHub account assigned pull requests |

Use the dashboard's configuration editor for complete integration settings. Validate changes before saving. The state directory stays fixed through dashboard edits so configuration changes cannot silently abandon the journal. Relocating an installation requires moving its data together.

**Work through the coordinator**

In plan mode, discuss requirements with the configured coordinator. An addressed comment such as `Coordinator, plan Add a searchable project directory` in its discussion issue requests a planning Epic. Review the coordinator's proposed scope and approve its displayed `PAM PLAN` command. The coordinator creates and assigns tasks with their dependencies. Tasks covered by that plan execute without further human approval. A scope change or `PAM STOP` revokes that authorization.

With sprint routing enabled, approved tasks enter the board's active sprint automatically. If none exists, `sprint_auto_start` allows the coordinator to create and start one after plan approval. Setup selects the board without starting work. Multiple active sprints require a coordination decision. Planning Epics and the discussion issue remain outside sprints. PAM does not automatically close sprints or move unfinished work between them.

An agent with `github.publish` can create a task branch and PR and append corrections to that same PR. Agents without that permission cannot publish. PAM never updates the base branch or merges a PR. Quality reviews read the proposed branch's actual revision. Requested corrections remain within the authorized task. Repository CI supplies build and test results, which PAM reports against the exact commit. PAM does not execute repository scripts on its host.

The coordinator assigns human review tasks for PRs, articles and research or growth proposals. Reviewing an idea does not automatically authorize a new project. Use the coordinator to define its scope. Normal execution leaves final review and merging to the human.

Source access uses configured repository paths and bounded file selections. No installation is tied to a particular website or a three-file template. Code proposals replace text files and can add files when `allow_new_files` is enabled; file deletion and binary asset edits are not supported. Confluence edits preserve page versions and support plain-text paragraph updates. Rich page layouts and arbitrary macro editing are outside that text-edit capability.

**Connections and credentials**

Each agent uses its own Jira identity. Jira scoped tokens require `read:jira-user`, `read:jira-work` and `write:jira-work`, with actual project permissions assigned in Jira. Coordinators that create meetings, plans or human review tasks need task creation and assignment permissions. Confluence setup uses the same identities and separate scoped tokens. It lists spaces and pages when you select that integration, then saves aliases and credential references privately.

For sprint management, the coordinator also needs Jira's Manage Sprints permission and token scopes `read:board-scope:jira-software`, `read:project:jira`, `read:sprint:jira-software` and `write:sprint:jira-software`. Connection setup checks readable boards and prompts for a replacement token when access is denied.

Use a repository-scoped GitHub credential with Contents and Pull requests read/write for publishing. Source and CI readers need Contents, Pull requests, Checks and Commit statuses read permissions. A personal access token acts as its owner. Set repository branch protection for the base branch and omit bypass authority from automation credentials. PAM's publisher independently refuses base-branch writes.

OpenAI and optional Anthropic use their APIs. Budget accounting supports priced OpenAI models. The optional `codex` provider uses an installed Codex CLI signed in with ChatGPT. On a headless host, use `codex login --device-auth`, then select `provider: codex` and omit `token_env`. Set `codex_home` only when that login uses a separate Codex account directory. PAM never falls back to an API key.

Codex runs with a temporary workspace, restricted read permissions, shell and integrations disabled, and no inherited PAM credentials. It needs a CLI supporting strict configuration, ignored user configuration and named permission profiles. Incompatibility or exhausted subscription allowance fails the job. The CLI does not expose PAM's API output-token control: Codex responses instead have a five-minute runtime limit, a 1 MiB output limit, and the configured daily/concurrency limits. Subscription usage is not represented as API dollar spending. Do not copy ChatGPT passwords or access tokens into PAM settings.

**Operation and development**

One user service can run the dashboard, intake, meetings and daily maintenance. Existing Airflow installations can instead call the authenticated `/api/tick` and `/api/maintain` endpoints while PAM runs `serve`. Configure one scheduler for an installation. Keep its scheduler token distinct from the dashboard administrator token.

Use `health` to inspect the journal, storage and budget. The coordinator tracks dependencies, execution failures and setup-related holds, then escalates unresolved work after `escalation_hours`. Uncertain remote writes remain recorded for reconciliation and are not blindly repeated. Missing state is an error. Run `init` only to initialize a new installation or explicitly upgrade an existing journal after backup.

Install development dependencies with `python -m pip install '.[dev]'`. Run `ruff check .`, `ruff format --check .`, `python -m unittest discover -s tests` and `node --check src/pam_agent/static/app.js`. Tests exercise changing rosters and projects, approval inheritance, cancellation, model selection, PR iteration, meeting identities, credential isolation and migration rollback using synthetic data.

Keep private settings, keys, state, runtime environments and deployment archives out of Git. The example configuration contains placeholders. Old Git history still contains the retired application's installation paths, personal prompts and embedded virtual environment. Removing those files from the current tree does not erase history. No history rewrite or visibility change is performed by the installer.
