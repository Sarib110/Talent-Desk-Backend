from __future__ import annotations

from functools import lru_cache

from talentdesk.application.ports.llm import LLMProvider
from talentdesk.application.ports.ocr import OCRProvider
from talentdesk.application.ports.storage import StorageProvider
from talentdesk.cloud import cloud_provider


@lru_cache(maxsize=1)
def llm_provider() -> LLMProvider:
    if cloud_provider() == "azure":
        from talentdesk.adapters.outbound.llm.azure_openai import AzureLLMProvider

        return AzureLLMProvider()
    from talentdesk.adapters.outbound.llm.gemini import GCPLLMProvider

    return GCPLLMProvider()


@lru_cache(maxsize=1)
def storage_provider() -> StorageProvider:
    if cloud_provider() == "azure":
        from talentdesk.adapters.outbound.storage.azure_blob import AzureStorageProvider

        return AzureStorageProvider()
    from talentdesk.adapters.outbound.storage.gcs import GCPStorageProvider

    return GCPStorageProvider()


@lru_cache(maxsize=1)
def ocr_provider() -> OCRProvider:
    if cloud_provider() == "azure":
        from talentdesk.adapters.outbound.ocr.azure_document_intelligence import AzureOCRProvider

        return AzureOCRProvider()
    from talentdesk.adapters.outbound.ocr.document_ai import GCPOCRProvider

    return GCPOCRProvider()
