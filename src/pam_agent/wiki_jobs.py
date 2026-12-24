"""Versioned Confluence work governed by project approval and sharing settings."""

import json
import re
from dataclasses import asdict

from . import wiki_text
from .confluence import MAX_STORAGE_BYTES, Confluence, Page
from .github import check_text
from .workflow import Held, approved, digest


def _client(ctl, work):
    from .controller import secret

    if not work.agent.confluence_token_env:
        raise Held("Configure this agent's Confluence credential reference.")
    return Confluence(
        ctl.http,
        work.project.cloud_id,
        secret(work.agent.confluence_token_env),
        work.agent.account_id,
    )


def fetch(ctl, work):
    api = _client(ctl, work)
    api.verify_identity()
    return api.page(work.project.wiki_pages[work.wiki_alias], work.project.wiki_space_id)


def stamp(page: Page):
    return digest(asdict(page))


def _check(text, token):
    from .controller import guard_credentials

    guard_credentials(text)
    check_text(text, token)
    if re.search(
        r"\b(?:ATATT|ATCTT)[a-zA-Z0-9_-]{8,}|\b(?:api[ _-]?key|password|token|secret)\s*[:=]\s*\S{6,}",
        text,
        re.I,
    ):
        raise Held("Check page for sensitive material before approval.")


def readable(page, token):
    text = wiki_text.extract(page.storage)
    _check(text, token)
    return text


def _command(key, base, target, nonce):
    return "PAM DOC " + digest(key, base, target, nonce)[:32]


def propose(ctl, work, page, response, token):
    from .controller import guard_credentials

    guard_credentials(response)
    check_text(response, token)
    fresh, summary = wiki_text.render(page.storage, response)
    _check(summary, token)
    changed = fresh != page.storage
    if changed and not work.edit_requested:
        raise Held("A read-only task cannot propose a write.")
    if len(fresh.encode()) > MAX_STORAGE_BYTES:
        raise Held("Edited page is too large.")
    request = ctl.approval(work.key)
    base = stamp(page)
    if base != request.revision:
        raise Held("Unrecognized page version.")
    target = digest(fresh)
    review = (
        f"{work.issue.key} / {work.agent.name} / {work.wiki_alias} / "
        f"page {page.id} / version {page.version}\n{summary}"
    )
    if changed and work.project.approval_mode == "plan":
        review += "\nThis edit is covered by the approved plan and queued for version-checked application."
    elif changed:
        review += (
            "\nCheck the published page and any unpublished draft before proceeding."
            "\nTo save this exact edit as a new version, comment on "
            + work.issue.key
            + " using this line only\n"
            + _command(work.key, base, target, request.command)
        )
    payload = {
        "review": review,
        "wiki": True,
        "base": base,
        "target": target,
        "response": response,
        "changed": changed,
    }
    ctl.state.save_proposal(work.key, json.dumps(payload, ensure_ascii=False))
    if changed and work.project.approval_mode == "plan":
        status = "Confluence edit queued under the approved plan."
    elif changed:
        status = "Proposed Confluence edit ready. Review the exact edit and approval command in the private journal."
    else:
        status = "Confluence answer ready in the private journal. No change made."
    if work.project.share_reviews:
        return review
    return status + "\npam show " + work.key


def apply(ctl, jira, work):
    op = "wiki-" + work.key
    if not work.edit_requested or ctl.state.completed(op):
        return "skipped"
    raw = ctl.state.proposal(work.key)
    if not raw:
        return "skipped"
    data = json.loads(raw)
    if data.get("wiki") is not True or data.get("changed") is not True:
        return "skipped"
    request = ctl.approval(work.key)
    decision = _command(work.key, data["base"], data["target"], request.command)
    automatic = ctl._automatic(jira, work)
    if not automatic and not approved(
        request.replies(work, jira.comments(work.issue.key)), work.project.reviewer_id, decision
    ):
        return "skipped"
    ctl.verify(jira, work, None if automatic else decision)
    page = fetch(ctl, work)
    if stamp(page) != data["base"] or request.revision != data["base"]:
        raise Held("New Confluence version. Request a fresh review.")
    result, _ = wiki_text.render(page.storage, data["response"])
    if digest(result) != data["target"] or result == page.storage:
        raise Held("The reviewed edit changed.")
    if not ctl._claim(work, op, "approval"):
        return "skipped"
    writing = False

    def before_write():
        nonlocal writing
        ctl.verify(jira, work, None if automatic else decision)
        writing = True

    try:
        version = _client(ctl, work).update(page, result, before_write=before_write)
    except Exception:
        ctl.state.finish(op, "uncertain" if writing else "blocked", detail=work.issue.key)
        raise
    ctl.state.finish(op, "succeeded", detail=work.issue.key + " / v" + str(version))
    # The PUT was successful even if Jira delivery fails. Never repeat it.
    ctl.verify(jira, work, None if automatic else decision)
    jira.comment(work.issue.key, f"Approved Confluence edit saved as version {version}.")
    return "dispatched"
