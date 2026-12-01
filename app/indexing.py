"""
Document indexing: chunk stored text, embed, and persist vectors.
Used by ingest and reindex flows.
"""

from __future__ import annotations

import asyncio
import logging

from app.breadcrumb import apply_document_breadcrumb, build_document_breadcrumb_prefix
from app.chunking import chunk_text
from app.db import (
    delete_chunks_for_doc,
    get_document_breadcrumb_fields,
    get_document_geo_storm_fields,
    get_document_report_type_fields,
    get_valid_conn,
    insert_chunk,
    insert_embedding,
    update_document_geo_storm_metadata,
    update_document_indexing_metadata,
    update_document_report_type,
)
from app.document_metadata import classify_report_type, extract_document_metadata
from app.geocode.nominatim import geocode_address
from app.embedding_usage_estimate import embedding_metering
from app.embeddings import HttpEmbedder
from app.models import ChunkingOptions, IngestResponse

logger = logging.getLogger(__name__)


async def _refresh_document_geo_metadata(
    conn, doc_id: str, text: str, title: str | None
) -> dict[str, str | float | None]:
    """Extract and persist geo/storm metadata; geocode when address is known."""
    existing = get_document_geo_storm_fields(conn, doc_id)
    meta = extract_document_metadata(text, title=title)

    for key in ("storm_id", "storm_name", "storm_date_iso", "address"):
        if not meta.get(key) and existing.get(key):
            meta[key] = existing[key]

    address = meta.get("address")
    if isinstance(address, str) and address.strip():
        if meta.get("latitude") is None and existing.get("latitude") is not None:
            meta["latitude"] = existing["latitude"]
            meta["longitude"] = existing["longitude"]
        else:
            geocoded = await geocode_address(address)
            if geocoded is not None:
                meta["latitude"] = geocoded.latitude
                meta["longitude"] = geocoded.longitude
                meta["address"] = geocoded.resolved_address
    elif meta.get("latitude") is None and existing.get("latitude") is not None:
        meta["latitude"] = existing["latitude"]
        meta["longitude"] = existing["longitude"]

    update_document_geo_storm_metadata(
        conn,
        doc_id,
        storm_id=meta.get("storm_id") if isinstance(meta.get("storm_id"), str) else None,
        storm_name=meta.get("storm_name") if isinstance(meta.get("storm_name"), str) else None,
        storm_date_iso=meta.get("storm_date_iso") if isinstance(meta.get("storm_date_iso"), str) else None,
        address=meta.get("address") if isinstance(meta.get("address"), str) else None,
        latitude=meta.get("latitude") if isinstance(meta.get("latitude"), (int, float)) else None,
        longitude=meta.get("longitude") if isinstance(meta.get("longitude"), (int, float)) else None,
    )
    _current_type, type_source = get_document_report_type_fields(conn, doc_id)
    if type_source != "manual":
        classified = classify_report_type(text, title=title)
        update_document_report_type(
            conn,
            doc_id,
            classified,
            "auto" if classified else None,
        )
    return meta


def _chunk_and_insert(conn, doc_id: str, text: str, opts: ChunkingOptions):
    """CPU-bound chunking + sync chunk inserts; run via asyncio.to_thread."""
    delete_chunks_for_doc(conn, doc_id)
    chunks = chunk_text(text, opts)
    title, source, source_filename = get_document_breadcrumb_fields(conn, doc_id)
    geo = get_document_geo_storm_fields(conn, doc_id)
    prefix = build_document_breadcrumb_prefix(
        doc_id=doc_id,
        title=title,
        source=source,
        source_filename=source_filename,
        storm_name=geo.get("storm_name") if isinstance(geo.get("storm_name"), str) else None,
        address=geo.get("address") if isinstance(geo.get("address"), str) else None,
    )
    chunks = apply_document_breadcrumb(chunks, prefix)
    for chunk in chunks:
        chunk_id = f"{doc_id}:{chunk.chunk_index}"
        insert_chunk(
            conn,
            chunk_id,
            doc_id,
            chunk.chunk_index,
            chunk.content,
            chunk.start_offset,
            chunk.end_offset,
            section_label=chunk.section_label,
        )
    return chunks


async def index_document(
    conn,
    doc_id: str,
    text: str,
    chunking_options: ChunkingOptions,
    embedder: HttpEmbedder | None = None,
) -> IngestResponse:
    """
    Chunk text, embed, and store chunks + embeddings for an existing document row.
    Replaces any prior chunks/embeddings for doc_id.
    """
    embedder = embedder or HttpEmbedder()
    opts = chunking_options
    title, _, _ = get_document_breadcrumb_fields(conn, doc_id)
    await _refresh_document_geo_metadata(conn, doc_id, text, title)
    chunks = await asyncio.to_thread(_chunk_and_insert, conn, doc_id, text, opts)

    try:
        vectors = await embedder.embed_many([c.content for c in chunks])
    except Exception:
        delete_chunks_for_doc(conn, doc_id)
        raise

    for chunk, vector in zip(chunks, vectors):
        chunk_id = f"{doc_id}:{chunk.chunk_index}"
        insert_embedding(conn, chunk_id, embedder.model, vector, embedder.dim)

    config_dict = opts.model_dump()
    update_document_indexing_metadata(conn, doc_id, config_dict, embedder.model)

    chars_total, toks_estimate = embedding_metering([c.content for c in chunks])
    return IngestResponse(
        doc_id=doc_id,
        num_chunks=len(chunks),
        embedding_model=embedder.model,
        dim=embedder.dim,
        embedding_chars_total=chars_total,
        embedding_tokens_estimate=toks_estimate,
    )


async def reindex_document(
    conn,
    doc_id: str,
    full_text: str,
    chunking_options: ChunkingOptions | None = None,
    embedder: HttpEmbedder | None = None,
) -> IngestResponse:
    """Re-chunk and re-embed from stored full_text without re-upload."""
    opts = chunking_options or ChunkingOptions()
    return await index_document(conn, doc_id, full_text, opts, embedder=embedder)


async def index_document_pooled(
    pool,
    doc_id: str,
    text: str,
    chunking_options: ChunkingOptions,
    embedder: HttpEmbedder | None = None,
) -> IngestResponse:
    """
    Like index_document but returns the DB connection to the pool before embedding.
    Used by the background ingest worker so long embed calls do not hold pool slots.
    """
    embedder = embedder or HttpEmbedder()
    opts = chunking_options

    conn = await asyncio.to_thread(get_valid_conn, pool)
    try:
        title, _, _ = get_document_breadcrumb_fields(conn, doc_id)
        await _refresh_document_geo_metadata(conn, doc_id, text, title)
        chunks = await asyncio.to_thread(_chunk_and_insert, conn, doc_id, text, opts)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        await asyncio.to_thread(pool.putconn, conn)

    try:
        vectors = await embedder.embed_many([c.content for c in chunks])
    except Exception:
        conn = await asyncio.to_thread(get_valid_conn, pool)
        try:
            delete_chunks_for_doc(conn, doc_id)
            conn.commit()
        finally:
            await asyncio.to_thread(pool.putconn, conn)
        raise

    conn = await asyncio.to_thread(get_valid_conn, pool)
    try:
        for chunk, vector in zip(chunks, vectors):
            chunk_id = f"{doc_id}:{chunk.chunk_index}"
            insert_embedding(conn, chunk_id, embedder.model, vector, embedder.dim)
        update_document_indexing_metadata(conn, doc_id, opts.model_dump(), embedder.model)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        await asyncio.to_thread(pool.putconn, conn)

    chars_total, toks_estimate = embedding_metering([c.content for c in chunks])
    return IngestResponse(
        doc_id=doc_id,
        num_chunks=len(chunks),
        embedding_model=embedder.model,
        dim=embedder.dim,
        embedding_chars_total=chars_total,
        embedding_tokens_estimate=toks_estimate,
    )


async def reindex_document_pooled(
    pool,
    doc_id: str,
    full_text: str,
    chunking_options: ChunkingOptions | None = None,
    embedder: HttpEmbedder | None = None,
) -> IngestResponse:
    """Re-chunk and re-embed without holding a pool connection during embedding."""
    opts = chunking_options or ChunkingOptions()
    return await index_document_pooled(pool, doc_id, full_text, opts, embedder=embedder)
