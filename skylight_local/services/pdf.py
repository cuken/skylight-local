"""
PDFs for Magic Import (#138): the text layer *and* the pages as pictures.

## Why both, always

A PDF is not text. Its content streams are Flate-compressed, so decoding the
bytes as UTF-8 hands a model `%PDF-1.7`, object dictionaries and a run of
replacement characters — and the failure is silent, because a model given noise
returns an empty list rather than an error. That is what this module exists to
stop.

The obvious fix is to classify: digital-native PDFs have a text layer, scans do
not, so read one or rasterise the other. We do **both, unconditionally**, and
that is the better design for a reason worth writing down:

* The **text layer** is exact. Those are the real characters, not a model's
  reading of pixels — no confusing `5` for `S`, no dropped diacritic.
* The **page image** carries everything the text layer throws away. A newsletter
  is laid out: two columns, a table of dates, a heading in bold, a box around
  the bit that matters. Extracted text flattens all of it into one stream, and
  the order it comes out in is the order the PDF stored it, which need not be
  reading order. Structure *is* meaning here — "Tuesday" in a column header
  applies to everything beneath it.

Sending both lets the model reconcile them, and removes the classification step
entirely. There is no "is this a scan?" heuristic to get wrong, and a PDF that
is half scan and half text — a scanned permission slip appended to a typed
newsletter, which is exactly what a school sends — works without being a case
anybody had to think of.

## Bounded on purpose

A term calendar can be forty pages. Rendering forty pages into a vision prompt
would blow the context window, and on a reasoning model it does not even fail
cleanly — that is the `Truncated` lesson from `llm/ollama.py`, learned the hard
way. So pages are capped, and when the cap bites the caller is *told*, because
silently reading the first four pages of a forty-page document is the kind of
wrong answer nobody catches.
"""
from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger("skylight_local")

#: How many pages we are willing to put in front of a model. A newsletter is
#: one or two; a term calendar is forty and would truncate the request.
MAX_PAGES = 4

#: Rendering resolution. 150dpi is comfortably legible for body text at A4
#: while keeping a page around the size of a phone photo — which is the input
#: the vision path is already known to handle well.
RENDER_DPI = 150

#: PDFium works in points at 72dpi, so this is the multiplier it wants.
_SCALE = RENDER_DPI / 72.0


class PDFError(RuntimeError):
    """The file could not be read as a PDF at all."""


@dataclass
class PDFContent:
    """Everything we managed to get out of one PDF."""
    text: str = ""
    pages: list[bytes] = field(default_factory=list)
    total_pages: int = 0
    #: True when `total_pages` exceeded `MAX_PAGES` and we stopped early. The
    #: caller surfaces this rather than quietly reading part of a document.
    truncated: bool = False

    @property
    def has_anything(self) -> bool:
        return bool(self.text.strip() or self.pages)


def extract_text(blob: bytes) -> str:
    """
    The embedded text layer, page by page, or "" when there is none.

    A scan has no text layer and that is not an error — the rendered pages are
    what carries it. Failures here are downgraded to empty for the same reason:
    losing the exact characters is a smaller loss than failing the whole import
    when the pictures would have worked.
    """
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(blob))
        parts = []
        for number, page in enumerate(reader.pages[:MAX_PAGES], 1):
            try:
                text = (page.extract_text() or "").strip()
            except Exception:                # noqa: BLE001 - per page, keep going
                continue
            if text:
                parts.append(f"--- page {number} ---\n{text}")
        return "\n\n".join(parts)
    except Exception as exc:                 # noqa: BLE001
        log.info("pdf: no usable text layer (%s)", exc)
        return ""


def render_pages(blob: bytes, *, max_pages: int = MAX_PAGES
                 ) -> tuple[list[bytes], int]:
    """
    Each page as a PNG, plus how many pages the document actually had.

    PNG rather than JPEG deliberately: JPEG's ringing lands on exactly the
    high-contrast glyph edges a model is trying to read, and these go over a
    LAN to a local model, so the bytes are not the constraint.
    """
    try:
        import pypdfium2 as pdfium
        document = pdfium.PdfDocument(blob)
    except Exception as exc:                 # noqa: BLE001
        raise PDFError(f"Could not open that PDF: {exc}") from exc

    out: list[bytes] = []
    try:
        total = len(document)
        for index in range(min(total, max_pages)):
            page = document[index]
            image = page.render(scale=_SCALE).to_pil()
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            out.append(buffer.getvalue())
        return out, total
    finally:
        document.close()


def read(blob: bytes, *, max_pages: int = MAX_PAGES) -> PDFContent:
    """
    Both halves. See the module docstring for why it is never one or the other.

    Rendering is what must succeed: without pictures there is nothing for a
    vision model to look at. A missing text layer is survivable and common.
    """
    pages, total = render_pages(blob, max_pages=max_pages)
    content = PDFContent(
        text=extract_text(blob),
        pages=pages,
        total_pages=total,
        truncated=total > max_pages,
    )
    if not content.has_anything:
        raise PDFError("That PDF has no readable pages.")
    if content.truncated:
        log.info("pdf: read %d of %d pages", len(pages), total)
    return content
