"""Single-host dispatch with durable reservations before external effects."""

import json
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import httpx
from pydantic import ValidationError

from . import wiki_jobs
from .config import Config, Settings
from .github import GitHubClient, check_paths, check_text
from .jira import JiraClient
from .models import ModelError, count_input, generate
from .publisher import Publisher
from .source import read_snapshot, source_files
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
    wiki: object | None = None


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
        jira = JiraClient(
            self.http,
            project.cloud_id,
            secret(agent.token_env),
            agent.account_id,
            sprint_field=project.sprint_field,
        )
        jira.verify_identity()
        return jira

    def _receipt_key(self, work, issue=None):
        return "pr-" + digest(work.project_id, issue or work.issue.key, work.repo_alias)

    def receipt(self, work, issue=None):
        item = self.state.get_record(self._receipt_key(work, issue))
        if item and (item["repository"] != work.repo.slug or item["base_branch"] != work.repo.base):
            raise Held("Repository mapping changed for the existing pull request")
        return item

    def source_revision(self, work):
        receipt = self.receipt(work)
        if work.job.kind == "review":
            candidates = [
                self.receipt(work, label.removeprefix("pam-after-"))
                for label in work.issue.labels
                if label.startswith("pam-after-")
            ]
            candidates = [item for item in candidates if item]
            if len(candidates) > 1:
                raise Held("Review one pull request per task")
            receipt = candidates[0] if candidates else receipt
        if receipt:
            api = GitHubClient(self.http, secret(work.repo.token_env))
            ref = api.request(f"{work.repo.slug}/git/ref/heads/{receipt['branch']}")
            if ref.get("object", {}).get("sha") != receipt["head"]:
                raise Held("Work branch changed outside PAM")
            return receipt["head"]
        return GitHubClient(self.http, secret(work.repo.token_env)).revision(
            work.repo.slug, work.repo.base
        )

    def _grant_key(self, work):
        return "grant-" + digest(work.project_id, work.issue.key)

    def _task_scope(self, work):
        # Scheduling and unrelated profile jobs do not rewrite an approved task.
        issue = asdict(work.issue)
        for key in ("status", "sprint_id", "outside_sprint"):
            issue.pop(key, None)
        issue["labels"] = sorted(issue["labels"])
        return digest(
            issue,
            work.project.cloud_id,
            work.project.space,
            work.agent_id,
            work.agent.account_id,
            work.agent.instructions,
            work.job.model_dump(),
            work.model.model_dump(),
            work.repo.model_dump() if work.repo else None,
            work.agent.permissions,
            {
                "alias": work.wiki_alias,
                "space": work.project.wiki_space_id,
                "page": work.project.wiki_pages.get(work.wiki_alias),
            }
            if work.job.kind == "docs"
            else None,
        )

    def _automatic(self, jira, work):
        if work.original_key:
            original = replace(work, key=work.original_key, original_key="", feedback="")
            self.verify(jira, original)
            return True
        if work.project.approval_mode != "plan":
            return False
        if work.job.kind == "plan":
            if any(
                c.author == work.project.reviewer_id and c.text.split() == ["PAM", "STOP"]
                for c in jira.comments(work.issue.key)
            ):
                raise Held("Planning was stopped")
            return True
        grant = self.state.get_record(self._grant_key(work))
        if not grant:
            return False
        if grant["scope"] != self._task_scope(work):
            raise Held("Approved task scope changed")
        parent = jira.issue(grant["parent"])
        if (
            digest(parent.summary, parent.description, parent.assignee, parent.labels)
            != grant["parent_scope"]
        ):
            raise Held("Approved plan changed")
        if not approved(jira.comments(parent.key), work.project.reviewer_id, grant["command"]):
            raise Held("Plan approval is missing or revoked")
        if any(
            c.author == work.project.reviewer_id and c.text.split() == ["PAM", "STOP"]
            for c in jira.comments(work.issue.key)
        ):
            raise Held("Task was stopped")
        return True

    def _ready(self, jira: JiraClient, work: Work) -> None:
        if sum(label.startswith("pam-after-") for label in work.issue.labels) > 5:
            raise Held("Too many dependencies")
        for label in work.issue.labels:
            if label.startswith("pam-after-"):
                key = label.removeprefix("pam-after-")
                if not key.startswith(work.project.space + "-"):
                    raise Held("Dependency outside project")
                if work.job.kind == "review" and work.repo and self.receipt(work, key):
                    continue
                if jira.dependency_status(key) != work.project.done_status:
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
        if route(config, work.project_id, work.agent_id, issue).key != (
            work.original_key or work.key
        ):
            raise Held("Issue changed")
        self._ready(jira, work)
        request = self.approval(work.key)
        automatic = self._automatic(jira, work)
        comments = jira.comments(issue.key)
        if not automatic:
            comments = request.replies(work, comments)
        for command in (None if automatic else request.command, extra):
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
            subscription=work.model.provider == "codex",
        )

    def process(self, jira: JiraClient, work: Work) -> str:
        if not self.config.runtime.dispatch:
            raise Held("Dispatch disabled")
        issue = work.issue
        if self.state.completed(work.key):
            if not work.original_key and (retried := self._retry(jira, work)) is not None:
                return retried
            if work.job.kind in {"code", "review"} and not work.original_key:
                revision = self._next_revision(jira, work)
                if revision is not None:
                    return revision
            if not work.original_key:
                retry = self.state.get_record("retry-" + work.key)
                if retry and retry.get("resolved") and retry["key"] != work.key:
                    return self.process(
                        jira,
                        replace(
                            work,
                            key=retry["key"],
                            original_key=work.key,
                            feedback=retry.get("feedback", ""),
                        ),
                    )
            if work.job.kind == "plan":
                return self._expand(jira, work)
            if work.edit_requested:
                return wiki_jobs.apply(self, jira, work)
            if work.job.kind == "code" and "github.publish" in work.agent.permissions:
                return self._publish(jira, work)
            if work.job.kind in {"article", "research"} and self.state.get_record(
                "ready-" + work.key
            ):
                self._human_review(work)
            return "skipped"
        self._ready(jira, work)
        if (
            work.project.approval_mode == "plan"
            and work.job.kind != "plan"
            and not self._automatic(jira, work)
        ):
            self._refer_to_planner(work)
            return "skipped"
        key = f"ask-{work.key}"
        if not self.state.completed(key):
            source_revision = ""
            if work.job.kind == "docs":
                source_revision = wiki_jobs.stamp(wiki_jobs.fetch(self, work))
            if work.repo:
                source_revision = self.source_revision(work)
            if not self._claim(work, key, "approval"):
                return "skipped"
            try:
                if self.settings.read()[1] != self.revision or jira.issue(issue.key) != issue:
                    self.state.finish(key, "blocked", detail=issue.key)
                    return "skipped"
                challenge = digest(work.key, source_revision, secrets.token_hex(16))
                command = "PAM RUN " + challenge[:32]
                message = work.request(command)
                guard_credentials(message)
                automatic = self._automatic(jira, work)
                comment_id = "0" if automatic else jira.comment(issue.key, message)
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
            if not automatic:
                return "requested"
        request = self.verify(jira, work)
        try:
            return self._dispatch(jira, work, request)
        except BudgetExceeded:
            return "deferred"

    def _retry(self, jira, work):
        key = "retry-" + work.key
        record = self.state.get_record(key)
        if not record or record.get("resolved") or time.time() < record["next_at"]:
            return None
        if record["state"] == "pending":
            if self.state.completed(record["key"]):
                # A crash or an uncertain external write must never start another attempt.
                return None
        else:
            if record["attempt"] >= self.config.runtime.retry_limit:
                return None
            self.verify(jira, work)
            record["attempt"] += 1
            record["key"] = digest(work.key, "retry", record["attempt"], record["key"])
            record["state"] = "pending"
            self.state.set_record(key, record)
        return self.process(
            jira,
            replace(
                work, key=record["key"], original_key=work.key, feedback=record.get("feedback", "")
            ),
        )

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
        rate = budget.rates[model.model] if budget and model.provider == "openai" else None
        if rate and self.state.available_microusd() < rate.cost_microusd(0, model.max_tokens):
            return "deferred"
        token = secret(model.token_env) if model.token_env else ""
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
                **({"codex_home": model.codex_home} if model.provider == "codex" else {}),
            )
            message = self._draft(work, prepared, response, token)
            self.verify(jira, work)
            writing = True
            jira.comment(issue.key, message)
        except Exception as exc:
            status = "uncertain" if writing else ("blocked" if isinstance(exc, Held) else "failed")
            self.state.finish(work.key, status, detail=f"{issue.key} / {type(exc).__name__}")
            if status == "failed" and isinstance(
                exc,
                (
                    ModelError,
                    httpx.HTTPError,
                    TimeoutError,
                    ConnectionError,
                    json.JSONDecodeError,
                    ValidationError,
                ),
            ):
                retry_key = "retry-" + (work.original_key or work.key)
                prior = self.state.get_record(retry_key) or {}
                self.state.set_record(
                    retry_key,
                    {
                        "key": work.key,
                        "state": "failed",
                        "feedback": work.feedback,
                        "attempt": 0 if prior.get("resolved") else prior.get("attempt", 0),
                        "next_at": time.time() + self.config.runtime.retry_backoff_seconds,
                    },
                )
            raise
        self.state.finish(work.key, "review", detail=issue.key)
        retry_key = "retry-" + (work.original_key or work.key)
        if retry := self.state.get_record(retry_key):
            self.state.set_record(
                retry_key, {**retry, "resolved": True, "key": work.key, "feedback": work.feedback}
            )
        self.state.set_record("ready-" + work.key, {"issue": issue.key})
        if work.job.kind == "review":
            self._review_feedback(work, prepared, response)
        if work.job.kind == "code" and "github.publish" in work.agent.permissions:
            self._publish(jira, work)
        elif work.job.kind in {"article", "research"}:
            self._human_review(work)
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
            grant = self.state.get_record(self._grant_key(work)) or {}
            selected = list(grant.get("files") or repo.files)
            receipt = self.receipt(work)
            if work.job.kind == "review":
                candidates = [
                    self.receipt(work, label.removeprefix("pam-after-"))
                    for label in work.issue.labels
                    if label.startswith("pam-after-")
                ]
                receipt = next((item for item in candidates if item), receipt)
            if receipt:
                selected = sorted(set(selected) | set(receipt.get("files", [])))
            base, files = read_snapshot(
                self.http,
                token=secret(repo.token_env),
                repo=repo.slug,
                base=repo.base,
                files=tuple(selected),
                allowed_paths=tuple(repo.paths),
                max_files=repo.max_files,
                max_source_bytes=repo.max_source_bytes,
                **(
                    {"revision": request.revision}
                    if self.receipt(work) or work.job.kind == "review"
                    else {}
                ),
            )
            if request.revision != base:
                raise Held("Source revision changed. Request a fresh review.")
            if self.source_revision(work) != base:
                raise Held("Source revision changed")
            self.verify(jira, work)
        page = None
        if work.job.kind == "docs":
            page = wiki_jobs.fetch(self, work)
            if request.revision != wiki_jobs.stamp(page):
                raise Held("Page changed. Review it and request a new run.")
            files = {"Confluence page text": wiki_jobs.readable(page, token)}
            self.verify(jira, work)
        instructions, content = prompts(self.config, work, files)
        if work.job.kind == "review" and receipt:
            proposal = self.state.proposal(receipt["work"])
            if proposal:
                change = json.loads(proposal)
                data = json.loads(content)
                data["proposed_changes"] = {
                    path: {"before": change.get("before", {}).get(path), "after": text}
                    for path, text in change["changes"].items()
                }
                content = json.dumps(data, ensure_ascii=False)
        if work.job.kind == "plan" and work.project.repositories:
            data = json.loads(content)
            data["repository_files"] = {
                alias: source_files(
                    self.http,
                    token=secret(repo.token_env),
                    repo=repo.slug,
                    base=repo.base,
                    allowed_paths=tuple(repo.paths),
                )
                for alias, repo in work.project.repositories.items()
            }
            content = json.dumps(data, ensure_ascii=False)
        check_text(instructions, token)
        guard_credentials(instructions, content)
        return Prepared(instructions, content, base, files, page)

    def _draft(self, work: Work, prepared: Prepared, response: str, token: str) -> str:
        issue = work.issue
        files = prepared.files
        guard_credentials(response)
        kind = work.job.kind
        if kind == "docs":
            return wiki_jobs.propose(self, work, prepared.wiki, response, token)
        if kind == "code":
            output = json.loads(response)
            changes = output.get("changes") if type(output) is dict else None
            if not isinstance(changes, dict) or not changes:
                raise Held("Empty or invalid change proposal")
            check_paths(tuple(changes), tuple(work.repo.paths))
            unknown = set(changes) - files.keys()
            if unknown:
                if not work.repo.allow_new_files:
                    raise Held("New files are disabled for this repository")
                _, _, existing = GitHubClient(
                    self.http, secret(work.repo.token_env)
                ).snapshot_commit(work.repo.slug, prepared.base, tuple(sorted(unknown)))
                if existing:
                    raise Held("Existing source files must be selected before editing")
            for path, text in changes.items():
                check_text(text, token)
                if not text.strip() or files.get(path) == text:
                    raise Held("Empty or unchanged replacement")
            payload = {
                "project": work.project_id,
                "agent": work.agent_id,
                "issue": issue.key,
                "base": prepared.base,
                "changes": changes,
                "before": {path: files.get(path) for path in changes},
            }
            self.state.save_proposal(work.key, json.dumps(payload, ensure_ascii=False))
            return f"Prepared changes to {len(changes)} file(s). " + (
                "PAM will publish the authorized work as a pull request."
                if "github.publish" in work.agent.permissions
                else f"Read the proposal with pam show {work.key}."
            )
        check_text(response, token)
        if kind == "review":
            review = json.loads(response)
            if (
                not isinstance(review, dict)
                or review.get("verdict") not in {"approved", "changes_requested"}
                or not isinstance(review.get("findings"), str)
                or not review["findings"].strip()
            ):
                raise Held("Review requires a verdict and specific findings")
            payload = json.dumps({"review": response}, ensure_ascii=False)
            self.state.save_proposal(work.key, payload)
            if work.project.share_reviews:
                return f"{work.job_id} review of the requested revision\n\n{response}"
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

    def _refer_to_planner(self, work):
        planner = work.project.planner_agent
        if not planner:
            raise Held("Project needs a coordinator before routing unplanned work")
        op = "unplanned-" + work.key
        if not self.state.claim(op, work.project_id, planner, "approval", "local"):
            return
        try:
            client = self.client(work.project_id, planner)
            client.assign(work.issue.key, self.config.agents[planner].account_id)
            client.comment(
                work.issue.key,
                "This item needs inclusion in an approved plan. The project coordinator will scope and prioritize it.",
            )
        except Exception:
            self.state.finish(op, "uncertain", detail=work.issue.key)
            raise
        self.state.finish(op, "succeeded", detail=work.issue.key)

    def _human_review(self, work, url=None):
        planner = work.project.planner_agent
        if not planner:
            return None
        key = "human-review-" + digest(work.project_id, work.issue.key)
        receipt = self.state.get_record(key)
        if receipt:
            return receipt["issue"]
        if not self.state.claim(key, work.project_id, planner, "approval", "local"):
            return None
        try:
            client = self.client(work.project_id, planner)
            target = url or (
                f"{work.project.site_url}/browse/{work.issue.key}"
                if work.project.site_url
                else work.issue.key
            )
            summary = f"Review {work.issue.key}: {work.issue.summary}"[:255]
            description = f"Review the completed output for {work.issue.key}.\n{target}\nGive feedback on the originating task. Merging and publication remain your decision."
            review = client.create_task(
                work.project.space,
                work.issue.parent,
                work.project.task_type_id,
                summary,
                description,
                work.project.reviewer_id,
                labels=("pam-review",),
            )
            self.state.set_record(key, {"issue": review, "source": work.issue.key})
        except Exception:
            self.state.finish(key, "uncertain", detail=work.issue.key)
            raise
        self.state.finish(key, "succeeded", detail=review)
        return review

    def _assign_pr(self, work, receipt):
        if not work.project.github_reviewer:
            return
        op = "assign-pr-" + digest(work.project_id, work.issue.key)
        if not self.state.claim(op, work.project_id, work.agent_id, "approval", "local"):
            return
        try:
            Publisher(self.http, secret(work.repo.publisher_env)).assign(
                work.repo.slug, receipt["number"], work.project.github_reviewer
            )
        except Exception:
            self.state.finish(op, "uncertain", detail=work.issue.key)
            raise
        self.state.finish(op, "succeeded", detail=receipt["url"])

    def _review_feedback(self, work, prepared, response):
        try:
            result = json.loads(response)
        except ValueError:
            result = {}
        if isinstance(result, dict) and result.get("verdict") in {"approved", "changes_requested"}:
            findings = result.get("findings")
            if not isinstance(findings, str) or not findings.strip():
                raise Held("Review findings required")
            for label in work.issue.labels:
                if label.startswith("pam-after-"):
                    target = label.removeprefix("pam-after-")
                    receipt = self.receipt(work, target)
                    if receipt and receipt["head"] == prepared.base:
                        self.state.set_record(
                            "feedback-" + self._receipt_key(work, target),
                            {
                                "head": prepared.base,
                                "verdict": result["verdict"],
                                "findings": findings,
                                "review": work.key,
                                "review_issue": work.issue.key,
                            },
                        )
            self.state.set_record(
                "reviewed-" + (work.original_key or work.key), {"head": prepared.base}
            )

    def _next_revision(self, jira, work):
        if not work.repo:
            return None
        if work.job.kind == "code":
            receipt = self.receipt(work)
            feedback = self.state.get_record("feedback-" + self._receipt_key(work))
            if not receipt or not feedback or feedback["head"] != receipt["head"]:
                return None
            if feedback["verdict"] != "changes_requested":
                return None
            revision = digest(work.key, feedback)
            if self.state.completed(revision):
                return None
            return self.process(
                jira,
                replace(work, key=revision, original_key=work.key, feedback=feedback["findings"]),
            )
        head = self.source_revision(work)
        review = self.state.get_record("reviewed-" + work.key)
        if not review or review["head"] == head:
            return None
        revision = digest(work.key, head)
        if self.state.completed(revision):
            return None
        return self.process(jira, replace(work, key=revision, original_key=work.key))

    def _check_ci(self, jira, work, receipt):
        api = GitHubClient(self.http, secret(work.repo.token_env))
        result = api.checks(work.repo.slug, receipt["head"])
        key = "checks-" + digest(work.project_id, work.issue.key)
        if self.state.get_record(key) == result:
            return
        self.state.set_record(key, result)
        jira.comment(
            work.issue.key,
            f"GitHub checks for {receipt['head'][:12]}: {result['state']}. {receipt['url']}",
        )

    def _publish(self, jira, work):
        if "github.publish" not in work.agent.permissions or not work.repo:
            raise Held("Agent cannot publish")
        op = "publish-" + work.key
        if self.state.completed(op):
            receipt = self.receipt(work)
            if receipt:
                self.verify(jira, work)
                self._assign_pr(work, receipt)
                self._human_review(work, receipt["url"])
                self._check_ci(jira, work, receipt)
            return "skipped"
        payload = self.state.proposal(work.key)
        if not payload or not self.state.get_record("ready-" + work.key):
            return "skipped"
        proposal = json.loads(payload)
        if "changes" not in proposal:
            return "skipped"
        self.verify(jira, work)
        repo = work.repo
        if self.source_revision(work) != proposal["base"]:
            raise Held("Source revision changed before publication")
        previous = self.receipt(work)
        branch = (
            previous["branch"]
            if previous
            else f"pam/task-{work.issue.key.rsplit('-', 1)[-1]}-{digest(work.project_id, work.issue.key)[:20]}"
        )
        publisher = Publisher(self.http, secret(repo.publisher_env))
        if not self._claim(work, op, "publish"):
            return "skipped"
        try:
            self.verify(jira, work)
            title = f"{work.issue.key}: {work.issue.summary}"[:160]
            if previous:
                url, head = publisher.update(
                    repo.slug,
                    repo.base,
                    proposal["base"],
                    branch,
                    previous["number"],
                    title,
                    proposal["changes"],
                    tuple(repo.paths),
                )
            else:
                url = publisher.publish(
                    repo.slug,
                    repo.base,
                    proposal["base"],
                    branch,
                    title,
                    "Ready for human review. Local project tests were not run.",
                    proposal["changes"],
                    tuple(repo.paths),
                )
                ref = publisher._api.request(f"{repo.slug}/git/ref/heads/{branch}")
                head = ref["object"]["sha"]
            receipt = {
                "repository": repo.slug,
                "base_branch": repo.base,
                "branch": branch,
                "head": head,
                "number": int(url.rsplit("/", 1)[-1]),
                "url": url,
                "work": work.key,
                "agent": work.agent_id,
                "files": sorted(set((previous or {}).get("files", [])) | set(proposal["changes"])),
            }
            self.state.set_record(self._receipt_key(work), receipt)
        except Exception:
            self.state.finish(op, "uncertain", detail=work.issue.key)
            raise
        self.state.finish(op, "succeeded", detail=url)
        self._assign_pr(work, receipt)
        self._human_review(work, receipt["url"])
        jira.comment(work.issue.key, f"Pull request ready for review: {url}")
        return "dispatched"

    def _plan_command(self, work: Work, payload: str) -> str:
        return "PAM PLAN " + digest(self.approval(work.key).command, payload)[:32]

    def _plan_sprint(self, jira, work, command):
        project = work.project
        if not project.require_sprint:
            return None
        boards = jira.scrum_boards(project.space)
        choices = {board["id"] for board in boards}
        board = project.sprint_board_id
        if board is None and len(choices) == 1:
            board = next(iter(choices))
        if board not in choices:
            raise Held("Select this project's Scrum board in setup before executing the plan")
        active = jira.active_sprints(board)
        if len(active) == 1:
            return active[0]["id"]
        if active:
            raise Held("The coordinator needs one active sprint on the configured board")
        if not project.sprint_auto_start:
            raise Held("Start a sprint or enable coordinator sprint creation in project settings")
        key = "sprint-" + work.key
        record = self.state.get_record(key)
        if not record:
            if not self._claim(work, key + "-create", "approval"):
                raise Held("Sprint creation needs reconciliation before continuing")
            try:
                self.verify(jira, work, command)
                created = jira.create_sprint(board, f"{project.name} sprint"[:200])
                record = {"id": created["id"], "board": board}
                self.state.set_record(key, record)
            except Exception:
                self.state.finish(key + "-create", "uncertain", detail=work.issue.key)
                raise
            self.state.finish(key + "-create", "succeeded", detail=str(record["id"]))
        if record["board"] != board:
            raise Held("The configured sprint board changed")
        current = jira.sprint(record["id"])
        if current["state"] == "active":
            return current["id"]
        if current["state"] != "future":
            raise Held("The plan's sprint was closed before work could be assigned")
        if not self._claim(work, key + "-start", "approval"):
            raise Held("Sprint start needs reconciliation before continuing")
        try:
            self.verify(jira, work, command)
            jira.start_sprint(record["id"], project.sprint_duration_days)
        except Exception:
            self.state.finish(key + "-start", "uncertain", detail=work.issue.key)
            raise
        self.state.finish(key + "-start", "succeeded", detail=str(record["id"]))
        return record["id"]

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
        sprint = self._plan_sprint(jira, work, command)
        if not self._claim(work, key, "approval"):
            return "skipped"
        created = []
        try:
            for step in plan.tasks:
                self.verify(jira, work, command)
                labels = [
                    *([work.project.opt_in_label] if work.project.opt_in_label else []),
                    f"pam-job-{step.job}",
                    *(f"pam-after-{created[i - 1]}" for i in step.depends_on),
                ]
                if step.repository:
                    labels.append(f"pam-repo-{step.repository}")
                if step.wiki_page:
                    labels.append(f"pam-page-{step.wiki_page}")
                    if step.edit:
                        labels.append("pam-edit")
                created.append(
                    jira.create_task(
                        work.project.space,
                        work.issue.key,
                        work.project.task_type_id,
                        step.title,
                        step.description,
                        self.config.agents[step.agent].account_id,
                        labels=tuple(labels),
                        **({"sprint_id": sprint} if sprint is not None else {}),
                    )
                )
                if work.project.approval_mode == "plan":
                    child = jira.issue(created[-1])
                    # Backlog children may not yet be in an active sprint.
                    scoped_project = work.project.model_copy(update={"require_sprint": False})
                    scoped_config = self.config.model_copy(deep=True)
                    scoped_config.projects[work.project_id] = scoped_project
                    child_work = route(
                        scoped_config,
                        work.project_id,
                        step.agent,
                        replace(child, status=work.project.status),
                    )
                    self.state.set_record(
                        self._grant_key(child_work),
                        {
                            "scope": self._task_scope(child_work),
                            "parent": work.issue.key,
                            "parent_scope": digest(
                                work.issue.summary,
                                work.issue.description,
                                work.issue.assignee,
                                work.issue.labels,
                            ),
                            "command": command,
                            "files": step.files,
                        },
                    )
            self.verify(jira, work, command)
            destination = f" in sprint {sprint}" if sprint is not None else " in the backlog"
            jira.comment(
                work.issue.key, f"Created approved tasks{destination}: " + ", ".join(created)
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
                    work = None
                    hold_key = "held-" + digest(project_id, issue.key)
                    try:
                        work = route(self.config, project_id, agent_id, issue)
                        outcome = self.process(jira, work)
                        if outcome in {"dispatched", "requested"} and self.state.get_record(
                            hold_key
                        ):
                            self.state.set_record(hold_key, {})
                    except Held:
                        outcome = "skipped"
                        if work:
                            held = self.state.get_record(hold_key) or {}
                            self.state.set_record(
                                hold_key,
                                {
                                    "status": "blocked",
                                    "job": work.job_id,
                                    "since": held.get("since", time.time()),
                                },
                            )
                    except (ValueError, RuntimeError, TypeError, KeyError, OSError):
                        outcome = "failed"
                        if work:
                            held = self.state.get_record(hold_key) or {}
                            self.state.set_record(
                                hold_key,
                                {
                                    "status": "failed",
                                    "job": work.job_id,
                                    "since": held.get("since", time.time()),
                                },
                            )
                    counts[outcome] += 1
        return {"ok": not counts["failed"], **counts}
