from __future__ import annotations

import io
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import List, Optional, Sequence

logger = logging.getLogger(__name__)


def env_int(name: str, default: int, *, minimum: int = 1, maximum: int = 32) -> int:
    try:
        value = int(os.getenv(name) or default)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


try:
    from google.api_core import retry as retries
    from google.api_core.exceptions import GoogleAPICallError, RetryError
    from google.cloud import documentai
    from pypdf import PdfReader, PdfWriter
except Exception:
    documentai = None
    GoogleAPICallError = Exception
    RetryError = Exception
    retries = None
    PdfReader = None
    PdfWriter = None

_DOCAI_CLIENT = None
_DOCAI_PROCESSOR_NAME = None
_DEFAULT_CHUNK_CONCURRENCY = 8
_DEFAULT_CHUNK_TIMEOUT_SEC = 240


def _chunk_timeout_sec() -> int:
    return env_int("DOCAI_CHUNK_TIMEOUT_SEC", _DEFAULT_CHUNK_TIMEOUT_SEC, minimum=60, maximum=1800)


def _get_docai_client():
    global _DOCAI_CLIENT, _DOCAI_PROCESSOR_NAME
    if _DOCAI_CLIENT and _DOCAI_PROCESSOR_NAME:
        return _DOCAI_CLIENT, _DOCAI_PROCESSOR_NAME

    if documentai is None:
        return None, None

    from talentdesk.adapters.outbound.gcp_auth import get_credentials

    project_id = (
        os.getenv("PROJECT_ID") or os.getenv("DOCUMENT_AI_PROJECT_ID") or os.getenv("GCP_PROJECT") or ""
    ).strip()
    location = (os.getenv("LOCATION") or os.getenv("DOCUMENT_AI_LOCATION") or "").strip()
    processor_id = (os.getenv("PROCESSOR_ID") or os.getenv("DOCUMENT_AI_PROCESSOR_ID") or "").strip()

    logger.info(
        "[docai] Initializing client: project_id=%s location=%s processor_id=%s",
        project_id or "missing",
        location or "missing",
        processor_id or "missing",
    )

    if not project_id or not location or not processor_id:
        return None, None

    try:
        credentials, _ = get_credentials()
        client_options = {"api_endpoint": f"{location}-documentai.googleapis.com"}
        client = documentai.DocumentProcessorServiceClient(
            credentials=credentials,
            client_options=client_options,
        )
        name = client.processor_path(project_id, location, processor_id)
        _DOCAI_CLIENT = client
        _DOCAI_PROCESSOR_NAME = name
        return client, name
    except Exception as exc:
        logger.error("[docai] Error initializing client: %s", exc)
        return None, None


def _extract_page_texts_from_document(document) -> List[str]:
    full_text = document.text or ""
    page_texts: List[str] = []
    for index, page in enumerate(getattr(document, "pages", []) or [], start=1):
        page_content = ""
        try:
            for block in page.blocks:
                for segment in block.layout.text_anchor.text_segments:
                    start = int(segment.start_index) if segment.start_index else 0
                    end = int(segment.end_index)
                    page_content += full_text[start:end]
        except Exception as exc:
            logger.warning("[docai] could not extract page %s content: %s", index, exc)
        page_texts.append(page_content.strip())
    return page_texts


def _docai_process_bytes(
    file_content: bytes,
    mime_type: str,
    *,
    timeout_sec: int | None = None,
) -> List[str]:
    client, name = _get_docai_client()
    if not client or not name:
        return []
    timeout = float(timeout_sec or _chunk_timeout_sec())
    try:
        raw_document = documentai.RawDocument(content=file_content, mime_type=mime_type)
        request = documentai.ProcessRequest(
            name=name,
            raw_document=raw_document,
            imageless_mode=True,
        )
        kwargs: dict = {"timeout": timeout}
        if retries is not None:
            kwargs["retry"] = retries.Retry(predicate=retries.if_transient_error, deadline=timeout)
        result = client.process_document(request=request, **kwargs)
        document = result.document
        if getattr(document, "pages", None):
            pages = _extract_page_texts_from_document(document)
            logger.info(
                "[docai] Extracted %s pages via layout (single call) | mime_type=%s",
                len(pages),
                mime_type,
            )
            return pages
        text = (document.text or "").strip()
        return [text] if text else []
    except (GoogleAPICallError, RetryError, TimeoutError) as exc:
        logger.warning("Document AI OCR error (timeout=%ss): %s", timeout, exc)
        return []
    except Exception as exc:
        logger.warning("Document AI OCR unexpected error: %s", exc)
        return []


class _LazyPdfChunks(Sequence[bytes]):
    def __init__(self, reader, total_pages: int, max_pages: int, first_page: int = 0):
        self._reader = reader
        self._starts = list(range(first_page, total_pages, max_pages))
        self._total = total_pages
        self._max = max_pages
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._starts)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        start = self._starts[index]
        writer = PdfWriter()
        buffer = io.BytesIO()
        with self._lock:
            for page_index in range(start, min(start + self._max, self._total)):
                writer.add_page(self._reader.pages[page_index])
            writer.write(buffer)
        return buffer.getvalue()


def pdf_chunks(file_content: bytes, max_pages: int, page_range: tuple[int, int] | None = None) -> Sequence[bytes]:
    whole = [] if page_range else [file_content]
    if PdfReader is None or PdfWriter is None:
        return whole
    try:
        reader = PdfReader(io.BytesIO(file_content))
        total_pages = len(reader.pages)
    except Exception as exc:
        logger.warning("[docai] PDF split failed: %s", exc)
        return whole
    first, last = page_range or (0, total_pages)
    first, last = max(0, first), min(last, total_pages)
    if not page_range and total_pages <= max_pages:
        return [file_content]
    if first >= last:
        return []
    chunks = _LazyPdfChunks(reader, last, max_pages, first_page=first)
    logger.info(
        "[docai] PDF pages %s-%s of %s, read in %s chunks of %s", first + 1, last, total_pages, len(chunks), max_pages
    )
    return chunks


class GCPOCRProvider:
    def ocr(self, file_content: bytes, mime_type: str) -> Optional[str]:
        return self.ocr_with_options(file_content, mime_type)

    def ocr_with_options(
        self,
        file_content: bytes,
        mime_type: str,
        *,
        max_pages_per_chunk: int | None = None,
        chunk_workers: int | None = None,
        chunk_timeout_sec: int | None = None,
        document_timeout_sec: int | None = None,
        page_range: tuple[int, int] | None = None,
    ) -> Optional[str]:
        if documentai is None:
            return None

        chunk_timeout = chunk_timeout_sec or _chunk_timeout_sec()
        if mime_type != "application/pdf" and file_content[:4] != b"%PDF":
            pages = _docai_process_bytes(file_content, mime_type, timeout_sec=chunk_timeout)
            if not pages:
                return None
            return "\x0c".join(pages)

        max_pages = max_pages_per_chunk or env_int("DOCAI_MAX_PAGES", 15, minimum=1, maximum=30)
        chunks = pdf_chunks(file_content, max_pages, page_range)
        workers = chunk_workers or env_int("DOCAI_CHUNK_CONCURRENCY", _DEFAULT_CHUNK_CONCURRENCY)
        all_pages = self._process_chunks_parallel(
            chunks,
            workers,
            chunk_timeout_sec=chunk_timeout,
            document_timeout_sec=document_timeout_sec,
        )
        if not all_pages:
            return None
        return "\x0c".join(all_pages)

    def _process_chunks_parallel(
        self,
        chunks: Sequence[bytes],
        workers: int,
        *,
        chunk_timeout_sec: int | None = None,
        document_timeout_sec: int | None = None,
    ) -> List[str]:
        if not chunks:
            return []

        chunk_timeout = chunk_timeout_sec or _chunk_timeout_sec()

        if len(chunks) == 1 or workers <= 1:
            pages: List[str] = []
            deadline = time.monotonic() + document_timeout_sec if document_timeout_sec else None
            for idx, chunk_bytes in enumerate(chunks, start=1):
                if deadline and time.monotonic() >= deadline:
                    logger.error("DocAI document timed out before chunk %s/%s", idx, len(chunks))
                    break
                logger.info("DocAI chunk start %s/%s", idx, len(chunks))
                part = _docai_process_bytes(chunk_bytes, "application/pdf", timeout_sec=chunk_timeout)
                if part:
                    pages.extend(part)
            return pages

        max_workers = min(workers, len(chunks))
        logger.info(
            "DocAI parallel OCR: chunks=%s workers=%s chunk_timeout=%s document_timeout=%s",
            len(chunks),
            max_workers,
            chunk_timeout,
            document_timeout_sec,
        )

        def _one(index: int) -> tuple[int, List[str]]:
            logger.info("DocAI chunk start %s/%s", index + 1, len(chunks))
            pages = _docai_process_bytes(chunks[index], "application/pdf", timeout_sec=chunk_timeout)
            logger.info("DocAI chunk done %s/%s pages=%s", index + 1, len(chunks), len(pages))
            return index, pages

        pool = ThreadPoolExecutor(max_workers=max_workers)
        futures = [pool.submit(_one, i) for i in range(len(chunks))]
        by_index: dict[int, List[str]] = {}
        try:
            iterator = as_completed(futures, timeout=document_timeout_sec)
            for future in iterator:
                try:
                    index, pages = future.result()
                except Exception as exc:
                    logger.error("DocAI chunk failed: %s", exc)
                    continue
                if pages:
                    by_index[index] = pages
        except FutureTimeoutError:
            logger.error(
                "DocAI document timed out after %ss; returning partial chunks=%s/%s",
                document_timeout_sec,
                len(by_index),
                len(chunks),
            )
            for future in futures:
                future.cancel()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        pages: List[str] = []
        for index in sorted(by_index):
            pages.extend(by_index[index])
        if pages and len(by_index) < len(chunks):
            logger.warning(
                "DocAI partial result chunks=%s/%s pages=%s",
                len(by_index),
                len(chunks),
                len(pages),
            )
        return pages
