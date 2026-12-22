"""Markdown editor → PDF export.

Vector PDF rendering via WeasyPrint. The SPA's RichEditor sends the
rendered editor HTML (tiptap output, attachment images already
inlined as data: URLs) plus a slugified ``title``; this router wraps
the body in a minimal HTML document, attaches the bundled
``static/print.css`` (which also pulls in ``katex/katex.min.css`` for
math), and streams back ``application/pdf`` bytes.

The CSS lives on disk so WeasyPrint resolves ``@font-face`` and
``@import`` URLs via ``file://`` rather than fetching anything from
the network — the export is fully offline and deterministic.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Response, status
from PIL import ImageFile
from pydantic import BaseModel, Field
from weasyprint import HTML, URLFetcher  # type: ignore[import-untyped]

from mycelium_api.deps import TenantCtx, tenant_ctx
from mycelium_api.filenames import slugify_filename
from mycelium_api.step_keys import StepKeyRoute

# WeasyPrint sets Pillow's LOAD_TRUNCATED_IMAGES for the whole process when
# it is imported (measured with 68.1, 2026-12-23), and the upload walk asks
# Pillow, with its defaults, what it draws (ADR-0111, point 3): set back,
# the walk decides as measured, and an image WeasyPrint cannot read whole is
# left out of the PDF with an error logged instead of drawn cut. The images
# an export draws are attachments the walk stored, which it read whole.
# ``storable._require_default_pillow`` fails every upload if this goes.
ImageFile.LOAD_TRUNCATED_IMAGES = False

router = APIRouter(route_class=StepKeyRoute, prefix="/export", tags=["export"])


# Resolved once: ``static/`` sits next to this package, beside the
# bundled KaTeX assets that ``print.css`` @imports.
_STATIC = Path(__file__).resolve().parents[1] / "static"
_PRINT_CSS = _STATIC / "print.css"


class _SafeUrlFetcher(URLFetcher):  # type: ignore[misc]  # weasyprint ships no stubs
    """Confine WeasyPrint's resource loading to what the export legitimately
    needs. The document HTML is CALLER-SUPPLIED, and WeasyPrint would otherwise
    resolve ``file:///...`` (reading arbitrary backend-pod files into the PDF --
    a local-file-inclusion / exfiltration shape) and ``http(s)://`` (SSRF to
    internal endpoints). Only two things are allowed: inline ``data:`` URIs (the
    SPA inlines attachment images as data: before sending) and ``file://`` under
    the bundled ``static/`` dir (print.css's own @font-face fonts + KaTeX). Any
    other url is refused; WeasyPrint then simply skips that resource, so the
    export still renders, minus the blocked (hostile) reference.

    A subclass of WeasyPrint's own fetcher rather than the bare callable it
    accepted until 68: the callable form is deprecated, and a deprecation left
    alone here is a security fence that disappears on an upgrade nobody
    connected with security. The scheme allowlist is now the base class's
    ``allowed_protocols``, which refuses everything else before this code
    runs; what stays here is the part no library can know, the containment of
    ``file:`` to one directory.

    The refusal is a plain ``ValueError`` on purpose. WeasyPrint catches
    everything that is not a ``FatalURLFetchingError`` and carries on without
    the resource, which is the behaviour the export wants: a hostile document
    must still render, minus what it tried to reach.
    """

    def __init__(self) -> None:
        super().__init__(allowed_protocols=frozenset({"data", "file"}))

    def fetch(self, url: str, headers: Any = None) -> Any:
        if urlparse(url).scheme.lower() == "file":
            path = Path(unquote(urlparse(url).path)).resolve()
            if not (path == _STATIC or _STATIC in path.parents):
                raise ValueError("export: refused resource url (file outside static)")
        return super().fetch(url, headers)


# Cap the inbound body so a runaway client can't OOM the renderer.
# 8 MiB covers very large notes with many inlined images.
_MAX_HTML_BYTES = 8 * 1024 * 1024


class PdfExportIn(BaseModel):
    """Inbound payload for /export/pdf.

    ``title`` becomes the PDF ``<title>`` and the ``Content-Disposition``
    filename. ``html`` is the editor body (no ``<html>`` / ``<head>``);
    the router builds the full document around it.
    """

    title: str = Field(min_length=1, max_length=240)
    html: str = Field(min_length=1)


def _wrap_html(title: str, body_html: str) -> str:
    """Wrap the editor body in a minimal HTML5 document.

    ``<title>`` drives the PDF title metadata; ``<h1 class="pdf-title">``
    is a styled cover heading that also feeds ``string-set: doc-title``
    so subsequent pages can reprint it in the running header.
    """
    safe_title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (
        "<!doctype html>"
        '<html lang="en"><head><meta charset="utf-8"/>'
        f"<title>{safe_title}</title>"
        "</head>"
        '<body><article class="pdf-doc">'
        f'<h1 class="pdf-title">{safe_title}</h1>'
        f"{body_html}"
        "</article></body></html>"
    )


@router.post(
    "/pdf",
    responses={
        200: {
            "content": {"application/pdf": {}},
            "description": "Rendered PDF bytes (attachment).",
        }
    },
)
async def export_pdf(
    payload: PdfExportIn,
    _ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> Response:
    """Render ``payload.html`` to a vector PDF and stream it back.

    The endpoint is per-tenant authenticated (the dependency runs the
    full identity + RLS check) but does not touch the database: the
    rendered HTML is the only input the SPA has just produced, and the
    PDF is not persisted.
    """
    html_size = len(payload.html.encode("utf-8"))
    if html_size > _MAX_HTML_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"html exceeds {_MAX_HTML_BYTES} bytes",
        )

    doc = _wrap_html(payload.title, payload.html)
    # ``base_url`` lets relative URLs inside body_html (rare; tiptap
    # emits absolute /attachments/... but we inline those client-side)
    # resolve sensibly without hitting the network. ``url_fetcher`` fences the
    # caller HTML off local files / the network (LFI / SSRF); see it above.
    # A fetcher per export, not a module singleton: it is an OpenerDirector with
    # a handler chain, which urllib does not document as thread-safe, and
    # building nine handlers is nothing beside rendering a PDF.
    html = HTML(string=doc, base_url=str(_STATIC), url_fetcher=_SafeUrlFetcher())
    buf = io.BytesIO()
    html.write_pdf(buf, stylesheets=[str(_PRINT_CSS)])
    pdf_bytes = buf.getvalue()

    filename = slugify_filename(payload.title) + ".pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
