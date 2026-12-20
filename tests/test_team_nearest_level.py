from talentdesk.adapters.outbound.postgres.team_store import visible_clause
from talentdesk.application.local_hiring import team
from talentdesk.domain.local_hiring import team as rules

ADVERT = 3761200
JOB_1 = {"id": "job-1", "kocAdvertId": ADVERT, "source": "koc", "campaignTitle": None}
JOB_2 = {"id": "job-2", "kocAdvertId": ADVERT, "source": "koc", "campaignTitle": None}
JOBS = [JOB_1, JOB_2]


def row(email, role, scope, scope_id, job_id=None):
    return {"email": email, "role": role, "scope": scope, "scope_id": scope_id, "job_id": job_id}


def person(email, rows, enforced=True):
    access = rules.Access(email=email, name=email, is_admin=False, member=True, enforced=enforced)
    targets = {"advert": access.adverts, "job": access.jobs, "applicant": access.applicants}
    for r in rows:
        if r["email"] == email:
            targets[r["scope"]].setdefault(r["scope_id"], set()).add(r["role"])
    rules.note_named(access, [r for r in rows if r["scope"] in ("job", "applicant")])
    return access


ADVERT_TEAM = [
    row("sara@x.com", team.SCREENER, "advert", str(ADVERT)),
    row("omar@x.com", team.REVIEWER, "advert", str(ADVERT)),
]


def test_the_advert_team_covers_every_job_and_applicant():
    sara, omar = person("sara@x.com", ADVERT_TEAM), person("omar@x.com", ADVERT_TEAM)
    for job in JOBS:
        assert sara.job_roles(job) == {team.SCREENER}
        assert omar.job_roles(job) == {team.REVIEWER}
        assert sara.may(team.SCREENER, job, "any-applicant")
        assert omar.may(team.REVIEWER, job, "any-applicant")


def test_a_job_screener_replaces_the_advert_screeners_there_and_keeps_the_advert_reviewer():
    rows = ADVERT_TEAM + [row("bader@x.com", team.SCREENER, "job", "job-1")]
    sara, omar, bader = (person(e, rows) for e in ("sara@x.com", "omar@x.com", "bader@x.com"))
    assert sara.job_roles(JOB_1) == set()
    assert sara.job_roles(JOB_2) == {team.SCREENER}
    assert bader.job_roles(JOB_1) == {team.SCREENER}
    assert bader.job_roles(JOB_2) == set()
    assert omar.job_roles(JOB_1) == {team.REVIEWER}
    assert not sara.may(team.SCREENER, JOB_1, "a1")
    assert bader.may(team.SCREENER, JOB_1, "a1")
    assert omar.may(team.REVIEWER, JOB_1, "a1")


def test_two_people_named_on_the_job_both_hold_the_role_and_the_advert_person_none():
    rows = ADVERT_TEAM + [
        row("bader@x.com", team.SCREENER, "job", "job-1"),
        row("nora@x.com", team.SCREENER, "job", "job-1"),
    ]
    assert person("bader@x.com", rows).job_roles(JOB_1) == {team.SCREENER}
    assert person("nora@x.com", rows).job_roles(JOB_1) == {team.SCREENER}
    assert person("sara@x.com", rows).job_roles(JOB_1) == set()


def test_the_advert_person_named_on_the_job_too_keeps_the_role_there():
    rows = ADVERT_TEAM + [
        row("bader@x.com", team.SCREENER, "job", "job-1"),
        row("sara@x.com", team.SCREENER, "job", "job-1"),
    ]
    assert person("sara@x.com", rows).job_roles(JOB_1) == {team.SCREENER}


def test_a_job_with_no_one_of_its_own_follows_the_advert_again():
    with_bader = ADVERT_TEAM + [row("bader@x.com", team.SCREENER, "job", "job-1")]
    assert person("sara@x.com", with_bader).job_roles(JOB_1) == set()
    assert person("sara@x.com", ADVERT_TEAM).job_roles(JOB_1) == {team.SCREENER}


def test_an_applicant_screener_replaces_the_job_screener_for_that_applicant_alone():
    rows = ADVERT_TEAM + [
        row("bader@x.com", team.SCREENER, "job", "job-1"),
        row("faisal@x.com", team.SCREENER, "applicant", "a1", "job-1"),
    ]
    bader, faisal, omar = (person(e, rows) for e in ("bader@x.com", "faisal@x.com", "omar@x.com"))
    assert bader.applicant_roles(JOB_1, "a1") == set()
    assert bader.applicant_roles(JOB_1, "a2") == {team.SCREENER}
    assert faisal.applicant_roles(JOB_1, "a1") == {team.SCREENER}
    assert faisal.applicant_roles(JOB_1, "a2") == set()
    assert omar.applicant_roles(JOB_1, "a1") == {team.REVIEWER}


def test_an_applicant_screener_under_a_job_that_follows_the_advert_replaces_the_advert_screener():
    rows = ADVERT_TEAM + [row("faisal@x.com", team.SCREENER, "applicant", "a1", "job-2")]
    assert person("sara@x.com", rows).applicant_roles(JOB_2, "a1") == set()
    assert person("sara@x.com", rows).applicant_roles(JOB_2, "a2") == {team.SCREENER}
    assert person("faisal@x.com", rows).applicant_roles(JOB_2, "a1") == {team.SCREENER}


def test_nothing_is_limited_while_access_by_team_is_off():
    rows = ADVERT_TEAM + [row("bader@x.com", team.SCREENER, "job", "job-1")]
    assert person("sara@x.com", rows, enforced=False).may(team.SCREENER, JOB_1, "a1")


def test_what_each_person_sees_follows_the_rule():
    rows = ADVERT_TEAM + [
        row("bader@x.com", team.SCREENER, "job", "job-1"),
        row("faisal@x.com", team.SCREENER, "applicant", "a1", "job-1"),
    ]
    sara = rules.seen_by(person("sara@x.com", rows), JOBS, set())
    assert sara.jobs == {"job-2"} and sara.advert_keys == {str(ADVERT)}
    assert not sara.sees_job("job-1")

    bader = rules.seen_by(person("bader@x.com", rows), JOBS, set())
    assert bader.jobs == {"job-1"} and bader.hidden == {"a1"}
    assert bader.sees_applicant("job-1", "a2") and not bader.sees_applicant("job-1", "a1")

    omar = rules.seen_by(person("omar@x.com", rows), JOBS, set())
    assert omar.jobs == {"job-1", "job-2"} and omar.hidden == set()
    assert omar.sees_applicant("job-1", "a1")

    faisal = rules.seen_by(person("faisal@x.com", rows), JOBS, {"job-1"})
    assert faisal.jobs == set() and faisal.applicants == {"a1"}
    assert faisal.sees_job("job-1") and faisal.sees_applicant("job-1", "a1")
    assert not faisal.sees_applicant("job-1", "a2")


def test_the_lists_sql_takes_the_hidden_applicants_in_order():
    seen = rules.Visible(
        jobs=frozenset({"job-1"}),
        applicants=frozenset({"a9"}),
        applicant_jobs=frozenset({"job-3"}),
        advert_keys=frozenset({str(ADVERT)}),
        hidden=frozenset({"a1"}),
    )
    sql, params = visible_clause(seen, "a")
    assert sql.count("%s") == 3
    assert "NOT (a.id = ANY(%s::text[]))" in sql
    assert params == [["job-1"], ["a1"], ["a9"]]


def test_a_role_left_vacant_on_a_job_holds_no_one_there_and_does_not_follow_the_advert():
    vacant = {"email": None, "role": team.SCREENER, "scope": "job", "scope_id": "job-1", "job_id": None}
    sara = rules.Access(
        email="sara@x.com",
        name="Sara",
        is_admin=False,
        member=True,
        enforced=True,
        adverts={str(ADVERT): {team.SCREENER}},
    )
    rules.note_named(sara, [vacant])
    assert sara.job_roles(JOB_1) == set()
    assert sara.job_roles(JOB_2) == {team.SCREENER}
    assert not sara.may(team.SCREENER, JOB_1, "a1")


def test_an_admin_may_screen_and_review_anywhere_while_access_by_team_is_on():
    admin = rules.Access(email="huda@x.com", name="Huda", is_admin=True, member=True, enforced=True)
    assert admin.may(team.SCREENER, JOB_1, "a1")
    assert admin.may(team.REVIEWER, JOB_2, "a2")


def test_team_admins_setting_replaces_super_users(monkeypatch):
    monkeypatch.setenv("SUPER_USER_EMAILS", "chief@example.com,second@example.com")
    monkeypatch.setenv("CV_REC_TEAM_ADMINS", "second@example.com, Third@example.com")
    assert team.built_in_admins() == {"second@example.com": "settings", "third@example.com": "settings"}
    monkeypatch.delenv("CV_REC_TEAM_ADMINS")
    assert team.built_in_admins() == {"chief@example.com": "super", "second@example.com": "super"}
