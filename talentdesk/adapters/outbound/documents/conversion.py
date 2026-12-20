from __future__ import annotations

import io
import logging
from typing import List, Optional, Sequence, Tuple

import fitz

from talentdesk.domain.file_types import Kind, PreviewError, sniff

logger = logging.getLogger("talentdesk.adapters.outbound.documents.conversion")

MAX_IMAGE_PAGES = 100


def _checked_pdf(data: bytes, what: str) -> bytes:
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise PreviewError(f"The {what} could not be read; the file may be damaged.") from exc
    try:
        if doc.needs_pass:
            raise PreviewError("The PDF is protected with a password, so it cannot be shown here.")
        if len(doc) == 0:
            raise PreviewError(f"The {what} has no pages.")
        return data
    finally:
        doc.close()


def _register_heif() -> bool:
    try:
        import pillow_heif  # type: ignore[import-not-found]
    except ImportError:
        return False
    pillow_heif.register_heif_opener()
    if hasattr(pillow_heif, "register_avif_opener"):
        pillow_heif.register_avif_opener()
    return True


def _upright_jpeg(raw: bytes) -> bytes:
    from PIL import Image, ImageOps

    try:
        img = Image.open(io.BytesIO(raw))
        if (img.getexif() or {}).get(0x0112, 1) in (None, 1):
            return raw
        upright = ImageOps.exif_transpose(img)
        buf = io.BytesIO()
        upright.convert("RGB").save(buf, format="JPEG", quality=92)
        return buf.getvalue()
    except Exception:
        return raw


def _flat_png(frame) -> bytes:
    from PIL import Image

    if frame.mode in ("RGBA", "LA") or (frame.mode == "P" and "transparency" in frame.info):
        rgba = frame.convert("RGBA")
        white = Image.new("RGB", rgba.size, (255, 255, 255))
        white.paste(rgba, mask=rgba.getchannel("A"))
        frame = white
    elif frame.mode not in ("RGB", "L"):
        frame = frame.convert("RGB")
    buf = io.BytesIO()
    frame.save(buf, format="PNG")
    return buf.getvalue()


def _image_to_pdf(raw: bytes, kind: Kind) -> bytes:
    if kind.mime in ("image/png", "image/jpeg", "image/gif", "image/bmp", "image/tiff"):
        data = _upright_jpeg(raw) if kind.mime == "image/jpeg" else raw
        try:
            img_doc = fitz.open(stream=data)
            try:
                return img_doc.convert_to_pdf(0, min(len(img_doc), MAX_IMAGE_PAGES) - 1)
            finally:
                img_doc.close()
        except Exception:
            logger.info("MuPDF could not open a %s; trying Pillow", kind.mime)
    from PIL import Image, ImageOps, ImageSequence

    if kind.mime in ("image/heic", "image/heif", "image/avif") and not _register_heif():
        raise PreviewError(
            f"{kind.ext.lstrip('.').upper()} photos cannot be shown here yet; download the file to open it."
        )
    try:
        img = Image.open(io.BytesIO(raw))
        frames = [ImageOps.exif_transpose(f.copy()) for f in ImageSequence.Iterator(img)][:MAX_IMAGE_PAGES]
    except Exception as exc:
        raise PreviewError("The image could not be read; the file may be damaged.") from exc
    if kind.mime == "image/gif":
        frames = frames[:1]
    out = fitz.open()
    try:
        for frame in frames:
            image_doc = fitz.open(stream=_flat_png(frame))
            try:
                page_pdf = fitz.open(stream=image_doc.convert_to_pdf(), filetype="pdf")
                try:
                    out.insert_pdf(page_pdf)
                finally:
                    page_pdf.close()
            finally:
                image_doc.close()
        return out.tobytes()
    finally:
        out.close()


def _office_to_pdf(raw: bytes, kind: Kind) -> bytes:
    from talentdesk.adapters.outbound.documents import pdf as pdf_reader

    data = pdf_reader.convert_office_to_pdf(raw, kind.ext or ".docx")
    if data:
        return data
    if kind.family == "text":
        return _text_to_pdf(raw)
    what = {"word": "Word file", "sheet": "spreadsheet", "slides": "presentation"}.get(kind.family, "file")
    raise PreviewError(f"The {what} could not be turned into a preview; download the file to open it.")


def _text_to_pdf(raw: bytes) -> bytes:
    text = (
        raw.decode("utf-8-sig", errors="replace")
        if not raw.startswith((b"\xff\xfe", b"\xfe\xff"))
        else raw.decode("utf-16")
    )
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = fitz.open()
    try:
        per_page = 60
        for start in range(0, max(len(lines), 1), per_page):
            page = out.new_page(width=595, height=842)
            page.insert_textbox(fitz.Rect(48, 48, 547, 794), "\n".join(lines[start : start + per_page]), fontsize=10)
        return out.tobytes()
    finally:
        out.close()


def to_pdf(raw: bytes, filename: str = "") -> bytes:
    if not raw:
        raise PreviewError("The file is empty.")
    kind = sniff(raw, filename)
    if kind.family == "pdf":
        start = raw.find(b"%PDF-")
        return _checked_pdf(raw[start:] if start > 0 else raw, "PDF")
    if kind.family == "image":
        return _checked_pdf(_image_to_pdf(raw, kind), "image")
    if kind.family in ("word", "text", "sheet", "slides"):
        return _checked_pdf(_office_to_pdf(raw, kind), "file")
    raise PreviewError("This kind of file cannot be shown here; download the file to open it.")


def docx_text(raw: bytes) -> str:
    import docx

    document = docx.Document(io.BytesIO(raw))
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def merge_pdfs(pdfs: Sequence[bytes]) -> bytes:
    out = fitz.open()
    try:
        for data in pdfs:
            with fitz.open(stream=data, filetype="pdf") as part:
                out.insert_pdf(part)
        return out.tobytes()
    finally:
        out.close()


def pdf_pages(pdf: bytes, pages: Sequence[int]) -> Optional[bytes]:
    with fitz.open(stream=pdf, filetype="pdf") as source, fitz.open() as out:
        for page in pages:
            if 1 <= page <= len(source):
                out.insert_pdf(source, from_page=page - 1, to_page=page - 1)
        return out.tobytes() if len(out) else None


def page_snapshots(pdf: bytes, limit: int) -> List[Tuple[int, str, bytes]]:
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        snapshots = []
        for index in range(min(limit, len(doc))):
            page = doc[index]
            image = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0)).tobytes("jpeg")
            snapshots.append((index + 1, (page.get_text("text") or "").strip(), image))
        return snapshots
