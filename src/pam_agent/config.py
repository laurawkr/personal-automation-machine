"""Validate the same private configuration for batch runs and the settings editor."""

import fcntl
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .github import GitHubError, check_target
from .source import SourceError, check_files

Alias = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]
Identity = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
Name = Annotated[str, StringConstraints(min_length=1, max_length=100)]
Prompt = Annotated[str, StringConstraints(min_length=1, max_length=6000)]
MAX_CONFIG = 256 * 1024


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class TokenRates(Schema):
    input_cents_per_million: int = Field(gt=0, le=1_000_000)
    output_cents_per_million: int = Field(gt=0, le=1_000_000)

    def cost_microusd(self, inputs: int, outputs: int) -> int:
        # Round up once per request to avoid losing fractional cents across small jobs.
        units = inputs * self.input_cents_per_million + outputs * self.output_cents_per_million
        return (units + 99) // 100


class Budget(Schema):
    monthly_usd: int = Field(gt=0, le=1_000_000)
    other_usd: int = Field(default=0, ge=0)
    pipeline_usd: int = Field(ge=0)
    rates: dict[str, TokenRates] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def allocation(self) -> Self:
        if self.pipeline_usd + self.other_usd > self.monthly_usd:
            raise ValueError("Combined allocations exceed the monthly budget")
        return self


class Model(Schema):
    provider: Literal["openai", "anthropic", "codex"]
    model: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,119}$")]
    token_env: str | None = Field(default=None, pattern=r"^PAM_(OPENAI|ANTHROPIC)_[A-Z0-9_]+$")
    codex_home: str | None = Field(default=None, max_length=512)
    max_tokens: int = Field(default=2048, ge=64, le=65536)

    @model_validator(mode="after")
    def scoped_secret(self) -> Self:
        if self.provider == "codex":
            if self.token_env is not None:
                raise ValueError("Codex uses its own signed-in account, without an API credential reference")
        elif not self.token_env or not self.token_env.startswith(f"PAM_{self.provider.upper()}_"):
            raise ValueError("Credential reference has the wrong provider")
        elif self.codex_home is not None:
            raise ValueError("The Codex account directory applies only to Codex models")
        return self


class Job(Schema):
    kind: Literal["article", "research", "plan", "code", "review", "docs"]
    instructions: Prompt
    model: Alias | None = None
    enabled: bool = True


class Agent(Schema):
    name: Name
    account_id: Identity
    token_env: str = Field(pattern=r"^PAM_JIRA_[A-Z0-9_]+$")
    instructions: Prompt
    enabled: bool = True
    model: Alias | None = None
    daily_limit: int = Field(default=10, ge=1, le=200)
    jobs: dict[Alias, Job] = Field(min_length=1, max_length=32)
    permissions: list[Literal["github.publish"]] = Field(default_factory=list)
    confluence_token_env: str | None = Field(default=None, pattern=r"^PAM_CONFLUENCE_[A-Z0-9_]+$")


class Repository(Schema):
    slug: str
    base: str
    paths: list[str] = Field(min_length=1, max_length=128)
    files: list[str] = Field(default_factory=list, max_length=1000)
    max_files: int = Field(default=1000, ge=1, le=1000)
    max_source_bytes: int = Field(default=1048576, ge=1024, le=16 * 1048576)
    token_env: str = Field(pattern=r"^PAM_GITHUB_READ_[A-Z0-9_]+$")
    publisher_env: str = Field(pattern=r"^PAM_GITHUB_WRITE_[A-Z0-9_]+$")
    allow_new_files: bool = False

    @model_validator(mode="after")
    def scope(self) -> Self:
        try:
            check_target(self.slug, self.base)
            check_files(tuple(self.files), tuple(self.paths))
        except (GitHubError, SourceError):
            raise ValueError("Invalid repository scope") from None
        return self


class Meeting(Schema):
    agent: Alias
    job: Alias = "briefing"
    issue: str = Field(default="AUTO", pattern=r"^(AUTO|[A-Z][A-Z0-9_]*-[1-9][0-9]*)$")
    title: Name = "Project review"
    schedule: str = "daily 21:00"
    timezone: str = "UTC"
    replies: bool = True
    reply_hours: int = Field(default=3, ge=1, le=24)
    repositories: list[Alias] = Field(default_factory=list)
    token_env: str | None = Field(default=None, pattern=r"^PAM_[A-Z0-9_]+$")

    @model_validator(mode="after")
    def calendar(self) -> Self:
        if self.schedule != "off" and not re.fullmatch(
            r"(daily|weekdays|monday|tuesday|wednesday|thursday|friday|saturday|sunday|monthly) "
            r"([01][0-9]|2[0-3]):[0-5][0-9]", self.schedule
        ):
            raise ValueError("Use a cadence and HH:MM, or off")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Unknown meeting timezone") from None
        return self


class Project(Schema):
    name: Name
    cloud_id: str = Field(pattern=r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")
    space: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    reviewer_id: Identity
    github_reviewer: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
    agents: list[Alias] = Field(min_length=1, max_length=25)
    status: Name = Field(pattern=r"^[\w .,:&'()/+-]+$")
    done_status: Name = "Done"
    task_type_id: str = Field(pattern=r"^[0-9]{1,16}$")
    repositories: dict[Alias, Repository] = Field(default_factory=dict, max_length=25)
    site_url: str | None = None
    opt_in_label: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_-]*$")
    require_sprint: bool = False
    sprint_field: str | None = Field(default=None, pattern=r"^customfield_[0-9]{1,16}$")
    sprint_board_id: int | None = Field(default=None, gt=0)
    sprint_duration_days: int = Field(default=14, ge=1, le=90)
    sprint_auto_start: bool = False
    approval_mode: Literal["task", "plan"] = "task"
    share_reviews: bool = False
    planner_agent: Alias | None = None
    blocked_status: Name = "Blocked"
    escalation_hours: int = Field(default=24, ge=1, le=720)
    meeting: Meeting | None = None
    wiki_space_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,18}$")
    wiki_pages: dict[Alias, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def integrations(self) -> Self:
        if self.site_url:
            site = urlsplit(self.site_url)
            if (site.scheme != "https" or not site.hostname or site.username or site.password
                    or site.path not in ("", "/") or site.query or site.fragment):
                raise ValueError("Use an HTTPS site origin without credentials or a path")
        if bool(self.wiki_pages) != bool(self.wiki_space_id):
            raise ValueError("Confluence pages require their space ID")
        if (any(not re.fullmatch(r"[1-9][0-9]{0,18}", page) for page in self.wiki_pages.values())
                or len(set(self.wiki_pages.values())) != len(self.wiki_pages)):
            raise ValueError("Use unique numeric Confluence page IDs")
        if self.require_sprint and not self.sprint_field:
            raise ValueError("Sprint routing requires a sprint field")
        if self.sprint_auto_start and not self.require_sprint:
            raise ValueError("Automatic sprint starts require sprint routing")
        if self.meeting and self.meeting.issue != "AUTO" and not self.meeting.issue.startswith(self.space + "-"):
            raise ValueError("The meeting must belong to its project")
        return self


class Runtime(Schema):
    state_dir: str = Field(min_length=1, max_length=512)
    dispatch: bool = False
    retention_days: int = Field(default=14, ge=1, le=90)
    min_free_mb: int = Field(default=512, ge=128, le=10_000_000)
    max_concurrent: int = Field(default=1, ge=1, le=8)
    max_items: int = Field(default=5, ge=1, le=20)
    retry_limit: int = Field(default=2, ge=0, le=2)
    retry_backoff_seconds: int = Field(default=300, ge=30, le=86400)


class Config(Schema):
    version: Literal[1]
    default_model: Alias
    runtime: Runtime
    budget: Budget | None = None
    models: dict[Alias, Model] = Field(min_length=1, max_length=64)
    agents: dict[Alias, Agent] = Field(min_length=1, max_length=50)
    projects: dict[Alias, Project] = Field(min_length=1, max_length=50)

    def resolve(self, agent: str, job: str) -> str:
        a = self.agents[agent]
        return a.jobs[job].model or a.model or self.default_model

    @model_validator(mode="after")
    def links(self) -> Self:
        if self.budget and any(
            model.provider != "codex" and (model.provider != "openai" or model.model not in self.budget.rates)
            for model in self.models.values()
        ):
            raise ValueError("Budgeting requires an OpenAI rate for every configured API model")
        refs = {self.default_model}
        accounts = set()
        tokens = set()
        for agent in self.agents.values():
            accounts.add(agent.account_id)
            tokens.add(agent.token_env)
            refs.add(agent.model)
            refs.update(job.model for job in agent.jobs.values())
            if {"approval", "publish"} & agent.jobs.keys():
                raise ValueError("Reserved job identifier")
        if len(accounts) != len(self.agents) or len(tokens) != len(self.agents):
            raise ValueError("Each agent needs a distinct Jira identity and credential reference")
        if refs - {None} - self.models.keys():
            raise ValueError("Unknown model alias")
        spaces = set()
        if sum(len(p.agents) for p in self.projects.values()) > 50:
            raise ValueError("Limit one controller to 50 project-agent assignments")
        for p in self.projects.values():
            if p.status == p.done_status:
                raise ValueError("Intake and completion statuses must differ")
            if p.reviewer_id in accounts:
                raise ValueError("An agent cannot be the reviewer")
            if len(set(p.agents)) != len(p.agents) or set(p.agents) - self.agents.keys():
                raise ValueError("Invalid project roster")
            if p.planner_agent is not None and p.planner_agent not in p.agents:
                raise ValueError("The coordinator must belong to its project")
            if p.meeting:
                if p.meeting.agent not in p.agents:
                    raise ValueError("The meeting agent must belong to its project")
                if set(p.meeting.repositories) - p.repositories.keys():
                    raise ValueError("Unknown repository in the meeting feed")
                meeting_agent = self.agents[p.meeting.agent]
                if p.meeting.job not in meeting_agent.jobs:
                    raise ValueError("The meeting job must exist on its agent")
            if (p.cloud_id, p.space) in spaces:
                raise ValueError("Duplicate project routing")
            spaces.add((p.cloud_id, p.space))
        return self


class UniqueLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("YAML aliases are disabled")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value) or any(type(k) is not str for k in mapping):
            raise ValueError("Configuration keys must be unique strings")
        return mapping


class Conflict(RuntimeError):
    pass


class Settings:
    def __init__(self, path: Path):
        self.path = Path(os.path.abspath(path))
        if self.path.resolve() != self.path:
            raise ValueError("Use a direct configuration path")

    def read(self) -> tuple[Config, str]:
        meta = self.path.parent.stat()
        if meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
            raise ValueError("Settings directory must be owner-only")
        with open(self.path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise ValueError("Use an owner-only, single-link configuration file")
            raw = stream.read(MAX_CONFIG + 1)
        if len(raw) > MAX_CONFIG:
            raise ValueError("Configuration is too large")
        try:
            parsed = yaml.load(raw, Loader=UniqueLoader)
        except (yaml.YAMLError, RecursionError):
            raise ValueError("Invalid YAML configuration") from None
        return Config.model_validate(parsed), hashlib.sha256(raw).hexdigest()

    def update(self, candidate: Config, revision: str, *, save: bool) -> tuple[Config, str]:
        directory = self.path.parent
        meta = directory.stat()
        if meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
            raise ValueError("Settings directory must be owner-only")
        lock = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current, actual = self.read()
            if actual != revision:
                raise Conflict("Reload settings before saving")
            if candidate.runtime.state_dir != current.runtime.state_dir:
                raise ValueError("Move the journal through an explicit migration before changing its directory")
            raw = yaml.safe_dump(candidate.model_dump(), sort_keys=False, allow_unicode=True).encode()
            if len(raw) > MAX_CONFIG:
                raise ValueError("Configuration is too large")
            if not save:
                return candidate, actual
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
                try:
                    tmp.write(raw)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.replace(tmp.name, self.path)
                    os.fsync(lock)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            return candidate, hashlib.sha256(raw).hexdigest()
        finally:
            os.close(lock)
