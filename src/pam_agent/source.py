"""Read explicitly selected source files from a single immutable Git tree."""

from __future__ import annotations

import base64
from pathlib import PurePosixPath

import httpx

from .github import GitHubClient, GitHubError, check_paths, check_text, sha

_MAX_BYTES = 128 * 1024
_EXTENSIONS = frozenset(
    ".astro .c .cc .cpp .css .go .h .hpp .html .java .js .json .jsx .kt .md .mdx .mjs "
    ".py .rs .scss .sql .svelte .toml .ts .tsx .txt .vue .yaml .yml".split()
)


class SourceError(RuntimeError):
    """The configured source snapshot could not be read safely."""


def check_files(files: tuple[str, ...], allowed_paths: tuple[str, ...]) -> None:
    if not 1 <= len(files) <= 10 or len(set(files)) != len(files):
        raise SourceError("Select 1–10 distinct source files")
    try:
        check_paths(files, allowed_paths)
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


def read_snapshot(
    http: httpx.Client,
    *,
    token: str,
    repo: str,
    base: str,
    files: tuple[str, ...],
    allowed_paths: tuple[str, ...],
) -> tuple[str, dict[str, str]]:
    check_files(files, allowed_paths)
    try:
        api = GitHubClient(http, token)
        revision, _, entries = api.snapshot(repo, base, files)

        # Verify the entire selection before requesting the first blob.
        total = 0
        for path in files:
            entry = entries[path]
            sha(entry["sha"])
            size = entry["size"]
            if entry["type"] != "blob" or type(size) is not int or size < 0:
                raise SourceError("Expected an ordinary source file")
            total += size
        if total > _MAX_BYTES:
            raise SourceError("Source selection exceeds 128 KiB")
        return revision, {path: _read_blob(api, repo, entries[path], token) for path in files}
    except (GitHubError, KeyError, TypeError, ValueError):
        raise SourceError("Unable to verify the selected source files") from None
