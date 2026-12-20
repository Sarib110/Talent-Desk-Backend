from __future__ import annotations

import re
from typing import Callable, List, Optional, Tuple, Union

_Replacement = Union[str, Callable[[re.Match], str]]

_SENTENCES: List[Tuple[re.Pattern, _Replacement]] = [
    (
        re.compile(r"Not in Oracle's data; to be checked against the documents"),
        "غير موجود في بيانات Oracle؛ يُتحقق منه في المستندات",
    ),
    (
        re.compile(r"No GPA in Oracle yet; to be checked against the transcript"),
        "لا يوجد معدل في Oracle بعد؛ يُتحقق منه في كشف الدرجات",
    ),
    (re.compile(r"GPA (?P<v>\S+) in Oracle"), lambda m: f"المعدل {m['v']} في Oracle"),
    (
        re.compile(r"Age unknown: no birth date could be read from the civil ID"),
        "العمر غير معروف: تعذرت قراءة تاريخ الميلاد من الرقم المدني",
    ),
    (
        re.compile(r"Age (?P<n>\d+) on (?P<d>.+) \(from the civil ID\)"),
        lambda m: f"العمر {m['n']} في {m['d']} (من الرقم المدني)",
    ),
    (re.compile(r"Age (?P<n>\d+) \(from the civil ID\)"), lambda m: f"العمر {m['n']} (من الرقم المدني)"),
    (re.compile(r"Qualification in Oracle: (?P<v>.+)"), lambda m: f"المؤهل في Oracle: {m['v']}"),
    (
        re.compile(r"No qualification in Oracle yet; to be checked against the certificate"),
        "لا يوجد مؤهل في Oracle بعد؛ يُتحقق منه في الشهادة",
    ),
    (re.compile(r"Major in Oracle: (?P<v>.+)"), lambda m: f"التخصص في Oracle: {m['v']}"),
    (
        re.compile(r"No major in Oracle yet; to be checked against the certificate"),
        "لا يوجد تخصص في Oracle بعد؛ يُتحقق منه في الشهادة",
    ),
    (
        re.compile(r"Listed in Oracle \((?P<v>.+)\); the file is not available yet, so it has not been checked\."),
        lambda m: f"مدرج في Oracle ({m['v']})؛ الملف غير متوفر بعد، لذا لم يُفحص.",
    ),
    (
        re.compile(r"Not listed in Oracle for this applicant\. Optional for this vacancy\."),
        "غير مدرج في Oracle لهذا المتقدم. اختياري لهذه الوظيفة.",
    ),
    (re.compile(r"Not listed in Oracle for this applicant\."), "غير مدرج في Oracle لهذا المتقدم."),
    (re.compile(r"Listed in Oracle; the file is not available yet\."), "مدرج في Oracle؛ الملف غير متوفر بعد."),
    (re.compile(r"Received from Oracle; not checked yet\."), "مستلم من Oracle؛ لم يفحصه الذكاء الاصطناعي بعد."),
    (re.compile(r"Not in Oracle"), "غير موجود في Oracle"),
    (re.compile(r"(?P<d>\d{4}-\d{2}-\d{2}) \(from the civil ID\)"), lambda m: f"{m['d']} (من الرقم المدني)"),
    (re.compile(r"(?P<n>\d+) years"), lambda m: f"{m['n']} سنة"),
    (re.compile(r"Not specified"), "غير محدد"),
    (re.compile(r"N/A"), "غير متوفر"),
]

_SUMMARY = re.compile(
    r"Imported from Oracle\. (?:(?P<c>\d+) of (?P<n>\d+) requirements are confirmed by Oracle's data\."
    r"|(?P<none>The job lists no requirements, so the AI has not evaluated this applicant\.)) "
    r"(?P<a>\d+) of (?P<b>\d+) required documents are listed in Oracle; "
    r"(?:their files are not available yet, so none has been checked\.|the AI has not checked their files yet\.)"
)
_NO_DOCUMENTS = re.compile(
    r"Imported from Oracle\. (?:(?P<c>\d+) of (?P<n>\d+) requirements are confirmed by Oracle's data\."
    r"|(?P<none>The job lists no requirements, so the AI has not evaluated this applicant\.)) "
    r"Oracle's data requires no documents for this vacancy\."
)


def summary_now(text: Optional[str]) -> Optional[str]:
    m = _SUMMARY.fullmatch((text or "").strip())
    if not m:
        return text
    checked = (
        "The job lists no requirements, so the AI has not evaluated this applicant."
        if m["none"]
        else f"{m['c']} of {m['n']} requirements are confirmed by Oracle's data."
    )
    if m["b"] == "0":
        return f"Imported from Oracle. {checked} Oracle's data requires no documents for this vacancy."
    return (
        f"Imported from Oracle. {checked} {m['a']} of {m['b']} required documents are listed in Oracle; "
        "the AI has not checked their files yet."
    )


def summary_ar(text: Optional[str]) -> Optional[str]:
    value = (text or "").strip()
    m = _SUMMARY.fullmatch(value) or _NO_DOCUMENTS.fullmatch(value)
    if not m:
        return None
    checked = (
        "لا تحدد الوظيفة أي متطلبات، لذا لم يقيّم الذكاء الاصطناعي هذا المتقدم."
        if m["none"]
        else f"{m['c']} من {m['n']} متطلبات مؤكدة من بيانات Oracle."
    )
    if m.re is _NO_DOCUMENTS or m["b"] == "0":
        return f"مستورد من Oracle. {checked} لا تطلب بيانات Oracle مستندات لهذه الوظيفة."
    return (
        f"مستورد من Oracle. {checked} {m['a']} من {m['b']} مستندات مطلوبة مدرجة في Oracle؛ "
        "لم يفحص الذكاء الاصطناعي ملفاتها بعد."
    )


def arabic(text: Optional[str]) -> Optional[str]:
    value = (text or "").strip()
    if not value:
        return None
    for pattern, replacement in _SENTENCES:
        m = pattern.fullmatch(value)
        if m:
            return replacement(m) if callable(replacement) else replacement
    return None


NO_DOCUMENT_LIST = "Oracle's data holds no document list for this vacancy"
NO_DOCUMENT_LIST_AR = "لا تتضمن بيانات Oracle قائمة مستندات لهذه الوظيفة"
NOT_REQUIRED = "Not required for this job"
