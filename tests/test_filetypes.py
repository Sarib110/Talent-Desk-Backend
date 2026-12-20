import io
import zipfile

import fitz
import pytest
from PIL import Image

from talentdesk.adapters.outbound.documents import conversion as filetypes
from talentdesk.adapters.outbound.documents import pdf as ocr
from talentdesk.application import extraction as engine
from talentdesk.domain import file_types


def _short(value):
    return f"{len(value)}-bytes" if isinstance(value, bytes) else None


def _pages(pdf: bytes):
    doc = fitz.open(stream=pdf, filetype="pdf")
    try:
        return [(round(p.rect.width), round(p.rect.height)) for p in doc]
    finally:
        doc.close()


def _pdf(pages: int = 1) -> bytes:
    doc = fitz.open()
    for n in range(pages):
        doc.new_page(width=595, height=842).insert_text((72, 72), f"Page {n + 1}")
    data = doc.tobytes()
    doc.close()
    return data


def _image(fmt: str, size=(120, 80), mode="RGB", **save) -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, "red" if mode == "RGB" else 128).save(buf, format=fmt, **save)
    return buf.getvalue()


def _tiff(pages: int) -> bytes:
    frames = [Image.new("RGB", (100, 140), c) for c in ("red", "green", "blue", "white")[:pages]]
    buf = io.BytesIO()
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    return buf.getvalue()


def _rotated_jpeg() -> bytes:
    img = Image.new("RGB", (200, 100), "blue")
    exif = img.getexif()
    exif[0x0112] = 6
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _zip(names) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name in names:
            z.writestr(name, "<x/>")
    return buf.getvalue()


@pytest.mark.parametrize(
    "raw, name, family, mime",
    [
        (_pdf(), "cv.pdf", "pdf", "application/pdf"),
        (_pdf(), "scan", "pdf", "application/pdf"),
        (_image("PNG"), "photo.pdf", "image", "image/png"),
        (_image("JPEG"), "", "image", "image/jpeg"),
        (_image("GIF"), "x.gif", "image", "image/gif"),
        (_image("BMP"), "x.bmp", "image", "image/bmp"),
        (_tiff(2), "x.tif", "image", "image/tiff"),
        (_image("WEBP"), "x.webp", "image", "image/webp"),
        (b"\x00\x00\x00\x18ftypheic" + bytes(16), "IMG_1.HEIC", "image", "image/heic"),
        (_zip(["[Content_Types].xml", "word/document.xml"]), "cv.docx", "word", file_types._EXT_KINDS[".docx"].mime),
        (_zip(["[Content_Types].xml", "xl/workbook.xml"]), "marks", "sheet", file_types._EXT_KINDS[".xlsx"].mime),
        (_zip(["ppt/presentation.xml"]), "", "slides", file_types._EXT_KINDS[".pptx"].mime),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(64), "old.doc", "word", "application/msword"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(64), "old.xls", "sheet", "application/vnd.ms-excel"),
        (b"{\\rtf1\\ansi hello}", "letter", "word", "application/rtf"),
        ("Name: Ahmad\nGPA: 3.2\nشهادة".encode("utf-8"), "notes", "text", "text/plain"),
        (bytes([0, 159, 146, 150]) * 30, "blob.bin", "unknown", "application/octet-stream"),
    ],
    ids=_short,
)
def test_the_bytes_say_what_a_file_is(raw, name, family, mime):
    kind = file_types.sniff(raw, name)
    assert (kind.family, kind.mime) == (family, mime)


def test_a_pdf_stays_as_it_is_and_junk_before_it_is_dropped():
    pdf = _pdf(2)
    assert filetypes.to_pdf(pdf, "cv.pdf") == pdf
    assert filetypes.to_pdf(b"\r\n\r\n" + pdf, "upload") == pdf


@pytest.mark.parametrize(
    "raw, name, pages",
    [
        (_image("PNG", (120, 80)), "photo.png", 1),
        (_image("PNG", (120, 80), mode="RGBA"), "transparent.png", 1),
        (_image("JPEG", (120, 80)), "photo.jpg", 1),
        (_image("JPEG", (120, 80)), "no-extension", 1),
        (_image("PNG", (120, 80)), "named-as.pdf", 1),
        (_image("GIF", (120, 80)), "x.gif", 1),
        (_image("BMP", (120, 80)), "x.bmp", 1),
        (_image("WEBP", (120, 80)), "x.webp", 1),
        (_tiff(3), "scan.tiff", 3),
    ],
    ids=_short,
)
def test_every_image_becomes_a_pdf_page_per_image(raw, name, pages):
    assert len(_pages(filetypes.to_pdf(raw, name))) == pages


def test_a_photo_is_turned_upright_as_the_camera_recorded():
    [(width, height)] = _pages(filetypes.to_pdf(_rotated_jpeg(), "phone.jpg"))
    assert height > width


def test_word_files_go_through_libreoffice(monkeypatch):
    seen = []

    def convert(data, ext):
        seen.append(ext)
        return _pdf(3)

    monkeypatch.setattr(ocr, "convert_office_to_pdf", convert)
    docx = _zip(["[Content_Types].xml", "word/document.xml"])
    assert len(_pages(filetypes.to_pdf(docx, "cv"))) == 3
    assert len(_pages(filetypes.to_pdf(b"{\\rtf1 hi}", "letter.rtf"))) == 3
    assert seen == [".docx", ".rtf"]


def test_text_is_set_in_pages_when_libreoffice_is_missing(monkeypatch):
    monkeypatch.setattr(ocr, "convert_office_to_pdf", lambda data, ext: b"")
    text = "\n".join(f"line {n}" for n in range(130)).encode()
    assert len(_pages(filetypes.to_pdf(text, "notes.txt"))) == 3


@pytest.mark.parametrize(
    "raw, name, words",
    [
        (b"", "x.pdf", "empty"),
        (bytes([0, 159, 146, 150]) * 30, "blob.bin", "cannot be shown"),
        (b"%PDF-1.4 broken", "x.pdf", "damaged"),
        (b"\x89PNG\r\n\x1a\n" + bytes(30), "x.png", "damaged"),
        (b"\x00\x00\x00\x18ftypheic" + bytes(16), "x.heic", ""),
    ],
    ids=_short,
)
def test_what_cannot_be_shown_says_why(raw, name, words):
    with pytest.raises(file_types.PreviewError) as exc:
        filetypes.to_pdf(raw, name)
    assert words in str(exc.value)


def test_a_spreadsheet_libreoffice_cannot_open_says_so(monkeypatch):
    monkeypatch.setattr(ocr, "convert_office_to_pdf", lambda data, ext: b"")
    with pytest.raises(file_types.PreviewError, match="spreadsheet"):
        filetypes.to_pdf(_zip(["xl/workbook.xml"]), "marks.xlsx")


def test_a_password_protected_pdf_says_so():
    doc = fitz.open()
    doc.new_page()
    locked = doc.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")
    doc.close()
    with pytest.raises(file_types.PreviewError, match="password"):
        filetypes.to_pdf(locked, "locked.pdf")


def test_the_old_helper_keeps_returning_the_bytes_it_cannot_convert():
    blob = bytes([0, 159, 146, 150]) * 30
    assert engine._to_pdf_bytes("blob.bin", blob) == blob
    assert len(_pages(engine._to_pdf_bytes("x.gif", _image("GIF")))) == 1


@pytest.mark.parametrize(
    "raw, name, kinds",
    [
        (_image("PNG"), "photo.png", ["image/png"]),
        (_image("JPEG"), "no-extension", ["image/jpeg"]),
        (_image("GIF"), "x.gif", ["image/jpeg"]),
        (_tiff(2), "scan.tif", ["image/jpeg", "image/jpeg"]),
        (_pdf(4), "named.png", ["image/jpeg"] * 3),
    ],
    ids=_short,
)
def test_the_ai_check_reads_every_kind_of_file(raw, name, kinds):
    _, parts = engine._render_file_to_vision_parts(name, raw)
    assert [p["image_url"]["url"].split(";")[0].removeprefix("data:") for p in parts] == kinds


def test_the_ai_check_skips_a_file_it_cannot_read():
    assert engine._render_file_to_vision_parts("blob.bin", bytes([0, 159, 146, 150]) * 30) == ("", [])


def test_mime_type_comes_from_the_bytes_first():
    assert engine._guess_mime_type("photo.pdf", "application/pdf", _image("PNG")) == "image/png"
    assert engine._guess_mime_type("x.pdf", "") == "application/pdf"


def test_extensions_for_stored_names():
    assert file_types.extension_for("application/pdf") == ".pdf"
    assert file_types.extension_for("image/jpeg") == ".jpg"
    assert file_types.extension_for("application/octet-stream") == ""


@pytest.mark.skipif(not ocr._find_soffice(), reason="LibreOffice is not installed here")
def test_a_real_word_file_converts():
    pytest.importorskip("docx")
    import docx

    document = docx.Document()
    document.add_paragraph("Curriculum vitae")
    buf = io.BytesIO()
    document.save(buf)
    assert _pages(filetypes.to_pdf(buf.getvalue(), "cv.docx"))
