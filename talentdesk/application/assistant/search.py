import re
from typing import Optional

PASSAGE_CHARS = 1_200
SEARCH_RESULTS = 15

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_NUMERIC_DATE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b")
_AMOUNT = re.compile(r"(?<![\d.,])(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{4,}(?:\.\d+)?)(?![\d,])")
_WORD = re.compile(r"[A-Za-z؀-ۿ]{4,}")
_STOPWORDS = {
    "about",
    "does",
    "from",
    "have",
    "what",
    "when",
    "where",
    "which",
    "with",
    "this",
    "that",
    "there",
    "their",
    "they",
    "into",
    "page",
    "show",
    "data",
    "your",
    "please",
    "tell",
    "give",
    "company",
    "bidder",
}


def _date_pattern(year: str, month: str, day: str) -> Optional[re.Pattern]:
    m, d = int(month), int(day)
    if not 1 <= m <= 12 or not 1 <= d <= 31:
        return None
    name = _MONTHS[m - 1]
    month_re = rf"(?:{name}|{name[:3]}\.?)"
    day_re = rf"0?{d}(?:st|nd|rd|th)?"
    year_re = rf"(?:{year}|{year[2:]})"
    return re.compile(
        rf"\b{day_re}[\s/.-]*(?:day\s+of\s+)?{month_re}[\s,./-]*{year_re}\b"
        rf"|\b{month_re}\s+{day_re},?\s*{year}\b"
        rf"|\b0?{d}[/.-]0?{m}[/.-]{year_re}\b"
        rf"|\b{year}[/.-]0?{m}[/.-]0?{d}\b",
        re.IGNORECASE,
    )


def _amount_pattern(amount: str) -> re.Pattern:
    whole, _, fraction = amount.replace(",", "").partition(".")
    fraction = fraction.rstrip("0")
    forms = f"(?:{re.escape(f'{int(whole):,}')}|{whole})"
    tail = rf"\.{fraction}0*" if fraction else r"(?:\.0+)?"
    return re.compile(rf"(?<![\d.,]){forms}{tail}(?![\d,])")


def value_patterns(text: str) -> list[re.Pattern]:
    patterns: list[re.Pattern] = []
    dates = [(y, m, d) for y, m, d in _ISO_DATE.findall(text or "")]
    dates += [(y, m, d) for d, m, y in _NUMERIC_DATE.findall(text or "")]
    for year, month, day in dict.fromkeys(dates):
        pattern = _date_pattern(year, month, day)
        if pattern:
            patterns.append(pattern)
    for amount in dict.fromkeys(_AMOUNT.findall(text or "")):
        patterns.append(_amount_pattern(amount))
    return patterns[:24]


def phrase_pattern(value: str, words: int = 8) -> Optional[re.Pattern]:
    found = re.findall(r"\w+", value or "")[:words]
    if len(found) < 2:
        return None
    return re.compile(r"\b" + r"\W+".join(re.escape(word) for word in found) + r"\b", re.IGNORECASE)


def _passages_of(page: dict) -> list[dict]:
    out, current = [], ""
    for line in page["text"].splitlines(keepends=True):
        if current and len(current) + len(line) > PASSAGE_CHARS:
            out.append(current)
            current = ""
        current += line
        while len(current) > PASSAGE_CHARS * 2:
            out.append(current[:PASSAGE_CHARS])
            current = current[PASSAGE_CHARS:]
    if current.strip():
        out.append(current)
    return [{**page, "text": text.strip()} for text in out if text.strip()]


def search_pages(pages: list[dict], query: str, k: int = SEARCH_RESULTS) -> tuple[list[dict], int]:
    passages = [passage for page in pages for passage in _passages_of(page)]
    patterns = value_patterns(query)
    if len(re.findall(r"\w+", query or "")) <= 8:
        phrase = phrase_pattern(query)
        patterns += [phrase] if phrase else []
    exact = [p for p in passages if any(pattern.search(p["text"]) for pattern in patterns)]
    words = {word.lower() for word in _WORD.findall(query or "")} - _STOPWORDS
    scored = []
    for order, passage in enumerate(passages):
        lowered = passage["text"].lower()
        score = sum(1 for word in words if word in lowered)
        if score:
            scored.append((score, order, passage))
    scored.sort(key=lambda item: (-item[0], item[1]))
    found, seen = [], set()
    for passage in exact + [p for _, _, p in scored]:
        key = (passage["document"], passage["page"], passage["text"][:120])
        if key not in seen:
            seen.add(key)
            found.append(passage)
    return found[:k], len(exact)
