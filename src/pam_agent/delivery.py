"""Inspect proposals and optionally retry their authorized publication."""

import difflib
import hmac
import json
import re

from .controller import Controller, guard_credentials, secret
from .source import read_snapshot
from .workflow import Held, digest, route


def delivery(controller: Controller, key: str, accept: str | None = None) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise Held("Invalid proposal identifier")
    payload = controller.state.proposal(key)
    if not payload and accept is None:
        return controller.approval(key).preview
    if not payload:
        raise Held("Missing or expired proposal")
    proposal = json.loads(payload)
    if "review" in proposal and accept is None:
        return "\n".join(
            line.encode("unicode_escape").decode("ascii")
            for line in proposal["review"].splitlines()
        )
    if "changes" not in proposal:
        raise Held("Only code changes can be published")
    project, agent = proposal["project"], proposal["agent"]
    jira = controller.client(project, agent)
    work = route(controller.config, project, agent, jira.issue(proposal["issue"]))
    if work.key != key or work.job.kind != "code" or not work.repo:
        raise Held("The reviewed issue or its configuration changed")
    repo = work.repo
    if accept is not None and "github.publish" not in work.agent.permissions:
        raise Held("Agent cannot publish")
    request = controller.verify(jira, work)
    if request.revision != proposal["base"]:
        raise Held("The proposal does not match the requested revision")
    base, files = read_snapshot(
        controller.http,
        token=secret(repo.token_env),
        repo=repo.slug,
        base=repo.base,
        files=tuple(repo.files),
        allowed_paths=tuple(repo.paths),
        max_files=repo.max_files,
        max_source_bytes=repo.max_source_bytes,
        **({"revision": request.revision} if controller.receipt(work) else {}),
    )
    if base != proposal["base"]:
        raise Held("Base revision changed. Request a fresh proposal")
    changes = proposal["changes"]
    if not changes or (set(changes) - files.keys() and not repo.allow_new_files):
        raise Held("The proposed files are no longer in scope")
    guard_credentials(*changes.values())
    fingerprint = digest(key, payload)
    if accept is None:
        # repr-style escaping prevents terminal controls and hidden Unicode from disguising edits.
        lines = [f"{repo.slug} → {repo.base} @ {base}"]
        for path, text in sorted(changes.items()):
            diff = difflib.unified_diff(
                files.get(path, "").splitlines(keepends=True),
                text.splitlines(keepends=True),
                fromfile="a/" + path,
                tofile="b/" + path,
            )
            lines.extend(line.encode("unicode_escape").decode("ascii") for line in diff)
        lines.append("Publication follows the configured agent permission and Jira approval.")
        return "\n".join(lines)
    if not hmac.compare_digest(accept.encode(), fingerprint.encode()):
        raise Held("Approval must match the exact proposal")
    controller._publish(jira, work)
    receipt = controller.receipt(work)
    if not receipt:
        raise Held("No confirmed pull request")
    return receipt["url"]
