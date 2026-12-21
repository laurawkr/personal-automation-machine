# Personal Automation Machine

PAM routes Jira issues to named agents. Each agent works under its own Jira identity. The job determines the model, so an editor can draft articles with one model and analyze market evidence with another.

PAM runs on one Linux host. A private YAML file defines routing and a local SQLite journal records work. The settings screen and external scheduler are optional. The example starts with dispatch disabled.

![Per-job model selection in the PAM editor](assets/settings.png)

## Try the settings screen

Use Python 3.12 or newer from the repository root. Keep the configuration directory outside the checkout, owned by the account running PAM.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
export PAM_CONFIG="$HOME/.config/pam/settings.yaml"
install -d -m 700 "$(dirname "$PAM_CONFIG")"
test -e "$PAM_CONFIG" || install -m 600 pam.example.yaml "$PAM_CONFIG"
pam check
export PAM_ADMIN_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
pam serve
```

Open [the local editor](http://127.0.0.1:8090) and supply the admin token from the launching environment. You can generate and store this token in a password manager instead. The editor holds it in memory until you lock or reload the page. For remote access use a private tunnel or a dedicated HTTPS origin behind an authenticated proxy. Keep the controller on loopback. Never put tokens in URLs.

Edit instructions, enablement, model overrides, model IDs and runtime limits in the browser. Review the diff before saving. Saving checks the original revision, rewrites the YAML atomically and drops YAML comments. Edit identities, provider bindings, project routes, credential references, repository paths and dispatch policy directly in the private file.

## Route an issue

1. Replace the sample model IDs in your copy of [pam.example.yaml](pam.example.yaml). Store each API key in the environment variable named by `token_env`. Supported providers are OpenAI Responses and Anthropic Messages. Set per-agent daily call limits and per-model output token limits. Configure monetary budgets with your providers.
2. Configure the Jira Cloud ID, space key, intake and completion statuses, Task type ID and human reviewer account ID. Each agent needs a distinct Jira account ID and scoped service token. Run `pam doctor` to verify identity and assignability. Test permissions in a disposable project.
3. For source jobs, set the repository slug, base branch, allowed paths and exact source files. Use separate read and publication credentials. Omit repositories for text-only projects.
4. Set `runtime.dispatch` to `true` locally. Assign an issue in the intake status to an enabled agent. Apply one job label and, for source jobs, one repository label. Run `pam tick` once per poll.

| Example label | Output |
| --- | --- |
| `pam-job-article` | A draft Jira comment with source links |
| `pam-job-market-research` | Analysis of supplied market evidence |
| `pam-job-plan` | Proposed breakdown of an Epic into up to six tasks |
| `pam-job-inspect` + `pam-repo-site` | Review of selected source files |
| `pam-job-implement` + `pam-repo-site` | Private proposal for changes to selected files |

The job override takes precedence over the agent default, then the system default. There is no provider fallback. The issue summary and description, configured instructions and selected source content go to the chosen provider. Provider retention and charges apply. Keep secrets and sensitive data out of those inputs.

PAM posts a review request before a model call. Reply as the designated reviewer with the exact plain-text `PAM RUN …` command. A subsequent poll checks assignment, scope, dependencies and approval. `PAM STOP` withdraws approval. A request already sent to an external service cannot be recalled.

A separate `PAM PLAN …` decision creates child tasks. Each task requires its own approval. A `pam-after-KEY-123` label delays work until the referenced issue reaches the configured completion status. Move reviewed issues out of intake yourself. PAM reads the oldest 100 matches per agent and space.

For articles, include source material and original URLs in the description. PAM checks that cited URLs come from that description. It does not fetch pages or verify facts. Drafts stay in Jira for editorial review.

## Limit monthly model spending

For an OpenAI-only installation, add an optional top-level `budget` to the private file. Replace the illustrative ID and values below with [standard short-context rates](https://developers.openai.com/api/docs/pricing) in **US cents per million tokens** for every model ID. Use models that support explicit cache control. The settings screen restricts model selection to priced IDs. Only a local file edit can change the budget or rates.

```yaml
budget:
  monthly_usd: 100
  other_usd: 30
  pipeline_usd: 60
  rates:
    example-model:
      input_cents_per_million: 125
      output_cents_per_million: 750
```

All projects and agents using one journal share `pipeline_usd` per UTC calendar month. After approval, PAM submits the prompt for token counting, rejects inputs above 272,000 tokens and reserves the estimated input cost plus the full output allowance before generation. Jobs that cannot fit are deferred. Reported token usage replaces the reservation. Missing usage leaves the full amount held for that month, even after run history expires.

The System screen and `pam health` show estimates from this journal. External spending (`other_usd`) and any unallocated balance stay outside the pipeline. Keep the journal when upgrading, check rates before enabling dispatch and set a separate provider spending limit. PAM cannot see other clients, earlier unmetered usage or provider price changes.

## Review code before opening a PR

PAM reads up to ten ordinary text files totaling 128 KiB from an immutable revision. Changes stay in the private journal. No checkout, project hooks, generated code, builds or repository tests run on the controller. Validate the diff in an isolated environment. Check the destination's push and PR workflows before publishing.

1. Run the `pam show <proposal-id>` command from Jira. Inspect the target, base revision and diff. Non-ASCII and control characters are escaped.
2. In a separate operator process, supply a short-lived repository-scoped publication credential via the configured `publisher_env`. Use GitHub Contents write and Pull requests write with no workflow or administration grants. Keep this credential out of the server and scheduler environments.
3. Run the exact `pam publish … --accept …` command printed after the diff. PAM rechecks approval and the base revision before creating a fresh `pam/` branch and a PR. Review and run CI on the PR.

PAM has no merge, auto-merge, deployment, force-push, branch-update or branch-deletion operation. GitHub's Contents write grant itself is more powerful. Protect the base branch independently, exclude the publisher from bypass lists and restrict updates to trusted humans. Clean up review branches through your normal repository policy.

## Scheduling and recovery

Run `pam maintain` daily. `pam health` checks disk headroom, SQLite integrity, proposal capacity, interrupted attempts and stale runs. Both return JSON and exit nonzero on unhealthy state.

For Airflow or another scheduler, set a separate `PAM_SCHEDULER_TOKEN` of at least 32 random characters. Send HTTPS POST requests with a JSON body of `{}` and a Bearer header to `/api/tick` and `/api/maintain`. Use one scheduler, one active poll, no catch-up and no automatic retries. Only the scheduler token can invoke these endpoints. Enabling dispatch is a separate local decision.

- Keep the state directory private on local storage. Relative paths resolve alongside the configuration file. Do not share the directory between hosts.
- Maintenance retains at most 2,000 finished runs within the configured retention window. Related proposals expire with their runs. Proposal storage is capped at 512 KiB per record and 32 MiB total.
- Compact claim hashes remain after cleanup to prevent replay. Intake stops at 250,000 claims. Back up the journal with the service stopped. Never delete it to clear a warning.
- If a request times out or a worker stops, inspect Jira and GitHub before retrying. Check for partially created tasks, branches and PRs. Resolve any partial effects first. A new issue label such as `pam-attempt-2` creates a different revision requiring a fresh decision.

## Development

```sh
python -m pip install -e '.[dev]'
ruff check .
ruff format --check .
python -m unittest discover -s tests
node --check src/pam_agent/static/app.js
```

Tests use temporary state and simulated services. Do not supply live credentials.
