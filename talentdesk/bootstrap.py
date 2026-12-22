from talentdesk.adapters.outbound import hr, malware_scan, speech
from talentdesk.adapters.outbound.documents import advert, conversion, office_preview, pdf
from talentdesk.adapters.outbound.ocr import document_text
from talentdesk.adapters.outbound.postgres import (
    account_store,
    applicant_store,
    audit_store,
    database,
    general_hiring_store,
    local_hiring_store,
    onboarding_store,
    retention_store,
    task_queue_store,
    team_store,
)
from talentdesk.adapters.outbound.postgres.chat_store import PostgresChatStore
from talentdesk.adapters.outbound.providers import llm_provider
from talentdesk.adapters.outbound.storage import files
from talentdesk.application import general_hiring, retention, tasks
from talentdesk.application.ports import audit, chat_store, documents, llm, ocr, persistence, scanning, storage
from talentdesk.application.ports import hr as hr_port
from talentdesk.application.ports import speech as speech_port


def wire() -> None:
    persistence.database.bind(database)
    persistence.general_hiring_store.bind(general_hiring_store)
    persistence.local_hiring_store.bind(local_hiring_store)
    persistence.team_store.bind(team_store)
    persistence.account_store.bind(account_store)
    persistence.onboarding_store.bind(onboarding_store)
    persistence.applicant_store.bind(applicant_store)
    audit.audit_log.bind(audit_store)
    persistence.task_queue.bind(task_queue_store)
    persistence.retention_store.bind(retention_store)
    general_hiring.register_tasks()
    tasks.register(retention.TASK, retention.run, max_attempts=3, lease_seconds=1800)
    chat_store.conversations.bind(factory=PostgresChatStore)
    storage.files.bind(files)
    documents.pdf_reader.bind(pdf)
    documents.conversion.bind(conversion)
    documents.office_preview.bind(office_preview)
    documents.advert.bind(advert)
    ocr.document_text.bind(document_text)
    scanning.malware_scan.bind(malware_scan)
    speech_port.speech.bind(speech)
    hr_port.hr.bind(hr)
    llm.llm.bind(factory=llm_provider)
