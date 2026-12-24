"""Confluence Cloud. Read a published page and update the reviewed version in place."""

import json
import re
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field

import httpx

_ID = r"[1-9][0-9]{0,18}"
_CLOUD = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
MAX_STORAGE_BYTES = 512 * 1024


class ConfluenceError(RuntimeError):
    """The operation failed or its outcome could not be verified."""


@dataclass(frozen=True, slots=True)
class Page:
    id: str
    space_id: str
    title: str = field(repr=False)
    version: int
    storage: str = field(repr=False)


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _storage(text):
    if not isinstance(text, str) or len(text.encode("utf-8", "surrogatepass")) > MAX_STORAGE_BYTES:
        raise ConfluenceError("Missing or oversized Confluence storage body.")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", text):
        raise ConfluenceError("Invalid characters in Confluence storage body.")
    return text


def _metadata(data, page_id, space_id):
    space = data.get("spaceId")
    title = data.get("title")
    version = data.get("version")
    if (
        data.get("id") != page_id
        or not _matches(space, _ID)
        or (space_id is not None and space != space_id)
        or data.get("status") != "current"
        or data.get("subtype") not in (None, "", "page", "standard")
        or data.get("subType") not in (None, "", "page", "standard")
        or data.get("isLive")
        or data.get("isDraft")
        or data.get("hasDraft")
        or not isinstance(title, str)
        or not title.strip()
        or len(title) > 1024
        or re.search(r"[\x00-\x1f\ud800-\udfff]", title)
        or not isinstance(version, dict)
        or type(version.get("number")) is not int
        or version["number"] < 1
    ):
        raise ConfluenceError("Expected the selected published Confluence page and space.")
    return space, title, version["number"]


class Confluence:
    def __init__(self, http: httpx.Client, cloud_id: str, token: str, account_id: str):
        if not (
            _matches(cloud_id, _CLOUD)
            and _matches(token, r"[!-~]{1,4096}")
            and _matches(account_id, r"[A-Za-z0-9._:-]{1,128}")
        ):
            raise ConfluenceError("Invalid Confluence site, token or account ID.")
        self._http = http
        self._base = f"https://api.atlassian.com/ex/confluence/{cloud_id}/wiki/"
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        self.account_id = account_id

    def _request(self, method, path, **kwargs):
        # Standalone requests omit client cookies, auth and query defaults. Never follow redirects.
        try:
            req = httpx.Request(
                method,
                self._base + path,
                headers=self._headers,
                extensions={"timeout": httpx.Timeout(20).as_dict()},
                **kwargs,
            )
            with closing(
                self._http.send(req, auth=None, stream=True, follow_redirects=False)
            ) as resp:
                if resp.status_code != 200:
                    raise ConfluenceError(f"Confluence {method} returned HTTP {resp.status_code}.")
                if resp.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ConfluenceError("Unexpected Confluence response encoding.")
                raw = bytearray()
                for chunk in resp.iter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > 4 * 1024 * 1024:
                        raise ConfluenceError("Confluence response exceeded the size limit.")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise ConfluenceError("Invalid Confluence response.")
                return result
        except (httpx.HTTPError, ValueError, RecursionError, OSError):
            raise ConfluenceError(f"Confluence {method} failed or returned invalid JSON.") from None

    def verify_identity(self) -> None:
        user = self._request("GET", "rest/api/user/current")
        if user.get("accountId") != self.account_id or user.get("active") is False:
            raise ConfluenceError("The Confluence identity does not match this Jira agent.")

    def page(self, page_id: str, space_id: str | None = None) -> Page:
        if not _matches(page_id, _ID) or (space_id is not None and not _matches(space_id, _ID)):
            raise ConfluenceError("Invalid Confluence page or space ID.")
        data = self._request("GET", f"api/v2/pages/{page_id}", params={"body-format": "storage"})
        space, title, version = _metadata(data, page_id, space_id)
        body = data.get("body")
        storage = body.get("storage") if isinstance(body, dict) else None
        if not isinstance(storage, dict) or storage.get("representation", "storage") != "storage":
            raise ConfluenceError("Expected Confluence storage format.")
        return Page(page_id, space, title, version, _storage(storage.get("value")))

    def update(
        self, page: Page, storage: str, *, before_write: Callable[[], None] | None = None
    ) -> int:
        """No retry on failure. A lost PUT response requires a history check."""
        if not _storage(storage).strip() or storage == page.storage:
            raise ConfluenceError("Expected a changed, nonempty Confluence body.")
        self.verify_identity()
        if self.page(page.id, page.space_id) != page:
            raise ConfluenceError("Confluence page changed. Review the current version.")
        version = page.version + 1
        payload = {
            "id": page.id,
            "status": "current",
            "title": page.title,
            "body": {"representation": "storage", "value": storage},
            "version": {"number": version},
        }
        if before_write is not None:
            before_write()
        result = self._request("PUT", f"api/v2/pages/{page.id}", json=payload)
        if _metadata(result, page.id, page.space_id) != (page.space_id, page.title, version):
            raise ConfluenceError("Unexpected Confluence update result. Check page history.")
        return version
