from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from talentdesk.adapters.outbound.koc.bigquery import KocBigQuery

ADVERTS = "XXKOC_FAI_REC_ADVERT_DTLS_V"
VACANCIES = "XXKOC_FAI_REC_VACANCY_DTLS_V"
APPLICANTS = "XXKOC_FAI_REC_APPL_DTLS_V"
DOCUMENTS = "XXKOC_FAI_REC_DOCS_V"
GPA_DETAILS = "XXKOC_FAI_REC_APPL_GPA_DTLS_V"
STATUS_LIST = "XXKOC_FAI_REC_UPD_STA_LIST_V"
UNSUITABLE_REASONS = "XXKOC_FAI_REC_UNSUIT_REASON_V"
COUNTRIES = "XXKOC_FAI_REC_COUNTRIES_V"
UNIVERSITIES = "XXKOC_FAI_REC_UNIVERSITIES_V"
QUALIFICATION_CATEGORIES = "XXKOC_FAI_REC_QUAL_CATEG_V"
QUALIFICATION_TYPES = "XXKOC_FAI_REC_QUAL_TYPES_V"
QUALIFICATION_MAJORS = "XXKOC_FAI_REC_QUAL_MAJOR_V"
EMPLOYEES = "XXKOC_FAI_EMP_DTLS_AI_V"

ADVERT_COLUMNS: Tuple[str, ...] = (
    "ADVERTISEMENT_ID",
    "ADVERTISEMENT_NAME",
    "ADVERTISEMENT_START_DATE",
    "ADVERTISEMENT_END_DATE",
    "ADVERTISEMENT_STATUS",
    "LAST_UPDATE_DATE",
)

VACANCY_COLUMNS: Tuple[str, ...] = (
    "ADVERTISEMENT_ID",
    "VACANCY_ID",
    "VACANCY_NAME",
    "VACANCY_START_DATE",
    "VACANCY_END_DATE",
    "PUBLISHED_START_DATE",
    "PUBLISHED_END_DATE",
    "VACANCY_CLOSING_DATE",
    "CANDIDATE_TYPE",
    "EXAM_DISCIPLINE",
    "JOB_NAME",
    "GRADE_NAME",
    "JOB_TITLE",
    "BRIEF_DESCRIPTION",
    "MINIMUM_GPA",
    "MAXIMUM_AGE",
    "NATIONALITY",
    "MINIMUM_QUALIFICATION",
    "REQUIRED_EDUCATION_MAJOR1",
    "NUMBER_OF_YEARS_OF_EXP",
    "RESUME",
    "COVER_LETTER",
    "PHOTO",
    "CIVIL_ID",
    "PASSPORT",
    "BIRTH_CERTIFICATE",
    "CERTIFICATE",
    "TRANSCRIPT",
    "EXPERIENC_CERTIFICATE",
    "SALARY_CERTIFICATE",
    "SOCIAL_SECURITY",
    "MILITARY_CERTIFICATE",
    "OTHER_DOCUMENT_TYPE",
    "LAST_UPDATE_DATE",
)

"""The vacancy columns that say whether a document type is Required or Optional for it."""

APPLICANT_COLUMNS: Tuple[str, ...] = (
    "ASSIGNMENT_ID",
    "PERSON_ID",
    "VACANCY_ID",
    "ADVERTISEMENT_ID",
    "APPLICANT_NUMBER",
    "APPLICATION_DATE",
    "APPL_NAME",
    "FIRST_NAME",
    "LAST_NAME",
    "NATIONAL_IDENTIFIER",
    "APP_MOBILE",
    "EMAIL_ADDRESS",
    "IREC_ADV_NAME",
    "IREC_VACANCY_NAME",
    "VACANCY_SDATE",
    "VACANCY_EDATE",
    "DATE_FROM",
    "DATE_TO",
    "APPLICANT_STATUS",
    "ASSIGNMENT_STATUS_TYPE_ID",
    "ASGN_EFF_DATE",
    "APP_IREC_GPA",
    "RESUME_DOC",
    "PUBLISHED",
    "WF_PROCESS_TYPE",
    "WF_PROCESS_FLAG",
    "WF_EXISTS",
    "WF_CURRENT_STATUS",
    "PROPOSED_VALUE",
    "CURRENT_VALUE",
    "REASON",
    "RECRUITER_COMMENT",
    "APPROVER_COMMENT",
    "REQUESTED_BY",
    "CREATION_DATE",
    "GPA_STATUS",
    "GPA_PROPOSE_VALUE",
    "GPA_CURRENT_VALUE",
    "GPA_WF_EXISTS",
    "GPA_QUERY_STATUS",
    "LAST_UPDATE_DATE",
)

DOCUMENT_COLUMNS: Tuple[str, ...] = (
    "PERSON_ID",
    "FILE_NAME",
    "DESCRIPTION",
    "DOCUMENT_TYPE",
    "MIME_TYPE",
    "LAST_UPDATE_DATE",
)
"""A document's description, never its content (see the module's note on DOCUMENT_CLOB)."""

GPA_COLUMNS: Tuple[str, ...] = (
    "PERSON_ID",
    "ASSIGNMENT_ID",
    "VACANCY_ID",
    "ADVERTISEMENT_ID",
    "CURRENT_GPA",
    "CURRENT_GPA_COUNTRY",
    "CURRENT_GPA_UNIVERSITY",
    "CURRENT_GRAD_DATE",
    "CURRENT_QUAL_TYPE",
    "CURRENT_QUAL_CATEGORY",
    "CURRENT_QUAL_MAJOR",
    "GPA_EXISTS",
    "GPA_STATUS",
    "PROCESS_PROPOSED_VAL",
    "LAST_UPDATE_DATE",
)

_ID_COLUMNS = ("ADVERTISEMENT_ID", "VACANCY_ID", "ASSIGNMENT_ID", "PERSON_ID", "ASSIGNMENT_STATUS_TYPE_ID")


def _columns(names: Iterable[str]) -> str:
    return ", ".join(names)


def _whole_ids(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for row in rows:
        for column in _ID_COLUMNS:
            value = row.get(column)
            if isinstance(value, Decimal) and value == value.to_integral_value():
                row[column] = int(value)
    return rows


def _ids(values: Optional[Iterable[int]]) -> List[int]:
    return sorted({int(v) for v in values}) if values is not None else []


class KocReader:
    def __init__(self, bigquery: KocBigQuery) -> None:
        self._bq = bigquery

    async def adverts(self, advert_ids: Optional[Sequence[int]] = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {}
        where = ""
        if advert_ids:
            where = "WHERE ADVERTISEMENT_ID IN UNNEST(@advert_ids) "
            params["advert_ids"] = _ids(advert_ids)
        sql = (
            f"SELECT {_columns(ADVERT_COLUMNS)} FROM {self._bq.table(ADVERTS)} "
            f"{where}ORDER BY ADVERTISEMENT_START_DATE DESC, ADVERTISEMENT_ID"
        )
        return _whole_ids(await self._bq.query(sql, params or None))

    async def copy_date(self) -> Optional[str]:
        rows = await self._bq.query(f"SELECT MAX(CURR_SYS_DATE) AS COPIED FROM {self._bq.table(APPLICANTS)}")
        text = str((rows[0] if rows else {}).get("COPIED") or "").strip()
        if not text:
            return None
        for shape in ("%d-%b-%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(text[:11], shape).date().isoformat()
            except ValueError:
                continue
        return text

    async def advert_ids(self) -> List[int]:
        sql = (
            f"SELECT ADVERTISEMENT_ID, MAX(APPLICATION_DATE) AS LATEST FROM {self._bq.table(APPLICANTS)} "
            "WHERE ADVERTISEMENT_ID IS NOT NULL GROUP BY ADVERTISEMENT_ID ORDER BY LATEST, ADVERTISEMENT_ID"
        )
        return [int(r["ADVERTISEMENT_ID"]) for r in _whole_ids(await self._bq.query(sql))]

    async def vacancies(
        self, *, advert_id: Optional[int] = None, vacancy_ids: Optional[Sequence[int]] = None
    ) -> List[Dict[str, Any]]:
        conditions: List[str] = []
        params: Dict[str, Any] = {}
        if advert_id is not None:
            conditions.append("ADVERTISEMENT_ID = @advert_id")
            params["advert_id"] = int(advert_id)
        if vacancy_ids:
            conditions.append("VACANCY_ID IN UNNEST(@vacancy_ids)")
            params["vacancy_ids"] = _ids(vacancy_ids)
        if not conditions:
            raise ValueError("Say which vacancies: an advert ID or vacancy IDs")
        sql = (
            f"SELECT {_columns(VACANCY_COLUMNS)} FROM {self._bq.table(VACANCIES)} "
            f"WHERE {' AND '.join(conditions)} ORDER BY VACANCY_ID"
        )
        return _whole_ids(await self._bq.query(sql, params))

    async def applicants(
        self,
        *,
        advert_id: Optional[int] = None,
        vacancy_id: Optional[int] = None,
        statuses: Optional[Sequence[str]] = None,
        assignment_ids: Optional[Sequence[int]] = None,
        person_ids: Optional[Sequence[int]] = None,
        without_advert: bool = False,
    ) -> List[Dict[str, Any]]:
        conditions: List[str] = []
        params: Dict[str, Any] = {}
        if advert_id is not None:
            conditions.append("ADVERTISEMENT_ID = @advert_id")
            params["advert_id"] = int(advert_id)
        elif without_advert:
            conditions.append("ADVERTISEMENT_ID IS NULL")
        if vacancy_id is not None:
            conditions.append("VACANCY_ID = @vacancy_id")
            params["vacancy_id"] = int(vacancy_id)
        if assignment_ids:
            conditions.append("ASSIGNMENT_ID IN UNNEST(@assignment_ids)")
            params["assignment_ids"] = _ids(assignment_ids)
        if person_ids:
            conditions.append("PERSON_ID IN UNNEST(@person_ids)")
            params["person_ids"] = _ids(person_ids)
        if not conditions:
            raise ValueError("Say which applicants: an advert, a vacancy, assignment IDs or person IDs")
        if statuses:
            conditions.append("APPLICANT_STATUS IN UNNEST(@statuses)")
            params["statuses"] = sorted({str(s) for s in statuses})
        sql = (
            f"SELECT {_columns(APPLICANT_COLUMNS)} FROM {self._bq.table(APPLICANTS)} "
            f"WHERE {' AND '.join(conditions)} ORDER BY APPLICATION_DATE, ASSIGNMENT_ID"
        )
        return _whole_ids(await self._bq.query(sql, params))

    async def documents(self, person_ids: Sequence[int]) -> List[Dict[str, Any]]:
        ids = _ids(person_ids)
        if not ids:
            return []
        sql = (
            f"SELECT {_columns(DOCUMENT_COLUMNS)} FROM {self._bq.table(DOCUMENTS)} "
            "WHERE PERSON_ID IN UNNEST(@person_ids) ORDER BY PERSON_ID, DOCUMENT_TYPE, FILE_NAME"
        )
        return _whole_ids(await self._bq.query(sql, {"person_ids": ids}))

    async def document_contents(self, person_ids: Sequence[int]) -> List[Dict[str, Any]]:
        ids = _ids(person_ids)
        if not ids:
            return []
        sql = (
            f"SELECT {_columns(DOCUMENT_COLUMNS)}, DOCUMENT_CLOB FROM {self._bq.table(DOCUMENTS)} "
            "WHERE PERSON_ID IN UNNEST(@person_ids) AND LENGTH(DOCUMENT_CLOB) > 0 "
            "ORDER BY PERSON_ID, DOCUMENT_TYPE, FILE_NAME"
        )
        return _whole_ids(await self._bq.query(sql, {"person_ids": ids}))

    async def gpa_details(
        self,
        *,
        person_ids: Optional[Sequence[int]] = None,
        assignment_ids: Optional[Sequence[int]] = None,
    ) -> List[Dict[str, Any]]:
        conditions: List[str] = []
        params: Dict[str, Any] = {}
        if person_ids:
            conditions.append("PERSON_ID IN UNNEST(@person_ids)")
            params["person_ids"] = _ids(person_ids)
        if assignment_ids:
            conditions.append("ASSIGNMENT_ID IN UNNEST(@assignment_ids)")
            params["assignment_ids"] = _ids(assignment_ids)
        if not conditions:
            return []
        sql = (
            f"SELECT {_columns(GPA_COLUMNS)} FROM {self._bq.table(GPA_DETAILS)} "
            f"WHERE {' OR '.join(conditions)} ORDER BY PERSON_ID, ASSIGNMENT_ID"
        )
        return _whole_ids(await self._bq.query(sql, params))

    async def lookups(self) -> Dict[str, List[Any]]:
        t = self._bq.table
        (
            statuses,
            reasons,
            countries,
            universities,
            categories,
            types,
            majors,
        ) = await asyncio.gather(
            self._bq.query(f"SELECT USER_STATUS FROM {t(STATUS_LIST)} ORDER BY USER_STATUS"),
            self._bq.query(
                f"SELECT REASON_ENGLISH, REASON_ARABIC, RECRUITMENT_TYPE FROM {t(UNSUITABLE_REASONS)} "
                "ORDER BY REASON_ENGLISH"
            ),
            self._bq.query(f"SELECT COUNTRY FROM {t(COUNTRIES)} ORDER BY COUNTRY"),
            self._bq.query(f"SELECT COUNTRY, UNIVERSITY FROM {t(UNIVERSITIES)} ORDER BY COUNTRY, UNIVERSITY"),
            self._bq.query(f"SELECT QUAL_CATEGORY FROM {t(QUALIFICATION_CATEGORIES)} ORDER BY QUAL_CATEGORY"),
            self._bq.query(f"SELECT QUALIFICATION_TYPE FROM {t(QUALIFICATION_TYPES)} ORDER BY QUALIFICATION_TYPE"),
            self._bq.query(
                f"SELECT QUAL_MAJOR, QUAL_CATEGORY FROM {t(QUALIFICATION_MAJORS)} ORDER BY QUAL_CATEGORY, QUAL_MAJOR"
            ),
        )
        return {
            "statuses": [r["USER_STATUS"] for r in statuses if r.get("USER_STATUS")],
            "unsuitable_reasons": [
                {
                    "english": r.get("REASON_ENGLISH"),
                    "arabic": r.get("REASON_ARABIC"),
                    "recruitment_type": r.get("RECRUITMENT_TYPE"),
                }
                for r in reasons
                if r.get("REASON_ENGLISH")
            ],
            "countries": [r["COUNTRY"] for r in countries if r.get("COUNTRY")],
            "universities": [
                {"country": r.get("COUNTRY"), "university": r.get("UNIVERSITY")}
                for r in universities
                if r.get("UNIVERSITY")
            ],
            "qualification_categories": [r["QUAL_CATEGORY"] for r in categories if r.get("QUAL_CATEGORY")],
            "qualification_types": [r["QUALIFICATION_TYPE"] for r in types if r.get("QUALIFICATION_TYPE")],
            "qualification_majors": [
                {"major": r.get("QUAL_MAJOR"), "category": r.get("QUAL_CATEGORY")}
                for r in majors
                if r.get("QUAL_MAJOR")
            ],
        }

    async def employee_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        address = (email or "").strip()
        if not address:
            return None
        sql = (
            f"SELECT PERSON_ID, KOCNO, EMAIL_ADDRESS FROM {self._bq.table(EMPLOYEES)} "
            "WHERE LOWER(EMAIL_ADDRESS) = LOWER(@email) ORDER BY PERSON_ID LIMIT 1"
        )
        rows = _whole_ids(await self._bq.query(sql, {"email": address}))
        return rows[0] if rows else None
