"""Reviewable text-only Confluence updates. Never reserialize existing storage."""

import html
import json
import re
import unicodedata
from html.entities import name2codepoint
from xml.parsers import expat

# Confluence storage is an XML fragment with HTML entities and custom macro tags.
# Only fixed numeric character definitions go in the parser's synthetic prologue.
_ENTITY = "".join(
    f'<!ENTITY {name} "&#{cp};">'
    for name, cp in name2codepoint.items()
    if name not in {"amp", "lt", "gt", "quot", "apos"}
)
_PREFIX = f"<!DOCTYPE body [{_ENTITY}]><body>".encode()
_BLOCKS = frozenset("p br div li h1 h2 h3 h4 h5 h6 tr th td hr blockquote pre".split())
_HIDDEN = frozenset("script style template iframe object svg noscript".split())
_LAYOUT = frozenset({"ac:layout", "ac:layout-section", "ac:layout-cell"})
_PLAIN = re.compile(rb"""<p(?:\s+local-id=(?:"[\w-]+"|'[\w-]+'))?\s*>([^<]*)""")
_RISK = re.compile(
    r"<\s*[/!?a-z]|\b(?:https?|ftp|data|file|javascript|mailto):|"
    r"\bPAM[\W_]+(?:RUN|PLAN|DOCS?|STOP|PUBLISH|APPLY|APPROVE)\b|"
    r"\b(?:Bearer\s+\S+|ATATT\w+|ATCTT\w+|github_pat_\S+|sk-(?:proj-|svcacct-)\S+)",
    re.I,
)


def _scan(storage: str) -> tuple[str, list[tuple[str, int, int]]]:
    if not isinstance(storage, str) or len(storage) > 1_048_576:
        raise ValueError("Unsupported page size")
    parser = expat.ParserCreate()
    depth = hidden = 0
    start = fragment = 0
    parts, paragraphs = [], []

    def open_tag(tag, attrs):
        nonlocal depth, hidden, start, fragment
        depth += 1
        if depth > 128:
            raise ValueError("Excessive page nesting")
        if hidden or (":" in tag and tag not in _LAYOUT) or tag.lower() in _HIDDEN:
            if not hidden:
                parts.append(" ")
            hidden += 1
            return
        if tag in _BLOCKS:
            parts.append("\n")
        if depth == 2 and tag == "p":
            start = parser.CurrentByteIndex - len(_PREFIX)
            fragment = len(parts)

    def close_tag(tag):
        nonlocal depth, hidden
        if hidden:
            hidden -= 1
        else:
            if depth == 2 and tag == "p":
                end = parser.CurrentByteIndex - len(_PREFIX)
                # A single text node only. Preserve local-id and both tags byte-for-byte.
                match = _PLAIN.fullmatch(raw, start, end)
                if match:
                    paragraphs.append(("".join(parts[fragment:]), match.start(1), end))
            if tag in _BLOCKS:
                parts.append("\n")
        depth -= 1

    parser.StartElementHandler = open_tag
    parser.EndElementHandler = close_tag
    parser.CharacterDataHandler = lambda text: None if hidden else parts.append(text)
    try:
        raw = storage.encode("utf-8")
        parser.Parse(_PREFIX + raw + b"</body>", True)
    except (expat.ExpatError, UnicodeError):
        raise ValueError("Unsupported Confluence storage") from None
    text = "\n".join(line.strip() for line in "".join(parts).splitlines() if line.strip())
    return text, paragraphs


def extract(storage: str) -> str:
    """Visible text for review, omitting macro bodies, attributes and comments."""
    return _scan(storage)[0]


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate proposal field")
    return result


def _plain(value, *, multiline=False):
    if not isinstance(value, str) or not 1 <= len(value) <= 4000 or value != value.strip():
        raise ValueError("Expected a plain nonempty paragraph")
    normal = unicodedata.normalize("NFKC", value)
    if _RISK.search(normal) or any(
        (unicodedata.category(char).startswith("C") or char in "\u2028\u2029\ufffc")
        and not (multiline and char == "\n")
        for char in normal
    ):
        raise ValueError("Unsupported proposal text")
    return value


def render(storage: str, response: str) -> tuple[str, str]:
    """Return the exact storage to send and a local plain-text review, without network access."""
    if not isinstance(response, str) or len(response) > 32768:
        raise ValueError("Unsupported proposal size")
    try:
        proposal = json.loads(response, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("Expected one JSON proposal") from None
    action = proposal.get("action") if isinstance(proposal, dict) else None
    if action not in ("answer", "append", "replace"):
        raise ValueError("Unknown proposal action")
    fields = {"action", "text", "old"} if action == "replace" else {"action", "text"}
    if set(proposal) != fields:
        raise ValueError("Unexpected proposal fields")
    text = _plain(proposal["text"], multiline=action == "answer")
    visible, paragraphs = _scan(storage)
    if action == "answer":
        return storage, f"Read-only answer\n{text}"
    escaped = html.escape(text, quote=False)
    if action == "append":
        return storage + f"<p>{escaped}</p>", f"Append one paragraph at the end\n+ {text}"
    old = _plain(proposal["old"])
    matches = [(start, end) for value, start, end in paragraphs if value == old]
    if len(matches) != 1 or visible.splitlines().count(old) != 1 or old.split() == text.split():
        raise ValueError("Expected one unique and changed plain top-level paragraph")
    start, end = matches[0]
    raw = storage.encode("utf-8")
    updated = raw[:start].decode() + escaped + raw[end:].decode()
    return updated, f"Replace one paragraph\n- {old}\n+ {text}"
