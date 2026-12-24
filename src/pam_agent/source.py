"""Read explicitly selected source files from a single immutable Git tree."""

from __future__ import annotations

import base64
from pathlib import PurePosixPath

import httpx

from .github import GitHubClient, GitHubError, check_paths, check_text, sha

_MAX_BYTES = 1024 * 1024
_EXTENSIONS = frozenset(
    ".astro .c .cc .cpp .css .go .h .hpp .html .java .js .json .jsx .kt .md .mdx .mjs "
    ".py .rs .scss .sql .svelte .toml .ts .tsx .txt .vue .yaml .yml".split()
)


class SourceError(RuntimeError):
    """The configured source snapshot could not be read safely."""


def check_files(files: tuple[str, ...], allowed_paths: tuple[str, ...]) -> None:
    if len(files) > 1000 or len(set(files)) != len(files):
        raise SourceError("Select at most 1000 distinct source files")
    try:
        check_paths(files or tuple(path.rstrip("/") for path in allowed_paths), allowed_paths)
    except GitHubError as exc:
        raise SourceError("Invalid source file selection") from exc
    if any(PurePosixPath(path).suffix.lower() not in _EXTENSIONS for path in files):
        raise SourceError("Unsupported source file extension")


def _read_blob(api: GitHubClient, repo: str, entry: dict, token: str) -> str:
    oid = entry["sha"]
    blob = api.request(f"{repo}/git/blobs/{oid}", max_response_bytes=256 * 1024)
    if blob["sha"] != oid or blob["encoding"] != "base64" or not isinstance(blob["content"], str):
        raise SourceError("Unexpected Git blob response")
    encoded = blob["content"].replace("\r", "").replace("\n", "")
    content = base64.b64decode(encoded, validate=True)
    if len(content) != entry["size"] or content.startswith(
        b"version https://git-lfs.github.com/spec/"
    ):
        raise SourceError("Invalid or externally stored source file")
    text = content.decode("utf-8")
    check_text(text, token)
    return text


def source_files(
    http, *, token: str, repo: str, base: str, allowed_paths: tuple[str, ...]
) -> list[str]:
    api = GitHubClient(http, token)
    revision = api.revision(repo, base)
    commit = api.request(f"{repo}/git/commits/{revision}")
    tree_id = sha(commit["tree"]["sha"])
    tree = api.request(f"{repo}/git/trees/{tree_id}?recursive=1", max_response_bytes=8 * 1024**2)
    if commit.get("sha") != revision or tree.get("sha") != tree_id:
        raise SourceError("Repository tree revision changed")
    if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise SourceError("Repository tree is incomplete")
    files = []
    for entry in tree["tree"]:
        path = entry.get("path", "")
        if (
            entry.get("type") != "blob"
            or entry.get("mode") != "100644"
            or PurePosixPath(path).suffix.lower() not in _EXTENSIONS
        ):
            continue
        try:
            check_paths((path,), allowed_paths)
        except GitHubError:
            continue
        files.append(path)
    if len(files) > 10000 or len("\n".join(files).encode()) > 512 * 1024:
        raise SourceError("Repository file inventory is too large; narrow allowed paths")
    return sorted(files)


def read_snapshot(
    http: httpx.Client,
    *,
    token: str,
    repo: str,
    base: str,
    files: tuple[str, ...],
    allowed_paths: tuple[str, ...],
    revision: str | None = None,
    max_files: int = 1000,
    max_source_bytes: int = _MAX_BYTES,
) -> tuple[str, dict[str, str]]:
    check_files(files, allowed_paths)
    try:
        api = GitHubClient(http, token)
        if not files:
            revision = revision or api.revision(repo, base)
            commit = api.request(f"{repo}/git/commits/{revision}")
            tree = api.request(
                f"{repo}/git/trees/{sha(commit['tree']['sha'])}?recursive=1",
                max_response_bytes=8 * 1024**2,
            )
            if tree.get("truncated") is not False:
                raise SourceError("Repository tree is incomplete")
            selected = []
            for entry in tree["tree"]:
                path = entry.get("path", "")
                if (
                    entry.get("type") != "blob"
                    or PurePosixPath(path).suffix.lower() not in _EXTENSIONS
                ):
                    continue
                if not any(
                    path == root.rstrip("/") or path.startswith(root.rstrip("/") + "/")
                    for root in allowed_paths
                ):
                    continue
                try:
                    check_paths((path,), allowed_paths)
                except GitHubError:
                    continue
                selected.append(path)
            if not selected or len(selected) > max_files:
                raise SourceError("Source tree exceeds configured file limit or is empty")
            files = tuple(sorted(selected))
        revision, _, entries = (
            api.snapshot_commit(repo, revision, files)
            if revision
            else api.snapshot(repo, base, files)
        )

        # Verify the entire selection before requesting the first blob.
        total = 0
        for path in files:
            entry = entries[path]
            sha(entry["sha"])
            size = entry["size"]
            if entry["type"] != "blob" or type(size) is not int or not 0 <= size <= 128 * 1024:
                raise SourceError("Expected an ordinary source file")
            total += size
        if total > max_source_bytes:
            raise SourceError("Source selection exceeds configured byte limit")
        return revision, {path: _read_blob(api, repo, entries[path], token) for path in files}
    except (GitHubError, KeyError, TypeError, ValueError):
        raise SourceError("Unable to verify the selected source files") from None
