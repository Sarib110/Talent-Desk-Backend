from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

from talentdesk.application import tasks
from talentdesk.application.ports.documents import conversion, pdf_reader
from talentdesk.application.ports.llm import model_name
from talentdesk.application.ports.persistence import general_hiring_store
from talentdesk.application.ports.storage import files as storage
from talentdesk.application.prompts import GENERAL_HIRING_EXTRACTION_PROMPT, GENERAL_HIRING_REQUIREMENT_PROMPT
from talentdesk.config import SUPPORTED_EXTENSIONS
from talentdesk.domain import experience as xp
from talentdesk.domain import file_types, general_hiring, workbook

logger = logging.getLogger("talentdesk.application.general_hiring")

NOT_STATED = workbook.NOT_STATED
DEFAULT_POSITION = "General position"
TEXT_LIMIT = max(20000, int(os.getenv("EXTRACTION_TEXT_LIMIT", "400000") or 400000))

ROLE_LABELS = dict(workbook.DEFAULT_COLUMNS)
ROLE_LABELS.update({"dateOfBirth": "Date of Birth", "email": "Email", "phone": "Phone", "section": "Section"})

MET, NOT_MET, CHECK, NOT_EVALUATED, NONE = "met", "notMet", "check", "notEvaluated", "none"


class UploadError(ValueError):
    pass


def split_files(files: Sequence[Tuple[str, bytes]]) -> Tuple[Optional[Tuple[str, bytes]], List[Tuple[str, bytes]]]:
    book: Optional[Tuple[str, bytes]] = None
    cvs: List[Tuple[str, bytes]] = []
    for name, raw in files:
        if not raw:
            continue
        if workbook.is_workbook(raw, name):
            if book is not None:
                raise UploadError("Upload one workbook at a time; the other files can be CVs.")
            book = (name, raw)
            continue
        ext = Path(name or "").suffix.lower()
        kind = file_types.sniff(raw, name)
        if ext in SUPPORTED_EXTENSIONS or kind.family in ("pdf", "image", "word"):
            cvs.append((name, raw))
        else:
            raise UploadError(f"{name} is not a workbook or a CV the agent can read (PDF, Word or an image).")
    if book is None and not cvs:
        raise UploadError("No workbook or CV file was received.")
    return book, cvs


def _batch_name_for(book: Optional[Tuple[str, bytes]]) -> str:
    if book:
        return Path(book[0]).stem.strip() or "Candidates"
    return f"CVs {datetime.now(timezone.utc).strftime('%d %b %Y %H:%M')}"


async def _store_file(batch_id: str, folder: str, name: str, raw: bytes) -> Dict[str, Any]:
    safe = re.sub(r"[^\w.\- ]+", "_", Path(name or "file").name)[:120] or "file"
    kind = file_types.sniff(raw, name)
    uri = await asyncio.to_thread(
        storage.upload_bytes,
        raw,
        f"batches/{batch_id}/{folder}/{uuid4().hex[:8]}_{safe}",
        kind.mime or "application/octet-stream",
    )
    return {"name": Path(name or "file").name, "uri": uri, "kind": (kind.ext or Path(name).suffix).lstrip(".")}


def _file_stem_key(name: str) -> str:
    stem = re.sub(r"(?i)\b(cv|resume|curriculum vitae|c\.v)\b", " ", Path(name or "").stem)
    return " ".join(re.findall(r"[0-9a-z]+", stem.lower()))


def _same_name(a: str, b: str) -> bool:
    from talentdesk.application.extraction import _same_person_name

    if not a or not b:
        return False
    return bool(_same_person_name((a,), (b,)))


def match_file_to_row(file_name: str, rows: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    key = _file_stem_key(file_name)
    if not key:
        return None
    for row in rows:
        written = row.get("cv") or ""
        if written and (_file_stem_key(written) == key or Path(written).name.lower() == Path(file_name).name.lower()):
            return row
    named = [row for row in rows if row.get("name") and _same_name(key, row["name"])]
    return named[0] if len(named) == 1 else None


def match_name_to_row(names: Sequence[str], rows: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    found = [row for row in rows if row.get("name") and any(_same_name(n, row["name"]) for n in names if n)]
    return found[0] if len(found) == 1 else None


async def create_from_upload(
    files: Sequence[Tuple[str, bytes]], owner_user_id: str, created_by: str, created_by_email: Optional[str] = None
) -> str:
    book, cvs = split_files(files)
    read: Optional[workbook.WorkbookRead] = None
    if book:
        try:
            read = await asyncio.to_thread(workbook.read_workbook, book[1], book[0])
        except workbook.WorkbookError as exc:
            raise UploadError(str(exc)) from exc
    batch_id = await general_hiring_store.create_batch(
        _batch_name_for(book),
        general_hiring.SOURCE_WORKBOOK if book else general_hiring.SOURCE_FILES,
        owner_user_id,
        created_by,
        created_by_email=created_by_email,
    )
    queued = await _add_files(batch_id, book, read, cvs, new_batch=True)
    await start(batch_id, queued)
    return batch_id


async def add_to_batch(batch_id: str, files: Sequence[Tuple[str, bytes]], owner_user_id: str) -> Dict[str, int]:
    book, cvs = split_files(files)
    batch = await general_hiring_store.batch_row(batch_id, owner_user_id)
    if not batch:
        raise UploadError("Batch not found")
    read: Optional[workbook.WorkbookRead] = None
    if book:
        if batch.get("workbook_uri"):
            raise UploadError("This batch already has a workbook. Start a new batch for another workbook.")
        try:
            read = await asyncio.to_thread(workbook.read_workbook, book[1], book[0])
        except workbook.WorkbookError as exc:
            raise UploadError(str(exc)) from exc
    queued = await _add_files(batch_id, book, read, cvs, new_batch=False)
    await start(batch_id, queued)
    return {"queued": len(queued), "files": len(cvs) + (1 if book else 0)}


async def _add_files(
    batch_id: str, book, read: Optional[workbook.WorkbookRead], cvs: List[Tuple[str, bytes]], *, new_batch: bool
) -> List[str]:
    queued: List[str] = []
    positions = await general_hiring_store.list_positions(batch_id)
    if read is not None and book is not None:
        stored = await _store_file(batch_id, "workbook", book[0], book[1])
        await general_hiring_store.set_workbook(batch_id, stored["uri"], stored["name"], read.layout_json())
        new = [
            p.to_json()
            for p in read.positions
            if workbook.match_position([_as_position(x) for x in positions], p.code, p.designation) is None
        ]
        positions += await general_hiring_store.add_positions(batch_id, new)
        objects = [_as_position(x) for x in positions]
        sheet_names = {x.index: x.name for x in read.extra_sheets}
        for row in read.rows:
            index = workbook.match_position(objects, row.values.get("code"), row.values.get("designation"))
            position_id = positions[index]["id"] if index is not None else None
            label = workbook.row_label(row.number, sheet_names.get(workbook.split_row_number(row.number)[0], ""))
            sources = [
                dict(
                    await _store_file(batch_id, "src", _embedded_name(f, label, n), f.data),
                    embedded=True,
                    row=row.number,
                )
                for n, f in enumerate(row.files)
            ]
            cv_id = await general_hiring_store.add_candidate(
                batch_id,
                cv_name=sources[0]["name"] if sources else label[:1].upper() + label[1:],
                candidate=row.values.get("name") or label[:1].upper() + label[1:],
                status=general_hiring.PROCESSING if sources else general_hiring.NO_CV,
                position_id=position_id,
                row_number=row.number,
                row_values=row.values,
                source_files=sources,
            )
            if sources:
                queued.append(cv_id)
        cvs = cvs + [(f.name, f.data) for f in read.unplaced]
    if not cvs:
        return queued

    rows_without_cv = [
        {
            "id": c["id"],
            "name": (c.get("row_json") or {}).get("name", ""),
            "cv": (c.get("row_json") or {}).get("cv", ""),
        }
        for c in await general_hiring_store.candidates(batch_id)
        if c["status"] == general_hiring.NO_CV and c.get("row_number")
    ]
    for name, raw in cvs:
        source = dict(await _store_file(batch_id, "src", name, raw), embedded=False)
        row = match_file_to_row(name, rows_without_cv)
        if row:
            rows_without_cv.remove(row)
            await general_hiring_store.set_sources(batch_id, row["id"], [source], cv_name=source["name"])
            queued.append(row["id"])
            continue
        cv_id = await general_hiring_store.add_candidate(
            batch_id,
            cv_name=source["name"],
            candidate=Path(name).stem.replace("_", " ").strip() or "Candidate",
            status=general_hiring.PROCESSING,
            position_id=None,
            source_files=[source],
        )
        queued.append(cv_id)
    return queued


def _embedded_name(item: workbook.Embedded, label: Any, n: int) -> str:
    if not re.fullmatch(r"object\d+\.\w+", item.name or ""):
        return item.name
    ext = Path(item.name).suffix
    label = label if isinstance(label, str) else workbook.row_label(label)
    return f"CV {label}{ext}" if n == 0 else f"Attachment {n + 1} {label}{ext}"


def _as_position(p: Dict[str, Any]) -> workbook.Position:
    return workbook.Position(
        designation=p.get("designation") or "",
        code=p.get("code") or "",
        section=p.get("section") or "",
        min_degree=p.get("minDegree") or "",
        min_experience=p.get("minExperience") or "",
        source=p.get("source") or "key",
    )


_loop_state: Dict[str, Any] = {"loop": None, "locks": {}}


def _state() -> Dict[str, Any]:
    loop = asyncio.get_running_loop()
    if _loop_state["loop"] is not loop:
        _loop_state.update(loop=loop, locks={})
    return _loop_state


READ_TASK = "cv.read"
RECHECK_TASK = "batch.recheck"


def read_task_key(cv_id: str) -> str:
    return f"{READ_TASK}:{cv_id}"


async def start(batch_id: str, cv_ids: Sequence[str]) -> None:
    for cv_id in cv_ids:
        await tasks.enqueue(READ_TASK, {"batchId": batch_id, "cvId": cv_id}, dedupe_key=read_task_key(cv_id))


async def read_task(payload: Dict[str, Any]) -> None:
    batch_id, cv_id = payload["batchId"], payload["cvId"]
    await general_hiring_store.touch_batch(batch_id)
    try:
        await process_candidate(batch_id, cv_id)
    finally:
        await general_hiring_store.touch_batch(batch_id)


async def read_task_gave_up(payload: Dict[str, Any], error: str) -> None:
    kind = error.split(":", 1)[0] or "error"
    await general_hiring_store.fail(
        payload["batchId"], payload["cvId"], f"The reading stopped on an unexpected error ({kind}) after several tries."
    )


def _docx_text_pdf(raw: bytes) -> bytes:
    text = conversion.docx_text(raw)
    if not text.strip():
        raise file_types.PreviewError("The Word file has no text to read.")
    return conversion._text_to_pdf(text.encode("utf-8"))


def candidate_pdf(files: Sequence[Tuple[str, bytes]]) -> bytes:
    pdfs, problems = [], []
    for name, raw in files:
        try:
            pdfs.append(conversion.to_pdf(raw, name))
        except file_types.PreviewError as exc:
            kind = file_types.sniff(raw, name)
            if kind.ext == ".docx":
                try:
                    pdfs.append(_docx_text_pdf(raw))
                    continue
                except Exception:  # noqa: BLE001
                    pass
            if kind.ext == ".doc":
                problems.append(f"{name}: this Word 97-2003 file could not be converted (LibreOffice is needed).")
            else:
                problems.append(f"{name}: {exc}")
    if not pdfs:
        raise file_types.PreviewError(" ".join(problems) or "No file of this candidate could be read.")
    if len(pdfs) == 1:
        return pdfs[0]
    return conversion.merge_pdfs(pdfs)


def _fill_columns(layout: Dict[str, Any], row_values: Dict[str, str]) -> List[Dict[str, str]]:
    columns = layout.get("columns") or []
    if not columns:
        return [{"key": k, "role": k, "header": h} for k, h in workbook.DEFAULT_COLUMNS if k in workbook.FILLABLE_ROLES]
    out = []
    for c in columns:
        role = c.get("role")
        if row_values.get(c.get("key")):
            continue
        if role in workbook.FILLABLE_ROLES or role == "custom" or role in ("name", "designation"):
            out.append({"key": c["key"], "role": role, "header": c.get("header") or ROLE_LABELS.get(role, role)})
    if layout.get("remarksColumn") and not any(c["role"] == "remarks" for c in out):
        out.append({"key": "remarks", "role": "remarks", "header": "Remarks"})
    return out


def _model_json(system: str, user: str) -> Optional[Dict[str, Any]]:
    from langchain_core.messages import HumanMessage, SystemMessage

    from talentdesk.application.extraction import _parse_json_object
    from talentdesk.application.ports.llm import language_model, response_text

    try:
        model = language_model().chat_model(
            model=model_name(), temperature=0.1, response_format={"type": "json_object"}
        )
        resp = model.invoke([SystemMessage(content=system), HumanMessage(content=user)])
        return _parse_json_object(response_text(resp))
    except Exception as exc:  # noqa: BLE001
        logger.warning("model call failed: %s", exc)
        return None


def _requirements_text(position: Optional[Dict[str, Any]]) -> str:
    if not position or not (position.get("minDegree") or position.get("minExperience")):
        return ""
    return (
        f"Position: {position.get('designation') or ''} ({position.get('code') or 'no code'})\n"
        f"Minimum degree: {position.get('minDegree') or 'none given'}\n"
        f"Minimum experience: {position.get('minExperience') or 'none given'}"
    )


def extraction_prompt(
    row_values: Dict[str, str], position: Optional[Dict[str, Any]], columns: Sequence[Dict[str, str]], today: date
) -> str:
    row_block = ""
    if row_values:
        given = {k: v for k, v in row_values.items() if k in ("name", "designation", "code", "section")}
        if given:
            row_block = "THE CANDIDATE'S ROW IN THE WORKBOOK: " + json.dumps(given, ensure_ascii=False) + "\n\n"
    requirements = _requirements_text(position)
    requirements_block = f"POSITION REQUIREMENTS:\n{requirements}\n\n" if requirements else ""
    extra = [c["header"] for c in columns if c["role"] == "custom"]
    extra_block = f"EXTRA COLUMNS: {json.dumps(extra, ensure_ascii=False)}\n\n" if extra else ""
    return GENERAL_HIRING_EXTRACTION_PROMPT.format(
        today=today.isoformat(),
        row_block=row_block,
        requirements_block=requirements_block,
        extra_block=extra_block,
    )


def _fact(facts: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = facts.get(key)
    if isinstance(value, dict):
        return value
    if value in (None, ""):
        return {}
    return {"value": str(value)}


def _value(entry: Dict[str, Any]) -> str:
    text = str(entry.get("value") or "").strip()
    return "" if text.lower() in ("not stated", "n/a", "na", "none", "unknown", "-") else text


def _field(
    value: str,
    *,
    status: str = "ok",
    note: str = "",
    quote: str = "",
    source: str = "cv",
    quotes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    entry = {"value": value, "status": status, "note": note, "quote": quote, "source": source}
    if quotes:
        entry["quotes"] = quotes
    return entry


def _stated(entry: Dict[str, Any], note: str = "") -> Dict[str, Any]:
    value = _value(entry)
    if not value:
        return _field(NOT_STATED, status="missing", note="The CV does not say.")
    sure = entry.get("sure", True) is not False
    return _field(
        value,
        status="ok" if sure else "warning",
        quote=str(entry.get("quote") or ""),
        note=note if sure else ((note + " " if note else "") + "The AI was unsure; check it in the CV."),
    )


def _same_text(a: str, b: str) -> bool:
    return re.sub(r"[^a-z]", "", a.lower()) == re.sub(r"[^a-z]", "", b.lower())


def _gender_word(text: str) -> str:
    first = text.strip().lower()
    if first in ("m", "male", "man"):
        return "Male"
    if first in ("f", "female", "woman"):
        return "Female"
    return text.strip()


def _from_passport(facts: Dict[str, Any], key: str, label: str) -> Dict[str, Any]:
    passport = facts.get("passport") if isinstance(facts.get("passport"), dict) else {}
    on_cv = _fact(facts, key)
    from_passport = str((passport or {}).get(key) or "").strip() if (passport or {}).get("found") else ""
    if key == "gender":
        from_passport = _gender_word(from_passport)
        if _value(on_cv):
            on_cv = dict(on_cv, value=_gender_word(_value(on_cv)))
    if from_passport:
        cv_value = _value(on_cv)
        if cv_value and not _same_text(cv_value, from_passport):
            return _field(
                from_passport,
                status="warning",
                source="passport",
                quote=str(passport.get("quote") or ""),
                note=f"From the passport; the CV says {cv_value}.",
            )
        return _field(
            from_passport, source="passport", quote=str(passport.get("quote") or ""), note="From the passport."
        )
    return _stated(on_cv)


def _age(facts: Dict[str, Any], today: date) -> Dict[str, Any]:
    stated = _fact(facts, "age")
    number = re.search(r"\b\d{2}\b", _value(stated) or "")
    if number:
        return _field(
            number.group(0),
            status="ok" if stated.get("sure", True) is not False else "warning",
            quote=str(stated.get("quote") or ""),
            note="Stated in the CV.",
        )
    return _field(NOT_STATED, status="missing", note="The CV states no age (it is never estimated or worked out).")


def _doc_tokens(text: str) -> List[str]:
    return [t for t in (pdf_reader._norm_token(w) for w in re.split(r"\s+", text or "")) if t]


class DocumentWords:
    def __init__(self, text: str) -> None:
        self.tokens = _doc_tokens(text)
        self.positions: Dict[str, List[int]] = defaultdict(list)
        for i, token in enumerate(self.tokens):
            self.positions[token].append(i)

    def has(self, quote: str) -> bool:
        words = _doc_tokens(quote)
        if not words:
            return False
        need = max(1, math.ceil(0.85 * len(words)))
        present = [w for w in words if w in self.positions]
        if len(present) < need:
            return False
        if len(words) == 1:
            return True
        anchor = min(set(present), key=lambda w: len(self.positions[w]))
        want = Counter(words)
        span = len(words) + 3
        for p in self.positions[anchor][:300]:
            window = Counter(self.tokens[max(0, p - span) : p + span])
            if sum(min(n, window[w]) for w, n in want.items()) >= need:
                return True
        return False


_QUOTED_ROLES = (
    "gender",
    "nationality",
    "age",
    "dateOfBirth",
    "degree",
    "awardedYear",
    "totalExperience",
    "currentEmployer",
    "currentCountry",
    "currentCity",
    "agent",
    "email",
    "phone",
    "custom",
)


def verify_quotes(
    filled: Dict[str, Dict[str, Any]], columns: Sequence[Dict[str, str]], words: DocumentWords
) -> List[str]:
    unfound: List[str] = []
    for column in columns:
        key, role = column["key"], column["role"]
        entry = filled.get(key)
        if role not in _QUOTED_ROLES or not entry or entry.get("status") == "missing":
            continue
        quotes = [q for q in (entry.get("quotes") or ([entry.get("quote")] if entry.get("quote") else [])) if q]
        if quotes and all(words.has(q) for q in quotes):
            continue
        entry["status"] = "warning"
        entry["unverified"] = True
        note = "The words the AI gave for this value were not found in the documents; check it."
        entry["note"] = f"{entry.get('note') or ''} {note}".strip()
        unfound.append(column.get("header") or ROLE_LABELS.get(role, key))
    return unfound


def reading_flags(full_text: str, pages: int, ocr_failed: Sequence[int]) -> List[str]:
    flags: List[str] = []
    if ocr_failed:
        shown = ", ".join(str(p) for p in list(ocr_failed)[:10]) + (" and more" if len(ocr_failed) > 10 else "")
        one = len(ocr_failed) == 1
        flags.append(
            f"Scanned page{'' if one else 's'} {shown} could not be read (the OCR failed); check "
            f"{'it' if one else 'them'} against the values."
        )
    if len(full_text) > TEXT_LIMIT:
        marks = re.findall(r"\[PAGE (\d+)\]", full_text[:TEXT_LIMIT])
        last = int(marks[-1]) if marks else 1
        flags.append(
            f"The documents are longer than the AI reads at once: it read pages 1 to {last} of {pages}; "
            "check the values against the rest."
        )
    return flags


def _bachelor(facts: Dict[str, Any]) -> Dict[str, Any]:
    entry = _fact(facts, "bachelor_degree")
    if not _value(entry):
        for d in facts.get("degrees") or []:
            if isinstance(d, dict) and str(d.get("level") or "").lower() == "bachelor" and d.get("title"):
                entry = {
                    "value": d.get("title"),
                    "awarded": d.get("awarded"),
                    "quote": d.get("quote"),
                    "field": d.get("field"),
                }
                break
    return entry


def _awarded_year(entry: Dict[str, Any]) -> Dict[str, Any]:
    when = xp.parse_when(entry.get("awarded"))
    if not when:
        return _field(NOT_STATED, status="missing", note="The CV gives no year for the bachelor degree.")
    return _field(str(when.day.year), quote=str(entry.get("quote") or ""))


def _experience_field(exp: xp.Experience, facts: Dict[str, Any]) -> Dict[str, Any]:
    if not exp.stated:
        return _field(NOT_STATED, status="missing", note="The CV gives no work history to count.", source="computed")
    counted = [p for p in exp.periods if p.counted_from]
    left_out = [p for p in exp.periods if p.excluded]
    note = f"Computed from {len(counted)} job{'s' if len(counted) != 1 else ''}"
    if left_out:
        note += f"; {len(left_out)} left out ({', '.join(sorted({p.excluded for p in left_out}))})"
    note += "."
    quotes = [
        str(h.get("quote") or "") for h in facts.get("work_history") or [] if isinstance(h, dict) and h.get("quote")
    ]
    return _field(exp.text, status="ok" if exp.sure else "warning", note=note, source="computed", quotes=quotes)


def _verdict(model_verdict: Any) -> str:
    text = str(model_verdict or "").strip().lower().replace(" ", "_")
    return {"met": MET, "not_met": NOT_MET, "notmet": NOT_MET}.get(text, CHECK)


def requirement_check(
    position: Optional[Dict[str, Any]], exp: xp.Experience, opinion: Dict[str, Any]
) -> Dict[str, Any]:
    asked_degree = (position or {}).get("minDegree") or ""
    asked_exp = (position or {}).get("minExperience") or ""
    if not asked_degree and not asked_exp:
        return {
            "overall": NOT_EVALUATED,
            "degree": {"verdict": NONE},
            "experience": {"verdict": NONE},
            "reason": "The position gives no minimum degree or experience.",
        }
    degree: Dict[str, Any] = {"verdict": NONE, "asked": asked_degree}
    if asked_degree:
        d = opinion.get("degree") if isinstance(opinion.get("degree"), dict) else {}
        degree["verdict"] = _verdict((d or {}).get("verdict"))
        degree["reason"] = str((d or {}).get("reason") or "").strip() or (
            "The documents do not show whether the degree meets it." if degree["verdict"] == CHECK else ""
        )
    experience: Dict[str, Any] = {"verdict": NONE, "asked": asked_exp, "counted": exp.text, "months": exp.months}
    if asked_exp:
        asked = xp.years_asked(asked_exp)
        conditions = (
            opinion.get("experience_conditions") if isinstance(opinion.get("experience_conditions"), dict) else {}
        )
        if not exp.stated:
            experience.update(verdict=CHECK, reason="The CV gives no work history dates to count.")
        elif asked.years is None:
            experience.update(
                verdict=_verdict((conditions or {}).get("verdict")),
                reason=str((conditions or {}).get("reason") or "") or "The requirement gives no number of years.",
            )
        elif exp.years + 1e-9 < asked.years:
            close = asked.years - exp.years <= 1 and not exp.sure
            experience.update(
                verdict=CHECK if close else NOT_MET,
                reason=f"{exp.text} counted, under the {asked.years:g} years asked"
                + (" (some dates are year-only; check them)." if close else "."),
            )
        elif asked.conditions:
            verdict = _verdict((conditions or {}).get("verdict"))
            reason = str((conditions or {}).get("reason") or "").strip()
            reason = reason[:1].lower() + reason[1:] if reason[:2] != reason[:2].upper() else reason
            experience.update(
                verdict=verdict,
                reason=f"{exp.text} counted, over the {asked.years:g} years asked"
                + (f"; {reason}" if reason else f"; check: {asked.conditions}")
                + ("" if (reason or "").endswith(".") else "."),
            )
        else:
            near = exp.years - asked.years < 1 and not exp.sure
            experience.update(
                verdict=CHECK if near else MET,
                reason=f"{exp.text} counted, over the {asked.years:g} years asked"
                + (" (some dates are year-only; check them)." if near else "."),
            )
    verdicts = [v["verdict"] for v in (degree, experience) if v["verdict"] != NONE]
    overall = NOT_MET if NOT_MET in verdicts else CHECK if CHECK in verdicts else MET
    return {"overall": overall, "degree": degree, "experience": experience}


_VERDICT_WORDS = {MET: "meets", NOT_MET: "does not meet", CHECK: "to check"}


def remarks_text(check: Dict[str, Any], flags: Sequence[str]) -> str:
    parts: List[str] = []
    overall = check.get("overall")
    if overall == NOT_EVALUATED:
        parts.append("No minimum requirements are given for this position.")
    else:
        degree, exp = check.get("degree") or {}, check.get("experience") or {}
        if degree.get("verdict") not in (None, NONE):
            word = {
                MET: "Meets the minimum degree",
                NOT_MET: "Does not meet the minimum degree",
                CHECK: "Minimum degree to check",
            }[degree["verdict"]]
            reason = str(degree.get("reason") or "").rstrip(".")
            parts.append(f"{word}{': ' + reason if reason else ''}.")
        if exp.get("verdict") not in (None, NONE):
            word = {
                MET: "Meets the minimum experience",
                NOT_MET: "Does not meet the minimum experience",
                CHECK: "Minimum experience to check",
            }[exp["verdict"]]
            reason = str(exp.get("reason") or "").rstrip(".")
            parts.append(f"{word}{': ' + reason if reason else ''}.")
    parts.extend(flags)
    return " ".join(p for p in parts if p).strip()


def build_fields(
    facts: Dict[str, Any],
    columns: Sequence[Dict[str, str]],
    row_values: Dict[str, str],
    position: Optional[Dict[str, Any]],
    opinion: Dict[str, Any],
    *,
    candidate_name: str,
    today: date,
    document_text: Optional[str] = None,
    read_flags: Sequence[str] = (),
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any], xp.Experience]:
    bachelor = _bachelor(facts)
    exp = xp.total_experience(
        [h for h in facts.get("work_history") or [] if isinstance(h, dict)],
        bachelor.get("awarded"),
        today=today,
        not_stated=NOT_STATED,
    )
    check = requirement_check(position, exp, opinion or {})
    kept_flags = [str(f) for f in (list(read_flags) or list(facts.get("reading_flags") or [])) if f]
    flags: List[str] = list(kept_flags)
    row_name = row_values.get("name") or ""
    passport = facts.get("passport") if isinstance(facts.get("passport"), dict) else {}
    names = [candidate_name, str((passport or {}).get("name") or "")]
    if row_name and candidate_name and not any(_same_name(row_name, n) for n in names if n):
        flags.append(
            f"The name in the CV ({candidate_name}) does not match the row's name; check that it is this candidate's CV."
        )
    by_role = {
        "gender": lambda: _from_passport(facts, "gender", "gender"),
        "nationality": lambda: _from_passport(facts, "nationality", "nationality"),
        "age": lambda: _age(facts, today),
        "dateOfBirth": lambda: _stated(_fact(facts, "date_of_birth")),
        "degree": lambda: _stated(bachelor),
        "awardedYear": lambda: _awarded_year(bachelor),
        "totalExperience": lambda: _experience_field(exp, facts),
        "currentEmployer": lambda: _stated(_fact(facts, "current_employer")),
        "currentCountry": lambda: _stated(_fact(facts, "current_country")),
        "currentCity": lambda: _stated(_fact(facts, "current_city")),
        "agent": lambda: _stated(_fact(facts, "agent")),
        "email": lambda: _stated(_fact(facts, "email")),
        "phone": lambda: _stated(_fact(facts, "phone")),
        "name": lambda: (
            _field(candidate_name, note="From the CV.") if candidate_name else _field(NOT_STATED, status="missing")
        ),
        "designation": lambda: _field(
            (position or {}).get("designation") or NOT_STATED,
            status="ok" if (position or {}).get("designation") else "missing",
            note="The position this CV is placed under.",
        ),
    }
    filled: Dict[str, Dict[str, Any]] = {}
    extra = facts.get("extra") if isinstance(facts.get("extra"), dict) else {}
    for column in columns:
        role, key = column["role"], column["key"]
        if role == "remarks":
            continue
        if role == "custom":
            entry = extra.get(column["header"]) if isinstance(extra.get(column["header"]), dict) else {}
            filled[key] = _stated(entry or {})
            continue
        if role in by_role:
            filled[key] = by_role[role]()
    for role in ("gender", "nationality"):
        entry = filled.get(role)
        if entry and entry["status"] == "warning" and entry["source"] == "passport":
            flags.append(f"The passport and the CV give a different {role}.")
    if document_text is not None:
        unfound = verify_quotes(filled, columns, DocumentWords(document_text))
        if unfound:
            flag = f"Not found in the documents, so to check: {', '.join(unfound)}."
            flags.append(flag)
            kept_flags.append(flag)
    filled["remarks"] = _field(remarks_text(check, flags), source="computed")
    check["flags"] = flags
    check["readingFlags"] = kept_flags
    return filled, check, exp


def candidate_status(filled: Dict[str, Dict[str, Any]], check: Dict[str, Any]) -> str:
    unsure = any(v.get("status") == "warning" for k, v in filled.items() if k != "remarks")
    if unsure or check.get("overall") == CHECK or check.get("flags"):
        return "Needs Review"
    return "Completed"


def hiring_section(
    filled: Dict[str, Dict[str, Any]], columns: Sequence[Dict[str, str]], layout: List[Dict[str, Any]]
) -> Dict[str, Any]:
    fields = []
    order = [c for c in columns if c["key"] in filled] + [{"key": "remarks", "role": "remarks", "header": "Remarks"}]
    seen = set()
    for column in order:
        key = column["key"]
        if key in seen or key not in filled:
            continue
        seen.add(key)
        entry = filled[key]
        boxes: List[Dict[str, Any]] = []
        if entry.get("status") != "missing" and key != "remarks" and layout:
            for quote in entry.get("quotes") or ([entry.get("quote")] if entry.get("quote") else []):
                boxes += pdf_reader.find_text_bounding_boxes(layout, str(quote))
            if not boxes and entry.get("source") != "computed":
                boxes = pdf_reader.find_text_bounding_boxes(layout, str(entry.get("value") or ""))
        fields.append(
            {
                "key": key,
                "label": column.get("header") or ROLE_LABELS.get(column["role"], key),
                "labelKey": f"generalHiring.columns.{column['role']}" if column["role"] not in ("custom",) else "",
                "role": column["role"],
                "value": entry.get("value") or "",
                "status": entry.get("status") or "ok",
                "note": entry.get("note") or "",
                "source": entry.get("source") or "cv",
                "bounding_boxes": boxes,
                "page_number": boxes[0]["page"] if boxes else None,
                **(
                    {"locateTried": True}
                    if entry.get("source") == "computed" or key == "remarks" or entry.get("status") == "missing"
                    else {}
                ),
            }
        )
    return {
        "id": "hiring",
        "titleKey": "generalHiring.review.hiringSection",
        "title": "Columns filled from the CV",
        "page_number": 1,
        "bounding_boxes": [],
        "fields": fields,
    }


def _position_lock(batch_id: str) -> asyncio.Lock:
    locks = _state()["locks"]
    if len(locks) > 500:
        locks.clear()
    return locks.setdefault(batch_id, asyncio.Lock())


async def _find_or_add_position(batch_id: str, designation: str, code: str = "") -> Dict[str, Any]:
    async with _position_lock(batch_id):
        positions = await general_hiring_store.list_positions(batch_id)
        index = workbook.match_position([_as_position(p) for p in positions], code, designation)
        if index is not None:
            return positions[index]
        return (
            await general_hiring_store.add_positions(
                batch_id, [{"designation": designation, "code": code, "source": "cv"}]
            )
        )[0]


async def _default_position(batch_id: str) -> Dict[str, Any]:
    async with _position_lock(batch_id):
        positions = await general_hiring_store.list_positions(batch_id)
        found = next((p for p in positions if p["source"] == "default"), None)
        if found:
            return found
        return (
            await general_hiring_store.add_positions(batch_id, [{"designation": DEFAULT_POSITION, "source": "default"}])
        )[0]


async def process_candidate(batch_id: str, cv_id: str, today: Optional[date] = None) -> None:
    today = today or date.today()
    rec = await general_hiring_store.candidate(batch_id, cv_id)
    if not rec:
        return
    batch = await general_hiring_store.batch_row_any(batch_id)
    layout_json = (batch or {}).get("workbook_json") or {}
    files = []
    for f in rec.get("source_files_json") or []:
        data = await asyncio.to_thread(storage.download_bytes, f.get("uri") or "")
        if data:
            files.append((f.get("name") or "cv", data))
    if not files:
        await general_hiring_store.fail(batch_id, cv_id, "The CV file is missing from storage.")
        return
    try:
        pdf = await asyncio.to_thread(candidate_pdf, files)
    except file_types.PreviewError as exc:
        await general_hiring_store.fail(batch_id, cv_id, str(exc))
        return
    stem = re.sub(r"[^\w.\-]+", "_", Path(files[0][0]).stem)[:80] or "cv"
    pdf_uri = await asyncio.to_thread(
        storage.upload_bytes, pdf, f"batches/{batch_id}/{uuid4().hex[:8]}_{stem}.pdf", "application/pdf"
    )
    full_text, _pages, layout, ocr_failed = await asyncio.to_thread(pdf_reader.extract_pdf_layout_checked, pdf)
    read_flags = reading_flags(full_text, len(layout), ocr_failed)
    row_values = rec.get("row_json") or {}
    position = await general_hiring_store.position(batch_id, rec.get("position_id"))
    columns = _fill_columns(workbook.sheet_layout(layout_json, rec.get("row_number")), row_values)
    system = extraction_prompt(row_values, position, columns, today)
    extracted = await asyncio.to_thread(
        _model_json, system, f"Files: {', '.join(n for n, _ in files)}\n\n{full_text[:TEXT_LIMIT]}"
    )
    if not extracted or not isinstance(extracted.get("facts"), dict):
        await general_hiring_store.fail(
            batch_id, cv_id, "The AI could not read this CV. Re-run failed to try again.", pdf_uri=pdf_uri
        )
        return
    facts = extracted["facts"]
    name = str(extracted.get("candidate_name") or "").strip() or row_values.get("name") or Path(files[0][0]).stem
    opinion = extracted.get("requirements") if isinstance(extracted.get("requirements"), dict) else {}

    target_row = None
    if not rec.get("row_number") and layout_json.get("columns"):
        passport = facts.get("passport") if isinstance(facts.get("passport"), dict) else {}
        rows = [
            {"id": c["id"], "name": (c.get("row_json") or {}).get("name", ""), "row": c}
            for c in await general_hiring_store.candidates(batch_id)
            if c["status"] == general_hiring.NO_CV and c.get("row_number")
        ]
        target_row = match_name_to_row([name, str((passport or {}).get("name") or "")], rows)
        if target_row:
            row_values = target_row["row"].get("row_json") or {}
            position = await general_hiring_store.position(batch_id, target_row["row"].get("position_id"))
            columns = _fill_columns(workbook.sheet_layout(layout_json, target_row["row"].get("row_number")), row_values)
            opinion = {}
    if position is None:
        applied = str(extracted.get("applied_position") or "").strip()
        position = await _find_or_add_position(batch_id, applied) if applied else await _default_position(batch_id)
        opinion = {}
    if _requirements_text(position) and not opinion:
        opinion = await asyncio.to_thread(recheck_opinion, position, facts, None) or {}

    filled, check, exp = build_fields(
        facts,
        columns,
        row_values,
        position,
        opinion,
        candidate_name=name,
        today=today,
        document_text=full_text[:TEXT_LIMIT],
        read_flags=read_flags,
    )
    facts_stored = dict(facts, experience=exp.to_json(), reading_flags=check.get("readingFlags") or [])
    sections = await asyncio.to_thread(
        pdf_reader.locate_cv_sections, layout, [s for s in extracted.get("sections") or [] if isinstance(s, dict)]
    )
    hiring = await asyncio.to_thread(hiring_section, filled, columns, layout)
    all_sections = [hiring] + sections
    from talentdesk.application.extraction import _confidence, fill_missing_field_boxes

    await fill_missing_field_boxes(pdf_uri, layout, all_sections)
    classic = [f for s in sections for f in s.get("fields", [])]
    result = {
        "candidate": name,
        "title": extracted.get("title") or "",
        "skills": extracted.get("skills_summary") or "",
        "confidence": _confidence(extracted.get("confidence")),
        "extracted_fields": sum(1 for f in hiring["fields"] + classic if f.get("status") == "ok"),
        "total_fields": len(hiring["fields"]) + len(classic),
        "status": candidate_status(filled, check),
        "pdf_uri": pdf_uri,
        "layout": [{k: v for k, v in page.items() if k != "_keys"} for page in layout],
        "sections": all_sections,
        "filled": filled,
        "facts": facts_stored,
        "check": check,
        "position_id": position["id"] if position else None,
        "experience_years": exp.months // 12,
        "error": None,
    }
    await general_hiring_store.save_result(batch_id, cv_id, result)
    if target_row:
        await general_hiring_store.move_into_row(batch_id, target_row["id"], cv_id)


def recheck_opinion(
    position: Dict[str, Any], facts: Dict[str, Any], exp: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    requirements = _requirements_text(position)
    if not requirements:
        return {}
    slim = {k: facts.get(k) for k in ("bachelor_degree", "degrees", "work_history", "documents_found") if facts.get(k)}
    if exp:
        slim["total_experience_counted"] = exp.get("text")
    return _model_json(
        GENERAL_HIRING_REQUIREMENT_PROMPT.format(
            requirements=requirements, facts=json.dumps(slim, ensure_ascii=False)[:20000]
        ),
        "Check the candidate.",
    )


async def recheck(
    batch_id: str,
    cv_ids: Optional[Sequence[str]] = None,
    position_id: Optional[str] = None,
    today: Optional[date] = None,
) -> int:
    today = today or date.today()
    batch = await general_hiring_store.batch_row_any(batch_id)
    layout_json = (batch or {}).get("workbook_json") or {}
    done = 0
    for c in await general_hiring_store.candidates(batch_id):
        if cv_ids is not None and c["id"] not in cv_ids:
            continue
        if position_id is not None and c.get("position_id") != position_id:
            continue
        facts = c.get("facts_json") or {}
        if not facts or c["status"] in (
            general_hiring.PROCESSING,
            general_hiring.NO_CV,
            general_hiring.FAILED,
        ):
            continue
        position = await general_hiring_store.position(batch_id, c.get("position_id"))
        opinion = (
            await asyncio.to_thread(recheck_opinion, position or {}, facts, facts.get("experience")) if position else {}
        )
        row_values = c.get("row_json") or {}
        columns = _fill_columns(workbook.sheet_layout(layout_json, c.get("row_number")), row_values)
        filled, check, _exp = build_fields(
            facts, columns, row_values, position, opinion or {}, candidate_name=c.get("candidate") or "", today=today
        )
        kept = dict(c.get("filled_json") or {})
        kept["remarks"] = filled["remarks"]
        if "designation" in kept and "designation" in filled:
            kept["designation"] = filled["designation"]
        full = await general_hiring_store.candidate(batch_id, c["id"])
        sections = _with_remarks((full or {}).get("sections_json") or [], kept)
        await general_hiring_store.save_check(
            batch_id, c["id"], kept, check, sections=sections, status=candidate_status(kept, check)
        )
        done += 1
    return done


def _with_remarks(sections: List[Dict[str, Any]], filled: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    for section in sections:
        if section.get("id") != "hiring":
            continue
        for f in section.get("fields") or []:
            if f.get("key") in ("remarks", "designation") and f.get("key") in filled:
                f["value"] = filled[f["key"]].get("value") or ""
    return sections


async def start_recheck(
    batch_id: str, *, cv_ids: Optional[Sequence[str]] = None, position_id: Optional[str] = None
) -> None:
    payload = {"batchId": batch_id, "cvIds": list(cv_ids) if cv_ids is not None else None, "positionId": position_id}
    await tasks.enqueue(RECHECK_TASK, payload)


async def recheck_task(payload: Dict[str, Any]) -> None:
    await recheck(payload["batchId"], cv_ids=payload.get("cvIds"), position_id=payload.get("positionId"))


def register_tasks() -> None:
    tasks.register(
        READ_TASK, read_task, on_dead=read_task_gave_up, max_attempts=3, lease_seconds=900, timeout_seconds=1800
    )
    tasks.register(RECHECK_TASK, recheck_task, max_attempts=3, lease_seconds=600, timeout_seconds=1200)


async def rerun_failed(batch_id: str) -> Dict[str, int]:
    failed = await general_hiring_store.failed_for_rerun(batch_id)
    ids = [c["id"] for c in failed if c.get("source_files_json")]
    await general_hiring_store.mark_processing(batch_id, ids)
    await start(batch_id, ids)
    return {"tried": len(failed), "read": 0, "queued": len(ids)}


def _cell_value(entry: Any) -> str:
    if isinstance(entry, dict):
        return str(entry.get("value") or "")
    return str(entry or "")


async def download(batch_id: str, owner_user_id: str) -> Tuple[bytes, str]:
    batch = await general_hiring_store.batch_row(batch_id, owner_user_id)
    if not batch:
        raise UploadError("Batch not found")
    layout = batch.get("workbook_json") or {}
    people = await general_hiring_store.candidates(batch_id)
    positions = await general_hiring_store.list_positions(batch_id)
    by_position = {p["id"]: p for p in positions}
    stem = Path(batch.get("workbook_name") or batch.get("batch_name") or "candidates").stem
    if batch.get("workbook_uri") and layout.get("format") in ("xlsx", "xlsm") and layout.get("sheetPart"):
        raw = await asyncio.to_thread(storage.download_bytes, batch["workbook_uri"])
        if raw:
            data = await asyncio.to_thread(_filled_original, raw, layout, people, by_position)
            return data, f"{stem} - filled.{layout['format']}"
    columns = [(c["key"], c["header"]) for c in layout.get("columns") or []] or list(workbook.DEFAULT_COLUMNS)
    for extra in layout.get("extraSheets") or []:
        columns += [
            (c["key"], c["header"]) for c in extra.get("columns") or [] if c["key"] not in {k for k, _ in columns}
        ]
    if not any(k == "remarks" for k, _ in columns):
        columns.append(("remarks", "Remarks"))
    columns.insert(len(columns) - 1, ("requirementCheck", "Requirement check"))
    rows = []
    for n, c in enumerate(people, start=1):
        rows.append(_table_row(c, by_position, n))
    data = await asyncio.to_thread(workbook.new_workbook, columns, rows, positions)
    return data, f"{stem} - filled.xlsx"


_CHECK_WORDS = {MET: "Met", NOT_MET: "Not met", CHECK: "To check", NOT_EVALUATED: "Not evaluated"}


def _table_row(c: Dict[str, Any], by_position: Dict[str, Dict[str, Any]], n: int) -> Dict[str, str]:
    row = {k: str(v) for k, v in (c.get("row_json") or {}).items()}
    for key, entry in (c.get("filled_json") or {}).items():
        if not row.get(key):
            row[key] = _cell_value(entry)
    position = by_position.get(c.get("position_id") or "") or {}
    row.setdefault("number", str(n))
    row.setdefault("name", c.get("candidate") or "")
    if not row.get("designation"):
        row["designation"] = position.get("designation") or ""
    if not row.get("code"):
        row["code"] = position.get("code") or ""
    row.setdefault("cv", ", ".join(f.get("name") or "" for f in c.get("source_files_json") or []))
    row["requirementCheck"] = _CHECK_WORDS.get((c.get("check_json") or {}).get("overall") or "", "")
    if c.get("status") == general_hiring.NO_CV:
        row["remarks"] = "No CV was found for this row."
    elif c.get("status") == general_hiring.FAILED:
        row["remarks"] = f"The CV could not be read: {c.get('error') or 'unknown reason'}"
    elif c.get("status") == general_hiring.PROCESSING:
        row["remarks"] = "Still being read."
    return row


def _filled_original(
    raw: bytes, layout: Dict[str, Any], people: List[Dict[str, Any]], by_position: Dict[str, Dict[str, Any]]
) -> bytes:
    sheets: Dict[int, Dict[str, Any]] = {0: layout}
    for extra in layout.get("extraSheets") or []:
        index = int(extra.get("index") or 0)
        if index and extra.get("sheetPart"):
            sheets[index] = workbook.sheet_layout(layout, index * workbook.SHEET_ROW_STRIDE + 1)

    def columns_of(sheet: Dict[str, Any]) -> Dict[str, int]:
        col_of = {c["key"]: c["index"] for c in sheet.get("columns") or []}
        if sheet.get("remarksColumn"):
            col_of["remarks"] = sheet["remarksColumn"]["index"]
        return col_of

    cols = {i: columns_of(sheet) for i, sheet in sheets.items()}
    values: Dict[int, Dict[int, Dict[int, str]]] = {i: {} for i in sheets}
    last_row = int(layout.get("lastRow") or layout.get("headerRow") or 1)
    extra_row = last_row
    numbers = [int(v) for c in people for v in [(c.get("row_json") or {}).get("number", "")] if str(v).isdigit()]
    next_number = (max(numbers) + 1) if numbers else None
    for c in people:
        number = c.get("row_number")
        index, excel_row = workbook.split_row_number(number) if number else (0, 0)
        if index not in sheets:
            continue
        col_of = cols[index]
        targets: Dict[int, str] = {}
        filled = c.get("filled_json") or {}
        if c.get("status") in (
            general_hiring.NO_CV,
            general_hiring.FAILED,
            general_hiring.PROCESSING,
        ):
            note = _table_row(c, by_position, 0).get("remarks", "")
            if "remarks" in col_of and note:
                targets[col_of["remarks"]] = note
        else:
            for key, entry in filled.items():
                if key in col_of:
                    targets[col_of[key]] = _cell_value(entry)
        if number:
            values[index][excel_row] = targets
            continue
        extra_row += 1
        position = by_position.get(c.get("position_id") or "") or {}
        base = {
            "name": c.get("candidate") or "",
            "designation": position.get("designation") or "",
            "code": position.get("code") or "",
            "section": position.get("section") or "",
            "cv": ", ".join(f.get("name") or "" for f in c.get("source_files_json") or []),
        }
        if next_number is not None:
            base["number"] = str(next_number)
            next_number += 1
        for key, text in base.items():
            if key in col_of and text:
                targets.setdefault(col_of[key], text)
        values[0][extra_row] = targets
    fills = []
    for index, sheet in sheets.items():
        remarks = sheet.get("remarksColumn")
        header = (
            (int(sheet.get("headerRow") or 1), int(remarks["index"]), remarks.get("header") or "Remarks")
            if remarks
            else None
        )
        fills.append(
            {
                "part": sheet["sheetPart"],
                "values": values[index],
                "header": header,
                "style_from_row": int(sheet.get("lastRow") or sheet.get("headerRow") or 1),
            }
        )
    return workbook.fill_workbook_sheets(raw, fills)
