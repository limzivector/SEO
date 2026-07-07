"""iron_mind_office.py — PDF + Excel editing for both agents ($0, local, no API).

Vision is already native (Opus on Max reads images/PDFs via the brain's Read tool). This adds
the WRITE side for documents: edit PDFs (pypdf) and Excel files (openpyxl), both already
installed. Pure-local, deterministic, no network. Ops uses these for estimates/invoices/forms;
Iron Mind for statements/models. Read-only-by-default where it matters: writes go to an OUTPUT
path (never silently overwrite the source unless out == path is explicit).
"""

from __future__ import annotations
import os


# ── PDF (pypdf) ────────────────────────────────────────────────────────────────
def pdf_extract_text(path: str, pages: str = "") -> dict:
    """Extract text from a PDF. `pages` optional like '1-3,5' (1-based); empty = all."""
    try:
        from pypdf import PdfReader
    except Exception as e:
        return {"ok": False, "error": f"pypdf unavailable: {e}"}
    if not os.path.isfile(path):
        return {"ok": False, "error": f"file not found: {path}"}
    try:
        r = PdfReader(path)
        n = len(r.pages)
        want = _parse_pages(pages, n)
        out = []
        for i in want:
            out.append(r.pages[i].extract_text() or "")
        return {"ok": True, "path": path, "page_count": n,
                "pages_read": [i + 1 for i in want], "text": "\n\n".join(out)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def pdf_form_fields(path: str) -> dict:
    """List a PDF's fillable form fields (so you know what you can set)."""
    try:
        from pypdf import PdfReader
    except Exception as e:
        return {"ok": False, "error": f"pypdf unavailable: {e}"}
    try:
        f = PdfReader(path).get_fields() or {}
        return {"ok": True, "fields": {k: (v.get("/V") if hasattr(v, "get") else None) for k, v in f.items()}}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def pdf_fill_form(path: str, fields: dict, out: str = "") -> dict:
    """Fill a fillable PDF's form fields and write to `out` (defaults to <path>_filled.pdf).
    Never overwrites the source unless out==path is passed explicitly."""
    try:
        from pypdf import PdfReader, PdfWriter
    except Exception as e:
        return {"ok": False, "error": f"pypdf unavailable: {e}"}
    if not os.path.isfile(path):
        return {"ok": False, "error": f"file not found: {path}"}
    out = out or (os.path.splitext(path)[0] + "_filled.pdf")
    try:
        reader = PdfReader(path)
        writer = PdfWriter()
        writer.append(reader)
        for pg in writer.pages:
            writer.update_page_form_field_values(pg, {k: str(v) for k, v in (fields or {}).items()})
        with open(out, "wb") as fh:
            writer.write(fh)
        return {"ok": True, "out": out, "fields_set": list((fields or {}).keys())}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def pdf_merge(paths: list, out: str) -> dict:
    """Merge several PDFs (in order) into one."""
    try:
        from pypdf import PdfWriter
    except Exception as e:
        return {"ok": False, "error": f"pypdf unavailable: {e}"}
    paths = [p for p in (paths or []) if os.path.isfile(p)]
    if not paths:
        return {"ok": False, "error": "no valid input PDFs"}
    try:
        w = PdfWriter()
        for p in paths:
            w.append(p)
        with open(out, "wb") as fh:
            w.write(fh)
        return {"ok": True, "out": out, "merged": len(paths)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _parse_pages(spec: str, n: int) -> list:
    if not spec:
        return list(range(n))
    out = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out += list(range(int(a) - 1, int(b)))
        elif part:
            out.append(int(part) - 1)
    return [i for i in out if 0 <= i < n]


# ── Excel (openpyxl) ─────────────────────────────────────────────────────────
def excel_read(path: str, sheet: str = "", max_rows: int = 200) -> dict:
    """Read an .xlsx into rows (list of lists). `sheet` empty = active sheet."""
    try:
        from openpyxl import load_workbook
    except Exception as e:
        return {"ok": False, "error": f"openpyxl unavailable: {e}"}
    if not os.path.isfile(path):
        return {"ok": False, "error": f"file not found: {path}"}
    try:
        wb = load_workbook(path, data_only=True)
        ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.active
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= max_rows:
                break
            rows.append(list(row))
        return {"ok": True, "path": path, "sheet": ws.title, "sheets": wb.sheetnames,
                "dimensions": ws.dimensions, "rows": rows, "truncated": ws.max_row > max_rows}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def excel_write_cells(path: str, updates: dict, sheet: str = "", out: str = "") -> dict:
    """Set cells in an existing .xlsx. `updates` = {'A1': value, 'B2': '=A1*2', ...}. Writes to
    `out` (defaults to <path>_edited.xlsx); never overwrites the source unless out==path."""
    try:
        from openpyxl import load_workbook
    except Exception as e:
        return {"ok": False, "error": f"openpyxl unavailable: {e}"}
    if not os.path.isfile(path):
        return {"ok": False, "error": f"file not found: {path}"}
    out = out or (os.path.splitext(path)[0] + "_edited.xlsx")
    try:
        wb = load_workbook(path)
        ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.active
        for cell, val in (updates or {}).items():
            ws[cell] = val
        wb.save(out)
        return {"ok": True, "out": out, "sheet": ws.title, "cells_set": list((updates or {}).keys())}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def excel_new(path: str, rows: list, sheet: str = "Sheet1") -> dict:
    """Create a new .xlsx from rows (list of lists)."""
    try:
        from openpyxl import Workbook
    except Exception as e:
        return {"ok": False, "error": f"openpyxl unavailable: {e}"}
    try:
        wb = Workbook()
        ws = wb.active
        ws.title = sheet
        for row in (rows or []):
            ws.append(list(row))
        wb.save(path)
        return {"ok": True, "out": path, "sheet": sheet, "rows_written": len(rows or [])}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


OFFICE_TOOL_IMPLS = {
    "pdf_extract_text": pdf_extract_text, "pdf_form_fields": pdf_form_fields,
    "pdf_fill_form": pdf_fill_form, "pdf_merge": pdf_merge,
    "excel_read": excel_read, "excel_write_cells": excel_write_cells, "excel_new": excel_new,
}
OFFICE_TOOL_SCHEMAS = [
    {"name": "pdf_extract_text", "description": "Extract text from a PDF (optional page range like '1-3,5'). Local, $0.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "pages": {"type": "string"}}, "required": ["path"]}},
    {"name": "pdf_form_fields", "description": "List a fillable PDF's form field names + current values.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "pdf_fill_form", "description": "Fill a fillable PDF's form fields; writes to `out` (default <path>_filled.pdf), never overwrites source unless out==path.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "fields": {"type": "object"}, "out": {"type": "string"}}, "required": ["path", "fields"]}},
    {"name": "pdf_merge", "description": "Merge several PDFs (in order) into one output file.",
     "parameters": {"type": "object", "properties": {"paths": {"type": "array", "items": {"type": "string"}}, "out": {"type": "string"}}, "required": ["paths", "out"]}},
    {"name": "excel_read", "description": "Read an .xlsx into rows (list of lists) + sheet names. Local, $0.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "sheet": {"type": "string"}, "max_rows": {"type": "integer"}}, "required": ["path"]}},
    {"name": "excel_write_cells", "description": "Set cells in an .xlsx ({'A1': value, 'B2': '=A1*2'}); writes to `out` (default <path>_edited.xlsx), never overwrites source unless out==path.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "updates": {"type": "object"}, "sheet": {"type": "string"}, "out": {"type": "string"}}, "required": ["path", "updates"]}},
    {"name": "excel_new", "description": "Create a new .xlsx from rows (list of lists).",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "rows": {"type": "array", "items": {"type": "array"}}, "sheet": {"type": "string"}}, "required": ["path", "rows"]}},
]


if __name__ == "__main__":
    import tempfile, json
    d = tempfile.mkdtemp()
    xlsx = os.path.join(d, "t.xlsx")
    print(excel_new(xlsx, [["name", "qty"], ["chair", 10], ["desk", 4]]))
    print(excel_write_cells(xlsx, {"C1": "total", "C2": "=B2*100"}, out=xlsx))
    print(json.dumps(excel_read(xlsx), default=str))
