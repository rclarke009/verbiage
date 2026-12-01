"""Tests for Report Writer voice, terminology, and section retrieval."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from app.models import RetrievedChunk
from app.report_writer.constants import (
    section_outline_for,
    section_retrieval_extra_for,
    terminology_rules_for,
)
from app.report_writer.nodes.generate import generate_sections
from app.report_writer.prompts import (
    build_section_prompt,
    build_section_retrieval_query,
    build_validate_prompt,
)
from app.report_writer.retrieval import retrieve_similar_chunks
from app.retrieval import FusedHit


def test_section_retrieval_query_includes_section_terms():
    query = build_section_retrieval_query(
        "conclusion",
        "Brittle test failed on north slope",
        {"report_type": "roof", "address": "67 Washington Terrace"},
    )
    assert "section: Conclusion" in query
    assert "brittle test" in query.lower()
    assert "67 Washington Terrace" in query


def test_roof_conclusion_prompt_includes_terminology_and_outline():
    prompt = build_section_prompt(
        "conclusion",
        "Conclusion",
        "Brittle test failed; torn shingles observed",
        {"report_type": "roof", "storm_name": "Ian"},
        [{"chunk_id": "c1", "content_snippet": "roof report conclusion replacement"}],
        {"recommendations": {"content": "Full roof replacement recommended."}},
        report_type="roof",
    )
    assert "Terminology rules:" in prompt
    assert "structural integrity" in prompt
    assert "Vocabulary contract:" in prompt
    assert "reuse their terminology verbatim" in prompt.lower()
    assert "brittle test failed" in prompt.lower()
    outline = section_outline_for("roof", "conclusion")
    assert outline[:20] in prompt


def test_validate_prompt_checks_terminology():
    prompt = build_validate_prompt(
        {"conclusion": {"content": "Shingles lost structural integrity."}},
        "Brittle test failed",
        report_type="roof",
    )
    assert "structural integrity" in prompt
    assert "Terminology rules:" in prompt
    assert any("brittle" in rule.lower() for rule in terminology_rules_for("roof"))


def _chunk(chunk_id: str, report_type: str | None) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        doc_id=chunk_id,
        score=0.01,
        content_snippet=f"{report_type or 'untyped'} passage",
        document_title=chunk_id,
        report_type=report_type,
    )


def test_retrieve_similar_chunks_filters_by_report_type_before_topk():
    calls: list[dict] = []
    roofs = [_chunk(f"roof-{i}", "roof") for i in range(3)]

    def fake_hybrid(conn, query_vec, query_text, top_k, doc_id=None, embedding_model=None, report_type=None, untyped_only=False, **kwargs):
        calls.append({"report_type": report_type, "untyped_only": untyped_only})
        assert report_type == "roof"
        assert untyped_only is False
        return [FusedHit(chunk=c, rrf_score=0.02, cosine_score=0.41) for c in roofs]

    query = "describe brittle test failure on the north slope after the wind storm"
    with patch("app.report_writer.retrieval.retrieve_top_k_hybrid", fake_hybrid):
        chunks, cosine = asyncio.run(
            retrieve_similar_chunks(
                MagicMock(),
                query,
                query_vec=[0.1],
                embedding_model="m",
                reranker=None,
                report_type="roof",
            )
        )

    assert cosine == 0.41
    assert [c.report_type for c in chunks] == ["roof", "roof", "roof"]
    assert calls == [{"report_type": "roof", "untyped_only": False}]


def test_thin_typed_pool_adds_only_untyped_and_scores_that_pool():
    def fake_hybrid(conn, query_vec, query_text, top_k, doc_id=None, embedding_model=None, report_type=None, untyped_only=False, **kwargs):
        if report_type == "roof" and not untyped_only:
            return [FusedHit(chunk=_chunk("roof-1", "roof"), rrf_score=0.02, cosine_score=0.3)]
        if untyped_only:
            return [FusedHit(chunk=_chunk("plain-1", None), rrf_score=0.02, cosine_score=0.62)]
        raise AssertionError(f"unexpected retrieval report_type={report_type} untyped_only={untyped_only}")

    query = "describe brittle test failure on the north slope after the wind storm"
    with patch("app.report_writer.retrieval.retrieve_top_k_hybrid", fake_hybrid):
        chunks, cosine = asyncio.run(
            retrieve_similar_chunks(
                MagicMock(),
                query,
                query_vec=[0.1],
                embedding_model="m",
                reranker=None,
                report_type="roof",
            )
        )

    assert [c.chunk_id for c in chunks] == ["roof-1", "plain-1"]
    assert cosine == 0.62


def test_section_retrieval_extra_for_roof_conclusion():
    extra = section_retrieval_extra_for("roof", "conclusion")
    assert "conclusion" in extra
    assert "brittle test" in extra


def test_generate_sections_uses_per_section_retrieval():
    import asyncio

    state = {
        "field_notes": "Roof has debris impacts; brittle test failed",
        "property_metadata": {"report_type": "roof"},
        "report_type": "roof",
        "sections": {},
        "image_analyses": [],
    }
    fake_chunks = [
        RetrievedChunk(
            chunk_id="c1",
            doc_id="d1",
            score=0.8,
            content_snippet="roof conclusion brittle",
            document_title="Roof Report",
        )
    ]

    mock_deps = MagicMock()
    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_pool.getconn.return_value = mock_conn
    mock_deps.db_pool = mock_pool

    with (
        patch("app.report_writer.nodes.generate.get_stream_writer", return_value=None),
        patch("app.report_writer.nodes.generate.get_report_writer_deps", return_value=mock_deps),
        patch("app.report_writer.nodes.generate.HttpEmbedder") as mock_embedder_cls,
        patch(
            "app.report_writer.nodes.generate.retrieve_similar_chunks",
            new=AsyncMock(return_value=(fake_chunks, 0.8)),
        ) as mock_retrieve,
        patch("app.report_writer.nodes.generate.llm_client.answer_with_context_stream") as mock_stream,
    ):
        mock_embedder = mock_embedder_cls.return_value
        mock_embedder.model = "test-model"
        mock_embedder.embed_many = AsyncMock(return_value=[[0.1, 0.2]])

        async def _stream(_prompt):
            yield "Test content."

        mock_stream.side_effect = _stream
        out = asyncio.run(generate_sections(state))

    assert set(out["sections"].keys()) == {"summary", "areas_of_concern", "recommendations", "conclusion"}
    assert mock_retrieve.await_count == 4
    conclusion_call = mock_retrieve.await_args_list[-1]
    assert "roof report conclusion" in conclusion_call.args[1].lower()
