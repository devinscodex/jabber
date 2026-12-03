"""End-to-end test battery for the Jabber PDF/large-file & CAD red-box overhaul.

Runs directly inside ~/levi-webui/ against real deployed pdf_view_core, tools, and server.
Cleans up all temporary test namespaces/files in finally.
"""

import base64
import hashlib
import io
import json
import os
import shutil
import threading
from pathlib import Path

from reportlab.lib.colors import black, blue, red
from reportlab.pdfgen import canvas
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    TextStringObject,
)

import pdf_view_core
import server
import tools


def build_cad_test_pdf(out_path: Path) -> bytes:
    """Build a 2-page ANSI D (34x22 in) CAD PDF with:
    - Page 1: flattened vector red box containing tiny 7pt CAD note
    - Page 2: native PDF /FreeText red annotation containing reviewer note
    """
    buf = io.BytesIO()
    w, h = 34 * 72, 22 * 72  # ANSI D landscape in points
    c = canvas.Canvas(buf, pagesize=(w, h))

    # Page 1: CAD border, title block, and a flattened red markup box
    c.setStrokeColor(black)
    c.setLineWidth(1.5)
    c.rect(36, 36, w - 72, h - 72)
    c.setFont("Helvetica", 12)
    c.drawString(72, h - 72, "FORMED WALL CAT ENCLOSURE REV B -- SHEET 1 OF 2")
    # Blue reference geometry (should not trigger red scan)
    c.setStrokeColor(blue)
    c.rect(200, 400, 600, 400)
    # Flattened RED markup box with small 8pt reviewer note
    bx, by, bw, bh = 1400, 900, 420, 140
    c.setStrokeColor(red)
    c.setLineWidth(4)
    c.rect(bx, by, bw, bh)
    c.setFillColor(red)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(bx + 15, by + 80, "REV NOTE: CHANGE FLANGE BOLT TO 3/8-16 SS")
    c.drawString(bx + 15, by + 55, "VERIFY GASKET CLEARANCE BEFORE FAB")
    c.showPage()

    # Page 2: CAD sheet with native PDF annotation (added via pypdf below)
    c.setStrokeColor(black)
    c.rect(36, 36, w - 72, h - 72)
    c.setFont("Helvetica", 12)
    c.drawString(72, h - 72, "FORMED WALL CAT ENCLOSURE REV B -- SHEET 2 OF 2")
    c.showPage()
    c.save()

    reader = PdfReader(io.BytesIO(buf.getvalue()))
    writer = PdfWriter()
    writer.append(reader)

    annot = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/FreeText"),
        NameObject("/Rect"): ArrayObject([
            FloatObject(600), FloatObject(700), FloatObject(1050), FloatObject(840),
        ]),
        NameObject("/C"): ArrayObject([FloatObject(1.0), FloatObject(0.0), FloatObject(0.0)]),
        NameObject("/T"): TextStringObject("Reviewer A"),
        NameObject("/Contents"): TextStringObject("VERIFY WELD CALLOUT ON SHEET 2"),
    })
    writer.add_annotation(page_number=1, annotation=annot)

    out_buf = io.BytesIO()
    writer.write(out_buf)
    raw = out_buf.getvalue()
    out_path.write_bytes(raw)
    return raw


def main():
    ns = "_test_pdf_overhaul_ns"
    other_ns = "_test_pdf_other_ns"
    proj_id = "0000000000000000000000000000beef"
    proj_dir = server.PROJ_DIR / ns
    up_dir = server.UPLOAD_DIR / ns / proj_id
    other_proj_dir = server.PROJ_DIR / other_ns

    try:
        proj_dir.mkdir(parents=True, exist_ok=True)
        up_dir.mkdir(parents=True, exist_ok=True)
        other_proj_dir.mkdir(parents=True, exist_ok=True)

        proj_meta = {
            "id": proj_id,
            "name": "Test PDF Overhaul",
            "created": 1.0,
            "linked_folder": str(up_dir.resolve()),
            "instructions": "",
            "upload_snapshot": True,
        }
        (proj_dir / f"{proj_id}.json").write_text(json.dumps(proj_meta), encoding="utf-8")

        # 1. Build real 2-page ANSI D CAD drawing PDF
        pdf_name = "CAD_REDLINE_TEST.pdf"
        pdf_path = up_dir / pdf_name
        pdf_raw = build_cad_test_pdf(pdf_path)

        # Hidden dotfile should be invisible to list_project_folder
        (up_dir / ".hidden_cache").write_text("ignore", encoding="utf-8")

        # 500KB text file to verify pagination kills the old 200KB wall
        big_lines = [f"LINE {i:05d}: standard engineering spec entry value={i*3}\n" for i in range(9500)]
        big_lines[7777] = "LINE 07777: SPECIAL_NEEDLE_BOLT_SPEC 3/8-16 SS\n"
        big_text = "".join(big_lines)
        assert len(big_text.encode("utf-8")) > 450_000
        (up_dir / "big_spec.txt").write_text(big_text, encoding="utf-8")

        # Fake PDF (bad magic bytes)
        (up_dir / "fake.pdf").write_bytes(b"NOT A REAL PDF FILE")

        # Test 1: validate_pdf_bytes rejects corrupt/0-byte/fake PDFs
        for bad in (b"", b"hello", b"%PDF"):
            try:
                pdf_view_core.validate_pdf_bytes(bad)
                raise AssertionError(f"Expected PdfViewError for {bad!r}")
            except pdf_view_core.PdfViewError:
                pass
        pdf_view_core.validate_pdf_bytes(pdf_raw)
        print("[PASS] 1. Magic-byte PDF validation")

        # Test 2: list_project_folder hides dotfiles and shows real .pdf
        listing = tools.list_project_folder("test", proj_id, ns)
        assert pdf_name in listing["entries"], listing
        assert ".hidden_cache" not in listing["entries"], listing
        print("[PASS] 2. list_project_folder shows .pdf and hides dotfiles")

        # Test 3: paginated read_project_file reassembles 500KB file byte-for-byte
        reassembled = []
        off = 0
        chunks = 0
        while True:
            r = tools.read_project_file("test", proj_id, ns, "big_spec.txt", offset=off, limit=60000)
            assert "error" not in r, r
            reassembled.append(r["content"])
            chunks += 1
            if r["next_offset"] is None:
                break
            off = r["next_offset"]
        assert "".join(reassembled) == big_text, "Reassembled text mismatch!"
        assert chunks >= 8, f"Expected >=8 chunks, got {chunks}"
        print(f"[PASS] 3. Paginated read_project_file reassembled {len(big_text):,} chars across {chunks} chunks")

        # Test 4: read_project_file reads .pdf text directly by page range
        rpdf = tools.read_project_file("test", proj_id, ns, pdf_name, page_from=1, page_to=2)
        assert "error" not in rpdf, rpdf
        assert "CHANGE FLANGE BOLT TO 3/8-16 SS" in rpdf["content"], rpdf["content"]
        assert rpdf["total_pages"] == 2
        print("[PASS] 4. read_project_file extracts .pdf text directly")

        # Test 5: search_project_file finds needle in both 500KB text and .pdf
        st = tools.search_project_file("test", proj_id, ns, "big_spec.txt", "SPECIAL_NEEDLE_BOLT_SPEC")
        assert len(st["matches"]) == 1 and st["matches"][0]["line"] == 7778, st
        sp = tools.search_project_file("test", proj_id, ns, pdf_name, "FLANGE BOLT")
        assert len(sp["matches"]) >= 1 and sp["matches"][0]["page"] == 1, sp
        print("[PASS] 5. search_project_file works on large text and PDF")

        # Test 6: get_pdf_info reports 2 ANSI D pages + 1 annotation on page 2
        info = tools.get_pdf_info("test", proj_id, ns, pdf_name)
        assert info["pages"] == 2, info
        assert info["page_sizes_in"][0] == [34.0, 22.0], info
        assert info["total_annotations"] == 1 and info["annotations_by_page"].get("2") == 1, info
        # Fake PDF rejected cleanly
        bad_info = tools.get_pdf_info("test", proj_id, ns, "fake.pdf")
        assert "error" in bad_info, bad_info
        print("[PASS] 6. get_pdf_info reports ANSI D dims + annotation counts, rejects fake.pdf")

        # Test 7: find_pdf_markups locates BOTH page-2 native annotation AND page-1 flattened red box
        mk = tools.find_pdf_markups("test", proj_id, ns, pdf_name, color="red", pages="all")
        assert "error" not in mk, mk
        p1_hits = [m for m in mk["markups"] if m["page"] == 1]
        p2_hits = [m for m in mk["markups"] if m["page"] == 2]
        assert len(p1_hits) >= 1, f"Missed flattened red box on page 1: {mk}"
        assert len(p2_hits) >= 1 and "WELD CALLOUT" in p2_hits[0]["text"], f"Missed page 2 annot: {mk}"
        print(f"[PASS] 7. find_pdf_markups found page-1 flattened red box ({p1_hits[0]['bbox']}) + page-2 native annotation")

        # Test 8: view_pdf_page full ANSI D stays <= 3.8MP; zoomed crop on p1 red box renders crisp high-DPI JPEG
        full_v = tools.view_pdf_page("test", proj_id, ns, pdf_name, page=1)
        assert "error" not in full_v, full_v
        assert full_v["width"] * full_v["height"] <= pdf_view_core.MAX_RENDER_PIXELS, full_v
        assert len(full_v["images"]) == 1

        # Pass region as stringified JSON to test weak-model coercion too
        crop_v = tools.view_pdf_page("test", proj_id, ns, pdf_name, page=1, region=json.dumps(p1_hits[0]["bbox"]))
        assert "error" not in crop_v, crop_v
        assert crop_v["dpi"] >= 150, f"Expected high-DPI crop, got {crop_v['dpi']}"
        assert crop_v["width"] * crop_v["height"] <= pdf_view_core.MAX_RENDER_PIXELS, crop_v
        print(f"[PASS] 8. view_pdf_page full={full_v['width']}x{full_v['height']}@{full_v['dpi']}DPI, crop={crop_v['width']}x{crop_v['height']}@{crop_v['dpi']}DPI")

        # Test 9: _strip_tool_output_for_wire strips base64; _tool_result_message enforces MAX_TOOL_IMAGES_PER_TURN=4
        stripped = server._strip_tool_output_for_wire(crop_v, "view_pdf_page")
        assert "data" not in json.dumps(stripped), f"base64 leaked to wire! {stripped}"
        budget = [server.MAX_TOOL_IMAGES_PER_TURN]
        for i in range(4):
            m = server._tool_result_message(crop_v, budget)
            assert "images" in m and len(m["images"]) == 1
        m5 = server._tool_result_message(crop_v, budget)
        assert "images" not in m5 and "image budget" in m5["content"], m5
        print("[PASS] 9. Wire base64 strip + 4-image per-turn cap enforced")

        # Test 10: Namespace isolation + path traversal refused across all new tools
        for fn, kw in [
            (tools.search_project_file, {"path": "../secret", "query": "x"}),
            (tools.get_pdf_info, {"path": "../secret.pdf"}),
            (tools.find_pdf_markups, {"path": "../secret.pdf"}),
            (tools.view_pdf_page, {"path": "../secret.pdf", "page": 1}),
        ]:
            r_trav = fn("test", proj_id, ns, **kw)
            assert "error" in r_trav and "outside" in r_trav["error"].lower(), (fn.__name__, r_trav)
            r_ns = fn("test", proj_id, other_ns, **{**kw, "path": pdf_name})
            assert "error" in r_ns, (fn.__name__, r_ns)
        print("[PASS] 10. Namespace isolation & path traversal blocked on all new tools")

        # Test 11: 4 concurrent render threads succeed cleanly through _PDF_RENDER_SEMAPHORE=2
        errs = []
        def worker():
            res = tools.view_pdf_page("test", proj_id, ns, pdf_name, page=1, region=p1_hits[0]["bbox"])
            if "error" in res:
                errs.append(res["error"])
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errs, errs
        print("[PASS] 11. 4 concurrent render threads passed cleanly via semaphore")

        print("\nALL 11 TESTS PASSED!")
    finally:
        for d in (proj_dir, server.UPLOAD_DIR / ns, other_proj_dir):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        # Remove test rows from sensitivity read ledger if created
        ledger = tools.READ_LEDGER
        if ledger.exists():
            lines = ledger.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            cleaned = [ln for ln in lines if "_test_pdf_overhaul_ns" not in ln and "_test_pdf_other_ns" not in ln]
            if len(cleaned) != len(lines):
                ledger.write_text("".join(cleaned), encoding="utf-8")


if __name__ == "__main__":
    main()
