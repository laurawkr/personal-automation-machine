#!/usr/bin/env python3
"""Install a built PAM wheel or upgrade an existing private installation in place."""

import argparse
import fcntl
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


def run(*command):
    subprocess.run([str(value) for value in command], check=True)


def upgrade(root, wheel, approval_mode=None, github_reviewer=None, repository_paths=None):
    root = root.expanduser().absolute()
    if root.is_symlink() or root.resolve() != root:
        raise ValueError("Choose a direct installation directory")
    existing = (root / "private/settings.yaml").exists()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError("Installation directory must belong to this account with mode 700")
    python = root / "venv/bin/python"
    if not python.exists():
        run(sys.executable, "-m", "venv", root / "venv")
    run(python, "-c", "import sys; assert sys.version_info >= (3,12), 'Python 3.12+ required'")
    config = root / "private/settings.yaml"
    if existing:
        run(
            python,
            "-c",
            "import sys,yaml; assert not yaml.safe_load(open(sys.argv[1]))['runtime']['dispatch'], 'Pause before upgrade'",
            config,
        )
    # Keep a single rollback archive of known legacy application files. Private data has its own backup.
    manifest = Path(__file__).with_name("legacy-files.json")
    known = {}
    if manifest.exists():
        import json

        known = json.loads(manifest.read_text())
    removable = []
    for relative, expected in known.get("application", {}).items():
        path = root / relative
        if (
            path.is_file()
            and not path.is_symlink()
            and hashlib.sha256(path.read_bytes()).hexdigest() == expected
        ):
            removable.append(path)
    private = root / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    if (
        private.is_symlink()
        or private.resolve() != private
        or private.stat().st_uid != os.getuid()
        or private.stat().st_mode & 0o077
    ):
        raise ValueError("Private settings directory must be owned by this account with mode 700")
    if (root / "venv").is_symlink():
        raise ValueError("Use a direct virtual environment directory")
    if removable:
        backup = private / "backup"
        backup.mkdir(mode=0o700, exist_ok=True)
        if backup.is_symlink() or backup.resolve() != backup:
            raise ValueError("Use a direct backup directory")
        archive = backup / "legacy-application.tar.gz"
        if not archive.exists():
            with tarfile.open(archive, "x:gz") as saved:
                for path in removable:
                    saved.add(path, arcname=path.relative_to(root), recursive=False)
    # The original virtual environment is restored in place on failure so its
    # absolute entry-point shebangs remain valid. Keep one rollback archive.
    rollback = None
    lock = os.open(private / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if existing:
            backup = private / "backup"
            backup.mkdir(mode=0o700, exist_ok=True)
            if backup.is_symlink() or backup.resolve() != backup:
                raise ValueError("Use a direct backup directory")
            rollback = backup / "before-upgrade.tar.gz"
            with tempfile.NamedTemporaryFile(dir=backup, delete=False) as stream:
                staged = Path(stream.name)
            try:
                with tarfile.open(staged, "w:gz") as archive:
                    archive.add(root / "venv", arcname="venv")
                    archive.add(
                        private,
                        arcname="private",
                        filter=lambda entry: None
                        if entry.name == "private/backup"
                        or entry.name.startswith("private/backup/")
                        else entry,
                    )
                staged.replace(rollback)
            finally:
                staged.unlink(missing_ok=True)
        try:
            run(python, "-m", "pip", "install", "--no-deps" if existing else "--upgrade", wheel)
            run(python, "-m", "pip", "check")
            pam = root / "venv/bin/pam"
            if existing:
                mode = ["--approval-mode", approval_mode] if approval_mode else []
                if github_reviewer:
                    mode.extend(["--github-reviewer", github_reviewer])
                if repository_paths:
                    mode.extend(["--repository-paths", *repository_paths])
                run(pam, "--config", config, "migrate", *mode)
            else:
                sample = Path(__file__).with_name("pam.example.yaml")
                shutil.copyfile(sample, config)
                config.chmod(0o600)
                run(pam, "--config", config, "init")
            run(pam, "--config", config, "check")
            run(pam, "--config", config, "health")
        except BaseException:
            if rollback:
                shutil.rmtree(root / "venv")
                for item in private.iterdir():
                    if item.name in {"backup", "worker.lock"}:
                        continue
                    if item.is_dir() and not item.is_symlink():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                # The archive was created above from this private installation.
                with tarfile.open(rollback, "r:gz") as archive:
                    for item in archive.getmembers():
                        if item.name != "private/worker.lock":
                            archive.extract(item, root, filter="fully_trusted")
                print("Upgrade failed. Previous package, configuration and journal restored.")
            raise
    finally:
        os.close(lock)
    launcher = root / "pam"
    text = '#!/bin/sh\nPAM_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\nexec "$PAM_DIR/venv/bin/python" -I -m pam_agent.cli --config "$PAM_DIR/private/settings.yaml" "$@"\n'
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as staged:
        staged.write(text.encode())
        name = Path(staged.name)
    name.chmod(0o700)
    name.replace(launcher)
    for path in removable:
        path.unlink()
    for relative in sorted({str(p.parent.relative_to(root)) for p in removable}, reverse=True):
        if relative != ".":
            try:
                (root / relative).rmdir()
            except OSError:
                pass
    for relative, expected in known.get("downloads", {}).items():
        path = root.parent / relative
        if (
            path.is_file()
            and not path.is_symlink()
            and hashlib.sha256(path.read_bytes()).hexdigest() == expected
        ):
            path.unlink()
    print("PAM installed at", root)
    print("Settings and credentials are in", private)
    print(
        "Dispatch remains paused. Use the pam command in this directory for connect, doctor and service."
    )


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.home() / "PAM")
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--approval-mode", choices=("task", "plan"))
    parser.add_argument(
        "--repository-paths", nargs="+", help="Replace configured repository path scopes"
    )
    parser.add_argument("--github-reviewer", help="GitHub username receiving pull request reviews")
    parser.add_argument(
        "--connect", action="store_true", help="Prompt for missing credentials after upgrade"
    )
    parser.add_argument(
        "--start", action="store_true", help="Check connections and start the user service"
    )
    parser.add_argument(
        "--monthly-cap", type=int, help="Set the monthly API generation cap when starting"
    )
    args = parser.parse_args()
    wheels = list(Path(__file__).parent.glob("pam_agent-*.whl"))
    wheel = args.wheel or (wheels[0] if len(wheels) == 1 else None)
    if not wheel or not wheel.is_file():
        parser.error("Supply one built pam-agent wheel with --wheel")
    upgrade(
        args.root, wheel.resolve(), args.approval_mode, args.github_reviewer, args.repository_paths
    )
    command = args.root.expanduser().absolute() / "pam"
    if args.connect:
        run(command, "connect")
    if args.start:
        run(command, "doctor")
        budget = ["--monthly-cap", args.monthly_cap] if args.monthly_cap is not None else []
        run(command, "enable", *budget)
        try:
            run(command, "service", "--start")
        except BaseException:
            run(command, "pause")
            raise
        print("PAM service started. Verify persistent login using the service output.")


if __name__ == "__main__":
    main()
