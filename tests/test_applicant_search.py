from talentdesk.adapters.outbound.postgres import database as db
from talentdesk.domain.local_hiring.filters import SEARCH_MAX_LENGTH


def test_an_empty_search_finds_everyone():
    assert db.like_pattern(None) is None
    assert db.like_pattern("") is None
    assert db.like_pattern("   ") is None


def test_a_search_is_found_anywhere():
    assert db.like_pattern(" 409470 ") == "%409470%"
    assert db.like_pattern("app-8857ed2f") == "%app-8857ed2f%"


def test_spaces_inside_a_search_are_collapsed():
    assert db.like_pattern("Production   Mechanics") == "%Production Mechanics%"


def test_like_wildcards_in_a_search_are_taken_literally():
    assert db.like_pattern("50%") == "%50\\%%"
    assert db.like_pattern("a_b") == "%a\\_b%"
    assert db.like_pattern("a\\b") == "%a\\\\b%"


def test_a_long_search_is_cut_to_the_limit():
    pattern = db.like_pattern("x" * (SEARCH_MAX_LENGTH + 50))
    assert pattern == "%" + "x" * SEARCH_MAX_LENGTH + "%"


def test_the_search_condition_takes_the_pattern_and_the_civil_id_index():
    assert db.APPLICANT_SEARCH_SQL.count("%s") == 2
    assert "ESCAPE '\\'" in db.APPLICANT_SEARCH_SQL
