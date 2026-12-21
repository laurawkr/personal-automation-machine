import argparse
import json
import os
import sys
from pathlib import Path

import httpx
from pydantic import ValidationError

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
    for command in ("show", "publish"):
        sub = commands.add_parser(command)
        sub.add_argument("key")
        if command == "publish":
            sub.add_argument("--accept", required=True)
    args = parser.parse_args()
    try:
        settings = Settings(args.config)
        config, _ = settings.read()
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
                    for pid, p in config.projects.items():
                        for aid in p.agents:
                            if config.agents[aid].enabled:
                                controller.client(pid, aid).verify_assignable(p.space)
                                print(f"{pid} / {aid} verified")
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
