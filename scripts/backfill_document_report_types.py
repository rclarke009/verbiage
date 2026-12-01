#!/usr/bin/env python3
"""
Backfill documents.report_type from stored title and full_text.

Does not re-chunk or re-embed. Manual labels (report_type_source = manual) are
left alone. By default only unlabeled documents are written. --force recomputes
rows whose source is null or auto.

Run from project root:
  PYTHONPATH=. python scripts/backfill_document_report_types.py --dry-run
  PYTHONPATH=. python scripts/backfill_document_report_types.py
  PYTHONPATH=. python scripts/backfill_document_report_types.py --force

Requires DATABASE_URL. The report_type columns must already exist (app startup
or the document_report_type migration).
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path


def _setup_path() -> Path:
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return root


@dataclass
class Target:
    doc_id: str
    title: str | None
    full_text: str
    report_type: str | None
    report_type_source: str | None
    classified: str | None


def connect_db():
    import psycopg2

    from app.config import DATABASE_CONNECTION_KWARGS, DATABASE_URL
    from app.db import NoPrepareConnection

    if not DATABASE_URL:
        raise SystemExit("DATABASE_URL is not set (check .env)")

    if DATABASE_CONNECTION_KWARGS:
        conn_kwargs = dict(DATABASE_CONNECTION_KWARGS)
        host = conn_kwargs.get("host", "")
        if "pooler.supabase.com" in host and conn_kwargs.get("port") == 6543:
            conn_kwargs["connection_factory"] = NoPrepareConnection
        return psycopg2.connect(**conn_kwargs)

    kwargs: dict = {"dsn": DATABASE_URL}
    if "pooler.supabase.com" in DATABASE_URL and ":6543" in DATABASE_URL:
        kwargs["connection_factory"] = NoPrepareConnection
    return psycopg2.connect(**kwargs)


def list_targets(conn) -> list[Target]:
    from app.document_metadata import classify_report_type

    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT doc_id, title, full_text, report_type, report_type_source
            FROM documents
            WHERE report_type_source IS DISTINCT FROM 'manual'
            ORDER BY created_at DESC
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
    targets: list[Target] = []
    for doc_id, title, full_text, report_type, source in rows:
        text = full_text or ""
        targets.append(
            Target(
                doc_id=doc_id,
                title=title,
                full_text=text,
                report_type=report_type,
                report_type_source=source,
                classified=classify_report_type(text, title=title),
            )
        )
    return targets


def needs_write(target: Target, *, force: bool) -> bool:
    if target.report_type_source == "manual":
        return False
    if not force and target.report_type is not None:
        return False
    if target.classified == target.report_type and target.report_type_source == (
        "auto" if target.classified else None
    ):
        return False
    return True


def apply_one(conn, target: Target) -> None:
    from app.db import update_document_report_type

    update_document_report_type(
        conn,
        target.doc_id,
        target.classified,
        "auto" if target.classified else None,
    )
    conn.commit()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill document report types from stored title and full text."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the rows that would change without writing.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Recompute auto and unlabeled rows, not only unlabeled ones.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max documents to process (0 = all).",
    )
    parser.add_argument(
        "--doc-id",
        action="append",
        dest="doc_ids",
        default=[],
        help="Only process these doc_id values (repeatable).",
    )
    return parser.parse_args()


def main() -> int:
    _setup_path()
    args = parse_args()
    conn = connect_db()
    try:
        targets = list_targets(conn)
        if args.doc_ids:
            wanted = set(args.doc_ids)
            targets = [t for t in targets if t.doc_id in wanted]
        targets = [t for t in targets if needs_write(t, force=args.force)]
        if args.limit > 0:
            targets = targets[: args.limit]
        print(f"{len(targets)} document(s) to update")
        updated = 0
        for target in targets:
            label = target.title or target.doc_id
            print(
                f"{target.doc_id} ({label!r}) "
                f"{target.report_type!r} -> {target.classified!r}"
            )
            if args.dry_run:
                continue
            apply_one(conn, target)
            updated += 1
            print(f"MYDEBUG → backfilled {target.doc_id} report_type={target.classified!r}")
        if args.dry_run:
            print("dry-run: no rows written")
        else:
            print(f"updated {updated}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
