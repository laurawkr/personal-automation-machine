"""Single-host dispatch with durable reservations before external effects."""

import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import ValidationError

from .config import Config, Settings
from .github import GitHubClient, check_text
from .jira import JiraClient
from .models import count_input, generate
from .source import read_snapshot
from .state import BudgetExceeded, State
from .workflow import (
    ApprovalRequest,
    Held,
    Plan,
    Work,
    approved,
    article_sources,
    digest,
    prompts,
    route,
)


def secret(name: str) -> str:
    value = os.environ.get(name, "")
    if not value or not re.fullmatch(r"[!-~]+", value):
        raise Held(f"Missing or invalid credential reference: {name}")
    return value


def guard_credentials(*texts: str) -> None:
    for name, value in os.environ.items():
        if name.startswith("PAM_") and len(value) >= 12 and any(value in part for part in texts):
            raise Held("Private setting detected in model data")


def journal(settings: Settings, config: Config, *, initialize: bool = False) -> State:
    runtime = config.runtime
    root = Path(runtime.state_dir).expanduser()
    if not root.is_absolute():
        root = settings.path.parent / root
    return State(
        root,
        retention_days=runtime.retention_days,
        min_free_mb=runtime.min_free_mb,
        budget=config.budget,
        initialize=initialize,
    )


@dataclass(frozen=True)
class Prepared:
    instructions: str
    content: str
    base: str | None
    files: dict[str, str]


class Controller:
    def __init__(self, settings: Settings, http: httpx.Client):
        self.settings = settings
        self.config, self.revision = settings.read()
        self.state = journal(settings, self.config)
        self.http = http

    def client(self, project_id: str, agent_id: str) -> JiraClient:
        project = self.config.projects[project_id]
        if agent_id not in project.agents:
            raise Held("Agent outside project")
        agent = self.config.agents[agent_id]
        jira = JiraClient(self.http, project.cloud_id, secret(agent.token_env), agent.account_id)
        jira.verify_identity()
        return jira

    def _ready(self, jira: JiraClient, work: Work) -> None:
        if sum(label.startswith("pam-after-") for label in work.issue.labels) > 5:
            raise Held("Too many dependencies")
        for label in work.issue.labels:
            if label.startswith("pam-after-"):
                key = label.removeprefix("pam-after-")
                if (
                    not key.startswith(work.project.space + "-")
                    or jira.issue(key).status != work.project.done_status
                ):
                    raise Held("Waiting on dependency")

    def approval(self, key: str) -> ApprovalRequest:
        payload = self.state.proposal("ask-" + key)
        if payload:
            try:
                return ApprovalRequest.model_validate_json(payload)
            except ValidationError:
                pass
        raise Held("Missing or expired request. Request a fresh review.")

    def verify(self, jira: JiraClient, work: Work, extra: str | None = None) -> ApprovalRequest:
        config, revision = self.settings.read()
        if revision != self.revision or not config.runtime.dispatch:
            raise Held("Settings changed or dispatch disabled")
        issue = jira.issue(work.issue.key)
        if route(config, work.project_id, work.agent_id, issue).key != work.key:
            raise Held("Issue changed")
        self._ready(jira, work)
        request = self.approval(work.key)
        comments = request.replies(work, jira.comments(issue.key))
        for command in (request.command, extra):
            if command and not approved(comments, work.project.reviewer_id, command):
                raise Held("Missing or revoked approval")
        return request

    def _claim(
        self, work: Work, key: str, action: str, reserve_microusd: int | None = None
    ) -> bool:
        return self.state.claim(
            key,
            work.project_id,
            work.agent_id,
            action,
            work.model.model if key == work.key else "local",
            limit=self.config.runtime.max_concurrent,
            daily_limit=work.agent.daily_limit,
            reserve_microusd=reserve_microusd,
        )

    def process(self, jira: JiraClient, work: Work) -> str:
        if not self.config.runtime.dispatch:
            raise Held("Dispatch disabled")
        issue = work.issue
        if self.state.completed(work.key):
            if work.job.kind == "plan":
                return self._expand(jira, work)
            return "skipped"
        self._ready(jira, work)
        key = f"ask-{work.key}"
        if not self.state.completed(key):
            source_revision = ""
            if repo := work.repo:
                source_revision = GitHubClient(self.http, secret(repo.token_env)).revision(
                    repo.slug, repo.base
                )
            if not self._claim(work, key, "approval"):
                return "skipped"
            try:
                if self.settings.read()[1] != self.revision or jira.issue(issue.key) != issue:
                    raise Held("Issue or policy changed")
                challenge = digest(work.key, source_revision, secrets.token_hex(16))
                command = "PAM RUN " + challenge[:32]
                message = work.request(command)
                guard_credentials(message)
                comment_id = jira.comment(issue.key, message)
                request = ApprovalRequest(
                    comment_id=comment_id,
                    command=command,
                    revision=source_revision,
                    preview=work.preview(source_revision),
                )
                self.state.save_proposal(key, request.model_dump_json())
            except Exception:
                self.state.finish(key, "uncertain", detail=issue.key)
                raise
            self.state.finish(key, "review", detail=issue.key)
            return "requested"
        request = self.verify(jira, work)
        try:
            return self._dispatch(jira, work, request)
        except BudgetExceeded:
            return "deferred"

    def _dispatch(self, jira: JiraClient, work: Work, request: ApprovalRequest) -> str:
        issue = work.issue
        if not self.state.can_prepare(
            work.agent_id,
            limit=self.config.runtime.max_concurrent,
            daily_limit=work.agent.daily_limit,
        ):
            return "skipped"
        model = work.model
        budget = self.config.budget
        rate = budget.rates[model.model] if budget else None
        if rate and self.state.available_microusd() < rate.cost_microusd(0, model.max_tokens):
            return "deferred"
        token = secret(model.token_env)
        prepared = self._prepare(jira, work, token, request)
        reservation = None
        if rate:
            inputs = count_input(
                self.http,
                model=model.model,
                token=token,
                instructions=prepared.instructions,
                content=prepared.content,
            )
            if inputs > 272_000:
                raise Held("Input outside the standard short-context rate")
            reservation = rate.cost_microusd(inputs, model.max_tokens)
            self.verify(jira, work)

            def on_usage(input_tokens: int, output_tokens: int) -> None:
                self.state.settle(work.key, rate.cost_microusd(input_tokens, output_tokens))

        else:
            on_usage = None

        if not self._claim(work, work.key, work.job_id, reservation):
            return "skipped"
        writing = False
        try:
            response = generate(
                self.http,
                provider=model.provider,
                model=model.model,
                token=token,
                max_tokens=model.max_tokens,
                instructions=prepared.instructions,
                content=prepared.content,
                on_usage=on_usage,
            )
            message = self._draft(work, prepared, response, token)
            self.verify(jira, work)
            writing = True
            jira.comment(issue.key, message)
        except Exception as exc:
            status = "uncertain" if writing else ("blocked" if isinstance(exc, Held) else "failed")
            self.state.finish(work.key, status, detail=f"{issue.key} / {type(exc).__name__}")
            raise
        self.state.finish(work.key, "review", detail=issue.key)
        return "dispatched"

    def _prepare(
        self, jira: JiraClient, work: Work, token: str, request: ApprovalRequest
    ) -> Prepared:
        issue = work.issue
        files = {}
        base = None
        model = work.model
        if model.model.startswith("replace-"):
            raise Held("Configure a model ID")
        check_text(issue.summary + "\n" + issue.description, token)
        if repo := work.repo:
            base, files = read_snapshot(
                self.http,
                token=secret(repo.token_env),
                repo=repo.slug,
                base=repo.base,
                files=tuple(repo.files),
                allowed_paths=tuple(repo.paths),
            )
            if request.revision != base:
                raise Held("Source revision changed. Request a fresh review.")
            self.verify(jira, work)
        instructions, content = prompts(self.config, work, files)
        check_text(instructions, token)
        guard_credentials(instructions, content)
        return Prepared(instructions, content, base, files)

    def _draft(self, work: Work, prepared: Prepared, response: str, token: str) -> str:
        issue = work.issue
        files = prepared.files
        guard_credentials(response)
        kind = work.job.kind
        if kind == "code":
            output = json.loads(response)
            changes = output.get("changes") if type(output) is dict else None
            if not isinstance(changes, dict) or not changes or set(changes) - files.keys():
                raise Held("Unexpected file selection")
            for path, text in changes.items():
                check_text(text, token)
                if not text.strip() or files[path] == text:
                    raise Held("Empty or unchanged replacement")
            payload = {
                "project": work.project_id,
                "agent": work.agent_id,
                "issue": issue.key,
                "base": prepared.base,
                "changes": changes,
            }
            self.state.save_proposal(work.key, json.dumps(payload, ensure_ascii=False))
            return f"Proposed changes to {len(changes)} file(s) await private review. No tests were run or branches published.\nReview with pam show {work.key}"
        check_text(response, token)
        if kind == "review":
            payload = json.dumps({"review": response}, ensure_ascii=False)
            self.state.save_proposal(work.key, payload)
            return f"Source review ready. Read it locally with pam show {work.key}"
        if len(response) > 29000:
            raise Held("Response exceeds comment limit")
        if kind == "plan":
            plan = Plan.model_validate_json(response)
            plan.validate_roster(self.config, work.project)
            payload = plan.model_dump_json(indent=2)
            if len(payload) > 30000:
                raise Held("Plan too large")
            self.state.save_proposal(work.key, payload)
            return f"Proposed tasks\n{payload}\nTo create these tasks comment exactly:\n{self._plan_command(work, payload)}"
        if kind == "article":
            article_sources(issue.description, response)
        return f"{work.job_id} draft for review\n\n{response}"

    def _plan_command(self, work: Work, payload: str) -> str:
        return "PAM PLAN " + digest(self.approval(work.key).command, payload)[:32]

    def _expand(self, jira: JiraClient, work: Work) -> str:
        key = f"plan-{work.key}"
        if self.state.completed(key) or not (payload := self.state.proposal(work.key)):
            return "skipped"
        command = self._plan_command(work, payload)
        if not approved(jira.comments(work.issue.key), work.project.reviewer_id, command):
            return "skipped"
        plan = Plan.model_validate_json(payload)
        plan.validate_roster(self.config, work.project)
        self.verify(jira, work, command)
        if not self._claim(work, key, "approval"):
            return "skipped"
        created = []
        try:
            for step in plan.tasks:
                self.verify(jira, work, command)
                labels = [
                    f"pam-job-{step.job}",
                    *(f"pam-after-{created[i - 1]}" for i in step.depends_on),
                ]
                if step.repository:
                    labels.append(f"pam-repo-{step.repository}")
                created.append(
                    jira.create_task(
                        work.project.space,
                        work.issue.key,
                        work.project.task_type_id,
                        step.title,
                        step.description,
                        self.config.agents[step.agent].account_id,
                        labels=tuple(labels),
                    )
                )
            jira.comment(
                work.issue.key, "Created tasks for individual approval: " + ", ".join(created)
            )
        except Exception:
            self.state.finish(
                key, "uncertain", detail=f"{work.issue.key} / {len(created)} confirmed"
            )
            raise
        self.state.finish(key, "succeeded", detail=work.issue.key)
        return "dispatched"

    def tick(self) -> dict:
        limits = self.config.runtime
        if not limits.dispatch:
            raise Held("Dispatch disabled")
        counts = {"dispatched": 0, "requested": 0, "skipped": 0, "deferred": 0, "failed": 0}
        deadline = time.monotonic() + 240

        def full() -> bool:
            return time.monotonic() >= deadline or (
                counts["requested"] + counts["dispatched"] + counts["failed"] + counts["deferred"]
                >= limits.max_items
            )

        for project_id, p in self.config.projects.items():
            for agent_id in p.agents:
                if full():
                    return {"ok": not counts["failed"], **counts}
                if not self.config.agents[agent_id].enabled:
                    continue
                try:
                    jira = self.client(project_id, agent_id)
                    issues = jira.assigned(p.space, p.status, limit=100)
                except (ValueError, RuntimeError):
                    counts["failed"] += 1
                    continue
                for issue in issues:
                    if full():
                        return {"ok": not counts["failed"], **counts}
                    try:
                        work = route(self.config, project_id, agent_id, issue)
                        outcome = self.process(jira, work)
                    except Held:
                        outcome = "skipped"
                    except (ValueError, RuntimeError, TypeError, KeyError, OSError):
                        outcome = "failed"
                    counts[outcome] += 1
        return {"ok": not counts["failed"], **counts}
