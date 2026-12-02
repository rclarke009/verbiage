"""Download original cited Drive files (single + zip)."""

from io import BytesIO
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from app.document_download import (
    MAX_ZIP_BYTES,
    is_drive_backed_source,
    pack_sources_zip,
    safe_download_filename,
    unique_zip_member,
    zip_budget_error,
)
from app.drive_client import (
    DRIVE_STREAM_CHUNK_BYTES,
    GOOGLE_DOCS_MIME,
    MAX_DRIVE_DOWNLOAD_BYTES,
    DriveClientError,
    DriveFileTooLargeError,
    _iter_media_chunks,
    describe_drive_source_download,
    download_drive_source_file,
)
from tests.conftest_api import api_client, clear_api_overrides, run_sync_db_fn

import app.main as main


def test_is_drive_backed_source():
    assert is_drive_backed_source("google_drive")
    assert is_drive_backed_source("Google Drive")
    assert not is_drive_backed_source("uploaded_pdf")
    assert not is_drive_backed_source(None)


def test_safe_and_unique_zip_names():
    assert "/" not in safe_download_filename("a/b.pdf")
    used: set[str] = set()
    assert unique_zip_member("Roof.pdf", used) == "Roof.pdf"
    assert unique_zip_member("Roof.pdf", used) == "Roof_2.pdf"


def test_pack_sources_zip_includes_failures():
    data = pack_sources_zip([("a.pdf", b"%PDF")], ["missing: not found"])
    with ZipFile(BytesIO(data)) as zf:
        names = zf.namelist()
        assert "a.pdf" in names
        assert "failed.txt" in names
        assert b"missing" in zf.read("failed.txt")


def test_download_drive_source_file_exports_google_doc():
    service = MagicMock()
    service.files.return_value.get.return_value.execute.return_value = {
        "id": "g1",
        "name": "Notes",
        "mimeType": GOOGLE_DOCS_MIME,
    }
    service.files.return_value.export_media.return_value.execute.return_value = b"%PDF-doc"
    with patch("app.drive_client._get_credentials"), patch(
        "app.drive_client._build_service", return_value=service
    ):
        data, mime, name = download_drive_source_file("g1")
    assert data == b"%PDF-doc"
    assert mime == "application/pdf"
    assert name == "Notes.pdf"


def _patch_stream(mime: str, filename: str, data: bytes, *, export_pdf: bool = False):
    return (
        patch.object(
            main,
            "describe_drive_source",
            return_value=(mime, filename, export_pdf),
        ),
        patch.object(
            main,
            "iter_drive_source_chunks",
            return_value=iter([data]),
        ),
    )


def test_download_document_file_drive_pdf():
    client = api_client()
    describe, chunks = _patch_stream("application/pdf", "Roof.pdf", b"%PDF-1.4 bytes")
    try:
        with patch.object(main, "with_db_conn_retry_sync", side_effect=run_sync_db_fn):
            with patch.object(
                main,
                "get_document_file_fields",
                return_value={
                    "file-abc": ("Roof.pdf", "google_drive", "https://drive.example/file-abc", "Roof.pdf"),
                },
            ):
                with describe, chunks:
                    resp = client.get("/documents/file-abc/file")
    finally:
        clear_api_overrides()

    assert resp.status_code == 200
    assert resp.content == b"%PDF-1.4 bytes"
    assert "Roof.pdf" in resp.headers.get("content-disposition", "")


def test_download_document_file_google_doc_export():
    client = api_client()
    describe, chunks = _patch_stream(
        "application/pdf", "Field notes.pdf", b"%PDF-export", export_pdf=True
    )
    try:
        with patch.object(main, "with_db_conn_retry_sync", side_effect=run_sync_db_fn):
            with patch.object(
                main,
                "get_document_file_fields",
                return_value={
                    "gdoc-1": ("Field notes", "google_drive", None, "Field notes"),
                },
            ):
                with describe, chunks:
                    resp = client.get("/documents/gdoc-1/file")
    finally:
        clear_api_overrides()

    assert resp.status_code == 200
    assert resp.content.startswith(b"%PDF")
    assert "Field notes.pdf" in resp.headers.get("content-disposition", "")


def test_download_document_file_uploaded_pdf_404():
    client = api_client()
    try:
        with patch.object(main, "with_db_conn_retry_sync", side_effect=run_sync_db_fn):
            with patch.object(
                main,
                "get_document_file_fields",
                return_value={
                    "up-1": ("manual.pdf", "uploaded_pdf", None, "manual.pdf"),
                },
            ):
                resp = client.get("/documents/up-1/file")
    finally:
        clear_api_overrides()

    assert resp.status_code == 404
    assert "not available" in resp.json()["detail"]


def test_download_document_file_drive_error_503():
    client = api_client()
    try:
        with patch.object(main, "with_db_conn_retry_sync", side_effect=run_sync_db_fn):
            with patch.object(
                main,
                "get_document_file_fields",
                return_value={"file-abc": ("Roof.pdf", "google_drive", None, "Roof.pdf")},
            ):
                with patch.object(
                    main,
                    "describe_drive_source",
                    side_effect=DriveClientError("quota"),
                ):
                    resp = client.get("/documents/file-abc/file")
    finally:
        clear_api_overrides()

    assert resp.status_code == 503


def test_download_zip_mixed_success():
    client = api_client()

    def fake_fetch(doc_id: str, _name: str | None):
        if doc_id == "ok-1":
            return b"pdf-ok", "application/pdf", "Ok.pdf"
        raise DriveClientError("gone")

    try:
        with patch.object(main, "with_db_conn_retry_sync", side_effect=run_sync_db_fn):
            with patch.object(
                main,
                "get_document_file_fields",
                return_value={
                    "ok-1": ("Ok.pdf", "google_drive", None, "Ok.pdf"),
                    "bad-1": ("Bad.pdf", "google_drive", None, "Bad.pdf"),
                    "up-1": ("manual.pdf", "uploaded_pdf", None, "manual.pdf"),
                },
            ):
                with patch.object(
                    main,
                    "lookup_drive_file_sizes",
                    return_value={
                        "ok-1": (100, "application/pdf"),
                        "bad-1": (100, "application/pdf"),
                    },
                ):
                    with patch.object(main, "fetch_drive_source", side_effect=fake_fetch):
                        resp = client.post(
                            "/documents/download-zip",
                            json={"doc_ids": ["ok-1", "bad-1", "up-1"]},
                        )
    finally:
        clear_api_overrides()

    assert resp.status_code == 200
    with ZipFile(BytesIO(resp.content)) as zf:
        assert "Ok.pdf" in zf.namelist()
        failed = zf.read("failed.txt").decode()
        assert "Bad.pdf" in failed
        assert "manual.pdf" in failed


def test_zip_budget_error_rejects_over_cap_and_unknown_binary_size():
    assert zip_budget_error([(100, "application/pdf")]) is None
    assert zip_budget_error([(MAX_ZIP_BYTES, "application/pdf")]) is None
    over = zip_budget_error([(MAX_ZIP_BYTES + 1, "application/pdf")])
    assert over is not None
    assert "individually" in over
    unknown = zip_budget_error([(None, "application/pdf")])
    assert unknown is not None
    assert "unknown size" in unknown
    assert zip_budget_error([(None, "application/vnd.google-apps.document")]) is None


def test_download_zip_rejects_over_budget_without_fetching():
    client = api_client()
    fetch = MagicMock()
    try:
        with patch.object(main, "with_db_conn_retry_sync", side_effect=run_sync_db_fn):
            with patch.object(
                main,
                "get_document_file_fields",
                return_value={
                    "ok-1": ("A.pdf", "google_drive", None, "A.pdf"),
                    "ok-2": ("B.pdf", "google_drive", None, "B.pdf"),
                },
            ):
                with patch.object(
                    main,
                    "lookup_drive_file_sizes",
                    return_value={
                        "ok-1": (20 * 1024 * 1024, "application/pdf"),
                        "ok-2": (20 * 1024 * 1024, "application/pdf"),
                    },
                ):
                    with patch.object(main, "fetch_drive_source", fetch):
                        resp = client.post(
                            "/documents/download-zip",
                            json={"doc_ids": ["ok-1", "ok-2"]},
                        )
    finally:
        clear_api_overrides()

    assert resp.status_code == 413
    assert "individually" in resp.json()["detail"]
    fetch.assert_not_called()


def test_download_file_too_large_is_413():
    client = api_client()
    try:
        with patch.object(main, "with_db_conn_retry_sync", side_effect=run_sync_db_fn):
            with patch.object(
                main,
                "get_document_file_fields",
                return_value={"file-abc": ("Huge.pdf", "google_drive", None, "Huge.pdf")},
            ):
                with patch.object(
                    main,
                    "describe_drive_source",
                    side_effect=DriveFileTooLargeError("File Huge.pdf exceeds max download size (100 MB)"),
                ):
                    resp = client.get("/documents/file-abc/file")
    finally:
        clear_api_overrides()

    assert resp.status_code == 413
    assert "100 MB" in resp.json()["detail"]


def test_describe_drive_source_rejects_oversize_before_download():
    service = MagicMock()
    service.files.return_value.get.return_value.execute.return_value = {
        "id": "big",
        "name": "Huge.pdf",
        "mimeType": "application/pdf",
        "size": str(MAX_DRIVE_DOWNLOAD_BYTES + 1),
    }
    with patch("app.drive_client._get_credentials"), patch(
        "app.drive_client._build_service", return_value=service
    ):
        try:
            describe_drive_source_download("big")
            raised = False
        except DriveFileTooLargeError:
            raised = True
    assert raised
    service.files.return_value.get_media.assert_not_called()


def test_iter_media_chunks_yields_one_chunk_at_a_time():
    request = MagicMock()

    class FakeDownloader:
        def __init__(self, fh, req, chunksize=None):
            assert req is request
            assert chunksize == DRIVE_STREAM_CHUNK_BYTES
            self.fh = fh
            self.n = 0

        def next_chunk(self):
            self.n += 1
            self.fh.write(b"x" if self.n == 1 else b"y")
            return None, self.n >= 2

    with patch("app.drive_client.MediaIoBaseDownload", FakeDownloader):
        assert list(_iter_media_chunks(request, "Roof.pdf")) == [b"x", b"y"]
