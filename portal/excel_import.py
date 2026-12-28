"""Student import from Excel (.xlsx) / CSV — stdlib only.

.xlsx is a zip of XML, so it can be parsed with zipfile + ElementTree.
Header names may be Persian or English; see HEADER_ALIASES.
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
import xml.etree.ElementTree as ET

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _clean(text: str) -> str:
    text = (text or "").strip()
    # Normalise Arabic yeh/keh and Persian digits separators for matching.
    text = text.replace("ي", "ی").replace("ك", "ک").replace("‌", " ")
    return text


def _norm_header(text: str) -> str:
    text = _clean(text).lower().replace("آ", "ا").replace("أ", "ا").replace("ۀ", "ه")
    text = re.sub(r"[\s_\-./()]", "", text)
    return text


HEADER_ALIASES = {
    "username": ["نامکاربری", "username", "user", "userid", "نامکاربر"],
    "full_name": ["نامونامخانوادگی", "ناموخانوادگی", "fullname", "name", "نامدانشآموز",
                  "نامدانشاموز"],
    "first_name": ["نام", "firstname"],
    "last_name": ["نامخانوادگی", "lastname", "surname"],
    "student_code": ["کددانشاموز", "کددانشآموز", "کددانشاموزی", "کددانشآموزی", "کدملی",
                     "شناسه", "شمارهدانشآموزی", "شماره دانش آموزی", "کد",
                     "studentcode", "studentid", "nationalcode", "code"],
    "class_label": ["کلاس", "نامکلاس", "class", "classname", "گروه"],
    "grade": ["پایه", "مقطع", "grade"],
    "phone": ["موبایل", "شمارهموبایل", "تلفن", "phone", "mobile"],
    "password": ["رمزعبور", "رمز", "password"],
    "role": ["نقش", "role"],
}
_ALIAS_TO_FIELD = {}
for _field, _aliases in HEADER_ALIASES.items():
    for _a in _aliases:
        _ALIAS_TO_FIELD[_norm_header(_a)] = _field


def map_headers(headers):
    mapping = {}
    for idx, h in enumerate(headers):
        field = _ALIAS_TO_FIELD.get(_norm_header(str(h or "")))
        if field and field not in mapping:
            mapping[field] = idx
    return mapping


def _decode_csv(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1256", "utf-8", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_csv(data: bytes):
    text = _decode_csv(data)
    sample = text[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=[",", ";", "\t", "|"])
    except Exception:
        dialect = csv.excel
    reader = list(csv.reader(io.StringIO(text), dialect))
    return [row for row in reader if any((c or "").strip() for c in row)]


def _col_index(ref: str) -> int:
    letters = re.match(r"([A-Z]+)", ref or "")
    if not letters:
        return 0
    n = 0
    for ch in letters.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def parse_xlsx(data: bytes):
    """Return rows (list of lists of strings) from the first worksheet."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", NS):
                shared.append("".join(t.text or "" for t in si.iterfind(".//m:t", NS)))
        sheets = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        if not sheets:
            raise ValueError("هیچ برگه‌ای (sheet) در فایل اکسل پیدا نشد")
        root = ET.fromstring(zf.read(sheets[0]))
    rows = []
    for row_el in root.iterfind(".//m:sheetData/m:row", NS):
        cells = {}
        max_idx = -1
        for c in row_el.findall("m:c", NS):
            idx = _col_index(c.get("r", ""))
            max_idx = max(max_idx, idx)
            ctype = c.get("t", "")
            if ctype == "s":
                v_el = c.find("m:v", NS)
                val = shared[int(v_el.text)] if v_el is not None and v_el.text is not None else ""
            elif ctype == "inlineStr":
                val = "".join(t.text or "" for t in c.iterfind(".//m:t", NS))
            else:
                v_el = c.find("m:v", NS)
                val = v_el.text if v_el is not None and v_el.text else ""
                if val.endswith(".0") and re.fullmatch(r"\d+\.0", val):
                    val = val[:-2]
            cells[idx] = _clean(str(val))
        if max_idx >= 0:
            rows.append([cells.get(i, "") for i in range(max_idx + 1)])
    return [r for r in rows if any(r)]


def parse_spreadsheet(data: bytes, filename: str = ""):
    if filename.lower().endswith(".xlsx") or data[:2] == b"PK":
        return parse_xlsx(data)
    return parse_csv(data)


def rows_to_dicts(rows):
    """First row = headers. Returns (records, mapping)."""
    if not rows:
        return [], {}
    mapping = map_headers(rows[0])
    records = []
    for row in rows[1:]:
        rec = {}
        for field, idx in mapping.items():
            rec[field] = _clean(row[idx]) if idx < len(row) else ""
        if rec.get("first_name") or rec.get("last_name"):
            rec["full_name"] = _clean(f"{rec.get('first_name','')} {rec.get('last_name','')}")
        if not rec.get("full_name"):
            rec["full_name"] = rec.get("username", "")
        records.append(rec)
    return records, mapping
