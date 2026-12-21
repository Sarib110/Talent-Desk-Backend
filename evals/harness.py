from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from talentdesk.domain import scoring


@dataclass
class CaseResult:
    case_id: str
    run: int
    expected: Dict[str, bool]
    actual: Dict[str, Optional[bool]]
    expected_status: Optional[str]
    actual_status: Optional[str]
    expected_score: int
    actual_score: Optional[int]
    error: Optional[str] = None
    wrong: List[str] = field(default_factory=list)
    false_passes: List[str] = field(default_factory=list)
    false_fails: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)

    @property
    def status_ok(self) -> Optional[bool]:
        if self.expected_status is None:
            return None
        return self.expected_status == self.actual_status


def load_cases(folder: Path) -> List[Dict[str, Any]]:
    cases = []
    for path in sorted(folder.rglob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        case.setdefault("id", path.stem)
        case["_dir"] = str(path.parent)
        if not case.get("expected", {}).get("requirements"):
            raise ValueError(f"{path}: expected.requirements is required")
        cases.append(case)
    return cases


def compare(
    case: Mapping[str, Any], saved: Optional[Mapping[str, Any]], run: int = 1, error: Optional[str] = None
) -> CaseResult:
    expected: Dict[str, bool] = {k: bool(v) for k, v in case["expected"]["requirements"].items()}
    expected_score = scoring.match_percent([{"id": k, "passed": v} for k, v in expected.items()])
    requirements = (saved or {}).get("requirements") or []
    by_id = {r.get("id"): r for r in requirements if r.get("id") != scoring.IDENTITY_CHECK}
    actual: Dict[str, Optional[bool]] = {k: (bool(by_id[k].get("passed")) if k in by_id else None) for k in expected}
    result = CaseResult(
        case_id=case["id"],
        run=run,
        expected=expected,
        actual=actual,
        expected_status=case["expected"].get("status"),
        actual_status=(saved or {}).get("status"),
        expected_score=expected_score,
        actual_score=(saved or {}).get("ai_match_percent"),
        error=error,
    )
    for key, want in expected.items():
        got = actual[key]
        if got is None:
            result.missing.append(key)
            result.wrong.append(key)
        elif got != want:
            result.wrong.append(key)
            (result.false_passes if got else result.false_fails).append(key)
    return result


def summarize(results: Sequence[CaseResult]) -> Dict[str, Any]:
    checked = sum(len(r.expected) for r in results)
    wrong = sum(len(r.wrong) for r in results)
    statuses = [r.status_ok for r in results if r.status_ok is not None]
    score_errors = [abs(r.actual_score - r.expected_score) for r in results if r.actual_score is not None]
    runs_by_case: Dict[str, List[CaseResult]] = {}
    for r in results:
        runs_by_case.setdefault(r.case_id, []).append(r)
    unstable = sorted(
        case_id
        for case_id, runs in runs_by_case.items()
        if len(runs) > 1 and len({json.dumps(r.actual, sort_keys=True) for r in runs}) > 1
    )
    return {
        "cases": len(runs_by_case),
        "runs": len(results),
        "errors": sum(1 for r in results if r.error),
        "requirementsChecked": checked,
        "requirementAccuracy": round((checked - wrong) / checked, 4) if checked else None,
        "falsePasses": sum(len(r.false_passes) for r in results),
        "falseFails": sum(len(r.false_fails) for r in results),
        "missingRequirements": sum(len(r.missing) for r in results),
        "statusAccuracy": round(sum(statuses) / len(statuses), 4) if statuses else None,
        "meanScoreError": round(sum(score_errors) / len(score_errors), 2) if score_errors else None,
        "unstableCases": unstable,
    }


def passes(summary: Mapping[str, Any], min_accuracy: float, max_false_passes: int) -> bool:
    accuracy = summary.get("requirementAccuracy")
    return (
        summary.get("errors", 0) == 0
        and accuracy is not None
        and accuracy >= min_accuracy
        and summary.get("falsePasses", 0) <= max_false_passes
    )
