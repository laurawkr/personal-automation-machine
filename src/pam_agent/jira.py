"""Jira Cloud REST v3, using one scoped service token per agent."""

import json
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

_PROJECT = r"[A-Z][A-Z0-9_]{0,63}"
_KEY = rf"{_PROJECT}-[1-9][0-9]{{0,18}}"
_ACCOUNT = r"[A-Za-z0-9._:-]{1,128}"
_FIELDS = ["summary", "description", "assignee", "status", "labels", "parent", "issuetype"]
_PAGE_SIZE = 50
_MAX_PAGES = 10
_MAX_BYTES = 4 * 1024 * 1024


class JiraError(RuntimeError):
    """A remote failure or an unverifiable Jira response."""


@dataclass(frozen=True, slots=True)
class Issue:
    key: str
    summary: str
    description: str
    assignee: str
    status: str
    labels: tuple[str, ...] = ()
    parent: str | None = None
    issue_type: str = ""
    sprint_id: int | None = None
    outside_sprint: bool = False
    hierarchy_level: int | None = None


@dataclass(frozen=True, slots=True)
class Comment:
    id: str
    author: str
    text: str
    editor: str = ""
    created: str = ""


def _validate(value: str, pattern: str, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"Invalid Jira {field}")
    return value


def _issue_path(key: str) -> str:
    return "issue/" + _validate(key, _KEY, "issue key")


def _document(text: str) -> dict:
    if not text.strip() or len(text) > 32_000:
        raise ValueError("Expected 1 to 32,000 characters of Jira text")
    paragraphs = [
        {"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []}
        for line in text.splitlines()
    ]
    return {"type": "doc", "version": 1, "content": paragraphs}


def _text(node: dict | str | None) -> str:
    if node is None or isinstance(node, str):
        return node or ""
    if node["type"] == "text":
        return node["text"]
    if node["type"] == "hardBreak":
        return "\n"
    separator = "" if node["type"] in ("paragraph", "heading", "codeBlock") else "\n"
    return separator.join(_text(child) for child in node.get("content", []))


def _comment_id(data: dict) -> str:
    value = data.get("id")
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise JiraError("Could not verify Jira comment ID")
    return value


def _comment(data: dict) -> Comment:
    body = data["body"]
    text = _text(body)
    # Formatting may cancel work but must never turn a quoted command into approval.
    if text.split() == ["PAM", "STOP"]:
        text = "PAM STOP"
    elif isinstance(body, dict) and (
        body.get("type") != "doc"
        or any(
            p["type"] != "paragraph"
            or any(n["type"] != "text" or n.get("marks") for n in p.get("content", []))
            for p in body.get("content", [])
        )
    ):
        text = "[formatted] " + text
    editor = (data.get("updateAuthor") or {}).get("accountId", "")
    if not editor:
        if not data.get("created") or data.get("updated") != data["created"]:
            raise JiraError("Jira comment editor could not be verified")
        editor = data["author"]["accountId"]
    return Comment(
        _comment_id(data),
        data["author"]["accountId"],
        text,
        editor,
        data["created"],
    )


def sprint_id(value: Any) -> int | None:
    # A carried issue can retain several closed sprints. Jira tracks one current or future sprint.
    if not isinstance(value, list):
        return None
    current = []
    for row in value:
        if not isinstance(row, dict) or not isinstance(row.get("state"), str):
            return None
        state = row["state"].lower()
        if state not in {"closed", "active", "future"}:
            return None
        if state != "closed":
            current.append(row)
    if len(current) != 1 or current[0]["state"].lower() != "active":
        return None
    selected = current[0].get("id")
    return selected if type(selected) is int and selected > 0 else None


def _outside_sprint(fields: dict, field: str | None) -> bool:
    """A missing or unreadable field cannot establish the absence of sprint membership."""
    if not field or field not in fields:
        return False
    entries = fields[field]
    if entries is None:
        return True
    return isinstance(entries, list) and all(
        isinstance(item, dict)
        and type(item.get("id")) is int
        and item["id"] > 0
        and isinstance(item.get("state"), str)
        and item["state"].casefold() == "closed"
        for item in entries
    )


def _issue(data: dict, field: str | None = None) -> Issue:
    try:
        fields = data["fields"]
        return Issue(
            _validate(data["key"], _KEY, "response key"),
            fields["summary"],
            _text(fields.get("description")),
            (fields.get("assignee") or {}).get("accountId", ""),
            fields["status"]["name"],
            tuple(fields.get("labels", [])),
            (fields.get("parent") or {}).get("key"),
            fields["issuetype"]["name"],
            sprint_id(fields.get(field)) if field else None,
            _outside_sprint(fields, field),
            fields["issuetype"].get("hierarchyLevel"),
        )
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise JiraError("Invalid Jira issue") from None


class JiraClient:
    def __init__(
        self,
        http: httpx.Client,
        cloud_id: str,
        token: str,
        account_id: str,
        *,
        sprint_field: str | None = None,
    ):
        _validate(cloud_id, r"(?i)[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", "cloud ID")
        _validate(token, r"[!-~]+", "service token")
        self.account_id = _validate(account_id, _ACCOUNT, "account ID")
        self.sprint_field = (
            _validate(sprint_field, r"customfield_[0-9]{1,16}", "Sprint field")
            if sprint_field is not None
            else None
        )
        self._http = http
        self._base = f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/"
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }

    def _request(
        self, method: str, path: str, expected: int = 200, *, agile: bool = False, **kwargs: Any
    ) -> Any:
        # A timeout on a write has an unknown outcome. The caller must reconcile it.
        try:
            request = httpx.Request(
                method,
                (self._base.replace("/rest/api/3/", "/rest/agile/1.0/") if agile else self._base)
                + path,
                headers=self._headers,
                extensions={"timeout": httpx.Timeout(15).as_dict()},
                **kwargs,
            )
            with closing(
                self._http.send(request, auth=None, stream=True, follow_redirects=False)
            ) as response:
                if response.status_code != expected:
                    raise JiraError(f"Jira {method} returned HTTP {response.status_code}")
                if expected == 204:
                    return None
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise JiraError("Unexpected Jira response encoding")
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    data.extend(chunk)
                    if len(data) > _MAX_BYTES:
                        raise JiraError("Jira response exceeded the size limit")
                result = json.loads(data)
                if path in ("user/assignable/search", "field"):
                    if not isinstance(result, list) or not all(isinstance(u, dict) for u in result):
                        raise JiraError("Expected a list of assignable Jira users")
                elif not isinstance(result, dict):
                    raise JiraError("Expected a Jira response object")
                return result
        except (httpx.HTTPError, ValueError, RecursionError):
            raise JiraError(f"Jira {method} failed or returned invalid JSON") from None

    def find_sprint_field(self) -> str:
        rows = self._request("GET", "field")
        keys = [
            r.get("id")
            for r in rows
            if isinstance(r.get("schema"), dict)
            and r["schema"].get("custom") == "com.pyxis.greenhopper.jira:gh-sprint"
        ]
        if len(keys) != 1:
            raise JiraError(
                "No unique Jira Software Sprint field visible. Enable sprints and check access."
            )
        return _validate(keys[0], r"customfield_[0-9]{1,16}", "Sprint field")

    def scrum_boards(self, project: str) -> list[dict]:
        project = _validate(project, _PROJECT, "project key")
        result = []
        for _ in range(_MAX_PAGES):
            data = self._request(
                "GET",
                "board",
                agile=True,
                params={
                    "projectKeyOrId": project,
                    "type": "scrum",
                    "maxResults": _PAGE_SIZE,
                    "startAt": len(result),
                },
            )
            rows = data.get("values")
            if (
                not isinstance(rows, list)
                or len(rows) > _PAGE_SIZE
                or any(type(row.get("id")) is not int or row["id"] <= 0 for row in rows)
            ):
                raise JiraError("Invalid Scrum board response")
            result.extend(rows)
            if data.get("isLast") is True:
                return result
            if not rows:
                break
        raise JiraError("Incomplete Scrum board discovery")

    def active_sprints(self, board: int) -> list[dict]:
        if type(board) is not int or board <= 0:
            raise ValueError("Invalid Scrum board")
        data = self._request(
            "GET",
            f"board/{board}/sprint",
            agile=True,
            params={"state": "active", "maxResults": _PAGE_SIZE},
        )
        rows = data.get("values")
        if (
            data.get("isLast") is not True
            or not isinstance(rows, list)
            or any(
                type(row.get("id")) is not int or row["id"] <= 0 or row.get("state") != "active"
                for row in rows
            )
        ):
            raise JiraError("Cannot verify active sprints")
        return rows

    def sprint(self, sprint: int) -> dict:
        if type(sprint) is not int or sprint <= 0:
            raise ValueError("Invalid sprint")
        data = self._request("GET", f"sprint/{sprint}", agile=True)
        if data.get("id") != sprint or data.get("state") not in {"future", "active", "closed"}:
            raise JiraError("Invalid sprint response")
        return data

    def create_sprint(self, board: int, name: str) -> dict:
        if type(board) is not int or board <= 0 or not 1 <= len(name) <= 200:
            raise ValueError("Invalid sprint details")
        data = self._request(
            "POST", "sprint", 201, agile=True, json={"name": name, "originBoardId": board}
        )
        if (
            type(data.get("id")) is not int
            or data["id"] <= 0
            or data.get("originBoardId") != board
            or data.get("state") != "future"
        ):
            raise JiraError("Sprint creation was not confirmed")
        return data

    def start_sprint(self, sprint: int, days: int) -> dict:
        if type(sprint) is not int or sprint <= 0 or type(days) is not int or not 1 <= days <= 90:
            raise ValueError("Invalid sprint duration")
        start = datetime.now(UTC)
        data = self._request(
            "POST",
            f"sprint/{sprint}",
            agile=True,
            json={
                "state": "active",
                "startDate": start.isoformat(),
                "endDate": (start + timedelta(days=days)).isoformat(),
            },
        )
        if data.get("id") != sprint or data.get("state") != "active":
            raise JiraError("Sprint start was not confirmed")
        return data

    def verify_identity(self) -> None:
        user = self._request("GET", "myself")
        if user.get("accountId") != self.account_id or user.get("active") is not True:
            raise JiraError("Jira token does not match the active agent identity")

    def verify_assignable(self, project: str) -> None:
        users = self._request(
            "GET",
            "user/assignable/search",
            params={
                "accountId": self.account_id,
                "project": _validate(project, _PROJECT, "project key"),
            },
        )
        if not any(
            u.get("accountId") == self.account_id and u.get("active") is True for u in users
        ):
            raise JiraError("Agent is not assignable in this Jira project")

    def assigned(self, project: str, status: str, limit: int = 20) -> list[Issue]:
        _validate(project, _PROJECT, "project key")
        _validate(status, r"[\w .,:&'()/+-]{1,128}", "status")
        if type(limit) is not int or not 1 <= limit <= _PAGE_SIZE * _MAX_PAGES:
            raise ValueError("Expected a Jira search limit between 1 and 500")
        query = {
            "jql": f'project = "{project}" AND assignee = currentUser() '
            f'AND status = "{status}" ORDER BY created ASC, key ASC',
            "fields": _FIELDS + ([self.sprint_field] if self.sprint_field else []),
            "maxResults": min(limit, _PAGE_SIZE),
        }
        results: dict[str, Issue] = {}
        for _ in range(_MAX_PAGES):
            page = self._request("POST", "search/jql", json=query)
            rows = page.get("issues")
            if not isinstance(rows, list) or len(rows) > _PAGE_SIZE:
                raise JiraError("Invalid Jira search results")
            for row in rows:
                issue = _issue(row, self.sprint_field)
                if not issue.key.startswith(project + "-"):
                    raise JiraError("Jira search returned an issue from another project")
                if issue.assignee == self.account_id and issue.status == status:
                    results[issue.key] = issue
                if len(results) == limit:
                    return list(results.values())
            if not page.get("nextPageToken"):
                break
            query["nextPageToken"] = page["nextPageToken"]
        return list(results.values())

    def dependency_status(self, key: str) -> str:
        """Prerequisites may be ordinary project work. Read just their status."""
        data = self._request("GET", _issue_path(key), params={"fields": "status"})
        status = data.get("fields", {}).get("status", {}).get("name")
        if data.get("key") != key or not isinstance(status, str) or not status:
            raise JiraError("Invalid dependency status")
        return status

    def issue(self, key: str) -> Issue:
        names = _FIELDS + ([self.sprint_field] if self.sprint_field else [])
        data = self._request("GET", _issue_path(key), params={"fields": ",".join(names)})
        if self.sprint_field:
            raw = data.get("fields", {}).get(self.sprint_field)
            if isinstance(raw, list) and any(isinstance(r, str) for r in raw):
                versions = self._request(
                    "GET",
                    _issue_path(key),
                    params={"fields": self.sprint_field, "expand": "versionedRepresentations"},
                )
                if versions.get("key") != key:
                    raise JiraError("Wrong issue returned for sprint verification.")
                structured = versions.get("versionedRepresentations", {}).get(self.sprint_field, {})
                if not isinstance(structured, dict) or not isinstance(structured.get("2"), list):
                    raise JiraError("Cannot verify legacy Sprint data.")
                data["fields"][self.sprint_field] = structured["2"]
        issue = _issue(data, self.sprint_field)
        if issue.key != key:
            raise JiraError("Jira issue moved or changed its key")
        return issue

    def comments(self, key: str) -> list[Comment]:
        path = _issue_path(key) + "/comment"
        found: dict[str, Comment] = {}
        total = None
        for _ in range(_MAX_PAGES):
            page = self._request(
                "GET",
                path,
                params={
                    "startAt": len(found),
                    "maxResults": _PAGE_SIZE,
                    "orderBy": "+created",
                },
            )
            if total is None:
                total = page.get("total")
            if type(total) is not int or not 0 <= total <= _PAGE_SIZE * _MAX_PAGES:
                raise JiraError("Unverifiable or excessive Jira comment count")
            if page.get("total") != total or page.get("startAt") != len(found):
                raise JiraError("Jira comments changed during pagination")
            rows = page.get("comments")
            if not isinstance(rows, list) or len(rows) > _PAGE_SIZE:
                raise JiraError("Invalid Jira comment page")
            for row in rows:
                try:
                    item = _comment(row)
                except (KeyError, TypeError, AttributeError, RecursionError):
                    raise JiraError("Invalid Jira comment") from None
                if item.id in found:
                    raise JiraError("Duplicate Jira comment across pages")
                found[item.id] = item
            if len(found) == total:
                return list(found.values())
            if not rows or len(found) > total:
                break
        raise JiraError("Cannot verify a complete Jira comment history")

    def comment(self, key: str, text: str) -> str:
        data = self._request(
            "POST", _issue_path(key) + "/comment", 201, json={"body": _document(text)}
        )
        author = data.get("author")
        if not isinstance(author, dict) or author.get("accountId") != self.account_id:
            raise JiraError("Jira comment author differs from the configured agent")
        return _comment_id(data)

    def assign(self, key: str, account_id: str) -> None:
        self._request(
            "PUT",
            _issue_path(key) + "/assignee",
            204,
            json={"accountId": _validate(account_id, _ACCOUNT, "account ID")},
        )

    def create_task(
        self,
        project: str,
        parent: str | None,
        issue_type_id: str,
        summary: str,
        description: str,
        account_id: str,
        *,
        labels: tuple[str, ...] = (),
        sprint_id: int | None = None,
    ) -> str:
        _validate(project, _PROJECT, "project key")
        if parent:
            _validate(parent, _KEY, "parent key")
            if not parent.startswith(project + "-"):
                raise ValueError("Jira parent belongs to another project")
        fields = {
            "project": {"key": project},
            "issuetype": {"id": _validate(issue_type_id, r"[1-9][0-9]*", "issue type ID")},
            "summary": _validate(summary.strip(), r"[^\r\n]{1,255}", "summary"),
            "description": _document(description),
            "assignee": {"accountId": _validate(account_id, _ACCOUNT, "account ID")},
        }
        if parent:
            fields["parent"] = {"key": parent}
        if labels:
            fields["labels"] = [_validate(x, r"[a-zA-Z0-9_-]{1,120}", "label") for x in labels]
        if sprint_id is not None:
            if type(sprint_id) is not int or sprint_id <= 0 or not self.sprint_field:
                raise ValueError("A valid Sprint field and ID are required")
            fields[self.sprint_field] = sprint_id
        data = self._request("POST", "issue", 201, json={"fields": fields})
        key = data.get("key")
        if (
            not isinstance(key, str)
            or not re.fullmatch(_KEY, key)
            or not key.startswith(project + "-")
        ):
            raise JiraError("Could not verify the newly created Jira issue")
        return key
