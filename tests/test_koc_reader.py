import asyncio
import base64
from decimal import Decimal

import pytest

from talentdesk.adapters.outbound.koc import reader as r
from talentdesk.domain.local_hiring import documents


class _StubBigQuery:
    def __init__(self, rows_by_view=None):
        self.calls = []
        self.rows_by_view = rows_by_view or {}

    def table(self, name):
        return f"`p.HRSilver.{name}`"

    async def query(self, sql, params=None, **_):
        self.calls.append((sql, params))
        for view, rows in self.rows_by_view.items():
            if f".{view}`" in sql:
                return [dict(row) for row in rows]
        return []


def _run(coro):
    return asyncio.run(coro)


def test_listing_documents_never_names_the_content_column():
    bq = _StubBigQuery()
    _run(r.KocReader(bq).documents([5, 3, 5]))
    sql, params = bq.calls[0]
    assert "DOCUMENT_CLOB" not in sql
    assert "PERSON_ID IN UNNEST(@person_ids)" in sql
    assert params == {"person_ids": [3, 5]}


def test_document_contents_reads_the_files_for_a_whole_batch_once():
    bq = _StubBigQuery()
    _run(r.KocReader(bq).document_contents([7, 8]))
    assert len(bq.calls) == 1
    sql, params = bq.calls[0]
    assert "DOCUMENT_CLOB" in sql and "LENGTH(DOCUMENT_CLOB) > 0" in sql
    assert params == {"person_ids": [7, 8]}


def test_no_people_means_no_query():
    bq = _StubBigQuery()
    assert _run(r.KocReader(bq).documents([])) == []
    assert _run(r.KocReader(bq).document_contents([])) == []
    assert _run(r.KocReader(bq).gpa_details()) == []
    assert bq.calls == []


def test_applicants_need_a_filter_so_nothing_pulls_every_application():
    with pytest.raises(ValueError):
        _run(r.KocReader(_StubBigQuery()).applicants())
    with pytest.raises(ValueError):
        _run(r.KocReader(_StubBigQuery()).applicants(statuses=["Active Application"]))
    with pytest.raises(ValueError):
        _run(r.KocReader(_StubBigQuery()).vacancies())


def test_applicants_of_the_demo_vacancy_with_ids_as_whole_numbers():
    bq = _StubBigQuery(
        {r.APPLICANTS: [{"ASSIGNMENT_ID": 1001, "PERSON_ID": 2001, "ADVERTISEMENT_ID": Decimal("3754644")}]}
    )
    rows = _run(r.KocReader(bq).applicants(advert_id=3754644, vacancy_id=64664, statuses=["Active Application"]))
    sql, params = bq.calls[0]
    assert "ADVERTISEMENT_ID = @advert_id" in sql and "VACANCY_ID = @vacancy_id" in sql
    assert "APPLICANT_STATUS IN UNNEST(@statuses)" in sql
    assert params == {"advert_id": 3754644, "vacancy_id": 64664, "statuses": ["Active Application"]}
    assert rows[0]["ADVERTISEMENT_ID"] == 3754644 and isinstance(rows[0]["ADVERTISEMENT_ID"], int)
    for column in ("ASSIGNMENT_ID", "PERSON_ID", "WF_CURRENT_STATUS", "NATIONAL_IDENTIFIER"):
        assert column in sql


def test_vacancy_read_carries_requirements_and_document_flags():
    bq = _StubBigQuery()
    _run(r.KocReader(bq).vacancies(vacancy_ids=[64664]))
    sql, _ = bq.calls[0]
    for column in (
        "MINIMUM_GPA",
        "MAXIMUM_AGE",
        "NATIONALITY",
        "REQUIRED_EDUCATION_MAJOR1",
        *documents.VACANCY_DOCUMENT_COLUMNS,
    ):
        assert column in sql


def test_lookups_become_plain_lists():
    bq = _StubBigQuery(
        {
            r.STATUS_LIST: [{"USER_STATUS": "Suitable"}, {"USER_STATUS": "Unsuitable"}],
            r.UNSUITABLE_REASONS: [
                {"REASON_ENGLISH": "Non Kuwaiti applicant", "REASON_ARABIC": "غير كويتي", "RECRUITMENT_TYPE": "Local"}
            ],
            r.COUNTRIES: [{"COUNTRY": "Kuwait"}],
            r.UNIVERSITIES: [{"COUNTRY": "Kuwait", "UNIVERSITY": "Kuwait University"}],
            r.QUALIFICATION_CATEGORIES: [{"QUAL_CATEGORY": "BUSINESS"}],
            r.QUALIFICATION_TYPES: [{"QUALIFICATION_TYPE": "06 - Degree"}],
            r.QUALIFICATION_MAJORS: [{"QUAL_MAJOR": "BUSINESS ADMINISTRATION", "QUAL_CATEGORY": "BUSINESS"}],
        }
    )
    lookups = _run(r.KocReader(bq).lookups())
    assert lookups["statuses"] == ["Suitable", "Unsuitable"]
    assert lookups["unsuitable_reasons"] == [
        {"english": "Non Kuwaiti applicant", "arabic": "غير كويتي", "recruitment_type": "Local"}
    ]
    assert lookups["countries"] == ["Kuwait"]
    assert lookups["universities"] == [{"country": "Kuwait", "university": "Kuwait University"}]
    assert lookups["qualification_types"] == ["06 - Degree"]
    assert lookups["qualification_majors"] == [{"major": "BUSINESS ADMINISTRATION", "category": "BUSINESS"}]


def test_employee_lookup_reads_only_the_ids():
    bq = _StubBigQuery({r.EMPLOYEES: [{"PERSON_ID": 1, "KOCNO": "100", "EMAIL_ADDRESS": "a@kockw.com"}]})
    found = _run(r.KocReader(bq).employee_by_email(" A@KOCKW.com "))
    sql, params = bq.calls[0]
    assert sql.startswith("SELECT PERSON_ID, KOCNO, EMAIL_ADDRESS FROM")
    assert params == {"email": "A@KOCKW.com"}
    assert found["PERSON_ID"] == 1
    assert _run(r.KocReader(_StubBigQuery()).employee_by_email("  ")) is None


PDF = b"%PDF-1.4\n%test\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


def _oracle_lines(data: bytes, width: int = 64) -> str:
    text = base64.b64encode(data).decode()
    return "\r\n".join(text[i : i + width] for i in range(0, len(text), width))


def test_decodes_oracles_line_broken_base64():
    assert documents.decode_document_clob(_oracle_lines(PDF)) == (PDF, "application/pdf")


def test_decodes_a_data_uri_and_the_url_safe_alphabet():
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(250))
    assert documents.decode_document_clob("data:image/png;base64," + base64.b64encode(png).decode()) == (
        png,
        "image/png",
    )
    assert documents.decode_document_clob(base64.urlsafe_b64encode(png).decode()) == (png, "image/png")


@pytest.mark.parametrize("value", [None, "", "   ", "not base64 !!"])
def test_empty_or_undecodable_content_is_none(value):
    assert documents.decode_document_clob(value) is None


@pytest.mark.parametrize(
    "data, mime",
    [
        (b"plain text, not a file", "text/plain"),
        (b"GIF89a" + bytes(40), "image/gif"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(40), "application/msword"),
        (bytes([0, 1, 2, 3, 250, 251, 252, 253]) * 8, "application/octet-stream"),
    ],
)
def test_every_decoded_file_is_kept_with_the_type_its_bytes_show(data, mime):
    assert documents.decode_document_clob(base64.b64encode(data).decode()) == (data, mime)
