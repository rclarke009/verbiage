#!/usr/bin/env python3
"""Local MCP that forwards verbiage lookups to TrueAI /ask on Render.

Run via Cursor (stdio). Credentials come from the environment, never from this file.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from mcp.server.fastmcp import FastMCP

TIMEOUT_SECONDS = 180
REPORT_TYPES = ("engineering", "roof", "window_test")

mcp = FastMCP("trueai")
_cached_token: str | None = None


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _base_url() -> str:
    base = _env("TRUEAI_BASE_URL").rstrip("/")
    if not base:
        raise RuntimeError("TRUEAI_BASE_URL is not set")
    return base


def _http_json(req: urllib.request.Request, timeout: int) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        err = RuntimeError(f"HTTP {exc.code}: {detail}")
        err.status = exc.code  # type: ignore[attr-defined]
        raise err from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"request failed: {exc.reason}") from exc


def _password_login() -> str:
    url = _env("SUPABASE_URL").rstrip("/")
    anon = _env("SUPABASE_ANON_KEY")
    email = _env("TRUEAI_EMAIL")
    password = _env("TRUEAI_PASSWORD")
    missing = [
        name
        for name, value in (
            ("SUPABASE_URL", url),
            ("SUPABASE_ANON_KEY", anon),
            ("TRUEAI_EMAIL", email),
            ("TRUEAI_PASSWORD", password),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "Set TRUEAI_TOKEN, or set "
            + ", ".join(missing)
            + " so the MCP can sign in to TrueAI."
        )
    body = json.dumps({"email": email, "password": password}).encode()
    req = urllib.request.Request(
        f"{url}/auth/v1/token?grant_type=password",
        data=body,
        headers={
            "apikey": anon,
            "Authorization": f"Bearer {anon}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        payload = _http_json(req, timeout=60)
    except RuntimeError as exc:
        raise RuntimeError(f"Supabase sign-in failed ({exc})") from exc
    token = payload.get("access_token")
    if not token:
        raise RuntimeError("Supabase sign-in returned no access_token")
    return token


def _access_token(*, force_refresh: bool = False) -> str:
    global _cached_token
    static = _env("TRUEAI_TOKEN")
    if static:
        return static
    if _cached_token and not force_refresh:
        return _cached_token
    _cached_token = _password_login()
    return _cached_token


def _post_ask(token: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"{_base_url()}/ask",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        return _http_json(req, timeout=TIMEOUT_SECONDS)
    except RuntimeError as exc:
        err = RuntimeError(f"TrueAI /ask failed ({exc})")
        status = getattr(exc, "status", None)
        if status is not None:
            err.status = status  # type: ignore[attr-defined]
        raise err from exc


def _format(payload: dict) -> str:
    lines = [payload.get("answer") or ""]
    chunks = payload.get("top_chunks") or []
    if chunks:
        lines.append("")
        lines.append("Sources:")
        for index, chunk in enumerate(chunks, 1):
            title = chunk.get("document_title") or "(untitled)"
            section = chunk.get("section_label") or ""
            report_type = chunk.get("report_type") or ""
            header = f"{index}. {title}"
            meta = " · ".join(part for part in (section, report_type) if part)
            if meta:
                header += f" — {meta}"
            lines.append(header)
            snippet = (chunk.get("content_snippet") or "").strip()
            if snippet:
                lines.append(snippet)
            lines.append("")
    lines.append(
        "Do not copy client names, street addresses, claim numbers, or parcel ids "
        "into inspection-suite template text. Keep the damage wording only."
    )
    return "\n".join(lines).strip()


@mcp.tool()
def search_report_verbiage(
    question: str,
    report_type: str | None = None,
    top_k: int = 6,
) -> str:
    """Look up phrasing from past TrueAI inspection reports.

    Snippets can contain client names and street addresses. When writing template
    text into the inspection suite, keep the damage wording and drop names, street
    addresses, claim numbers, and parcel ids.

    report_type: engineering, roof, or window_test. Omit to search the whole library.
    Wind, impact, and hail belong in the question; there is no separate damage-type filter.
    Roof-screen wording uses report_type roof (shingle + wind, tile + impact, hail).
    """
    question = (question or "").strip()
    if not question:
        return "question is required"
    chosen: str | None = None
    if report_type is not None and str(report_type).strip():
        chosen = str(report_type).strip().lower()
        if chosen not in REPORT_TYPES:
            return "report_type must be engineering, roof, or window_test"
    try:
        k = int(top_k)
    except (TypeError, ValueError):
        return "top_k must be an integer"
    k = max(1, min(k, 20))

    body: dict = {
        "question": question,
        "top_k": k,
        "use_rag": True,
        "query_mode": "rag",
    }
    if chosen:
        body["report_type"] = chosen

    try:
        token = _access_token()
        payload = _post_ask(token, body)
    except RuntimeError as exc:
        status = getattr(exc, "status", None)
        if status == 401 and not _env("TRUEAI_TOKEN"):
            try:
                token = _access_token(force_refresh=True)
                payload = _post_ask(token, body)
            except RuntimeError as retry_exc:
                return str(retry_exc)
        elif status == 401:
            return (
                "TrueAI rejected TRUEAI_TOKEN (expired or invalid). "
                "Clear TRUEAI_TOKEN, or set TRUEAI_EMAIL, TRUEAI_PASSWORD, "
                "SUPABASE_URL, and SUPABASE_ANON_KEY."
            )
        else:
            return str(exc)
    return _format(payload)


if __name__ == "__main__":
    mcp.run()
