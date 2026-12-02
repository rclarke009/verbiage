"""Keep the best retrieved passage per property so copies of one job don't fill Search."""

from __future__ import annotations

import re

from app.address_match import extract_street_line, normalize_street_address
from app.models import RetrievedChunk

# Trailing filename words that are not part of the street ("1737 SE Hammerly draft"
# and "1737 SE Hammerly full resolution" share a property).
_TITLE_STOP = frozenset({
    "draft",
    "full",
    "resolution",
    "signed",
    "pdf",
    "copy",
    "final",
    "complete",
    "revised",
    "revision",
    "version",
    "unsigned",
    "preliminary",
    "redline",
    "redlined",
    "scan",
    "scanned",
})

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def title_street_key(title: str | None) -> str | None:
    """House number plus the street words that follow it, or None when the title has neither."""
    tokens = _TOKEN_RE.findall((title or "").lower())
    for i, tok in enumerate(tokens):
        if not tok.isdigit():
            continue
        street: list[str] = []
        for nxt in tokens[i + 1:]:
            if nxt in _TITLE_STOP or nxt.isdigit():
                break
            street.append(nxt)
        if not street:
            continue
        normalized = normalize_street_address(" ".join([tok, *street]))
        if normalized:
            return normalized
    return None


def property_key(address: str | None, title: str | None, doc_id: str) -> str:
    """Stable property identity: normalized street line, else title street, else the document."""
    street = normalize_street_address(extract_street_line(address or ""))
    if street:
        return f"addr:{street}"
    from_title = title_street_key(title)
    if from_title:
        return f"title:{from_title}"
    return f"doc:{doc_id}"


def drop_excluded_properties(
    chunks: list[RetrievedChunk],
    addresses_by_doc: dict[str, str | None],
    excluded_doc_ids: list[str],
    titles_by_doc: dict[str, str | None] | None = None,
) -> list[RetrievedChunk]:
    """Drop every chunk whose property matches an already-shown document.

    A second PDF of the same street is the same property, so excluding one
    doc id removes the copies too.
    """
    titles = titles_by_doc or {}
    excluded = {
        property_key(addresses_by_doc.get(doc_id), titles.get(doc_id), doc_id)
        for doc_id in excluded_doc_ids
        if doc_id
    }
    if not excluded:
        return chunks
    return [
        chunk
        for chunk in chunks
        if property_key(
            addresses_by_doc.get(chunk.doc_id),
            chunk.document_title or titles.get(chunk.doc_id),
            chunk.doc_id,
        )
        not in excluded
    ]


def keep_best_passage_per_property(
    chunks: list[RetrievedChunk],
    addresses_by_doc: dict[str, str | None],
    top_k: int,
) -> list[RetrievedChunk]:
    """Walk rank order and keep the first chunk for each property, up to top_k."""
    seen: set[str] = set()
    kept: list[RetrievedChunk] = []
    for chunk in chunks:
        key = property_key(
            addresses_by_doc.get(chunk.doc_id),
            chunk.document_title,
            chunk.doc_id,
        )
        if key in seen:
            continue
        seen.add(key)
        kept.append(chunk)
        if len(kept) >= top_k:
            break
    return kept
