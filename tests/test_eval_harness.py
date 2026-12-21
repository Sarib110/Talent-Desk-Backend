import json

from evals.harness import compare, load_cases, passes, summarize

CASE = {
    "id": "c1",
    "expected": {"requirements": {"req-1": True, "req-2": False}, "status": "not_matching"},
}


def _saved(req1, req2, status="not_matching", score=50):
    return {
        "requirements": [
            {"id": "req-1", "passed": req1},
            {"id": "req-2", "passed": req2},
            {"id": "__identity_consistency__", "passed": True},
        ],
        "status": status,
        "ai_match_percent": score,
    }


def test_a_correct_answer_has_nothing_wrong():
    result = compare(CASE, _saved(True, False))
    assert result.wrong == [] and result.status_ok is True and result.expected_score == 50


def test_a_wrong_pass_and_a_wrong_fail_are_told_apart():
    result = compare(CASE, _saved(False, True, status="matching"))
    assert result.false_passes == ["req-2"] and result.false_fails == ["req-1"]
    assert result.status_ok is False


def test_a_requirement_the_model_left_out_counts_as_wrong():
    saved = {"requirements": [{"id": "req-1", "passed": True}], "status": "review", "ai_match_percent": 100}
    result = compare(CASE, saved)
    assert result.missing == ["req-2"] and result.wrong == ["req-2"]


def test_the_summary_flags_flip_flops_and_gates_on_false_passes():
    results = [compare(CASE, _saved(True, False), run=1), compare(CASE, _saved(True, True), run=2)]
    summary = summarize(results)
    assert summary["requirementAccuracy"] == 0.75
    assert summary["falsePasses"] == 1 and summary["unstableCases"] == ["c1"]
    assert not passes(summary, min_accuracy=0.7, max_false_passes=0)
    assert passes(summary, min_accuracy=0.7, max_false_passes=1)


def test_an_error_fails_the_gate():
    summary = summarize([compare(CASE, None, error="RuntimeError: down")])
    assert summary["errors"] == 1 and not passes(summary, 0.0, 99)


def test_cases_load_from_a_folder(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps(CASE), encoding="utf-8")
    [case] = load_cases(tmp_path)
    assert case["id"] == "c1" and case["_dir"] == str(tmp_path)


def test_the_shipped_example_case_is_valid():
    from pathlib import Path

    cases = load_cases(Path(__file__).resolve().parent.parent / "evals" / "cases")
    example = next(c for c in cases if c["id"] == "example_business_graduate")
    assert all((Path(example["_dir"]) / f).exists() for f in example["files"])
