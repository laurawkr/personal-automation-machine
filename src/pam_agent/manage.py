"""Installation migration, private credentials and the persistent application process."""

import contextlib
import datetime as dt
import fcntl
import getpass
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import yaml

from .config import Config, Settings
from .controller import Controller, journal


class SetupError(RuntimeError):
    """A setup diagnostic safe to show without credential or remote response data."""


def hidden_secret(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt).strip()
        except getpass.GetPassWarning:
            raise SetupError(
                "Use an interactive terminal for hidden credential prompts; no key was read"
            ) from None
        except EOFError:
            raise SetupError(
                "Credential input ended; run pam connect again in an interactive terminal"
            ) from None


def private_read(path: Path) -> bytes:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or path.is_symlink()
        or info.st_nlink != 1
    ):
        raise ValueError("Expected a private file owned by this account")
    return path.read_bytes()


def save(path: Path, value: bytes) -> None:
    if path.exists() or path.is_symlink():
        private_read(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def load_credentials(settings: Settings) -> None:
    path = settings.path.parent / "secrets.json"
    if not path.exists():
        return
    values = json.loads(private_read(path))
    for name, value in values.items():
        if not re.fullmatch(r"PAM_[A-Z0-9_]+", name) or not isinstance(value, str):
            raise ValueError("Invalid credential file")
        os.environ[name] = value


def active_models(config: Config) -> set[str]:
    aliases = {
        config.resolve(aid, jid)
        for project in config.projects.values()
        for aid in project.agents
        if config.agents[aid].enabled
        for jid, job in config.agents[aid].jobs.items()
        if job.enabled
    }
    for project in config.projects.values():
        if (
            project.meeting
            and project.meeting.replies
            and config.agents[project.meeting.agent].enabled
        ):
            aliases.add(config.resolve(project.meeting.agent, project.meeting.job))
    return aliases


def required_credentials(config: Config) -> dict[str, str]:
    """Describe the configured credential references without reading their values."""
    refs = {
        config.models[alias].token_env: "model provider"
        for alias in active_models(config)
        if config.models[alias].token_env
    }
    for agent in config.agents.values():
        if agent.enabled:
            refs[agent.token_env] = agent.name + " Jira"
            if agent.confluence_token_env:
                refs[agent.confluence_token_env] = agent.name + " Confluence"
    for project in config.projects.values():
        writers = [
            config.agents[a].name
            for a in project.agents
            if config.agents[a].enabled and "github.publish" in config.agents[a].permissions
        ]
        for repository in project.repositories.values():
            refs[repository.token_env] = repository.slug + " source read"
            if writers:
                refs[repository.publisher_env] = (
                    repository.slug + " publishing for " + ", ".join(writers)
                )
        if project.meeting and project.meeting.token_env:
            refs[project.meeting.token_env] = project.name + " PR feed read"
    return refs


def connect(settings: Settings) -> None:
    """Prompt once for missing configured credentials without printing their values."""
    config, _ = settings.read()
    path = settings.path.parent / "secrets.json"
    values = json.loads(private_read(path)) if path.exists() else {}
    refs = required_credentials(config)
    for name, label in refs.items():
        if values.get(name):
            print(label + " credential retained")
            continue
        value = hidden_secret(label + " token (blank to defer) > ")
        if value:
            if not re.fullmatch(r"[!-~]{1,4096}", value):
                raise ValueError("Invalid token")
            values[name] = value
    for name in ("PAM_ADMIN_TOKEN", "PAM_SCHEDULER_TOKEN"):
        values.setdefault(name, secrets.token_urlsafe(36))
    save(path, json.dumps(values, indent=2).encode())
    print("Credentials saved. Values were not sent to a model or printed.")
    if sys.stdin.isatty():
        configure_github(settings, values)
        configure_sprints(settings, values)
        configure_confluence(settings, values)


def configure_github(settings: Settings, values: dict[str, str]) -> None:
    """Verify source and CI read scopes, retaining a working credential."""
    from .github import GitHubClient, GitHubError

    config, _ = settings.read()
    with httpx.Client(trust_env=False, timeout=30) as http:
        for project in config.projects.values():
            for repository in project.repositories.values():
                token = values.get(repository.token_env)
                if not token:
                    raise SetupError(
                        "Run pam connect to supply the source read credential for "
                        + repository.slug
                    )
                for attempt in range(3):
                    client = GitHubClient(http, token)
                    try:
                        revision = client.revision(repository.slug, repository.base)
                        client.checks(repository.slug, revision)
                        if values.get(repository.token_env) != token:
                            values[repository.token_env] = token
                            save(
                                settings.path.parent / "secrets.json",
                                json.dumps(values, indent=2).encode(),
                            )
                        print(
                            repository.slug
                            + " source and CI read access verified. No GitHub writes were made."
                        )
                        break
                    except GitHubError as error:
                        if not re.search(r"\((401|403)\)", str(error)) or attempt == 2:
                            raise
                        print(
                            "GitHub denied source or CI access. The repository read token needs Contents: read, "
                            "Checks: read and Commit statuses: read for " + repository.slug + "."
                        )
                        replacement = hidden_secret(
                            "Replacement GitHub read token (blank to stop) > "
                        )
                        if not replacement:
                            raise
                        token = replacement


def configure_sprints(settings: Settings, values: dict[str, str]) -> None:
    """Choose a visible Scrum board without starting a sprint during setup."""
    from .jira import JiraClient, JiraError

    config, revision = settings.read()
    changed = False
    with httpx.Client(trust_env=False, timeout=30) as http:
        for project in config.projects.values():
            if not project.require_sprint:
                continue
            if not project.planner_agent:
                raise ValueError("Choose a project coordinator before connecting sprint management")
            agent = config.agents[project.planner_agent]
            token = values.get(agent.token_env)
            if not token:
                raise ValueError(
                    "Connect the coordinator's Jira credential before selecting its Scrum board"
                )

            def scoped_read(operation, project=project, agent=agent):
                nonlocal token
                for attempt in range(3):
                    jira = JiraClient(
                        http,
                        project.cloud_id,
                        token,
                        agent.account_id,
                        sprint_field=project.sprint_field,
                    )
                    try:
                        jira.verify_identity()
                        result = operation(jira)
                        if values.get(agent.token_env) != token:
                            values[agent.token_env] = token
                            save(
                                settings.path.parent / "secrets.json",
                                json.dumps(values, indent=2).encode(),
                            )
                        return result
                    except JiraError as error:
                        if not re.search(r"HTTP (401|403)\b", str(error)) or attempt == 2:
                            raise
                        print(
                            "Jira denied sprint access. Retain read:jira-user, read:jira-work and write:jira-work; "
                            "add read:board-scope:jira-software, read:project:jira, "
                            "read:sprint:jira-software and write:sprint:jira-software. "
                            "The coordinator also needs Manage Sprints in Jira."
                        )
                        replacement = hidden_secret(
                            agent.name + " replacement Jira token (blank to stop) > "
                        )
                        if not replacement:
                            raise
                        token = replacement
                raise RuntimeError("Could not verify sprint access")

            boards = scoped_read(lambda jira, project=project: jira.scrum_boards(project.space))
            if project.sprint_board_id in {board["id"] for board in boards}:
                scoped_read(
                    lambda jira, project=project: jira.active_sprints(project.sprint_board_id)
                )
                print(project.name + " Scrum board retained")
                continue
            if not boards:
                raise ValueError("No Scrum board is visible to the coordinator for " + project.name)
            if len(boards) == 1:
                board = boards[0]
            else:
                for index, board in enumerate(boards, 1):
                    print(f"{index}. {board.get('name', 'Scrum board')} ({board['id']})")
                selection = input(f"Choose the Scrum board for {project.name} > ").strip()
                if not selection.isdecimal() or not 1 <= int(selection) <= len(boards):
                    raise ValueError("Choose one of the listed Scrum boards")
                board = boards[int(selection) - 1]
            scoped_read(lambda jira, board=board: jira.active_sprints(board["id"]))
            project.sprint_board_id = board["id"]
            changed = True
            print(project.name + " Scrum board selected. No sprint was created or started.")
    if changed:
        settings.update(Config.model_validate(config.model_dump()), revision, save=True)


def configure_confluence(settings: Settings, values: dict[str, str]) -> None:
    """Discover a selected Confluence space through the existing page integration."""
    from .confluence import Confluence

    config, revision = settings.read()

    def pages(api, endpoint, params):
        result = []
        seen = set()
        while True:
            data = api._request("GET", endpoint, params=params)
            result.extend(data.get("results", []))
            next_link = data.get("_links", {}).get("next")
            if not next_link:
                return result
            cursor = parse_qs(urlsplit(next_link).query).get("cursor", [None])[0]
            if not cursor or cursor in seen:
                raise ValueError("Confluence pagination could not be verified")
            seen.add(cursor)
            params = dict(params, cursor=cursor)

    changed = False
    for project in config.projects.values():
        if input(f"Configure Confluence for {project.name}? [y/N] ").strip().lower() != "y":
            continue
        members = [aid for aid in project.agents if config.agents[aid].enabled]
        if not members:
            print("Enable an agent in this project before connecting Confluence.")
            continue
        print(
            "Confluence tokens need read:content-details:confluence, read:space:confluence, "
            "read:page:confluence and write:page:confluence."
        )
        with httpx.Client(trust_env=False, timeout=30) as http:
            clients = {}
            for aid in members:
                agent = config.agents[aid]
                ref = agent.confluence_token_env or "PAM_CONFLUENCE_" + aid.upper().replace(
                    "-", "_"
                )
                value = values.get(ref) or hidden_secret(agent.name + " Confluence token > ")
                api = Confluence(http, project.cloud_id, value, agent.account_id)
                api.verify_identity()
                clients[aid] = api
                values[ref] = value
                agent.confluence_token_env = ref
            first = clients[members[0]]
            spaces = pages(first, "api/v2/spaces", {"limit": 100})
            if not spaces:
                raise ValueError("No Confluence spaces are visible to the selected account")
            for index, space in enumerate(spaces, 1):
                print(f"{index}. {space.get('name', 'Untitled')} ({space['id']})")
            selection = input("Choose a space number > ").strip()
            if not selection.isdecimal() or not 1 <= int(selection) <= len(spaces):
                raise ValueError("Choose one of the listed Confluence spaces")
            space = spaces[int(selection) - 1]
            rows = pages(
                first,
                "api/v2/pages",
                {"space-id": str(space["id"]), "status": "current", "limit": 100},
            )
            aliases = {}
            for row in rows:
                identifier = str(row["id"])
                if not re.fullmatch(r"[1-9][0-9]{0,18}", identifier):
                    raise ValueError("Invalid Confluence page identifier")
                aliases["page-" + identifier] = identifier
            if not aliases:
                raise ValueError("The selected space has no published pages yet")
            project.wiki_space_id = str(space["id"])
            project.wiki_pages = aliases
            for aid in members:
                agent = config.agents[aid]
                from .config import Job

                agent.jobs.setdefault(
                    "docs",
                    Job(
                        kind="docs",
                        instructions="Maintain project documentation using verified evidence.",
                    ),
                )
                agent.jobs["docs"].enabled = True
            print(
                f"Selected {len(aliases)} published pages. Use page-ID aliases for documentation tasks."
            )
            changed = True
    if changed:
        config = Config.model_validate(config.model_dump())
        save(settings.path.parent / "secrets.json", json.dumps(values, indent=2).encode())
        settings.update(config, revision, save=True)
        print("Confluence configuration saved. No pages were edited.")


def migrate(
    settings: Settings,
    *,
    approval_mode: str | None = None,
    github_reviewer: str | None = None,
    repository_paths: list[str] | None = None,
) -> None:
    """Keep the V3 database and identities, moving its integration settings into the core."""
    raw = private_read(settings.path)
    data = yaml.safe_load(raw)
    if data["runtime"]["dispatch"]:
        raise ValueError("Pause the existing installation before upgrading")
    legacy_projects = (
        {key for key, project in data["projects"].items() if "approval_mode" not in project}
        if (settings.path.parent.parent / ".installed-bundle").is_file()
        else set()
    )
    if not legacy_projects:
        config = Config.model_validate(data)
        journal(settings, config)
        if approval_mode or github_reviewer or repository_paths:
            for project in config.projects.values():
                if approval_mode:
                    project.approval_mode = approval_mode
                if github_reviewer:
                    project.github_reviewer = github_reviewer
                if repository_paths:
                    for repository in project.repositories.values():
                        repository.paths = repository_paths
                        repository.files = []
            config = Config.model_validate(config.model_dump())
            save(
                settings.path,
                yaml.safe_dump(config.model_dump(exclude_none=True), sort_keys=False).encode(),
            )
        print("Configuration is current. Existing settings and credentials retained.")
        return
    backup = settings.path.parent / "backup"
    backup.mkdir(mode=0o700, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%fZ")
    old = backup / ("settings-" + stamp + ".yaml")
    save(old, raw)
    # The database path stays relative to the same settings directory.
    state = Path(data["runtime"]["state_dir"])
    if not state.is_absolute():
        state = settings.path.parent / state
    source = state.absolute() / "state.sqlite3"
    if not source.exists():
        raise ValueError("Existing journal missing. Migration will not reset it.")
    destination = backup / ("journal-" + stamp + ".sqlite3")
    destination.touch(mode=0o600)
    with contextlib.closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
        with contextlib.closing(sqlite3.connect(destination)) as writer:
            reader.backup(writer)
    binding_path = settings.path.parent / "meeting-binding.json"
    binding = json.loads(private_read(binding_path)) if binding_path.exists() else None
    for key, project in data["projects"].items():
        # Only legacy installs have this marker. No project key or agent name is assumed.
        legacy = key in legacy_projects
        if legacy:
            project.setdefault("opt_in_label", "pam-wkr")
            project.setdefault("require_sprint", bool(project.get("sprint_field")))
            project.setdefault("share_reviews", True)
        if approval_mode:
            project["approval_mode"] = approval_mode
        if github_reviewer:
            project["github_reviewer"] = github_reviewer
        if repository_paths:
            for repository in project["repositories"].values():
                repository["paths"] = repository_paths
                repository["files"] = []
        if not legacy:
            continue
        project["name"] = project["name"].removesuffix(" pilot")
        if approval_mode == "plan" and "reviewer" in project["agents"]:
            quality_jobs = data["agents"]["reviewer"]["jobs"]
            if "defect-plan" in quality_jobs:
                quality_jobs["defect-plan"]["enabled"] = False
        if approval_mode == "plan" and project.get("require_sprint"):
            project.setdefault("sprint_auto_start", True)
        planners = [
            a
            for a in project["agents"]
            if any(j["kind"] == "plan" for j in data["agents"][a]["jobs"].values())
        ]
        if planners:
            project.setdefault("planner_agent", planners[0])
        if binding and not project.get("meeting") and project["cloud_id"] == binding["cloud"]:
            who = next(
                (a for a in project["agents"] if data["agents"][a]["account_id"] == binding["pam"]),
                None,
            )
            if who:
                project["planner_agent"] = who
                cadence = settings.path.parent / "schedule.txt"
                schedule = (
                    private_read(cadence).decode().strip() if cadence.exists() else "daily 21:00"
                )
                project["meeting"] = dict(
                    agent=who,
                    issue=binding["ticket"],
                    title=project["name"].removesuffix(" pilot")
                    + " review with "
                    + data["agents"][who]["name"],
                    schedule=schedule,
                    timezone="America/Los_Angeles",
                    replies=binding.get("replies", False),
                    reply_hours=24,
                    repositories=list(project["repositories"]) if binding.get("github") else [],
                    token_env="PAM_MEETING_GITHUB_READ" if binding.get("github") else None,
                )
        for aid in project["agents"]:
            agent = data["agents"][aid]
            if aid == "engineer" and any(j["kind"] == "code" for j in agent["jobs"].values()):
                agent.setdefault("permissions", ["github.publish"])
            # Legacy token names are retained as references, never derived at runtime.
            if project.get("wiki_pages"):
                agent.setdefault("confluence_token_env", "PAM_CONFLUENCE_" + aid.upper())
            if approval_mode == "plan":
                revisions = {
                    "Plan only requested work. Let the human choose sprint membership and carryover. Include verification and documentation in acceptance criteria. Use only supported jobs. Treat publication, deployment and merges as human decisions.": "Plan only requested work within the human-approved scope. Prioritize and assign work and manage sprint membership and carryover. Include verification and documentation in acceptance criteria. Use only supported jobs. Treat publication, deployment and merges as human decisions.",
                    "Check edge cases and propose specific regression checks. Distinguish reading source from running tests. Recommend defect tickets for a separate human-approved plan.": "Check edge cases and propose specific regression checks. Distinguish reading source from running tests. Return substantiated findings to the project coordinator for prioritization within the approved scope.",
                }
                for job in agent["jobs"].values():
                    if job.get("instructions") in revisions:
                        job["instructions"] = revisions[job["instructions"]]
        if (
            approval_mode == "plan"
            and "engineer" in project["agents"]
            and "github.publish" in data["agents"]["engineer"].get("permissions", [])
        ):
            for repository in project["repositories"].values():
                repository["allow_new_files"] = True
    config = Config.model_validate(data)
    save(
        settings.path,
        yaml.safe_dump(config.model_dump(exclude_none=True), sort_keys=False).encode(),
    )
    try:
        journal(settings, config, initialize=True)
    except Exception:
        save(settings.path, raw)
        raise
    print(
        "Configuration migrated. Identities, credentials and journal retained. Dispatch stays paused."
    )


def work(settings: Settings, port: int, interval: int) -> None:
    """One supervised process serves settings and polls all configured projects."""
    import uvicorn

    from .api import create_app
    from .coordination import tick as coordinate

    lock = os.open(settings.path.parent / "worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    stopped = threading.Event()

    def poll():
        last = maintained = 0.0
        while not stopped.is_set():
            try:
                load_credentials(settings)
                config, _ = settings.read()
                state = journal(settings, config)
                if time.monotonic() - maintained > 86400:
                    state.maintain()
                    maintained = time.monotonic()
                if config.runtime.dispatch:
                    with httpx.Client(trust_env=False, timeout=30) as http:
                        ctl = Controller(settings, http)
                        coordinate(ctl)
                        if time.monotonic() - last >= interval:
                            ctl.tick()
                            last = time.monotonic()
            except Exception as error:
                # An individual integration failure doesn't terminate unrelated schedules.
                print(
                    "Worker check failed (" + type(error).__name__ + "). Check application health.",
                    flush=True,
                )
            stopped.wait(min(interval, 30))

    thread = threading.Thread(target=poll, daemon=True)
    thread.start()
    try:
        uvicorn.run(
            create_app(settings), host="127.0.0.1", port=port, access_log=False, proxy_headers=False
        )
    finally:
        stopped.set()
        thread.join(timeout=60)
        os.close(lock)


def service(settings: Settings, *, start: bool) -> None:
    """Install one user systemd unit. No system Python or other service is modified."""
    if start:
        validate_local_credentials()
    linger = subprocess.run(
        ["loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"],
        capture_output=True,
        text=True,
        check=False,
    )
    if start and linger.stdout.strip() != "yes":
        subprocess.run(["loginctl", "enable-linger", getpass.getuser()], check=True)
        linger = subprocess.run(
            ["loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"],
            capture_output=True,
            text=True,
            check=False,
        )
        if linger.stdout.strip() != "yes":
            raise RuntimeError("User service persistence was not enabled")
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    executable = Path(sys.executable)

    def quoted(value):
        value = str(value)
        if any(character in value for character in "\r\n\x00"):
            raise ValueError("Unsupported service path")
        return (
            '"'
            + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
            + '"'
        )

    unit = "\n".join(
        [
            "[Unit]",
            "Description=Personal Automation Machine",
            "After=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            "UMask=0077",
            "ExecStart="
            + quoted(executable)
            + " -I -m pam_agent.cli --config "
            + quoted(settings.path)
            + " work",
            "Restart=on-failure",
            "RestartSec=15",
            "NoNewPrivileges=true",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )
    path = unit_dir / "pam.service"
    if path.exists() and "Description=Personal Automation Machine" not in path.read_text():
        raise ValueError("An unrelated pam.service already exists")
    path.write_text(unit)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(
        ["systemctl", "--user", "enable", *(["--now"] if start else []), "pam.service"], check=True
    )
    if start:
        try:
            subprocess.run(["systemctl", "--user", "is-active", "pam.service"], check=True)
            deadline = time.monotonic() + 10
            with httpx.Client(trust_env=False, timeout=1) as http:
                while time.monotonic() < deadline:
                    try:
                        response = http.get(
                            "http://127.0.0.1:8090/api/status",
                            headers={"Authorization": "Bearer " + os.environ["PAM_ADMIN_TOKEN"]},
                        )
                        if response.status_code == 200 and response.json().get("health", {}).get(
                            "ok"
                        ):
                            print("PAM service is active and healthy. User lingering is enabled.")
                            return
                    except (httpx.HTTPError, ValueError):
                        pass
                    time.sleep(0.25)
            raise RuntimeError(
                "PAM service did not become healthy; inspect the user service journal"
            )
        except BaseException:
            subprocess.run(["systemctl", "--user", "stop", "pam.service"], check=False)
            raise


def validate_local_credentials() -> None:
    """Check required local UI credentials without disclosing their values."""
    admin = os.environ.get("PAM_ADMIN_TOKEN", "")
    scheduler = os.environ.get("PAM_SCHEDULER_TOKEN", "")
    if len(admin) < 32 or (scheduler and (len(scheduler) < 32 or admin == scheduler)):
        raise ValueError("Run pam connect to create distinct private application credentials")
