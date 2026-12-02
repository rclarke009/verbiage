"""
Retrieval: top-k chunks by similarity to the query vector.
Uses Postgres pgvector when available; retrieve_top_k_in_memory for tests/fallback.
"""

import re
from dataclasses import dataclass
from typing import Literal

from app.models import RetrievedChunk
from app.db import get_document_source_fields, get_embeddings_for_retrieval, retrieve_top_k_pg, retrieve_top_k_lexical_pg
from app.similarity import cosine_similarity
from app.source_url import resolved_source_url


def retrieve_top_k(
    conn,
    query_vec,
    top_k,
    doc_id=None,
    embedding_model: str | None = None,
    report_type: str | None = None,
    untyped_only: bool = False,
) -> list[RetrievedChunk]:
    """Postgres similarity search over the shared library; returns top_k chunks as RetrievedChunk."""
    rows = retrieve_top_k_pg(
        conn,
        query_vec,
        top_k,
        doc_id,
        embedding_model=embedding_model,
        report_type=report_type,
        untyped_only=untyped_only,
    )
    return [
        RetrievedChunk(
            chunk_id=chunk_id,
            doc_id=doc_id_val,
            score=score,
            content_snippet=content,
            document_title=title,
            source=src,
            source_url=resolved_source_url(src, doc_id_val, src_url),
            section_label=section_label,
            report_type=report_type_val,
        )
        for chunk_id, doc_id_val, score, content, title, src, src_url, section_label, report_type_val in rows
    ]


def retrieve_top_k_in_memory(
    conn, query_vec, top_k, doc_id=None, embedding_model: str | None = None
) -> list[RetrievedChunk]:
    """In-memory similarity (get_embeddings + cosine_similarity). For tests/fallback."""
    all_candidates = get_embeddings_for_retrieval(conn, doc_id)
    candidates = all_candidates[:5000]
    scored: list[tuple[float, str, str, str]] = []
    for chunk_id, doc_id_val, vector, content in candidates:
        score = cosine_similarity(query_vec, vector)
        scored.append((score, chunk_id, doc_id_val, content))
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:top_k]
    if not top:
        return []
    unique_ids = list({t[2] for t in top})
    meta = get_document_source_fields(conn, unique_ids)
    out: list[RetrievedChunk] = []
    for score, chunk_id, doc_id_val, content in top:
        title, src, src_url = meta.get(doc_id_val, (None, None, None))
        out.append(
            RetrievedChunk(
                chunk_id=chunk_id,
                doc_id=doc_id_val,
                score=score,
                content_snippet=content,
                document_title=title,
                source=src,
                source_url=resolved_source_url(src, doc_id_val, src_url),
            )
        )
    return out

# A *deliberately quoted phrase* signals exact-match intent. Double quotes
# (straight or curly) count anywhere; single quotes count only at word
# boundaries, so contractions and possessives ("what's", "owner's") are NOT
# mistaken for quoting. Both quote marks must be balanced — a lone stray quote
# does not trigger lexical routing.
_QUOTED_PHRASE = re.compile(
    "[\"\u201c][^\"\u201d]+[\"\u201d]"  # "double" or “curly” double-quoted span
    "|(?:^|(?<=\\s))['\u2018][^'\u2019]+['\u2019](?=\\s|$)"  # 'single'/‘curly’ at word boundaries
)


def resolve_auto_mode(question: str) -> Literal["vector", "lexical", "hybrid"]:
    """Pick a concrete retrieval mode for the ``auto`` request mode based on query shape.

    Conservative policy for the storm-report domain: short exact-term / identifier-style
    lookups route to ``lexical``; everything else routes to ``hybrid``. Pure ``vector`` is
    never returned because hybrid (RRF) subsumes it on recall, so auto stays safe by default.

    A query is treated as a short exact-term lookup when it either:
      * contains an explicit balanced quoted phrase (e.g. ``find "hail damage"``), or
      * is <= 2 whitespace tokens (e.g. ``torn shingles``, ``WY-2024``).

    Apostrophes inside words (contractions/possessives like ``what's``) are NOT treated as
    quoting, so natural-language questions stay on ``hybrid``.
    """
    text = (question or "").strip()
    if not text:
        return "hybrid"
    if _QUOTED_PHRASE.search(text):
        return "lexical"
    if len(text.split()) <= 2:
        return "lexical"
    return "hybrid"


_QUOTE_CHARS = "\"\u201c\u201d'\u2018\u2019"

# Polite openers that precede provide/give/show/find/tell (will/can you please…).
_POLITE_OPENER = r"(?:(?:will|would|can|could)\s+you\s+)?(?:please\s+)?"

# Nouns that request excerpts rather than naming a storm-damage topic.
_REQUEST_NOUNS = r"quotes?|text|passages?|excerpts?|info(?:rmation)?|details?|examples?"

# Instructional wrappers that dilute embeddings / AND-kill lexical search.
# Conservative: do not strip "What … was found at …" gold-style questions.
_INSTRUCTIONAL_PREFIX = re.compile(
    r"^(?:"
    rf"{_POLITE_OPENER}(?:provide|give|show|find)\s+"
    rf"(?:{_REQUEST_NOUNS})?\s*"
    r"(?:about|on|regarding|for|from(?:\s+a\s+report)?(?:\s+about)?)?\s*"
    r"|"
    rf"{_POLITE_OPENER}tell\s+me\s+(?:more\s+)?(?:about\s+)?"
    r"|"
    rf"looking\s+for\s+(?:{_REQUEST_NOUNS})?\s*(?:about|on)?\s*"
    r"|"
    # Mid/shorthand: "quotes about hail damage" (no provide/give verb).
    rf"(?:{_REQUEST_NOUNS})\s+(?:about|on|regarding|for)\s+"
    r"|"
    r"(?:any\s+)?(?:signs|evidence)\s+of\s+"
    r")",
    re.IGNORECASE,
)

# Trailing corpus fillers left after stripping instructional prefixes.
_CORPUS_FILLER_SUFFIX = re.compile(
    r"\s+(?:from|in)\s+(?:our|the)\s+(?:reports?|corpus|documents?)\s*$",
    re.IGNORECASE,
)

# Trailing request fillers: "hail damage quote please", "hail damage quotes".
_REQUEST_FILLER_SUFFIX = re.compile(
    rf"\s+(?:(?:{_REQUEST_NOUNS})(?:\s+please)?|please)\s*$",
    re.IGNORECASE,
)


# A reply that only asks for another batch, with no new topic words.
_CONTINUATION_ONLY = re.compile(
    r"(?:more(?:\s+like\s+(?:this|these|that|those))?|"
    r"different(?:\s+(?:ones|properties|reports|passages|examples))?|"
    r"others?|other(?:\s+(?:ones|properties|reports|examples|passages))?|"
    r"another|give me more|show(?:\s+me)?\s+more)\.?",
    re.IGNORECASE,
)


def retrieval_text_for_follow_up(question: str, follow_up: str | None) -> str:
    """Text to embed for a reply.

    Short continuations ("more", "different properties") stay on the original
    question. A reply that names a further constraint is appended, and the
    caller still runs ``normalize_retrieval_query`` so request wording drops out.
    """
    base = (question or "").strip()
    extra = (follow_up or "").strip()
    if not extra or _CONTINUATION_ONLY.fullmatch(extra):
        return base
    extra_topic = normalize_retrieval_query(extra)
    if not extra_topic:
        return base
    if not base:
        return extra_topic
    return f"{base}\n{extra_topic}"


def normalize_retrieval_query(question: str) -> str:
    """Topic text for embed + lexical search (prompt still uses the original question).

    Prefer explicit quoted phrases; otherwise strip a small set of instructional
    prefixes and trailing corpus / request fillers so hybrid cosine stays above the
    relevance gate for in-corpus topics (and short topics can route to lexical via
    auto). Returns the original string when stripping would empty it.
    """
    text = (question or "").strip()
    if not text:
        return text
    phrases = [m.strip(_QUOTE_CHARS).strip() for m in _QUOTED_PHRASE.findall(text)]
    phrases = [p for p in phrases if p]
    if phrases:
        return " ".join(phrases)
    stripped = _INSTRUCTIONAL_PREFIX.sub("", text, count=1)
    stripped = _CORPUS_FILLER_SUFFIX.sub("", stripped)
    stripped = _REQUEST_FILLER_SUFFIX.sub("", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped if stripped else text


def lexical_query_text(question: str) -> str:
    """Text to feed the lexical retriever for a query.

    Delegates to ``normalize_retrieval_query``: quoted phrases become the search
    terms; unquoted instructional wrappers are stripped so
    ``websearch_to_tsquery`` does not AND away every hit.
    """
    return normalize_retrieval_query(question)


def retrieve_top_k_lexical(
    conn,
    query_text: str,
    top_k: int,
    doc_id: str | None = None,
    report_type: str | None = None,
    untyped_only: bool = False,
) -> list[RetrievedChunk]:
    """Postgres full-text (lexical) search; returns top_k chunks as RetrievedChunk.

    score is ts_rank (NOT comparable to the cosine scores from retrieve_top_k).
    """
    rows = retrieve_top_k_lexical_pg(
        conn,
        query_text,
        top_k,
        doc_id,
        report_type=report_type,
        untyped_only=untyped_only,
    )
    return [
        RetrievedChunk(
            chunk_id=chunk_id,
            doc_id=doc_id_val,
            score=score,
            content_snippet=content,
            document_title=title,
            source=src,
            source_url=resolved_source_url(src, doc_id_val, src_url),
            section_label=section_label,
            report_type=report_type_val,
        )
        for chunk_id, doc_id_val, score, content, title, src, src_url, section_label, report_type_val in rows
    ]

@dataclass
class FusedHit:
    """One fused result plus the component scores that produced it.

    ``chunk.score`` holds the RRF score (same value as ``rrf_score``).
    ``cosine_score``/``lexical_score`` are ``None`` when that retriever did not
    surface the chunk (vector-only or lexical-only hit) — never coerced to 0.0,
    so downstream metrics can distinguish "absent" from "scored zero".
    """

    chunk: RetrievedChunk
    rrf_score: float
    cosine_score: float | None = None
    lexical_score: float | None = None
    vector_rank: int | None = None
    lexical_rank: int | None = None


def _rrf_fuse(
    vector_hits: list[RetrievedChunk],
    lexical_hits: list[RetrievedChunk],
    top_k: int,
    k: int = 60,
) -> list[FusedHit]:
    """Reciprocal Rank Fusion of the vector and lexical lists, keyed by chunk_id.

    Each list contributes 1 / (k + rank) (rank is 1-based) to a chunk's RRF score.
    Component scores are retained: cosine from the vector list, ts_rank from the
    lexical list. A chunk present in only one list keeps the other as None.
    The returned chunk's ``score`` is the RRF score, not cosine/ts_rank.
    """
    rrf_scores: dict[str, float] = {}
    cosine_scores: dict[str, float] = {}
    lexical_scores: dict[str, float] = {}
    vector_ranks: dict[str, int] = {}
    lexical_ranks: dict[str, int] = {}
    chunk_by_id: dict[str, RetrievedChunk] = {}

    for rank, hit in enumerate(vector_hits, start=1):
        rrf_scores[hit.chunk_id] = rrf_scores.get(hit.chunk_id, 0.0) + 1.0 / (k + rank)
        cosine_scores[hit.chunk_id] = hit.score
        vector_ranks[hit.chunk_id] = rank
        chunk_by_id.setdefault(hit.chunk_id, hit)

    for rank, hit in enumerate(lexical_hits, start=1):
        rrf_scores[hit.chunk_id] = rrf_scores.get(hit.chunk_id, 0.0) + 1.0 / (k + rank)
        lexical_scores[hit.chunk_id] = hit.score
        lexical_ranks[hit.chunk_id] = rank
        chunk_by_id.setdefault(hit.chunk_id, hit)

    ranked = sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)
    out: list[FusedHit] = []
    for chunk_id, rrf_score in ranked[:top_k]:
        out.append(
            FusedHit(
                chunk=chunk_by_id[chunk_id].model_copy(update={"score": rrf_score}),
                rrf_score=rrf_score,
                cosine_score=cosine_scores.get(chunk_id),
                lexical_score=lexical_scores.get(chunk_id),
                vector_rank=vector_ranks.get(chunk_id),
                lexical_rank=lexical_ranks.get(chunk_id),
            )
        )
    return out


def retrieve_top_k_hybrid(
    conn,
    query_vec,
    query_text: str,
    top_k: int,
    doc_id: str | None = None,
    embedding_model: str | None = None,
    candidate_k: int | None = None,
    rrf_k: int = 60,
    report_type: str | None = None,
    untyped_only: bool = False,
) -> list[FusedHit]:
    """Hybrid retrieval: fuse vector + lexical results with RRF, return top_k FusedHits.

    Pulls a larger candidate pool from each retriever (``candidate_k``) so the
    fusion has room to rerank, then trims to ``top_k``. Each FusedHit carries the
    RRF score plus the cosine/ts_rank components for metrics and debugging.
    ``report_type`` restricts both retrievers to that document type before fusion.
    """
    pool = candidate_k or max(top_k * 4, 20)
    vector_hits = retrieve_top_k(
        conn,
        query_vec,
        pool,
        doc_id,
        embedding_model=embedding_model,
        report_type=report_type,
        untyped_only=untyped_only,
    )
    lexical_hits = retrieve_top_k_lexical(
        conn,
        query_text,
        pool,
        doc_id,
        report_type=report_type,
        untyped_only=untyped_only,
    )
    return _rrf_fuse(vector_hits, lexical_hits, top_k, k=rrf_k)