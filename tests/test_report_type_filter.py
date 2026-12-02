"""Report-type classification, SQL filters, and Ask scoping."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import app.main as main
from app.db import retrieve_top_k_lexical_pg
from app.models import AskRequest, RetrievedChunk


def _lexical_sql(report_type=None, untyped_only=False):
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value = cur
    cur.fetchall.return_value = []
    retrieve_top_k_lexical_pg(
        conn,
        "brittle test",
        5,
        report_type=report_type,
        untyped_only=untyped_only,
    )
    return cur.execute.call_args.args


def test_lexical_sql_adds_report_type_predicate():
    sql, params = _lexical_sql(report_type="roof")
    assert "d.report_type = %s" in sql
    assert "roof" in params


def test_lexical_sql_unscoped_without_report_type():
    sql, params = _lexical_sql()
    assert "d.report_type = %s" not in sql
    assert "d.report_type IS NULL" not in sql
    assert "roof" not in params


def test_lexical_sql_can_select_untyped_only():
    sql, _params = _lexical_sql(untyped_only=True)
    assert "d.report_type IS NULL" in sql
    assert "d.report_type = %s" not in sql


def test_ask_prompt_names_the_source_report_type():
    chunk = RetrievedChunk(
        chunk_id="c1",
        doc_id="d1",
        score=0.5,
        content_snippet="The brittle test failed.",
        document_title="Roof Report - 1 Main",
        report_type="roof",
    )
    prompt = main._ask_prompt_from_chunks("what did the brittle test show?", [chunk])
    assert prompt is not None
    assert "Report type: Roof Report" in prompt
    assert "past storm-damage reports" in prompt
    assert "past engineering reports" not in prompt
    follow = main._ask_prompt_from_chunks(
        "what did the brittle test show?", [chunk], "shorter quotes",
    )
    assert follow is not None
    assert "shorter quotes" in follow
    assert "Question: what did the brittle test show?" in follow


def _run_lexical_ask(monkeypatch, report_type):
    captured: dict = {}

    def fake_lexical(conn, query_text, top_k, doc_id=None, report_type=None, untyped_only=False):
        captured["report_type"] = report_type
        captured["untyped_only"] = untyped_only
        return [
            RetrievedChunk(
                chunk_id="l",
                doc_id="d",
                score=0.05,
                content_snippet="c",
            )
        ]

    monkeypatch.setattr(main, "retrieve_top_k_lexical", fake_lexical)
    monkeypatch.setattr(main, "record_lexical_scores", lambda *a, **k: None)
    req = AskRequest(
        question="creased shingles",
        retrieval_mode="lexical",
        report_type=report_type,
    )
    asyncio.run(main._retrieve_for_ask(None, req, [0.0], "model", "sync", None))
    return captured


def test_retrieve_for_ask_passes_report_type(monkeypatch):
    captured = _run_lexical_ask(monkeypatch, "window_test")
    assert captured["report_type"] == "window_test"
    assert captured["untyped_only"] is False


def test_retrieve_for_ask_without_report_type_is_unscoped(monkeypatch):
    captured = _run_lexical_ask(monkeypatch, None)
    assert captured["report_type"] is None


def test_refresh_skips_manual_report_type():
    from app.indexing import _refresh_document_geo_metadata

    conn = MagicMock()
    with (
        patch(
            "app.indexing.get_document_geo_storm_fields",
            return_value={
                "storm_id": None,
                "storm_name": None,
                "storm_date_iso": None,
                "address": None,
                "latitude": None,
                "longitude": None,
            },
        ),
        patch("app.indexing.update_document_geo_storm_metadata"),
        patch("app.indexing.geocode_address", new=AsyncMock(return_value=None)),
        patch(
            "app.indexing.get_document_report_type_fields",
            return_value=("roof", "manual"),
        ),
        patch("app.indexing.update_document_report_type") as update,
    ):
        asyncio.run(
            _refresh_document_geo_metadata(
                conn,
                "doc-1",
                "Engineering Report - 1 Main St, Town, FL 30001\n",
                "Engineering Report - 1 Main St, Town, FL 30001",
            )
        )
    update.assert_not_called()


def test_refresh_writes_auto_report_type_when_unlocked():
    from app.indexing import _refresh_document_geo_metadata

    conn = MagicMock()
    with (
        patch(
            "app.indexing.get_document_geo_storm_fields",
            return_value={
                "storm_id": None,
                "storm_name": None,
                "storm_date_iso": None,
                "address": None,
                "latitude": None,
                "longitude": None,
            },
        ),
        patch("app.indexing.update_document_geo_storm_metadata"),
        patch("app.indexing.geocode_address", new=AsyncMock(return_value=None)),
        patch(
            "app.indexing.get_document_report_type_fields",
            return_value=(None, None),
        ),
        patch("app.indexing.update_document_report_type") as update,
    ):
        asyncio.run(
            _refresh_document_geo_metadata(
                conn,
                "doc-1",
                "Roof Report - 2 Oak St, Town, FL 30002\n",
                None,
            )
        )
    update.assert_called_once_with(conn, "doc-1", "roof", "auto")
