import asyncio
import json
from decimal import Decimal

import httpx
import pytest

from talentdesk.adapters.outbound.koc.bigquery import BigQueryError, KocBigQuery, query_parameter
from talentdesk.koc_settings import KocSettings

SETTINGS = KocSettings(source_enabled=True, bq_project="test-project")
QUERY_URL = "https://bigquery.googleapis.com/bigquery/v2/projects/test-project/queries"


async def _token() -> str:
    return "test-token"


def _client(handler, retry_delays=(0, 0)) -> KocBigQuery:
    return KocBigQuery(
        SETTINGS,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        token=_token,
        retry_delays=retry_delays,
    )


def _schema(*fields):
    return {
        "fields": [
            {"name": name, "type": kind, **extra} for name, kind, *rest in fields for extra in [rest[0] if rest else {}]
        ]
    }


def _cells(*values):
    return {"f": [{"v": v} for v in values]}


def test_sends_a_named_parameter_query_with_the_service_token():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"jobComplete": True, "schema": _schema(("N", "INTEGER")), "rows": [_cells("1")]}
        )

    rows = asyncio.run(
        _client(handler).query("SELECT 1 AS N WHERE x = @a", {"a": 7, "ids": [3, 1], "status": "Active Application"})
    )
    assert rows == [{"N": 1}]
    request = seen[0]
    assert request.method == "POST" and str(request.url) == QUERY_URL
    assert request.headers["authorization"] == "Bearer test-token"
    body = json.loads(request.content)
    assert body["useLegacySql"] is False and body["location"] == "me-central1"
    assert body["parameterMode"] == "NAMED"
    params = {p["name"]: p for p in body["queryParameters"]}
    assert params["a"]["parameterType"] == {"type": "INT64"} and params["a"]["parameterValue"] == {"value": "7"}
    assert params["ids"]["parameterType"] == {"type": "ARRAY", "arrayType": {"type": "INT64"}}
    assert params["ids"]["parameterValue"] == {"arrayValues": [{"value": "3"}, {"value": "1"}]}
    assert params["status"]["parameterType"] == {"type": "STRING"}


def test_decodes_each_column_type():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "jobComplete": True,
                "schema": _schema(
                    ("ID", "INTEGER"),
                    ("BIG", "BIGNUMERIC"),
                    ("RATE", "FLOAT"),
                    ("OK", "BOOLEAN"),
                    ("WHEN", "DATETIME"),
                    ("NAME", "STRING"),
                    ("AT", "TIMESTAMP"),
                    ("TAGS", "STRING", {"mode": "REPEATED"}),
                ),
                "rows": [
                    {
                        "f": [
                            {"v": "423378"},
                            {"v": "3754644"},
                            {"v": "3.5"},
                            {"v": "true"},
                            {"v": "2024-11-04T09:18:34"},
                            {"v": None},
                            {"v": "1.7330112E9"},
                            {"v": [{"v": "a"}, {"v": "b"}]},
                        ]
                    }
                ],
            },
        )

    [row] = asyncio.run(_client(handler).query("SELECT ..."))
    assert row["ID"] == 423378
    assert row["BIG"] == Decimal("3754644")
    assert row["RATE"] == 3.5 and row["OK"] is True
    assert row["WHEN"] == "2024-11-04T09:18:34"
    assert row["NAME"] is None
    assert row["AT"].startswith("2024-12-01T") and row["AT"].endswith("+00:00")
    assert row["TAGS"] == ["a", "b"]


def test_waits_for_a_slow_job_then_reads_every_page():
    calls = []

    def handler(request):
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(
                200, json={"jobComplete": False, "jobReference": {"jobId": "job_1", "location": "me-central1"}}
            )
        page = request.url.params.get("pageToken")
        if page is None:
            return httpx.Response(
                200,
                json={
                    "jobComplete": True,
                    "schema": _schema(("N", "INTEGER")),
                    "rows": [_cells("1"), _cells("2")],
                    "pageToken": "p2",
                },
            )
        assert page == "p2"
        return httpx.Response(
            200, json={"jobComplete": True, "schema": _schema(("N", "INTEGER")), "rows": [_cells("3")]}
        )

    rows = asyncio.run(_client(handler).query("SELECT N"))
    assert [r["N"] for r in rows] == [1, 2, 3]
    gets = [c for c in calls if c.method == "GET"]
    assert len(gets) == 2
    assert gets[0].url.path.endswith("/projects/test-project/queries/job_1")
    assert gets[0].url.params["location"] == "me-central1"


def test_a_refused_query_raises_with_bigquerys_reason():
    def handler(request):
        return httpx.Response(403, json={"error": {"message": "Access Denied: Table HRSilver.X"}})

    with pytest.raises(BigQueryError) as caught:
        asyncio.run(_client(handler).query("SELECT 1"))
    assert caught.value.status == 403
    assert "Access Denied" in str(caught.value)


def test_too_many_rows_raises_instead_of_cutting_silently():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "jobComplete": True,
                "jobReference": {"jobId": "j"},
                "schema": _schema(("N", "INTEGER")),
                "rows": [_cells("1"), _cells("2")],
                "pageToken": "more",
            },
        )

    with pytest.raises(BigQueryError, match="more than 2 rows"):
        asyncio.run(_client(handler).query("SELECT N", max_rows=2))


def test_unreachable_bigquery_raises_after_three_attempts():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("down")

    with pytest.raises(BigQueryError, match="could not be reached"):
        asyncio.run(_client(handler).query("SELECT 1"))
    assert len(calls) == 3


def test_a_dropped_connection_is_tried_again():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("slow network")
        return httpx.Response(
            200, json={"jobComplete": True, "schema": _schema(("N", "INTEGER")), "rows": [_cells("1")]}
        )

    assert asyncio.run(_client(handler).query("SELECT 1")) == [{"N": 1}]
    assert len(calls) == 2


def test_a_temporary_server_error_is_tried_again_but_a_refusal_is_not():
    answers = [httpx.Response(503, text="busy"), httpx.Response(200, json={"jobComplete": True, "rows": []})]
    assert asyncio.run(_client(lambda r: answers.pop(0)).query("SELECT 1")) == []

    calls = []

    def refuse(request):
        calls.append(request)
        return httpx.Response(400, json={"error": {"message": "Syntax error"}})

    with pytest.raises(BigQueryError, match="Syntax error"):
        asyncio.run(_client(refuse).query("SELECT"))
    assert len(calls) == 1


def test_no_retry_when_the_delays_are_empty():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503, text="busy")

    with pytest.raises(BigQueryError) as caught:
        asyncio.run(_client(handler, retry_delays=()).query("SELECT 1"))
    assert caught.value.status == 503 and len(calls) == 1


def test_table_names_are_checked_and_qualified():
    bq = _client(lambda r: httpx.Response(200, json={}))
    assert bq.table("XXKOC_FAI_REC_DOCS_V") == "`test-project.HRSilver.XXKOC_FAI_REC_DOCS_V`"
    with pytest.raises(ValueError):
        bq.table("X; DROP TABLE")


def test_a_project_is_required():
    with pytest.raises(ValueError):
        KocBigQuery(KocSettings())


@pytest.mark.parametrize(
    "value, kind",
    [(True, "BOOL"), (5, "INT64"), (2.5, "FLOAT64"), (Decimal("3.2"), "BIGNUMERIC"), ("x", "STRING")],
)
def test_parameter_types(value, kind):
    assert query_parameter("p", value)["parameterType"] == {"type": kind}


@pytest.mark.parametrize("name, value", [("p", []), ("p", [1, "a"]), ("bad name", 1), ("p", None)])
def test_bad_parameters_are_refused(name, value):
    with pytest.raises(ValueError):
        query_parameter(name, value)
