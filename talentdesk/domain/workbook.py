from __future__ import annotations

import io
import logging
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

logger = logging.getLogger("talentdesk.domain.workbook")

NOT_STATED = "Not Stated"

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

_CANDIDATE_ROLES: List[Tuple[str, Tuple[str, ...]]] = [
    ("number", ("#", "no", "s/n", "sn", "sr", "sr no", "serial", "serial no", "ser")),
    (
        "name",
        (
            "name",
            "candidate",
            "candidate name",
            "full name",
            "applicant",
            "applicant name",
            "name of candidate",
            "candidate's name",
            "employee name",
        ),
    ),
    ("section", ("section", "sections", "department", "dept", "division", "category", "sector")),
    (
        "designation",
        (
            "designation",
            "position",
            "job title",
            "post",
            "role",
            "vacancy",
            "job",
            "position applied",
            "position applied for",
            "applied position",
        ),
    ),
    ("code", ("code", "position code", "job code", "designation code", "post code", "vacancy code")),
    ("gender", ("gender", "sex")),
    ("nationality", ("nationality", "citizenship")),
    ("age", ("age",)),
    ("dateOfBirth", ("date of birth", "dob", "birth date", "birthdate")),
    (
        "degree",
        (
            "bachelor degree",
            "bachelor",
            "bachelors degree",
            "bachelor's degree",
            "degree",
            "qualification",
            "highest degree",
            "education",
            "academic qualification",
        ),
    ),
    (
        "awardedYear",
        (
            "awarded year",
            "year awarded",
            "graduation year",
            "year of graduation",
            "degree year",
            "awarded",
            "year of award",
            "graduated",
        ),
    ),
    (
        "totalExperience",
        (
            "total experience",
            "experience",
            "years of experience",
            "total years of experience",
            "total exp",
            "exp",
            "total years",
        ),
    ),
    ("currentEmployer", ("current employer", "employer", "current company", "company", "present employer")),
    ("currentCountry", ("current country", "country", "country of residence", "current location country")),
    ("currentCity", ("current city", "city", "city of residence")),
    ("agent", ("agent", "agency", "recruitment agent", "recruitment agency", "recruiting agency", "agent name")),
    (
        "cv",
        ("cv", "resume", "résumé", "cv file", "cv attachment", "attachment", "c v", "cv / resume", "curriculum vitae"),
    ),
    ("remarks", ("remarks", "remark", "comments", "comment", "notes", "note", "ai remarks", "observations")),
    ("email", ("email", "e mail", "email address")),
    ("phone", ("phone", "mobile", "contact", "contact number", "phone number", "mobile number")),
]
_ROLE_BY_HEADER = {alias: role for role, aliases in _CANDIDATE_ROLES for alias in aliases}
FILLABLE_ROLES = (
    "gender",
    "nationality",
    "age",
    "dateOfBirth",
    "degree",
    "awardedYear",
    "totalExperience",
    "currentEmployer",
    "currentCountry",
    "currentCity",
    "agent",
    "email",
    "phone",
    "remarks",
)
_GIVEN_ROLES = ("number", "name", "section", "designation", "code", "cv")
_TABLE_ROLES = ("designation", "code", "cv", "gender", "nationality", "degree", "totalExperience", "section")

DEFAULT_COLUMNS: List[Tuple[str, str]] = [
    ("number", "#"),
    ("name", "Name"),
    ("designation", "Position"),
    ("code", "Code"),
    ("gender", "Gender"),
    ("nationality", "Nationality"),
    ("age", "Age"),
    ("degree", "Bachelor Degree"),
    ("awardedYear", "Awarded Year"),
    ("totalExperience", "Total Experience"),
    ("currentEmployer", "Current Employer"),
    ("currentCountry", "Current Country"),
    ("currentCity", "Current City"),
    ("agent", "Agent"),
    ("cv", "CV"),
    ("remarks", "Remarks"),
]


class WorkbookError(ValueError):
    pass


@dataclass
class Column:
    index: int
    letter: str
    header: str
    role: str
    key: str

    def to_json(self) -> Dict[str, Any]:
        return {"index": self.index, "letter": self.letter, "header": self.header, "role": self.role, "key": self.key}


@dataclass
class Embedded:
    name: str
    data: bytes
    kind: str
    row: Optional[int]
    col: Optional[int]
    prog_id: str = ""
    part: str = ""
    row_to: Optional[int] = None


@dataclass
class Row:
    number: int
    values: Dict[str, str]
    files: List[Embedded] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.values.get("name", "")


@dataclass
class Position:
    designation: str
    code: str = ""
    section: str = ""
    min_degree: str = ""
    min_experience: str = ""
    source: str = "key"

    def to_json(self) -> Dict[str, Any]:
        return {
            "designation": self.designation,
            "code": self.code,
            "section": self.section,
            "minDegree": self.min_degree,
            "minExperience": self.min_experience,
            "source": self.source,
        }


SHEET_ROW_STRIDE = 100_000


def split_row_number(number: Any) -> Tuple[int, int]:
    n = int(number or 0)
    return n // SHEET_ROW_STRIDE, n % SHEET_ROW_STRIDE


def row_label(number: Any, sheet_name: str = "") -> str:
    sheet, row = split_row_number(number)
    if sheet and sheet_name:
        return f"row {row} of {sheet_name}"
    return f"row {row}" if not sheet else f"row {row} of sheet {sheet + 1}"


@dataclass
class SheetRead:
    index: int
    name: str
    part: str
    header_row: int
    columns: List[Column]
    remarks_column: Optional[Column]
    last_column: int
    last_row: int

    def to_json(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "sheetName": self.name,
            "sheetPart": self.part,
            "headerRow": self.header_row,
            "columns": [c.to_json() for c in self.columns],
            "remarksColumn": self.remarks_column.to_json() if self.remarks_column else None,
            "lastColumn": self.last_column,
            "lastRow": self.last_row,
        }


def sheet_layout(layout: Dict[str, Any], row_number: Any = None) -> Dict[str, Any]:
    sheet, _row = split_row_number(row_number) if row_number else (0, 0)
    if not sheet:
        return layout
    for extra in layout.get("extraSheets") or []:
        if int(extra.get("index") or 0) == sheet:
            return dict(
                layout,
                **{
                    k: extra.get(k)
                    for k in (
                        "sheetName",
                        "sheetPart",
                        "headerRow",
                        "columns",
                        "remarksColumn",
                        "lastColumn",
                        "lastRow",
                    )
                },
            )
    return layout


@dataclass
class WorkbookRead:
    format: str
    sheet_name: str
    sheet_part: str
    header_row: int
    columns: List[Column]
    rows: List[Row]
    positions: List[Position]
    key_sheet: str = ""
    unplaced: List[Embedded] = field(default_factory=list)
    remarks_column: Optional[Column] = None
    last_column: int = 0
    warnings: List[str] = field(default_factory=list)
    extra_sheets: List[SheetRead] = field(default_factory=list)

    def layout_json(self) -> Dict[str, Any]:
        first_rows = [r.number for r in self.rows if r.number < SHEET_ROW_STRIDE]
        return {
            "format": self.format,
            "sheetName": self.sheet_name,
            "sheetPart": self.sheet_part,
            "headerRow": self.header_row,
            "columns": [c.to_json() for c in self.columns],
            "remarksColumn": self.remarks_column.to_json() if self.remarks_column else None,
            "keySheet": self.key_sheet,
            "lastColumn": self.last_column,
            "lastRow": max(first_rows, default=self.header_row),
            "warnings": self.warnings,
            "extraSheets": [x.to_json() for x in self.extra_sheets],
        }


def column_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def column_index(letters: str) -> int:
    number = 0
    for ch in letters.upper():
        number = number * 26 + (ord(ch) - 64)
    return number


def _norm_header(text: Any) -> str:
    words = re.sub(r"[^\w#/'’]+", " ", str(text or "").lower().replace("_", " ")).strip()
    return re.sub(r"\s+", " ", words.replace("’", "'"))


def header_role(text: Any) -> Optional[str]:
    header = _norm_header(text)
    if not header:
        return None
    if header in _ROLE_BY_HEADER:
        return _ROLE_BY_HEADER[header]
    plain = header.replace("'", "").replace(".", "")
    if plain in _ROLE_BY_HEADER:
        return _ROLE_BY_HEADER[plain]
    for alias, role in sorted(_ROLE_BY_HEADER.items(), key=lambda item: -len(item[0])):
        if len(alias) >= 4 and re.search(rf"(^|\s){re.escape(alias)}(\s|$)", header):
            return role
    return None


def key_role(text: Any) -> Optional[str]:
    header = _norm_header(text).replace(".", " ")
    words = set(header.split())
    if not header:
        return None
    if "degree" in words or "qualification" in words or "education" in words:
        return "minDegree"
    if words & {"exp", "experience", "experiences"} or (words & {"years", "yrs"} and words & {"min", "minimum", "req"}):
        return "minExperience"
    role = header_role(text)
    if role in ("section", "designation", "code"):
        return role
    return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else f"{value:g}"
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y-%m-%d")
        except ValueError:
            return str(value)
    return re.sub(r"\s+", " ", str(value)).strip()


def _code_key(code: Any) -> str:
    return re.sub(r"[^0-9a-z]+", "", str(code or "").lower())


def designation_key(text: Any) -> str:
    words = re.sub(r"[‐-―−\-–—/]+", " ", str(text or "").lower())
    return " ".join(re.findall(r"[0-9a-z؀-ۿ]+", words))


def same_designation(a: Any, b: Any) -> bool:
    ka, kb = designation_key(a), designation_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    wa, wb = ka.split(), kb.split()
    short, long_ = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    return len(short) >= 2 and all(w in long_ for w in short)


def match_position(positions: Sequence[Position], code: Any, designation: Any) -> Optional[int]:
    ck = _code_key(code)
    if ck:
        for i, p in enumerate(positions):
            if _code_key(p.code) == ck:
                return i
    for i, p in enumerate(positions):
        if designation and same_designation(p.designation, designation) and (not ck or not _code_key(p.code)):
            return i
    return None


def is_workbook(raw: bytes, filename: str = "") -> bool:
    if raw.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                return "xl/workbook.xml" in archive.namelist()
        except zipfile.BadZipFile:
            return False
    if raw.startswith(_CFB_MAGIC):
        return filename.lower().endswith(".xls") or _cfb_has(raw, ("Workbook", "Book"))
    return False


def read_workbook(raw: bytes, filename: str = "") -> WorkbookRead:
    if raw.startswith(b"PK\x03\x04"):
        return _read_xlsx(raw, filename)
    if raw.startswith(_CFB_MAGIC):
        return _read_xls(raw)
    raise WorkbookError("This file is not an Excel workbook.")


def _grid_rows(sheet_rows: Iterable[Sequence[Any]], limit: int = 5000) -> List[List[str]]:
    grid: List[List[str]] = []
    for i, values in enumerate(sheet_rows):
        if i >= limit:
            break
        grid.append([_text(v) for v in values])
    return grid


def _find_header(
    grid: List[List[str]],
    roles=header_role,
    needed: Tuple[str, ...] = ("name",),
    any_of: Tuple[str, ...] = _TABLE_ROLES,
) -> Tuple[int, Dict[int, str], int]:
    best = (-1, {}, 0)
    for r, values in enumerate(grid[:20]):
        found: Dict[int, str] = {}
        for c, value in enumerate(values):
            role = roles(value)
            if role and role not in found.values():
                found[c] = role
        have = set(found.values())
        if not all(n in have for n in needed) or not have & set(any_of):
            continue
        score = len(found)
        if score > best[2]:
            best = (r, found, score)
    return best


def _columns(header: List[str], roles: Dict[int, str]) -> List[Column]:
    cols: List[Column] = []
    for c, text in enumerate(header):
        if not text:
            continue
        role = roles.get(c) or "custom"
        letter = column_letter(c + 1)
        cols.append(Column(c + 1, letter, text, role, role if role != "custom" else f"col_{letter}"))
    return cols


def _table_rows(grid: List[List[str]], header_index: int, columns: List[Column]) -> List[Row]:
    rows: List[Row] = []
    empty_run = 0
    for r in range(header_index + 1, len(grid)):
        values = grid[r]
        row_values = {c.key: (values[c.index - 1] if c.index - 1 < len(values) else "") for c in columns}
        if not any(v for k, v in row_values.items() if k not in ("number", "cv")):
            empty_run += 1
            if empty_run >= 5:
                break
            continue
        empty_run = 0
        rows.append(Row(number=r + 1, values={k: v for k, v in row_values.items() if v}))
    return rows


def _positions_from_key(grid: List[List[str]]) -> Tuple[List[Position], bool]:
    r, roles, _ = _find_header(grid, roles=key_role, needed=("designation",), any_of=("minDegree", "minExperience"))
    if r < 0:
        return [], False
    by_role = {role: c for c, role in roles.items()}
    positions: List[Position] = []
    last_section = ""
    for values in grid[r + 1 :]:

        def cell(role: str) -> str:
            c = by_role.get(role)
            return values[c] if c is not None and c < len(values) else ""

        designation = cell("designation")
        if not designation:
            continue
        last_section = cell("section") or last_section
        positions.append(
            Position(
                designation=designation,
                code=cell("code"),
                section=last_section,
                min_degree=cell("minDegree"),
                min_experience=cell("minExperience"),
            )
        )
    return positions, True


def _add_row_positions(positions: List[Position], rows: List[Row]) -> None:
    for row in rows:
        designation, code = row.values.get("designation", ""), row.values.get("code", "")
        if not designation and not code:
            continue
        if match_position(positions, code, designation) is None:
            positions.append(
                Position(
                    designation=designation or code, code=code, section=row.values.get("section", ""), source="rows"
                )
            )


def _read_xls(raw: bytes) -> WorkbookRead:
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=raw, logfile=io.StringIO())
    except Exception as exc:  # noqa: BLE001 - any reader error means the file cannot be read
        raise WorkbookError("This Excel 97-2003 workbook could not be read.") from exc
    grids = []
    for sheet in book.sheets():
        rows = []
        for r in range(min(sheet.nrows, 5000)):
            values = []
            for c, cell in enumerate(sheet.row(r)):
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        values.append(xlrd.xldate.xldate_as_datetime(cell.value, book.datemode))
                        continue
                    except Exception:  # noqa: BLE001
                        pass
                values.append(cell.value)
            rows.append(values)
        grids.append((sheet.name, "", _grid_rows(rows)))
    return _assemble("xls", grids, {}, {})


def _read_xlsx(raw: bytes, filename: str) -> WorkbookRead:
    from openpyxl import load_workbook

    fmt = "xlsm" if filename.lower().endswith(".xlsm") else "xlsx"
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise WorkbookError("This workbook is damaged and could not be opened.") from exc
    with archive:
        parts = _sheet_parts(archive)
        if "xl/vbaProject.bin" in archive.namelist():
            fmt = "xlsm"
        try:
            book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        except Exception as exc:  # noqa: BLE001
            raise WorkbookError("This workbook could not be read.") from exc
        try:
            grids = []
            for ws in book.worksheets:
                ws.reset_dimensions()
                grids.append((ws.title, parts.get(ws.title, ""), _grid_rows(ws.iter_rows(values_only=True))))
        finally:
            book.close()
        embedded: Dict[str, List[Embedded]] = {}
        marks: Dict[str, Dict[str, List[int]]] = {}
        for name, _header_index, _score in _candidate_sheets(grids):
            part = parts.get(name, "")
            if part:
                embedded[name] = _embedded_files(archive, part)[0]
                marks[name] = _unread_marks(archive, part)
    return _assemble(fmt, grids, embedded, marks)


def _candidate_sheets(grids) -> List[Tuple[str, int, int]]:
    found = []
    for order, (name, _part, grid) in enumerate(grids):
        r, roles, score = _find_header(grid)
        if r >= 0:
            found.append((name, r, score, order, set(roles.values())))
    if not found:
        raise WorkbookError(
            "No table of candidates was found: the workbook needs a header row with a Name column and a "
            "Designation, Position, Code or CV column."
        )
    best = max(found, key=lambda f: (f[2], -f[3]))
    others = [f for f in found if f is not best and f[4] & {"designation", "code", "cv"}]
    return [(f[0], f[1], f[2]) for f in [best] + sorted(others, key=lambda f: f[3])]


_LINK_TEXT = re.compile(r"(?i)^\s*(https?://|www\.|file:|\\\\|[a-z]:\\)|sharepoint\.com|onedrive\.|drive\.google\.")


def _rows_text(labels: List[str]) -> str:
    shown = labels[:8]
    more = f" and {len(labels) - len(shown)} more" if len(labels) > len(shown) else ""
    return ", ".join(shown) + more


def _assemble(
    fmt: str, grids, embedded: Dict[str, List[Embedded]], marks: Dict[str, Dict[str, List[int]]]
) -> WorkbookRead:
    sheets = _candidate_sheets(grids)
    by_name = {name: (p, g) for name, p, g in grids}
    names = [name for name, _r, _s in sheets]
    warnings: List[str] = []

    positions: List[Position] = []
    key_sheet = ""
    for name, _p, other in grids:
        if name in names:
            continue
        found, ok = _positions_from_key(other)
        if ok:
            positions, key_sheet = found, name
            break

    read_sheets = []
    all_rows: List[Row] = []
    unplaced: List[Embedded] = []
    links: List[str] = []
    pictures: List[str] = []
    for index, (name, header_index, _score) in enumerate(sheets):
        part, grid = by_name[name]
        _r, roles, _ = _find_header(grid)
        columns = _columns(grid[header_index], roles)
        rows = _table_rows(grid, header_index, columns)
        offset = index * SHEET_ROW_STRIDE
        for row in rows:
            row.number += offset
        by_row = {r.number: r for r in rows}
        for item in embedded.get(name, []):
            if item.row is not None:
                item.row += offset
            if item.row_to is not None:
                item.row_to += offset
            if item.row not in by_row and item.row_to in by_row:
                item.row = item.row_to
            if item.row in by_row:
                by_row[item.row].files.append(item)
            else:
                unplaced.append(item)
        cv_col = next((c for c in columns if c.role == "cv"), None)
        for row in rows:
            row.files.sort(key=lambda f: (0 if cv_col and f.col == cv_col.index else 1, f.col or 0))
        label = name if index else ""
        linked = {offset + n for n in (marks.get(name) or {}).get("links", [])}
        for row in rows:
            if row.files:
                continue
            if row.number in linked or any(_LINK_TEXT.search(v or "") for v in row.values.values()):
                links.append(row_label(row.number, label))
        for n in (marks.get(name) or {}).get("pictures", []):
            if offset + n in by_row:
                pictures.append(row_label(offset + n, label))
        last = max((c.index for c in columns), default=0)
        remarks = next((c for c in columns if c.role == "remarks"), None)
        added = None if remarks else Column(last + 1, column_letter(last + 1), "Remarks", "remarks", "remarks")
        read_sheets.append((index, name, part, header_index, columns, rows, added, last))
        all_rows.extend(rows)
    _add_row_positions(positions, all_rows)

    if len(read_sheets) > 1:
        warnings.append(f"Candidates were read from {len(read_sheets)} sheets: {', '.join(names)}.")
    if links:
        warnings.append(
            f"Links are not opened: {_rows_text(links)} give the CV as a link. Add those CV files to the batch."
        )
    if pictures:
        warnings.append(
            f"Pictures pasted into the sheet are not read ({_rows_text(pictures)}). If they are CVs or "
            "passports, add them as files."
        )
    if fmt == "xls":
        warnings.append(
            "An Excel 97-2003 workbook: its tables are read, but files embedded in it are not (add the "
            "CVs as files), and the download is a new .xlsx file."
        )
    _i, first_name, first_part, first_header, first_columns, _rows, first_added, first_last = read_sheets[0]
    extra = [
        SheetRead(
            index=i,
            name=n,
            part=p,
            header_row=h + 1,
            columns=cols,
            remarks_column=add,
            last_column=lc,
            last_row=max((r.number % SHEET_ROW_STRIDE for r in rs), default=h + 1),
        )
        for i, n, p, h, cols, rs, add, lc in read_sheets[1:]
    ]
    return WorkbookRead(
        format=fmt,
        sheet_name=first_name,
        sheet_part=first_part,
        header_row=first_header + 1,
        columns=first_columns,
        rows=all_rows,
        positions=positions,
        key_sheet=key_sheet,
        unplaced=unplaced,
        remarks_column=first_added,
        last_column=first_last,
        warnings=warnings,
        extra_sheets=extra,
    )


def _unread_marks(archive: zipfile.ZipFile, sheet_part: str) -> Dict[str, List[int]]:
    try:
        sheet = archive.read(sheet_part).decode("utf-8", "replace")
    except KeyError:
        return {}
    rels = _rels(archive, sheet_part)
    external: Dict[str, str] = {}
    folder, name = posixpath.split(sheet_part)
    try:
        root = ET.fromstring(archive.read(posixpath.join(folder, "_rels", name + ".rels")))
        for rel in root.findall(f"{{{_PKG_REL}}}Relationship"):
            if rel.get("TargetMode") == "External":
                external[rel.get("Id") or ""] = rel.get("Target") or ""
    except (KeyError, ET.ParseError):
        pass
    links = set()
    for tag in re.findall(r"<(?:\w+:)?hyperlink\b[^>]*>", sheet):
        ref = _attr(tag, "ref") or ""
        rid = _attr(tag, "r:id") or ""
        target = external.get(rid, "")
        if not target or target.lower().startswith("mailto:"):
            continue
        m = re.match(r"[A-Z]+(\d+)", ref)
        if m:
            links.add(int(m.group(1)))
    pictures: List[int] = []
    for cell in re.findall(r"<c\b[^>]*\bvm=\"[^\"]+\"[^>]*>", sheet):
        m = re.match(r"[A-Z]+(\d+)", _attr(cell, "r") or "")
        if m:
            pictures.append(int(m.group(1)))
    drawing = re.search(r"<(?:\w+:)?drawing\b[^>]*?\b\w+:id=\"([^\"]+)\"", sheet)
    if drawing and rels.get(drawing.group(1)):
        try:
            text = archive.read(rels[drawing.group(1)]).decode("utf-8", "replace")
        except KeyError:
            text = ""
        anchor_re = r"<(?:\w+:)?(?:twoCellAnchor|oneCellAnchor)\b(.*?)</(?:\w+:)?(?:twoCellAnchor|oneCellAnchor)>"
        for anchor in re.findall(anchor_re, text, re.S):
            if not re.search(r"<(?:\w+:)?pic[\s>]", anchor):
                continue
            m = re.search(r"<(?:\w+:)?from>.*?<(?:\w+:)?row>(\d+)</(?:\w+:)?row>", anchor, re.S)
            if m:
                pictures.append(int(m.group(1)) + 1)
    return {"links": sorted(links), "pictures": sorted(set(pictures))}


def _rels(archive: zipfile.ZipFile, part: str) -> Dict[str, str]:
    folder, name = posixpath.split(part)
    rels_path = posixpath.join(folder, "_rels", name + ".rels")
    try:
        root = ET.fromstring(archive.read(rels_path))
    except (KeyError, ET.ParseError):
        return {}
    out = {}
    for rel in root.findall(f"{{{_PKG_REL}}}Relationship"):
        target = rel.get("Target") or ""
        if rel.get("TargetMode") == "External":
            continue
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
        out[rel.get("Id") or ""] = path
    return out


def _sheet_parts(archive: zipfile.ZipFile) -> Dict[str, str]:
    try:
        root = ET.fromstring(archive.read("xl/workbook.xml"))
    except (KeyError, ET.ParseError):
        return {}
    rels = _rels(archive, "xl/workbook.xml")
    out = {}
    sheets = root.find(f"{{{_MAIN}}}sheets")
    for sheet in sheets if sheets is not None else []:
        rid = sheet.get(f"{{{_REL}}}id") or ""
        if rid in rels:
            out[sheet.get("name") or ""] = rels[rid]
    return out


def _embedded_files(archive: zipfile.ZipFile, sheet_part: str) -> Tuple[List[Embedded], Dict[str, Tuple[int, int]]]:
    try:
        root = ET.fromstring(archive.read(sheet_part))
    except (KeyError, ET.ParseError):
        return [], {}
    rels = _rels(archive, sheet_part)
    objects = []
    container = root.find(f"{{{_MAIN}}}oleObjects")
    if container is not None:
        for child in container:
            if child.tag == f"{{{_MC}}}AlternateContent":
                choice = child.find(f"{{{_MC}}}Choice")
                found = choice.findall(f"{{{_MAIN}}}oleObject") if choice is not None else []
                if not found:
                    fallback = child.find(f"{{{_MC}}}Fallback")
                    found = fallback.findall(f"{{{_MAIN}}}oleObject") if fallback is not None else []
                objects.extend(found)
            elif child.tag == f"{{{_MAIN}}}oleObject":
                objects.append(child)
    vml = _vml_anchors(archive, root, rels)
    out: List[Embedded] = []
    seen = set()
    for n, obj in enumerate(objects, start=1):
        rid = obj.get(f"{{{_REL}}}id") or ""
        target = rels.get(rid)
        if not target or target in seen:
            continue
        seen.add(target)
        row, col = _anchor(obj, "from")
        row_to, _col_to = _anchor(obj, "to")
        if row is None and obj.get("shapeId") in vml:
            row, col = vml[obj.get("shapeId")]
        try:
            data = archive.read(target)
        except KeyError:
            continue
        prog_id = obj.get("progId") or ""
        name, payload, kind = unwrap_object(data, prog_id, f"object{n}")
        if payload:
            out.append(
                Embedded(
                    name=name, data=payload, kind=kind, row=row, col=col, prog_id=prog_id, part=target, row_to=row_to
                )
            )
    return out, vml


def _anchor(obj: ET.Element, end: str) -> Tuple[Optional[int], Optional[int]]:
    corner = obj.find(f"{{{_MAIN}}}objectPr/{{{_MAIN}}}anchor/{{{_MAIN}}}{end}")
    if corner is None:
        return None, None
    row_el, col_el = corner.find(f"{{{_XDR}}}row"), corner.find(f"{{{_XDR}}}col")
    row = int(row_el.text) + 1 if row_el is not None and (row_el.text or "").strip().isdigit() else None
    col = int(col_el.text) + 1 if col_el is not None and (col_el.text or "").strip().isdigit() else None
    return row, col


def _vml_anchors(archive: zipfile.ZipFile, root: ET.Element, rels: Dict[str, str]) -> Dict[str, Tuple[int, int]]:
    legacy = root.find(f"{{{_MAIN}}}legacyDrawing")
    if legacy is None:
        return {}
    target = rels.get(legacy.get(f"{{{_REL}}}id") or "")
    if not target:
        return {}
    try:
        text = archive.read(target).decode("utf-8", "replace")
    except KeyError:
        return {}
    out = {}
    for shape in re.findall(r"<v:shape\b.*?</v:shape>", text, re.S):
        sid = re.search(r'\bid="_x0000_s(\d+)"', shape)
        anchor = re.search(r"<x:Anchor>\s*([^<]+)</x:Anchor>", shape)
        if sid and anchor:
            numbers = [int(x) for x in re.findall(r"\d+", anchor.group(1))]
            if len(numbers) >= 4:
                out[sid.group(1)] = (numbers[2] + 1, numbers[0] + 1)
    return out


def _cfb_names(raw: bytes) -> List[str]:
    from xlrd.compdoc import CompDoc

    try:
        doc = CompDoc(raw, logfile=io.StringIO())
    except Exception:  # noqa: BLE001
        return []
    return [d.name for d in doc.dirlist if getattr(d, "etype", 0) == 2]


def _cfb_has(raw: bytes, names: Tuple[str, ...]) -> bool:
    have = {n.lower() for n in _cfb_names(raw)}
    return any(n.lower() in have for n in names)


def cfb_stream(raw: bytes, name: str) -> Optional[bytes]:
    from xlrd.compdoc import CompDoc

    try:
        doc = CompDoc(raw, logfile=io.StringIO())
        return doc.get_named_stream(name)
    except Exception:  # noqa: BLE001 - a damaged container reads as nothing
        return None


def _ole10_native(stream: bytes) -> Tuple[str, bytes]:
    try:
        pos = 4 + 2
        end = stream.index(b"\x00", pos)
        label = stream[pos:end].decode("latin-1")
        pos = stream.index(b"\x00", end + 1) + 1
        pos += 4
        temp_len = int.from_bytes(stream[pos : pos + 4], "little")
        pos += 4 + temp_len
        size = int.from_bytes(stream[pos : pos + 4], "little")
        pos += 4
        data = stream[pos : pos + size]
        return label or "attachment", data
    except (ValueError, IndexError):
        return "attachment", b""


def unwrap_object(data: bytes, prog_id: str = "", fallback: str = "object") -> Tuple[str, bytes, str]:
    from talentdesk.domain import file_types

    if data.startswith(b"PK\x03\x04"):
        kind = file_types.sniff(data, "")
        ext = kind.ext or ".zip"
        return f"{fallback}{ext}", data, ext.lstrip(".")
    if not data.startswith(_CFB_MAGIC):
        kind = file_types.sniff(data, "")
        return f"{fallback}{kind.ext}", data, (kind.ext or ".bin").lstrip(".")
    names = {n.lower(): n for n in _cfb_names(data)}
    if "contents" in names:
        stream = cfb_stream(data, names["contents"]) or b""
        if b"%PDF-" in stream[:1024]:
            return f"{fallback}.pdf", stream, "pdf"
        kind = file_types.sniff(stream, "")
        if kind.family != "unknown":
            return f"{fallback}{kind.ext}", stream, kind.ext.lstrip(".")
    if "\x01ole10native" in names:
        label, payload = _ole10_native(cfb_stream(data, names["\x01ole10native"]) or b"")
        if payload:
            ext = posixpath.splitext(label)[1].lower() or file_types.sniff(payload, label).ext
            return label if posixpath.splitext(label)[1] else f"{label}{ext}", payload, ext.lstrip(".")
    if "package" in names:
        payload = cfb_stream(data, names["package"]) or b""
        if payload.startswith(b"PK\x03\x04"):
            ext = file_types.sniff(payload, "").ext or ".docx"
            return f"{fallback}{ext}", payload, ext.lstrip(".")
    if "worddocument" in names:
        return f"{fallback}.doc", data, "doc"
    if "workbook" in names or "book" in names:
        return f"{fallback}.xls", data, "xls"
    logger.info("embedded object %s (%s) has no file the agent can read", fallback, prog_id)
    return f"{fallback}.bin", b"", "unknown"


_ROW_RE = re.compile(r"<row\b[^>]*?(?:/>|>.*?</row>)", re.S)
_CELL_RE = re.compile(r"<c\b[^>]*?(?:/>|>.*?</c>)", re.S)
_ATTR_RE = r'\b{}="([^"]*)"'


def _attr(tag: str, name: str) -> Optional[str]:
    m = re.search(_ATTR_RE.format(name), tag.split(">", 1)[0])
    return m.group(1) if m else None


def _cell_xml(ref: str, value: str, style: Optional[str]) -> str:
    s = f' s="{style}"' if style not in (None, "") else ""
    if re.fullmatch(r"-?\d{1,9}", value or ""):
        return f'<c r="{ref}"{s}><v>{int(value)}</v></c>'
    return f'<c r="{ref}"{s} t="inlineStr"><is><t xml:space="preserve">{escape(value)}</t></is></c>'


def _cell_empty(cell: str) -> bool:
    return not re.search(r"<(v|f|is)\b", cell)


def _col_styles(sheet: str) -> List[Tuple[int, int, str]]:
    return [
        (int(m.group(1)), int(m.group(2)), m.group(3))
        for m in re.finditer(r'<col\b[^>]*?min="(\d+)"[^>]*?max="(\d+)"[^>]*?style="(\d+)"', sheet)
    ]


def _table_ranges(archive: zipfile.ZipFile, sheet_part: str, sheet: str) -> List[Tuple[int, int, int, int]]:
    rels = _rels(archive, sheet_part)
    out = []
    for rid in re.findall(r'<tablePart\b[^>]*r:id="([^"]+)"', sheet):
        try:
            ref = re.search(r'\bref="([A-Z]+)(\d+):([A-Z]+)(\d+)"', archive.read(rels.get(rid, "")).decode("utf8"))
        except KeyError:
            continue
        if ref:
            out.append((column_index(ref.group(1)), int(ref.group(2)), column_index(ref.group(3)), int(ref.group(4))))
    return out


def fill_sheet_xml(
    sheet: str,
    values: Dict[int, Dict[int, str]],
    header: Optional[Tuple[int, int, str]] = None,
    style_from_row: Optional[int] = None,
    tables: Sequence[Tuple[int, int, int, int]] = (),
) -> str:
    start = sheet.find("<sheetData")
    if start < 0:
        raise WorkbookError("The worksheet has no cell data.")
    if re.match(r"<sheetData\s*/>", sheet[start:]):
        sheet = (
            sheet[:start]
            + "<sheetData></sheetData>"
            + sheet[start + len(re.match(r"<sheetData\s*/>", sheet[start:]).group(0)) :]
        )
    open_end = sheet.index(">", start) + 1
    close = sheet.index("</sheetData>", open_end)
    body = sheet[open_end:close]
    col_styles = _col_styles(sheet)

    rows: List[Tuple[int, str]] = []
    next_number = 1
    for m in _ROW_RE.finditer(body):
        tag = m.group(0)
        number = int(_attr(tag, "r") or next_number)
        rows.append((number, tag))
        next_number = number + 1
    by_number = {n: t for n, t in rows}

    def cells_of(row_tag: str, row_number: int) -> List[Tuple[int, str]]:
        cells, nxt = [], 1
        inner = (
            ""
            if row_tag.rstrip().endswith("/>") and "</row>" not in row_tag
            else row_tag[row_tag.index(">") + 1 : row_tag.rindex("</row>")]
        )
        for cm in _CELL_RE.finditer(inner):
            ref = _attr(cm.group(0), "r")
            col = column_index(re.match(r"[A-Z]+", ref).group(0)) if ref else nxt
            cell = cm.group(0) if ref else cm.group(0).replace("<c", f'<c r="{column_letter(col)}{row_number}"', 1)
            cells.append((col, cell))
            nxt = col + 1
        return cells

    def column_style(col: int) -> Optional[str]:
        for lo, hi, style in col_styles:
            if lo <= col <= hi:
                return style
        return None

    template = (
        {c: _attr(cell, "s") for c, cell in cells_of(by_number.get(style_from_row, ""), style_from_row or 0)}
        if style_from_row in by_number
        else {}
    )

    writes: Dict[int, Dict[int, str]] = {r: dict(cols) for r, cols in values.items()}
    if header:
        hr, hc, text = header
        inside_table = any(c1 <= hc <= c2 and r1 <= hr <= r2 for c1, r1, c2, r2 in tables)
        if not inside_table:
            writes.setdefault(hr, {})[hc] = text

    header_style = None
    if header and header[0] in by_number:
        left = dict(cells_of(by_number[header[0]], header[0]))
        header_style = _attr(left.get(header[1] - 1, ""), "s") if left.get(header[1] - 1) else None

    def rebuild(row_number: int, row_tag: Optional[str], targets: Dict[int, str]) -> str:
        existing = dict(cells_of(row_tag, row_number)) if row_tag else {}
        row_style = _attr(row_tag, "s") if row_tag and _attr(row_tag, "customFormat") in ("1", "true") else None
        changed = False
        for col, text in targets.items():
            if text in (None, ""):
                continue
            current = existing.get(col)
            if current is not None and not _cell_empty(current):
                continue
            style = _attr(current, "s") if current else None
            if style is None:
                if header and row_number == header[0] and col == header[1]:
                    style = header_style
                else:
                    style = row_style or template.get(col) or column_style(col)
            existing[col] = _cell_xml(f"{column_letter(col)}{row_number}", str(text), style)
            changed = True
        if not changed and row_tag:
            return row_tag
        open_tag = row_tag[: row_tag.index(">") + 1] if row_tag else f'<row r="{row_number}">'
        if open_tag.endswith("/>"):
            open_tag = open_tag[:-2].rstrip() + ">"
        open_tag = re.sub(r'\s+spans="[^"]*"', "", open_tag)
        if not row_tag and style_from_row in by_number:
            height = _attr(by_number[style_from_row], "ht")
            if height:
                open_tag = f'<row r="{row_number}" ht="{height}" customHeight="1">'
        return open_tag + "".join(existing[c] for c in sorted(existing)) + "</row>"

    out_rows = []
    done = set()
    for number, tag in rows:
        if number in writes:
            out_rows.append((number, rebuild(number, tag, writes[number])))
            done.add(number)
        else:
            out_rows.append((number, tag))
    for number in sorted(set(writes) - done):
        out_rows.append((number, rebuild(number, None, writes[number])))
    out_rows.sort(key=lambda item: item[0])
    new_body = "".join(tag for _, tag in out_rows)
    sheet = sheet[:open_end] + new_body + sheet[close:]

    max_row = max((n for n, _ in out_rows), default=1)
    max_col = max([c for cols in writes.values() for c in cols] + [1])
    dim = re.search(r'<dimension\b[^>]*\bref="([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?"', sheet)
    if dim:
        first_col, first_row = dim.group(1), dim.group(2)
        last_col = max(column_index(dim.group(3) or dim.group(1)), max_col)
        last_row = max(int(dim.group(4) or dim.group(2)), max_row)
        sheet = (
            sheet[: dim.start(1)]
            + f"{first_col}{first_row}:{column_letter(last_col)}{last_row}"
            + sheet[dim.end(dim.lastindex) :]
        )
    return sheet


def fill_workbook(
    raw: bytes,
    sheet_part: str,
    values: Dict[int, Dict[int, str]],
    header: Optional[Tuple[int, int, str]] = None,
    style_from_row: Optional[int] = None,
) -> bytes:
    return fill_workbook_sheets(
        raw, [{"part": sheet_part, "values": values, "header": header, "style_from_row": style_from_row}]
    )


def fill_workbook_sheets(raw: bytes, fills: Sequence[Dict[str, Any]]) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(raw))
    out = io.BytesIO()
    with source, zipfile.ZipFile(out, "w") as target:
        filled: Dict[str, bytes] = {}
        for fill in fills:
            part = fill["part"]
            sheet = source.read(part).decode("utf-8")
            tables = _table_ranges(source, part, sheet)
            filled[part] = fill_sheet_xml(
                sheet,
                fill.get("values") or {},
                header=fill.get("header"),
                style_from_row=fill.get("style_from_row"),
                tables=tables,
            ).encode("utf-8")
        for info in source.infolist():
            data = filled.get(info.filename) or source.read(info.filename)
            target.writestr(info, data, compress_type=info.compress_type)
    return out.getvalue()


def new_workbook(
    columns: Sequence[Tuple[str, str]], rows: Sequence[Dict[str, str]], positions: Sequence[Dict[str, Any]] = ()
) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook()
    sheet = book.active
    sheet.title = "Candidates"
    head_font, head_fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0D7ECC")
    for c, (_key, title) in enumerate(columns, start=1):
        cell = sheet.cell(row=1, column=c, value=title)
        cell.font, cell.fill = head_font, head_fill
        cell.alignment = Alignment(vertical="center")
        sheet.column_dimensions[get_column_letter(c)].width = max(10, min(48, len(title) + 8))
    for r, row in enumerate(rows, start=2):
        for c, (key, _title) in enumerate(columns, start=1):
            value = row.get(key, "")
            sheet.cell(row=r, column=c, value=int(value) if re.fullmatch(r"-?\d{1,9}", str(value or "")) else value)
    sheet.freeze_panes = "A2"
    if positions:
        key = book.create_sheet("Positions")
        heads = ["Section", "Designation", "Code", "Min. Degree Req.", "Min. Years of Exp."]
        for c, title in enumerate(heads, start=1):
            cell = key.cell(row=1, column=c, value=title)
            cell.font, cell.fill = head_font, head_fill
            key.column_dimensions[get_column_letter(c)].width = 30 if c in (2, 4, 5) else 14
        for r, p in enumerate(positions, start=2):
            for c, name in enumerate(("section", "designation", "code", "minDegree", "minExperience"), start=1):
                key.cell(row=r, column=c, value=p.get(name) or "")
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
