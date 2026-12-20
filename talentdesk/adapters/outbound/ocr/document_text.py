from __future__ import annotations

from typing import Optional

from talentdesk.adapters.outbound.providers import ocr_provider

PageText = tuple[int, str]


def document_ai_ocr(file_content: bytes, mime_type: str) -> Optional[str]:
    return ocr_provider().ocr(file_content, mime_type)


def document_ai_ocr_chunked_with_pages(content: bytes, mime_type: str = "application/pdf") -> list[PageText]:
    text = document_ai_ocr(content, mime_type)
    if not text:
        return []
    pages = text.split("\x0c")
    out: list[PageText] = []
    for i, page in enumerate(pages, start=1):
        out.append((i, page or ""))
    return out
