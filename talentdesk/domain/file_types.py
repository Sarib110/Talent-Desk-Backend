import io
import zipfile
from dataclasses import dataclass
from pathlib import Path


class PreviewError(ValueError):
    pass


@dataclass(frozen=True)
class Kind:
    family: str
    mime: str
    ext: str


PDF = Kind("pdf", "application/pdf", ".pdf")
UNKNOWN = Kind("unknown", "application/octet-stream", "")

_EXT_KINDS = {
    ".pdf": PDF,
    ".png": Kind("image", "image/png", ".png"),
    ".jpg": Kind("image", "image/jpeg", ".jpg"),
    ".jpeg": Kind("image", "image/jpeg", ".jpg"),
    ".jfif": Kind("image", "image/jpeg", ".jpg"),
    ".gif": Kind("image", "image/gif", ".gif"),
    ".bmp": Kind("image", "image/bmp", ".bmp"),
    ".tif": Kind("image", "image/tiff", ".tif"),
    ".tiff": Kind("image", "image/tiff", ".tif"),
    ".webp": Kind("image", "image/webp", ".webp"),
    ".heic": Kind("image", "image/heic", ".heic"),
    ".heif": Kind("image", "image/heif", ".heif"),
    ".avif": Kind("image", "image/avif", ".avif"),
    ".docx": Kind("word", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    ".doc": Kind("word", "application/msword", ".doc"),
    ".odt": Kind("word", "application/vnd.oasis.opendocument.text", ".odt"),
    ".rtf": Kind("word", "application/rtf", ".rtf"),
    ".txt": Kind("text", "text/plain", ".txt"),
    ".xlsx": Kind("sheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    ".xls": Kind("sheet", "application/vnd.ms-excel", ".xls"),
    ".ods": Kind("sheet", "application/vnd.oasis.opendocument.spreadsheet", ".ods"),
    ".csv": Kind("sheet", "text/csv", ".csv"),
    ".pptx": Kind("slides", "application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
    ".ppt": Kind("slides", "application/vnd.ms-powerpoint", ".ppt"),
    ".odp": Kind("slides", "application/vnd.oasis.opendocument.presentation", ".odp"),
}
_MIME_EXT = {k.mime: k.ext for k in _EXT_KINDS.values()}

PREVIEWABLE_EXTENSIONS = frozenset(e for e, k in _EXT_KINDS.items() if k.family in ("pdf", "image", "word", "text"))
DOCUMENT_EXTENSIONS = PREVIEWABLE_EXTENSIONS | frozenset(e for e, k in _EXT_KINDS.items() if k.family == "sheet")
MODEL_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})


def _by_name(filename: str) -> Kind:
    return _EXT_KINDS.get(Path(filename or "").suffix.lower(), UNKNOWN)


def extension_for(mime: str) -> str:
    return _MIME_EXT.get((mime or "").split(";")[0].strip().lower(), "")


def _zip_kind(raw: bytes, filename: str) -> Kind:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = archive.namelist()
            if "mimetype" in names:
                declared = archive.read("mimetype").decode("ascii", "replace").strip()
                for kind in _EXT_KINDS.values():
                    if kind.mime == declared:
                        return kind
    except (zipfile.BadZipFile, KeyError, OSError, RuntimeError):
        return UNKNOWN
    if any(n.startswith("word/") for n in names):
        return _EXT_KINDS[".docx"]
    if any(n.startswith("xl/") for n in names):
        return _EXT_KINDS[".xlsx"]
    if any(n.startswith("ppt/") for n in names):
        return _EXT_KINDS[".pptx"]
    return UNKNOWN


def _looks_like_text(raw: bytes) -> bool:
    sample = raw[:4096]
    if not sample:
        return False
    if sample.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
        return True
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.start < len(sample) - 4:
            return False
    printable = sum(1 for b in sample if b >= 32 or b in (9, 10, 12, 13))
    return printable / len(sample) > 0.95


def sniff(raw: bytes, filename: str = "") -> Kind:
    if not raw:
        return UNKNOWN
    if b"%PDF-" in raw[:1024]:
        return PDF
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return _EXT_KINDS[".png"]
    if raw.startswith(b"\xff\xd8\xff"):
        return _EXT_KINDS[".jpg"]
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return _EXT_KINDS[".gif"]
    if raw[:4] in (b"II*\x00", b"MM\x00*"):
        return _EXT_KINDS[".tif"]
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return _EXT_KINDS[".webp"]
    if (
        raw.startswith(b"BM")
        and len(raw) > 26
        and int.from_bytes(raw[14:18], "little") in (12, 40, 52, 56, 64, 108, 124)
    ):
        return _EXT_KINDS[".bmp"]
    if raw[4:8] == b"ftyp":
        brand = raw[8:12]
        if brand in (b"avif", b"avis"):
            return _EXT_KINDS[".avif"]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"):
            return _EXT_KINDS[".heic"]
    if raw.startswith(b"PK\x03\x04"):
        return _zip_kind(raw, filename)
    if raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        named = _by_name(filename)
        return named if named.ext in (".doc", ".xls", ".ppt") else _EXT_KINDS[".doc"]
    if raw.lstrip()[:5] == b"{\\rtf":
        return _EXT_KINDS[".rtf"]
    if _looks_like_text(raw):
        named = _by_name(filename)
        return named if named.ext == ".csv" else _EXT_KINDS[".txt"]
    return UNKNOWN
