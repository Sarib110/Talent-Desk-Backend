from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import re
import unicodedata
from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage

from talentdesk.application.ports.documents import conversion, pdf_reader
from talentdesk.application.ports.llm import language_model, model_name, response_text
from talentdesk.application.ports.persistence import database
from talentdesk.application.ports.storage import files as storage
from talentdesk.application.prompts import (
    APPLICANT_BATCH_EXTRACTION_PROMPT,
    APPLICANT_DOC_EXTRACTION_AND_EVAL_PROMPT,
    CV_EXTRACTION_SYSTEM_PROMPT,
    JOB_ANNOUNCEMENT_EXTRACTION_PROMPT,
    JOB_BILINGUAL_SYNC_PROMPT,
    prompt_version,
)
from talentdesk.config import COMPANY_NAME, OWNER_ID
from talentdesk.domain import file_types, scoring

logger = logging.getLogger("talentdesk.application.extraction")


def _to_pdf_bytes(filename: str, raw_bytes: bytes) -> bytes:
    try:
        return conversion.to_pdf(raw_bytes, filename)
    except file_types.PreviewError as exc:
        logger.info("%s is not shown as a PDF: %s", filename, exc)
        return raw_bytes


def _llm_provenance(template: str, prompt: str, pro: bool = False) -> Dict[str, Any]:
    return scoring.provenance(
        scoring.LLM, model=model_name(pro=pro), prompt=prompt, prompt_version=prompt_version(template)
    )


def _parse_json_object(raw: str) -> Optional[Dict[str, Any]]:
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return None
    try:
        obj = json.loads(match.group(0))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _extract_with_llm(full_text: str, filename: str) -> Optional[Dict[str, Any]]:
    try:
        llm = language_model()
        model = llm.chat_model(model=model_name(), temperature=0.1, response_format={"type": "json_object"})
        resp = model.invoke(
            [
                SystemMessage(content=CV_EXTRACTION_SYSTEM_PROMPT),
                HumanMessage(content=f"Filename: {filename}\n\n{full_text[:24000]}"),
            ]
        )
        parsed = _parse_json_object(response_text(resp))
        if parsed and isinstance(parsed.get("sections"), list):
            return parsed
        logger.warning("LLM CV extraction of %s gave no sections", filename)
    except Exception as exc:
        logger.warning("LLM CV extraction of %s failed: %s", filename, exc)
    return None


def _confidence(value: Any) -> Optional[int]:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return number if 0 <= number <= 100 else None


async def process_cv_upload(batch_id: str, filename: str, raw_bytes: bytes) -> Dict[str, Any]:
    pdf_bytes = await asyncio.to_thread(_to_pdf_bytes, filename, raw_bytes)
    pdf_uri = await asyncio.to_thread(
        storage.upload_bytes,
        pdf_bytes,
        f"batches/{batch_id}/{uuid4().hex[:8]}_{Path(filename).stem}.pdf",
        "application/pdf",
    )

    result = await _extract_cv(pdf_uri, pdf_bytes, filename)
    return await database.add_cv_record(batch_id=batch_id, cv_name=filename, pdf_uri=pdf_uri, **result)


async def _extract_cv(pdf_uri: str, pdf_bytes: bytes, filename: str) -> Dict[str, Any]:
    full_text, _pages_text, layout = await asyncio.to_thread(pdf_reader.extract_pdf_layout, pdf_bytes)
    extracted = await asyncio.to_thread(_extract_with_llm, full_text, filename)
    if extracted is None:
        return {
            "candidate": Path(filename).stem.replace("_", " ").strip() or filename,
            "confidence": None,
            "extracted_fields": 0,
            "total_fields": 0,
            "status": "Failed",
            "layout": layout,
            "sections": [],
        }

    sections = await asyncio.to_thread(pdf_reader.locate_cv_sections, layout, extracted.get("sections", []))
    await fill_missing_field_boxes(pdf_uri, layout, sections)
    fields = [f for s in sections for f in s.get("fields", [])]
    ok_fields = sum(1 for f in fields if f.get("status") == "ok")
    needs_review = any(f.get("status") != "ok" for f in fields)
    return {
        "candidate": extracted.get("candidate_name") or filename,
        "title": extracted.get("title") or "",
        "skills": extracted.get("skills_summary") or "",
        "confidence": _confidence(extracted.get("confidence")),
        "extracted_fields": ok_fields,
        "total_fields": len(fields),
        "status": "Needs Review" if needs_review else "Completed",
        "layout": layout,
        "sections": sections,
    }


async def rerun_failed_cvs(batch_id: str, owner_user_id: str) -> Dict[str, int]:
    failed = await database.list_failed_cvs(batch_id, owner_user_id)
    fixed = 0
    for cv in failed:
        pdf_bytes = await asyncio.to_thread(storage.download_bytes, cv["pdf_uri"]) if cv.get("pdf_uri") else None
        if not pdf_bytes:
            continue
        result = await _extract_cv(cv["pdf_uri"], pdf_bytes, cv["cv_name"])
        await database.update_cv_extraction(batch_id, cv["id"], result)
        fixed += result["status"] != "Failed"
    return {"tried": len(failed), "read": fixed}


async def highlight_cv_target(
    batch_id: str,
    cv_id: str,
    section_id: Optional[str] = None,
    field_key: Optional[str] = None,
    query: Optional[str] = None,
    page_hint: Optional[int] = None,
    owner_user_id: str = OWNER_ID,
) -> Dict[str, Any]:
    cv = await database.get_cv_review(batch_id, cv_id, owner_user_id=owner_user_id)
    if not cv:
        return {"section_id": section_id, "field_key": field_key, "page": 1, "bounding_boxes": []}

    sections = cv.get("sections") or []
    layout = cv.get("layout") or []

    if section_id:
        sec = next((s for s in sections if s.get("id") == section_id), None)
        if sec:
            if field_key:
                fld = next((f for f in sec.get("fields", []) if f.get("key") == field_key), None)
                if fld and fld.get("bounding_boxes"):
                    boxes = fld["bounding_boxes"]
                    return {
                        "section_id": section_id,
                        "field_key": field_key,
                        "page": boxes[0]["page"],
                        "bounding_boxes": boxes,
                    }
                if fld and fld.get("value") and layout:
                    boxes = pdf_reader.find_text_bounding_boxes(
                        layout, str(fld["value"]), page_hint=sec.get("page_number")
                    )
                    if boxes:
                        return {
                            "section_id": section_id,
                            "field_key": field_key,
                            "page": boxes[0]["page"],
                            "bounding_boxes": boxes,
                        }
            if sec.get("bounding_boxes"):
                boxes = sec["bounding_boxes"]
                return {
                    "section_id": section_id,
                    "field_key": field_key,
                    "page": boxes[0]["page"],
                    "bounding_boxes": boxes,
                }
            if layout:
                snippet = sec.get("source_excerpt") or " ".join(
                    str(f.get("value") or "") for f in sec.get("fields", [])
                )
                boxes = pdf_reader.find_text_bounding_boxes(
                    layout, snippet, page_hint=page_hint or sec.get("page_number")
                )
                if boxes:
                    return {
                        "section_id": section_id,
                        "field_key": field_key,
                        "page": boxes[0]["page"],
                        "bounding_boxes": boxes,
                    }

    if query and layout:
        boxes = pdf_reader.find_text_bounding_boxes(layout, query, page_hint=page_hint)
        if boxes:
            return {"section_id": section_id, "field_key": field_key, "page": boxes[0]["page"], "bounding_boxes": boxes}

    return {"section_id": section_id, "field_key": field_key, "page": page_hint or 1, "bounding_boxes": []}


def _guess_mime_type(filename: str, content_type: str = "", raw: Optional[bytes] = None) -> str:
    if raw:
        kind = file_types.sniff(raw, filename)
        if kind.family != "unknown":
            return kind.mime
    if content_type and content_type != "application/octet-stream":
        return content_type
    ext = Path(filename).suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".pdf": "application/pdf",
    }.get(ext, "application/octet-stream")


def _render_file_to_vision_parts(
    filename: str, raw_bytes: bytes, content_type: str = ""
) -> tuple[str, List[Dict[str, Any]]]:
    image_parts: List[Dict[str, Any]] = []
    text_chunks: List[str] = []
    kind = file_types.sniff(raw_bytes, filename)
    if kind.family == "unknown":
        mime = _guess_mime_type(filename, content_type, raw_bytes)
        kind = file_types.Kind(
            "image" if mime.startswith("image/") else ("pdf" if mime == "application/pdf" else "unknown"), mime, ""
        )

    if kind.mime in file_types.MODEL_IMAGE_MIMES:
        b64 = base64.b64encode(raw_bytes).decode("utf-8")
        image_parts.append({"type": "image_url", "image_url": {"url": f"data:{kind.mime};base64,{b64}"}})
        return "", image_parts
    try:
        pdf_bytes = conversion.to_pdf(raw_bytes, filename)
    except file_types.PreviewError as exc:
        logger.warning("%s could not be read: %s", filename, exc)
        return "", []
    for number, text, jpeg in conversion.page_snapshots(pdf_bytes, 3):
        if text:
            text_chunks.append(f"[PAGE {number}]\n{text}")
        b64 = base64.b64encode(jpeg).decode("utf-8")
        image_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    return "\n\n".join(text_chunks), image_parts


def _as_file_index(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _parse_date_flexible(val: Optional[str]) -> Optional[date]:
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%m/%d/%Y", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


async def extract_job_announcement_from_file(filename: str, raw_bytes: bytes, content_type: str = "") -> Dict[str, Any]:
    mime = _guess_mime_type(filename, content_type, raw_bytes)
    safe_name = Path(filename).name.replace(" ", "_")
    blob_key = f"announcements/{uuid4().hex[:10]}_{safe_name}"
    image_uri = await asyncio.to_thread(storage.upload_bytes, raw_bytes, blob_key, mime)

    extracted_text, image_parts = await asyncio.to_thread(_render_file_to_vision_parts, filename, raw_bytes, mime)

    parsed: Optional[Dict[str, Any]] = None
    try:
        llm = language_model()
        model = llm.chat_model(model=model_name(pro=True), temperature=0.05, response_format={"type": "json_object"})
        content_blocks: List[Dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"Filename: {filename}\n"
                    + (f"Extracted PDF text:\n{extracted_text[:12000]}\n" if extracted_text else "")
                    + "Carefully inspect the entire image from top to bottom. Extract EVERY single job detail, specialization, eligibility condition bullet, and required document bullet 1-to-1 without omitting or merging any bullet point, in both English and Arabic."
                ),
            },
            *image_parts,
        ]
        resp = await asyncio.to_thread(
            model.invoke,
            [
                SystemMessage(content=JOB_ANNOUNCEMENT_EXTRACTION_PROMPT),
                HumanMessage(content=content_blocks),
            ],
        )
        parsed = _parse_json_object(response_text(resp))
    except Exception as exc:
        logger.warning("Vision LLM announcement extraction failed, using fallback: %s", exc)

    if not parsed:
        stem = Path(filename).stem.replace("_", " ").replace("-", " ").strip() or "New Job Announcement"
        parsed = {
            "titleEn": stem,
            "titleAr": stem,
            "campaignTitle": stem,
            "companyName": COMPANY_NAME,
            "referenceCode": f"JOB-{uuid4().hex[:5].upper()}",
            "applicationPeriod": "Open until filled",
            "requirementTags": ["Review Extracted Details"],
            "requirements": [
                {
                    "id": "req-1",
                    "label": "Valid Civil ID (not expired)",
                    "category": "validity",
                    "rule": "valid_civil_id",
                    "required": True,
                },
            ],
            "requiredDocuments": [
                {
                    "id": "doc-1",
                    "title": "Civil ID",
                    "docType": "civil_id",
                    "description": "Valid Civil ID (not expired)",
                    "required": True,
                },
                {
                    "id": "doc-2",
                    "title": "Passport",
                    "docType": "passport",
                    "description": "Valid Passport",
                    "required": True,
                },
                {
                    "id": "doc-3",
                    "title": "Qualification Certificate",
                    "docType": "certificate",
                    "description": "Academic or professional certificate",
                    "required": True,
                },
            ],
            "extractedSummary": (
                "The AI could not read this announcement, so these are default values only. "
                "Fill in the job details, requirements and documents before creating the job."
            ),
            "extractionFailed": True,
        }

    for idx, r in enumerate(parsed.get("requirements") or []):
        if not r.get("id"):
            r["id"] = f"req-{idx + 1}"
    for idx, d in enumerate(parsed.get("requiredDocuments") or []):
        if not d.get("id"):
            d["id"] = f"doc-{idx + 1}"

    parsed["announcementImageUri"] = image_uri
    parsed["announcementMimeType"] = mime
    return parsed


async def bilingualize_job_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    source_lang = payload.get("sourceLanguage") or "en"
    data = dict(payload)

    translatable = {
        "titleEn": data.get("titleEn") or "",
        "titleAr": data.get("titleAr") or "",
        "campaignTitle": data.get("campaignTitle") or "",
        "campaignTitleAr": data.get("campaignTitleAr") or "",
        "companyName": data.get("companyName") or "",
        "companyNameAr": data.get("companyNameAr") or "",
        "applicationPeriod": data.get("applicationPeriod") or "",
        "applicationPeriodAr": data.get("applicationPeriodAr") or "",
        "requirementTags": data.get("requirementTags") or [],
        "requirementTagsAr": data.get("requirementTagsAr") or [],
        "requirements": data.get("requirements") or [],
        "requiredDocuments": data.get("requiredDocuments") or [],
        "extractedSummary": data.get("extractedSummary") or "",
        "extractedSummaryAr": data.get("extractedSummaryAr") or "",
    }

    try:
        llm = language_model()
        model = llm.chat_model(model=model_name(), temperature=0.1, response_format={"type": "json_object"})
        prompt_text = JOB_BILINGUAL_SYNC_PROMPT.format(source_language=source_lang)
        resp = await asyncio.to_thread(
            model.invoke,
            [
                SystemMessage(content=prompt_text),
                HumanMessage(content=json.dumps(translatable, ensure_ascii=False)),
            ],
        )
        synced = _parse_json_object(response_text(resp))
        if synced:
            for k in translatable:
                if k in synced and synced[k] is not None:
                    data[k] = synced[k]
    except Exception as exc:
        logger.warning("Bilingual sync LLM unavailable, using fallback copy: %s", exc)

    data["titleEn"] = (data.get("titleEn") or data.get("titleAr") or "Job Announcement").strip()
    data["titleAr"] = (data.get("titleAr") or data.get("titleEn") or "إعلان وظيفي").strip()
    data["campaignTitle"] = (data.get("campaignTitle") or data["titleEn"]).strip()
    data["campaignTitleAr"] = (data.get("campaignTitleAr") or data["titleAr"]).strip()
    data["companyName"] = (data.get("companyName") or data.get("companyNameAr") or COMPANY_NAME).strip()
    data["companyNameAr"] = (data.get("companyNameAr") or data["companyName"]).strip()
    data["applicationPeriod"] = (data.get("applicationPeriod") or data.get("applicationPeriodAr") or "Open").strip()
    data["applicationPeriodAr"] = (data.get("applicationPeriodAr") or data["applicationPeriod"]).strip()
    if not data.get("requirementTags") and data.get("requirementTagsAr"):
        data["requirementTags"] = list(data["requirementTagsAr"])
    if not data.get("requirementTagsAr") and data.get("requirementTags"):
        data["requirementTagsAr"] = list(data["requirementTags"])

    for r in data.get("requirements") or []:
        r["label"] = r.get("label") or r.get("labelAr") or r.get("rule") or ""
        r["labelAr"] = r.get("labelAr") or r["label"]
        r["rule"] = r.get("rule") or r.get("ruleAr") or ""
        r["ruleAr"] = r.get("ruleAr") or r["rule"]

    for d in data.get("requiredDocuments") or []:
        d["title"] = d.get("title") or d.get("titleAr") or "Document"
        d["titleAr"] = d.get("titleAr") or d["title"]
        d["description"] = d.get("description") or d.get("descriptionAr") or ""
        d["descriptionAr"] = d.get("descriptionAr") or d["description"]

    return data


async def scan_and_evaluate_applicant_document(
    job: Dict[str, Any],
    applicant: Dict[str, Any],
    doc_id: str,
    filename: str,
    raw_bytes: bytes,
    content_type: str = "",
    owner_user_id: str = OWNER_ID,
) -> Dict[str, Any]:
    mime = _guess_mime_type(filename, content_type, raw_bytes)
    safe_name = Path(filename).name.replace(" ", "_")
    blob_key = f"applicants/{job['id']}/{applicant['id']}/{doc_id}_{uuid4().hex[:6]}_{safe_name}"
    file_uri = await asyncio.to_thread(storage.upload_bytes, raw_bytes, blob_key, mime)

    attachments = [dict(a) for a in (applicant.get("attachments") or [])]
    target_doc = next((a for a in attachments if a.get("id") == doc_id), None)
    if not target_doc:
        target_doc = {"id": doc_id, "title": filename, "docType": "other", "subtitle": ""}
        attachments.append(target_doc)

    extracted_text, image_parts = await asyncio.to_thread(_render_file_to_vision_parts, filename, raw_bytes, mime)
    today_iso = datetime.now(timezone.utc).date().isoformat()

    job_reqs = job.get("requirements") or []
    if not job_reqs and applicant.get("requirements"):
        job_reqs = [
            {"id": r.get("id") or f"req-{i + 1}", "label": r.get("label"), "rule": r.get("label")}
            for i, r in enumerate(applicant["requirements"])
        ]

    applicant_ctx = {
        "name": applicant.get("name"),
        "civilId": applicant.get("civilId"),
        "specialization": applicant.get("specialization"),
        "institution": applicant.get("institution"),
        "gpa": applicant.get("gpa"),
        "previouslyExtractedDocs": applicant.get("extractedDocsData") or {},
        "currentAttachments": [
            {"id": a.get("id"), "title": a.get("title"), "status": a.get("status"), "aiNote": a.get("aiNote")}
            for a in attachments
        ],
    }

    parsed: Optional[Dict[str, Any]] = None
    scan_failed: Optional[str] = None
    try:
        llm = language_model()
        model = llm.chat_model(model=model_name(), temperature=0.1, response_format={"type": "json_object"})
        prompt_text = APPLICANT_DOC_EXTRACTION_AND_EVAL_PROMPT.format(
            today_date=today_iso,
            job_requirements_json=json.dumps(job_reqs, ensure_ascii=False),
            target_doc_json=json.dumps(target_doc, ensure_ascii=False),
            applicant_context_json=json.dumps(applicant_ctx, ensure_ascii=False),
        )
        content_blocks: List[Dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"Uploaded document filename: {filename}\n"
                    + (f"Extracted text:\n{extracted_text[:10000]}\n" if extracted_text else "")
                    + "Analyze the uploaded document image/pages and return the JSON verification result."
                ),
            },
            *image_parts,
        ]
        resp = await asyncio.to_thread(
            model.invoke,
            [
                SystemMessage(content=prompt_text),
                HumanMessage(content=content_blocks),
            ],
        )
        parsed = _parse_json_object(response_text(resp))
        if not parsed:
            scan_failed = "its answer could not be read"
    except Exception as exc:
        logger.warning("Vision LLM doc scan of %s failed: %s", filename, exc)
        scan_failed = exc.__class__.__name__

    if not parsed:
        scan_failed = scan_failed or "no answer"
        parsed = {
            "extractedFields": {},
            "documentCheck": {
                "status": "Needs review",
                "aiNote": (
                    f"The AI check of {filename} failed ({scan_failed}), so it has not been checked. "
                    "Check it again or review it by hand."
                ),
                "subtitle": target_doc.get("subtitle") or filename,
            },
            "evaluatedRequirements": applicant.get("requirements") or [],
            "aiMatchPercent": applicant.get("aiMatchPercent") or 0,
            "aiMatchStatus": "Matching pending documents",
            "status": "review",
            "aiSummaryText": (
                f"The AI check of {filename} failed; it has not been checked. " + (applicant.get("aiSummaryText") or "")
            ).strip(),
        }

    ext_fields = parsed.get("extractedFields") or {}
    doc_check = parsed.get("documentCheck") or {}

    expiry_str = ext_fields.get("expiryDate")
    parsed_expiry = _parse_date_flexible(expiry_str)
    today_date = datetime.now(timezone.utc).date()
    is_expired = bool(ext_fields.get("isExpired"))
    if parsed_expiry is not None:
        is_expired = parsed_expiry < today_date
        ext_fields["isExpired"] = is_expired

    doc_status = doc_check.get("status") or "Intact"
    ai_note = doc_check.get("aiNote") or f"Scanned {filename}"
    if is_expired:
        doc_status = "Needs review"
        if "expired" not in ai_note.lower():
            ai_note = f"EXPIRED ({expiry_str}) — {ai_note}"

    target_doc["status"] = "Intact" if doc_status == "Intact" else "Needs review"
    target_doc["aiNote"] = ai_note
    if doc_check.get("subtitle"):
        target_doc["subtitle"] = doc_check["subtitle"]
    target_doc["fileName"] = filename
    replaced_uri = target_doc.get("fileUri")
    target_doc["fileUri"] = file_uri
    target_doc["mimeType"] = mime
    target_doc["hasConflict"] = False
    target_doc["severity"] = "warning" if target_doc["status"] == "Needs review" else "ok"
    if scan_failed:
        target_doc["aiCheckFailed"] = True
    else:
        target_doc.pop("aiCheckFailed", None)

    extracted_docs_data = dict(applicant.get("extractedDocsData") or {})
    if scan_failed:
        extracted_docs_data.pop(doc_id, None)
    else:
        extracted_docs_data[doc_id] = {
            "fileName": filename,
            "fileUri": file_uri,
            "mimeType": mime,
            "docType": target_doc.get("docType") or "other",
            "extractedFields": ext_fields,
            "scannedAt": today_iso,
        }

    consistency = parsed.get("consistencyCheck") or {}
    has_conflict, conflicts, conflicts_by_doc = _detect_cross_document_conflicts(
        extracted_docs_data, consistency.get("conflicts") or []
    )
    if bool(consistency.get("hasConflict")):
        has_conflict = True

    for att in attachments:
        doc_c = conflicts_by_doc.get(att.get("id") or "", [])
        if doc_c:
            att["status"] = "Needs review"
            att["hasConflict"] = True
            att["severity"] = "critical"
            att["conflicts"] = doc_c
            msg = "; ".join(c.get("message") or "" for c in doc_c if c.get("message"))
            if msg and msg.lower() not in (att.get("aiNote") or "").lower():
                att["aiNote"] = f"CONFLICT: {msg}"
        if att.get("id") in extracted_docs_data:
            extracted_docs_data[att["id"]]["conflicts"] = doc_c

    name = (ext_fields.get("fullName") or applicant.get("name") or "").strip() or applicant.get("name")
    civil_id = (ext_fields.get("civilId") or "").strip() or applicant.get("civilId")
    specialization = (ext_fields.get("specialization") or "").strip() or applicant.get("specialization")
    institution = (ext_fields.get("institution") or "").strip() or applicant.get("institution")
    gpa = (ext_fields.get("gpa") or "").strip() or applicant.get("gpa")

    merged: Dict[str, Any] = {}
    for d_info in extracted_docs_data.values():
        for k, v in (d_info.get("extractedFields") or {}).items():
            if v not in (None, "", "null"):
                merged[k] = v

    left_form = [
        {"labelKey": "applicantDetail.form.fullName", "value": str(merged.get("fullName") or name)},
        {"labelKey": "applicantDetail.form.civilId", "value": str(merged.get("civilId") or civil_id)},
        {"labelKey": "applicantDetail.form.nationality", "value": str(merged.get("nationality") or "Pending")},
        {"labelKey": "applicantDetail.form.dob", "value": str(merged.get("dateOfBirth") or "Pending")},
        {"labelKey": "applicantDetail.form.civilExpiry", "value": str(merged.get("expiryDate") or "Pending")},
    ]
    right_form = [
        {
            "labelKey": "applicantDetail.form.specialization",
            "value": str(merged.get("specialization") or specialization),
        },
        {"labelKey": "applicantDetail.form.institution", "value": str(merged.get("institution") or institution)},
        {"labelKey": "applicantDetail.form.gpa", "value": str(merged.get("gpa") or gpa)},
        {"labelKey": "applicantDetail.form.graduationYear", "value": str(merged.get("graduationYear") or "Pending")},
        {"labelKey": "applicantDetail.form.passportNo", "value": str(merged.get("passportNumber") or "Pending")},
    ]

    slots = [
        "ok" if a.get("status") == "Intact" else ("warn" if a.get("status") == "Needs review" else "missing")
        for a in attachments
    ]
    intact_count = sum(1 for a in attachments if a.get("status") == "Intact")
    review_count = sum(1 for a in attachments if a.get("status") == "Needs review")
    missing_count = sum(1 for a in attachments if a.get("status") == "Missing")
    attached_count = intact_count + review_count
    total_attachments = len(attachments)

    evaluated_reqs = [
        r
        for r in (parsed.get("evaluatedRequirements") or applicant.get("requirements") or [])
        if r.get("id") != "__identity_consistency__"
    ]
    for r in evaluated_reqs:
        if not r.get("severity"):
            r["severity"] = "ok" if r.get("passed") else ("warning" if missing_count > 0 else "critical")

    consistency_sev = "critical" if has_conflict else "ok"
    consistency_val = (
        (conflicts[0].get("message") if conflicts else "Internal conflict detected across uploaded documents")
        if has_conflict
        else (consistency.get("summary") or "All uploaded documents match Civil ID identity")
    )
    evaluated_reqs.append(
        {
            "id": "__identity_consistency__",
            "label": "Cross-Document Identity & Consistency Check",
            "value": consistency_val,
            "passed": not has_conflict,
            "severity": consistency_sev,
        }
    )

    match_pct = scoring.match_percent(evaluated_reqs)
    match_status = parsed.get("aiMatchStatus") or "Matching pending documents"
    app_status = parsed.get("status") or "review"
    summary_text = parsed.get("aiSummaryText") or f"Scanned {filename}."

    any_job_req_failed = any(not r.get("passed") for r in evaluated_reqs if r.get("id") != "__identity_consistency__")
    if has_conflict or is_expired or review_count > 0:
        app_status = "review"
        match_status = "Matching pending documents"
        if has_conflict and "conflict" not in summary_text.lower():
            summary_text = f"Internal identity conflict detected: {consistency_val} " + summary_text
    elif missing_count > 0:
        app_status = "review"
        match_status = "Matching pending documents"
    elif any_job_req_failed:
        app_status = "not_matching"
        match_status = "Not matching"
    else:
        app_status = "matching"
        match_status = "Matching"

    updated_app = await database.update_applicant_after_doc_scan(
        job["id"],
        applicant["id"],
        name=name,
        civil_id=civil_id,
        specialization=specialization,
        institution=institution,
        gpa=gpa,
        attachment_slots=slots,
        attached_count=attached_count,
        total_attachments=total_attachments,
        intact_count=intact_count,
        review_count=review_count,
        missing_count=missing_count,
        ai_match_percent=match_pct,
        ai_match_status=match_status,
        status=app_status,
        ai_summary_text=summary_text,
        requirements=evaluated_reqs,
        attachments=attachments,
        left_form_fields=left_form,
        right_form_fields=right_form,
        extracted_docs_data=extracted_docs_data,
        ai_provenance=(
            _llm_provenance(APPLICANT_DOC_EXTRACTION_AND_EVAL_PROMPT, "applicant_document_check")
            if not scan_failed
            else applicant.get("aiProvenance")
        ),
        owner_user_id=owner_user_id,
    )
    if updated_app and replaced_uri and replaced_uri != file_uri:
        refs = (
            attachments
            + list(applicant.get("extraAttachments") or [])
            + [v for v in extracted_docs_data.values() if isinstance(v, dict)]
        )
        if not any(r.get("fileUri") == replaced_uri for r in refs):
            await asyncio.to_thread(storage.delete_uri, replaced_uri)
            forget_cached_locations(replaced_uri)
    return updated_app or applicant


async def create_applicant_from_files(
    job: Dict[str, Any],
    files_data: List[tuple[str, bytes, str]],
) -> Optional[Dict[str, Any]]:
    app_id = f"app-{uuid4().hex[:8]}"
    today_date = datetime.now(timezone.utc).date()
    today_iso = today_date.isoformat()

    stored_files: List[Dict[str, Any]] = []
    file_blocks: List[Dict[str, Any]] = []

    for idx, (filename, raw_bytes, content_type) in enumerate(files_data):
        mime = _guess_mime_type(filename, content_type, raw_bytes)
        safe_name = Path(filename).name.replace(" ", "_")
        blob_key = f"applicants/{job['id']}/{app_id}/{idx}_{uuid4().hex[:6]}_{safe_name}"
        file_uri = await asyncio.to_thread(storage.upload_bytes, raw_bytes, blob_key, mime)
        extracted_text, image_parts = await asyncio.to_thread(_render_file_to_vision_parts, filename, raw_bytes, mime)
        stored_files.append(
            {
                "index": idx,
                "filename": filename,
                "mimeType": mime,
                "fileUri": file_uri,
            }
        )
        header = f"=== File [{idx}]: {filename} — {len(image_parts)} image(s) of this file follow; uploadedFileIndex for this file is {idx} ==="
        file_blocks.append(
            {"type": "text", "text": header + (f"\nText layer:\n{extracted_text[:6000]}" if extracted_text else "")}
        )
        file_blocks.extend(image_parts)
        file_blocks.append({"type": "text", "text": f"=== End of File [{idx}] ==="})

    job_reqs = job.get("requirements") or []
    job_docs = job.get("requiredDocuments") or []
    if not job_docs:
        job_docs = [
            {
                "id": "doc-1",
                "title": "Civil ID",
                "titleAr": "البطاقة المدنية",
                "docType": "civil_id",
                "description": "Valid Civil ID (not expired)",
                "required": True,
            },
            {
                "id": "doc-2",
                "title": "Passport",
                "titleAr": "جواز السفر",
                "docType": "passport",
                "description": "Valid Passport",
                "required": True,
            },
            {
                "id": "doc-3",
                "title": "Qualification Certificate",
                "titleAr": "الشهادة الدراسية",
                "docType": "certificate",
                "description": "Academic degree certificate",
                "required": True,
            },
        ]

    parsed: Optional[Dict[str, Any]] = None
    read_failed: Optional[str] = None
    try:
        llm = language_model()
        model = llm.chat_model(model=model_name(pro=True), temperature=0.05, response_format={"type": "json_object"})
        prompt_text = APPLICANT_BATCH_EXTRACTION_PROMPT.format(
            today_date=today_iso,
            job_requirements_json=json.dumps(job_reqs, ensure_ascii=False),
            required_documents_json=json.dumps(job_docs, ensure_ascii=False),
            uploaded_files_list_json=json.dumps(
                [{"index": f["index"], "filename": f["filename"]} for f in stored_files],
                ensure_ascii=False,
            ),
        )
        content_blocks: List[Dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    "Inspect all uploaded applicant documents below, extract the applicant's profile, map each file to its required document slot, verify expiries and cross-document identity consistency, and evaluate all job requirements.\n"
                    "Every file is introduced by a '=== File [N] ===' line; the images after it belong to that file only, until '=== End of File [N] ==='. "
                    "Use exactly that N as uploadedFileIndex, and take each slot's extractedFields only from that file's own images/text."
                ),
            },
            *file_blocks,
        ]
        resp = await asyncio.to_thread(
            model.invoke,
            [
                SystemMessage(content=prompt_text),
                HumanMessage(content=content_blocks),
            ],
        )
        raw_reply = response_text(resp)
        parsed = _parse_json_object(raw_reply)
        if not parsed:
            read_failed = "its answer could not be read"
            logger.warning(
                "Batch applicant extraction: unparseable reply (%d chars): %.500s", len(raw_reply or ""), raw_reply
            )
    except Exception as exc:
        logger.warning("Batch applicant extraction failed: %s", exc)
        read_failed = exc.__class__.__name__

    if not parsed:
        read_failed = read_failed or "no answer"
        first_name = (
            Path(stored_files[0]["filename"]).stem.replace("_", " ").strip() if stored_files else "New Applicant"
        )
        parsed = {
            "profile": {
                "name": first_name,
                "civilId": "Pending Civil ID",
                "specialization": "Pending",
                "institution": "Pending",
                "gpa": "N/A",
            },
            "slotResults": [],
            "consistencyCheck": {
                "hasConflict": False,
                "conflicts": [],
                "summary": "Not checked: the AI could not read the uploaded files.",
            },
            "evaluatedRequirements": [
                {
                    "id": r.get("id") or f"req-{i + 1}",
                    "label": r.get("label") or "",
                    "labelAr": r.get("labelAr") or "",
                    "value": "Pending manual review",
                    "passed": False,
                    "severity": "warning",
                }
                for i, r in enumerate(job_reqs)
            ],
            "aiMatchPercent": 0,
            "aiMatchStatus": "Matching pending documents",
            "status": "review",
            "aiSummaryText": (
                f"The AI could not read the uploaded files ({read_failed}). They are saved as additional documents, "
                "but nothing has been checked: upload each one to its document slot to check it."
            ),
        }

    prof = parsed.get("profile") or {}
    slot_map = {str(s.get("docId")): s for s in (parsed.get("slotResults") or []) if s.get("docId")}
    attachments: List[Dict[str, Any]] = []
    extra_attachments: List[Dict[str, Any]] = []
    extracted_docs_data: Dict[str, Any] = {}
    claimed_indices: set[int] = set()
    any_expired = False

    for i, d in enumerate(job_docs):
        doc_id = d.get("id") or f"doc-{i + 1}"
        sr = slot_map.get(doc_id)
        file_idx = _as_file_index(sr.get("uploadedFileIndex")) if sr else None
        att_row: Dict[str, Any] = {
            "id": doc_id,
            "title": d.get("title") or "Required Document",
            "titleAr": d.get("titleAr") or d.get("title") or "مستند مطلوب",
            "subtitle": (sr.get("subtitle") if sr else None) or d.get("description") or "",
            "subtitleAr": d.get("descriptionAr") or d.get("description") or "",
            "docType": d.get("docType") or "other",
            "aiNote": (sr.get("aiNote") if sr else None) or "Awaiting document upload",
            "status": "Missing",
            "hasConflict": False,
            "severity": "warning",
        }
        if isinstance(file_idx, int) and 0 <= file_idx < len(stored_files):
            claimed_indices.add(file_idx)
            sf = stored_files[file_idx]
            ext_f = (sr.get("extractedFields") if sr else None) or {}
            exp_str = (sr.get("expiryDate") if sr else None) or ext_f.get("expiryDate")
            parsed_exp = _parse_date_flexible(exp_str)
            is_exp = bool(sr.get("isExpired") if sr else False) or bool(ext_f.get("isExpired"))
            if parsed_exp is not None:
                is_exp = parsed_exp < today_date
            if is_exp:
                any_expired = True
            doc_status = "Needs review" if is_exp else ((sr.get("status") if sr else None) or "Intact")
            if doc_status not in ("Intact", "Needs review"):
                doc_status = "Intact"
            ai_note = att_row["aiNote"]
            if is_exp and "expired" not in ai_note.lower():
                ai_note = f"EXPIRED ({exp_str}) — {ai_note}"
            att_row["status"] = doc_status
            att_row["aiNote"] = ai_note
            att_row["fileName"] = sf["filename"]
            att_row["fileUri"] = sf["fileUri"]
            att_row["mimeType"] = sf["mimeType"]
            att_row["severity"] = "warning" if doc_status == "Needs review" else "ok"
            extracted_docs_data[doc_id] = {
                "fileName": sf["filename"],
                "fileUri": sf["fileUri"],
                "mimeType": sf["mimeType"],
                "docType": att_row["docType"],
                "extractedFields": ext_f,
                "scannedAt": today_iso,
            }
        attachments.append(att_row)

    extra_by_idx: Dict[int, Dict[str, Any]] = {}
    for ed in parsed.get("extraDocuments") or []:
        f_idx = _as_file_index(ed.get("uploadedFileIndex"))
        if isinstance(f_idx, int) and 0 <= f_idx < len(stored_files) and f_idx not in claimed_indices:
            extra_by_idx[f_idx] = ed

    for f_idx, sf in enumerate(stored_files):
        if f_idx in claimed_indices:
            continue
        ed = extra_by_idx.get(f_idx) or {}
        extra_id = f"extra-{f_idx + 1}"
        ext_f = ed.get("extractedFields") or {}
        exp_str = ed.get("expiryDate") or ext_f.get("expiryDate")
        parsed_exp = _parse_date_flexible(exp_str)
        is_exp = bool(ed.get("isExpired")) or bool(ext_f.get("isExpired"))
        if parsed_exp is not None:
            is_exp = parsed_exp < today_date
        if is_exp:
            any_expired = True
        doc_status = "Needs review" if is_exp else (ed.get("status") or "Intact")
        if doc_status not in ("Intact", "Needs review"):
            doc_status = "Intact"
        ai_note = ed.get("aiNote") or "Classified as additional document (not required by this job)."
        if not ed:
            doc_status = "Needs review"
            ai_note = (
                f"Not checked: the AI could not read the uploaded files ({read_failed})."
                if read_failed
                else "Not checked: the AI did not classify this file."
            ) + " Upload it to its document slot to check it, or review it by hand."
        if is_exp and "expired" not in ai_note.lower():
            ai_note = f"EXPIRED ({exp_str}) — {ai_note}"
        extra_row = {
            "id": extra_id,
            "title": ed.get("classifiedTitle") or Path(sf["filename"]).stem.replace("_", " "),
            "titleAr": ed.get("classifiedTitleAr")
            or ed.get("classifiedTitle")
            or Path(sf["filename"]).stem.replace("_", " "),
            "subtitle": "Not required for this job",
            "subtitleAr": "غير مطلوب لهذه الوظيفة",
            "docType": ed.get("classifiedType") or "other",
            "aiNote": ai_note,
            "status": doc_status,
            "fileName": sf["filename"],
            "fileUri": sf["fileUri"],
            "mimeType": sf["mimeType"],
            "hasConflict": False,
            "severity": "warning" if doc_status == "Needs review" else "ok",
        }
        if not ed:
            extra_row["aiCheckFailed"] = True
        extra_attachments.append(extra_row)
        if ed:
            extracted_docs_data[extra_id] = {
                "fileName": sf["filename"],
                "fileUri": sf["fileUri"],
                "mimeType": sf["mimeType"],
                "docType": extra_row["docType"],
                "extractedFields": ext_f,
                "scannedAt": today_iso,
            }

    def _who(f: Dict[str, Any]) -> str:
        cid = _digits(f.get("civilId"))
        return (
            f"name={f.get('fullName')!r} en={f.get('fullNameEn')!r} civil=***{cid[-4:]}"
            if cid
            else f"name={f.get('fullName')!r} en={f.get('fullNameEn')!r}"
        )

    logger.info(
        "applicant %s files=%s slots=%s extras=%s",
        app_id,
        [(sf["index"], sf["filename"]) for sf in stored_files],
        [
            (
                a["id"],
                a["status"],
                a.get("fileName"),
                _who((extracted_docs_data.get(a["id"]) or {}).get("extractedFields") or {}),
            )
            for a in attachments
        ],
        [
            (
                e["id"],
                e["docType"],
                e.get("fileName"),
                _who((extracted_docs_data.get(e["id"]) or {}).get("extractedFields") or {}),
            )
            for e in extra_attachments
        ],
    )

    consistency = parsed.get("consistencyCheck") or {}
    has_conflict, conflicts, conflicts_by_doc = _detect_cross_document_conflicts(
        extracted_docs_data, consistency.get("conflicts") or []
    )
    if bool(consistency.get("hasConflict")):
        has_conflict = True

    for att in attachments + extra_attachments:
        doc_c = conflicts_by_doc.get(att.get("id") or "", [])
        if doc_c:
            att["status"] = "Needs review"
            att["hasConflict"] = True
            att["severity"] = "critical"
            att["conflicts"] = doc_c
            msg = "; ".join(c.get("message") or "" for c in doc_c if c.get("message"))
            if msg and msg.lower() not in (att.get("aiNote") or "").lower():
                att["aiNote"] = f"CONFLICT: {msg}"
        if att.get("id") in extracted_docs_data:
            extracted_docs_data[att["id"]]["conflicts"] = doc_c

    extracted_docs_data["__hardcodedChecks"] = _build_hardcoded_checks(
        attachments + extra_attachments, extracted_docs_data, conflicts
    )

    slots = [
        "ok" if a["status"] == "Intact" else ("warn" if a["status"] == "Needs review" else "missing")
        for a in attachments
    ]
    intact_count = sum(1 for a in attachments if a["status"] == "Intact")
    review_count = sum(1 for a in attachments if a["status"] == "Needs review")
    missing_count = sum(1 for a in attachments if a["status"] == "Missing")
    attached_count = intact_count + review_count

    evaluated_reqs = [
        r for r in (parsed.get("evaluatedRequirements") or []) if r.get("id") != "__identity_consistency__"
    ]
    for r in evaluated_reqs:
        if not r.get("severity"):
            r["severity"] = "ok" if r.get("passed") else ("warning" if missing_count > 0 else "critical")

    consistency_val = (
        (conflicts[0].get("message") if conflicts else "Internal conflict detected across uploaded documents")
        if has_conflict
        else (consistency.get("summary") or "All uploaded documents match Civil ID identity")
    )
    evaluated_reqs.append(
        {
            "id": "__identity_consistency__",
            "label": "Cross-Document Identity & Consistency Check",
            "labelAr": "فحص تطابق الهوية والاتساق بين المستندات",
            "value": consistency_val,
            "passed": not has_conflict and not read_failed,
            "severity": "critical" if has_conflict else ("warning" if read_failed else "ok"),
        }
    )

    any_job_req_failed = any(not r.get("passed") for r in evaluated_reqs if r.get("id") != "__identity_consistency__")
    if has_conflict or any_expired or review_count > 0 or missing_count > 0:
        app_status = "review"
        match_status = "Matching pending documents"
    elif any_job_req_failed:
        app_status = "not_matching"
        match_status = "Not matching"
    else:
        app_status = "matching"
        match_status = "Matching"

    name = str(prof.get("name") or "").strip() or (
        Path(stored_files[0]["filename"]).stem.replace("_", " ") if stored_files else "New Applicant"
    )
    civil_id = str(prof.get("civilId") or "Pending Civil ID").strip()
    specialization = str(prof.get("specialization") or "Not specified").strip()
    institution = str(prof.get("institution") or "Not specified").strip()
    gpa = str(prof.get("gpa") or "N/A").strip()

    left_form = [
        {"labelKey": "applicantDetail.form.fullName", "value": name},
        {"labelKey": "applicantDetail.form.civilId", "value": civil_id},
        {"labelKey": "applicantDetail.form.nationality", "value": str(prof.get("nationality") or "Pending")},
        {"labelKey": "applicantDetail.form.dob", "value": str(prof.get("dateOfBirth") or "Pending")},
        {"labelKey": "applicantDetail.form.civilExpiry", "value": str(prof.get("expiryDate") or "Pending")},
    ]
    right_form = [
        {"labelKey": "applicantDetail.form.specialization", "value": specialization},
        {"labelKey": "applicantDetail.form.institution", "value": institution},
        {"labelKey": "applicantDetail.form.gpa", "value": gpa},
        {"labelKey": "applicantDetail.form.graduationYear", "value": str(prof.get("graduationYear") or "Pending")},
        {"labelKey": "applicantDetail.form.passportNo", "value": str(prof.get("passportNumber") or "Pending")},
    ]

    summary_text = parsed.get("aiSummaryText") or "Extracted profile and verified uploaded documents."
    if has_conflict and "conflict" not in summary_text.lower():
        summary_text = f"Internal identity conflict detected: {consistency_val} " + summary_text

    return await database.insert_full_applicant(
        job["id"],
        app_id=app_id,
        name=name,
        civil_id=civil_id,
        specialization=specialization,
        institution=institution,
        gpa=gpa,
        attachment_slots=slots,
        attached_count=attached_count,
        total_attachments=len(attachments),
        intact_count=intact_count,
        review_count=review_count,
        missing_count=missing_count,
        ai_match_percent=scoring.match_percent(evaluated_reqs),
        ai_provenance=(
            None
            if read_failed
            else _llm_provenance(APPLICANT_BATCH_EXTRACTION_PROMPT, "applicant_batch_extraction", pro=True)
        ),
        ai_match_status=match_status,
        status=app_status,
        ai_summary_text=summary_text,
        requirements=evaluated_reqs,
        attachments=attachments,
        left_form_fields=left_form,
        right_form_fields=right_form,
        extracted_docs_data=extracted_docs_data,
        extra_attachments=extra_attachments,
    )


def _build_hardcoded_checks(
    all_attachments: List[Dict[str, Any]],
    extracted_docs_data: Dict[str, Any],
    conflicts: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []

    civil_att = next((a for a in all_attachments if a.get("docType") == "civil_id"), None)
    civil_data = next(
        (v for k, v in extracted_docs_data.items() if not k.startswith("__") and v.get("docType") == "civil_id"), None
    )
    if civil_data:
        exp = (civil_data.get("extractedFields") or {}).get("expiryDate")
        is_exp = bool((civil_data.get("extractedFields") or {}).get("isExpired"))
        checks.append(
            {
                "id": "hc_civil_expiry",
                "label": "Civil ID Expiry & Validity",
                "labelAr": "صلاحية البطاقة المدنية وتاريخ الانتهاء",
                "status": "critical" if is_exp else "ok",
                "value": f"Expired ({exp})" if is_exp else (f"Valid until {exp}" if exp else "Valid Civil ID uploaded"),
                "details": civil_att.get("aiNote") if civil_att else "",
            }
        )
    else:
        checks.append(
            {
                "id": "hc_civil_expiry",
                "label": "Civil ID Expiry & Validity",
                "labelAr": "صلاحية البطاقة المدنية وتاريخ الانتهاء",
                "status": "warning",
                "value": "Pending Civil ID upload",
                "details": "Upload Civil ID to verify expiry and use as identity reference.",
            }
        )

    pass_data = next(
        (v for k, v in extracted_docs_data.items() if not k.startswith("__") and v.get("docType") == "passport"), None
    )
    if pass_data:
        exp = (pass_data.get("extractedFields") or {}).get("expiryDate")
        is_exp = bool((pass_data.get("extractedFields") or {}).get("isExpired"))
        checks.append(
            {
                "id": "hc_passport_expiry",
                "label": "Passport Expiry & Validity",
                "labelAr": "صلاحية جواز السفر وتاريخ الانتهاء",
                "status": "critical" if is_exp else "ok",
                "value": f"Expired ({exp})" if is_exp else (f"Valid until {exp}" if exp else "Valid Passport uploaded"),
                "details": "",
            }
        )

    name_conflicts = [c for c in conflicts if "name" in str(c.get("field") or "").lower()]
    if name_conflicts:
        c0 = name_conflicts[0]
        checks.append(
            {
                "id": "hc_name_consistency",
                "label": "Applicant Name Match Across Documents",
                "labelAr": "تطابق اسم المتقدم في جميع المستندات",
                "status": "critical",
                "value": f"Mismatch in {c0.get('docTitle') or 'document'}: '{c0.get('foundValue')}' != '{c0.get('referenceValue')}'",
                "details": "; ".join(c.get("message") or "" for c in name_conflicts),
            }
        )
    elif len([k for k in extracted_docs_data if not k.startswith("__")]) >= 2:
        checks.append(
            {
                "id": "hc_name_consistency",
                "label": "Applicant Name Match Across Documents",
                "labelAr": "تطابق اسم المتقدم في جميع المستندات",
                "status": "ok",
                "value": "Consistent across all uploaded documents",
                "details": "",
            }
        )
    else:
        checks.append(
            {
                "id": "hc_name_consistency",
                "label": "Applicant Name Match Across Documents",
                "labelAr": "تطابق اسم المتقدم في جميع المستندات",
                "status": "warning",
                "value": "Upload multiple documents to cross-check name",
                "details": "",
            }
        )

    id_conflicts = [
        c
        for c in conflicts
        if "civil" in str(c.get("field") or "").lower() or "id" in str(c.get("field") or "").lower()
    ]
    if id_conflicts:
        c0 = id_conflicts[0]
        checks.append(
            {
                "id": "hc_civil_id_consistency",
                "label": "Civil ID Number Match Across Documents",
                "labelAr": "تطابق الرقم المدني في جميع المستندات",
                "status": "critical",
                "value": f"Mismatch in {c0.get('docTitle') or 'document'}: '{c0.get('foundValue')}' != '{c0.get('referenceValue')}'",
                "details": "; ".join(c.get("message") or "" for c in id_conflicts),
            }
        )
    elif civil_data:
        checks.append(
            {
                "id": "hc_civil_id_consistency",
                "label": "Civil ID Number Match Across Documents",
                "labelAr": "تطابق الرقم المدني في جميع المستندات",
                "status": "ok",
                "value": "Civil ID number consistent",
                "details": "",
            }
        )
    else:
        checks.append(
            {
                "id": "hc_civil_id_consistency",
                "label": "Civil ID Number Match Across Documents",
                "labelAr": "تطابق الرقم المدني في جميع المستندات",
                "status": "warning",
                "value": "Pending Civil ID reference",
                "details": "",
            }
        )

    return checks


def _digits(val: Any) -> str:
    return "".join(str(unicodedata.digit(ch)) for ch in str(val or "") if ch.isdigit())


def _name_tokens(name: str) -> Dict[str, List[str]]:
    name = re.sub(r"\b(al|el)[\s\-'’]+", r"\1", str(name or ""), flags=re.I)
    name = re.sub(r"(^|\s)ال\s+", r"\1ال", name)
    out: Dict[str, List[str]] = {"lat": [], "ar": []}
    for raw in re.findall(r"[A-Za-z]{2,}|[؀-ۿ]{2,}", name):
        out["ar" if re.match(r"[؀-ۿ]", raw) else "lat"].append(pdf_reader._norm_token(raw))
    return out


def _same_person_name(a: tuple, b: tuple) -> Optional[bool]:
    ta = [_name_tokens(x) for x in a if x]
    tb = [_name_tokens(x) for x in b if x]
    for script in ("lat", "ar"):
        wa = next((t[script] for t in ta if t[script]), [])
        wb = next((t[script] for t in tb if t[script]), [])
        if not wa or not wb:
            continue
        short, long_ = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
        hits = sum(1 for w in short if any(SequenceMatcher(None, w, x).ratio() >= 0.8 for x in long_))
        return hits >= max(1, math.ceil(0.6 * len(short)))
    return None


def _detect_cross_document_conflicts(
    extracted_docs_data: Dict[str, Any],
    llm_conflicts: List[Dict[str, Any]],
) -> tuple[bool, List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    conflicts: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    by_doc: Dict[str, List[Dict[str, Any]]] = {}

    def _add(c: Dict[str, Any]) -> None:
        doc_id = str(c.get("docId") or "")
        fld = str(c.get("field") or "").lower()
        key = (doc_id, fld)
        if key in seen:
            return
        seen.add(key)
        conflicts.append(c)
        if doc_id:
            by_doc.setdefault(doc_id, []).append(c)

    doc_by_name = {
        str(v.get("fileName") or "").lower(): k
        for k, v in extracted_docs_data.items()
        if not k.startswith("__") and isinstance(v, dict)
    }
    for c in llm_conflicts:
        c_copy = dict(c)
        if not c_copy.get("docId") and c_copy.get("docTitle"):
            title_l = str(c_copy["docTitle"]).lower()
            for fname, did in doc_by_name.items():
                if fname and (fname in title_l or title_l in fname):
                    c_copy["docId"] = did
                    break
        _add(c_copy)

    ref_doc = next(
        (
            v
            for k, v in extracted_docs_data.items()
            if not k.startswith("__") and isinstance(v, dict) and v.get("docType") == "civil_id"
        ),
        None,
    )
    if ref_doc:
        ref_fields = ref_doc.get("extractedFields") or {}
        ref_civil = _digits(ref_fields.get("civilId"))
        ref_name = str(ref_fields.get("fullName") or "").strip()
        for d_id, d_val in extracted_docs_data.items():
            if d_id.startswith("__") or not isinstance(d_val, dict) or d_val is ref_doc:
                continue
            flds = d_val.get("extractedFields") or {}
            doc_civil_raw = str(flds.get("civilId") or "").strip()
            doc_civil = _digits(doc_civil_raw)
            doc_name = str(flds.get("fullName") or "").strip()
            if ref_civil and doc_civil and ref_civil != doc_civil:
                _add(
                    {
                        "docId": d_id,
                        "docTitle": d_val.get("fileName") or d_id,
                        "field": "Civil ID",
                        "referenceValue": ref_civil,
                        "foundValue": doc_civil_raw,
                        "severity": "critical",
                        "message": f"Civil ID in this document ({doc_civil_raw}) is different from Civil ID card ({ref_civil}).",
                    }
                )
            if ref_name and doc_name:
                same = _same_person_name(
                    (ref_name, ref_fields.get("fullNameEn")),
                    (doc_name, flds.get("fullNameEn")),
                )
                if same is False:
                    _add(
                        {
                            "docId": d_id,
                            "docTitle": d_val.get("fileName") or d_id,
                            "field": "Full Name",
                            "referenceValue": ref_name,
                            "foundValue": doc_name,
                            "severity": "critical",
                            "message": f"Name in this document ('{doc_name}') is different from Civil ID card ('{ref_name}').",
                        }
                    )

    return len(conflicts) > 0, conflicts, by_doc


async def get_applicant_document_highlights(
    applicant: Dict[str, Any],
    doc_id: str,
) -> Dict[str, Any]:
    all_atts = (applicant.get("attachments") or []) + (applicant.get("extraAttachments") or [])
    att = next((a for a in all_atts if a.get("id") == doc_id), None)
    if not att or not att.get("fileUri"):
        return {"issues": [], "highlights": []}

    raw = storage.download_bytes(att["fileUri"])
    if not raw:
        return {"issues": [], "highlights": []}

    docs_data = applicant.get("extractedDocsData") or {}
    doc_entry = docs_data.get(doc_id) or {}
    ext_fields = doc_entry.get("extractedFields") or {}

    _, _, conflicts_by_doc = _detect_cross_document_conflicts(docs_data, [])
    doc_conflicts = list(att.get("conflicts") or doc_entry.get("conflicts") or conflicts_by_doc.get(doc_id) or [])

    conflicting_fields: set[str] = set()
    issues: List[Dict[str, Any]] = []

    for c in doc_conflicts:
        fld_l = str(c.get("field") or "").lower()
        if "civil" in fld_l or "id" in fld_l:
            conflicting_fields.add("civilId")
        if "name" in fld_l:
            conflicting_fields.add("fullName")
        issues.append(
            {
                "severity": "critical",
                "label": c.get("message") or f"{c.get('field')} differs from Civil ID card",
                "target": str(c.get("foundValue") or ext_fields.get("civilId") or ext_fields.get("fullName") or ""),
            }
        )

    if ext_fields.get("isExpired"):
        conflicting_fields.add("expiryDate")
        issues.append(
            {
                "severity": "warning",
                "label": f"Expired on {ext_fields.get('expiryDate')}",
                "target": str(ext_fields.get("expiryDate") or ""),
            }
        )
    elif att.get("status") == "Needs review" and not doc_conflicts:
        issues.append(
            {
                "severity": "warning",
                "label": att.get("aiNote") or "Needs review",
                "target": str(ext_fields.get("expiryDate") or ext_fields.get("fullName") or ""),
            }
        )

    for k, lbl in (
        ("fullName", "Name"),
        ("civilId", "Civil ID"),
        ("expiryDate", "Expiry Date"),
        ("specialization", "Specialization"),
        ("gpa", "GPA"),
    ):
        if k in conflicting_fields:
            continue
        val = ext_fields.get(k)
        if val and str(val).lower() not in ("none", "null", "n/a", "pending"):
            issues.append({"severity": "ok", "label": f"{lbl}: {val}", "target": str(val)})

    filename = att.get("fileName") or "doc.png"
    pdf_bytes = _to_pdf_bytes(filename, raw)
    boxes_by_issue: Dict[int, List[Dict[str, Any]]] = {}

    try:
        _full_text, _pages_text, layout = pdf_reader.extract_pdf_layout(pdf_bytes)
    except Exception as exc:
        logger.warning("OCR layout extraction failed: %s", exc)
        layout = []

    if layout:
        for idx, iss in enumerate(issues):
            target = (iss.get("target") or "").strip()
            if target:
                try:
                    found = pdf_reader.find_text_bounding_boxes(layout, target, page_hint=1)
                except Exception as exc:
                    logger.warning("Text match failed for issue %d: %s", idx, exc)
                    found = []
                if found:
                    boxes_by_issue[idx] = found

        missing = [i for i in range(len(issues)) if i not in boxes_by_issue]
        if missing:
            boxes_by_issue.update(await _locate_issues_on_words(att["fileUri"], layout, issues, missing) or {})
        logger.info(
            "highlights %s/%s: ocr_words=%s issues=%d exact=%d llm=%d unplaced=%s",
            applicant.get("id"),
            doc_id,
            [len(p.get("words") or []) for p in layout],
            len(issues),
            len(issues) - len(missing),
            len([i for i in missing if i in boxes_by_issue]),
            [issues[i]["label"][:60] for i in range(len(issues)) if i not in boxes_by_issue],
        )
    else:
        logger.warning(
            "highlights %s/%s: no OCR layout (no words read), nothing can be highlighted", applicant.get("id"), doc_id
        )

    highlights: List[Dict[str, Any]] = []
    for idx, found in boxes_by_issue.items():
        iss = issues[idx]
        for b in found:
            if b.get("page_width") and b.get("page_height"):
                highlights.append(
                    {
                        "issueIndex": idx,
                        "page": b["page"],
                        "x": b["x"],
                        "y": b["y"],
                        "width": b["width"],
                        "height": b["height"],
                        "page_width": b["page_width"],
                        "page_height": b["page_height"],
                        "xPct": round((b["x"] / b["page_width"]) * 100, 2),
                        "yPct": round((b["y"] / b["page_height"]) * 100, 2),
                        "wPct": round((b["width"] / b["page_width"]) * 100, 2),
                        "hPct": round((b["height"] / b["page_height"]) * 100, 2),
                        "severity": iss["severity"],
                        "label": iss["label"],
                    }
                )

    return {"issues": issues, "highlights": highlights}


_WORD_LOCATE_PROMPT = """You locate values on a scanned document. You get the document's OCR words, each tagged pN:wM \
(page N, word M), and a numbered list of issues found while reviewing it (or of values extracted from it, e.g. CV \
fields; treat each as an "issue"). Each issue concerns one value printed on \
the document (a name, an ID number, a date, a specialization, a GPA, a job title, ...). The issue text may quote that value in \
another language or script (e.g. an English transliteration of an Arabic name) or in another format (e.g. a date \
written differently): match by meaning, not spelling.

For every issue return the words that show that VALUE on the document (not its label such as "Name:" or "الاسم"). \
Pick the value itself, e.g. for a name conflict pick the person's name as printed in this document. \
Use only page/word numbers from the list. Omit an issue only if its value truly does not appear.

Reply with JSON only: {"locations": [{"issue": <issue number>, "page": <N>, "words": [<M>, ...]}]}"""

_MAX_LOCATE_WORDS = 2500
_locate_cache: Dict[tuple, Dict[int, List[Dict[str, Any]]]] = {}


async def fill_missing_field_boxes(file_uri: str, layout: List[Dict[str, Any]], sections: List[Dict[str, Any]]) -> bool:
    pending = [
        f
        for sec in sections
        for f in sec.get("fields", [])
        if str(f.get("value") or "").strip() and not f.get("bounding_boxes") and not f.get("locateTried")
    ]
    if not pending or not layout:
        return False
    issues = [{"label": f"{f.get('key')}: {f['value']}", "target": str(f["value"])} for f in pending]
    found = await _locate_issues_on_words(file_uri, layout, issues, list(range(len(issues))))
    if found is None:
        return False
    for i, f in enumerate(pending):
        f["locateTried"] = True
        if found.get(i):
            f["bounding_boxes"] = found[i]
            f["page_number"] = found[i][0]["page"]
    return True


def forget_cached_locations(uri_fragment: str) -> None:
    for key in [k for k in _locate_cache if uri_fragment in k[0]]:
        _locate_cache.pop(key, None)


async def _locate_issues_on_words(
    file_uri: str,
    layout: List[Dict[str, Any]],
    issues: List[Dict[str, Any]],
    indexes: List[int],
) -> Optional[Dict[int, List[Dict[str, Any]]]]:
    key = (file_uri, tuple((i, issues[i]["label"], issues[i].get("target") or "") for i in indexes))
    if key in _locate_cache:
        return _locate_cache[key]

    lines: List[str] = []
    for page in layout:
        for wi, w in enumerate(page.get("words") or []):
            if len(lines) >= _MAX_LOCATE_WORDS:
                break
            lines.append(f"p{page['page']}:w{wi} {w[4]}")
    if not lines:
        return {}
    issue_lines = "\n".join(
        f"{i}. {issues[i]['label']}" + (f" (extracted value: {issues[i]['target']})" if issues[i].get("target") else "")
        for i in indexes
    )

    try:
        model = language_model().chat_model(model=model_name(), temperature=0, response_format={"type": "json_object"})
        resp = await model.ainvoke(
            [
                SystemMessage(content=_WORD_LOCATE_PROMPT),
                HumanMessage(content=f"Issues:\n{issue_lines}\n\nOCR words:\n" + "\n".join(lines)),
            ]
        )
        parsed = _parse_json_object(response_text(resp)) or {}
    except Exception as exc:
        logger.warning("LLM issue location failed: %s", exc)
        return None

    pages = {p["page"]: p for p in layout}
    result: Dict[int, List[Dict[str, Any]]] = {}
    for loc in parsed.get("locations") or []:
        try:
            idx, page = int(loc.get("issue")), pages.get(int(loc.get("page")))
        except (TypeError, ValueError):
            continue
        if idx not in indexes or not page:
            continue
        n_words = len(page.get("words") or [])
        picked = sorted(
            {int(w) for w in loc.get("words") or [] if str(w).lstrip("-").isdigit() and 0 <= int(w) < n_words}
        )
        run: List[int] = []
        for w in picked + [None]:
            if run and (w is None or w - run[-1] > 2):
                result.setdefault(idx, []).extend(
                    pdf_reader._line_boxes(page, run[0], run[-1], issues[idx]["label"][:80])
                )
                run = []
            if w is not None:
                run.append(w)
    _locate_cache[key] = result
    return result
