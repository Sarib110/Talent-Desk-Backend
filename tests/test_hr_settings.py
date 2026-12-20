import pytest

from talentdesk.hr_settings import UAT_APIGEE_BASE_URL, HrSettings


def test_everything_is_off_by_default():
    s = HrSettings.from_env({})
    assert not s.source_enabled and not s.writeback_enabled
    assert not s.source_ready and not s.writeback_ready
    assert (s.bq_dataset, s.bq_location) == ("HRSilver", "me-central1")
    assert s.apigee_base_url == UAT_APIGEE_BASE_URL
    assert s.apigee_api_key is None
    assert s.max_batch_records == 50


def test_reads_its_own_variables():
    s = HrSettings.from_env(
        {
            "HR_SOURCE_ENABLED": "true",
            "HR_BQ_PROJECT": "own-project",
            "GOOGLE_CLOUD_PROJECT": "app-project",
            "HR_WRITEBACK_ENABLED": "1",
            "HR_APIGEE_API_KEY": " secret-key ",
            "HR_APIGEE_TIMEOUT_SECONDS": "30",
            "HR_MAX_BATCH_RECORDS": "20",
            "HR_SCREENER_ID": "screener@example.com",
            "HR_SYNC_ADVERT_ID": "3754644",
            "HR_SYNC_VACANCY_ID": "64664",
            "HR_SYNC_APPLICANT_STATUS": "Active Application",
        }
    )
    assert s.source_ready and s.writeback_ready
    assert s.bq_project == "own-project"
    assert s.apigee_api_key == "secret-key"
    assert s.apigee_timeout_seconds == 30.0
    assert s.max_batch_records == 20
    assert s.screener_id == "screener@example.com"
    assert (s.sync_advert_id, s.sync_vacancy_id) == (3754644, 64664)
    assert s.sync_applicant_status == "Active Application"


def test_project_falls_back_to_the_apps_own_project():
    assert HrSettings.from_env({"GOOGLE_CLOUD_PROJECT": "app-project"}).bq_project == "app-project"


def test_the_key_never_shows_in_repr():
    s = HrSettings(writeback_enabled=True, apigee_api_key="secret-key")
    assert "secret-key" not in repr(s)


def test_problems_name_what_is_missing():
    s = HrSettings(source_enabled=True, writeback_enabled=True)
    found = " ".join(s.problems())
    assert "BQ_PROJECT" in found and "APIGEE_API_KEY" in found and "SCREENER_ID" in found
    assert not s.source_ready and not s.writeback_ready


def test_sending_needs_a_screener_and_hrs_lists():
    ready = dict(
        writeback_enabled=True, apigee_api_key="k", screener_id="s@example.com", source_enabled=True, bq_project="p"
    )
    assert HrSettings(**ready).writeback_ready
    assert not HrSettings(**dict(ready, screener_id="")).writeback_ready
    no_source = HrSettings(**dict(ready, source_enabled=False))
    assert not no_source.writeback_ready and "Oracle's lists" in " ".join(no_source.problems())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"bq_dataset": "HR Silver; DROP"},
        {"bq_project": "bad`project"},
        {"apigee_timeout_seconds": 0},
        {"max_batch_records": 0},
        {"apigee_base_url": "http://plain-http.example"},
    ],
)
def test_bad_values_are_refused(kwargs):
    with pytest.raises(ValueError):
        HrSettings(**kwargs)


def test_a_bad_number_names_the_variable():
    with pytest.raises(ValueError, match="HR_SYNC_ADVERT_ID"):
        HrSettings.from_env({"HR_SYNC_ADVERT_ID": "abc"})
