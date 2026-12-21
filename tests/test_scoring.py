from datetime import datetime, timezone

import pytest

from talentdesk.application.prompts import APPLICANT_DOC_EXTRACTION_AND_EVAL_PROMPT, prompt_version
from talentdesk.domain import scoring


def test_the_identity_check_does_not_count_toward_the_score():
    requirements = [
        {"id": "req-1", "passed": True},
        {"id": "req-2", "passed": False},
        {"id": scoring.IDENTITY_CHECK, "passed": False},
    ]
    assert scoring.match_percent(requirements) == 50


def test_no_requirements_gives_the_default():
    assert scoring.match_percent([]) == 0
    assert scoring.match_percent([{"id": scoring.IDENTITY_CHECK, "passed": True}], default=40) == 40


def test_the_score_rounds_to_a_whole_percent():
    assert scoring.match_percent([{"passed": True}, {"passed": True}, {"passed": False}]) == 67


def test_provenance_names_the_source_model_prompt_and_versions():
    at = datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc)
    record = scoring.provenance(scoring.LLM, model="gemini-2.5-pro", prompt="p", prompt_version="abc", now=at)
    assert record == {
        "source": "llm",
        "model": "gemini-2.5-pro",
        "prompt": "p",
        "promptVersion": "abc",
        "scoringVersion": scoring.SCORING_VERSION,
        "scoredAt": "2026-12-21T09:30:00+00:00",
    }


def test_an_unknown_source_is_refused():
    with pytest.raises(ValueError):
        scoring.provenance("guess")


def test_the_prompt_version_changes_with_the_prompt_text():
    version = prompt_version(APPLICANT_DOC_EXTRACTION_AND_EVAL_PROMPT)
    assert version == prompt_version(APPLICANT_DOC_EXTRACTION_AND_EVAL_PROMPT)
    assert version != prompt_version(APPLICANT_DOC_EXTRACTION_AND_EVAL_PROMPT + " ")
    assert "aiMatchPercent" not in APPLICANT_DOC_EXTRACTION_AND_EVAL_PROMPT
