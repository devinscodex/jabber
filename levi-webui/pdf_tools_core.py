"""Pure PDF-manipulation core, no Jabber/tools.py dependencies -- so it
can be fully unit tested in isolation before being wired into tools.py's
thin wrappers (which only add caps/permission checks and library I/O).
Mirrors the existing create_document/create_spreadsheet reportlab/
openpyxl pattern already in tools.py.
"""
import io

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from reportlab.lib.colors import Color


class PdfToolError(ValueError):
    """Raised for any caller-facing error (bad input, cap exceeded,
    invalid page number, etc) -- callers convert this to the project's
    {"result": "Error: ..."} shape, never let it propagate as a 500."""


def validate_pdf_bytes(raw: bytes) -> PdfReader:
    """Parse and sanity-check PDF bytes; raises PdfToolError with a
    plain message on anything invalid/encrypted -- never a raw pypdf
    traceback up to the caller."""
    if not raw:
        raise PdfToolError("empty file")
    try:
        reader = PdfReader(io.BytesIO(raw))
    except PdfReadError as e:
        raise PdfToolError(f"not a valid PDF: {e}") from e
    if reader.is_encrypted:
        raise PdfToolError("PDF is password-protected -- decrypt it first, this tool cannot read encrypted PDFs")
    if len(reader.pages) == 0:
        raise PdfToolError("PDF has zero pages")
    return reader


def build_pdf_from_sections(title: str, sections: list) -> bytes:
    """title + ordered list of {"heading": str, "body": str} -> PDF
    bytes. Mirrors create_document's reportlab-free docx shape, but
    with reportlab's own simple flowable layout (Platypus) so headings/
    paragraphs wrap and page-break automatically -- no manual y-cursor
    bookkeeping, which is what pdf_stamp-style raw canvas use would
    require for arbitrary-length prose."""
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    from xml.sax.saxutils import escape

    if not sections:
        raise PdfToolError("at least one section is required")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=LETTER,
                             topMargin=0.9 * inch, bottomMargin=0.75 * inch,
                             leftMargin=0.9 * inch, rightMargin=0.9 * inch)
    styles = getSampleStyleSheet()
    flow = []
    if title:
        flow.append(Paragraph(escape(title), styles["Title"]))
        flow.append(Spacer(1, 0.25 * inch))
    for s in sections:
        heading = str(s.get("heading", ""))
        body = str(s.get("body", ""))
        if heading:
            flow.append(Paragraph(escape(heading), styles["Heading1"]))
        for para in body.split("\n\n"):
            para = para.strip()
            if para:
                # Paragraph() renders literal newlines as nothing, so
                # turn single newlines into <br/> before escaping would
                # double-escape the tag -- escape first, then restore.
                esc = escape(para).replace("\n", "<br/>")
                flow.append(Paragraph(esc, styles["BodyText"]))
        flow.append(Spacer(1, 0.15 * inch))
    doc.build(flow)
    return buf.getvalue()


def merge_pdf_bytes(pdf_byte_list: list) -> bytes:
    """[bytes, bytes, ...] (2+) -> one merged PDF, in the given order.
    Each input validated independently so one bad file in the middle
    names itself in the error instead of a generic pypdf traceback."""
    if len(pdf_byte_list) < 2:
        raise PdfToolError("merge needs at least 2 PDFs")
    writer = PdfWriter()
    for i, raw in enumerate(pdf_byte_list):
        try:
            reader = validate_pdf_bytes(raw)
        except PdfToolError as e:
            raise PdfToolError(f"input #{i + 1}: {e}") from e
        for page in reader.pages:
            writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def reorder_pdf_pages(raw: bytes, page_order: list) -> bytes:
    """Reorder/delete/duplicate/rotate pages of one existing PDF.
    page_order: list of {"page": <1-based int>, "rotate": <0/90/180/270,
    optional, additive>} in the FINAL desired order. Omitting a page
    number deletes it; repeating one duplicates it. Empty page_order is
    rejected (would produce a zero-page PDF)."""
    reader = validate_pdf_bytes(raw)
    n = len(reader.pages)
    if not page_order:
        raise PdfToolError("page_order is empty -- would produce a zero-page PDF")
    writer = PdfWriter()
    for i, entry in enumerate(page_order):
        if isinstance(entry, dict):
            pg = entry.get("page")
            rot = entry.get("rotate", 0)
        else:
            pg, rot = entry, 0
        if not isinstance(pg, int) or pg < 1 or pg > n:
            raise PdfToolError(f"page_order[{i}]: page {pg!r} out of range (PDF has {n} page(s), 1-based)")
        if rot not in (0, 90, 180, 270, -90, -180, -270):
            raise PdfToolError(f"page_order[{i}]: rotate must be a multiple of 90, got {rot!r}")
        page = reader.pages[pg - 1]
        writer.add_page(page)
        if rot:
            writer.pages[-1].rotate(rot)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def stamp_pdf_bytes(raw: bytes, text: str, pages: list | None, x: float, y: float,
                     font_size: int = 36, rotation: int = 0, opacity: float = 0.5,
                     color: str = "#cc0000") -> bytes:
    """Overlay `text` at (x, y) in PDF points (origin bottom-left) on
    the given 1-based page numbers (None/empty = every page). Local-
    only text stamping -- NOT in-place content editing (see the real
    scoping note this was shipped with): covers date/draft/signature-
    line/correction-label stamps without any external LLM call."""
    reader = validate_pdf_bytes(raw)
    n = len(reader.pages)
    target_pages = set(pages) if pages else set(range(1, n + 1))
    for p in target_pages:
        if not isinstance(p, int) or p < 1 or p > n:
            raise PdfToolError(f"page {p!r} out of range (PDF has {n} page(s), 1-based)")
    if not text:
        raise PdfToolError("text is required")
    # Unlike reorder_pdf_pages' whole-page rotate (a real pypdf
    # constraint, multiples of 90 only), this is a canvas text
    # transform -- any angle is valid, and a 45 deg diagonal watermark
    # ("DRAFT") is the single most common real use of this parameter.
    # No validation needed here; left as a comment, not a dead check,
    # so a future reader doesn't reintroduce the 90-only mistake this
    # was caught and fixed from during unit testing.

    r, g, b = (int(color.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4))
    stamp_buf = io.BytesIO()
    c = canvas.Canvas(stamp_buf, pagesize=LETTER)
    c.saveState()
    c.setFillColor(Color(r, g, b, alpha=opacity))
    c.setFont("Helvetica-Bold", font_size)
    c.translate(x, y)
    c.rotate(rotation)
    c.drawString(0, 0, text)
    c.restoreState()
    c.showPage()
    c.save()
    stamp_reader = PdfReader(io.BytesIO(stamp_buf.getvalue()))
    stamp_page = stamp_reader.pages[0]

    writer = PdfWriter()
    for i, page in enumerate(reader.pages, start=1):
        writer.add_page(page)
        if i in target_pages:
            # merge_page on the writer's OWN attached copy, not the
            # reader's original -- doing it before add_page() hits a
            # pypdf deprecation warning (removed in 7.0.0) and is the
            # documented unreliable path; caught via the warnings
            # pytest surfaced during unit testing, not guessed at.
            writer.pages[-1].merge_page(stamp_page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
