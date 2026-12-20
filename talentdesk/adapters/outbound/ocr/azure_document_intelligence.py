from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import List, Optional

from talentdesk.adapters.outbound.ocr.document_ai import env_int, pdf_chunks

logger = logging.getLogger(__name__)

_ANALYZE_RATE_LOCK = threading.Lock()
_ANALYZE_STARTS: deque[float] = deque()
_ANALYZE_SEMAPHORE_LOCK = threading.Lock()
_ANALYZE_SEMAPHORE: threading.BoundedSemaphore | None = None
_ANALYZE_SEMAPHORE_LIMIT: int | None = None

try:
    from azure.ai.documentintelligence import DocumentIntelligenceClient
    from azure.ai.documentintelligence.models import AnalyzeDocumentRequest
    from azure.core.credentials import AzureKeyCredential
except Exception:  # pragma: no cover - optional until deps installed
    DocumentIntelligenceClient = None
    AnalyzeDocumentRequest = None
    AzureKeyCredential = None


def _endpoint() -> str:
    return (
        (os.getenv("AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT") or os.getenv("AZURE_FORM_RECOGNIZER_ENDPOINT") or "")
        .strip()
        .rstrip("/")
    )


def _key() -> str:
    return (os.getenv("AZURE_DOCUMENT_INTELLIGENCE_KEY") or os.getenv("AZURE_FORM_RECOGNIZER_KEY") or "").strip()


def _model_id() -> str:
    return (os.getenv("AZURE_DOCUMENT_INTELLIGENCE_MODEL") or "prebuilt-read").strip()


def _poll_timeout_sec() -> int:
    return env_int("AZURE_OCR_POLL_TIMEOUT_SEC", 300, minimum=60, maximum=3600)


def _chunk_timeout_sec() -> int:
    return env_int("AZURE_OCR_CHUNK_TIMEOUT_SEC", 360, minimum=60, maximum=3600)


def _http_read_timeout_sec() -> int:
    return env_int("AZURE_OCR_HTTP_READ_TIMEOUT_SEC", 60, minimum=10, maximum=600)


def _analyze_tps_limit() -> int:
    return env_int("AZURE_OCR_ANALYZE_TPS", 12, minimum=1, maximum=120)


def _analyze_semaphore() -> threading.BoundedSemaphore:
    global _ANALYZE_SEMAPHORE, _ANALYZE_SEMAPHORE_LIMIT
    limit = env_int("AZURE_OCR_MAX_CONCURRENCY", 12, minimum=1, maximum=120)
    with _ANALYZE_SEMAPHORE_LOCK:
        if _ANALYZE_SEMAPHORE is None or _ANALYZE_SEMAPHORE_LIMIT != limit:
            _ANALYZE_SEMAPHORE = threading.BoundedSemaphore(limit)
            _ANALYZE_SEMAPHORE_LIMIT = limit
        return _ANALYZE_SEMAPHORE


def _wait_for_analyze_slot() -> None:
    while True:
        limit = _analyze_tps_limit()
        with _ANALYZE_RATE_LOCK:
            now = time.monotonic()
            while _ANALYZE_STARTS and now - _ANALYZE_STARTS[0] >= 1:
                _ANALYZE_STARTS.popleft()
            if len(_ANALYZE_STARTS) < limit:
                _ANALYZE_STARTS.append(now)
                return
            sleep_for = 1 - (now - _ANALYZE_STARTS[0])
        time.sleep(max(0.01, sleep_for))


def _poller_result(poller, timeout_sec: int | None = None):
    return poller.result(timeout=timeout_sec or _poll_timeout_sec())


def _begin_analyze_document(client, model_id: str, file_content: bytes):
    timeout_kwargs = {
        "connection_timeout": 10,
        "read_timeout": _http_read_timeout_sec(),
    }
    try:
        return client.begin_analyze_document(
            model_id,
            AnalyzeDocumentRequest(bytes_source=file_content),
            **timeout_kwargs,
        )
    except TypeError:
        try:
            return client.begin_analyze_document(
                model_id,
                body=file_content,
                **timeout_kwargs,
            )
        except TypeError:
            try:
                return client.begin_analyze_document(
                    model_id,
                    AnalyzeDocumentRequest(bytes_source=file_content),
                )
            except TypeError:
                return client.begin_analyze_document(model_id, body=file_content)


class AzureOCRProvider:
    def _client(self):
        if DocumentIntelligenceClient is None or AzureKeyCredential is None:
            raise RuntimeError(
                "azure-ai-documentintelligence is not installed. Run: uv add azure-ai-documentintelligence"
            )
        endpoint = _endpoint()
        key = _key()
        if not endpoint or not key:
            raise RuntimeError(
                "CLOUD_PROVIDER=azure requires AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT and AZURE_DOCUMENT_INTELLIGENCE_KEY"
            )
        return DocumentIntelligenceClient(endpoint, AzureKeyCredential(key))

    def _analyze_bytes(self, file_content: bytes, *, timeout_sec: int | None = None) -> List[str]:
        timeout = timeout_sec or _chunk_timeout_sec()
        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(self._analyze_bytes_inner, file_content, timeout)
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError:
            logger.error("Azure Document Intelligence OCR timed out after %ss", timeout)
            return []
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _analyze_bytes_inner(self, file_content: bytes, poll_timeout_sec: int | None = None) -> List[str]:
        client = self._client()
        model_id = _model_id()
        try:
            with _analyze_semaphore():
                _wait_for_analyze_slot()
                poller = _begin_analyze_document(client, model_id, file_content)
                result = _poller_result(poller, poll_timeout_sec)
        except Exception as exc:
            logger.error("Azure Document Intelligence OCR failed: %s", exc)
            return []

        pages: List[str] = []
        for page in getattr(result, "pages", None) or []:
            lines = getattr(page, "lines", None) or []
            page_text = "\n".join(
                (getattr(line, "content", None) or "").strip()
                for line in lines
                if (getattr(line, "content", None) or "").strip()
            )
            pages.append(page_text)
        if pages:
            return pages
        content = (getattr(result, "content", None) or "").strip()
        return [content] if content else []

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
        failed_pages: Optional[List[int]] = None,
        page_range: tuple[int, int] | None = None,
    ) -> Optional[str]:
        chunk_timeout = chunk_timeout_sec or _chunk_timeout_sec()
        if mime_type != "application/pdf" and file_content[:4] != b"%PDF":
            pages = self._analyze_bytes(file_content, timeout_sec=chunk_timeout)
            if not pages:
                return None
            return "\x0c".join(pages)

        max_pages = max_pages_per_chunk or env_int("DOCAI_MAX_PAGES", 15, minimum=1, maximum=30)
        chunks = pdf_chunks(file_content, max_pages, page_range)
        workers = chunk_workers or env_int("DOCAI_CHUNK_CONCURRENCY", 8)
        all_pages = self._process_chunks_parallel(
            chunks,
            workers,
            chunk_timeout_sec=chunk_timeout,
            document_timeout_sec=document_timeout_sec,
            failed_pages=failed_pages,
        )
        if not any(p.strip() for p in all_pages):
            return None
        return "\x0c".join(all_pages)

    @staticmethod
    def _chunk_page_count(chunk: bytes) -> int:
        try:
            import io

            from pypdf import PdfReader

            return len(PdfReader(io.BytesIO(chunk)).pages)
        except Exception:
            return 0

    def _place(
        self, by_index: dict[int, List[str]], chunks: list[bytes], failed_pages: Optional[List[int]]
    ) -> List[str]:
        pages: List[str] = []
        for index, chunk in enumerate(chunks):
            got = by_index.get(index) or []
            expected = self._chunk_page_count(chunk) if (len(chunks) > 1 or not got) else len(got)
            if len(got) < expected:
                first_missing = len(pages) + len(got) + 1
                missing = list(range(first_missing, len(pages) + expected + 1))
                if failed_pages is not None:
                    failed_pages.extend(missing)
                logger.warning(
                    "Azure OCR chunk %s/%s: %s of %s page(s) read; pages %s left empty",
                    index + 1,
                    len(chunks),
                    len(got),
                    expected,
                    missing,
                )
                got = got + [""] * (expected - len(got))
            pages.extend(got)
        return pages

    def _process_chunks_parallel(
        self,
        chunks: list[bytes],
        workers: int,
        *,
        chunk_timeout_sec: int | None = None,
        document_timeout_sec: int | None = None,
        failed_pages: Optional[List[int]] = None,
    ) -> List[str]:
        if not chunks:
            return []
        if len(chunks) == 1 or workers <= 1:
            got: dict[int, List[str]] = {}
            deadline = time.monotonic() + document_timeout_sec if document_timeout_sec else None
            for idx, chunk_bytes in enumerate(chunks, start=1):
                if deadline and time.monotonic() >= deadline:
                    logger.error("Azure OCR document timed out before chunk %s/%s", idx, len(chunks))
                    break
                logger.info("Azure OCR chunk start %s/%s", idx, len(chunks))
                got[idx - 1] = self._analyze_bytes(chunk_bytes, timeout_sec=chunk_timeout_sec)
            if len(chunks) == 1 and not got.get(0):
                return []
            return self._place(got, chunks, failed_pages)

        max_workers = min(workers, len(chunks))
        logger.info(
            "Azure OCR parallel: chunks=%s workers=%s chunk_timeout=%s document_timeout=%s",
            len(chunks),
            max_workers,
            chunk_timeout_sec or _chunk_timeout_sec(),
            document_timeout_sec,
        )

        def _one(index: int, chunk: bytes) -> tuple[int, List[str]]:
            logger.info("Azure OCR chunk start %s/%s", index + 1, len(chunks))
            pages = self._analyze_bytes(chunk, timeout_sec=chunk_timeout_sec)
            logger.info("Azure OCR chunk done %s/%s pages=%s", index + 1, len(chunks), len(pages))
            return index, pages

        pool = ThreadPoolExecutor(max_workers=max_workers)
        futures = [pool.submit(_one, i, chunk) for i, chunk in enumerate(chunks)]
        by_index: dict[int, List[str]] = {}
        try:
            iterator = as_completed(futures, timeout=document_timeout_sec)
            for future in iterator:
                try:
                    index, pages = future.result()
                except Exception as exc:
                    logger.error("Azure OCR chunk failed: %s", exc)
                    continue
                if pages:
                    by_index[index] = pages
        except FutureTimeoutError:
            logger.error(
                "Azure OCR document timed out after %ss; returning partial chunks=%s/%s",
                document_timeout_sec,
                len(by_index),
                len(chunks),
            )
            for future in futures:
                future.cancel()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if len(by_index) < len(chunks):
            logger.warning("Azure OCR partial result chunks=%s/%s", len(by_index), len(chunks))
        if not by_index:
            return []
        return self._place(by_index, chunks, failed_pages)
