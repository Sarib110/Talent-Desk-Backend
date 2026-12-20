import asyncio

import fitz
import pytest

from talentdesk.adapters.inbound.http import routes as cv_router
from talentdesk.adapters.inbound.http.auth import AuthenticatedUser
from talentdesk.adapters.outbound.documents import advert
from talentdesk.adapters.outbound.postgres import database as db
from talentdesk.domain.local_hiring import mapping, richtext

WORD_HTML = (
    '<style>p {color:red}</style><p align="right" style="x"><strong>الشروط:</strong><br />\xa0? أن يكون حاصلاً على '
    "شهادة.<br />\xa0ألا يزيد العمر عن 26 سنة.</p><p><span lang=EN><o:p>Bachelor &amp; Master</o:p></span></p>"
    '<table border=1><tr><td style="w">(1) CV</td><td>(2) Civil ID</td></tr></table><div><b>Open</div>'
)

JOB = {
    "id": "job-1",
    "source": "koc",
    "subtitle": "Production Mechanics Nov24",
    "titleAr": "ميكانيكا إنتاج",
    "campaignTitle": "UD-UT Advert. OCT 2024",
    "companyName": "Kuwait Oil Company",
    "companyNameAr": "شركة نفط الكويت",
    "referenceCode": "KOC 3754644/64664",
    "applicationPeriod": "Nov 04, 2024 – Nov 18, 2024",
    "requirementTags": ["Fresher - Diploma", "Grade 12"],
    "requirements": [{"label": "Minimum GPA 2.00", "labelAr": "الحد الأدنى للمعدل التراكمي 2.00"}],
    "requiredDocuments": [
        {"title": "Resume", "titleAr": "السيرة الذاتية", "required": True},
        {"title": "Personal Photo", "titleAr": "صورة شخصية", "required": False},
    ],
    "extractedSummary": "The first lines of the description.",
    "kocVacancyId": 64664,
    "kocAdvertId": 3754644,
    "kocSyncedAt": "2026-12-09T15:30:00+00:00",
}


def test_plain_text_keeps_the_words_one_line_per_paragraph():
    text = richtext.plain_text(WORD_HTML)
    assert text.splitlines()[:3] == ["الشروط:", "• أن يكون حاصلاً على شهادة.", "ألا يزيد العمر عن 26 سنة."]
    assert "Bachelor & Master" in text
    assert "color:red" not in text and "<" not in text
    assert richtext.plain_text(None) == "" and richtext.plain_text("  ") == ""


def test_safe_html_keeps_structure_only_and_escapes_text():
    out = richtext.safe_html(WORD_HTML)
    assert '<p dir="auto"><strong>الشروط:</strong><br>• أن يكون' in out
    assert '<table dir="auto"><tr><td dir="auto">(1) CV</td>' in out
    assert "Bachelor &amp; Master" in out
    for gone in ("style", "align", "color:red", "<span", "<o:p", "lang=", "border"):
        assert gone not in out
    assert out.endswith('<p dir="auto"><b>Open</b></p>')


def test_safe_html_drops_scripts_and_markup_inside_text():
    out = richtext.safe_html('<p onclick="x()">a &lt;b&gt; <img src=x onerror=alert(1)><script>alert(2)</script></p>')
    assert out == '<p dir="auto">a &lt;b&gt; </p>'


def test_the_sync_keeps_the_whole_description_and_a_plain_summary():
    vacancy = {"VACANCY_ID": 64664, "VACANCY_NAME": "Production Mechanics Nov24", "BRIEF_DESCRIPTION": WORD_HTML}
    job = mapping.job_from_vacancy({"ADVERTISEMENT_ID": 3754644}, vacancy)
    assert job["kocDescription"] == WORD_HTML.strip()
    assert "<" not in job["extractedSummary"] and job["extractedSummary"].startswith("الشروط: • أن يكون")


def test_only_koc_vacancies_without_an_uploaded_advert_get_one():
    assert advert.can_generate(JOB)
    assert not advert.can_generate({**JOB, "announcementImageUri": "gs://b/announcements/a.pdf"})
    assert not advert.can_generate({**JOB, "source": "local"})


def test_the_advert_html_holds_the_job_and_escapes_it():
    html = advert.advert_html({**JOB, "subtitle": "<b>Mechanics</b>"}, WORD_HTML)
    assert "&lt;b&gt;Mechanics&lt;/b&gt;" in html and "<b>Mechanics</b>" not in html
    for text in (
        "KOC 3754644/64664",
        "Nov 04, 2024 – Nov 18, 2024",
        "Minimum GPA 2.00",
        "الحد الأدنى للمعدل التراكمي",
        "Resume",
        "Required",
        "Optional",
        "مطلوب",
        "اختياري",
        "ميكانيكا إنتاج",
        "Grade 12",
        "data:image/png",
    ):
        assert text in html
    assert "Bachelor &amp; Master" in html and "color:red" not in html


def test_the_advert_names_the_vacancy_details():
    facts = {"grade": "12", "candidateType": "Fresher - Diploma", "discipline": "Mechanical", "nationality": "Kuwaiti"}
    html = advert.advert_html(
        {
            **JOB,
            "facts": facts,
            "department": "Production Operations",
            "oracleJobTitle": "Production Mechanic",
            "opensOn": "2024-11-04",
            "closesOn": "2024-11-18",
        }
    )
    for text in (
        "Vacancy details",
        "Department",
        "Production Operations",
        "Job in Oracle",
        "Production Mechanic",
        "Grade",
        "Candidate type",
        "Fresher - Diploma",
        "Discipline",
        "Mechanical",
        "Nationality",
        "Kuwaiti",
        "4 Nov 2024 – 18 Nov 2024",
        "Mandatory",
    ):
        assert text in html
    assert "Profile" not in html


def test_the_advert_falls_back_to_the_summary_and_says_when_lists_are_empty():
    html = advert.advert_html({**JOB, "requirements": [], "requiredDocuments": []}, None)
    assert "The first lines of the description." in html
    assert "No requirements are listed for this vacancy." in html
    assert "No documents are listed for this vacancy." in html


def test_the_footer_names_the_source_and_numbers_the_pages():
    footer = advert.footer_template(JOB)
    assert "vacancy 64664 · advert 3754644" in footer and "as read on 9 Dec 2026" in footer
    assert 'class="pageNumber"' in footer and 'class="totalPages"' in footer
    assert advert.pdf_options(JOB)["display_header_footer"] is True


def test_the_same_advert_is_rendered_once(monkeypatch):
    calls = []

    async def fake_print(page_html, options):
        calls.append(page_html)
        return b"%PDF-" + str(len(calls)).encode()

    monkeypatch.setattr(advert, "_print", fake_print)
    advert._cache.clear()
    first = asyncio.run(advert.render_pdf(JOB, WORD_HTML))
    again = asyncio.run(advert.render_pdf(JOB, WORD_HTML))
    changed = asyncio.run(advert.render_pdf({**JOB, "applicationPeriod": "Open"}, WORD_HTML))
    assert first == again and changed != first and len(calls) == 2
    advert._cache.clear()


def test_the_job_says_when_its_advert_is_built():
    row = {
        "id": "job-1",
        "title_ar": "x",
        "subtitle": "y",
        "campaign_title": "z",
        "company_name": "KOC",
        "reference_code": "KOC 1/2",
        "application_period": "Open",
        "requirement_tags": [],
        "status": "In Progress",
        "created_at": "2026-12-09",
        "source": "koc",
        "announcement_image_uri": None,
    }
    assert db._format_job(row, [])["announcementGenerated"] is True
    assert db._format_job({**row, "announcement_image_uri": "gs://b/a.pdf"}, [])["announcementGenerated"] is False
    assert db._format_job({**row, "source": "local"}, [])["announcementGenerated"] is False


def _one_page_pdf() -> bytes:
    doc = fitz.open()
    doc.new_page(width=200, height=300).insert_text((20, 40), "advert")
    try:
        return doc.tobytes()
    finally:
        doc.close()


@pytest.mark.parametrize(
    "as_image, as_pdf, media",
    [(True, False, "image/png"), (True, True, "application/pdf"), (False, False, "application/pdf")],
)
def test_the_announcement_endpoint_serves_the_built_advert(monkeypatch, as_image, as_pdf, media):
    async def job_summary(job_id, owner_user_id=None):
        return dict(JOB)

    async def description(job_id):
        return WORD_HTML

    seen = {}

    async def render(job, desc):
        seen["description"] = desc
        return _one_page_pdf()

    monkeypatch.setattr(db, "get_job_summary", job_summary)
    monkeypatch.setattr(cv_router.local_hiring_store, "job_description", description)
    monkeypatch.setattr(cv_router.advert, "render_pdf", render)
    user = AuthenticatedUser(user_id="u1", email="someone@kockw.com")
    response = asyncio.run(cv_router.get_local_hiring_job_announcement_image("job-1", as_image, as_pdf, user))
    assert response.media_type == media and seen["description"] == WORD_HTML
    if media == "image/png":
        assert response.body.startswith(b"\x89PNG")


def test_a_failed_render_is_a_503(monkeypatch):
    async def job_summary(job_id, owner_user_id=None):
        return dict(JOB)

    async def description(job_id):
        return None

    async def render(job, desc):
        raise RuntimeError("no browser")

    monkeypatch.setattr(db, "get_job_summary", job_summary)
    monkeypatch.setattr(cv_router.local_hiring_store, "job_description", description)
    monkeypatch.setattr(cv_router.advert, "render_pdf", render)
    with pytest.raises(cv_router.HTTPException) as caught:
        asyncio.run(
            cv_router.get_local_hiring_job_announcement_image("job-1", True, False, AuthenticatedUser(user_id="u1"))
        )
    assert caught.value.status_code == 503
