import argparse
import json
import os
import sys
from pathlib import Path

import httpx
from pydantic import ValidationError

from . import manage
from .config import Settings
from .controller import Controller, journal


def main() -> int:
    parser = argparse.ArgumentParser(prog="pam")
    parser.add_argument(
        "--config",
        type=Path,
        default=os.environ.get("PAM_CONFIG"),
        required=not os.environ.get("PAM_CONFIG"),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "check", "doctor", "tick", "health", "maintain"):
        commands.add_parser(command)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8090)
    worker = commands.add_parser("work")
    worker.add_argument("--port", type=int, default=8090)
    worker.add_argument("--interval", type=int, default=60)
    commands.add_parser("connect")
    migration = commands.add_parser("migrate")
    migration.add_argument("--approval-mode", choices=("task", "plan"))
    migration.add_argument("--github-reviewer")
    migration.add_argument("--repository-paths", nargs="+")
    service = commands.add_parser("service")
    service.add_argument("--start", action="store_true")
    commands.add_parser("pause")
    commands.add_parser("admin-token")
    enable = commands.add_parser("enable")
    enable.add_argument("--monthly-cap", type=int)
    for command in ("show", "publish"):
        sub = commands.add_parser(command)
        sub.add_argument("key")
        if command == "publish":
            sub.add_argument("--accept", required=True)
    args = parser.parse_args()
    try:
        settings = Settings(args.config)
        if args.command == "migrate":
            manage.migrate(
                settings,
                approval_mode=args.approval_mode,
                github_reviewer=args.github_reviewer,
                repository_paths=args.repository_paths,
            )
            return 0
        manage.load_credentials(settings)
        config, _ = settings.read()
        if args.command == "admin-token":
            if not sys.stdout.isatty():
                raise ValueError("Show the dashboard key only in a private terminal")
            print(os.environ["PAM_ADMIN_TOKEN"])
            return 0
        if args.command == "connect":
            manage.connect(settings)
            return 0
        if args.command == "service":
            manage.service(settings, start=args.start)
            return 0
        if args.command == "work":
            if args.interval < 10:
                raise ValueError("Polling interval must be at least 10 seconds")
            manage.work(settings, args.port, args.interval)
            return 0
        if args.command in ("pause", "enable"):
            if args.command == "enable":
                if args.monthly_cap is not None:
                    if not config.budget:
                        raise ValueError("Configure provider prices and budget first")
                    config.budget.pipeline_usd = args.monthly_cap
                config = type(config).model_validate(config.model_dump())
                metered = any(
                    config.models[alias].provider != "codex"
                    for alias in manage.active_models(config)
                )
                if metered and (not config.budget or not config.budget.pipeline_usd):
                    raise manage.SetupError(
                        "Set a monthly generation cap before enabling API models"
                    )
                if not journal(settings, config).health()["ok"]:
                    raise ValueError("Resolve journal health before enabling")
            config.runtime.dispatch = args.command == "enable"
            _, revision = settings.read()
            settings.update(config, revision, save=True)
            print("Dispatch enabled." if config.runtime.dispatch else "Dispatch paused.")
            return 0
        if args.command == "init":
            if config.runtime.dispatch:
                print("Disable dispatch before initializing the journal.", file=sys.stderr)
                return 2
            journal(settings, config, initialize=True)
            print("PAM journal ready.")
            return 0
        if args.command == "check":
            print(
                f"Valid configuration: {len(config.projects)} projects, {len(config.agents)} agents"
            )
            return 0
        if args.command == "serve":
            import uvicorn

            from .api import create_app

            uvicorn.run(
                create_app(settings),
                host="127.0.0.1",
                port=args.port,
                access_log=False,
                proxy_headers=False,
            )
            return 0
        if args.command in ("health", "maintain"):
            state = journal(settings, config)
            result = state.health() if args.command == "health" else state.maintain()
        else:
            with httpx.Client(trust_env=False) as http:
                controller = Controller(settings, http)
                if args.command == "doctor":
                    manage.validate_local_credentials()
                    for reference, label in manage.required_credentials(config).items():
                        if not os.environ.get(reference):
                            raise ValueError("Missing " + label + " credential. Run pam connect.")
                    for pid, p in config.projects.items():
                        if (
                            p.require_sprint
                            and p.approval_mode == "plan"
                            and p.sprint_board_id is None
                        ):
                            raise manage.SetupError(
                                "Run pam connect in an interactive terminal to select the Scrum board for "
                                + p.name
                            )
                        for aid in p.agents:
                            if config.agents[aid].enabled:
                                controller.client(pid, aid).verify_assignable(p.space)
                                print(f"{pid} / {aid} verified")
                        for alias, repo in p.repositories.items():
                            from .controller import secret
                            from .github import GitHubClient

                            reader = GitHubClient(http, secret(repo.token_env))
                            baseline = reader.revision(repo.slug, repo.base)
                            reader.checks(repo.slug, baseline)
                            writers = [
                                aid
                                for aid in p.agents
                                if config.agents[aid].enabled
                                and "github.publish" in config.agents[aid].permissions
                            ]
                            if writers:
                                writer = GitHubClient(http, secret(repo.publisher_env))
                                access = writer.request(repo.slug)
                                if not access.get("permissions", {}).get("push"):
                                    raise ValueError(
                                        "Publishing access was not confirmed for " + alias
                                    )
                            print(
                                f"{pid} / {alias} source/CI read and account access verified; token writes not exercised"
                            )
                    return 0
                if args.command in ("show", "publish"):
                    from .delivery import delivery

                    print(delivery(controller, args.key, getattr(args, "accept", None)))
                    return 0
                result = controller.tick()
        print(json.dumps(result, sort_keys=True))
        return 0 if result["ok"] else 1
    except ValidationError as exc:
        for issue in exc.errors(include_input=False, include_context=False, include_url=False):
            print(f"Check {issue['loc']!r} ({issue['type']})", file=sys.stderr)
    except (RuntimeError, ValueError, KeyError, OSError) as exc:
        # Network and parsing exceptions may contain issue text or credentials.
        message = str(exc) if type(exc).__module__.startswith("pam_agent.") else type(exc).__name__
        print(f"PAM stopped: {message}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
