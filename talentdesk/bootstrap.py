from talentdesk.adapters.outbound import koc, malware_scan, speech
from talentdesk.adapters.outbound.documents import advert, conversion, office_preview, pdf
from talentdesk.adapters.outbound.ocr import document_text
from talentdesk.adapters.outbound.postgres import (
    applicant_store,
    database,
    general_hiring_store,
    local_hiring_store,
    onboarding_store,
    team_store,
)
from talentdesk.adapters.outbound.postgres.chat_store import PostgresChatStore
from talentdesk.adapters.outbound.providers import llm_provider
from talentdesk.adapters.outbound.storage import files
from talentdesk.application.ports import chat_store, documents, llm, ocr, persistence, scanning, storage
from talentdesk.application.ports import koc as koc_port
from talentdesk.application.ports import speech as speech_port


def wire() -> None:
    persistence.database.bind(database)
    persistence.general_hiring_store.bind(general_hiring_store)
    persistence.local_hiring_store.bind(local_hiring_store)
    persistence.team_store.bind(team_store)
    persistence.onboarding_store.bind(onboarding_store)
    persistence.applicant_store.bind(applicant_store)
    chat_store.conversations.bind(factory=PostgresChatStore)
    storage.files.bind(files)
    documents.pdf_reader.bind(pdf)
    documents.conversion.bind(conversion)
    documents.office_preview.bind(office_preview)
    documents.advert.bind(advert)
    ocr.document_text.bind(document_text)
    scanning.malware_scan.bind(malware_scan)
    speech_port.speech.bind(speech)
    koc_port.koc.bind(koc)
    llm.llm.bind(factory=llm_provider)
