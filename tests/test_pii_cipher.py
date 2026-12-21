import pytest
from cryptography.fernet import Fernet

from talentdesk.adapters.outbound import pii_cipher
from talentdesk.adapters.outbound.postgres import applicant_store
from talentdesk.adapters.outbound.postgres import database as db

KEY = Fernet.generate_key().decode()
OLD_KEY = Fernet.generate_key().decode()


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setenv("PII_ENCRYPTION_KEYS", KEY)
    monkeypatch.delenv("PII_INDEX_KEY", raising=False)
    pii_cipher.reset()
    yield
    pii_cipher.reset()


@pytest.fixture
def no_key(monkeypatch):
    monkeypatch.delenv("PII_ENCRYPTION_KEYS", raising=False)
    monkeypatch.delenv("PII_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("PII_INDEX_KEY", raising=False)
    pii_cipher.reset()
    yield
    pii_cipher.reset()


def test_a_civil_id_is_sealed_and_opened_again(keyed):
    sealed = pii_cipher.seal("290010112345")
    assert sealed.startswith(pii_cipher.PREFIX) and "290010112345" not in sealed
    assert pii_cipher.unseal(sealed) == "290010112345"
    assert pii_cipher.seal(sealed) == sealed


def test_placeholders_without_digits_stay_readable(keyed):
    assert pii_cipher.seal("Pending Civil ID") == "Pending Civil ID"
    assert pii_cipher.index("Pending Civil ID") is None


def test_without_a_key_values_stay_plain(no_key):
    assert not pii_cipher.enabled()
    assert pii_cipher.seal("290010112345") == "290010112345"
    assert pii_cipher.index("290010112345") is None


def test_a_sealed_value_without_its_key_is_never_shown_raw(keyed, monkeypatch):
    sealed = pii_cipher.seal("290010112345")
    monkeypatch.setenv("PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    pii_cipher.reset()
    assert pii_cipher.unseal(sealed) == pii_cipher.UNREADABLE


def test_an_old_key_still_opens_and_rotation_moves_to_the_new_key(monkeypatch):
    monkeypatch.setenv("PII_ENCRYPTION_KEYS", OLD_KEY)
    pii_cipher.reset()
    old = pii_cipher.seal("290010112345")
    monkeypatch.setenv("PII_ENCRYPTION_KEYS", f"{KEY},{OLD_KEY}")
    pii_cipher.reset()
    assert pii_cipher.unseal(old) == "290010112345"
    rotated = pii_cipher.rotate(old)
    monkeypatch.setenv("PII_ENCRYPTION_KEYS", KEY)
    pii_cipher.reset()
    assert pii_cipher.unseal(rotated) == "290010112345"
    pii_cipher.reset()


def test_the_index_matches_the_same_digits_however_written(keyed):
    assert pii_cipher.index("2900 1011 2345") == pii_cipher.index("290010112345")
    assert pii_cipher.index(pii_cipher.seal("290010112345")) == pii_cipher.index("290010112345")
    assert pii_cipher.index("290010112346") != pii_cipher.index("290010112345")


def test_form_rows_and_document_fields_are_sealed_and_opened(keyed):
    rows = [
        {"labelKey": "applicantDetail.form.civilId", "value": "290010112345"},
        {"labelKey": "applicantDetail.form.passportNo", "value": "P1234567"},
        {"labelKey": "applicantDetail.form.fullName", "value": "Made-up Person"},
    ]
    sealed = pii_cipher.seal_json(rows)
    assert pii_cipher.is_sealed(sealed[0]["value"]) and pii_cipher.is_sealed(sealed[1]["value"])
    assert sealed[2]["value"] == "Made-up Person"
    assert pii_cipher.unseal_json(sealed) == rows
    docs = {"doc-1": {"extractedFields": {"civilId": "290010112345", "gpa": "3.1"}}}
    sealed_docs = pii_cipher.seal_json(docs)
    assert pii_cipher.is_sealed(sealed_docs["doc-1"]["extractedFields"]["civilId"])
    assert sealed_docs["doc-1"]["extractedFields"]["gpa"] == "3.1"
    assert pii_cipher.unseal_json(sealed_docs) == docs


def test_an_applicant_read_from_the_database_shows_plain_values(keyed):
    row = {
        "id": "app-1",
        "name": "Made-up Person",
        "civil_id": pii_cipher.seal("290010112345"),
        "specialization": "",
        "institution": "",
        "gpa": "",
        "applied_at": "",
        "oracle_sync_status": "",
        "oracle_sync_time": "",
        "attachment_slots": [],
        "attached_count": 0,
        "total_attachments": 0,
        "ai_match_percent": 0,
        "ai_match_status": "",
        "status": "",
        "intact_count": 0,
        "review_count": 0,
        "missing_count": 0,
        "ai_summary_key": "",
        "requirements_json": [],
        "attachments_json": [],
        "left_form_json": pii_cipher.seal_json([{"labelKey": "applicantDetail.form.civilId", "value": "290010112345"}]),
        "right_form_json": [],
        "extracted_docs_data_json": {},
    }
    app = db._format_applicant(row)
    assert app["civilId"] == "290010112345" and app["leftFormFields"][0]["value"] == "290010112345"


def test_assistant_edits_are_sealed_with_an_index(keyed):
    out = applicant_store._sealed(
        {
            "civil_id": "290010112345",
            "left_form_json": [{"labelKey": "applicantDetail.form.civilId", "value": "290010112345"}],
        }
    )
    assert pii_cipher.is_sealed(out["civil_id"]) and out["civil_id_index"] == pii_cipher.index("290010112345")
    assert pii_cipher.is_sealed(out["left_form_json"][0]["value"]) and out["pii_sealed"] is True
