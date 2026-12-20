from __future__ import annotations

import dataclasses
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Sequence

import httpx

from talentdesk.domain.local_hiring.oracle import (
    ACCEPTED,
    ANSWERED,
    BAD_REPLY,
    CALL_ERROR,
    CALL_REFUSED,
    HTTP_ERROR,
    NOT_SENT,
    REFUSED,
    TIMEOUT,
    TRANSPORT_ERROR,
    UNAUTHORIZED,
    UNKNOWN,
    UNREACHABLE,
    UPDATE_GPA,
    UPDATE_STATUS,
    CallResult,
    GpaRecord,
    Key,
    RecordResult,
    StatusRecord,
    WritebackRecord,
    validate_request,
)
from talentdesk.koc_settings import KocSettings

logger = logging.getLogger("talentdesk.adapters.outbound.koc.writeback")

_XML_CODE = re.compile(r"<(?:\w+:)?ErrorCode>\s*(.*?)\s*</(?:\w+:)?ErrorCode>", re.S)
_XML_MESSAGE = re.compile(r"<(?:\w+:)?ErrorMessage>\s*(.*?)\s*</(?:\w+:)?ErrorMessage>", re.S)
_MESSAGE_LIMIT = 500
_REPLY_LIMIT = 2000


def build_body(operation: str, screener_id: str, flag: str, records: Sequence[WritebackRecord]) -> bytes:
    inner = {
        "screenerId": screener_id,
        "screenerReviewerFlag": flag,
        "applicants": [record.to_json() for record in records],
    }
    return json.dumps({f"{operation}Input": json.dumps(inner)}).encode("utf-8")


def preview_request(
    settings: KocSettings,
    operation: str,
    screener_id: str,
    flag: str,
    records: Sequence[WritebackRecord],
) -> Dict[str, Any]:
    validate_request(operation, screener_id, flag, records, settings.max_batch_records)
    body = json.loads(build_body(operation, screener_id, flag, records))
    return {
        "method": "POST",
        "url": f"{settings.apigee_base_url}/{operation}",
        "headers": {"x-api-key": "(hidden)", "content-type": "application/json"},
        "body": body,
        "request": json.loads(body[f"{operation}Input"]),
    }


def _clean(message: Any) -> Optional[str]:
    if message is None:
        return None
    text = " ".join(str(message).split())
    return text[:_MESSAGE_LIMIT] or None


def _json(text: Any) -> Any:
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _gateway_fault(text: str) -> Optional[str]:
    body = _json(text)
    fault = body.get("fault") if isinstance(body, dict) else None
    if not isinstance(fault, dict):
        return None
    detail = fault.get("detail") if isinstance(fault.get("detail"), dict) else {}
    parts = [fault.get("faultstring"), detail.get("errorcode"), detail.get("reason")]
    return _clean(" / ".join(str(p) for p in parts if p))


def _every(
    operation: str,
    call_outcome: str,
    keys: Sequence[Key],
    record_outcome: str,
    *,
    http_status: Optional[int] = None,
    message: Optional[str] = None,
    error_code: Optional[str] = None,
) -> CallResult:
    return CallResult(
        operation=operation,
        outcome=call_outcome,
        records=tuple(RecordResult(tuple(k), record_outcome, message) for k in keys),
        http_status=http_status,
        message=message,
        error_code=error_code,
    )


def _read_output(operation: str, output: Any, keys: Sequence[Key]) -> CallResult:
    if not isinstance(output, dict) or not isinstance(output.get("applicants"), list):
        return _every(
            operation, BAD_REPLY, keys, UNKNOWN, http_status=200, message="Oracle's answer has no applicants list"
        )
    items = [item for item in output["applicants"] if isinstance(item, dict)]
    key_names = ("assignmentId", "vacancyId") if operation == UPDATE_STATUS else ("personId",)
    if items and all(all(item.get(name) is None for name in key_names) for item in items):
        message = _clean(next((item.get("errorMessage") for item in items if item.get("errorMessage")), None))
        return _every(operation, CALL_REFUSED, keys, REFUSED, http_status=200, message=message or "Refused by Oracle")
    answered: Dict[Key, Dict[str, Any]] = {}
    for item in items:
        try:
            answered[tuple(int(item[name]) for name in key_names)] = item
        except (KeyError, TypeError, ValueError):
            continue
    records: List[RecordResult] = []
    for key in keys:
        item = answered.get(tuple(key))
        if item is None:
            records.append(RecordResult(tuple(key), UNKNOWN, "Not in Oracle's answer"))
        elif item.get("status") == "S":
            records.append(RecordResult(tuple(key), ACCEPTED, _clean(item.get("errorMessage"))))
        elif item.get("status") == "E":
            records.append(RecordResult(tuple(key), REFUSED, _clean(item.get("errorMessage")) or "Refused by Oracle"))
        else:
            records.append(RecordResult(tuple(key), UNKNOWN, f"Unrecognised status {item.get('status')!r}"))
    return CallResult(operation=operation, outcome=ANSWERED, records=tuple(records), http_status=200)


def read_reply(operation: str, http_status: int, text: str, keys: Sequence[Key]) -> CallResult:
    if http_status in (401, 403):
        message = _gateway_fault(text) or "The gateway refused the API key"
        return _every(operation, UNAUTHORIZED, keys, NOT_SENT, http_status=http_status, message=message)
    if http_status == 504:
        message = _gateway_fault(text) or "Gateway timeout"
        return _every(operation, TIMEOUT, keys, UNKNOWN, http_status=504, message=f"{message}; SOA may still apply it")
    if http_status != 200:
        message = _gateway_fault(text) or _clean(text) or f"HTTP {http_status}"
        return _every(operation, HTTP_ERROR, keys, UNKNOWN, http_status=http_status, message=message)
    body = _json(text)
    if isinstance(body, dict):
        output_field = f"{operation}Output"
        if output_field in body:
            output = body[output_field]
            return _read_output(operation, _json(output) if isinstance(output, str) else output, keys)
        error = body.get("Error")
        if isinstance(error, dict):
            code = _clean(error.get("ErrorCode"))
            return _every(
                operation,
                CALL_ERROR,
                keys,
                REFUSED,
                http_status=200,
                message=_clean(error.get("ErrorMessage")) or "Oracle error",
                error_code=code,
            )
    code_match = _XML_CODE.search(text or "")
    message_match = _XML_MESSAGE.search(text or "")
    if code_match or message_match:
        return _every(
            operation,
            CALL_ERROR,
            keys,
            REFUSED,
            http_status=200,
            message=_clean(message_match.group(1) if message_match else None) or "Oracle error",
            error_code=_clean(code_match.group(1) if code_match else None),
        )
    return _every(operation, BAD_REPLY, keys, UNKNOWN, http_status=200, message="The reply was not in a known shape")


class ApigeeWriteback:
    def __init__(self, settings: KocSettings, *, client: Optional[httpx.AsyncClient] = None) -> None:
        if not settings.apigee_api_key:
            raise ValueError("The Apigee key is not set (CV_REC_KOC_APIGEE_API_KEY)")
        if not settings.apigee_base_url:
            raise ValueError("The Apigee base URL is not set (CV_REC_KOC_APIGEE_BASE_URL)")
        self._settings = settings
        self._client = client

    def url(self, operation: str) -> str:
        return f"{self._settings.apigee_base_url}/{operation}"

    async def update_status(self, screener_id: str, flag: str, records: Sequence[StatusRecord]) -> CallResult:
        return await self._call(UPDATE_STATUS, screener_id, flag, list(records))

    async def update_gpa(self, screener_id: str, flag: str, records: Sequence[GpaRecord]) -> CallResult:
        return await self._call(UPDATE_GPA, screener_id, flag, list(records))

    async def _call(self, operation: str, screener_id: str, flag: str, records: List[WritebackRecord]) -> CallResult:
        validate_request(operation, screener_id, flag, records, self._settings.max_batch_records)
        return await self._send(operation, build_body(operation, screener_id, flag, records), [r.key for r in records])

    async def _send(self, operation: str, body: bytes, keys: Sequence[Key]) -> CallResult:
        s = self._settings
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(s.apigee_timeout_seconds, connect=10.0), follow_redirects=False
        )
        headers = {
            "x-api-key": s.apigee_api_key or "",
            "content-type": "application/json",
            "accept": "application/json",
        }
        started = time.monotonic()
        try:
            try:
                response = await client.post(self.url(operation), content=body, headers=headers)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                result = _every(
                    operation,
                    UNREACHABLE,
                    keys,
                    NOT_SENT,
                    message=f"The gateway could not be reached ({exc.__class__.__name__})",
                )
            except httpx.TimeoutException:
                result = _every(operation, TIMEOUT, keys, UNKNOWN, message="No answer in time; SOA may still apply it")
            except httpx.HTTPError as exc:
                result = _every(
                    operation,
                    TRANSPORT_ERROR,
                    keys,
                    UNKNOWN,
                    message=f"The connection broke ({exc.__class__.__name__}); SOA may still apply it",
                )
            else:
                result = read_reply(operation, response.status_code, response.text, keys)
                result = dataclasses.replace(result, reply_excerpt=(response.text or "")[:_REPLY_LIMIT] or None)
        finally:
            if client is not self._client:
                await client.aclose()
        result = dataclasses.replace(result, elapsed_ms=int((time.monotonic() - started) * 1000))
        logger.info(
            "koc.writeback %s outcome=%s http=%s records=%s ms=%d",
            operation,
            result.outcome,
            result.http_status,
            result.counts(),
            result.elapsed_ms,
        )
        return result
