import asyncio
import json
import re
from datetime import date

import httpx
import pytest

from talentdesk.adapters.outbound.koc import writeback as wb
from talentdesk.domain.local_hiring import oracle
from talentdesk.koc_settings import UAT_APIGEE_BASE_URL, KocSettings

KEY = "test-key-not-real"
SETTINGS = KocSettings(writeback_enabled=True, apigee_api_key=KEY)
SCREENER_ID = "screener@kockw.com"


def _status(assignment=1001, vacancy=2001, **overrides):
    values = dict(
        assignment_id=assignment,
        vacancy_id=vacancy,
        proposed_status="Suitable",
        effective_date=date(2026, 12, 3),
        rec_comment="proceed further",
        ai_score=92.5,
    )
    values.update(overrides)
    return oracle.StatusRecord(**values)


def _gpa(person=3001, **overrides):
    values = dict(
        person_id=person,
        gpa=3.5,
        grad_country="United States",
        university="Test University",
        graduation_date=date(2025, 6, 15),
        qualification_type="06 - Degree",
        qualification_category="BUSINESS",
        qualification_major="BUSINESS ADMINISTRATION",
    )
    values.update(overrides)
    return oracle.GpaRecord(**values)


class _Gateway:
    def __init__(self, status=200, body=None, raises=None):
        self.requests = []
        self.status, self.body, self.raises = status, body, raises

    def __call__(self, request):
        self.requests.append(request)
        if self.raises:
            raise self.raises
        text = self.body if isinstance(self.body, str) else json.dumps(self.body)
        return httpx.Response(self.status, text=text)

    def client(self):
        return wb.ApigeeWriteback(SETTINGS, client=httpx.AsyncClient(transport=httpx.MockTransport(self)))


def _output(operation, items):
    return {f"{operation}Output": json.dumps({"applicants": items})}


def _run(coro):
    return asyncio.run(coro)


def test_the_body_carries_the_request_as_text_in_the_input_field():
    body = json.loads(
        wb.build_body(
            oracle.UPDATE_STATUS,
            SCREENER_ID,
            "S",
            [
                _status(),
                _status(1002, proposed_status="Unsuitable", unsuitable_reason="Non Kuwaiti applicant", ai_score=48.75),
            ],
        )
    )
    assert list(body) == ["UpdateStatusInput"] and isinstance(body["UpdateStatusInput"], str)
    assert json.loads(body["UpdateStatusInput"]) == {
        "screenerId": SCREENER_ID,
        "screenerReviewerFlag": "S",
        "applicants": [
            {
                "assignmentId": 1001,
                "vacancyId": 2001,
                "proposedStatus": "Suitable",
                "recComment": "proceed further",
                "effectiveDate": "2026-12-03",
                "unsuitableReason": None,
                "reviewerAction": None,
                "aiScore": 92.5,
            },
            {
                "assignmentId": 1002,
                "vacancyId": 2001,
                "proposedStatus": "Unsuitable",
                "recComment": "proceed further",
                "effectiveDate": "2026-12-03",
                "unsuitableReason": "Non Kuwaiti applicant",
                "reviewerAction": None,
                "aiScore": 48.75,
            },
        ],
    }


def test_sends_to_the_operation_with_the_key():
    gateway = _Gateway(
        body=_output("UpdateStatus", [{"assignmentId": 1001, "vacancyId": 2001, "status": "S", "errorMessage": None}])
    )
    _run(gateway.client().update_status(SCREENER_ID, "S", [_status()]))
    [request] = gateway.requests
    assert request.method == "POST" and str(request.url) == f"{UAT_APIGEE_BASE_URL}/UpdateStatus"
    assert request.headers["x-api-key"] == KEY
    assert request.headers["content-type"] == "application/json"
    assert request.content == wb.build_body(oracle.UPDATE_STATUS, SCREENER_ID, "S", [_status()])


def test_an_accepted_record():
    gateway = _Gateway(
        body=_output("UpdateStatus", [{"assignmentId": 1001, "vacancyId": 2001, "status": "S", "errorMessage": None}])
    )
    result = _run(gateway.client().update_status(SCREENER_ID, "S", [_status()]))
    assert result.outcome == oracle.ANSWERED and result.all_accepted
    assert result.result_for((1001, 2001)).outcome == oracle.ACCEPTED


def test_oracle_refuses_records_with_its_reasons():
    gateway = _Gateway(
        body=_output(
            "UpdateStatus",
            [
                {
                    "assignmentId": 1001,
                    "vacancyId": 2001,
                    "status": "E",
                    "errorMessage": "Another request already exists and is currently pending",
                },
                {
                    "assignmentId": 1002,
                    "vacancyId": 2001,
                    "status": "E",
                    "errorMessage": "Applicant Status is Unsuitable, cannot process update status request",
                },
            ],
        )
    )
    result = _run(gateway.client().update_status(SCREENER_ID, "S", [_status(), _status(1002)]))
    assert result.outcome == oracle.ANSWERED and not result.all_accepted
    assert result.result_for((1001, 2001)).message == "Another request already exists and is currently pending"
    assert result.result_for((1002, 2001)).outcome == oracle.REFUSED
    assert result.counts() == {oracle.REFUSED: 2}


def test_an_unknown_screener_refuses_the_whole_call():
    gateway = _Gateway(
        body=_output(
            "UpdateStatus",
            [
                {
                    "assignmentId": None,
                    "vacancyId": None,
                    "status": "E",
                    "errorMessage": "Unable to get login user details",
                },
            ],
        )
    )
    result = _run(gateway.client().update_status("nobody@kockw.com", "S", [_status(), _status(1002)]))
    assert result.outcome == oracle.CALL_REFUSED
    assert result.message == "Unable to get login user details"
    assert {r.outcome for r in result.records} == {oracle.REFUSED}


def test_oracles_error_envelope_in_json():
    gateway = _Gateway(
        body={
            "Error": {
                "ErrorCode": "6550",
                "ErrorMessage": "ORA-06550: line 1, column 7:\nPLS-00201: identifier 'APPS.XXKOC_FAI_REC_SCR_HIR_PKG' must be declared\n",
            }
        }
    )
    result = _run(gateway.client().update_status(SCREENER_ID, "S", [_status()]))
    assert result.outcome == oracle.CALL_ERROR and result.error_code == "6550"
    assert "PLS-00201" in result.message
    assert result.records[0].outcome == oracle.REFUSED


def test_oracles_error_envelope_in_xml():
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?><UpdateStatusResponse xmlns="http://xmlns.kockw.com/kockw/xsd/FAIRecruitment/srv0109/v1.0">'
        "<Error><ErrorCode>6550</ErrorCode><ErrorMessage>ORA-06550: line 1, column 7:\nPLS-00201: identifier "
        "'APPS.XXKOC_FAI_REC_SCR_HIR_PKG' must be declared</ErrorMessage></Error></UpdateStatusResponse>"
    )
    result = _run(_Gateway(body=xml).client().update_status(SCREENER_ID, "S", [_status()]))
    assert result.outcome == oracle.CALL_ERROR and result.error_code == "6550"
    assert "PLS-00201" in result.message


def test_a_wrong_key_is_refused_and_nothing_reaches_soa():
    gateway = _Gateway(
        401, {"fault": {"faultstring": "Invalid ApiKey", "detail": {"errorcode": "oauth.v2.InvalidApiKey"}}}
    )
    result = _run(gateway.client().update_status(SCREENER_ID, "S", [_status()]))
    assert result.outcome == oracle.UNAUTHORIZED and result.http_status == 401
    assert "Invalid ApiKey" in result.message
    assert result.records[0].outcome == oracle.NOT_SENT


def test_a_gateway_timeout_leaves_records_unknown():
    gateway = _Gateway(
        504,
        {
            "fault": {
                "faultstring": "Gateway Timeout",
                "detail": {"errorcode": "messaging.adaptors.http.flow.GatewayTimeout", "reason": "TARGET_READ_TIMEOUT"},
            }
        },
    )
    result = _run(gateway.client().update_gpa(SCREENER_ID, "S", [_gpa()]))
    assert result.outcome == oracle.TIMEOUT and result.records[0].outcome == oracle.UNKNOWN
    assert "TARGET_READ_TIMEOUT" in result.message


def test_our_own_timeout_leaves_records_unknown():
    result = _run(_Gateway(raises=httpx.ReadTimeout("slow")).client().update_status(SCREENER_ID, "S", [_status()]))
    assert result.outcome == oracle.TIMEOUT and result.records[0].outcome == oracle.UNKNOWN


def test_an_unreachable_gateway_sends_nothing():
    result = _run(_Gateway(raises=httpx.ConnectError("no route")).client().update_status(SCREENER_ID, "S", [_status()]))
    assert result.outcome == oracle.UNREACHABLE and result.records[0].outcome == oracle.NOT_SENT


def test_a_record_missing_from_the_answer_is_unknown():
    gateway = _Gateway(
        body=_output("UpdateStatus", [{"assignmentId": 1001, "vacancyId": 2001, "status": "S", "errorMessage": None}])
    )
    result = _run(gateway.client().update_status(SCREENER_ID, "S", [_status(), _status(1002)]))
    assert result.result_for((1001, 2001)).outcome == oracle.ACCEPTED
    assert result.result_for((1002, 2001)).outcome == oracle.UNKNOWN


def test_an_unknown_reply_shape_is_unknown_not_accepted():
    result = _run(_Gateway(body={"something": "else"}).client().update_status(SCREENER_ID, "S", [_status()]))
    assert result.outcome == oracle.BAD_REPLY and result.records[0].outcome == oracle.UNKNOWN


def test_gpa_body_and_acceptance():
    gateway = _Gateway(body=_output("UpdateGPA", [{"personId": 3001, "status": "S", "errorMessage": None}]))
    result = _run(gateway.client().update_gpa(SCREENER_ID, "R", [_gpa(reviewer_action="A")]))
    assert result.all_accepted
    sent = json.loads(json.loads(gateway.requests[0].content)["UpdateGPAInput"])
    assert sent["screenerReviewerFlag"] == "R"
    assert sent["applicants"][0] == {
        "personId": 3001,
        "gpa": 3.5,
        "gradCountry": "United States",
        "university": "Test University",
        "graduationDate": "2025-06-15",
        "qualificationType": "06 - Degree",
        "qualificationCategory": "BUSINESS",
        "qualificationMajor": "BUSINESS ADMINISTRATION",
        "recComment": None,
        "reviewerAction": "A",
    }


@pytest.mark.parametrize(
    "operation, flag, records, problem",
    [
        (oracle.UPDATE_STATUS, "R", [_status()], "reviewerAction A (confirm) or SB"),
        (oracle.UPDATE_STATUS, "S", [_status(reviewer_action="A")], "carries no reviewerAction"),
        (oracle.UPDATE_STATUS, "S", [_status(proposed_status="Unsuitable")], "needs an unsuitableReason"),
        (oracle.UPDATE_STATUS, "S", [_status(rec_comment="مقبول")], "must be in English"),
        (oracle.UPDATE_STATUS, "S", [_status(), _status()], "appears 2 times"),
        (oracle.UPDATE_STATUS, "X", [_status()], "must be S (screener) or R"),
        (oracle.UPDATE_STATUS, "S", [_status(assignment=0)], "positive whole numbers"),
        (oracle.UPDATE_STATUS, "S", [_status(ai_score=120)], "between 0 and 100"),
        (oracle.UPDATE_STATUS, "S", [_gpa()], "takes StatusRecord"),
        (oracle.UPDATE_STATUS, "S", [], "at least one record"),
        (oracle.UPDATE_GPA, "S", [_gpa(gpa=0)], "gpa must be a number above 0"),
        (oracle.UPDATE_GPA, "S", [_gpa(university=" ")], "university is required"),
    ],
)
def test_requests_breaking_the_rules_are_never_sent(operation, flag, records, problem):
    gateway = _Gateway(body=_output(operation, []))
    client = gateway.client()
    call = client.update_status if operation == oracle.UPDATE_STATUS else client.update_gpa
    with pytest.raises(oracle.WritebackValidationError, match=re.escape(problem)):
        _run(call(SCREENER_ID, flag, records))
    assert gateway.requests == []


def test_more_records_than_a_batch_allows_are_refused():
    small = wb.ApigeeWriteback(KocSettings(apigee_api_key=KEY, max_batch_records=1))
    with pytest.raises(oracle.WritebackValidationError, match="at most 1 records"):
        _run(small.update_status(SCREENER_ID, "S", [_status(), _status(1002)]))


def test_an_empty_screener_is_refused():
    with pytest.raises(oracle.WritebackValidationError, match="screenerId is required"):
        _run(_Gateway().client().update_status(" ", "S", [_status()]))


def test_preview_shows_the_request_without_the_key():
    preview = wb.preview_request(SETTINGS, oracle.UPDATE_STATUS, SCREENER_ID, "S", [_status()])
    assert preview["url"] == f"{UAT_APIGEE_BASE_URL}/UpdateStatus"
    assert preview["headers"]["x-api-key"] == "(hidden)"
    assert KEY not in json.dumps(preview)
    assert preview["request"]["applicants"][0]["assignmentId"] == 1001


def test_the_client_needs_a_key():
    with pytest.raises(ValueError, match="CV_REC_KOC_APIGEE_API_KEY"):
        wb.ApigeeWriteback(KocSettings())
