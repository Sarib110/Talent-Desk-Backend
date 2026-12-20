from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from talentdesk.koc_settings import KocSettings

logger = logging.getLogger("talentdesk.adapters.outbound.koc.bigquery")

API_ROOT = "https://bigquery.googleapis.com/bigquery/v2"
PAGE_ROWS = 10_000
WAIT_MS = 20_000
DEFAULT_MAX_ROWS = 200_000

RETRY_DELAYS: Tuple[float, ...] = (0.5, 1.5)
"""Waits before the 2nd and 3rd attempt of a request that failed in transit or with a temporary server error. Every
query here is read-only, so repeating one is safe."""
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

_NAME = re.compile(r"^[A-Za-z0-9_]+$")

TokenProvider = Callable[[], Awaitable[str]]


class BigQueryError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class GoogleToken:
    def __init__(self) -> None:
        self._credentials: Any = None
        self._lock = asyncio.Lock()

    async def __call__(self) -> str:
        async with self._lock:
            if self._credentials is None:
                from talentdesk.adapters.outbound.gcp_auth import get_credentials

                self._credentials, _ = await asyncio.to_thread(get_credentials)
            if not self._credentials.valid:
                import google.auth.transport.requests

                await asyncio.to_thread(self._credentials.refresh, google.auth.transport.requests.Request())
            return str(self._credentials.token)


def query_parameter(name: str, value: Any) -> Dict[str, Any]:
    if not _NAME.match(name):
        raise ValueError(f"Invalid parameter name: {name!r}")
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if not items:
            raise ValueError(f"Parameter {name!r} is an empty list")
        kinds = {_scalar_type(item) for item in items}
        if len(kinds) != 1:
            raise ValueError(f"Parameter {name!r} mixes value types")
        return {
            "name": name,
            "parameterType": {"type": "ARRAY", "arrayType": {"type": kinds.pop()}},
            "parameterValue": {"arrayValues": [{"value": _scalar_value(item)} for item in items]},
        }
    return {
        "name": name,
        "parameterType": {"type": _scalar_type(value)},
        "parameterValue": {"value": _scalar_value(value)},
    }


def _scalar_type(value: Any) -> str:
    if isinstance(value, bool):
        return "BOOL"
    if isinstance(value, int):
        return "INT64"
    if isinstance(value, float):
        return "FLOAT64"
    if isinstance(value, Decimal):
        return "BIGNUMERIC"
    if isinstance(value, datetime):
        return "DATETIME"
    if isinstance(value, date):
        return "DATE"
    if isinstance(value, str):
        return "STRING"
    raise ValueError(f"Unsupported query parameter type: {type(value).__name__}")


def _scalar_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def decode_cell(value: Any, field: Mapping[str, Any]) -> Any:
    if field.get("mode") == "REPEATED":
        return [_decode_scalar(item.get("v") if isinstance(item, dict) else item, field) for item in (value or [])]
    return _decode_scalar(value, field)


def _decode_scalar(value: Any, field: Mapping[str, Any]) -> Any:
    if value is None:
        return None
    kind = str(field.get("type") or "STRING").upper()
    if kind in ("INTEGER", "INT64"):
        return int(value)
    if kind in ("FLOAT", "FLOAT64"):
        return float(value)
    if kind in ("NUMERIC", "BIGNUMERIC", "DECIMAL", "BIGDECIMAL"):
        return Decimal(str(value))
    if kind in ("BOOLEAN", "BOOL"):
        return str(value).lower() == "true"
    if kind == "TIMESTAMP":
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    if kind in ("RECORD", "STRUCT"):
        cells = value.get("f", []) if isinstance(value, dict) else []
        return {sub["name"]: decode_cell(cell.get("v"), sub) for sub, cell in zip(field.get("fields") or [], cells)}
    return value


def _row(raw: Mapping[str, Any], fields: List[Mapping[str, Any]]) -> Dict[str, Any]:
    return {field["name"]: decode_cell(cell.get("v"), field) for field, cell in zip(fields, raw.get("f") or [])}


def _rows(reply: Mapping[str, Any], fields: List[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [_row(raw, fields) for raw in reply.get("rows") or []]


def _error_message(response: httpx.Response) -> str:
    message: Optional[str] = None
    try:
        body = response.json()
        if isinstance(body, dict):
            message = (body.get("error") or {}).get("message")
    except ValueError:
        message = None
    detail = (message or response.text or "").strip()[:300]
    return f"BigQuery answered HTTP {response.status_code}: {detail}"


class KocBigQuery:
    def __init__(
        self,
        settings: KocSettings,
        *,
        client: Optional[httpx.AsyncClient] = None,
        token: Optional[TokenProvider] = None,
        retry_delays: Sequence[float] = RETRY_DELAYS,
    ) -> None:
        if not settings.bq_project:
            raise ValueError("No BigQuery project is configured (CV_REC_KOC_BQ_PROJECT or GOOGLE_CLOUD_PROJECT)")
        self._settings = settings
        self._client = client
        self._token: TokenProvider = token or GoogleToken()
        self._retry_delays = tuple(retry_delays)

    @property
    def settings(self) -> KocSettings:
        return self._settings

    def table(self, name: str) -> str:
        if not _NAME.match(name):
            raise ValueError(f"Invalid table name: {name!r}")
        s = self._settings
        return f"`{s.bq_project}.{s.bq_dataset}.{name}`"

    async def query(
        self,
        sql: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
    ) -> List[Dict[str, Any]]:
        s = self._settings
        client = self._client or httpx.AsyncClient(timeout=httpx.Timeout(s.bq_timeout_seconds, connect=10.0))
        started = time.monotonic()
        try:
            body: Dict[str, Any] = {
                "query": sql,
                "useLegacySql": False,
                "location": s.bq_location,
                "timeoutMs": WAIT_MS,
                "maxResults": PAGE_ROWS,
            }
            if params:
                body["parameterMode"] = "NAMED"
                body["queryParameters"] = [query_parameter(name, value) for name, value in params.items()]
            reply = await self._request(client, "POST", f"{API_ROOT}/projects/{s.bq_project}/queries", json_body=body)
            job = reply.get("jobReference") or {}
            while not reply.get("jobComplete"):
                if time.monotonic() - started > s.bq_timeout_seconds:
                    raise BigQueryError("The BigQuery query did not finish in time")
                reply = await self._results(client, job, None)
            fields = list((reply.get("schema") or {}).get("fields") or [])
            rows = await asyncio.to_thread(_rows, reply, fields)
            page = reply.get("pageToken")
            while page:
                if len(rows) >= max_rows:
                    raise BigQueryError(f"The query returned more than {max_rows} rows")
                reply = await self._results(client, job, page)
                fields = list((reply.get("schema") or {}).get("fields") or fields)
                rows.extend(await asyncio.to_thread(_rows, reply, fields))
                page = reply.get("pageToken")
            if len(rows) > max_rows:
                raise BigQueryError(f"The query returned more than {max_rows} rows")
            logger.info("koc.bigquery.query rows=%d ms=%d", len(rows), int((time.monotonic() - started) * 1000))
            return rows
        finally:
            if client is not self._client:
                await client.aclose()

    async def _results(
        self, client: httpx.AsyncClient, job: Mapping[str, Any], page_token: Optional[str]
    ) -> Dict[str, Any]:
        job_id = job.get("jobId")
        if not job_id:
            raise BigQueryError("BigQuery did not return a job reference")
        params = {
            "location": str(job.get("location") or self._settings.bq_location),
            "timeoutMs": str(WAIT_MS),
            "maxResults": str(PAGE_ROWS),
        }
        if page_token:
            params["pageToken"] = page_token
        url = f"{API_ROOT}/projects/{self._settings.bq_project}/queries/{job_id}"
        return await self._request(client, "GET", url, query_params=params)

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        json_body: Optional[Mapping[str, Any]] = None,
        query_params: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        attempts = len(self._retry_delays) + 1
        response: Optional[httpx.Response] = None
        for attempt in range(attempts):
            headers = {"Authorization": f"Bearer {await self._token()}"}
            last = attempt == attempts - 1
            try:
                response = await client.request(method, url, json=json_body, params=query_params, headers=headers)
            except httpx.TransportError as exc:
                if last:
                    raise BigQueryError(f"BigQuery could not be reached ({exc.__class__.__name__})") from exc
                logger.warning("koc.bigquery.retry attempt=%d error=%s", attempt + 1, exc.__class__.__name__)
                await asyncio.sleep(self._retry_delays[attempt])
                continue
            except httpx.HTTPError as exc:
                raise BigQueryError(f"BigQuery could not be reached ({exc.__class__.__name__})") from exc
            if response.status_code in _RETRY_STATUSES and not last:
                logger.warning("koc.bigquery.retry attempt=%d status=%d", attempt + 1, response.status_code)
                await asyncio.sleep(self._retry_delays[attempt])
                continue
            break
        assert response is not None
        if response.status_code != 200:
            raise BigQueryError(_error_message(response), status=response.status_code)
        try:
            data = await asyncio.to_thread(response.json)
        except ValueError as exc:
            raise BigQueryError("BigQuery answered with something that is not JSON") from exc
        if not isinstance(data, dict):
            raise BigQueryError("BigQuery answered with an unexpected shape")
        return data
