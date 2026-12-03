"""PDF inspection, text extraction, markup detection, and bounded page rendering.

Standalone module (no server/tools import) so unit and integration tests run directly.
Uses installed system binaries (pdfinfo, pdftotext, pdftoppm) plus pypdf, Pillow, OpenCV.
"""

from __future__ import annotations

import base64
import io
import math
import os
import re
import signal
import subprocess
import tempfile
import threading
from pathlib import Path

from PIL import Image

# Guard against decompression-bomb raster outputs before decoding pixels.
Image.MAX_IMAGE_PIXELS = 45_000_000

PDF_MAGIC = b"%PDF-"
MAX_PDF_PAGES = 300
PDF_INFO_TIMEOUT_S = 5
PDF_TEXT_TIMEOUT_S = 20
PDF_RENDER_TIMEOUT_S = 30
PDF_BATCH_RENDER_TIMEOUT_S = 60
MAX_RENDER_PIXELS = 3_800_000  # below Ollama qwen3.6 image_max_pixels (4,194,304)
MAX_RENDER_EDGE_PX = 2200
MIN_RENDER_DPI = 40
MAX_FULL_PAGE_DPI = 150
MAX_CROP_DPI = 300
MAX_MARKUP_SCAN_PAGES = 80
MARKUP_SCAN_MAX_PIXELS = 1_200_000  # fast low-res pass (~1100-1400px wide)

# Bound concurrent Poppler/OpenCV jobs on the shared GPU inference host.
_PDF_RENDER_SEMAPHORE = threading.Semaphore(2)


class PdfViewError(ValueError):
    """Raised on invalid, unreadable, oversized, or timed-out PDF operations."""


def _run_cmd(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    """Run subprocess in its own process group; SIGKILL whole group on timeout."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise PdfViewError(f"{cmd[0]} timed out after {timeout}s")
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def validate_pdf_bytes(raw: bytes) -> None:
    """Check %PDF- magic header before handing bytes to Poppler or pypdf."""
    if not raw or not raw[:5] == PDF_MAGIC:
        raise PdfViewError("file does not start with a valid %PDF- header")


def validate_pdf_file(pdf_path: Path) -> None:
    """Check file exists and begins with %PDF- magic bytes."""
    if not pdf_path.is_file():
        raise PdfViewError(f"{pdf_path.name!r} is not a file")
    with pdf_path.open("rb") as f:
        head = f.read(5)
    if head != PDF_MAGIC:
        raise PdfViewError(f"{pdf_path.name!r} does not have a valid %PDF- header")


def _parse_pdfinfo_output(text: str) -> dict:
    """Parse pdfinfo -box stdout into page count, rotation, and MediaBox/CropBox sizes."""
    pages = 0
    m = re.search(r"^Pages:\s*(\d+)", text, re.MULTILINE)
    if m:
        pages = int(m.group(1))
    encrypted = bool(re.search(r"^Encrypted:\s*yes", text, re.MULTILINE | re.IGNORECASE))
    rot = 0
    mr = re.search(r"^Page\s+rot:\s*(\d+)", text, re.MULTILINE)
    if mr:
        rot = int(mr.group(1)) % 360

    # Default page size in points (72 pts = 1 in)
    w_pt, h_pt = 612.0, 792.0
    ms = re.search(r"^Page\s+size:\s*([\d.]+)\s*x\s*([\d.]+)\s*pts", text, re.MULTILINE)
    if ms:
        w_pt, h_pt = float(ms.group(1)), float(ms.group(2))
    return {
        "pages": pages,
        "encrypted": encrypted,
        "default_size_in": [round(w_pt / 72.0, 2), round(h_pt / 72.0, 2)],
        "default_rot": rot,
    }


def _page_size_inches(pdf_path: Path, page: int) -> tuple[float, float]:
    """Return rendered (width_in, height_in) for 1-based page accounting for rotation."""
    res = _run_cmd(
        ["pdfinfo", "-f", str(page), "-l", str(page), "-box", str(pdf_path)],
        timeout=PDF_INFO_TIMEOUT_S,
    )
    if res.returncode != 0:
        raise PdfViewError(f"pdfinfo failed on page {page}: {res.stderr.decode(errors='replace')[:200]}")
    out = res.stdout.decode("utf-8", errors="replace")
    ms = re.search(r"^Page\s+\d+\s+size:\s*([\d.]+)\s*x\s*([\d.]+)\s*pts", out, re.MULTILINE)
    if not ms:
        ms = re.search(r"^Page\s+size:\s*([\d.]+)\s*x\s*([\d.]+)\s*pts", out, re.MULTILINE)
    if ms:
        w_pt, h_pt = float(ms.group(1)), float(ms.group(2))
    else:
        w_pt, h_pt = 612.0, 792.0
    mr = re.search(r"^Page\s+\d+\s+rot:\s*(\d+)", out, re.MULTILINE)
    if not mr:
        mr = re.search(r"^Page\s+rot:\s*(\d+)", out, re.MULTILINE)
    rot = int(mr.group(1)) % 360 if mr else 0
    # pdfinfo reports page size unrotated in some poppler builds; check CropBox/MediaBox consistency
    # Note: poppler pdfinfo "Page N size" already reflects CropBox dimensions, not swapped on rot=90/270
    if rot in (90, 270):
        # Verify whether CropBox dims match w_pt x h_pt; if so, visual dims are swapped
        mc = re.search(r"^Page\s+\d+\s+CropBox:\s*([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)", out, re.MULTILINE)
        if mc:
            cb_w = abs(float(mc.group(3)) - float(mc.group(1)))
            cb_h = abs(float(mc.group(4)) - float(mc.group(2)))
            if abs(cb_w - w_pt) < 2.0 and abs(cb_h - h_pt) < 2.0:
                w_pt, h_pt = h_pt, w_pt
    return max(0.5, w_pt / 72.0), max(0.5, h_pt / 72.0)


def get_pdf_metadata(pdf_path: Path, max_pages: int = MAX_PDF_PAGES) -> dict:
    """Fast metadata read via pdfinfo + pypdf annotation counts (zero rendering)."""
    validate_pdf_file(pdf_path)
    res = _run_cmd(["pdfinfo", "-box", str(pdf_path)], timeout=PDF_INFO_TIMEOUT_S)
    if res.returncode != 0:
        raise PdfViewError(f"unreadable PDF: {res.stderr.decode(errors='replace')[:200]}")
    info = _parse_pdfinfo_output(res.stdout.decode("utf-8", errors="replace"))
    pages = info["pages"]
    if pages <= 0:
        raise PdfViewError("PDF reports 0 pages")
    if pages > max_pages:
        raise PdfViewError(f"PDF has {pages} pages, over the {max_pages}-page cap")

    annots_by_page: dict[str, int] = {}
    total_annots = 0
    page_sizes_in: list[list[float]] = []
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(pdf_path))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                pass
        for idx, pg in enumerate(reader.pages[:max_pages], 1):
            box = pg.cropbox or pg.mediabox
            w_in = round(float(box.width) / 72.0, 2)
            h_in = round(float(box.height) / 72.0, 2)
            rot = int(pg.get("/Rotate") or 0) % 360
            if rot in (90, 270):
                w_in, h_in = h_in, w_in
            page_sizes_in.append([w_in, h_in])
            ann = pg.get("/Annots")
            if ann:
                cnt = len(ann)
                if cnt > 0:
                    annots_by_page[str(idx)] = cnt
                    total_annots += cnt
    except Exception:
        page_sizes_in = [info["default_size_in"]]

    return {
        "pages": pages,
        "encrypted": info["encrypted"],
        "file_size_bytes": pdf_path.stat().st_size,
        "page_sizes_in": page_sizes_in[:20],
        "page_sizes_truncated": len(page_sizes_in) > 20,
        "total_annotations": total_annots,
        "annotations_by_page": annots_by_page,
    }


def _collapse_layout_whitespace(text: str) -> str:
    """Trim CAD wide-sheet whitespace inflation without destroying table columns."""
    lines = []
    for line in text.splitlines():
        s = line.rstrip()
        if s:
            s = re.sub(r"[ \t]{4,}", "  ", s)
        lines.append(s)
    out = "\n".join(lines)
    return re.sub(r"\n{4,}", "\n\n\n", out)


def extract_pdf_pages_text(
    pdf_path: Path,
    page_from: int = 1,
    page_to: int | None = None,
    collapse_spaces: bool = True,
) -> dict:
    """Extract text for a 1-based inclusive page range via pdftotext."""
    validate_pdf_file(pdf_path)
    meta = get_pdf_metadata(pdf_path)
    total_pages = meta["pages"]
    p1 = max(1, min(int(page_from or 1), total_pages))
    if page_to is None:
        p2 = min(total_pages, p1 + 9)
    else:
        p2 = max(p1, min(int(page_to), total_pages))
    # Bound one call to at most 25 pages of text extraction
    if p2 - p1 + 1 > 25:
        p2 = p1 + 24

    parts = []
    thin_pages = []
    for p in range(p1, p2 + 1):
        res = _run_cmd(
            ["pdftotext", "-f", str(p), "-l", str(p), "-layout", str(pdf_path), "-"],
            timeout=PDF_TEXT_TIMEOUT_S,
        )
        txt = res.stdout.decode("utf-8", errors="replace") if res.returncode == 0 else ""
        if collapse_spaces:
            txt = _collapse_layout_whitespace(txt)
        stripped = txt.strip()
        if len(stripped) < 15:
            thin_pages.append(p)
        parts.append(f"--- page {p} ---\n{txt}")

    return {
        "text": "\n".join(parts),
        "total_pages": total_pages,
        "page_from": p1,
        "page_to": p2,
        "thin_pages": thin_pages,
    }


def search_pdf_text(pdf_path: Path, query: str, max_matches: int = 20) -> dict:
    """Case-insensitive substring search across all PDF pages (pdftotext per page)."""
    validate_pdf_file(pdf_path)
    meta = get_pdf_metadata(pdf_path)
    total_pages = meta["pages"]
    q_low = query.lower()
    matches = []
    # Single pdftotext call with form-feed (\x0c) page splits is much faster than N subprocesses
    res = _run_cmd(["pdftotext", "-layout", str(pdf_path), "-"], timeout=PDF_TEXT_TIMEOUT_S * 2)
    if res.returncode != 0:
        raise PdfViewError(f"pdftotext failed: {res.stderr.decode(errors='replace')[:200]}")
    raw_pages = res.stdout.decode("utf-8", errors="replace").split("\x0c")
    for p_idx, page_txt in enumerate(raw_pages[:total_pages], 1):
        clean = _collapse_layout_whitespace(page_txt)
        lines = clean.splitlines()
        for l_idx, line in enumerate(lines, 1):
            if q_low in line.lower():
                lo = max(0, l_idx - 2)
                hi = min(len(lines), l_idx + 1)
                matches.append({
                    "page": p_idx,
                    "line": l_idx,
                    "snippet": "\n".join(lines[lo:hi])[:400],
                })
                if len(matches) >= max_matches:
                    return {
                        "total_pages": total_pages,
                        "matches": matches,
                        "truncated": True,
                    }
    return {
        "total_pages": total_pages,
        "matches": matches,
        "truncated": False,
    }


def _classify_rgb_color(rgb: list[float] | None) -> str:
    """Map PDF 0..1 RGB tuple to coarse color name."""
    if not rgb or len(rgb) < 3:
        return "unknown"
    r, g, b = float(rgb[0]), float(rgb[1]), float(rgb[2])
    if r > 0.55 and g < 0.35 and b < 0.35:
        return "red"
    if r > 0.65 and g < 0.45 and b > 0.45:
        return "red"  # magenta/pink redline
    if b > 0.55 and r < 0.35 and g < 0.45:
        return "blue"
    if g > 0.50 and r < 0.35 and b < 0.35:
        return "green"
    if r > 0.70 and g > 0.60 and b < 0.35:
        return "yellow"
    if r > 0.70 and 0.30 <= g <= 0.65 and b < 0.25:
        return "orange"
    return f"rgb({r:.2f},{g:.2f},{b:.2f})"


def _pdf_rect_to_norm(rect, cropbox, rotate: int) -> list[float]:
    """Convert PDF y-up [x0,y0,x1,y1] to normalized top-left [0..1] visual bbox."""
    cx0, cy0 = float(cropbox.left), float(cropbox.bottom)
    cw = max(1.0, float(cropbox.width))
    ch = max(1.0, float(cropbox.height))
    rx0, ry0, rx1, ry1 = [float(v) for v in rect]
    # Normalize in unrotated top-left space first
    nx0 = max(0.0, min(1.0, (min(rx0, rx1) - cx0) / cw))
    nx1 = max(0.0, min(1.0, (max(rx0, rx1) - cx0) / cw))
    ny0 = max(0.0, min(1.0, 1.0 - (max(ry0, ry1) - cy0) / ch))
    ny1 = max(0.0, min(1.0, 1.0 - (min(ry0, ry1) - cy0) / ch))
    rot = rotate % 360
    if rot == 90:
        return [round(1.0 - ny1, 4), round(nx0, 4), round(1.0 - ny0, 4), round(nx1, 4)]
    if rot == 180:
        return [round(1.0 - nx1, 4), round(1.0 - ny1, 4), round(1.0 - nx0, 4), round(1.0 - ny0, 4)]
    if rot == 270:
        return [round(ny0, 4), round(1.0 - nx1, 4), round(ny1, 4), round(1.0 - nx0, 4)]
    return [round(nx0, 4), round(ny0, 4), round(nx1, 4), round(ny1, 4)]


def _parse_page_spec(spec: str, total_pages: int, max_pages: int = MAX_MARKUP_SCAN_PAGES) -> list[int]:
    """Parse 'all', '3', '1-5', or '1,3,5-7' into bounded sorted 1-based page list."""
    if not spec or str(spec).strip().lower() == "all":
        return list(range(1, min(total_pages, max_pages) + 1))
    out: set[int] = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_s, b_s = part.split("-", 1)
            a, b = int(a_s.strip()), int(b_s.strip())
            for p in range(max(1, min(a, b)), min(total_pages, max(a, b)) + 1):
                out.add(p)
        else:
            p = int(part)
            if 1 <= p <= total_pages:
                out.add(p)
    return sorted(out)[:max_pages]


def _pil_color_mask(im: Image.Image, color: str) -> Image.Image:
    """Build C-speed binary 'L' mask (0 or 255) for requested markup color using Pillow HSV."""
    from PIL import ImageChops

    hsv = im.convert("HSV")
    h_band, s_band, v_band = hsv.split()
    c = (color or "red").strip().lower()

    # PIL HSV scales H to 0..255 (0=red, 42=yellow, 85=green, 170=blue, 255=red)
    if c == "blue":
        h_lut = [255 if 135 <= x <= 190 else 0 for x in range(256)]
        s_min, v_min = 70, 50
    elif c == "green":
        h_lut = [255 if 55 <= x <= 120 else 0 for x in range(256)]
        s_min, v_min = 65, 45
    elif c == "yellow":
        h_lut = [255 if 26 <= x <= 52 else 0 for x in range(256)]
        s_min, v_min = 70, 100
    elif c == "orange":
        h_lut = [255 if 14 <= x <= 32 else 0 for x in range(256)]
        s_min, v_min = 80, 80
    else:  # red (including crimson and pinkish-red CAD redlines)
        h_lut = [255 if (x <= 18 or x >= 232) else 0 for x in range(256)]
        s_min, v_min = 65, 55

    s_lut = [255 if x >= s_min else 0 for x in range(256)]
    v_lut = [255 if x >= v_min else 0 for x in range(256)]
    return ImageChops.darker(
        ImageChops.darker(h_band.point(h_lut), s_band.point(s_lut)),
        v_band.point(v_lut),
    )


def _find_mask_boxes_pil(mask: Image.Image) -> list[tuple[float, list[float]]]:
    """Find connected colored regions on a binary 'L' mask using pure Pillow + fast grid BFS."""
    from PIL import ImageFilter

    iw, ih = mask.size
    if not mask.getbbox():
        return []
    # Dilate thin 1-2px CAD box strokes so dashed/thin borders stay connected
    dilated = mask.filter(ImageFilter.MaxFilter(5))
    # Downsample to a fast ~240px-longest-edge grid for O(N) flood-fill
    scale = min(1.0, 240.0 / float(max(iw, ih)))
    gw = max(16, int(round(iw * scale)))
    gh = max(16, int(round(ih * scale)))
    grid = dilated.resize((gw, gh), Image.Resampling.BILINEAR)
    px = grid.tobytes()

    visited = bytearray(gw * gh)
    raw_boxes: list[tuple[float, list[float]]] = []
    grid_area = float(gw * gh)

    for y0 in range(gh):
        row_off = y0 * gw
        for x0 in range(gw):
            idx0 = row_off + x0
            if visited[idx0] or px[idx0] < 32:
                continue
            visited[idx0] = 1
            stack = [(x0, y0)]
            min_x = max_x = x0
            min_y = max_y = y0
            while stack:
                cx, cy = stack.pop()
                if cx < min_x: min_x = cx
                if cx > max_x: max_x = cx
                if cy < min_y: min_y = cy
                if cy > max_y: max_y = cy
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if 0 <= nx < gw and 0 <= ny < gh:
                        nidx = ny * gw + nx
                        if not visited[nidx] and px[nidx] >= 32:
                            visited[nidx] = 1
                            stack.append((nx, ny))
            bw = max_x - min_x + 1
            bh = max_y - min_y + 1
            area_frac = (bw * bh) / grid_area
            if bw < 3 or bh < 2:
                continue
            if area_frac < 0.00018 or area_frac > 0.85:
                continue
            bbox = [
                round(min_x / gw, 4),
                round(min_y / gh, 4),
                round((max_x + 1) / gw, 4),
                round((max_y + 1) / gh, 4),
            ]
            raw_boxes.append((area_frac, bbox))
    return raw_boxes


def _extract_region_text(pdf_path: Path, page: int, w_in: float, h_in: float, bbox: list[float]) -> str:
    """Fast pdftotext crop inside a normalized [x0,y0,x1,y1] bbox at 72 DPI points."""
    x0, y0, x1, y1 = bbox
    px = max(0, int(x0 * w_in * 72.0) - 4)
    py = max(0, int(y0 * h_in * 72.0) - 4)
    pw = max(8, int((x1 - x0) * w_in * 72.0) + 8)
    ph = max(8, int((y1 - y0) * h_in * 72.0) + 8)
    try:
        res = _run_cmd(
            [
                "pdftotext", "-f", str(page), "-l", str(page),
                "-x", str(px), "-y", str(py), "-W", str(pw), "-H", str(ph),
                str(pdf_path), "-",
            ],
            timeout=5,
        )
        if res.returncode == 0:
            txt = re.sub(r"\s+", " ", res.stdout.decode("utf-8", errors="replace")).strip()
            return txt[:300]
    except PdfViewError:
        pass
    return ""


def _boxes_overlap(a: list[float], b: list[float], thresh: float = 0.45) -> bool:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return False
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(1e-9, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-9, (b[2] - b[0]) * (b[3] - b[1]))
    return (inter / min(area_a, area_b)) >= thresh


def _extract_annot_color(annot) -> str:
    """Resolve annotation color from /C, /IC, or /DA RGB operators (Bluebeam/Acrobat FreeText)."""
    col_raw = annot.get("/C") or annot.get("/IC")
    if col_raw:
        try:
            vals = [float(v) for v in col_raw]
            if len(vals) >= 3:
                return _classify_rgb_color(vals)
        except Exception:
            pass
    da = str(annot.get("/DA") or "")
    m = re.search(r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+r[gG]\b", da)
    if m:
        return _classify_rgb_color([float(m.group(1)), float(m.group(2)), float(m.group(3))])
    return "unknown"


def _contiguous_runs(pages: list[int]) -> list[tuple[int, int]]:
    if not pages:
        return []
    runs = []
    start = prev = pages[0]
    for p in pages[1:]:
        if p == prev + 1:
            prev = p
        else:
            runs.append((start, prev))
            start = prev = p
    runs.append((start, prev))
    return runs


def find_pdf_markups(
    pdf_path: Path,
    color: str = "red",
    pages: str = "all",
    max_regions: int = 40,
) -> dict:
    """Locate colored markup boxes/annotations (JSON-only, zero vision image budget).

    Pass 1: inspects ALL native PDF /Annots via pypdf (instant, preserves exact /Contents & /DA color).
    Pass 2: batched low-res Poppler + pure-Pillow HSV scan across up to 80 pages to catch flattened CAD markups.
    """
    validate_pdf_file(pdf_path)
    meta = get_pdf_metadata(pdf_path)
    total_pages = meta["pages"]
    is_all = (not pages) or str(pages).strip().lower() == "all"
    annot_pages = list(range(1, total_pages + 1)) if is_all else _parse_page_spec(pages, total_pages, MAX_PDF_PAGES)
    visual_pages = _parse_page_spec(pages, total_pages, MAX_MARKUP_SCAN_PAGES)
    max_regions = max(1, min(int(max_regions or 40), 80))
    want_color = (color or "red").strip().lower()

    results: list[dict] = []
    other_annotations: list[dict] = []
    other_annot_count = 0

    # Pass 1: native PDF /Annots via pypdf across ALL requested pages (instant)
    markup_subtypes = {
        "/Square", "/Circle", "/FreeText", "/Highlight", "/Ink",
        "/Stamp", "/Polygon", "/PolyLine", "/Text", "/Line", "/StrikeOut", "/Underline",
    }
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(pdf_path))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                pass
        for p in annot_pages:
            pg = reader.pages[p - 1]
            annots = pg.get("/Annots") or []
            cropbox = pg.cropbox or pg.mediabox
            rot = int(pg.get("/Rotate") or 0) % 360
            for a_ref in annots:
                try:
                    a = a_ref.get_object()
                    subtype = str(a.get("/Subtype") or "")
                    if subtype not in markup_subtypes:
                        continue
                    rect = a.get("/Rect")
                    if not rect or len(rect) != 4:
                        continue
                    col_name = _extract_annot_color(a)
                    contents = str(a.get("/Contents") or "").strip()
                    author = str(a.get("/T") or "").strip()
                    bbox = _pdf_rect_to_norm(rect, cropbox, rot)
                    entry = {
                        "page": p,
                        "source": "pdf_annotation",
                        "subtype": subtype.lstrip("/"),
                        "color": col_name,
                        "author": author[:80],
                        "bbox": bbox,
                        "text": contents[:400],
                    }
                    if want_color != "any" and col_name != want_color and not contents:
                        other_annot_count += 1
                        if len(other_annotations) < 20:
                            other_annotations.append(entry)
                        continue
                    entry["id"] = len(results) + 1
                    results.append(entry)
                except Exception:
                    continue
    except Exception:
        pass

    # Pass 2: batched low-res Poppler + pure-Pillow HSV color region scan (catches flattened CAD markups)
    visual_candidates: list[dict] = []
    # Compute one safe low-res DPI from first page size (Poppler -scale-to 1400 caps every page regardless)
    w0, h0 = _page_size_inches(pdf_path, visual_pages[0]) if visual_pages else (17.0, 11.0)
    scan_dpi = min(90, max(MIN_RENDER_DPI, int(math.sqrt(MARKUP_SCAN_MAX_PIXELS / max(1.0, w0 * h0)))))

    with tempfile.TemporaryDirectory(prefix="levi_mkup_") as tmp_dir:
        for run_idx, (r_start, r_end) in enumerate(_contiguous_runs(visual_pages)):
            prefix = os.path.join(tmp_dir, f"r{run_idx}")
            with _PDF_RENDER_SEMAPHORE:
                res = _run_cmd(
                    [
                        "pdftoppm", "-r", str(scan_dpi), "-scale-to", "1400",
                        "-f", str(r_start), "-l", str(r_end), "-png", str(pdf_path), prefix,
                    ],
                    timeout=PDF_BATCH_RENDER_TIMEOUT_S,
                )
            if res.returncode != 0:
                continue
            imgs = sorted(f for f in os.listdir(tmp_dir) if f.startswith(f"r{run_idx}-") and f.endswith(".png"))
            for img_name in imgs:
                m_pg = re.search(r"-(\d+)\.png$", img_name)
                if not m_pg:
                    continue
                p = int(m_pg.group(1))
                img_path = os.path.join(tmp_dir, img_name)
                with Image.open(img_path) as im:
                    iw, ih = im.size
                    if iw * ih > MAX_RENDER_PIXELS * 2:
                        continue
                    mask = _pil_color_mask(im, want_color)
                    raw_boxes = _find_mask_boxes_pil(mask)
                if not raw_boxes:
                    continue

                raw_boxes.sort(key=lambda t: -t[0])
                merged: list[list[float]] = []
                for _area, b in raw_boxes:
                    merged_into = False
                    for i, eb in enumerate(merged):
                        pad_e = [max(0.0, eb[0] - 0.01), max(0.0, eb[1] - 0.01), min(1.0, eb[2] + 0.01), min(1.0, eb[3] + 0.01)]
                        if _boxes_overlap(b, pad_e, thresh=0.25):
                            merged[i] = [
                                round(min(eb[0], b[0]), 4),
                                round(min(eb[1], b[1]), 4),
                                round(max(eb[2], b[2]), 4),
                                round(max(eb[3], b[3]), 4),
                            ]
                            merged_into = True
                            break
                    if not merged_into:
                        merged.append(b)

                if merged:
                    pw_in, ph_in = _page_size_inches(pdf_path, p)
                for b in merged:
                    if any(r["page"] == p and _boxes_overlap(r["bbox"], b, thresh=0.4) for r in results):
                        continue
                    txt = _extract_region_text(pdf_path, p, pw_in, ph_in, b)
                    visual_candidates.append({
                        "page": p,
                        "source": "visual_color_scan",
                        "subtype": f"{want_color}_region",
                        "color": want_color,
                        "bbox": b,
                        "text": txt,
                    })

    visual_candidates.sort(key=lambda r: (r["page"], r["bbox"][1], r["bbox"][0]))
    for vc in visual_candidates:
        if len(results) >= max_regions:
            break
        vc["id"] = len(results) + 1
        results.append(vc)

    truncated = (len(results) >= max_regions and len(visual_candidates) > 0) or (len(visual_pages) < total_pages)
    out = {
        "total_pages": total_pages,
        "annotation_pages_scanned": f"1-{total_pages}" if is_all else pages,
        "visual_pages_scanned": f"{visual_pages[0]}-{visual_pages[-1]}" if visual_pages else "",
        "color": want_color,
        "markup_count": len(results),
        "other_color_annotations_skipped": other_annot_count,
        "truncated": truncated,
        "markups": results,
        "next_step_hint": (
            "Pass any markup's page and bbox as region=[x0,y0,x1,y1] into view_pdf_page "
            "to zoom in at high DPI and visually read the exact context around the note."
            if results else
            "No colored markup regions detected on the scanned pages. Use view_pdf_page on individual pages to inspect visually."
        ),
    }
    if other_annotations:
        out["other_annotations"] = other_annotations
    return out


def render_pdf_page(
    pdf_path: Path,
    page: int = 1,
    region: list[float] | None = None,
) -> dict:
    """Render one PDF page (or high-DPI zoomed crop) clamped under MAX_RENDER_PIXELS.

    Returns {"jpeg_bytes": bytes, "mime": "image/jpeg", "width": int, "height": int,
             "page": int, "total_pages": int, "dpi": int, "region": list|None}.
    """
    validate_pdf_file(pdf_path)
    meta = get_pdf_metadata(pdf_path)
    total_pages = meta["pages"]
    p = int(page)
    if p < 1 or p > total_pages:
        raise PdfViewError(f"page {p} out of range (PDF has {total_pages} page(s))")

    w_in, h_in = _page_size_inches(pdf_path, p)

    norm_region = None
    if region is not None:
        if not isinstance(region, (list, tuple)) or len(region) != 4:
            raise PdfViewError("region must be [x0, y0, x1, y1] in normalized 0.0..1.0 coordinates")
        rx0, ry0, rx1, ry1 = [float(v) for v in region]
        rx0, rx1 = max(0.0, min(rx0, rx1)), min(1.0, max(rx0, rx1))
        ry0, ry1 = max(0.0, min(ry0, ry1)), min(1.0, max(ry0, ry1))
        if (rx1 - rx0) < 0.01 or (ry1 - ry0) < 0.01:
            raise PdfViewError("region width and height must each be at least 0.01")
        # Pad 6% around region so box edges and adjacent arrows/callouts stay visible
        pad_x = max(0.02, (rx1 - rx0) * 0.08)
        pad_y = max(0.02, (ry1 - ry0) * 0.08)
        rx0 = max(0.0, rx0 - pad_x)
        ry0 = max(0.0, ry0 - pad_y)
        rx1 = min(1.0, rx1 + pad_x)
        ry1 = min(1.0, ry1 + pad_y)
        norm_region = [round(rx0, 4), round(ry0, 4), round(rx1, 4), round(ry1, 4)]

        cw_in = max(0.25, w_in * (rx1 - rx0))
        ch_in = max(0.25, h_in * (ry1 - ry0))
        dpi = min(MAX_CROP_DPI, max(72, int(math.sqrt(MAX_RENDER_PIXELS / (cw_in * ch_in)))))
        full_w = max(1, int(round(w_in * dpi)))
        full_h = max(1, int(round(h_in * dpi)))
        cx = max(0, int(rx0 * full_w))
        cy = max(0, int(ry0 * full_h))
        cw = max(32, min(full_w - cx, int(math.ceil((rx1 - rx0) * full_w))))
        ch = max(32, min(full_h - cy, int(math.ceil((ry1 - ry0) * full_h))))
        cmd_extra = ["-x", str(cx), "-y", str(cy), "-W", str(cw), "-H", str(ch)]
    else:
        dpi = min(MAX_FULL_PAGE_DPI, max(MIN_RENDER_DPI, int(math.sqrt(MAX_RENDER_PIXELS / max(1.0, w_in * h_in)))))
        cmd_extra = ["-scale-to", str(MAX_RENDER_EDGE_PX)]

    with tempfile.TemporaryDirectory(prefix="levi_render_") as tmp_dir:
        prefix = os.path.join(tmp_dir, "pg")
        cmd = [
            "pdftoppm", "-r", str(dpi), "-f", str(p), "-l", str(p),
            *cmd_extra, "-jpeg", "-jpegopt", "quality=88", str(pdf_path), prefix,
        ]
        with _PDF_RENDER_SEMAPHORE:
            res = _run_cmd(cmd, timeout=PDF_RENDER_TIMEOUT_S)
        if res.returncode != 0:
            raise PdfViewError(f"pdftoppm failed on page {p}: {res.stderr.decode(errors='replace')[:200]}")
        imgs = sorted(f for f in os.listdir(tmp_dir) if f.startswith("pg") and f.endswith(".jpg"))
        if not imgs:
            raise PdfViewError(f"pdftoppm produced no image for page {p}")
        img_path = os.path.join(tmp_dir, imgs[0])
        with Image.open(img_path) as im:
            im.load()
            w, h = im.size
            if w * h > MAX_RENDER_PIXELS:
                scale = math.sqrt(MAX_RENDER_PIXELS / float(w * h))
                nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
                im = im.resize((nw, nh), Image.LANCZOS)
                w, h = im.size
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=88, optimize=True)
            jpeg_bytes = buf.getvalue()

    return {
        "jpeg_bytes": jpeg_bytes,
        "mime": "image/jpeg",
        "width": w,
        "height": h,
        "page": p,
        "total_pages": total_pages,
        "dpi": dpi,
        "page_size_in": [round(w_in, 2), round(h_in, 2)],
        "region": norm_region,
    }
