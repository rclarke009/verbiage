"""Property diversity: one passage per job, with a title fallback and a doc-locked bypass."""

import asyncio

import app.main as main
from app.models import AskRequest, RetrievedChunk
from app.property_diversity import drop_excluded_properties, keep_best_passage_per_property


def _chunk(
    chunk_id: str,
    doc_id: str,
    *,
    title: str | None = None,
    score: float = 0.9,
) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        doc_id=doc_id,
        score=score,
        content_snippet=chunk_id,
        document_title=title,
    )


def test_same_address_collapses_to_one_chunk_per_property():
    hammerly = "1737 SE Hammerly Blvd, Houston, TX 77001"
    chunks = [
        _chunk("h1", "hammerly-draft", score=0.9),
        _chunk("h2", "hammerly-full", score=0.8),
        _chunk("h3", "hammerly-signed", score=0.7),
        _chunk("rice", "rice", score=0.6),
        _chunk("cashew", "cashew", score=0.5),
    ]
    addresses = {
        "hammerly-draft": hammerly,
        "hammerly-full": "1737 Southeast Hammerly Boulevard",
        "hammerly-signed": hammerly,
        "rice": "10 Rice St",
        "cashew": "20 Cashew Ln, Tampa, FL",
    }

    kept = keep_best_passage_per_property(chunks, addresses, top_k=3)

    assert [c.chunk_id for c in kept] == ["h1", "rice", "cashew"]


def test_hammerly_titles_without_address_collapse():
    chunks = [
        _chunk("draft", "doc-draft", title="1737 SE Hammerly draft"),
        _chunk("full", "doc-full", title="1737 SE Hammerly full resolution"),
        _chunk("palm", "doc-palm", title="500 Palm Bay Rd signed"),
    ]
    kept = keep_best_passage_per_property(chunks, {}, top_k=3)
    assert [c.chunk_id for c in kept] == ["draft", "palm"]


def test_missing_address_and_title_keeps_each_document():
    chunks = [
        _chunk("a1", "doc-a"),
        _chunk("a2", "doc-a"),
        _chunk("b1", "doc-b"),
    ]
    kept = keep_best_passage_per_property(chunks, {}, top_k=3)
    assert [c.chunk_id for c in kept] == ["a1", "b1"]


def test_retrieve_for_ask_doc_id_keeps_several_passages(monkeypatch):
    chunks = [
        _chunk("a", "hammerly", title="1737 SE Hammerly draft", score=0.9),
        _chunk("b", "hammerly", title="1737 SE Hammerly draft", score=0.8),
        _chunk("c", "hammerly", title="1737 SE Hammerly draft", score=0.7),
    ]
    captured: dict = {}

    def fake_vector(conn, query_vec, top_k, doc_id=None, embedding_model=None, report_type=None):
        captured["top_k"] = top_k
        captured["doc_id"] = doc_id
        return chunks

    monkeypatch.setattr(main, "retrieve_top_k", fake_vector)
    monkeypatch.setattr(main, "record_retrieval_scores", lambda *a, **k: None)

    req = AskRequest(question="wind damage", retrieval_mode="vector", top_k=3, doc_id="hammerly")
    out = asyncio.run(main._retrieve_for_ask(None, req, [0.0], "model", "sync", None))

    assert captured["top_k"] == 3
    assert captured["doc_id"] == "hammerly"
    assert [c.chunk_id for c in out.chunks] == ["a", "b", "c"]


def test_retrieve_for_ask_ranks_wide_pool_before_property_filter(monkeypatch):
    """Duplicates that lead the list must not crowd out later streets."""
    chunks = [
        _chunk("h1", "hammerly-draft", score=0.99),
        _chunk("h2", "hammerly-full", score=0.98),
        _chunk("h3", "hammerly-signed", score=0.97),
        _chunk("rice", "rice", score=0.5),
        _chunk("cashew", "cashew", score=0.4),
        _chunk("gulf", "gulf", score=0.3),
    ]
    captured: dict = {}

    def fake_vector(conn, query_vec, top_k, doc_id=None, embedding_model=None, report_type=None):
        captured["top_k"] = top_k
        return chunks

    class _KeepOrder:
        def __init__(self) -> None:
            self.top_k = None

        def rerank(self, query, candidates, top_k):
            self.top_k = top_k
            return candidates[:top_k]

    reranker = _KeepOrder()
    monkeypatch.setattr(main, "retrieve_top_k", fake_vector)
    monkeypatch.setattr(main, "record_retrieval_scores", lambda *a, **k: None)
    monkeypatch.setattr(
        main,
        "get_document_addresses",
        lambda conn, doc_ids: {
            "hammerly-draft": "1737 SE Hammerly Blvd",
            "hammerly-full": "1737 SE Hammerly Blvd",
            "hammerly-signed": "1737 SE Hammerly Blvd",
            "rice": "10 Rice St",
            "cashew": "20 Cashew Ln",
            "gulf": "88 Gulf Breeze Dr",
        },
    )

    req = AskRequest(question="architectural shingles and wind", retrieval_mode="vector", top_k=3)
    out = asyncio.run(main._retrieve_for_ask(object(), req, [0.0], "model", "sync", reranker))

    assert captured["top_k"] == 40  # max(3 * 8, 40)
    assert reranker.top_k == len(chunks)  # whole pool ranked, not trimmed to 3 first
    assert [c.chunk_id for c in out.chunks] == ["h1", "rice", "cashew"]


def test_drop_excluded_title_removes_the_other_copy_of_that_street():
    chunks = [
        _chunk("full", "doc-full", title="1737 SE Hammerly full resolution"),
        _chunk("palm", "doc-palm", title="500 Palm Bay Rd signed"),
    ]
    kept = drop_excluded_properties(
        chunks,
        {},
        ["doc-draft"],
        {"doc-draft": "1737 SE Hammerly draft"},
    )
    assert [c.chunk_id for c in kept] == ["palm"]


def test_retrieve_for_ask_skips_excluded_property_and_widens_pool(monkeypatch):
    chunks = [
        _chunk("h1", "hammerly-draft", title="1737 SE Hammerly draft", score=0.99),
        _chunk("h2", "hammerly-full", title="1737 SE Hammerly full resolution", score=0.98),
        _chunk("rice", "rice", title="10 Rice St", score=0.5),
        _chunk("cashew", "cashew", title="20 Cashew Ln", score=0.4),
    ]
    captured: dict = {}

    def fake_vector(conn, query_vec, top_k, doc_id=None, embedding_model=None, report_type=None):
        captured["top_k"] = top_k
        return chunks

    monkeypatch.setattr(main, "retrieve_top_k", fake_vector)
    monkeypatch.setattr(main, "record_retrieval_scores", lambda *a, **k: None)
    monkeypatch.setattr(
        main,
        "get_document_addresses",
        lambda conn, doc_ids: {
            "hammerly-draft": "1737 SE Hammerly Blvd",
            "hammerly-full": "1737 Southeast Hammerly Boulevard",
            "rice": "10 Rice St",
            "cashew": "20 Cashew Ln",
        },
    )
    monkeypatch.setattr(
        main,
        "get_document_source_fields",
        lambda conn, doc_ids: {
            "hammerly-draft": ("1737 SE Hammerly draft", None, None),
        },
    )

    req = AskRequest(
        question="architectural shingles and wind",
        retrieval_mode="vector",
        top_k=3,
        exclude_doc_ids=["hammerly-draft"],
    )
    out = asyncio.run(main._retrieve_for_ask(object(), req, [0.0], "model", "sync", None))

    assert captured["top_k"] == 41  # max(3 * 8, 40) plus one excluded doc
    assert [c.chunk_id for c in out.chunks] == ["rice", "cashew"]
