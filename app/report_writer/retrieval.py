"""Hybrid retrieval for Report Writer (gate applied separately in graph)."""

from __future__ import annotations

import asyncio

from app.models import RetrievedChunk
from app.retrieval import (
    FusedHit,
    lexical_query_text,
    normalize_retrieval_query,
    resolve_auto_mode,
    retrieve_top_k,
    retrieve_top_k_hybrid,
    retrieve_top_k_lexical,
)

MIN_FILTERED_CHUNKS = 3


async def _rerank_chunks(
    question: str,
    chunks: list[RetrievedChunk],
    top_k: int,
    reranker,
) -> list[RetrievedChunk]:
    if not chunks:
        return []
    if reranker is None or len(chunks) <= 1:
        return chunks[:top_k]
    payload = [{"content": c.content_snippet, "_chunk": c} for c in chunks]
    ranked = await asyncio.to_thread(reranker.rerank, question, payload, top_k)
    return [d["_chunk"] for d in ranked]


async def retrieve_similar_chunks(
    conn,
    query: str,
    *,
    query_vec: list[float],
    embedding_model: str | None,
    reranker,
    top_k: int = 8,
    report_type: str | None = None,
) -> tuple[list[RetrievedChunk], float | None]:
    """Retrieve candidates; return (chunks, best_cosine) for the gate node.

    When report_type is set, both retrievers are filtered to that type before
    the top-k limit. If fewer than MIN_FILTERED_CHUNKS come back, untyped
    documents are appended. Other report types are never pulled in. best_cosine
    is the best cosine in that same pool, so a neighbor of another type cannot
    pass the gate.
    """
    pool_k = max(top_k * 4, 20) if reranker is not None else top_k
    retrieval_q = normalize_retrieval_query(query)

    def _run_retrieval(
        type_filter: str | None,
        *,
        untyped_only: bool = False,
    ) -> tuple[list[RetrievedChunk], float | None]:
        mode = resolve_auto_mode(retrieval_q)

        def _hybrid() -> tuple[list[RetrievedChunk], float | None]:
            fused: list[FusedHit] = retrieve_top_k_hybrid(
                conn,
                query_vec,
                lexical_query_text(retrieval_q),
                pool_k,
                None,
                embedding_model=embedding_model,
                report_type=type_filter,
                untyped_only=untyped_only,
            )
            cosines = [h.cosine_score for h in fused if h.cosine_score is not None]
            best = max(cosines) if cosines else None
            return [h.chunk for h in fused], best

        if mode == "hybrid":
            return _hybrid()
        if mode == "lexical":
            candidates = retrieve_top_k_lexical(
                conn,
                lexical_query_text(retrieval_q),
                pool_k,
                None,
                report_type=type_filter,
                untyped_only=untyped_only,
            )
            if not candidates:
                return _hybrid()
            return candidates, None
        candidates = retrieve_top_k(
            conn,
            query_vec,
            pool_k,
            None,
            embedding_model=embedding_model,
            report_type=type_filter,
            untyped_only=untyped_only,
        )
        scores = [c.score for c in candidates]
        return candidates, (max(scores) if scores else None)

    candidates, best_cosine = await asyncio.to_thread(
        _run_retrieval, report_type, untyped_only=False
    )
    ranked = await _rerank_chunks(query, candidates, top_k, reranker)
    if report_type and len(ranked) < MIN_FILTERED_CHUNKS:
        extra, extra_cosine = await asyncio.to_thread(
            _run_retrieval, None, untyped_only=True
        )
        extra_ranked = await _rerank_chunks(query, extra, top_k, reranker)
        seen = {c.chunk_id for c in ranked}
        for chunk in extra_ranked:
            if chunk.chunk_id in seen:
                continue
            ranked.append(chunk)
            seen.add(chunk.chunk_id)
            if len(ranked) >= top_k:
                break
        cosines = [score for score in (best_cosine, extra_cosine) if score is not None]
        best_cosine = max(cosines) if cosines else None
    return ranked, best_cosine
