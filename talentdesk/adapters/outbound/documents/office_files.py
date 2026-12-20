from __future__ import annotations

import csv
import io
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
MAX_CHARS = 2_000_000
CONVERT_TIMEOUT_SECONDS = 180


def find_soffice() -> Optional[str]:
    for name in ("soffice", "libreoffice"):
        path = shutil.which(name)
        if path:
            return path
    for path in ("/usr/bin/soffice", "/usr/bin/libreoffice", "/usr/lib/libreoffice/program/soffice"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def soffice_convert(data: bytes, suffix: str, target: str) -> bytes:
    soffice = find_soffice()
    if not soffice:
        raise RuntimeError(f"LibreOffice (soffice) is not installed; cannot convert the document to {target}")

    with tempfile.TemporaryDirectory(prefix="office_pdf_") as folder:
        work = Path(folder)
        profile = work / "lo_profile"
        profile.mkdir(parents=True, exist_ok=True)
        source = work / f"document{suffix}"
        source.write_bytes(data)
        env = {**os.environ, "HOME": str(work), "TMPDIR": str(work)}
        command = [
            soffice,
            "--headless",
            "--nologo",
            "--nofirststartwizard",
            "--norestore",
            f"-env:UserInstallation=file://{profile.as_posix()}",
            "--convert-to",
            target,
            "--outdir",
            str(work),
            str(source),
        ]
        try:
            completed = subprocess.run(
                command, check=False, capture_output=True, text=True, timeout=CONVERT_TIMEOUT_SECONDS, env=env
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"{target} conversion timed out") from exc
        out = work / f"document.{target}"
        if completed.returncode != 0 or not out.is_file():
            logger.error(
                "%s conversion failed rc=%s stdout=%s stderr=%s",
                target,
                completed.returncode,
                (completed.stdout or "")[:500],
                (completed.stderr or "")[:500],
            )
            raise RuntimeError(f"{target} conversion failed (rc={completed.returncode})")
        return out.read_bytes()


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else value.isoformat(sep=" ", timespec="minutes")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return f"{value:.6f}".rstrip("0").rstrip(".")
    return " ".join(str(value).split())


def _xlsx_sheets(data: bytes) -> Iterator[tuple[str, bool, Iterator[tuple[int, list[str]]]]]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            if hasattr(sheet, "reset_dimensions"):
                sheet.reset_dimensions()
            rows = (
                (number, [cell_text(value) for value in values])
                for number, values in enumerate(sheet.iter_rows(values_only=True), start=1)
            )
            yield sheet.title, getattr(sheet, "sheet_state", "visible") != "visible", rows
    finally:
        workbook.close()


def _xls_sheets(data: bytes) -> Iterator[tuple[str, bool, Iterator[tuple[int, list[str]]]]]:
    import xlrd

    book = xlrd.open_workbook(file_contents=data, on_demand=True)

    def value(cell) -> str:
        if cell.ctype == xlrd.XL_CELL_DATE:
            try:
                return cell_text(xlrd.xldate.xldate_as_datetime(cell.value, book.datemode))
            except Exception:
                return cell_text(cell.value)
        if cell.ctype == xlrd.XL_CELL_BOOLEAN:
            return cell_text(bool(cell.value))
        if cell.ctype in (xlrd.XL_CELL_ERROR, xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
            return ""
        return cell_text(cell.value)

    try:
        for index in range(book.nsheets):
            sheet = book.sheet_by_index(index)
            rows = (
                (number + 1, [value(sheet.cell(number, column)) for column in range(sheet.ncols)])
                for number in range(sheet.nrows)
            )
            yield sheet.name, bool(getattr(sheet, "visibility", 0)), rows
    finally:
        book.release_resources()


def _decoded(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1256"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _csv_sheets(data: bytes, filename: str) -> Iterator[tuple[str, bool, Iterator[tuple[int, list[str]]]]]:
    text = _decoded(data)
    try:
        dialect: Any = csv.Sniffer().sniff(text[:20_000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = (
        (number, [cell_text(value) for value in row])
        for number, row in enumerate(csv.reader(io.StringIO(text), dialect), start=1)
    )
    yield Path(filename or "").stem or "CSV", False, rows


def _sheets(data: bytes, filename: str):
    if data[:4] == b"PK\x03\x04":
        return _xlsx_sheets(data)
    if data[:8] == _OLE:
        return _xls_sheets(data)
    return _csv_sheets(data, filename)
