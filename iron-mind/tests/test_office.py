"""PDF + Excel editing ($0 local). Locks: excel new/write/read round-trip, pdf merge +
extract, missing-file handling, and that writes go to OUT (never silently clobber source).
"""
from __future__ import annotations
import os
import iron_mind_office as O


def test_excel_roundtrip(tmp_path):
    p = str(tmp_path / "t.xlsx")
    assert O.excel_new(p, [["name", "qty"], ["chair", 10], ["desk", 4]])["ok"]
    r = O.excel_write_cells(p, {"C1": "note", "A4": "lamp"}, out=p)   # explicit overwrite
    assert r["ok"] and set(r["cells_set"]) == {"C1", "A4"}
    back = O.excel_read(p)
    assert back["ok"] and back["rows"][0] == ["name", "qty", "note"]
    assert back["rows"][3][0] == "lamp"


def test_excel_write_defaults_to_separate_out(tmp_path):
    p = str(tmp_path / "src.xlsx")
    O.excel_new(p, [["a", 1]])
    r = O.excel_write_cells(p, {"B1": 2})   # no out -> must NOT clobber source
    assert r["ok"] and r["out"].endswith("_edited.xlsx") and r["out"] != p
    assert os.path.isfile(p) and os.path.isfile(r["out"])


def test_pdf_merge_and_extract(tmp_path):
    from pypdf import PdfWriter
    a, b, out = str(tmp_path / "a.pdf"), str(tmp_path / "b.pdf"), str(tmp_path / "m.pdf")
    for f in (a, b):
        w = PdfWriter(); w.add_blank_page(width=200, height=200)
        with open(f, "wb") as fh: w.write(fh)
    r = O.pdf_merge([a, b], out)
    assert r["ok"] and r["merged"] == 2 and os.path.isfile(out)
    e = O.pdf_extract_text(out)
    assert e["ok"] and e["page_count"] == 2


def test_missing_file_fails_soft(tmp_path):
    assert O.pdf_extract_text(str(tmp_path / "nope.pdf"))["ok"] is False
    assert O.excel_read(str(tmp_path / "nope.xlsx"))["ok"] is False
