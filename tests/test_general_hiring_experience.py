from datetime import date

from talentdesk.domain import experience as xp

TODAY = date(2026, 12, 12)


def test_dates_keep_the_precision_they_are_written_in():
    assert xp.parse_when("2015-03").precision == "month"
    assert xp.parse_when("Mar 2015").day == date(2015, 3, 1)
    assert xp.parse_when("03/2015").day == date(2015, 3, 1)
    assert xp.parse_when("5 March 2016").precision == "day"
    assert xp.parse_when("2012").precision == "year"
    assert xp.parse_when("") is None and xp.parse_when("sometime") is None
    assert xp.is_present("Present") and xp.is_present("till date") and not xp.is_present("2019")


def test_a_month_year_period_runs_from_the_last_day_of_its_first_month_to_the_first_day_of_its_last():
    start, end = xp.parse_when("2015-03"), xp.parse_when("2018-06")
    assert xp.start_day(start) == date(2015, 3, 31) and xp.end_day(end) == date(2018, 6, 1)
    result = xp.total_experience([{"employer": "A", "start": "2015-03", "end": "2018-06"}], "2010-06", today=TODAY)
    assert result.text == "3 years 2 months" and result.months == 38


def test_internships_and_work_before_the_degree_do_not_count_and_overlaps_count_once():
    history = [
        {"employer": "Second Co", "start": "2014-01", "end": "Present"},
        {"employer": "First Co", "start": "2009-09", "end": "2014-06"},
        {"employer": "Trainee Co", "start": "2008-07", "end": "2008-09", "internship": True},
        {"employer": "Student Job", "start": "2005-01", "end": "2006-01"},
    ]
    result = xp.total_experience(history, "2009-06", today=TODAY)
    by_employer = {p.employer: p for p in result.periods}
    assert by_employer["Trainee Co"].excluded == "internship"
    assert by_employer["Student Job"].excluded == "before the degree"
    assert any("overlap" in note for note in result.notes)
    assert result.text == "17 years 2 months" and result.sure


def test_work_that_started_before_the_degree_counts_from_the_degree():
    result = xp.total_experience([{"employer": "A", "start": "2008-01", "end": "2012-01"}], "2010-01", today=TODAY)
    [period] = result.periods
    assert period.counted_from == date(2010, 1, 31) and "degree" in period.note
    assert result.text == "1 year 11 months"


def test_year_only_dates_and_a_missing_degree_date_make_the_figure_one_to_check():
    assert not xp.total_experience([{"employer": "A", "start": "2012", "end": "2016"}], "2010-06", today=TODAY).sure
    no_degree = xp.total_experience([{"employer": "A", "start": "2012-01", "end": "2016-01"}], None, today=TODAY)
    assert not no_degree.sure and any("degree" in n for n in no_degree.notes)


def test_no_work_history_is_not_stated():
    result = xp.total_experience([], "2010-06", today=TODAY)
    assert result.text == "Not Stated" and not result.stated and result.months == 0


def test_the_years_a_requirement_asks_and_what_it_asks_beyond_them():
    assert xp.years_asked("15 Years").years == 15 and xp.years_asked("15 Years").conditions == ""
    assert xp.years_asked("Minimum 3 years post qualification experience").years == 3
    asked = xp.years_asked("5 years in ENT after the master degree")
    assert asked.years == 5 and "ENT" in asked.conditions
    assert xp.years_asked("Relevant experience").years is None


def test_age_only_from_a_full_date_of_birth():
    assert xp.age_from_birth("1980-05-20", TODAY) == 46
    assert xp.age_from_birth("1980", TODAY) is None
    assert xp.age_from_birth("", TODAY) is None
