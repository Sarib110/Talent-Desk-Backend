from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable

from talentdesk.application.ports.port import Port


@runtime_checkable
class OCRProvider(Protocol):
    def ocr(self, file_content: bytes, mime_type: str) -> Optional[str]: ...


document_text = Port("document text")
