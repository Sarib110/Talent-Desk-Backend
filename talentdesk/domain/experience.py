from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
_MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_name) if m})
_MONTHS.update({"sept": 9})
_PRESENT = re.compile(r"\b(present|current(ly)?|now|to ?date|till ?date|ongoing|today|date)\b", re.I)


@dataclass(frozen=True)
class When:
    day: date
    precision: str

    def label(self) -> str:
        if self.precision == "year":
            return str(self.day.year)
        if self.precision == "month":
            return self.day.strftime("%b %Y")
        return self.day.strftime("%d %b %Y")


def parse_when(value: Any) -> Optional[When]:
    text = str(value or "").strip()
    if not text:
        return None
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if m:
        try:
            return When(date(int(m.group(1)), int(m.group(2)), int(m.group(3))), "day")
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})", text)
    if m:
        try:
            return When(date(int(m.group(3)), int(m.group(2)), int(m.group(1))), "day")
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})", text) or re.fullmatch(r"(\d{1,2})[-/.](\d{4})", text)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        year, month = (a, b) if a > 31 else (b, a)
        if 1 <= month <= 12:
            return When(date(year, month, 1), "month")
        return None
    m = re.fullmatch(r"([A-Za-z]{3,9})\.?,?\s+(\d{4})", text) or re.fullmatch(r"(\d{4})\s+([A-Za-z]{3,9})", text)
    if m:
        word, year = (m.group(1), m.group(2)) if not m.group(1).isdigit() else (m.group(2), m.group(1))
        month = _MONTHS.get(word.lower()[:3]) if word.lower() not in _MONTHS else _MONTHS[word.lower()]
        if month:
            return When(date(int(year), month, 1), "month")
        return None
    m = re.fullmatch(r"(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})", text)
    if m:
        month = _MONTHS.get(m.group(2).lower()[:3])
        if month:
            try:
                return When(date(int(m.group(3)), month, int(m.group(1))), "day")
            except ValueError:
                return None
    m = re.fullmatch(r"(\d{4})", text)
    if m:
        return When(date(int(m.group(1)), 1, 1), "year")
    return None


def is_present(value: Any) -> bool:
    return bool(_PRESENT.search(str(value or "")))


def start_day(when: When) -> date:
    if when.precision == "month":
        return date(when.day.year, when.day.month, calendar.monthrange(when.day.year, when.day.month)[1])
    if when.precision == "year":
        return date(when.day.year, 12, 31)
    return when.day


def end_day(when: When) -> date:
    if when.precision == "month":
        return date(when.day.year, when.day.month, 1)
    if when.precision == "year":
        return date(when.day.year, 1, 1)
    return when.day


def months_between(start: date, end: date) -> Tuple[int, int]:
    if end <= start:
        return 0, 0
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    anchor_year, anchor_month = divmod(start.month - 1 + months, 12)
    anchor_year += start.year
    anchor_month += 1
    anchor_day = min(start.day, calendar.monthrange(anchor_year, anchor_month)[1])
    days = (end - date(anchor_year, anchor_month, anchor_day)).days
    return months, max(0, days)


def years_months_text(total_months: int) -> str:
    years, months = divmod(max(0, total_months), 12)
    parts = []
    if years:
        parts.append(f"{years} year{'s' if years != 1 else ''}")
    if months or not years:
        parts.append(f"{months} month{'s' if months != 1 else ''}")
    return " ".join(parts)


@dataclass
class Period:
    employer: str
    title: str
    start: str
    end: str
    counted_from: Optional[date] = None
    counted_to: Optional[date] = None
    excluded: str = ""
    note: str = ""

    def to_json(self) -> Dict[str, Any]:
        return {
            "employer": self.employer,
            "title": self.title,
            "start": self.start,
            "end": self.end,
            "countedFrom": self.counted_from.isoformat() if self.counted_from else None,
            "countedTo": self.counted_to.isoformat() if self.counted_to else None,
            "excluded": self.excluded,
            "note": self.note,
        }


@dataclass
class Experience:
    months: int
    text: str
    periods: List[Period] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    sure: bool = True
    stated: bool = True
    floor: Optional[date] = None

    @property
    def years(self) -> float:
        return self.months / 12

    def to_json(self) -> Dict[str, Any]:
        return {
            "months": self.months,
            "text": self.text,
            "periods": [p.to_json() for p in self.periods],
            "notes": self.notes,
            "sure": self.sure,
            "stated": self.stated,
            "floor": self.floor.isoformat() if self.floor else None,
        }


def total_experience(
    history: Sequence[Dict[str, Any]],
    degree_date: Any = None,
    today: Optional[date] = None,
    not_stated: str = "Not Stated",
) -> Experience:
    today = today or date.today()
    periods: List[Period] = []
    notes: List[str] = []
    sure = True
    degree = parse_when(degree_date)
    floor = start_day(degree) if degree else None
    if degree and degree.precision != "day":
        notes.append(
            f"The degree date is given as {degree.label()}: work is counted from {floor.strftime('%d %b %Y')}."
        )
    if not degree:
        notes.append("The CV gives no date for the degree, so work before it could not be left out.")
        sure = False

    spans: List[Tuple[date, date]] = []
    for item in history or []:
        employer = str(item.get("employer") or "").strip()
        title = str(item.get("title") or "").strip()
        start_raw, end_raw = str(item.get("start") or "").strip(), str(item.get("end") or "").strip()
        period = Period(employer, title, start_raw, end_raw)
        periods.append(period)
        if item.get("internship"):
            period.excluded = "internship"
            continue
        start = parse_when(start_raw)
        if not start:
            period.excluded = "no start date"
            sure = False
            continue
        if is_present(end_raw) or not end_raw:
            if not end_raw:
                period.note = "No end date: counted to today."
                sure = False
            finish = today
        else:
            end = parse_when(end_raw)
            if not end:
                period.excluded = "no readable end date"
                sure = False
                continue
            finish = end_day(end)
            if end.precision == "year":
                sure = False
        if start.precision == "year":
            sure = False
        begin = start_day(start)
        if floor and finish <= floor:
            period.excluded = "before the degree"
            continue
        if floor and begin < floor:
            begin = floor
            period.note = (period.note + " " if period.note else "") + "Counted from the degree date."
        if finish <= begin:
            period.excluded = "no time counted under the date rules"
            continue
        period.counted_from, period.counted_to = begin, finish
        spans.append((begin, finish))

    if not periods:
        return Experience(0, not_stated, [], ["The CV gives no work history."], sure=False, stated=False)
    merged: List[List[date]] = []
    for begin, finish in sorted(spans):
        if merged and begin <= merged[-1][1]:
            if finish > merged[-1][1]:
                merged[-1][1] = finish
            if len(merged) and not any("overlap" in n for n in notes):
                notes.append("Jobs that overlap are counted once.")
        else:
            merged.append([begin, finish])
    months = days = 0
    for begin, finish in merged:
        m, d = months_between(begin, finish)
        months, days = months + m, days + d
    months += days // 30
    if not spans:
        return Experience(
            0, years_months_text(0), periods, notes + ["No period of the work history counts."], sure=False, floor=floor
        )
    return Experience(months, years_months_text(months), periods, notes, sure=sure, floor=floor)


@dataclass
class YearsAsked:
    years: Optional[float]
    conditions: str


_FILLER = {
    "experience",
    "exp",
    "years",
    "year",
    "yrs",
    "yr",
    "minimum",
    "min",
    "of",
    "at",
    "least",
    "total",
    "work",
    "working",
    "a",
    "an",
    "the",
    "and",
    "with",
    "post",
    "qualification",
    "qualifications",
    "professional",
    "s",
}


def years_asked(text: Any) -> YearsAsked:
    raw = str(text or "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*\+?\s*(?:-\s*\d+\s*)?(?:years?|yrs?)\b", raw, re.I)
    if not m:
        return YearsAsked(None, raw)
    rest = (raw[: m.start()] + " " + raw[m.end() :]).strip()
    words = [w for w in re.findall(r"[a-z]+", rest.lower()) if w not in _FILLER]
    return YearsAsked(float(m.group(1)), rest.strip(" ,.;:-") if words else "")


def age_from_birth(value: Any, today: Optional[date] = None) -> Optional[int]:
    when = parse_when(value)
    if not when or when.precision != "day":
        return None
    today = today or date.today()
    born = when.day
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return age if 14 <= age <= 100 else None
