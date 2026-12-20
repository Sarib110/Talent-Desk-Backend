import pytest

from talentdesk.koc_settings import UAT_APIGEE_BASE_URL, KocSettings


def test_everything_is_off_by_default():
    s = KocSettings.from_env({})
    assert not s.source_enabled and not s.writeback_enabled
    assert not s.source_ready and not s.writeback_ready
    assert (s.bq_dataset, s.bq_location) == ("HRSilver", "me-central1")
    assert s.apigee_base_url == UAT_APIGEE_BASE_URL
    assert s.apigee_api_key is None
    assert s.max_batch_records == 50


def test_reads_its_own_variables():
    s = KocSettings.from_env(
        {
            "CV_REC_KOC_SOURCE_ENABLED": "true",
            "CV_REC_KOC_BQ_PROJECT": "own-project",
            "GOOGLE_CLOUD_PROJECT": "app-project",
            "CV_REC_KOC_WRITEBACK_ENABLED": "1",
            "CV_REC_KOC_APIGEE_API_KEY": " secret-key ",
            "CV_REC_KOC_APIGEE_TIMEOUT_SECONDS": "30",
            "CV_REC_KOC_MAX_BATCH_RECORDS": "20",
            "CV_REC_KOC_SCREENER_ID": "screener@kockw.com",
            "CV_REC_KOC_SYNC_ADVERT_ID": "3754644",
            "CV_REC_KOC_SYNC_VACANCY_ID": "64664",
            "CV_REC_KOC_SYNC_APPLICANT_STATUS": "Active Application",
        }
    )
    assert s.source_ready and s.writeback_ready
    assert s.bq_project == "own-project"
    assert s.apigee_api_key == "secret-key"
    assert s.apigee_timeout_seconds == 30.0
    assert s.max_batch_records == 20
    assert s.screener_id == "screener@kockw.com"
    assert (s.sync_advert_id, s.sync_vacancy_id) == (3754644, 64664)
    assert s.sync_applicant_status == "Active Application"


def test_project_falls_back_to_the_apps_own_project():
    assert KocSettings.from_env({"GOOGLE_CLOUD_PROJECT": "app-project"}).bq_project == "app-project"


def test_the_old_modules_koc_variables_switch_nothing_on():
    s = KocSettings.from_env(
        {"KOC_WRITEBACK_ENABLED": "true", "KOC_WRITEBACK_API_KEY": "x", "KOC_ORACLE_DATASET": "Other"}
    )
    assert not s.writeback_enabled
    assert s.apigee_api_key is None
    assert s.bq_dataset == "HRSilver"


def test_the_key_never_shows_in_repr():
    s = KocSettings(writeback_enabled=True, apigee_api_key="secret-key")
    assert "secret-key" not in repr(s)


def test_problems_name_what_is_missing():
    s = KocSettings(source_enabled=True, writeback_enabled=True)
    found = " ".join(s.problems())
    assert "BQ_PROJECT" in found and "APIGEE_API_KEY" in found and "SCREENER_ID" in found
    assert not s.source_ready and not s.writeback_ready


def test_sending_needs_a_screener_and_kocs_lists():
    ready = dict(
        writeback_enabled=True, apigee_api_key="k", screener_id="s@kockw.com", source_enabled=True, bq_project="p"
    )
    assert KocSettings(**ready).writeback_ready
    assert not KocSettings(**dict(ready, screener_id="")).writeback_ready
    no_source = KocSettings(**dict(ready, source_enabled=False))
    assert not no_source.writeback_ready and "KOC's lists" in " ".join(no_source.problems())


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
        KocSettings(**kwargs)


def test_a_bad_number_names_the_variable():
    with pytest.raises(ValueError, match="CV_REC_KOC_SYNC_ADVERT_ID"):
        KocSettings.from_env({"CV_REC_KOC_SYNC_ADVERT_ID": "abc"})
