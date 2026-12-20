from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import re
from collections import OrderedDict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, List, Mapping, Optional

from talentdesk.config import COMPANY_LOGO_PATH, COMPANY_NAME, COMPANY_NAME_AR
from talentdesk.domain.local_hiring import richtext

_ARABIC = re.compile(r"[؀-ۿ]")

_CACHE_SIZE = 64
_cache: "OrderedDict[str, bytes]" = OrderedDict()
_browser: Any = None
_playwright: Any = None
_lock: Optional[asyncio.Lock] = None
_renders: Optional[asyncio.Semaphore] = None


def can_generate(job: Mapping[str, Any]) -> bool:
    return job.get("source") == "hr" and not job.get("announcementImageUri")


def _e(value: Any) -> str:
    return html.escape(str(value or "").strip())


@lru_cache(maxsize=1)
def _logo_html() -> str:
    path = Path(COMPANY_LOGO_PATH) if COMPANY_LOGO_PATH else None
    if not path or not path.is_file():
        return ""
    mime = "image/svg+xml" if path.suffix.lower() == ".svg" else f"image/{path.suffix.lower().lstrip('.') or 'png'}"
    return f'<img src="data:{mime};base64,{base64.b64encode(path.read_bytes()).decode("ascii")}" alt="">'


def _day(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        day = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:10]
    return f"{day.day} {day.strftime('%b %Y')}"


def _cell_label(en: str, ar: str) -> str:
    return f'<th><span class="en">{en}</span><span class="ar" dir="rtl" lang="ar">{ar}</span></th>'


def _heading(number: int, title_en: str, title_ar: str) -> str:
    return (
        f'<h2><span class="en"><span class="no">{number}.</span>{title_en}</span>'
        f'<span class="ar" dir="rtl" lang="ar">{title_ar}</span></h2>'
    )


def _period(job: Mapping[str, Any]) -> str:
    opens, closes = (
        _day(job.get("opensOn") or job.get("hrOpensOn")),
        _day(job.get("closesOn") or job.get("hrClosesOn")),
    )
    if opens and closes:
        return f"{opens} – {closes}"
    return str(job.get("applicationPeriod") or "").strip()


def advert_html(job: Mapping[str, Any], description: Optional[str] = None) -> str:
    title = _e(job.get("subtitle") or job.get("titleEn") or job.get("campaignTitle"))
    title_ar_raw = str(job.get("titleAr") or "").strip()
    title_ar = (
        _e(title_ar_raw) if _ARABIC.search(title_ar_raw) and title_ar_raw != str(job.get("subtitle") or "") else ""
    )
    campaign = _e(job.get("campaignTitle"))
    reference = _e(job.get("referenceCode"))
    company = _e(job.get("companyName") or COMPANY_NAME)
    company_ar = _e(job.get("companyNameAr") or COMPANY_NAME_AR)
    facts: Mapping[str, Any] = job.get("facts") or job.get("hrFacts") or {}
    today = f"{datetime.now().day} {datetime.now().strftime('%b %Y')}"

    pairs = [
        ("Department", "الإدارة", job.get("department") or job.get("hrDepartment")),
        ("Job in Oracle", "الوظيفة في Oracle", job.get("oracleJobTitle") or job.get("hrJobTitle")),
        ("Grade", "الدرجة", facts.get("grade")),
        ("Candidate type", "نوع المرشح", facts.get("candidateType")),
        ("Discipline", "التخصص", facts.get("discipline")),
        ("Nationality", "الجنسية", facts.get("nationality")),
        ("Application period", "فترة التقديم", _period(job)),
        ("Advertisement", "الإعلان", job.get("campaignTitle")),
    ]
    if not facts:
        tags = [str(t).strip() for t in (job.get("requirementTags") or []) if str(t or "").strip()]
        pairs.insert(2, ("Profile", "الملف", " · ".join(tags)))
    shown = [(en, ar, _e(value)) for en, ar, value in pairs if str(value or "").strip()]
    rows = []
    for i in range(0, len(shown), 2):
        cells = "".join(f"{_cell_label(en, ar)}<td>{value}</td>" for en, ar, value in shown[i : i + 2])
        if len(shown[i : i + 2]) == 1:
            cells = cells.replace("<td>", '<td colspan="3">', 1)
        rows.append(f"<tr>{cells}</tr>")
    details = f'<table class="details">{"".join(rows)}</table>'

    body = richtext.safe_html(description) or richtext.safe_html(job.get("extractedSummary"))

    requirements: List[Mapping[str, Any]] = [r for r in (job.get("requirements") or []) if r.get("label")]
    if requirements:
        req_rows = "".join(
            f'<tr><td class="num">{n}</td><td>{_e(r.get("label"))}</td>'
            f'<td class="ar" dir="rtl" lang="ar">{_e(r.get("labelAr") or r.get("label"))}</td>'
            f'<td class="kind">{"Mandatory" if r.get("required", True) else "Preferred"}'
            f'<span class="ar" dir="rtl" lang="ar">{"إلزامي" if r.get("required", True) else "مفضّل"}</span></td></tr>'
            for n, r in enumerate(requirements, 1)
        )
    else:
        req_rows = (
            '<tr><td colspan="4" class="none">No requirements are listed for this vacancy.'
            '<span class="ar" dir="rtl" lang="ar">لا توجد شروط مسجلة لهذه الوظيفة.</span></td></tr>'
        )

    documents: List[Mapping[str, Any]] = [d for d in (job.get("requiredDocuments") or []) if d.get("title")]
    if documents:
        doc_rows = "".join(
            f'<tr><td class="num">{n}</td><td>{_e(d.get("title"))}</td>'
            f'<td class="ar" dir="rtl" lang="ar">{_e(d.get("titleAr") or d.get("title"))}</td>'
            f'<td class="kind {"req" if d.get("required") else "opt"}">{"Required" if d.get("required") else "Optional"}'
            f'<span class="ar" dir="rtl" lang="ar">{"مطلوب" if d.get("required") else "اختياري"}</span></td></tr>'
            for n, d in enumerate(documents, 1)
        )
    else:
        doc_rows = (
            '<tr><td colspan="4" class="none">No documents are listed for this vacancy.'
            '<span class="ar" dir="rtl" lang="ar">لا توجد مستندات مسجلة لهذه الوظيفة.</span></td></tr>'
        )

    list_head = (
        '<thead><tr><th class="num">No.</th><th>{en}</th><th class="ar" dir="rtl" lang="ar">{ar}</th>'
        '<th class="kind">Type<span class="ar" dir="rtl" lang="ar">النوع</span></th></tr></thead>'
    )
    sections = [(_heading(1, "Vacancy details", "تفاصيل الوظيفة"), details)]
    if body:
        sections.append((_heading(2, "Job description", "الوصف الوظيفي"), f'<div class="desc">{body}</div>'))
    sections.append(
        (
            _heading(len(sections) + 1, "Requirements", "الشروط"),
            f'<table class="list">{list_head.format(en="Requirement", ar="الشرط")}<tbody>{req_rows}</tbody></table>',
        )
    )
    sections.append(
        (
            _heading(len(sections) + 1, "Documents to submit", "المستندات المطلوبة"),
            f'<table class="list">{list_head.format(en="Document", ar="المستند")}<tbody>{doc_rows}</tbody></table>',
        )
    )
    content = "".join(f"<section>{head}{part}</section>" for head, part in sections)

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{title}</title><style>
@page {{ size: A4 }}
* {{ box-sizing: border-box }}
html, body {{ margin: 0; padding: 0 }}
body {{ font-family: 'Noto Sans', 'Noto Sans Arabic', 'Segoe UI', 'DejaVu Sans', Arial, sans-serif; color: #1B2533; font-size: 10pt;
  line-height: 1.45; -webkit-print-color-adjust: exact; print-color-adjust: exact }}
[lang="ar"] {{ font-family: 'Noto Sans Arabic', 'Noto Naskh Arabic', 'Segoe UI', 'DejaVu Sans', Arial, sans-serif }}
.sheet {{ padding: 0 18mm }}
.letterhead {{ display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; gap: 6mm; padding-bottom: 4mm }}
.letterhead img {{ height: 20mm }}
.letterhead .en {{ font-size: 13pt; font-weight: 700; color: #0A2F5C; letter-spacing: .01em }}
.letterhead .ar {{ font-size: 13pt; font-weight: 700; color: #0A2F5C; text-align: right }}
.letterhead .sub {{ font-size: 8.5pt; font-weight: 500; color: #5A6B80; margin-top: .8mm; letter-spacing: .04em }}
.rule {{ border-top: 0.7mm solid #0A2F5C; border-bottom: 0.25mm solid #0A2F5C; height: 1.1mm }}
.doc-kind {{ text-align: center; margin: 6mm 0 1mm; font-size: 10.5pt; font-weight: 700; color: #0A2F5C;
  letter-spacing: .28em; text-transform: uppercase }}
.doc-kind-ar {{ text-align: center; font-size: 11pt; font-weight: 700; color: #0A2F5C }}
.meta {{ display: flex; justify-content: space-between; margin: 5mm 0 0; font-size: 8.5pt; color: #5A6B80 }}
.meta b {{ color: #1B2533; font-weight: 600 }}
.title {{ margin: 5mm 0 0; padding: 4mm 0 3mm; border-top: 0.25mm solid #CBD3DE; border-bottom: 0.25mm solid #CBD3DE }}
.title .en {{ font-size: 17pt; font-weight: 700; line-height: 1.25; color: #0A2F5C }}
.title .ar {{ font-size: 15pt; font-weight: 700; color: #0A2F5C; text-align: right; margin-top: 1mm }}
.title .campaign {{ font-size: 9.5pt; color: #5A6B80; margin-top: 1.2mm }}
section {{ margin-top: 7mm }}
h2 {{ display: flex; justify-content: space-between; align-items: baseline; margin: 0 0 2.5mm; padding-bottom: 1.5mm;
  border-bottom: 0.4mm solid #0A2F5C; font-size: 11pt; font-weight: 700; color: #0A2F5C; break-after: avoid }}
h2 .no {{ display: inline-block; min-width: 6mm }}
h2 .ar {{ font-size: 11pt }}
table {{ width: 100%; border-collapse: collapse }}
.details th, .details td {{ border: 0.25mm solid #CBD3DE; padding: 2.2mm 3mm; vertical-align: top; text-align: left }}
.details th {{ width: 20%; background: #F2F5F9; font-weight: 600; color: #34465C; font-size: 8.5pt }}
.details th .en, .details th .ar {{ display: block }}
.details th .ar {{ font-weight: 500; color: #5A6B80; text-align: left; margin-top: .5mm }}
.details td {{ width: 30%; font-weight: 500 }}
.details tr {{ break-inside: avoid }}
.list th, .list td {{ border: 0.25mm solid #CBD3DE; padding: 2mm 3mm; vertical-align: top; text-align: left }}
.list thead th {{ background: #0A2F5C; color: #FFFFFF; font-size: 8.5pt; font-weight: 600; border-color: #0A2F5C }}
.list thead th.ar {{ text-align: right }}
.list tbody tr:nth-child(even) td {{ background: #F7F9FB }}
.list tr {{ break-inside: avoid }}
.list .num {{ width: 10mm; text-align: center; color: #5A6B80 }}
.list td.ar {{ text-align: right }}
.list .kind {{ width: 26mm; font-size: 8.5pt; font-weight: 600 }}
.list .kind .ar {{ display: block; font-weight: 500; color: inherit; opacity: .8 }}
.list thead .kind .ar {{ opacity: 1 }}
.list td.kind.req {{ color: #0A2F5C }}
.list td.kind.opt {{ color: #5A6B80 }}
.list .none {{ color: #5A6B80; font-style: italic }}
.list .none .ar {{ display: block; text-align: right; font-style: normal }}
.desc {{ color: #1B2533; overflow-wrap: anywhere; text-align: justify }}
.desc p, .desc blockquote {{ margin: 0 0 2.5mm }}
.desc ul, .desc ol {{ margin: 0 0 2.5mm; padding-inline-start: 6mm }}
.desc li {{ margin-bottom: 1mm }}
.desc table {{ border-collapse: collapse; width: 100%; margin: 0 0 3mm; break-inside: auto }}
.desc td, .desc th {{ border: 0.25mm solid #CBD3DE; padding: 1.5mm 2.5mm; vertical-align: top }}
.desc tr {{ break-inside: avoid }}
</style></head><body><div class="sheet">
<div class="letterhead">
<div><div class="en">{company}</div><div class="sub">RECRUITMENT</div></div>
{_logo_html()}
<div class="ar" dir="rtl" lang="ar">{company_ar}<div class="sub">التوظيف</div></div>
</div>
<div class="rule"></div>
<div class="doc-kind">Job Vacancy</div>
<div class="doc-kind-ar" dir="rtl" lang="ar">إعلان وظيفة شاغرة</div>
<div class="meta"><span>Reference: <b>{reference or "—"}</b></span><span>Date: <b>{today}</b></span></div>
<div class="title"><div class="en">{title}</div>
{f'<div class="ar" dir="rtl" lang="ar">{title_ar}</div>' if title_ar else ""}
{f'<div class="campaign">{campaign}</div>' if campaign and campaign != title else ""}</div>
{content}
</div>
</body></html>"""


def footer_template(job: Mapping[str, Any]) -> str:
    ids = " · ".join(
        part
        for part in (
            f"vacancy {job['hrVacancyId']}" if job.get("hrVacancyId") else "",
            f"advert {job['hrAdvertId']}" if job.get("hrAdvertId") else "",
        )
        if part
    )
    as_of = _day(job.get("hrSyncedAt"))
    source_en = "Built from this vacancy's details in the Oracle HRMS" + (f" ({ids})" if ids else "")
    source_en += f", as read on {as_of}." if as_of else "."
    source_ar = "أُعدّ هذا الإعلان من بيانات الوظيفة في نظام Oracle للموارد البشرية."
    return (
        '<div style="width:100%; margin:0 16mm; padding-top:2mm; border-top:0.3mm solid #C9DAF0; display:grid; '
        "grid-template-columns:1fr auto 1fr; gap:6mm; align-items:start; font-size:7.5pt; color:#5B6F8A; "
        "font-family:'Noto Sans','Noto Sans Arabic','Segoe UI','DejaVu Sans',Arial,sans-serif; "
        '-webkit-print-color-adjust:exact">'
        f"<div>{_e(source_en)}</div>"
        '<div><span class="pageNumber"></span> / <span class="totalPages"></span></div>'
        f'<div dir="rtl" lang="ar" style="text-align:right">{source_ar}</div></div>'
    )


def pdf_options(job: Mapping[str, Any]) -> dict:
    return {
        "format": "A4",
        "print_background": True,
        "display_header_footer": True,
        "header_template": "<span></span>",
        "footer_template": footer_template(job),
        "margin": {"top": "14mm", "bottom": "20mm", "left": "0", "right": "0"},
    }


async def _get_browser() -> Any:
    global _browser, _playwright, _lock, _renders
    if _lock is None:
        _lock = asyncio.Lock()
        _renders = asyncio.Semaphore(2)
    async with _lock:
        if _browser is None or not _browser.is_connected():
            from playwright.async_api import async_playwright

            if _playwright is None:
                _playwright = await async_playwright().start()
            _browser = await _playwright.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        return _browser


async def _refuse(route: Any) -> None:
    await route.abort()


async def _print(page_html: str, options: dict) -> bytes:
    browser = await _get_browser()
    assert _renders is not None
    async with _renders:
        page = await browser.new_page()
        try:
            await page.route("**/*", _refuse)
            await page.set_content(page_html, wait_until="load")
            await page.evaluate("document.fonts.ready")
            return await page.pdf(**options)
        finally:
            await page.close()


async def render_pdf(job: Mapping[str, Any], description: Optional[str] = None) -> bytes:
    page_html, options = advert_html(job, description), pdf_options(job)
    key = hashlib.sha1((page_html + options["footer_template"]).encode("utf-8")).hexdigest()
    cached = _cache.get(key)
    if cached is not None:
        _cache.move_to_end(key)
        return cached
    pdf = await _print(page_html, options)
    _cache[key] = pdf
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return pdf
