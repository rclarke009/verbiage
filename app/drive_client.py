"""
Google Drive read-only client for ingestion.
Uses OAuth2 with drive.readonly scope. Lists and fetches Google Docs, PDFs, and DOCX.
"""

import asyncio
import io
import logging
import re
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from app.config import (
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GOOGLE_DRIVE_DEFAULT_FOLDER_ID,
    GOOGLE_DRIVE_DEFAULT_FOLDER_LABEL,
    GOOGLE_REFRESH_TOKEN,
)
from app.docx_extract import extract_text_from_docx
from app.pdf_extract import extract_text_from_pdf
from app.address_match import address_folder_similarity, extract_street_line, house_numbers_conflict
from app.similar_titles import parse_base_and_version

logger = logging.getLogger(__name__)

GOOGLE_DOCS_MIME = "application/vnd.google-apps.document"
PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
FOLDER_MIME = "application/vnd.google-apps.folder"
EXPORT_MIME_PLAIN = "text/plain"
EXPORT_MIME_PDF = "application/pdf"

DRIVE_INGEST_MIMES: tuple[str, ...] = (
    GOOGLE_DOCS_MIME,
    PDF_MIME,
    DOCX_MIME,
)

IMAGE_MIMES: tuple[str, ...] = (
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/heic",
    "image/heif",
)

MAX_DRIVE_DOWNLOAD_BYTES = 100 * 1024 * 1024  # 100 MB
DRIVE_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MB
MAX_FOLDER_PATH_DEPTH = 5
# Drive `q` parents clauses are OR'd in batches to keep query strings bounded.
DRIVE_PARENTS_PER_QUERY = 25
# Max threads used to fan out independent Drive list queries. googleapiclient
# services are not thread-safe, so each thread builds its own service.
DRIVE_LIST_MAX_WORKERS = 16

# Cached OAuth credentials: token refresh is a network round-trip, so we refresh
# once and reuse until expiry instead of refreshing on every call. Guarded by a
# lock because requests run concurrently across worker threads.
_creds_lock = threading.Lock()
_cached_creds: "Credentials | None" = None

# Dedicated pool for parallel Drive list queries so fan-out is not throttled by
# the default loop executor (sized to ~cpu+4).
_drive_list_executor = ThreadPoolExecutor(
    max_workers=DRIVE_LIST_MAX_WORKERS, thread_name_prefix="drive-list"
)

_DRIVE_FOLDER_IN_URL_RE = re.compile(r"/folders/([a-zA-Z0-9_-]+)")
_DRIVE_RAW_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_DRIVE_DOC_IN_URL_RE = re.compile(r"/document/d/|/file/d/")


def is_drive_ingestable_mime(mime_type: str | None) -> bool:
    """True when Drive file MIME is supported for list/ingest."""
    return (mime_type or "").strip() in DRIVE_INGEST_MIMES


def drive_mime_query_clause() -> str:
    """Drive API q fragment: (mimeType = '…' or …)."""
    parts = [f"mimeType = '{m}'" for m in DRIVE_INGEST_MIMES]
    return "(" + " or ".join(parts) + ")"


def image_mime_query_clause() -> str:
    parts = [f"mimeType = '{m}'" for m in IMAGE_MIMES]
    return "(" + " or ".join(parts) + ")"


def is_drive_image_mime(mime_type: str | None) -> bool:
    return (mime_type or "").strip() in IMAGE_MIMES


def drive_file_view_url(file_id: str) -> str:
    """Open link for PDF, DOCX, and other binary Drive files."""
    return f"https://drive.google.com/file/d/{file_id}/view"


def drive_google_doc_url(file_id: str) -> str:
    """Open link for native Google Docs."""
    return f"https://docs.google.com/document/d/{file_id}/edit"


def drive_source_url_for_mime(file_id: str, mime_type: str | None) -> str:
    """Preferred report URL for a Drive file by MIME type."""
    if mime_type == GOOGLE_DOCS_MIME:
        return drive_google_doc_url(file_id)
    return drive_file_view_url(file_id)


def parse_drive_folder_id(value: str | None) -> str | None:
    """
    Extract a Drive folder id from a raw id or folder URL.
    Returns None for empty input, document/file URLs, or unparseable values.
    """
    if not value or not value.strip():
        return None
    s = value.strip()
    if _DRIVE_DOC_IN_URL_RE.search(s) and not _DRIVE_FOLDER_IN_URL_RE.search(s):
        return None
    folder_match = _DRIVE_FOLDER_IN_URL_RE.search(s)
    if folder_match:
        return folder_match.group(1)
    if _DRIVE_RAW_ID_RE.fullmatch(s):
        return s
    return None


def resolve_drive_folder_id(explicit: str | None) -> str | None:
    """Use explicit folder when provided; otherwise env GOOGLE_DRIVE_DEFAULT_FOLDER_ID."""
    if explicit is not None and explicit.strip():
        return parse_drive_folder_id(explicit)
    if GOOGLE_DRIVE_DEFAULT_FOLDER_ID:
        return parse_drive_folder_id(GOOGLE_DRIVE_DEFAULT_FOLDER_ID)
    return None


def _drive_modified_to_unix(modified_time: str | None) -> int | None:
    """Parse Drive API RFC3339 modifiedTime to Unix seconds (UTC)."""
    if not modified_time:
        return None
    s = modified_time.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


IndexStatus = Literal["not_indexed", "indexed", "stale"]


def compute_index_status(
    in_db: bool,
    drive_modified_unix: int | None,
    source_modified_at: int | None,
) -> IndexStatus:
    """Compare Drive modifiedTime to last-ingested source_modified_at."""
    if not in_db:
        return "not_indexed"
    if drive_modified_unix is None or source_modified_at is None:
        return "indexed"
    if drive_modified_unix > source_modified_at:
        return "stale"
    return "indexed"


@dataclass
class DriveDoc:
    """A document fetched from Drive, ready for ingest."""

    doc_id: str  # Drive file id (used as doc_id for idempotency)
    title: str
    text: str
    source: str = "google_drive"
    source_modified_at: int | None = None
    mime_type: str | None = None


class DriveClientError(Exception):
    """Raised when Drive API calls fail (auth, export, etc.)."""

    pass


class DriveFileTooLargeError(DriveClientError):
    """Binary file is larger than MAX_DRIVE_DOWNLOAD_BYTES. Raised before the body is read."""


def _get_credentials() -> Credentials:
    """
    Return cached OAuth Credentials, refreshing only when invalid/expired.

    The token refresh is a network round-trip, so caching avoids paying it on
    every Drive call. Thread-safe: concurrent worker threads share the cached
    credentials and only the refresh is serialized behind a lock.
    """
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET or not GOOGLE_REFRESH_TOKEN:
        raise DriveClientError(
            "Google Drive credentials not configured. Set GOOGLE_CLIENT_ID, "
            "GOOGLE_CLIENT_SECRET, and GOOGLE_REFRESH_TOKEN (run one-time OAuth first)."
        )
    global _cached_creds
    with _creds_lock:
        if _cached_creds is None:
            _cached_creds = Credentials(
                token=None,
                refresh_token=GOOGLE_REFRESH_TOKEN,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=GOOGLE_CLIENT_ID,
                client_secret=GOOGLE_CLIENT_SECRET,
                scopes=["https://www.googleapis.com/auth/drive.readonly"],
            )
        if not _cached_creds.valid:
            try:
                _cached_creds.refresh(Request())
            except RefreshError as e:
                _cached_creds = None
                raise DriveClientError(
                    f"Google refused the refresh token ({e!s}). "
                    "Use the same GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET that created the token; "
                    "check .env for stray quotes; revoke the app under Google Account → Security → "
                    "Third-party access if needed, then open /auth/google again."
                ) from e
        return _cached_creds


def _build_service(creds: Credentials):
    """
    Build a Drive v3 service. cache_discovery=False avoids the noisy
    file_cache warning and the on-disk discovery cache. Each thread should
    build its own service since googleapiclient/httplib2 are not thread-safe.
    """
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def test_connection() -> bool:
    """
    Verify Drive credentials work with a minimal API call.
    Returns True on success. Raises DriveClientError on failure.
    """
    creds = _get_credentials()
    service = _build_service(creds)
    service.files().list(pageSize=1, fields="files(id)").execute()
    return True


def _folder_display_from_service(service, folder_id: str) -> dict:
    """Build folder breadcrumb using an existing Drive v3 service."""
    segments: list[str] = []
    current_id = folder_id
    visited: set[str] = set()
    for _ in range(MAX_FOLDER_PATH_DEPTH + 1):
        if current_id in visited:
            break
        visited.add(current_id)
        meta = (
            service.files()
            .get(
                fileId=current_id,
                fields="name,parents,mimeType",
                supportsAllDrives=True,
            )
            .execute()
        )
        name = (meta.get("name") or current_id).strip()
        segments.insert(0, name)
        parents = meta.get("parents") or []
        if not parents:
            break
        current_id = parents[0]
    folder_name = segments[-1] if segments else None
    path = " / ".join(segments) if segments else None
    return {"id": folder_id, "name": folder_name, "path": path}


def get_folder_display(folder_id: str) -> dict:
    """
    Return {id, name, path} for a Drive folder.
    path is a parent breadcrumb when available; name/path are None on API failure.
    """
    try:
        creds = _get_credentials()
        service = _build_service(creds)
        return _folder_display_from_service(service, folder_id)
    except Exception as e:
        logger.warning("Could not get folder display for %s: %s", folder_id, e)
        return {"id": folder_id, "name": None, "path": None}


def build_drive_folder_context(folder_id: str | None) -> dict | None:
    """Build UI folder context with display_path (env label for default inbox)."""
    if not folder_id:
        return None
    display = get_folder_display(folder_id)
    default_id = parse_drive_folder_id(GOOGLE_DRIVE_DEFAULT_FOLDER_ID)
    is_default = bool(default_id and folder_id == default_id)
    if is_default and GOOGLE_DRIVE_DEFAULT_FOLDER_LABEL:
        display_path = GOOGLE_DRIVE_DEFAULT_FOLDER_LABEL
    else:
        display_path = display.get("path") or display.get("name") or folder_id
    return {
        "id": folder_id,
        "name": display.get("name"),
        "path": display.get("path"),
        "is_default": is_default,
        "display_path": display_path,
    }


def _chunked(items: list[str], size: int) -> list[list[str]]:
    """Split a list into consecutive chunks of at most `size`."""
    return [items[i : i + size] for i in range(0, len(items), size)]


def _list_subfolder_ids(service, folder_id: str) -> list[str]:
    """Immediate (one level deep) subfolder ids directly under folder_id."""
    q = f"mimeType = '{FOLDER_MIME}' and '{folder_id}' in parents and trashed = false"
    ids: list[str] = []
    page_token = None
    while True:
        resp = (
            service.files()
            .list(
                q=q,
                pageSize=100,
                fields="nextPageToken, files(id, name)",
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        for f in resp.get("files", []):
            ids.append(f["id"])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return ids


def list_job_folder_candidates(jobs_root_id: str) -> list[dict]:
    """List immediate child folders under the jobs root (id + name)."""
    creds = _get_credentials()
    service = _build_service(creds)
    q = f"mimeType = '{FOLDER_MIME}' and '{jobs_root_id}' in parents and trashed = false"
    return _list_files_for_query(service, q, "id, name")


def match_folders_by_address(
    address: str,
    jobs_root_id: str,
    *,
    min_score: float = 0.85,
    min_display_score: float = 0.70,
    limit: int = 5,
) -> dict:
    """
    Fuzzy-match address against immediate subfolder names of jobs_root_id.
    Returns { matches: [{id, name, score, source_url}], suggested_id }.
    """
    if not extract_street_line(address):
        return {"matches": [], "suggested_id": None}
    folders = list_job_folder_candidates(jobs_root_id)
    scored: list[dict] = []
    for f in folders:
        folder_name = f.get("name") or ""
        folder_base, _ = parse_base_and_version(folder_name)
        if not folder_base:
            continue
        if house_numbers_conflict(address, folder_base):
            continue
        score = address_folder_similarity(address, folder_base)
        scored.append(
            {
                "id": f["id"],
                "name": folder_name or f["id"],
                "score": round(score, 4),
                "source_url": drive_folder_url(f["id"]),
            }
        )
    scored.sort(key=lambda x: (-x["score"], x["name"]))
    displayed = [s for s in scored if s["score"] >= min_display_score]
    suggested_id = None
    strong = [s for s in displayed if s["score"] >= min_score]
    if len(strong) == 1:
        suggested_id = strong[0]["id"]
    elif displayed and displayed[0]["score"] >= min_score:
        if len(displayed) == 1 or displayed[0]["score"] - displayed[1]["score"] >= 0.08:
            suggested_id = displayed[0]["id"]
    return {"matches": displayed[:limit], "suggested_id": suggested_id}


def drive_folder_url(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"


def list_image_files_metadata(folder_id: str) -> list[dict]:
    """List image files directly in folder_id (no subfolder recursion)."""
    creds = _get_credentials()
    service = _build_service(creds)
    q = f"{image_mime_query_clause()} and '{folder_id}' in parents and trashed = false"
    return _list_files_for_query(service, q, DRIVE_METADATA_FIELDS + ", size")


async def list_image_files_metadata_async(folder_id: str) -> list[dict]:
    return await asyncio.to_thread(list_image_files_metadata, folder_id)


async def match_folders_by_address_async(
    address: str,
    jobs_root_id: str,
    *,
    min_score: float = 0.85,
    min_display_score: float = 0.70,
    limit: int = 5,
) -> dict:
    return await asyncio.to_thread(
        match_folders_by_address,
        address,
        jobs_root_id,
        min_score=min_score,
        min_display_score=min_display_score,
        limit=limit,
    )


def download_drive_file_bytes(file_id: str, name: str | None = None) -> tuple[bytes, str]:
    """Download a Drive file by id; returns (bytes, mime_type)."""
    creds = _get_credentials()
    service = _build_service(creds)
    meta = (
        service.files()
        .get(fileId=file_id, fields="id,name,mimeType", supportsAllDrives=True)
        .execute()
    )
    mime = meta.get("mimeType") or "application/octet-stream"
    data = _download_drive_bytes(service, file_id, meta.get("name") or name or file_id)
    return data, mime


async def download_drive_file_bytes_async(file_id: str, name: str | None = None) -> tuple[bytes, str]:
    return await asyncio.to_thread(download_drive_file_bytes, file_id, name)


def _filename_with_pdf_ext(name: str) -> str:
    title = (name or "").strip() or "document"
    if title.lower().endswith(".pdf"):
        return title
    return f"{title}.pdf"


def _export_drive_bytes(service, file_id: str, name: str, export_mime: str) -> bytes:
    try:
        content = service.files().export_media(fileId=file_id, mimeType=export_mime).execute()
        if not isinstance(content, bytes):
            content = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        if len(content) > MAX_DRIVE_DOWNLOAD_BYTES:
            raise DriveClientError(
                f"File {name} exceeds max download size "
                f"({MAX_DRIVE_DOWNLOAD_BYTES // (1024 * 1024)} MB)"
            )
        return content
    except DriveClientError:
        raise
    except Exception as e:
        raise DriveClientError(f"Export failed for {name}: {e}") from e


def _drive_file_metadata(service, file_id: str) -> dict:
    try:
        return (
            service.files()
            .get(fileId=file_id, fields="id,name,mimeType,size", supportsAllDrives=True)
            .execute()
        )
    except DriveClientError:
        raise
    except Exception as e:
        raise DriveClientError(f"Could not get file {file_id}: {e}") from e


def _reject_if_over_cap(meta: dict, name: str) -> None:
    """Refuse a binary whose Drive `size` is already over the cap, before any body read."""
    raw = meta.get("size")
    if raw is None:
        return
    try:
        size = int(raw)
    except (TypeError, ValueError):
        return
    if size > MAX_DRIVE_DOWNLOAD_BYTES:
        raise DriveFileTooLargeError(
            f"File {name} exceeds max download size "
            f"({MAX_DRIVE_DOWNLOAD_BYTES // (1024 * 1024)} MB)"
        )


def describe_drive_source_download(
    file_id: str, name: str | None = None
) -> tuple[str, str, bool]:
    """Return (mime, download_filename, export_as_pdf) after a size check.

    Raises DriveFileTooLargeError before the file body is requested.
    """
    creds = _get_credentials()
    service = _build_service(creds)
    meta = _drive_file_metadata(service, file_id)
    mime = meta.get("mimeType") or "application/octet-stream"
    title = meta.get("name") or name or file_id
    _reject_if_over_cap(meta, title)
    if mime == GOOGLE_DOCS_MIME:
        return PDF_MIME, _filename_with_pdf_ext(title), True
    return mime, title, False


def _iter_media_chunks(request, name: str) -> Iterator[bytes]:
    """Yield ~1 MB chunks from a Drive media request. Stops before passing the size cap."""
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request, chunksize=DRIVE_STREAM_CHUNK_BYTES)
    sent = 0
    done = False
    try:
        while not done:
            _, done = downloader.next_chunk()
            buf.seek(0)
            data = buf.read()
            buf.seek(0)
            buf.truncate(0)
            if not data:
                continue
            if sent + len(data) > MAX_DRIVE_DOWNLOAD_BYTES:
                raise DriveFileTooLargeError(
                    f"File {name} exceeds max download size "
                    f"({MAX_DRIVE_DOWNLOAD_BYTES // (1024 * 1024)} MB)"
                )
            sent += len(data)
            yield data
    except DriveClientError:
        raise
    except Exception as e:
        raise DriveClientError(f"Download failed for {name}: {e}") from e


def iter_drive_source_chunks(file_id: str, *, export_pdf: bool) -> Iterator[bytes]:
    """Stream a Drive file (or a Google Doc exported as PDF) in ~1 MB chunks."""
    creds = _get_credentials()
    service = _build_service(creds)
    if export_pdf:
        meta = _drive_file_metadata(service, file_id)
        title = meta.get("name") or file_id
        request = service.files().export_media(fileId=file_id, mimeType=EXPORT_MIME_PDF)
        yield from _iter_media_chunks(request, title)
        return
    request = service.files().get_media(fileId=file_id)
    yield from _iter_media_chunks(request, file_id)


def lookup_drive_file_sizes(file_ids: list[str]) -> dict[str, tuple[int | None, str]]:
    """Map file id -> (size bytes or None, mime). Omits ids whose metadata lookup failed.

    Native Google files often have no `size`. Binary files should report one.
    """
    if not file_ids:
        return {}
    creds = _get_credentials()
    service = _build_service(creds)
    out: dict[str, tuple[int | None, str]] = {}
    for fid in file_ids:
        try:
            meta = _drive_file_metadata(service, fid)
        except DriveClientError as e:
            logger.warning("Could not stat Drive file %s: %s", fid, e)
            continue
        raw = meta.get("size")
        try:
            size = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            size = None
        out[fid] = (size, meta.get("mimeType") or "")
    return out


def download_drive_source_file(file_id: str, name: str | None = None) -> tuple[bytes, str, str]:
    """Download a Drive file for the user: original bytes, or Google Doc exported as PDF.

    Returns (bytes, mime_type, download_filename).
    """
    creds = _get_credentials()
    service = _build_service(creds)
    try:
        meta = _drive_file_metadata(service, file_id)
    except DriveClientError:
        raise
    mime = meta.get("mimeType") or "application/octet-stream"
    title = meta.get("name") or name or file_id
    _reject_if_over_cap(meta, title)
    if mime == GOOGLE_DOCS_MIME:
        data = _export_drive_bytes(service, file_id, title, EXPORT_MIME_PDF)
        return data, PDF_MIME, _filename_with_pdf_ext(title)
    data = _download_drive_bytes(service, file_id, title)
    return data, mime, title


def _list_files_for_query(service, q: str, fields: str) -> list[dict]:
    """Run a paginated files().list for a single query string."""
    out: list[dict] = []
    page_token = None
    while True:
        resp = (
            service.files()
            .list(
                q=q,
                pageSize=100,
                fields=f"nextPageToken, files({fields})",
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        for f in resp.get("files", []):
            out.append(f)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out


DRIVE_METADATA_FIELDS = "id, name, mimeType, modifiedTime"


def _list_files_by_ids(service, file_ids: list[str], fields: str) -> list[dict]:
    """Fetch metadata for explicit file ids, skipping unsupported MIME types."""
    result: list[dict] = []
    for fid in file_ids:
        try:
            meta = service.files().get(fileId=fid, fields=fields).execute()
            if is_drive_ingestable_mime(meta.get("mimeType")):
                result.append(meta)
            else:
                logger.warning(
                    "Skipping unsupported file %s (mimeType=%s)",
                    fid,
                    meta.get("mimeType"),
                )
        except Exception as e:
            logger.warning("Could not get file %s: %s", fid, e)
    return result


def _resolve_parent_ids(service, folder_id: str) -> list[str]:
    """Target folder plus its immediate (one-level-deep) subfolders."""
    return [folder_id, *_list_subfolder_ids(service, folder_id)]


def _parents_query(batch: list[str]) -> str:
    """Drive `q` for ingestable files directly under any parent in the batch."""
    parents_clause = "(" + " or ".join(f"'{pid}' in parents" for pid in batch) + ")"
    return f"{drive_mime_query_clause()} and {parents_clause}"


def _list_files_for_parents(creds: Credentials, batch: list[str], fields: str) -> list[dict]:
    """
    List ingestable files under a batch of parents. Builds its own service so
    this is safe to call concurrently from multiple worker threads.
    """
    service = _build_service(creds)
    return _list_files_for_query(service, _parents_query(batch), fields)


def _dedupe_by_id(file_lists: list[list[dict]]) -> list[dict]:
    """Flatten lists of file dicts, keeping the first occurrence per id."""
    result: list[dict] = []
    seen: set[str] = set()
    for files in file_lists:
        for f in files:
            if f["id"] not in seen:
                seen.add(f["id"])
                result.append(f)
    return result


def list_docs_metadata(
    folder_id: str | None = None,
    file_ids: list[str] | None = None,
) -> list[dict]:
    """
    List ingestable Drive file metadata (no download). Google Docs, PDF, and DOCX.

    When folder_id is given, recursion goes one level deep: files directly in the
    folder plus files inside its immediate subfolders are returned. This matches a
    "zfinished/<report folder>/<report>" layout where each report sits in its own
    subfolder.

    Sync path used by the ingest worker. Request handlers should prefer
    list_docs_metadata_async, which fans the batched queries out concurrently.

    Returns list of dicts with id, name, mimeType, and optionally modifiedTime.
    """
    creds = _get_credentials()
    service = _build_service(creds)
    fields = DRIVE_METADATA_FIELDS

    if file_ids:
        return _list_files_by_ids(service, file_ids, fields)

    if not folder_id:
        return _list_files_for_query(service, drive_mime_query_clause(), fields)

    parent_ids = _resolve_parent_ids(service, folder_id)
    batches = _chunked(parent_ids, DRIVE_PARENTS_PER_QUERY)
    return _dedupe_by_id(
        [_list_files_for_parents(creds, batch, fields) for batch in batches]
    )


def _resolve_parent_ids_with_creds(creds: Credentials, folder_id: str) -> list[str]:
    """Build a service from creds and resolve the target folder's parent ids."""
    return _resolve_parent_ids(_build_service(creds), folder_id)


async def list_docs_metadata_async(
    folder_id: str | None = None,
    file_ids: list[str] | None = None,
) -> list[dict]:
    """
    Async, concurrent variant of list_docs_metadata for request handlers.

    Offloads blocking Drive I/O to threads so the event loop stays responsive.
    For a folder, it refreshes credentials once, resolves subfolders, then fans
    the independent batched parent queries out across a dedicated thread pool
    instead of running them sequentially.
    """
    # Explicit ids and whole-Drive listing are simple/sequential: just offload.
    if file_ids or not folder_id:
        return await asyncio.to_thread(
            list_docs_metadata, folder_id=folder_id, file_ids=file_ids
        )

    fields = DRIVE_METADATA_FIELDS
    creds = await asyncio.to_thread(_get_credentials)
    parent_ids = await asyncio.to_thread(
        _resolve_parent_ids_with_creds, creds, folder_id
    )
    batches = _chunked(parent_ids, DRIVE_PARENTS_PER_QUERY)
    loop = asyncio.get_running_loop()
    tasks = [
        loop.run_in_executor(
            _drive_list_executor, _list_files_for_parents, creds, batch, fields
        )
        for batch in batches
    ]
    file_lists = await asyncio.gather(*tasks)
    return _dedupe_by_id(file_lists)


def _extract_text_from_bytes(mime_type: str, data: bytes, name: str) -> str:
    """Run MIME-appropriate text extraction on downloaded bytes."""
    try:
        if mime_type == PDF_MIME:
            return extract_text_from_pdf(data)
        if mime_type == DOCX_MIME:
            return extract_text_from_docx(data)
    except ValueError as e:
        raise DriveClientError(f"Could not extract text from {name}: {e}") from e
    raise DriveClientError(f"Unsupported mimeType for extraction: {mime_type}")


def _fetch_google_doc_text(service, file_id: str, name: str) -> str:
    try:
        content = service.files().export_media(
            fileId=file_id, mimeType=EXPORT_MIME_PLAIN
        ).execute()
        text = content.decode("utf-8") if isinstance(content, bytes) else content
        text = text.strip()
        if not text:
            raise DriveClientError(f"Empty export for {file_id} ({name})")
        return text
    except DriveClientError:
        raise
    except Exception as e:
        raise DriveClientError(f"Export failed for {name}: {e}") from e


def _download_drive_bytes(service, file_id: str, name: str) -> bytes:
    try:
        content = service.files().get_media(fileId=file_id).execute()
        if not isinstance(content, bytes):
            content = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        if len(content) > MAX_DRIVE_DOWNLOAD_BYTES:
            raise DriveClientError(
                f"File {name} exceeds max download size "
                f"({MAX_DRIVE_DOWNLOAD_BYTES // (1024 * 1024)} MB)"
            )
        return content
    except DriveClientError:
        raise
    except Exception as e:
        raise DriveClientError(f"Download failed for {name}: {e}") from e


def fetch_drive_file(file_id: str) -> DriveDoc:
    """
    Fetch a single ingestable Drive file and return text for ingest.
    Used by the async ingest worker.
    """
    creds = _get_credentials()
    service = _build_service(creds)
    try:
        meta = (
            service.files()
            .get(fileId=file_id, fields="id,name,mimeType,modifiedTime")
            .execute()
        )
    except Exception as e:
        raise DriveClientError(f"Could not get file {file_id}: {e}") from e

    mime_type = meta.get("mimeType")
    if not is_drive_ingestable_mime(mime_type):
        raise DriveClientError(
            f"File {file_id} is not an ingestable type (mimeType={mime_type})"
        )

    name = meta.get("name", file_id)
    modified_unix = _drive_modified_to_unix(meta.get("modifiedTime"))

    if mime_type == GOOGLE_DOCS_MIME:
        text = _fetch_google_doc_text(service, file_id, name)
    else:
        data = _download_drive_bytes(service, file_id, name)
        text = _extract_text_from_bytes(mime_type, data, name)

    return DriveDoc(
        doc_id=file_id,
        title=name or file_id,
        text=text,
        source="google_drive",
        source_modified_at=modified_unix,
        mime_type=mime_type,
    )


async def fetch_drive_file_async(file_id: str) -> DriveDoc:
    """Async wrapper for fetch_drive_file; offloads blocking Drive I/O from the event loop."""
    return await asyncio.to_thread(fetch_drive_file, file_id)


def list_and_export_docs(
    folder_id: str | None = None,
    file_ids: list[str] | None = None,
) -> list[DriveDoc]:
    """
    List Drive files and fetch text for ingest (sync path).

    - If file_ids is provided, only those files are considered (folder_id ignored).
    - If folder_id is provided and file_ids is None, list files in that folder.
    - If both None, list from root (q not restricted by parent).
    """
    metas = list_docs_metadata(folder_id=folder_id, file_ids=file_ids)
    result: list[DriveDoc] = []
    for meta in metas:
        fid = meta["id"]
        try:
            result.append(fetch_drive_file(fid))
        except DriveClientError:
            raise
    return result


def export_drive_doc(file_id: str) -> DriveDoc:
    """Backward-compatible alias for fetch_drive_file."""
    return fetch_drive_file(file_id)
