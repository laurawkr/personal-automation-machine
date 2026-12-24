"""Common GitHub transport and validation for the source reader and PR publisher."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import closing

import httpx

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
HEAD = re.compile(r"pam/[a-z][a-z0-9_]{0,31}-[0-9]{1,16}-[0-9a-f]{12,64}")
_SEGMENT = re.compile(r"[A-Za-z0-9_@()\[\]-][A-Za-z0-9_.@()\[\]-]*")
_SENSITIVE_PATH = re.compile(
    r"(?:^|[._-])(?:credentials?|secrets?|passwords?|tokens?|id_rsa|id_ed25519|"
    r"keystore|kubeconfig|netrc|private[_-]?key|jenkinsfile|dockerfile|"
    r"pem|p12|pfx|key|env|sqlite3?|db)(?:$|[._-])",
    re.IGNORECASE,
)
_PRIVATE_TEXT = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:gh[pousr]_|github_pat_|sk-)[\w-]{16,}|"
    r"\bAKIA[A-Z0-9]{16}\b|\bBearer\s+[\w.-]{10,}|"
    r"""(?:api[_-]?key|password|secret|access[_-]?token)["']?\s*[:=]\s*["'][^"'\r\n]{8,}["']|"""
    r"""https?://[^:/\s]+:[^@/\s]+@|version https://git-lfs.github.com/spec/|"""
    r"(?:/Users/|/home/|[A-Z]:[\\/]Users[\\/])[^\s/\\]+[/\\]|"
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]",
    re.IGNORECASE,
)


class GitHubError(RuntimeError):
    """The request was rejected or its remote result needs reconciliation."""


def sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise GitHubError("Expected a full Git object ID")
    return value


def check_target(repo: str, base: str) -> None:
    if not _REPO.fullmatch(repo) or ".." in repo or repo.endswith("."):
        raise GitHubError("Invalid repository")
    if (
        len(base) > 200
        or base.lower().split("/")[0] == "pam"
        or any(
            not re.fullmatch(r"[\w-][\w.-]*", part, re.ASCII)
            or ".." in part
            or part.endswith((".", ".lock"))
            for part in base.split("/")
        )
    ):
        raise GitHubError("Invalid base or reserved branch name")


def check_token(token: str) -> None:
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise GitHubError("Invalid GitHub credential")


def check_text(text: str, token: str) -> int:
    if not isinstance(text, str) or _PRIVATE_TEXT.search(text) or (token and token in text):
        raise GitHubError("Invalid or potentially sensitive text")
    try:
        length = len(text.encode("utf-8"))
    except UnicodeError:
        raise GitHubError("Invalid UTF-8") from None
    if length > 128 * 1024:
        raise GitHubError("Text exceeds the size limit")
    return length


def _prefixes(path: str) -> Iterator[str]:
    parts = path.split("/")
    for end in range(1, len(parts) + 1):
        yield "/".join(parts[:end])


def check_paths(paths: tuple[str, ...], allowed_paths: tuple[str, ...]) -> None:
    if not 1 <= len(paths) <= 1000 or not allowed_paths or isinstance(allowed_paths, str):
        raise GitHubError("Expected 1–1000 files and a nonempty path allowlist")
    roots = {root.removesuffix("/") for root in allowed_paths}
    for path in roots.union(paths):
        if len(path) > 240 or any(
            not _SEGMENT.fullmatch(part) or part.endswith(".") or _SENSITIVE_PATH.search(part)
            for part in path.split("/")
        ):
            raise GitHubError("Unsafe or sensitive path")
    seen: dict[str, str] = {}
    for path in paths:
        if not any(path == root or path.startswith(root + "/") for root in roots):
            raise GitHubError("File outside the approved paths")
        for prefix in _prefixes(path):
            if seen.setdefault(prefix.lower(), prefix) != prefix or (
                prefix != path and prefix in paths
            ):
                raise GitHubError("Ambiguous file or directory name")


def check_tree(data: dict, paths: tuple[str, ...]) -> dict[str, dict]:
    if data.get("truncated") is not False or not isinstance(data.get("tree"), list):
        raise GitHubError("A complete base tree is required")
    # Check every existing ancestor so a new path cannot replace a link or submodule.
    expected = {
        prefix.lower(): (prefix, "100644" if prefix == path else "040000")
        for path in paths
        for prefix in _prefixes(path)
    }
    found = {}
    for entry in data["tree"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise GitHubError("Malformed base tree")
        path = entry["path"]
        match = expected.get(path.lower())
        if match and (path, entry.get("mode")) != match:
            raise GitHubError("Unsafe file type or case conflict in the base tree")
        if match and path in paths:
            found[path] = entry
    return found


class GitHubClient:
    def __init__(self, http: httpx.Client, token: str):
        check_token(token)
        self._http = http
        self._headers = {
            "Accept": "application/vnd.github+json",
            "Accept-Encoding": "identity",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2026-03-10",
        }

    def revision(self, repo: str, base: str) -> str:
        check_target(repo, base)
        try:
            ref = self.request(f"{repo}/git/ref/heads/{base}")
            if ref["ref"] != f"refs/heads/{base}" or ref["object"]["type"] != "commit":
                raise GitHubError("Expected the configured Git branch")
            return sha(ref["object"]["sha"])
        except (KeyError, TypeError):
            raise GitHubError("Malformed GitHub ref") from None

    def snapshot(
        self, repo: str, base: str, paths: tuple[str, ...], expected_sha: str | None = None
    ) -> tuple[str, str, dict[str, dict]]:
        check_target(repo, base)
        try:
            revision = self.revision(repo, base)
            if expected_sha is not None and revision != expected_sha:
                raise GitHubError("The base branch has changed. Review the new revision.")
            commit = self.request(f"{repo}/git/commits/{revision}")
            tree_id = sha(commit["tree"]["sha"])
            tree = self.request(
                f"{repo}/git/trees/{tree_id}?recursive=1", max_response_bytes=8 * 1024**2
            )
            if commit["sha"] != revision or tree["sha"] != tree_id:
                raise GitHubError("Git revision mismatch")
            return revision, tree_id, check_tree(tree, paths)
        except (KeyError, TypeError):
            raise GitHubError("Malformed GitHub snapshot") from None

    def snapshot_commit(self, repo: str, revision: str, paths: tuple[str, ...]):
        check_target(repo, "main")
        sha(revision)
        commit = self.request(f"{repo}/git/commits/{revision}")
        tree_id = sha(commit["tree"]["sha"])
        data = self.request(
            f"{repo}/git/trees/{tree_id}?recursive=1", max_response_bytes=8 * 1024**2
        )
        if commit.get("sha") != revision or data.get("sha") != tree_id:
            raise GitHubError("Git revision mismatch")
        return revision, tree_id, check_tree(data, paths)

    def checks(self, repo: str, revision: str) -> dict:
        check_target(repo, "main")
        sha(revision)
        runs = self.request(f"{repo}/commits/{revision}/check-runs")
        statuses = self.request(f"{repo}/commits/{revision}/status")
        if statuses.get("sha") != revision:
            raise GitHubError("Status response is for another revision")
        checks = runs.get("check_runs", [])
        if runs.get("total_count", 0) > len(checks):
            raise GitHubError("Incomplete check results")
        states = []
        names = []
        for item in checks:
            if item.get("head_sha") != revision:
                raise GitHubError("Check result is for another revision")
            state = (
                "pending"
                if item.get("status") != "completed"
                else "success"
                if item.get("conclusion") in {"success", "neutral", "skipped"}
                else "failure"
            )
            states.append(state)
            names.append(
                {"name": item.get("name", "check"), "state": state, "url": item.get("html_url")}
            )
        if statuses.get("statuses"):
            states.append(statuses.get("state", "pending"))
        state = (
            "failure"
            if any(s in {"failure", "error"} for s in states)
            else "pending"
            if "pending" in states
            else "success"
            if states
            else "none"
        )
        return {"state": state, "sha": revision, "checks": names}

    def pull_requests(self, repo: str, limit: int = 10) -> list[dict]:
        check_target(repo, "main")
        if not 1 <= limit <= 100:
            raise GitHubError("Invalid pull request limit")
        request = httpx.Request(
            "GET",
            f"https://api.github.com/repos/{repo}/pulls",
            params={"state": "all", "sort": "updated", "direction": "desc", "per_page": limit},
            headers=self._headers,
            extensions={"timeout": httpx.Timeout(20).as_dict()},
        )
        with closing(
            self._http.send(request, auth=None, stream=True, follow_redirects=False)
        ) as response:
            if response.status_code != 200:
                raise GitHubError("Could not read pull requests")
            data = bytearray()
            for block in response.iter_bytes(65536):
                if len(data) + len(block) > 1024**2:
                    raise GitHubError("Pull request response too large")
                data.extend(block)
            rows = json.loads(data)
            if (
                not isinstance(rows, list)
                or len(rows) > limit
                or not all(isinstance(row, dict) for row in rows)
            ):
                raise GitHubError("Invalid pull request response")
            return rows

    def request(
        self,
        route: str,
        payload: dict | None = None,
        *,
        missing_ok: bool = False,
        max_response_bytes: int = 1024**2,
        method: str | None = None,
    ) -> dict:
        method = method or ("GET" if payload is None else "POST")
        if method not in {"GET", "POST", "PATCH"}:
            raise GitHubError("Unsupported GitHub method")
        if ".." in route or not re.fullmatch(r"[A-Za-z0-9_./-]+(?:\?recursive=1)?", route):
            raise GitHubError("Unsafe GitHub route")
        if payload is not None:
            endpoint = route.split("/", 2)[-1]
            update = method == "PATCH" and endpoint.startswith("git/refs/heads/")
            if update:
                if (
                    not HEAD.fullmatch(endpoint.removeprefix("git/refs/heads/"))
                    or payload.get("force") is not False
                ):
                    raise GitHubError("Only non-forced work branch updates are supported")
                sha(payload.get("sha"))
            elif method != "POST" or (
                endpoint not in {"git/trees", "git/commits", "git/refs", "pulls"}
                and not re.fullmatch(r"issues/[1-9][0-9]*/assignees", endpoint)
            ):
                raise GitHubError("Unsupported GitHub write")
            if endpoint == "git/refs" and not re.fullmatch(
                "refs/heads/" + HEAD.pattern, payload.get("ref", "")
            ):
                raise GitHubError("Invalid publication ref")
        try:
            request = httpx.Request(
                method,
                "https://api.github.com/repos/" + route,
                headers=self._headers,
                json=payload,
                extensions={"timeout": httpx.Timeout(20).as_dict()},
            )
            with closing(
                self._http.send(request, auth=None, stream=True, follow_redirects=False)
            ) as response:
                if missing_ok and method == "GET" and response.status_code == 404:
                    return {}
                if response.status_code != (201 if method == "POST" else 200):
                    raise GitHubError(f"GitHub {method} failed ({response.status_code})")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise GitHubError("Unexpected response encoding")
                content = bytearray()
                for chunk in response.iter_bytes(65536):
                    if len(content) + len(chunk) > max_response_bytes:
                        raise GitHubError("GitHub response exceeds the size limit")
                    content.extend(chunk)
                result = json.loads(content)
                if isinstance(result, dict) and result:
                    return result
        except (httpx.HTTPError, ValueError, RecursionError):
            pass
        raise GitHubError("No confirmed GitHub response. Check remote state before retrying.")
