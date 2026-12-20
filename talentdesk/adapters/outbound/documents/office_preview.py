from __future__ import annotations

import html as _html
import io
import logging

from talentdesk.adapters.outbound.documents.office_files import _sheets, soffice_convert

logger = logging.getLogger(__name__)

SHEET = "xl-sheet"


def _normalise_rel_target(target: str) -> str:
    target = (target or "").strip().lstrip("/")
    if not target:
        return ""
    return target if target.startswith("xl/") else f"xl/{target}"


def _openpyxl_to_html(wb_bytes: bytes, sheet_index: int) -> tuple[list[str], str]:
    import re
    import xml.etree.ElementTree as ET
    import zipfile

    import openpyxl as _opxl

    _opxl_wb = _opxl.load_workbook(io.BytesIO(wb_bytes), data_only=True, read_only=True)
    _opxl_sheet_names = _opxl_wb.sheetnames
    _opxl_values: dict[tuple[int, int], object] = {}
    if sheet_index < len(_opxl_sheet_names):
        _ws = _opxl_wb[_opxl_sheet_names[sheet_index]]
        for _r, _row in enumerate(_ws.iter_rows(values_only=True), start=1):
            for _c, _v in enumerate(_row, start=1):
                if _v is not None:
                    _opxl_values[(_r, _c)] = _v
    _opxl_wb.close()

    _EXCEL_ERRORS = {"#VALUE!", "#REF!", "#NAME?", "#DIV/0!", "#NULL!", "#NUM!", "#N/A", "#GETTING_DATA"}

    MN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    RN = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    def _tag(ns: str, local: str) -> str:
        return f"{{{ns}}}{local}"

    def _col_index(ref: str) -> int:
        n = 0
        for ch in ref:
            n = n * 26 + (ord(ch) - 64)
        return n

    def _parse_ref(ref: str) -> tuple[int, int]:
        m = re.match(r"([A-Z]+)(\d+)", ref)
        col_str, row_str = m.group(1), m.group(2)
        return int(row_str), _col_index(col_str)

    def _css_rgb(argb: str) -> str | None:
        if not argb or argb in ("00000000", "FF000000", "FFFFFFFF", ""):
            return None
        if len(argb) == 8:
            return f"#{argb[2:]}"
        if len(argb) == 6:
            return f"#{argb}"
        return None

    with zipfile.ZipFile(io.BytesIO(wb_bytes)) as zf:
        names_in_zip = set(zf.namelist())

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        sheet_els = wb_root.findall(f".//{_tag(MN, 'sheet')}")
        sheet_names = [s.get("name", f"Sheet{i + 1}") for i, s in enumerate(sheet_els)]
        sheet_rids = [s.get(f"{{{RN}}}id") or s.get("r:id") for s in sheet_els]

        rels_path = "xl/_rels/workbook.xml.rels"
        rid_to_target: dict[str, str] = {}
        if rels_path in names_in_zip:
            rels_root = ET.fromstring(zf.read(rels_path))
            for rel in rels_root:
                rid_to_target[rel.get("Id", "")] = _normalise_rel_target(rel.get("Target", ""))

        rid = sheet_rids[sheet_index] if sheet_index < len(sheet_rids) else None
        sheet_path = rid_to_target.get(rid or "", f"xl/worksheets/sheet{sheet_index + 1}.xml")
        if sheet_path not in names_in_zip:
            fallback = f"xl/worksheets/sheet{sheet_index + 1}.xml"
            logger.warning(
                "Excel preview: sheet path %r not in archive, falling back to %r",
                sheet_path,
                fallback,
            )
            sheet_path = fallback

        shared_strings: list[str] = []
        for ss_path in ("xl/sharedStrings.xml",):
            if ss_path in names_in_zip:
                ss_root = ET.fromstring(zf.read(ss_path))
                for si in ss_root.findall(_tag(MN, "si")):
                    parts = [t.text or "" for t in si.iter(_tag(MN, "t"))]
                    shared_strings.append("".join(parts))

        xf_css: list[str] = [""]
        xf_num_fmt_id: list[str] = [""]
        num_fmt_map: dict[str, str] = {}

        _COMMA_BUILTIN_IDS = {"3", "4", "37", "38", "39", "40", "43", "44"}

        if "xl/styles.xml" in names_in_zip:
            st_root = ET.fromstring(zf.read("xl/styles.xml"))

            for nf in st_root.findall(f".//{_tag(MN, 'numFmt')}"):
                num_fmt_map[nf.get("numFmtId", "")] = nf.get("formatCode", "")

            def _color_el(el) -> str | None:
                if el is None:
                    return None
                return _css_rgb(el.get("rgb", ""))

            fonts: list[str] = []
            for font_el in st_root.findall(f".//{_tag(MN, 'fonts')}/{_tag(MN, 'font')}"):
                p: list[str] = []
                b = font_el.find(_tag(MN, "b"))
                if b is not None and b.get("val", "1") != "0":
                    p.append("font-weight:bold")
                i_el = font_el.find(_tag(MN, "i"))
                if i_el is not None and i_el.get("val", "1") != "0":
                    p.append("font-style:italic")
                u_el = font_el.find(_tag(MN, "u"))
                if u_el is not None:
                    p.append("text-decoration:underline")
                sz_el = font_el.find(_tag(MN, "sz"))
                if sz_el is not None:
                    p.append(f"font-size:{sz_el.get('val', '11')}pt")
                color_el = font_el.find(_tag(MN, "color"))
                fc = _color_el(color_el)
                if fc:
                    p.append(f"color:{fc}")
                fonts.append(";".join(p))

            fills: list[str] = []
            for fill_el in st_root.findall(f".//{_tag(MN, 'fills')}/{_tag(MN, 'fill')}"):
                pf = fill_el.find(_tag(MN, "patternFill"))
                css_fill = ""
                if pf is not None and pf.get("patternType", "none") not in ("none", ""):
                    fg = pf.find(_tag(MN, "fgColor"))
                    bg_color = _color_el(fg)
                    if bg_color:
                        css_fill = f"background-color:{bg_color}"
                fills.append(css_fill)

            borders: list[str] = []
            for border_el in st_root.findall(f".//{_tag(MN, 'borders')}/{_tag(MN, 'border')}"):
                p: list[str] = []
                for side in ("left", "right", "top", "bottom"):
                    side_el = border_el.find(_tag(MN, side))
                    if side_el is not None:
                        style_val = side_el.get("style", "none")
                        if style_val and style_val != "none":
                            t = "2px" if style_val in ("medium", "thick", "mediumDashed") else "1px"
                            bc = _color_el(side_el.find(_tag(MN, "color"))) or "#000"
                            p.append(f"border-{side}:{t} solid {bc}")
                borders.append(";".join(p))

            xf_css = []
            xf_num_fmt_id = []
            for xf in st_root.findall(f".//{_tag(MN, 'cellXfs')}/{_tag(MN, 'xf')}"):
                parts: list[str] = []
                fi = int(xf.get("fontId", 0))
                if fi < len(fonts) and fonts[fi]:
                    parts.append(fonts[fi])
                fli = int(xf.get("fillId", 0))
                if fli < len(fills) and fills[fli]:
                    parts.append(fills[fli])
                bi = int(xf.get("borderId", 0))
                if bi < len(borders) and borders[bi]:
                    parts.append(borders[bi])
                al_el = xf.find(_tag(MN, "alignment"))
                if al_el is not None:
                    h = al_el.get("horizontal", "")
                    if h and h != "general":
                        parts.append(f"text-align:{h}")
                    v = al_el.get("vertical", "")
                    if v:
                        parts.append(f"vertical-align:{v}")
                    if al_el.get("wrapText") in ("1", "true"):
                        parts.append("white-space:pre-wrap")
                xf_css.append(";".join(parts))
                xf_num_fmt_id.append(xf.get("numFmtId", ""))

        ws_root = ET.fromstring(zf.read(sheet_path))

        col_widths: dict[int, int] = {}
        for col_el in ws_root.findall(f".//{_tag(MN, 'col')}"):
            w = float(col_el.get("width", 8.43))
            for ci in range(int(col_el.get("min", 1)), int(col_el.get("max", 1)) + 1):
                col_widths[ci] = int(w * 7)

        merged_map: dict[tuple[int, int], tuple[int, int]] = {}
        covered: set[tuple[int, int]] = set()
        for mc in ws_root.findall(f".//{_tag(MN, 'mergeCell')}"):
            ref = mc.get("ref", "")
            if ":" in ref:
                a, b = ref.split(":")
                r1, c1 = _parse_ref(a)
                r2, c2 = _parse_ref(b)
                merged_map[(r1, c1)] = (r2 - r1 + 1, c2 - c1 + 1)
                for rr in range(r1, r2 + 1):
                    for cc in range(c1, c2 + 1):
                        if (rr, cc) != (r1, c1):
                            covered.add((rr, cc))

        def _use_comma_fmt(s_idx: int) -> bool:
            if not (0 <= s_idx < len(xf_num_fmt_id)):
                return False
            nfid = xf_num_fmt_id[s_idx]
            if nfid in _COMMA_BUILTIN_IDS:
                return True
            fmt_code = num_fmt_map.get(nfid, "")
            return "," in fmt_code

        style_classes: dict[str, str] = {}

        def _cls(css: str) -> str:
            if css not in style_classes:
                style_classes[css] = f"c{len(style_classes)}"
            return style_classes[css]

        rows_out: list[tuple[int, str, list]] = []

        for row_el in ws_root.findall(f".//{_tag(MN, 'row')}"):
            r_idx = int(row_el.get("r", 0))
            ht = row_el.get("ht")
            row_h = f"height:{ht}pt;" if ht else ""
            cells_out = []

            for c_el in row_el.findall(_tag(MN, "c")):
                ref = c_el.get("r", "")
                if not ref:
                    continue
                r, c = _parse_ref(ref)
                if (r, c) in covered:
                    continue

                s_idx = int(c_el.get("s", -1))

                cell_type = c_el.get("t", "")
                v_el = c_el.find(_tag(MN, "v"))
                is_el = c_el.find(_tag(MN, "is"))
                raw_val = ""
                opxl_v = _opxl_values.get((r, c))
                if opxl_v in _EXCEL_ERRORS:
                    opxl_v = None
                if opxl_v is not None:
                    if isinstance(opxl_v, bool):
                        raw_val = "TRUE" if opxl_v else "FALSE"
                    elif isinstance(opxl_v, (int, float)):
                        try:
                            fv = float(opxl_v)
                            if fv == int(fv):
                                raw_val = f"{int(fv):,}" if _use_comma_fmt(s_idx) else str(int(fv))
                            else:
                                raw_val = f"{fv:,}" if _use_comma_fmt(s_idx) else str(fv)
                        except (ValueError, OverflowError):
                            raw_val = str(opxl_v)
                    else:
                        raw_val = str(opxl_v)
                elif cell_type == "s" and v_el is not None:
                    idx = int(v_el.text or 0)
                    raw_val = shared_strings[idx] if idx < len(shared_strings) else ""
                elif cell_type == "inlineStr" and is_el is not None:
                    raw_val = "".join(t.text or "" for t in is_el.iter(_tag(MN, "t")))
                elif cell_type == "b" and v_el is not None:
                    raw_val = "TRUE" if v_el.text == "1" else "FALSE"
                elif cell_type not in ("e",) and v_el is not None and v_el.text:
                    raw_val = v_el.text
                    try:
                        fv = float(raw_val)
                        if fv == int(fv):
                            raw_val = f"{int(fv):,}" if _use_comma_fmt(s_idx) else str(int(fv))
                        else:
                            raw_val = f"{fv:,}" if _use_comma_fmt(s_idx) else str(fv)
                    except (ValueError, OverflowError):
                        pass

                css = xf_css[s_idx] if 0 <= s_idx < len(xf_css) else ""
                cls = _cls(css)

                w_px = col_widths.get(c, 59)
                span_attrs = ""
                if (r, c) in merged_map:
                    rs_v, cs_v = merged_map[(r, c)]
                    if rs_v > 1:
                        span_attrs += f' rowspan="{rs_v}"'
                    if cs_v > 1:
                        span_attrs += f' colspan="{cs_v}"'

                cells_out.append((c, cls, span_attrs, raw_val, w_px))

            rows_out.append((r_idx, row_h, cells_out))

    buf = io.StringIO()
    buf.write(f'<div class="{SHEET}"><style>')
    buf.write(f".{SHEET} table{{border-collapse:collapse;font-family:Calibri,Arial,sans-serif;font-size:11pt}}")
    buf.write(f".{SHEET} td{{padding:3px 6px;min-width:20px;border:1px solid #d0d0d0}}")
    for css, cls in style_classes.items():
        if css:
            buf.write(f".{SHEET} .{cls}{{{css}}}")
    buf.write("</style><table>")

    for _r_idx, row_h, cells_out in rows_out:
        buf.write(f'<tr style="{row_h}">' if row_h else "<tr>")
        for _c, cls, span_attrs, value, w_px in cells_out:
            buf.write(f'<td{span_attrs} class="{cls}" style="width:{w_px}px">{value}</td>')
        buf.write("</tr>")

    buf.write("</table></div>")
    return sheet_names, buf.getvalue()


def _docx_to_html(docx_bytes: bytes) -> str:
    from docx import Document

    doc = Document(io.BytesIO(docx_bytes))
    buf = io.StringIO()

    _HEADING_TAGS = {1: "h1", 2: "h2", 3: "h3", 4: "h4", 5: "h5", 6: "h6"}

    def _run_html(run) -> str:
        text = run.text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        if not text:
            return ""
        styles: list[str] = []
        if run.bold:
            styles.append("font-weight:bold")
        if run.italic:
            styles.append("font-style:italic")
        if run.underline:
            styles.append("text-decoration:underline")
        if run.font.color and run.font.color.rgb:
            styles.append(f"color:#{run.font.color.rgb}")
        if run.font.size:
            styles.append(f"font-size:{run.font.size.pt:.0f}pt")
        if styles:
            return f'<span style="{";".join(styles)}">{text}</span>'
        return text

    def _para_html(para) -> str:
        style_name = para.style.name if para.style else ""
        level = None
        for n, tag in _HEADING_TAGS.items():
            if style_name.startswith(f"Heading {n}"):
                level = tag
                break
        inner = "".join(_run_html(r) for r in para.runs) or "&nbsp;"
        tag = level or "p"
        return f"<{tag}>{inner}</{tag}>"

    for block in doc.element.body:
        local = block.tag.split("}")[-1] if "}" in block.tag else block.tag
        if local == "p":
            from docx.text.paragraph import Paragraph

            buf.write(_para_html(Paragraph(block, doc)))
        elif local == "tbl":
            from docx.table import Table

            tbl = Table(block, doc)
            buf.write('<table style="border-collapse:collapse;width:100%">')
            for row in tbl.rows:
                buf.write("<tr>")
                for cell in row.cells:
                    inner = "".join(_para_html(p) for p in cell.paragraphs)
                    buf.write(f'<td style="border:1px solid #ccc;padding:4px 8px">{inner}</td>')
                buf.write("</tr>")
            buf.write("</table>")

    return buf.getvalue()


def sheet_html(data: bytes, filename: str, sheet_index: int = 0) -> tuple[list[str], str]:
    if data[:4] == b"PK":
        return _openpyxl_to_html(data, sheet_index)
    names: list[str] = []
    table = ""
    for index, (name, _, rows) in enumerate(_sheets(data, filename)):
        names.append(name)
        if index != sheet_index:
            for _ in rows:
                pass
            continue
        out = io.StringIO()
        out.write(f'<div class="{SHEET}"><style>')
        out.write(f".{SHEET} table{{border-collapse:collapse;font-family:Calibri,Arial,sans-serif;font-size:11pt}}")
        out.write(f".{SHEET} td{{padding:3px 6px;min-width:20px;border:1px solid #d0d0d0;white-space:nowrap}}")
        out.write("</style><table>")
        for _, cells in rows:
            out.write("<tr>" + "".join(f"<td>{_html.escape(cell)}</td>" for cell in cells) + "</tr>")
        out.write("</table></div>")
        table = out.getvalue()
    return names, table


def word_html(data: bytes, filename: str = "") -> str:
    if data[:4] != b"PK":
        suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ".doc"
        data = soffice_convert(data, suffix, "docx")
    return _docx_to_html(data)
