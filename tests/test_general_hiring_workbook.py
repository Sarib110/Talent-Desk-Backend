from __future__ import annotations

import io
import struct
import zipfile
from typing import Dict, Optional, Sequence, Tuple

import pytest

from talentdesk.domain import workbook

ENDOFCHAIN, FREESECT, FATSECT, NOSTREAM = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD, 0xFFFFFFFF


def cv_pdf(lines: Sequence[str]) -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 60
    for line in lines:
        page.insert_text((50, y), line, fontsize=11)
        y += 18
    data = doc.tobytes()
    doc.close()
    return data


def cv_docx(lines: Sequence[str]) -> bytes:
    import docx

    document = docx.Document()
    for line in lines:
        document.add_paragraph(line)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def cfb(streams: Dict[str, bytes]) -> bytes:
    sector = 512
    names = list(streams)
    datas = [streams[n] + b"\x00" * max(0, 4096 - len(streams[n])) for n in names]
    sizes = [len(streams[n]) if len(streams[n]) >= 4096 else 4096 for n in names]
    fat = [FATSECT, ENDOFCHAIN]
    starts = []
    for data in datas:
        count = (len(data) + sector - 1) // sector
        first = len(fat)
        starts.append(first)
        for i in range(count):
            fat.append(first + i + 1 if i < count - 1 else ENDOFCHAIN)
    assert len(fat) <= sector // 4, "too many sectors for one FAT sector"
    fat += [FREESECT] * (sector // 4 - len(fat))

    def entry(name: str, kind: int, child: int, right: int, start: int, size: int) -> bytes:
        raw = name.encode("utf-16-le") + b"\x00\x00"
        out = raw.ljust(64, b"\x00")
        out += struct.pack("<HBB", len(raw), kind, 1)
        out += struct.pack("<III", NOSTREAM, right, child)
        out += b"\x00" * 16 + b"\x00" * 4 + b"\x00" * 16
        out += struct.pack("<II", start, size) + b"\x00" * 4
        assert len(out) == 128
        return out

    directory = entry("Root Entry", 5, 1 if names else NOSTREAM, NOSTREAM, ENDOFCHAIN, 0)
    for i, name in enumerate(names):
        right = i + 2 if i + 1 < len(names) else NOSTREAM
        directory += entry(name, 2, NOSTREAM, right, starts[i], sizes[i])
    while len(directory) % sector:
        directory += (
            b"\x00" * 64
            + struct.pack("<HBB", 0, 0, 0)
            + struct.pack("<III", NOSTREAM, NOSTREAM, NOSTREAM)
            + b"\x00" * 48
        )
    assert len(directory) == sector, "one directory sector holds four entries"

    header = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 16
    header += struct.pack("<HHHHH", 0x003E, 0x0003, 0xFFFE, 9, 6) + b"\x00" * 6
    header += struct.pack("<IIIIIIIII", 0, 1, 1, 0, 4096, ENDOFCHAIN, 0, ENDOFCHAIN, 0)
    header += struct.pack("<I", 0) + struct.pack("<I", FREESECT) * 108
    assert len(header) == 512
    body = b"".join(d.ljust(((len(d) + sector - 1) // sector) * sector, b"\x00") for d in datas)
    return header + struct.pack(f"<{sector // 4}I", *fat) + directory + body


def acrobat_object(pdf: bytes) -> bytes:
    return cfb({"CONTENTS": pdf})


def package_object(label: str, data: bytes) -> bytes:
    name = label.encode("latin-1")
    inner = b"\x02\x00" + name + b"\x00" + (b"C:\\tmp\\" + name) + b"\x00" + b"\x00\x00\x03\x00"
    temp = b"C:\\tmp\\" + name + b"\x00"
    inner += struct.pack("<I", len(temp)) + temp + struct.pack("<I", len(data)) + data
    return cfb({"\x01Ole10Native": struct.pack("<I", len(inner)) + inner})


def candidates_workbook(
    header: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    title: Optional[str] = None,
    key_rows: Sequence[Sequence[object]] = (),
    sheet: str = "CVs",
) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    book = Workbook()
    ws = book.active
    ws.title = sheet
    start = 1
    if title:
        ws.cell(row=1, column=1, value=title)
        start = 3
    for c, text in enumerate(header, start=1):
        cell = ws.cell(row=start, column=c, value=text)
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="FFFF00")
    for r, row in enumerate(rows, start=start + 1):
        for c, value in enumerate(row, start=1):
            if value not in (None, ""):
                ws.cell(row=r, column=c, value=value)
            else:
                ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor="DDEEFF")
    if key_rows:
        key = book.create_sheet("CV Key")
        key.cell(row=1, column=1, value="Candidates key")
        key.merge_cells("A1:E1")
        for c, text in enumerate(["Section", "Designation", "Code", "Min. Degree Req.", "Min. Years of Exp."], start=1):
            key.cell(row=2, column=c, value=text)
        for r, row in enumerate(key_rows, start=3):
            for c, value in enumerate(row, start=1):
                key.cell(row=r, column=c, value=value)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


_NS = (
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"'
)


def with_objects(
    raw: bytes,
    objects: Sequence[Tuple[int, int, str, bytes, str]],
    *,
    vml: bool = False,
    sheet_part: str = "xl/worksheets/sheet1.xml",
) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(raw))
    rels_part = sheet_part.replace("worksheets/", "worksheets/_rels/") + ".rels"
    rels = (
        source.read(rels_part).decode()
        if rels_part in source.namelist()
        else (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"></Relationships>'
        )
    )
    added: Dict[str, bytes] = {}
    pieces, shapes = [], []
    for n, (row, col, prog_id, data, ext) in enumerate(objects, start=1):
        target = f"xl/embeddings/synthetic{n}{ext}"
        added[target] = data
        rid = f"rIdS{n}"
        kind = "package" if ext != ".bin" else "oleObject"
        rels = rels.replace(
            "</Relationships>",
            (
                f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{kind}" '
                f'Target="../embeddings/synthetic{n}{ext}"/></Relationships>'
            ),
        )
        shape = 1024 + n
        if vml:
            pieces.append(f'<oleObject progId="{prog_id}" shapeId="{shape}" r:id="{rid}"/>')
            shapes.append(
                f'<v:shape id="_x0000_s{shape}" type="#_x0000_t75"><x:ClientData ObjectType="Pict">'
                f"<x:Anchor>{col - 1}, 0, {row - 1}, 0, {col}, 0, {row}, 0</x:Anchor></x:ClientData></v:shape>"
            )
        else:
            anchor = (
                f'<objectPr defaultSize="0"><anchor moveWithCells="1"><from><xdr:col>{col - 1}</xdr:col>'
                f"<xdr:colOff>0</xdr:colOff><xdr:row>{row - 1}</xdr:row><xdr:rowOff>0</xdr:rowOff></from>"
                f"<to><xdr:col>{col}</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{row}</xdr:row>"
                f"<xdr:rowOff>0</xdr:rowOff></to></anchor></objectPr>"
            )
            pieces.append(
                f'<mc:AlternateContent><mc:Choice Requires="x14"><oleObject progId="{prog_id}" dvAspect="DVASPECT_ICON" '
                f'shapeId="{shape}" r:id="{rid}">{anchor}</oleObject></mc:Choice>'
                f'<mc:Fallback><oleObject progId="{prog_id}" shapeId="{shape}" r:id="{rid}"/></mc:Fallback>'
                f"</mc:AlternateContent>"
            )
    sheet = source.read(sheet_part).decode()
    extra = ""
    if vml:
        added["xl/drawings/vmlDrawingS.vml"] = (
            '<xml xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" '
            'xmlns:x="urn:schemas-microsoft-com:office:excel">' + "".join(shapes) + "</xml>"
        ).encode()
        rels = rels.replace(
            "</Relationships>",
            (
                '<Relationship Id="rIdV" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing" '
                'Target="../drawings/vmlDrawingS.vml"/></Relationships>'
            ),
        )
        extra = f'<legacyDrawing {_NS} r:id="rIdV"/>'
    sheet = sheet.replace("</worksheet>", extra + f"<oleObjects {_NS}>" + "".join(pieces) + "</oleObjects></worksheet>")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            if item.filename in (sheet_part, rels_part):
                continue
            target.writestr(item, source.read(item.filename))
        target.writestr(sheet_part, sheet)
        target.writestr(rels_part, rels)
        for name, data in added.items():
            target.writestr(name, data)
    return out.getvalue()


HEADER = [
    "S/N",
    "Position Applied",
    "Candidate Name",
    "Code",
    "Gender",
    "Nationality",
    "Age",
    "Bachelor Degree",
    "Awarded Year",
    "Total Experience",
    "Current Employer",
    "Current Country",
    "Current City",
    "Agent",
    "CV",
]
ROWS = [
    [1, "Mechanical Engineer", "Test Candidate One", "M01"] + [""] * 11,
    [2, "Mechanical Engineer", "Test Candidate Two", "M01"] + [""] * 10 + ["cv_two.pdf"],
    [3, "Electrical Engineer", "Test Candidate Three", "E07"] + [""] * 11,
    [4, "Lab Technician", "Test Candidate Four", ""] + [""] * 11,
]
KEY = [
    ["Mechanical", "Mechanical Engineer", "M01", "Bachelor in Mechanical Engineering", "15 Years"],
    ["Electrical", "Electrical Engineer", "E07", "Bachelor in Electrical Engineering", "8 Years"],
]


def _pdf():
    return cv_pdf(["Test Candidate One", "Mechanical Engineer", "B.Sc. Mechanical Engineering, 2010"])


def _workbook_with_objects():
    raw = candidates_workbook(HEADER, ROWS, title="Candidates list", key_rows=KEY)
    return with_objects(
        raw,
        [
            (4, 15, "Acrobat.Document.DC", acrobat_object(_pdf()), ".bin"),
            (6, 15, "Word.Document.12", cv_docx(["Test Candidate Three", "Electrical Engineer"]), ".docx"),
            (20, 15, "Acrobat.Document.DC", acrobat_object(_pdf()), ".bin"),
        ],
    )


def test_the_candidate_table_is_found_by_its_header_names_not_by_letters():
    read = workbook.read_workbook(candidates_workbook(HEADER, ROWS, title="Candidates list", key_rows=KEY), "list.xlsx")
    assert (read.format, read.sheet_name, read.header_row) == ("xlsx", "CVs", 3)
    roles = {c.letter: c.role for c in read.columns}
    assert roles["B"] == "designation" and roles["C"] == "name" and roles["D"] == "code"
    assert roles["J"] == "totalExperience" and roles["O"] == "cv"
    assert read.remarks_column is not None and read.remarks_column.letter == "P"
    assert [r.number for r in read.rows] == [4, 5, 6, 7]
    assert read.rows[0].values["name"] == "Test Candidate One" and read.rows[1].values["cv"] == "cv_two.pdf"


def test_positions_come_from_the_key_sheet_then_from_designations_only_in_rows():
    read = workbook.read_workbook(candidates_workbook(HEADER, ROWS, key_rows=KEY), "list.xlsx")
    assert read.key_sheet == "CV Key"
    mech, elec, lab = read.positions
    assert (mech.code, mech.designation, mech.source) == ("M01", "Mechanical Engineer", "key")
    assert mech.min_degree == "Bachelor in Mechanical Engineering" and mech.min_experience == "15 Years"
    assert elec.code == "E07" and elec.min_experience == "8 Years"
    assert (lab.designation, lab.source, lab.min_degree) == ("Lab Technician", "rows", "")
    objects = read.positions
    assert workbook.match_position(objects, "m-01", "") == 0
    assert workbook.match_position(objects, "", "electrical engineer") == 1


def test_each_rows_cv_is_the_object_embedded_in_that_row():
    read = workbook.read_workbook(_workbook_with_objects(), "list.xlsx")
    files = {r.number: [f.kind for f in r.files] for r in read.rows}
    assert files == {4: ["pdf"], 5: [], 6: ["docx"], 7: []}
    pdf = read.rows[0].files[0].data
    assert pdf.startswith(b"%PDF-")
    assert len(read.unplaced) == 1 and read.unplaced[0].kind == "pdf"


def test_an_ole_package_anchored_only_by_the_legacy_drawing_is_found():
    raw = with_objects(
        candidates_workbook(HEADER, ROWS), [(3, 15, "Package", package_object("cv_two.pdf", _pdf()), ".bin")], vml=True
    )
    read = workbook.read_workbook(raw, "list.xlsx")
    by_row = {r.number: r.files for r in read.rows}
    assert [(f.name, f.kind) for f in by_row[3]] == [("cv_two.pdf", "pdf")]
    assert not read.unplaced


def test_compound_file_streams_and_objects_unwrap():
    pdf = _pdf()
    assert workbook.cfb_stream(acrobat_object(pdf), "CONTENTS").startswith(b"%PDF-")
    name, data, kind = workbook.unwrap_object(package_object("letter.pdf", pdf), "Package")
    assert (name, kind) == ("letter.pdf", "pdf") and data == pdf
    name, data, kind = workbook.unwrap_object(cv_docx(["Made up"]), "Word.Document.12", "object3")
    assert (name, kind) == ("object3.docx", "docx")
    assert workbook.unwrap_object(cfb({"Other": b"x" * 10}), "Unknown")[1] == b""


def test_a_workbook_without_a_candidate_table_is_refused():
    raw = candidates_workbook(["Item", "Amount"], [["Pens", 3]])
    with pytest.raises(workbook.WorkbookError):
        workbook.read_workbook(raw, "stock.xlsx")


def test_is_workbook_by_content_not_by_name():
    raw = candidates_workbook(HEADER, ROWS)
    assert workbook.is_workbook(raw, "list.xlsx") and workbook.is_workbook(raw, "renamed.bin")
    assert not workbook.is_workbook(cv_docx(["Made up"]), "cv.docx")
    assert not workbook.is_workbook(_pdf(), "cv.pdf")


def test_filling_writes_only_the_empty_cells_and_keeps_every_other_part():
    raw = _workbook_with_objects()
    read = workbook.read_workbook(raw, "list.xlsx")
    values = {4: {5: "Male", 7: "41", 16: "Meets the minimum degree."}, 5: {3: "Overwritten?"}, 8: {3: "New Person"}}
    filled = workbook.fill_workbook(
        raw, read.sheet_part, values, header=(read.header_row, 16, "Remarks"), style_from_row=7
    )
    before, after = zipfile.ZipFile(io.BytesIO(raw)), zipfile.ZipFile(io.BytesIO(filled))
    assert sorted(before.namelist()) == sorted(after.namelist())
    assert [n for n in before.namelist() if before.read(n) != after.read(n)] == [read.sheet_part]
    import openpyxl

    sheet = openpyxl.load_workbook(io.BytesIO(filled))["CVs"]
    assert sheet["E4"].value == "Male" and sheet["G4"].value == 41
    assert sheet["P3"].value == "Remarks" and sheet["P4"].value == "Meets the minimum degree."
    assert sheet["C5"].value == "Test Candidate Two"
    assert sheet["C8"].value == "New Person"
    assert sheet["E4"].fill.fgColor.rgb.endswith("DDEEFF")
    assert '<c r="E4"' in after.read(read.sheet_part).decode() and "inlineStr" in after.read(read.sheet_part).decode()
    again = workbook.read_workbook(filled, "list.xlsx")
    assert len(again.rows) == 5 and sum(len(r.files) for r in again.rows) == 2


def test_a_new_workbook_has_the_columns_and_a_positions_sheet():
    import openpyxl

    data = workbook.new_workbook(
        [("number", "#"), ("name", "Name"), ("totalExperience", "Total Experience"), ("remarks", "Remarks")],
        [{"number": "1", "name": "Made Up", "totalExperience": "3 years 2 months", "remarks": "To check."}],
        [{"designation": "Engineer", "code": "X1", "minDegree": "Bachelor", "minExperience": "3 Years"}],
    )
    book = openpyxl.load_workbook(io.BytesIO(data))
    sheet = book["Candidates"]
    assert [c.value for c in sheet[1]] == ["#", "Name", "Total Experience", "Remarks"]
    assert [c.value for c in sheet[2]] == [1, "Made Up", "3 years 2 months", "To check."]
    assert book["Positions"]["B2"].value == "Engineer"


def test_header_roles_and_key_roles():
    assert workbook.header_role("Candidate Name") == "name"
    assert workbook.header_role("Total Experience") == "totalExperience"
    assert workbook.header_role("Visa status") is None
    assert workbook.key_role("Min. Degree Req.") == "minDegree"
    assert workbook.key_role("Min. Years of Exp.") == "minExperience"


def _two_sheet_workbook(picture_rows: Sequence[int] = ()) -> bytes:
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(candidates_workbook(HEADER, ROWS, key_rows=KEY)))
    more = book.create_sheet("CVs 2")
    more.append(["#", "Name", "Designation", "Code", "Gender", "CV Link"])
    more.append([1, "Test Candidate Five", "Lab Technician", "", "", "https://example.com/cv5.pdf"])
    more.append([2, "Test Candidate Six", "Mechanical Engineer", "M01", "", ""])
    panel = book.create_sheet("Panel")
    panel.append(["Name", "Department"])
    panel.append(["Test Panel Member", "HR"])
    if picture_rows:
        import fitz
        from openpyxl.drawing.image import Image

        pytest.importorskip("PIL")
        png = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 4, 4), 0).tobytes("png")
        for row in picture_rows:
            image = Image(io.BytesIO(png))
            book["CVs"].add_image(image, f"B{row}")
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_every_sheet_of_candidates_is_read_with_its_rows_numbered_apart():
    read = workbook.read_workbook(_two_sheet_workbook(), "list.xlsx")
    assert read.sheet_name == "CVs" and [x.name for x in read.extra_sheets] == ["CVs 2"]
    second = [r for r in read.rows if r.number > workbook.SHEET_ROW_STRIDE]
    assert [r.number for r in second] == [100002, 100003]
    assert second[0].values["name"] == "Test Candidate Five" and len(read.rows) == 6
    assert workbook.split_row_number(100003) == (1, 3)
    assert workbook.row_label(100003, "CVs 2") == "row 3 of CVs 2" and workbook.row_label(4) == "row 4"
    layout = read.layout_json()
    assert layout["lastRow"] == 5 and layout["extraSheets"][0]["lastRow"] == 3
    assert workbook.sheet_layout(layout, 100002)["sheetName"] == "CVs 2"
    assert (
        workbook.sheet_layout(layout, 4)["sheetName"] == "CVs"
        and workbook.sheet_layout(layout, None)["sheetName"] == "CVs"
    )
    assert {p.designation for p in read.positions} >= {"Mechanical Engineer", "Lab Technician"}
    assert any("2 sheets: CVs, CVs 2" in w for w in read.warnings)
    assert any("Links are not opened" in w and "row 2 of CVs 2" in w for w in read.warnings)


def test_pictures_pasted_on_candidate_rows_are_named_and_a_logo_above_the_table_is_not():
    read = workbook.read_workbook(_two_sheet_workbook(picture_rows=(1, 3)), "list.xlsx")
    note = next(w for w in read.warnings if w.startswith("Pictures pasted"))
    assert "row 3" in note and "row 1" not in note


def test_filling_writes_into_each_sheet_of_candidates_and_keeps_the_rest():
    raw = _two_sheet_workbook()
    read = workbook.read_workbook(raw, "list.xlsx")
    first, second = read.sheet_part, read.extra_sheets[0].part
    filled = workbook.fill_workbook_sheets(
        raw,
        [
            {"part": first, "values": {2: {5: "Male"}}, "header": None, "style_from_row": 5},
            {
                "part": second,
                "values": {3: {5: "Female", 7: "Remark"}},
                "header": (1, 7, "Remarks"),
                "style_from_row": 3,
            },
        ],
    )
    before, after = zipfile.ZipFile(io.BytesIO(raw)), zipfile.ZipFile(io.BytesIO(filled))
    assert sorted(n for n in before.namelist() if before.read(n) != after.read(n)) == sorted([first, second])
    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(filled))
    assert book["CVs"]["E2"].value == "Male"
    assert (
        book["CVs 2"]["E3"].value == "Female"
        and book["CVs 2"]["G1"].value == "Remarks"
        and book["CVs 2"]["G3"].value == "Remark"
    )


def test_an_old_xls_notes_that_its_embedded_files_are_not_read():
    xlwt = pytest.importorskip("xlwt")
    book = xlwt.Workbook()
    sheet = book.add_sheet("CVs")
    for c, text in enumerate(["#", "Name", "Designation", "Code", "CV"]):
        sheet.write(0, c, text)
    sheet.write(1, 0, 1)
    sheet.write(1, 1, "Test Candidate")
    sheet.write(1, 2, "Lab Technician")
    out = io.BytesIO()
    book.save(out)
    read = workbook.read_workbook(out.getvalue(), "old.xls")
    assert read.format == "xls" and any("files embedded in it are not" in w for w in read.warnings)
