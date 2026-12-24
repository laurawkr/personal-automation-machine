"""Publish a bounded set of text edits from a reviewed base commit."""

from __future__ import annotations

import httpx

from .github import (
    HEAD,
    GitHubClient,
    GitHubError,
    check_paths,
    check_target,
    check_text,
    sha,
)

PublicationError = GitHubError


class Publisher:
    def __init__(self, http: httpx.Client, token: str):
        self._api = GitHubClient(http, token)
        self._token = token

    def publish(
        self,
        repo: str,
        base: str,
        base_sha: str,
        branch: str,
        title: str,
        body: str,
        changes: dict[str, str],
        allowed_paths: tuple[str, ...],
    ) -> str:
        check_target(repo, base)
        sha(base_sha)
        paths = tuple(changes)
        check_paths(paths, allowed_paths)
        if not HEAD.fullmatch(branch):
            raise PublicationError("Invalid publication branch")
        if (
            not title.strip()
            or len(title) > 160
            or "\n" in title
            or "\r" in title
            or len(body) > 8192
        ):
            raise PublicationError("Invalid pull request metadata")
        check_text(title, self._token)
        check_text(body, self._token)
        if sum(check_text(text, self._token) for text in changes.values()) > 512 * 1024:
            raise PublicationError("Publication exceeds size limit")

        request = self._api.request
        repository = request(repo)
        default = repository.get("default_branch")
        if not isinstance(default, str) or not default or default.lower() == branch:
            raise PublicationError("Cannot verify the default branch")
        if request(f"{repo}/git/ref/heads/{branch}", missing_ok=True):
            raise PublicationError("Branch already exists. Check the previous submission.")
        _, tree, _ = self._api.snapshot(repo, base, paths, expected_sha=base_sha)

        entries = [
            {"path": path, "type": "blob", "mode": "100644", "content": content}
            for path, content in sorted(changes.items())
        ]
        result = request(f"{repo}/git/trees", {"base_tree": tree, "tree": entries})
        new_tree = sha(result.get("sha"))
        if new_tree == tree:
            raise PublicationError("No file changes to submit")
        result = request(
            f"{repo}/git/commits",
            {
                "message": title,
                "tree": new_tree,
                "parents": [base_sha],
            },
        )
        # Creating a ref is atomic. A collision must never fall through to an update.
        head = sha(result.get("sha"))
        ref = request(f"{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": head})
        if (
            ref.get("ref") != f"refs/heads/{branch}"
            or not isinstance(ref.get("object"), dict)
            or ref["object"].get("sha") != head
        ):
            raise PublicationError("Check GitHub for an unconfirmed branch")
        pr = request(
            f"{repo}/pulls",
            {
                "title": title,
                "body": body,
                "head": branch,
                "base": base,
                "maintainer_can_modify": False,
            },
        )
        number = pr.get("number")
        if (
            type(number) is not int
            or number < 1
            or not isinstance(pr.get("head"), dict)
            or pr["head"].get("sha") != head
            or not isinstance(pr.get("base"), dict)
            or pr["base"].get("ref") != base
        ):
            raise PublicationError("Check GitHub for an unconfirmed pull request")
        return f"https://github.com/{repo}/pull/{number}"

    def update(self, repo, base, previous_sha, branch, number, title, changes, allowed_paths):
        """Append a commit to this task's recorded branch. Never force, merge or retarget."""
        check_target(repo, base)
        sha(previous_sha)
        check_paths(tuple(changes), allowed_paths)
        if not HEAD.fullmatch(branch) or type(number) is not int or number < 1:
            raise PublicationError("Invalid recorded publication")
        if not title.strip() or len(title) > 160 or "\n" in title:
            raise PublicationError("Invalid commit title")
        check_text(title, self._token)
        if sum(check_text(value, self._token) for value in changes.values()) > 512 * 1024:
            raise PublicationError("Publication exceeds size limit")
        request = self._api.request
        default = request(repo).get("default_branch")
        if not default or branch == default or branch == base:
            raise PublicationError("Cannot update the default or base branch")
        pr = request(f"{repo}/pulls/{number}")
        if (
            pr.get("state") != "open"
            or pr.get("merged")
            or pr.get("base", {}).get("ref") != base
            or pr.get("head", {}).get("ref") != branch
            or pr.get("head", {}).get("repo", {}).get("full_name") != repo
        ):
            raise PublicationError("The recorded pull request changed or closed")
        ref = request(f"{repo}/git/ref/heads/{branch}")
        if ref.get("object", {}).get("sha") != previous_sha:
            raise PublicationError("Work branch changed outside PAM")
        _, tree, _ = self._api.snapshot_commit(repo, previous_sha, tuple(changes))
        new_tree = sha(
            request(
                f"{repo}/git/trees",
                {
                    "base_tree": tree,
                    "tree": [
                        {"path": path, "type": "blob", "mode": "100644", "content": value}
                        for path, value in sorted(changes.items())
                    ],
                },
            )["sha"]
        )
        if new_tree == tree:
            raise PublicationError("No file changes to submit")
        head = sha(
            request(
                f"{repo}/git/commits",
                {"message": title, "tree": new_tree, "parents": [previous_sha]},
            )["sha"]
        )
        # The compare above plus force=false prevents overwriting another writer's work.
        result = request(
            f"{repo}/git/refs/heads/{branch}", {"sha": head, "force": False}, method="PATCH"
        )
        if result.get("object", {}).get("sha") != head:
            raise PublicationError("Unconfirmed branch update")
        return f"https://github.com/{repo}/pull/{number}", head

    def assign(self, repo: str, number: int, login: str) -> None:
        import re

        check_target(repo, "main")
        if (
            type(number) is not int
            or number < 1
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login)
        ):
            raise PublicationError("Invalid pull request assignment")
        data = self._api.request(f"{repo}/issues/{number}/assignees", {"assignees": [login]})
        if login.lower() not in {
            str(u.get("login", "")).lower() for u in data.get("assignees", [])
        }:
            raise PublicationError("Pull request assignment was not confirmed")
