from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_AMOUNT = re.compile(r"(?:KD|KWD|USD|US\$|SAR|AED|EUR|GBP|\$)\s?(\d[\d,]*(?:\.\d+)?)", re.IGNORECASE)
_CLAUSE = re.compile(
    r"\b(?:clauses?|articles?|sections?|appendix|annex|attachment)\s+(?:no\.?\s*)?"
    r"(\d+(?:\.\d+)*(?:\s?\([a-z0-9]{1,3}\))?)",
    re.IGNORECASE,
)


def _normalize(token: str) -> str:
    try:
        return format(Decimal(token.replace(",", "")).normalize(), "f")
    except InvalidOperation:
        return token


def numbers(text: str) -> set[str]:
    return {_normalize(token) for token in _NUMBER.findall(text or "")}


def amounts(text: str) -> set[str]:
    return {_normalize(token) for token in _AMOUNT.findall(text or "")}


def clause_refs(text: str) -> set[str]:
    return {re.sub(r"\s+", "", token).lower() for token in _CLAUSE.findall(text or "")}


def _invented(original: str, rewritten: str, context: str, requested: str) -> list[str]:
    invented = numbers(rewritten) - numbers(original) - numbers(context) - numbers(requested)
    if invented:
        return [
            f"it adds figures that are in neither the text, the record nor the request: {', '.join(sorted(invented))}"
        ]
    return []


def rewrite_problems(original: str, rewritten: str, context: str = "", requested: str = "") -> list[str]:
    problems = _invented(original, rewritten, context, requested)
    if numbers(requested):
        return problems
    dropped_amounts = amounts(original) - numbers(rewritten)
    if dropped_amounts:
        problems.append(f"it drops amounts: {', '.join(sorted(dropped_amounts))}")
    rewritten_compact = re.sub(r"\s+", "", rewritten or "").lower()
    dropped_clauses = {ref for ref in clause_refs(original) if ref not in rewritten_compact}
    if dropped_clauses:
        problems.append(f"it drops clause references: {', '.join(sorted(dropped_clauses))}")
    return problems


def value_problems(original: str, corrected: str, context: str = "", requested: str = "") -> list[str]:
    return _invented(original, corrected, context, requested)
