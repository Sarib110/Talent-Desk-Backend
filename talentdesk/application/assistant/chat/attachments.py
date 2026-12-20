from __future__ import annotations

import io
import logging
from typing import Optional

from talentdesk.application.ports.documents import conversion
from talentdesk.application.ports.ocr import document_text
from talentdesk.application.ports.scanning import malware_scan

logger = logging.getLogger(__name__)

MAX_BYTES = 30 * 1024 * 1024
MAX_CHARS = 400_000
CONTENT_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
}
_SCANNED_PDF_CHARS = 50


class AttachmentError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def file_kind(filename: str) -> str:
    kind = filename.rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    if kind not in CONTENT_TYPES:
        raise AttachmentError("Attach a PDF, Word (.docx) or text file.")
    return kind


def check_size(content: bytes) -> None:
    if not content:
        raise AttachmentError("The file is empty.")
    if len(content) > MAX_BYTES:
        raise AttachmentError(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.", status_code=413)


def _pdf_pages(content: bytes) -> list[tuple[int, str]]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    pages = [(number, (page.extract_text() or "").strip()) for number, page in enumerate(reader.pages, start=1)]
    if sum(len(text) for _, text in pages) >= _SCANNED_PDF_CHARS:
        return pages
    try:
        scanned = document_text.document_ai_ocr_chunked_with_pages(content, "application/pdf")
    except Exception as exc:
        logger.warning("OCR of a scanned attachment failed: %s", exc)
        scanned = []
    return [(number, text.strip()) for number, text in scanned] or pages


def extract_text(content: bytes, filename: str) -> tuple[str, int]:
    kind = file_kind(filename)
    try:
        if kind == "pdf":
            pages = _pdf_pages(content)
            text = "\n\n".join(f"[Page {number}]\n{page}" for number, page in pages if page)
            return text[:MAX_CHARS], len(pages)
        if kind == "docx":
            return conversion.docx_text(content)[:MAX_CHARS], 0
        return content.decode("utf-8", errors="replace")[:MAX_CHARS], 0
    except AttachmentError:
        raise
    except Exception as exc:
        logger.warning("could not read %s: %s", filename, exc)
        raise AttachmentError("The file could not be read.") from exc


def scan(
    agent: str, bucket: Optional[str], storage_key: str, content: bytes, content_type: str
) -> tuple[str, Optional[str]]:

    if not malware_scan.is_scanning_enabled(agent):
        return "NOT_SCANNED", None
    if not bucket or not malware_scan.upload_for_scan(bucket, storage_key, content, content_type):
        raise AttachmentError("Malware scanning is not configured, so the file cannot be accepted.", status_code=503)
    uri = f"gs://{bucket}/{storage_key}"
    verdict = malware_scan.wait_for_verdict_for_uri(uri, label=storage_key)
    if not verdict.is_clean:
        raise AttachmentError(malware_scan.rejection_detail(verdict, storage_key.rsplit("/", 1)[-1]), status_code=422)
    return verdict.status, uri
