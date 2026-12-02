"""
Verbiage: RAG API for document ingest and question-answering. Ingest text or Google Drive docs;
ask questions; retrieval uses embeddings + pgvector. LLM and embeddings via OpenAI when OPENAI_API_KEY is set,
with optional fallback to Ollama; otherwise Ollama only.
"""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path

import asyncio
import logging
import secrets
import time
from logging.handlers import RotatingFileHandler

import httpx
from fastapi import Depends, FastAPI, File, Form, Request, UploadFile, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse, StreamingResponse, Response
from starlette.concurrency import iterate_in_threadpool
from fastapi.staticfiles import StaticFiles
from starlette.middleware.cors import CORSMiddleware
import psycopg2

from app.reranker import Reranker

from app.db import (
    INGEST_JOB_KIND_GOOGLE_DRIVE,
    cancel_ingest_batch,
    create_db,
    create_db_pool,
    create_ingest_batch,
    delete_document as remove_document_from_db,
    doc_exist,
    email_in_signup_allowlist,
    get_document_addresses,
    get_document_file_fields,
    get_document_source_fields,
    get_document_full_text,
    get_document_index_by_doc_ids,
    get_ingest_batch,
    get_ingest_batch_errors,
    get_valid_conn,
    insert_ingest_jobs,
    is_connection_error,
    list_documents,
    list_doc_title_pairs,
    update_document_report_type,
)
from app.models import (
    AskRequest,
    AskResponse,
    AskRunSummary,
    RetrievalDebug,
    RetrievedChunk,
    ChunkingOptions,
    DocumentReportTypeUpdate,
    DocumentSummary,
    DocumentZipRequest,
    DocumentsListResponse,
    SimilarTitleMatch,
    SimilarTitlesResponse,
    DriveFileListResponse,
    DriveFileMeta,
    DriveFileListSummary,
    DriveFolderContext,
    IngestGoogleDriveRequest,
    IngestRequest,
    IngestResponse,
    ReindexRequest,
    SignupRequest,
    SignupResponse,
)
from app.corrective import is_soft_refuse, rewrite_query_for_retry
from app.report_writer.constants import report_type_label
from app.rate_limit import TokenBucket
from app.indexing import index_document, reindex_document
from app.embeddings import HttpEmbedder
from app.http_client import aclose_async_client, get_async_client
from app.ingest_core import ingest_new_document
from app.ingest_jobs import BatchCancelResponse, IngestBatchEnqueueResponse, IngestBatchStatusResponse
from app.ingest_worker import ingest_worker_loop
from app.retrieval import (
    FusedHit,
    lexical_query_text,
    normalize_retrieval_query,
    resolve_auto_mode,
    retrieval_text_for_follow_up,
    retrieve_top_k,
    retrieve_top_k_hybrid,
    retrieve_top_k_lexical,
)
from app.source_url import resolved_source_url
from app.errors import LLMRateLimitedError, LLMServiceError, LLMTimeoutError, LLMUpstreamTimeoutError
from app.document_download import (
    MAX_ZIP_DOCS,
    content_disposition,
    describe_drive_source,
    fetch_drive_source,
    is_drive_backed_source,
    iter_drive_source_chunks,
    lookup_drive_file_sizes,
    pack_sources_zip,
    safe_download_filename,
    zip_budget_error,
)
from app.drive_client import (
    list_docs_metadata_async,
    test_connection,
    DriveClientError,
    DriveFileTooLargeError,
    compute_index_status,
    _drive_modified_to_unix,
    parse_drive_folder_id,
    resolve_drive_folder_id,
    build_drive_folder_context,
)
from app.pdf_extract import extract_text_from_pdf, sanitize_doc_id_from_filename
from app.property_diversity import drop_excluded_properties, keep_best_passage_per_property
from app.auth import get_ask_user, get_current_user
from app.demo import (
    DEMO_GUEST_USER_ID,
    acquire_demo_ask_quota,
    check_demo_signup_allowed,
    demo_anonymous_enabled,
    demo_enabled_tabs,
    demo_forbidden,
    demo_open_signup_enabled,
    is_demo_mode,
    is_demo_only_service,
)
from app.health import build_deep_response, build_ready_response_async
from app.config import (
    ASK_RUN_BUFFER_ENABLED,
    DATABASE_URL,
    DEMO_DATABASE_URL,
    DEMO_GATE_MESSAGE_TEMPLATE,
    report_writer_database_url,
    dual_tenant_enabled,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GOOGLE_DRIVE_DEFAULT_FOLDER_ID,
    GOOGLE_DRIVE_DEFAULT_FOLDER_LABEL,
    GOOGLE_DRIVE_JOBS_ROOT_FOLDER_ID,
    GOOGLE_DRIVE_JOBS_ROOT_FOLDER_LABEL,
    INGEST_WORKER_ENABLED,
    GOOGLE_REDIRECT_URI,
    METRICS_ENABLED,
    METRICS_TOKEN,
    PUBLIC_APP_URL,
    RAG_MIN_RELEVANCE_SCORE,
    SIGNUP_INVITE_CODE,
    SUPABASE_ANON_KEY,
    SUPABASE_SERVICE_ROLE_KEY,
    SUPABASE_URL,
    RERANK_ENABLED
)
from app import llm_client
from app.ask_router import resolve_ask_route, retrieve_nearby_storm_chunks
from app.similar_titles import find_similar_titles, select_newest_versions
from app.monitoring.middleware import PrometheusMiddleware
from app.monitoring.metrics import (
    record_hybrid_scores,
    record_lexical_scores,
    record_no_context_response,
    record_rag_phase_seconds,
    record_retrieval_scores,
    record_stream_retrieval_failed,
)
from app.monitoring.tracing import (
    init_tracing,
    install_trace_context_filter,
    rag_phase_span,
    set_refused_attribute,
    set_retrieval_attributes,
    set_route_attribute,
    shutdown_tracing,
)
from app.monitoring.ask_run_buffer import get_ask_run_trace, list_ask_run_traces
from app.monitoring.ask_run_log import (
    AskRunBuilder,
    RetrieveOutcome,
    ask_debug_scope,
    emit_ask_run,
    finalize_ask_run,
    request_wants_ask_debug,
)
from opentelemetry import trace
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

_LOG_FMT = "%(asctime)s [%(levelname)s] %(name)s trace=%(trace_id)s span=%(span_id)s: %(message)s"


class _SafeTraceFormatter(logging.Formatter):
    """Ensure trace_id/span_id exist so format never KeyErrors when filter missed a record."""

    def format(self, record: logging.LogRecord) -> str:
        if not hasattr(record, "trace_id"):
            record.trace_id = ""
        if not hasattr(record, "span_id"):
            record.span_id = ""
        return super().format(record)


logging.basicConfig(
    level=logging.INFO,
    format=_LOG_FMT,
)
# httpx INFO logs full URLs, including API keys in query strings.
logging.getLogger("httpx").setLevel(logging.WARNING)
# Replace default formatters with trace-aware ones (basicConfig may have already attached handlers).
for _h in logging.root.handlers:
    _h.setFormatter(_SafeTraceFormatter(_LOG_FMT))
install_trace_context_filter()

logger = logging.getLogger(__name__)

# Rotating file log for app (rate limits, errors, ask_run JSON). Path: verbiage/logs/verbiage.log
_LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
_LOG_DIR.mkdir(parents=True, exist_ok=True)
_FILE_LOG = _LOG_DIR / "verbiage.log"
_file_handler = RotatingFileHandler(_FILE_LOG, maxBytes=500_000, backupCount=3)
_file_handler.setFormatter(_SafeTraceFormatter(_LOG_FMT))
logging.getLogger("app").addHandler(_file_handler)
logger.info("App log file: %s", _FILE_LOG)


async def _warm_reranker(app):
    # Marks readiness once the load attempt finishes so /health/ready gates traffic
    # until the model is in memory (or the attempt has terminally failed).
    reranker = app.state.reranker
    try:
        await asyncio.to_thread(reranker._get_model)
        logger.info("Reranker warm-up complete")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        # Warm-up is best-effort: first real rerank() will retry the load lazily.
        logger.warning("Reranker warm-up failed (will load lazily): %s", e)
    finally:
        # Even on failure, stop gating readiness: a permanently un-ready service is
        # worse than falling back to the lazy load on the request path.
        app.state.reranker_ready = True

def _open_postgres_pool(url: str, *, check_demo_content: bool, check_live_content: bool = False):
    """Create a pool, run DDL, optionally assert eval_fixture-only documents."""
    last_error = None
    for attempt in range(1, 4):
        try:
            db_pool = create_db_pool(url)
            conn = db_pool.getconn()
            try:
                create_db(conn)
                if check_demo_content:
                    from app.demo_database import assert_demo_database_content

                    assert_demo_database_content(conn)
                if check_live_content:
                    from app.demo_database import assert_live_database_content

                    assert_live_database_content(conn)
            finally:
                db_pool.putconn(conn)
            return db_pool
        except psycopg2.OperationalError as e:
            last_error = e
            logger.warning("Database connection attempt %s/3 failed: %s", attempt, e)
            if attempt < 3:
                time.sleep(2)
    raise RuntimeError(
        "Could not connect to the database after 3 attempts. "
        "If using Supabase: ensure the project is not paused (open the project in the dashboard), "
        "DATABASE_URL uses the Postgres URI from Project Settings → Database, and the password is correct."
    ) from last_error


@asynccontextmanager
async def lifespan(app):
    if not DATABASE_URL:
        raise ValueError("DATABASE_URL must be set for Postgres connection")
    from app.demo_database import assert_demo_database_config

    assert_demo_database_config()
    check_main_demo = is_demo_mode() and not dual_tenant_enabled()
    db_pool = await asyncio.to_thread(
        _open_postgres_pool,
        DATABASE_URL,
        check_demo_content=check_main_demo,
        check_live_content=dual_tenant_enabled(),
    )
    app.state.db_pool = db_pool
    app.state.demo_db_pool = None
    if dual_tenant_enabled():
        if not DEMO_DATABASE_URL:
            raise ValueError("DEMO_DATABASE_URL must be set for dual tenant")
        app.state.demo_db_pool = await asyncio.to_thread(
            _open_postgres_pool, DEMO_DATABASE_URL, check_demo_content=True
        )

    seed_pool = app.state.demo_db_pool if dual_tenant_enabled() else (db_pool if is_demo_mode() else None)
    if seed_pool is not None:
        from app.demo_seed import maybe_seed_demo_corpus

        def _seed_demo() -> int | None:
            from app.demo_sample import ensure_demo_sample_claim

            conn = seed_pool.getconn()
            try:
                seeded_docs = maybe_seed_demo_corpus(conn)
                ensure_demo_sample_claim(conn)
                return seeded_docs
            finally:
                seed_pool.putconn(conn)

        seeded = await asyncio.to_thread(_seed_demo)
        if seeded:
            logger.info("Demo startup seeded %s synthetic report(s)", seeded)

    # Create the shared keep-alive HTTP client now so it binds to this event loop and the
    # first embedding/LLM call reuses a warm connection pool instead of a fresh handshake.
    get_async_client()

    app.state.rate_limiter = TokenBucket()

    warm_task = None

    if RERANK_ENABLED:
        # CrossEncoder loads a ~100MB model here — do it once at startup, never per request
        # but do it on a different thread so user doesn't wait at 
        #startup and they don't wait on first request
        app.state.reranker = Reranker()            # cheap: no model load yet
        app.state.reranker_ready = False           # /health/ready stays 503 until warm
        # Warm in the background so boot isn't blocked and the first /ask isn't penalized.
        warm_task = asyncio.create_task(_warm_reranker(app))
        logger.info("Reranker warm-up scheduled")
    else:
        app.state.reranker = None
        app.state.reranker_ready = True            # nothing to load => always ready
        logger.info("Reranker disabled")

    ingest_task = None
    ingest_worker_enabled = INGEST_WORKER_ENABLED and not is_demo_only_service()
    if is_demo_only_service() and INGEST_WORKER_ENABLED:
        logger.warning("Demo-only service: forcing INGEST_WORKER_ENABLED=0")
    if ingest_worker_enabled:
        ingest_task = asyncio.create_task(ingest_worker_loop(db_pool))
        logger.info("Ingest worker started")
    else:
        logger.info("Ingest worker disabled")

    report_writer_cm = None
    app.state.report_writer_graph = None
    app.state.report_writer_regen_graph = None
    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from app.report_writer.graph import build_regenerate_section_graph, build_report_writer_graph

        rw_db_url = report_writer_database_url()
        if rw_db_url != DATABASE_URL:
            logger.info("Report Writer checkpointer using session-mode Postgres URL (6543 pooler is incompatible)")
        report_writer_cm = AsyncPostgresSaver.from_conn_string(rw_db_url)
        checkpointer = await report_writer_cm.__aenter__()
        await checkpointer.setup()
        app.state.report_writer_graph = build_report_writer_graph(checkpointer)
        app.state.report_writer_regen_graph = build_regenerate_section_graph(checkpointer)
        app.state.report_writer_checkpointer_cm = report_writer_cm
        logger.info("Report Writer LangGraph compiled with Postgres checkpointer")
    except Exception as e:
        logger.warning("Report Writer graph init failed (report-writer routes unavailable): %s", e)

    yield

    shutdown_tracing()

    if report_writer_cm is not None:
        try:
            await report_writer_cm.__aexit__(None, None, None)
        except Exception as e:
            logger.warning("Report Writer checkpointer shutdown: %s", e)

    if warm_task is not None and not warm_task.done():
        warm_task.cancel()
        try:
            await warm_task
        except asyncio.CancelledError:
            pass

    if ingest_task is not None:
        ingest_task.cancel()
        try:
            await ingest_task
        except asyncio.CancelledError:
            pass
    await aclose_async_client()
    demo_pool = getattr(app.state, "demo_db_pool", None)
    if demo_pool is not None:
        demo_pool.closeall()
    db_pool.closeall()
    logger.info("Work has stopped")


app = FastAPI(title="TrueAI", lifespan=lifespan)


_cors = os.getenv("CORS_ORIGINS", "").strip()
if _cors:
    origins = [o.strip() for o in _cors.split(",") if o.strip()]
    logger.info("CORS enabled for origins: %s", origins)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.add_middleware(PrometheusMiddleware)

# Must run here (not in lifespan): FastAPIInstrumentor registers ASGI middleware and
# must be in place before the first request so rag.* spans share the HTTP parent trace.
init_tracing(app)


def block_in_demo() -> None:
    """FastAPI dependency: reject routes unavailable on a demo-only service."""
    if is_demo_only_service():
        demo_forbidden()


def pool_for_request(request: Request):
    """Prod pool unless this request is a demo guest (dual-tenant)."""
    tenant = getattr(request.state, "db_tenant", "prod")
    if tenant == "demo":
        demo_pool = getattr(request.app.state, "demo_db_pool", None)
        if demo_pool is not None:
            return demo_pool
    return request.app.state.db_pool


async def with_db_conn_retry(request: Request, async_fn):
    """
    Get a validated DB connection, run async_fn(conn). On connection-closed errors,
    discard the connection, get a new one, and retry once. Always returns the connection to the pool.
    """
    pool = pool_for_request(request)
    conn = get_valid_conn(pool)
    try:
        return await async_fn(conn)
    except psycopg2.DatabaseError as e:
        if is_connection_error(e):
            pool.putconn(conn, close=True)
            conn = get_valid_conn(pool)
            try:
                return await async_fn(conn)
            finally:
                pool.putconn(conn)
                conn = None  # already returned
        else:
            raise
    finally:
        if conn is not None:
            pool.putconn(conn)


def with_db_conn_retry_sync(request: Request, sync_fn):
    """
    Same as with_db_conn_retry but for sync route handlers. Get validated conn, run sync_fn(conn);
    on connection-closed errors, retry once with a fresh connection.
    """
    pool = pool_for_request(request)
    conn = get_valid_conn(pool)
    try:
        return sync_fn(conn)
    except psycopg2.DatabaseError as e:
        if is_connection_error(e):
            pool.putconn(conn, close=True)
            conn = get_valid_conn(pool)
            try:
                return sync_fn(conn)
            finally:
                pool.putconn(conn)
                conn = None
        else:
            raise
    finally:
        if conn is not None:
            pool.putconn(conn)


def _parse_source_modified_at(raw: str | None) -> int | None:
    """Unix seconds from form string; accepts ms from clients that send File.lastModified raw."""
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        v = int(float(s))
    except ValueError:
        return None
    if v > 1_000_000_000_000:
        v //= 1000
    return v


async def ingest_text(
    conn,
    doc_id: str,
    title: str | None,
    source: str | None,
    text: str,
    chunking_options: ChunkingOptions,
    source_modified_at: int | None = None,
    source_url: str | None = None,
    source_filename: str | None = None,
) -> IngestResponse:
    """Shared sync ingest wrapper; commits on success."""
    result = await ingest_new_document(
        conn,
        doc_id,
        title,
        source,
        text,
        chunking_options,
        source_modified_at=source_modified_at,
        source_url=source_url,
        source_filename=source_filename,
    )
    conn.commit()
    return result


_SIGNUP_FORBIDDEN = "Sign up is not allowed for this email or invite code."


def _invite_code_matches(provided: str | None, expected: str) -> bool:
    clean = (provided or "").strip()
    if not clean:
        return False
    exp = expected.encode("utf-8")
    got = clean.encode("utf-8")
    if len(got) != len(exp):
        return False
    return secrets.compare_digest(got, exp)


@app.get("/config")
def get_config():
    """Public: Supabase URL and anon key for frontend auth. No secrets."""
    if is_demo_mode() and not dual_tenant_enabled():
        return {
            "supabase_url": SUPABASE_URL or "",
            "supabase_anon_key": SUPABASE_ANON_KEY or "",
            "signup_invite_enabled": False,
            "public_app_url": PUBLIC_APP_URL or "",
            "demo_mode": True,
            "demo_anonymous": demo_anonymous_enabled(),
            "enabled_tabs": demo_enabled_tabs(),
            "demo_gate_message": DEMO_GATE_MESSAGE_TEMPLATE,
        }
    payload = {
        "supabase_url": SUPABASE_URL or "",
        "supabase_anon_key": SUPABASE_ANON_KEY or "",
        "signup_invite_enabled": bool(SIGNUP_INVITE_CODE),
        "public_app_url": PUBLIC_APP_URL or "",
        "google_drive_default_folder_id": parse_drive_folder_id(GOOGLE_DRIVE_DEFAULT_FOLDER_ID) or "",
        "google_drive_default_folder_label": GOOGLE_DRIVE_DEFAULT_FOLDER_LABEL or "",
        "google_drive_jobs_root_folder_id": parse_drive_folder_id(GOOGLE_DRIVE_JOBS_ROOT_FOLDER_ID) or "",
        "google_drive_jobs_root_folder_label": GOOGLE_DRIVE_JOBS_ROOT_FOLDER_LABEL or "",
        # Dual-tenant is a live service that also allows guest Search. demo_mode
        # stays false so a signed-in session is not treated as the sample corpus.
        "demo_mode": False,
        "demo_anonymous": demo_anonymous_enabled() if dual_tenant_enabled() else False,
    }
    if dual_tenant_enabled():
        payload["enabled_tabs"] = demo_enabled_tabs()
        payload["demo_gate_message"] = DEMO_GATE_MESSAGE_TEMPLATE
    return payload


@app.post("/auth/signup", response_model=SignupResponse)
async def auth_signup(request: Request, body: SignupRequest):
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        raise HTTPException(
            status_code=503,
            detail="Sign up is not configured on the server",
        )
    email = body.email.strip().lower()
    if "@" not in email or email.startswith("@"):
        raise HTTPException(status_code=400, detail="Invalid email")

    if is_demo_mode() and demo_open_signup_enabled():
        await check_demo_signup_allowed(request)
    else:
        invite_ok = bool(SIGNUP_INVITE_CODE) and _invite_code_matches(
            body.invite_code,
            SIGNUP_INVITE_CODE,
        )

        def allowed(conn):
            if invite_ok:
                return True
            return email_in_signup_allowlist(conn, email)

        if not with_db_conn_retry_sync(request, allowed):
            raise HTTPException(status_code=403, detail=_SIGNUP_FORBIDDEN)

    url = f"{SUPABASE_URL}/auth/v1/admin/users"
    headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "email": email,
        "password": body.password,
        "email_confirm": True,
    }
    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=30.0)
    except httpx.RequestError as e:
        logger.warning("auth signup admin request failed: %s", e)
        raise HTTPException(
            status_code=502,
            detail="Could not complete sign up. Try again later.",
        ) from e

    if resp.status_code in (200, 201):
        return SignupResponse()

    try:
        data = resp.json()
        msg = (
            data.get("msg")
            or data.get("message")
            or data.get("error_description")
            or str(data.get("error", ""))
        )
    except Exception:
        msg = resp.text or ""
    msg_lower = msg.lower()
    if (
        resp.status_code == 409
        or resp.status_code == 422
        or "already" in msg_lower
        or "registered" in msg_lower
        or "exists" in msg_lower
    ):
        raise HTTPException(
            status_code=409,
            detail="An account with this email may already exist. Try signing in.",
        )
    logger.warning(
        "auth signup admin error: status=%s body=%s",
        resp.status_code,
        (resp.text or "")[:500],
    )
    raise HTTPException(
        status_code=502,
        detail="Could not complete sign up. Try again later.",
    )


@app.post("/ingest", response_model=IngestResponse)
async def ingest(
    request: Request,
    ingest_request: IngestRequest,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    async def do_ingest(conn):
        try:
            return await ingest_text(
                conn,
                ingest_request.doc_id,
                ingest_request.title,
                ingest_request.source,
                ingest_request.text,
                ingest_request.chunking_options,
                source_url=ingest_request.source_url,
                source_filename=ingest_request.source_filename,
            )
        except ValueError as e:
            if "already exists" in str(e):
                raise HTTPException(
                    status_code=409,
                    detail="doc_id (document title) already exists. Use a different doc_id or delete the existing document first.",
                ) from e
            raise
        except Exception as e:
            raise HTTPException(status_code=503, detail="Embedding failed") from e

    return await with_db_conn_retry(request, do_ingest)


MAX_UPLOAD_PDF_BYTES = 100 * 1024 * 1024  # 100 MB
# Browsers often send PDFs as application/octet-stream; allow when filename is .pdf
ALLOWED_PDF_CONTENT_TYPES = {"application/pdf", "application/octet-stream"}
ALLOWED_PDF_EXTENSIONS = {".pdf"}


@app.post("/ingest/file", response_model=IngestResponse)
async def ingest_file(
    request: Request,
    file: UploadFile = File(..., description="PDF file to ingest"),
    doc_id: str | None = File(default=None),
    title: str | None = File(default=None),
    source: str | None = File(default=None),
    chunk_size: int = File(default=1200),
    chunk_overlap: int = File(default=150),
    source_modified_at: str | None = Form(default=None),
    source_url: str | None = Form(default=None),
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """
    Ingest a PDF file: extract text, then chunk, embed, and store (same as POST /ingest).
    Multipart form: required 'file' (PDF), optional doc_id, title, source, source_url, chunk_size,
    chunk_overlap, source_modified_at (Unix seconds or ms).
    """
    filename = file.filename or "document.pdf"
    if not any(filename.lower().endswith(ext) for ext in ALLOWED_PDF_EXTENSIONS):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are accepted. Use a .pdf file.",
        )
    content_type = (file.content_type or "").strip().lower()
    if content_type and content_type not in ALLOWED_PDF_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {content_type}. Only PDF (.pdf) is accepted.",
        )
    data = await file.read()
    if len(data) > MAX_UPLOAD_PDF_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"File too large (max {MAX_UPLOAD_PDF_BYTES // (1024*1024)} MB).",
        )
    try:
        text = await asyncio.to_thread(extract_text_from_pdf, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    resolved_doc_id = (
        doc_id.strip() if doc_id and doc_id.strip() else sanitize_doc_id_from_filename(filename)
    )
    resolved_title = title.strip() if title and title.strip() else filename
    resolved_source = source.strip() if source and source.strip() else "uploaded_pdf"
    try:
        opts = ChunkingOptions(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    resolved_source_modified_at = _parse_source_modified_at(source_modified_at)
    resolved_source_url = source_url.strip() if source_url and source_url.strip() else None

    async def do_ingest_file(conn):
        try:
            return await ingest_text(
                conn,
                resolved_doc_id,
                resolved_title,
                resolved_source,
                text,
                opts,
                source_modified_at=resolved_source_modified_at,
                source_url=resolved_source_url,
                source_filename=filename,
            )
        except ValueError as e:
            if "already exists" in str(e):
                raise HTTPException(
                    status_code=409,
                    detail="doc_id (document title) already exists. Use a different doc_id or delete the existing document first.",
                ) from e
            raise
        except Exception as e:
            raise HTTPException(status_code=503, detail="Embedding failed") from e

    return await with_db_conn_retry(request, do_ingest_file)


@app.get("/drive/test")
async def drive_test(
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """
    Test Google Drive credentials. Returns { "ok": true } on success.
    Requires authenticated user.
    """
    try:
        await asyncio.to_thread(test_connection)
        return {"ok": True}
    except DriveClientError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


def _build_drive_file_list(
    raw: list[dict],
    index_by_id: dict[str, tuple[int | None, int]],
    folder: DriveFolderContext | None = None,
) -> DriveFileListResponse:
    """Attach index_status to Drive metadata using documents table lookup."""
    files: list[DriveFileMeta] = []
    indexed = not_indexed = stale = 0
    for f in raw:
        fid = f["id"]
        meta = index_by_id.get(fid)
        drive_ts = _drive_modified_to_unix(f.get("modifiedTime"))
        if meta:
            source_modified_at, num_chunks = meta
            status = compute_index_status(True, drive_ts, source_modified_at)
        else:
            status = compute_index_status(False, drive_ts, None)
            num_chunks = None
        if status == "indexed":
            indexed += 1
        elif status == "stale":
            stale += 1
        else:
            not_indexed += 1
        files.append(
            DriveFileMeta(
                id=fid,
                name=f.get("name"),
                mimeType=f.get("mimeType"),
                modifiedTime=f.get("modifiedTime"),
                index_status=status,
                num_chunks=num_chunks if meta else None,
            )
        )
    return DriveFileListResponse(
        files=files,
        summary=DriveFileListSummary(
            total=len(files),
            indexed=indexed,
            not_indexed=not_indexed,
            stale=stale,
        ),
        folder=folder,
    )


@app.get("/drive/folder", response_model=DriveFolderContext)
async def drive_folder(
    folder_id: str | None = None,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """
    Resolve folder location for Drive UI (name/path or team inbox label).
    Requires authenticated user.
    """
    resolved = resolve_drive_folder_id(folder_id)
    if not resolved:
        raise HTTPException(
            status_code=400,
            detail="No folder_id provided and no default inbox configured",
        )
    ctx = await asyncio.to_thread(build_drive_folder_context, resolved)
    if not ctx:
        raise HTTPException(status_code=404, detail="Folder not found")
    return DriveFolderContext(**ctx)


@app.get("/drive/files", response_model=DriveFileListResponse)
async def drive_files(
    request: Request,
    folder_id: str | None = None,
    file_ids: str | None = None,
    collapse_versions: bool = True,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """
    List ingestable Drive files (Google Docs, PDF, DOCX). Optional folder_id or file_ids.
    When listing a folder, collapse_versions (default true) shows only the newest
    version per report name. Requires authenticated user.
    """
    ids_list: list[str] | None = None
    folder_ctx: DriveFolderContext | None = None
    folder_task: asyncio.Task | None = None
    if file_ids:
        ids_list = [x.strip() for x in file_ids.split(",") if x.strip()]
    else:
        folder_id = resolve_drive_folder_id(folder_id)
        if folder_id:
            # Resolve the folder breadcrumb concurrently with the file listing.
            folder_task = asyncio.create_task(
                asyncio.to_thread(build_drive_folder_context, folder_id)
            )
    try:
        raw = await list_docs_metadata_async(folder_id=folder_id, file_ids=ids_list)
    except DriveClientError as e:
        if folder_task is not None:
            folder_task.cancel()
        raise HTTPException(status_code=503, detail=str(e)) from e

    if folder_task is not None:
        built = await folder_task
        if built:
            folder_ctx = DriveFolderContext(**built)

    if collapse_versions and not ids_list:
        raw = select_newest_versions(raw)

    async def enrich(conn):
        def _run():
            doc_ids = [f["id"] for f in raw]
            index_by_id = get_document_index_by_doc_ids(conn, doc_ids)
            return _build_drive_file_list(raw, index_by_id, folder=folder_ctx)

        return await asyncio.to_thread(_run)

    return await with_db_conn_retry(request, enrich)


@app.post(
    "/ingest/google-drive",
    response_model=IngestBatchEnqueueResponse,
    status_code=202,
)
async def ingest_google_drive(
    request: Request,
    body: IngestGoogleDriveRequest,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """
    Enqueue ingestable Drive files for background ingest (metadata list only).
    Poll GET /ingest/batches/{batch_id} for progress. Stale docs are re-indexed in the worker.
    """
    try:
        folder_id = body.folder_id
        if not body.file_ids:
            folder_id = resolve_drive_folder_id(folder_id)
        raw = await list_docs_metadata_async(folder_id=folder_id, file_ids=body.file_ids)
    except DriveClientError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e

    if body.collapse_versions and not body.file_ids:
        raw = select_newest_versions(raw)

    if not raw:
        raise HTTPException(status_code=400, detail="No ingestable files found in Drive")

    jobs_to_insert: list[tuple[str, str, dict]] = []
    for f in raw:
        fid = f["id"]
        drive_ts = _drive_modified_to_unix(f.get("modifiedTime"))
        jobs_to_insert.append(
            (
                fid,
                INGEST_JOB_KIND_GOOGLE_DRIVE,
                {
                    "drive_file_id": fid,
                    "title": f.get("name"),
                    "drive_modified_unix": drive_ts,
                },
            )
        )

    async def do_enqueue(conn):
        def _run():
            batch_id = create_ingest_batch(
                conn, INGEST_JOB_KIND_GOOGLE_DRIVE, len(jobs_to_insert)
            )
            job_ids = insert_ingest_jobs(conn, batch_id, jobs_to_insert)
            conn.commit()
            return IngestBatchEnqueueResponse(
                batch_id=batch_id,
                total=len(jobs_to_insert),
                job_ids=job_ids,
            )

        return await asyncio.to_thread(_run)

    return await with_db_conn_retry(request, do_enqueue)


@app.get("/ingest/batches/{batch_id}", response_model=IngestBatchStatusResponse)
async def get_ingest_batch_status(
    request: Request,
    batch_id: str,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """Poll ingest batch progress (pending/running/succeeded/failed/skipped counts)."""

    async def do_get(conn):
        batch = get_ingest_batch(conn, batch_id)
        if not batch:
            raise HTTPException(status_code=404, detail="Batch not found")
        if batch["kind"] == "claim_photo_sync":
            from app.db import get_ingest_batch_claim_context
            from app.report_writer.queries import get_claim

            ctx = get_ingest_batch_claim_context(conn, batch_id)
            if not ctx or not get_claim(conn, ctx["claim_id"], user_id):
                raise HTTPException(status_code=404, detail="Batch not found")
        errors = get_ingest_batch_errors(conn, batch_id)
        return IngestBatchStatusResponse(
            batch_id=batch["id"],
            kind=batch["kind"],
            status=batch["status"],
            total=batch["total"],
            pending=batch["pending"],
            running=batch["running"],
            succeeded=batch["succeeded"],
            failed=batch["failed"],
            skipped=batch["skipped"],
            cancelled=batch.get("cancelled", 0),
            errors=errors,
            created_at=batch["created_at"],
            updated_at=batch["updated_at"],
        )

    return await with_db_conn_retry(request, do_get)


@app.post("/ingest/batches/{batch_id}/cancel", response_model=BatchCancelResponse)
async def cancel_ingest_batch_route(
    request: Request,
    batch_id: str,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """Cancel pending jobs in an ingest batch."""

    async def do_cancel(conn):
        batch = get_ingest_batch(conn, batch_id)
        if not batch:
            raise HTTPException(status_code=404, detail="Batch not found")
        if batch["kind"] == "claim_photo_sync":
            from app.db import get_ingest_batch_claim_context
            from app.report_writer.queries import get_claim

            ctx = get_ingest_batch_claim_context(conn, batch_id)
            if not ctx or not get_claim(conn, ctx["claim_id"], user_id):
                raise HTTPException(status_code=404, detail="Batch not found")
        if batch["status"] in ("completed", "failed", "cancelled"):
            return batch.get("cancelled", 0)
        cancelled_jobs = cancel_ingest_batch(conn, batch_id)
        conn.commit()
        return cancelled_jobs

    cancelled_jobs = await with_db_conn_retry(request, do_cancel)
    return BatchCancelResponse(cancelled_jobs=cancelled_jobs)


def _ask_context_block(chunk: RetrievedChunk) -> str:
    """One context block, including the source report type when the document has one."""
    title = (chunk.document_title or "").strip() or chunk.doc_id
    link = (chunk.source_url or "").strip()
    link_line = f"Link: {link}\n" if link else ""
    label = report_type_label(chunk.report_type)
    type_line = f"Report type: {label}\n" if label else ""
    return (
        f"[doc_id={chunk.doc_id} title={title!r} chunk_id={chunk.chunk_id}]\n"
        f"{type_line}{link_line}{chunk.content_snippet}\n"
    )


def _ask_prompt_from_chunks(
    question: str,
    top_chunks: list[RetrievedChunk],
    follow_up: str | None = None,
) -> str | None:
    """Build LLM user prompt from retrieved chunks. None when there are no chunks."""
    MAX_CONTEXT_CHARS = 8000
    if not top_chunks:
        return None
    context_parts = []
    total_len = 0
    for c in top_chunks:
        block = _ask_context_block(c)
        if total_len + len(block) > MAX_CONTEXT_CHARS:
            break
        context_parts.append(block)
        total_len += len(block)

    context_str = "\n".join(context_parts) if context_parts else "(No relevant context found.)"
    reply = (follow_up or "").strip()
    reply_block = ""
    if reply:
        reply_block = (
            "The user already saw other reports and is asking: " + reply + "\n"
            "Quote only from the context below.\n\n"
        )
    return (
        "You help reuse text from past storm-damage reports. Using only the context below, "
        "quote any passages that are relevant to the question. "
        "Only cite a report when its text itself supports the asked topic; do not include "
        "reports that omit the topic and then claim they are associated, related, or "
        "consistent with it. "
        "When more than one context block matches, list each matching report by its title "
        "(or doc_id) and include a short grounded quote or key facts for each — do not "
        "collapse multiple properties into a single \"the subject property\" narrative. "
        "If none of the context is relevant, reply exactly: "
        '"No source documents contain that information."\n\n'
        + reply_block
        + "Context:\n" + context_str + "\n\n"
        "Question: " + question
    )


def _relevance_gate_blocks(cosine_scores: list[float]) -> bool:
    """Whether the retrieval is too weak to attempt generation.

    Cosine is the only signal comparable across queries (RRF/ts_rank encode rank, not
    absolute relevance), so callers pass the cosine component of whatever mode ran and
    we block when the best cosine is below RAG_MIN_RELEVANCE_SCORE. An empty list means
    no cosine signal was available (e.g. a pure lexical lookup) -> never block on it.
    """
    if not cosine_scores:
        return False
    return max(cosine_scores) < RAG_MIN_RELEVANCE_SCORE

async def _rerank_chunks(
    question: str,
    chunks: list[RetrievedChunk],
    top_k: int,
    reranker,
) -> list[RetrievedChunk]:
    """Cross-encoder rerank a candidate pool down to top_k. No-op when disabled."""
    if not chunks:
        return []
    if reranker is None or len(chunks) <= 1:
        return chunks[:top_k]  # preserve current behavior / output size
    # RetrievedChunk -> dict adapter (rerank() keys on "content")
    payload = [{"content": c.content_snippet, "_chunk": c} for c in chunks]
    # CPU-bound model.predict -> off the event loop so concurrent /ask aren't blocked
    ranked = await asyncio.to_thread(reranker.rerank, question, payload, top_k)
    return [d["_chunk"] for d in ranked]

async def _nearby_storm_ask(
    conn,
    ask_request: AskRequest,
    *,
    ask_run: AskRunBuilder | None = None,
) -> AskResponse:
    """Structured same-storm distance lookup without LLM."""
    t0 = time.perf_counter()
    builder = ask_run or AskRunBuilder(endpoint="sync", route="nearby_storm")
    builder.route = "nearby_storm"
    builder.question = ask_request.question
    answer, top_chunks = await retrieve_nearby_storm_chunks(conn, ask_request)
    if answer is None:
        record_no_context_response("sync")
        answer = (
            "I don't have enough location or storm context to find nearby properties. "
            "Provide claim_context with storm_id and an address or coordinates."
        )
        top_chunks = []
    builder.chunks = top_chunks
    builder.answer = answer
    builder.decision = "nearby_storm"
    summary = finalize_ask_run(builder, t0=t0, now=time.perf_counter())
    return AskResponse(answer=answer, top_chunks=top_chunks, ask_run=summary)


async def _retrieve_for_ask(
    conn,
    ask_request: AskRequest,
    query_vec: list[float],
    embedding_model: str | None,
    rag_endpoint: str,
    reranker,                      # <-- new: request.app.state.reranker
    candidate_k: int | None = None,
) -> RetrieveOutcome:
    """Retrieve chunks per ask_request.retrieval_mode and record mode-appropriate metrics.

    Shared by /ask and /ask/stream so the two paths can't drift. Returns a
    RetrieveOutcome (chunks + gate/mode metadata); for hybrid the chunk .score is the
    RRF score while the cosine/ts_rank components are reported to their own metrics.

    Applies a shared cosine relevance gate (_relevance_gate_blocks): when the best
    cosine similarity is below RAG_MIN_RELEVANCE_SCORE the result is dropped to [], so
    the existing zero-chunk path in _ask_prompt_from_chunks turns it into a refusal.
    Pure lexical lookups have no cosine and are never gated.

    ``candidate_k`` overrides first-pass pool size. When omitted, a search locked to
    one ``doc_id`` widens to ``max(top_k * 4, 20)`` only if a reranker is present;
    otherwise that pool stays ``top_k`` and several passages from the one report are
    kept. An unlocked search always reads ``max(top_k * 8, 40)`` so copies of the
    same property can be dropped after ranking. Each ``exclude_doc_ids`` entry adds
    one more candidate so a follow-up can still fill ``top_k`` after those
    properties are removed. The reranker, when it is on, ranks
    that wider pool; trimming to ``top_k`` first would keep the duplicates. Eval
    passes an explicit pool width so recall@pool can be scored without loading the
    cross-encoder. ``pool_chunks`` on the outcome is the pre-rerank / pre-slice list.
    """
    rerank_ms: float | None = None
    with rag_phase_span("retrieve", endpoint=rag_endpoint) as retrieve_span:
        top_k = ask_request.top_k
        doc_locked = bool((ask_request.doc_id or "").strip())
        exclude_ids = list(ask_request.exclude_doc_ids)
        if candidate_k is not None:
            pool_k = candidate_k
        elif doc_locked:
            pool_k = max(top_k * 4, 20) if reranker is not None else top_k
        else:
            pool_k = max(top_k * 8, 40) + len(exclude_ids)
        auto_routed = ask_request.retrieval_mode == "auto"
        resolved_mode = ask_request.retrieval_mode
        gate_blocked = False
        top_cosine: float | None = None

        def _note_cosine(cosine_scores: list[float]) -> None:
            nonlocal gate_blocked, top_cosine
            if cosine_scores:
                top_cosine = max(cosine_scores)
            if _relevance_gate_blocks(cosine_scores):
                gate_blocked = True

        def _hybrid() -> list[RetrievedChunk]:
            nonlocal resolved_mode
            resolved_mode = "hybrid"
            fused = retrieve_top_k_hybrid(
                conn, query_vec, lexical_query_text(ask_request.question), pool_k,
                ask_request.doc_id, embedding_model=embedding_model,
                report_type=ask_request.report_type,
            )
            cosine_scores = [h.cosine_score for h in fused if h.cosine_score is not None]
            record_hybrid_scores(
                rag_endpoint, cosine_scores,
                [h.lexical_score for h in fused if h.lexical_score is not None],
                [h.rrf_score for h in fused],
            )
            _note_cosine(cosine_scores)
            if gate_blocked:
                return []
            return [h.chunk for h in fused]

        def _run_retrieval() -> list[RetrievedChunk]:
            nonlocal resolved_mode, auto_routed
            mode = ask_request.retrieval_mode
            auto_routed = mode == "auto"
            if auto_routed:
                mode = resolve_auto_mode(ask_request.question)
            resolved_mode = mode
            if mode == "hybrid":
                return _hybrid()
            if mode == "lexical":
                candidates = retrieve_top_k_lexical(
                    conn, lexical_query_text(ask_request.question), pool_k, ask_request.doc_id,
                    report_type=ask_request.report_type,
                )
                if not candidates and auto_routed:
                    return _hybrid()
                record_lexical_scores(rag_endpoint, [c.score for c in candidates])
                return candidates
            candidates = retrieve_top_k(
                conn, query_vec, pool_k, ask_request.doc_id, embedding_model=embedding_model,
                report_type=ask_request.report_type,
            )
            record_retrieval_scores(rag_endpoint, [c.score for c in candidates])
            _note_cosine([c.score for c in candidates])
            if gate_blocked:
                return []
            return candidates

        candidates = await asyncio.to_thread(_run_retrieval)
        set_retrieval_attributes(
            retrieve_span,
            retrieval_mode=resolved_mode,
            auto_routed=auto_routed,
            chunk_count=len(candidates),
            top_cosine=top_cosine,
            gate_blocked=gate_blocked if gate_blocked else None,
        )

        def _outcome(ranked: list[RetrievedChunk]) -> RetrieveOutcome:
            return RetrieveOutcome(
                chunks=ranked,
                top_cosine=top_cosine,
                gate_blocked=gate_blocked,
                retrieval_mode=resolved_mode,
                auto_routed=auto_routed,
                rerank_ms=rerank_ms,
                pool_chunks=list(candidates),
            )

        # Rank the whole pool before the property filter. Slicing to top_k first
        # would leave duplicate copies of the best job and drop the other streets.
        rank_limit = top_k if doc_locked else len(candidates)

        async def _rank() -> list[RetrievedChunk]:
            return await _rerank_chunks(
                ask_request.question, candidates, rank_limit, reranker,
            )

        if candidates and reranker is not None and len(candidates) > 1:
            with rag_phase_span("rerank", endpoint=rag_endpoint) as rerank_span:
                t_rerank = time.perf_counter()
                ranked = await _rank()
                rerank_ms = (time.perf_counter() - t_rerank) * 1000.0
                if rerank_span is not None:
                    rerank_span.set_attribute("rag.chunk_count", len(ranked))
        else:
            ranked = await _rank()

        addresses: dict[str, str | None] = {}
        need_addresses = bool(ranked) and (not doc_locked or bool(exclude_ids))
        if conn is not None and (need_addresses or exclude_ids):
            lookup_ids = list(dict.fromkeys([*exclude_ids, *[c.doc_id for c in ranked]]))
            if lookup_ids:
                addresses = await asyncio.to_thread(
                    get_document_addresses, conn, lookup_ids,
                )
        if exclude_ids and ranked:
            titles: dict[str, str | None] = {}
            if conn is not None:
                fields = await asyncio.to_thread(
                    get_document_source_fields, conn, exclude_ids,
                )
                titles = {doc_id: row[0] for doc_id, row in fields.items()}
            ranked = drop_excluded_properties(ranked, addresses, exclude_ids, titles)
        if not doc_locked:
            ranked = keep_best_passage_per_property(ranked, addresses, top_k)
        return _outcome(ranked)


def _sources_payload_for_sse(top_chunks: list[RetrievedChunk]) -> list[dict]:
    payload = []
    for c in top_chunks:
        src_low = (c.source or "").lower()
        kind = (
            "google_drive"
            if "drive" in src_low or "google" in src_low
            else "stored"
        )
        payload.append(
            {
                "doc_id": c.doc_id or "",
                "filename": c.document_title or c.doc_id or "document",
                "source_url": c.source_url or "",
                "source_type": kind,
                "page": 0,
                "section": c.section_label or c.chunk_id or "",
                "report_type": c.report_type or "",
            }
        )
    return payload


def _request_corpus(request: Request) -> str:
    return "demo" if getattr(request.state, "db_tenant", "prod") == "demo" else "live"


def _sse_sources_event(
    top_chunks: list[RetrievedChunk],
    retrieval_debug: RetrievalDebug | None = None,
    ask_run: AskRunSummary | None = None,
    corpus: str | None = None,
) -> str:
    payload: dict = {
        "sources": _sources_payload_for_sse(top_chunks),
        "chunks_used": len(top_chunks),
    }
    if corpus:
        payload["corpus"] = corpus
    if retrieval_debug is not None:
        payload["retrieval_debug"] = retrieval_debug.model_dump()
    if ask_run is not None:
        payload["ask_run"] = ask_run.model_dump(mode="json", exclude_none=True)
    return f"event: sources\ndata: {json.dumps(payload)}\n\n"


def _note_rewrite_once(original: str, rewritten: str) -> None:
    span = trace.get_current_span()
    if span is not None:
        span.set_attribute("rag.rewrite_once", True)
        span.set_attribute("rag.rewrite_query", rewritten[:500])
        span.set_attribute("rag.original_query", original[:500])


async def _run_ask_rag_with_corrective(
    conn,
    ask_request: AskRequest,
    *,
    embedder: HttpEmbedder,
    rag_endpoint: str,
    reranker,
    rate_limiter,
    ask_run: AskRunBuilder | None = None,
) -> AskResponse:
    """Retrieve → generate; on soft refuse, rewrite query once and try again.

    Second-pass prompt still uses the *original* user question with the new chunks.
    Hard gate / empty retrieve refuses without LLM and without rewrite.
    Embed + retrieve use a normalized topic string so instructional fluff does not
    dilute cosine below the relevance gate.
    """
    t0 = time.perf_counter()
    builder = ask_run or AskRunBuilder(endpoint=rag_endpoint, route="rag")
    builder.endpoint = rag_endpoint
    builder.route = "rag"
    builder.question = ask_request.question
    builder.embed_model = embedder.model

    original_question = ask_request.question
    retrieval_q = normalize_retrieval_query(
        retrieval_text_for_follow_up(original_question, ask_request.follow_up)
    )
    builder.normalized_query = retrieval_q
    retrieval_request = ask_request.model_copy(update={"question": retrieval_q})
    logger.info("ask: embedding query (1 text)")
    t_embed = time.perf_counter()
    with rag_phase_span("embed", endpoint=rag_endpoint):
        query_vectors = await embedder.embed_many([retrieval_q])
    embed_elapsed = time.perf_counter() - t_embed
    builder.embed_ms = (builder.embed_ms or 0.0) + embed_elapsed * 1000.0
    record_rag_phase_seconds("embed", rag_endpoint, embed_elapsed)
    query_vec = query_vectors[0]

    t_retrieve = time.perf_counter()
    outcome = await _retrieve_for_ask(
        conn, retrieval_request, query_vec, embedder.model, rag_endpoint, reranker,
    )
    retrieve_elapsed = time.perf_counter() - t_retrieve
    builder.apply_retrieve(outcome, elapsed_ms=retrieve_elapsed * 1000.0)
    record_rag_phase_seconds("retrieve", rag_endpoint, retrieve_elapsed)
    top_chunks = outcome.chunks

    prompt = _ask_prompt_from_chunks(
        original_question, top_chunks, ask_request.follow_up,
    )
    if prompt is None:
        record_no_context_response(rag_endpoint)
        set_refused_attribute(trace.get_current_span(), True)
        builder.answer = "I don't have relevant context to answer that question."
        builder.decision = "hard_refuse"
        builder.prompt_text = None
        summary = finalize_ask_run(builder, t0=t0, now=time.perf_counter())
        return AskResponse(
            answer=builder.answer,
            top_chunks=[],
            ask_run=summary,
        )

    builder.prompt_text = prompt
    await rate_limiter.acquire()
    t_llm = time.perf_counter()
    with rag_phase_span("llm", endpoint=rag_endpoint):
        answer = await llm_client.answer_with_context(prompt)
    llm_elapsed = time.perf_counter() - t_llm
    builder.llm_ms = (builder.llm_ms or 0.0) + llm_elapsed * 1000.0
    record_rag_phase_seconds("llm", rag_endpoint, llm_elapsed)

    if not is_soft_refuse(answer):
        builder.answer = answer
        builder.decision = "answer"
        summary = finalize_ask_run(builder, t0=t0, now=time.perf_counter())
        return AskResponse(answer=answer, top_chunks=top_chunks, ask_run=summary)

    rewritten = rewrite_query_for_retry(original_question)
    if not rewritten:
        builder.answer = answer
        builder.decision = "soft_refuse"
        summary = finalize_ask_run(builder, t0=t0, now=time.perf_counter())
        return AskResponse(answer=answer, top_chunks=top_chunks, ask_run=summary)

    logger.info("ask: soft refuse — rewrite-once retry")
    _note_rewrite_once(original_question, rewritten)
    builder.rewrite_retried = True
    builder.rewritten_query = rewritten
    retry_q = normalize_retrieval_query(rewritten)
    retry_request = ask_request.model_copy(update={"question": retry_q})
    t_embed = time.perf_counter()
    with rag_phase_span("embed", endpoint=rag_endpoint):
        retry_vectors = await embedder.embed_many([retry_q])
    embed_elapsed = time.perf_counter() - t_embed
    builder.embed_ms = (builder.embed_ms or 0.0) + embed_elapsed * 1000.0
    record_rag_phase_seconds("embed", rag_endpoint, embed_elapsed)
    t_retrieve = time.perf_counter()
    retry_outcome = await _retrieve_for_ask(
        conn, retry_request, retry_vectors[0], embedder.model, rag_endpoint, reranker,
    )
    retrieve_elapsed = time.perf_counter() - t_retrieve
    builder.apply_retrieve(retry_outcome, elapsed_ms=retrieve_elapsed * 1000.0)
    record_rag_phase_seconds("retrieve", rag_endpoint, retrieve_elapsed)
    retry_chunks = retry_outcome.chunks
    retry_prompt = _ask_prompt_from_chunks(
        original_question, retry_chunks, ask_request.follow_up,
    )
    debug = RetrievalDebug(
        retried=True,
        original_query=original_question,
        rewritten_query=rewritten,
    )
    if retry_prompt is None:
        # Keep first soft refuse; still surface that we retried retrieval.
        builder.answer = answer
        builder.chunks = top_chunks
        builder.decision = "soft_refuse"
        summary = finalize_ask_run(builder, t0=t0, now=time.perf_counter())
        return AskResponse(
            answer=answer,
            top_chunks=top_chunks,
            retrieval_debug=debug,
            ask_run=summary,
        )

    builder.prompt_text = retry_prompt
    await rate_limiter.acquire()
    t_llm = time.perf_counter()
    with rag_phase_span("llm", endpoint=rag_endpoint):
        answer = await llm_client.answer_with_context(retry_prompt)
    llm_elapsed = time.perf_counter() - t_llm
    builder.llm_ms = (builder.llm_ms or 0.0) + llm_elapsed * 1000.0
    record_rag_phase_seconds("llm", rag_endpoint, llm_elapsed)
    builder.answer = answer
    builder.chunks = retry_chunks
    builder.decision = "soft_refuse" if is_soft_refuse(answer) else "answer"
    summary = finalize_ask_run(builder, t0=t0, now=time.perf_counter())
    return AskResponse(
        answer=answer,
        top_chunks=retry_chunks,
        retrieval_debug=debug,
        ask_run=summary,
    )


@app.post("/ask", response_model=AskResponse)
async def ask(
    request: Request,
    ask_request: AskRequest,
    user_id: str = Depends(get_ask_user),
):
    if is_demo_only_service() or user_id == DEMO_GUEST_USER_ID:
        await acquire_demo_ask_quota(request, user_id)

    rag_endpoint = "sync"
    ask_run = AskRunBuilder(endpoint=rag_endpoint, user_id=user_id)

    async def do_ask(conn):
        rate_limiter = request.app.state.rate_limiter
        route = resolve_ask_route(
            ask_request.question,
            ask_request.query_mode,
            ask_request.claim_context,
        )
        set_route_attribute(trace.get_current_span(), route)
        ask_run.route = route
        if route == "nearby_storm":
            return await _nearby_storm_ask(conn, ask_request, ask_run=ask_run)

        return await _run_ask_rag_with_corrective(
            conn,
            ask_request,
            embedder=HttpEmbedder(),
            rag_endpoint=rag_endpoint,
            reranker=request.app.state.reranker,
            rate_limiter=rate_limiter,
            ask_run=ask_run,
        )

    with ask_debug_scope(request_wants_ask_debug(request)):
        return await with_db_conn_retry(request, do_ask)


@app.post("/ask/stream")
async def ask_stream(
    request: Request,
    ask_request: AskRequest,
    user_id: str = Depends(get_ask_user),
):
    """SSE stream: ``event: sources`` then ``event: token`` (JSON payloads), aligned with SPA useStreamingAsk.

    Corrective rewrite-once buffers the first LLM call; the client still receives
    sources (final chunks + optional retrieval_debug) then answer tokens.
    """
    if is_demo_only_service() or user_id == DEMO_GUEST_USER_ID:
        await acquire_demo_ask_quota(request, user_id)

    rag_endpoint = "stream"
    ask_run = AskRunBuilder(endpoint=rag_endpoint, user_id=user_id)
    debug = request_wants_ask_debug(request)

    async def do_prepare(conn):
        route = resolve_ask_route(
            ask_request.question,
            ask_request.query_mode,
            ask_request.claim_context,
        )
        set_route_attribute(trace.get_current_span(), route)
        ask_run.route = route
        if route == "nearby_storm":
            t0 = time.perf_counter()
            ask_run.question = ask_request.question
            answer, top_chunks = await retrieve_nearby_storm_chunks(conn, ask_request)
            if answer is None:
                answer = (
                    "I don't have enough location or storm context to find nearby properties. "
                    "Provide claim_context with storm_id and an address or coordinates."
                )
                top_chunks = []
            ask_run.chunks = top_chunks
            ask_run.answer = answer
            ask_run.decision = "nearby_storm"
            summary = finalize_ask_run(ask_run, t0=t0, now=time.perf_counter())
            return ("nearby", answer, top_chunks, None, summary)

        result = await _run_ask_rag_with_corrective(
            conn,
            ask_request,
            embedder=HttpEmbedder(),
            rag_endpoint=rag_endpoint,
            reranker=request.app.state.reranker,
            rate_limiter=request.app.state.rate_limiter,
            ask_run=ask_run,
        )
        return ("rag", result.answer, result.top_chunks, result.retrieval_debug, result.ask_run)

    async def event_iter():
        with ask_debug_scope(debug):
            try:
                prepared = await with_db_conn_retry(request, do_prepare)
            except Exception as exc:
                record_stream_retrieval_failed()
                ask_run.decision = "error"
                ask_run.error_type = type(exc).__name__
                ask_run.error_message = str(exc)[:300]
                ask_run.question = ask_request.question
                summary = emit_ask_run(ask_run)
                err_payload = {
                    "detail": "retrieval_failed",
                    "ask_run": summary.model_dump(mode="json", exclude_none=True),
                }
                yield f"event: error\ndata: {json.dumps(err_payload)}\n\n"
                return

            kind, answer, top_chunks, retrieval_debug, ask_run_summary = prepared
            if kind == "nearby" and not top_chunks:
                record_no_context_response(rag_endpoint)
            if kind == "rag" and not top_chunks:
                record_no_context_response(rag_endpoint)
                set_refused_attribute(trace.get_current_span(), True)

            yield _sse_sources_event(
                top_chunks,
                retrieval_debug,
                ask_run_summary,
                corpus=_request_corpus(request),
            )
            yield f"event: token\ndata: {json.dumps({'token': answer})}\n\n"

    return StreamingResponse(event_iter(), media_type="text/event-stream")


def _require_ask_run_buffer() -> None:
    if not ASK_RUN_BUFFER_ENABLED:
        raise HTTPException(status_code=404, detail="Ask-run buffer disabled")


@app.get("/debug/ask-runs")
async def debug_list_ask_runs(limit: int = 20):
    """Newest-first ring-buffer index (local diagnosis). 404 when buffer disabled."""
    _require_ask_run_buffer()
    cap = max(1, min(limit, 200))
    items = list_ask_run_traces(limit=cap)
    return {
        "count": len(items),
        "runs": [
            {
                "ask_run_id": r.get("ask_run_id"),
                "trace_id": r.get("trace_id"),
                "decision": (r.get("ask_run") or {}).get("decision"),
                "question_preview": r.get("question_preview"),
                "endpoint": (r.get("ask_run") or {}).get("endpoint"),
                "route": (r.get("ask_run") or {}).get("route"),
            }
            for r in items
        ],
    }


@app.get("/debug/ask-runs/{ask_run_id}")
async def debug_get_ask_run(ask_run_id: str):
    """Full buffered ask-run trace by id. 404 when missing or buffer disabled."""
    _require_ask_run_buffer()
    record = get_ask_run_trace(ask_run_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Ask run not found in buffer")
    return record


@app.get("/documents", response_model=DocumentsListResponse)
def get_documents(
    request: Request,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    def do_list(conn):
        rows = list_documents(conn)
        return DocumentsListResponse(
            documents=[
                DocumentSummary(
                    doc_id=r[0],
                    title=r[1],
                    source=r[2],
                    source_url=resolved_source_url(r[2], r[0], r[7]),
                    created_at=r[3],
                    source_modified_at=r[6],
                    num_chunks=r[4],
                    snippet=r[5],
                    source_filename=r[8],
                    embedding_model=r[9],
                    chunking_config=r[10],
                    report_type=r[11],
                )
                for r in rows
            ]
        )

    return with_db_conn_retry_sync(request, do_list)


@app.get("/documents/{doc_id}/file")
async def download_document_file(
    doc_id: str,
    request: Request,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """Download the original Drive file for an indexed document."""

    def lookup(conn):
        fields = get_document_file_fields(conn, [doc_id])
        return fields.get(doc_id)

    meta = with_db_conn_retry_sync(request, lookup)
    if not meta:
        raise HTTPException(status_code=404, detail="Document not found")
    title, source, _source_url, source_filename = meta
    if not is_drive_backed_source(source):
        raise HTTPException(
            status_code=404,
            detail="Original file is not available for download",
        )
    preferred = source_filename or title
    try:
        mime, filename, export_pdf = await asyncio.to_thread(
            describe_drive_source, doc_id, preferred
        )
    except DriveFileTooLargeError as e:
        raise HTTPException(status_code=413, detail=str(e)) from e
    except DriveClientError as e:
        raise HTTPException(status_code=503, detail=str(e) or "Download failed") from e
    download_name = safe_download_filename(filename or preferred)
    return StreamingResponse(
        iterate_in_threadpool(
            iter_drive_source_chunks(doc_id, export_pdf=export_pdf)
        ),
        media_type=mime or "application/octet-stream",
        headers={"Content-Disposition": content_disposition(download_name)},
    )


@app.post("/documents/download-zip")
async def download_documents_zip(
    body: DocumentZipRequest,
    request: Request,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """Zip original Drive files for the given document ids."""
    doc_ids = list(dict.fromkeys(d.strip() for d in body.doc_ids if d and d.strip()))
    if not doc_ids:
        raise HTTPException(status_code=400, detail="No document ids provided")
    if len(doc_ids) > MAX_ZIP_DOCS:
        raise HTTPException(
            status_code=400,
            detail=f"Too many documents (max {MAX_ZIP_DOCS})",
        )

    def lookup(conn):
        return get_document_file_fields(conn, doc_ids)

    meta_by_id = with_db_conn_retry_sync(request, lookup)
    drive_ids: list[str] = []
    for did in doc_ids:
        meta = meta_by_id.get(did) if meta_by_id else None
        if not meta:
            continue
        _title, source, _source_url, _source_filename = meta
        if is_drive_backed_source(source):
            drive_ids.append(did)

    size_failures: dict[str, str] = {}
    if drive_ids:
        try:
            sizes = await asyncio.to_thread(lookup_drive_file_sizes, drive_ids)
        except DriveClientError as e:
            raise HTTPException(status_code=503, detail=str(e) or "Download failed") from e
        for did in drive_ids:
            if did not in sizes:
                size_failures[did] = "Could not read file size"
        budget_error = zip_budget_error([sizes[did] for did in drive_ids if did in sizes])
        if budget_error:
            raise HTTPException(status_code=413, detail=budget_error)

    files: list[tuple[str, bytes]] = []
    failures: list[str] = []
    for did in doc_ids:
        meta = meta_by_id.get(did) if meta_by_id else None
        if not meta:
            failures.append(f"{did}: Document not found")
            continue
        title, source, _source_url, source_filename = meta
        label = source_filename or title or did
        if not is_drive_backed_source(source):
            failures.append(f"{label}: Original file is not available for download")
            continue
        if did in size_failures:
            failures.append(f"{label}: {size_failures[did]}")
            continue
        try:
            data, _mime, filename = await asyncio.to_thread(
                fetch_drive_source, did, source_filename or title
            )
        except DriveClientError as e:
            failures.append(f"{label}: {e}")
            continue
        files.append((filename or label, data))

    if not files and failures:
        raise HTTPException(status_code=503, detail="Could not download any selected files")
    if not files:
        raise HTTPException(status_code=404, detail="No files to download")

    zip_bytes = pack_sources_zip(files, failures)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": content_disposition("sources.zip")},
    )


@app.post("/documents/{doc_id}/reindex", response_model=IngestResponse)
async def reindex_document_endpoint(
    doc_id: str,
    request: Request,
    body: ReindexRequest | None = None,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """
    Re-chunk and re-embed a document from stored full_text (no re-upload).
    Optional body overrides chunking_options.
    """
    async def do_reindex(conn):
        full_text = get_document_full_text(conn, doc_id)
        if full_text is None:
            raise HTTPException(status_code=404, detail="Document not found")
        if not full_text.strip():
            raise HTTPException(
                status_code=400,
                detail="Document has no stored full_text; re-ingest from source instead.",
            )
        opts = (
            body.chunking_options
            if body and body.chunking_options is not None
            else ChunkingOptions()
        )
        try:
            result = await reindex_document(conn, doc_id, full_text, chunking_options=opts)
        except Exception as e:
            logger.exception("reindex failed for %s", doc_id, exc_info=e)
            raise HTTPException(status_code=503, detail="Reindex failed") from e
        conn.commit()
        return result

    return await with_db_conn_retry(request, do_reindex)


@app.patch("/documents/{doc_id}/report-type")
def update_document_report_type_route(
    doc_id: str,
    body: DocumentReportTypeUpdate,
    request: Request,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """Pin a document's report type. Reindex will not overwrite a manual value."""

    def do_update(conn):
        if not doc_exist(conn, doc_id):
            raise HTTPException(status_code=404, detail="Document not found")
        update_document_report_type(conn, doc_id, body.report_type, "manual")
        conn.commit()
        return {
            "doc_id": doc_id,
            "report_type": body.report_type,
            "report_type_source": "manual",
        }

    return with_db_conn_retry_sync(request, do_update)


@app.delete("/documents/{doc_id}")
def delete_document_route(
    doc_id: str,
    request: Request,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    def do_delete(conn):
        if not remove_document_from_db(conn, doc_id):
            raise HTTPException(status_code=404, detail="Document not found")
        return {"ok": True}

    return with_db_conn_retry_sync(request, do_delete)


@app.get("/documents/similar-titles", response_model=SimilarTitlesResponse)
def get_similar_titles(
    request: Request,
    proposed: str,
    limit: int = 5,
    min_ratio: float = 0.82,
    user_id: str = Depends(get_current_user),
    _demo: None = Depends(block_in_demo),
):
    """Advisory fuzzy match of proposed name against all document titles in the shared library."""
    if not proposed.strip():
        return SimilarTitlesResponse(matches=[])
    if limit < 1 or limit > 20:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 20")
    if min_ratio < 0.5 or min_ratio > 1.0:
        raise HTTPException(status_code=400, detail="min_ratio must be between 0.5 and 1.0")

    def do_similar(conn):
        pairs = list_doc_title_pairs(conn)
        raw = find_similar_titles(
            proposed,
            pairs,
            min_ratio=min_ratio,
            limit=limit,
        )
        return SimilarTitlesResponse(
            matches=[
                SimilarTitleMatch(doc_id=did, title=ttl, score=sc)
                for did, ttl, sc in raw
            ]
        )

    return with_db_conn_retry_sync(request, do_similar)


@app.get("/health")
def health():
    return {"healthy": True}


@app.get("/health/ready")
async def health_ready(request: Request):
    return await build_ready_response_async(request)


@app.get("/health/deep")
async def health_deep(request: Request):
    return await build_deep_response(request)


if METRICS_ENABLED:

    @app.get("/metrics", include_in_schema=False)
    def prometheus_metrics(request: Request):
        """Prometheus scrape endpoint; optional Bearer METRICS_TOKEN."""
        if METRICS_TOKEN:
            auth = (request.headers.get("authorization") or "").strip()
            if auth != f"Bearer {METRICS_TOKEN}":
                raise HTTPException(status_code=401, detail="Unauthorized")
        payload = generate_latest()
        return Response(content=payload, media_type=CONTENT_TYPE_LATEST)


@app.exception_handler(LLMTimeoutError)
async def timeout_handler(request: Request, exc: LLMTimeoutError):
    return JSONResponse(
        status_code=504,
        content={"detail": "LLM request timed out"},
    )

@app.exception_handler(LLMUpstreamTimeoutError)
async def timeout_handler(request: Request, exc: LLMUpstreamTimeoutError):
    return JSONResponse(
        status_code=504,
        content={"detail": "LLM request timed out"},
    )


@app.exception_handler(LLMServiceError)
async def service_error_handler(request: Request, exc: LLMServiceError):
    return JSONResponse(
        status_code=503,
        content={"detail": "LLM service unavailable"},
    )

@app.exception_handler(LLMRateLimitedError)
async def service_error_handler(request: Request, exc: LLMRateLimitedError):
    logger.warning("LLM rate limit (429): %s", exc)
    detail = str(exc).strip() or "LLM rate limit issue."
    return JSONResponse(
        status_code=429,
        content={"detail": detail},
    )


def _google_flow():
    """Build OAuth flow for Drive read-only (state will be set per-request)."""
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise ValueError("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET must be set")
    from google_auth_oauthlib.flow import Flow

    client_config = {
        "web": {
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uris": [GOOGLE_REDIRECT_URI],
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    }
    return Flow.from_client_config(
        client_config,
        scopes=["https://www.googleapis.com/auth/drive.readonly"],
        redirect_uri=GOOGLE_REDIRECT_URI,
        autogenerate_code_verifier=False,
    )


@app.get("/auth/google")
async def auth_google(
    request: Request,
    _demo: None = Depends(block_in_demo),
):
    """
    Start one-time OAuth: redirect to Google consent (Drive read-only).
    After approval, user is sent to /auth/google/callback.
    """
    try:
        flow = _google_flow()
    except ValueError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    auth_url, state = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="false",
    )
    response = RedirectResponse(url=auth_url, status_code=302)
    response.set_cookie(key="oauth_state", value=state, max_age=600, httponly=True)
    return response


@app.get("/auth/google/callback", response_class=HTMLResponse)
async def auth_google_callback(
    request: Request,
    _demo: None = Depends(block_in_demo),
):
    """
    OAuth callback: exchange code for tokens, show refresh token to set in .env.
    """
    state_cookie = request.cookies.get("oauth_state")
    state_query = request.query_params.get("state")
    code = request.query_params.get("code")
    if not code:
        raise HTTPException(status_code=400, detail="Missing code in callback")
    if not state_cookie or state_cookie != state_query:
        logger.warning(
            "OAuth state mismatch: cookie=%s, query=%s",
            "present" if state_cookie else "missing",
            state_query[:20] + "..." if state_query and len(state_query) > 20 else state_query,
        )
        raise HTTPException(
            status_code=400,
            detail="Invalid or missing state. Use the same host (localhost or 127.0.0.1) for the whole flow and avoid refreshing.",
        )
    try:
        flow = _google_flow()
        flow._state = state_query
        flow.fetch_token(authorization_response=str(request.url))
    except Exception as e:
        logger.exception("OAuth fetch_token failed: %s", e)
        raise HTTPException(status_code=503, detail="Token exchange failed") from e
    refresh_token = flow.credentials.refresh_token
    if not refresh_token:
        raise HTTPException(
            status_code=503,
            detail="No refresh token; try revoking app access and re-authorizing with prompt=consent",
        )
    response = HTMLResponse(
        content=f"""
        <html><body style="font-family: sans-serif; padding: 2rem;">
        <h1>Google Drive auth complete</h1>
        <p>Add this to your <code>.env</code> (or set the env var):</p>
        <pre style="background: #eee; padding: 1rem; overflow-x: auto;">GOOGLE_REFRESH_TOKEN={refresh_token!r}</pre>
        <p>You already have <code>GOOGLE_CLIENT_ID</code> and <code>GOOGLE_CLIENT_SECRET</code> set (required for this flow).</p>
        <p>Then restart the app and use <b>POST /ingest/google-drive</b> to sync.</p>
        </body></html>
        """
    )
    response.delete_cookie("oauth_state")
    return response


from app.report_writer.router import router as report_writer_router

app.include_router(report_writer_router)


# Mount static frontend last so API routes take precedence.
static_dir = Path(__file__).resolve().parent.parent / "static"
if static_dir.is_dir():
    app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")

