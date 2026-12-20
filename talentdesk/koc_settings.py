from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import List, Mapping, Optional

PREFIX = "CV_REC_KOC_"

UAT_APIGEE_BASE_URL = "https://api-dev.kockw.com/soa-ext/v1/default/koc.FAIRecruitmentServices.sb.srv0109/REST"
"""KOC's UAT gateway for SOA service SRV0109; the operation is appended (.../REST/UpdateStatus)."""

"""Apigee ends a call after 60 seconds with 504 TARGET_READ_TIMEOUT when SOA does not answer (measured 1 Dec 2026)."""

_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_TRUE = frozenset({"1", "true", "yes", "on"})


def _text(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def _flag(env: Mapping[str, str], name: str) -> bool:
    return _text(env, name).lower() in _TRUE


def _int(env: Mapping[str, str], name: str) -> Optional[int]:
    raw = _text(env, name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a whole number") from exc


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _text(env, name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc


@dataclass(frozen=True)
class KocSettings:
    source_enabled: bool = False
    bq_project: str = ""
    bq_dataset: str = "HRSilver"
    bq_location: str = "me-central1"
    bq_timeout_seconds: float = 120.0

    writeback_enabled: bool = False
    apigee_base_url: str = UAT_APIGEE_BASE_URL
    apigee_api_key: Optional[str] = field(default=None, repr=False)
    apigee_timeout_seconds: float = 55.0
    max_batch_records: int = 50

    screener_id: str = ""

    sync_advert_id: Optional[int] = None
    sync_vacancy_id: Optional[int] = None
    sync_applicant_status: str = ""

    def __post_init__(self) -> None:
        for label, value in (
            ("project", self.bq_project),
            ("dataset", self.bq_dataset),
            ("location", self.bq_location),
        ):
            if value and not _NAME.match(value):
                raise ValueError(f"Invalid BigQuery {label} name: {value!r}")
        if not 0 < self.bq_timeout_seconds <= 600:
            raise ValueError("The BigQuery timeout must be above 0 and at most 600 seconds")
        if not 0 < self.apigee_timeout_seconds <= 120:
            raise ValueError("The Apigee timeout must be above 0 and at most 120 seconds")
        if not 1 <= self.max_batch_records <= 500:
            raise ValueError("The batch size must be between 1 and 500 records")
        if self.apigee_base_url and not self.apigee_base_url.startswith("https://"):
            raise ValueError("The Apigee base URL must use https")

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "KocSettings":
        env = os.environ if env is None else env
        project = (
            _text(env, PREFIX + "BQ_PROJECT")
            or _text(env, "GOOGLE_CLOUD_PROJECT")
            or _text(env, "GCP_PROJECT_ID")
            or _text(env, "PROJECT_ID")
        )
        return cls(
            source_enabled=_flag(env, PREFIX + "SOURCE_ENABLED"),
            bq_project=project,
            bq_dataset=_text(env, PREFIX + "BQ_DATASET") or "HRSilver",
            bq_location=_text(env, PREFIX + "BQ_LOCATION") or "me-central1",
            bq_timeout_seconds=_float(env, PREFIX + "BQ_TIMEOUT_SECONDS", 120.0),
            writeback_enabled=_flag(env, PREFIX + "WRITEBACK_ENABLED"),
            apigee_base_url=(_text(env, PREFIX + "APIGEE_BASE_URL") or UAT_APIGEE_BASE_URL).rstrip("/"),
            apigee_api_key=_text(env, PREFIX + "APIGEE_API_KEY") or None,
            apigee_timeout_seconds=_float(env, PREFIX + "APIGEE_TIMEOUT_SECONDS", 55.0),
            max_batch_records=_int(env, PREFIX + "MAX_BATCH_RECORDS") or 50,
            screener_id=_text(env, PREFIX + "SCREENER_ID"),
            sync_advert_id=_int(env, PREFIX + "SYNC_ADVERT_ID"),
            sync_vacancy_id=_int(env, PREFIX + "SYNC_VACANCY_ID"),
            sync_applicant_status=_text(env, PREFIX + "SYNC_APPLICANT_STATUS"),
        )

    def problems(self) -> List[str]:
        found: List[str] = []
        if self.source_enabled and not self.bq_project:
            found.append(f"{PREFIX}BQ_PROJECT (or GOOGLE_CLOUD_PROJECT) is not set")
        if self.writeback_enabled and not self.apigee_api_key:
            found.append(f"{PREFIX}APIGEE_API_KEY is not set")
        if self.writeback_enabled and not self.screener_id:
            found.append(f"{PREFIX}SCREENER_ID (the Oracle user decisions are sent as) is not set")
        if self.writeback_enabled and not self.source_ready:
            found.append("Sending decisions needs KOC data switched on too: they are checked against KOC's lists")
        return found

    @property
    def source_ready(self) -> bool:
        return self.source_enabled and bool(self.bq_project)

    @property
    def writeback_ready(self) -> bool:
        return (
            self.writeback_enabled
            and bool(self.apigee_api_key)
            and bool(self.apigee_base_url)
            and bool(self.screener_id)
            and self.source_ready
        )
