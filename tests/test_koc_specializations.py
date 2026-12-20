import asyncio

from talentdesk.application.local_hiring import specializations, sync

DESCRIPTION = (
    "<p>التخصصات المطلوبة:</p><ul><li>ميكانيكا قوى محركة</li><li>آلات كهربائية</li><li>بترول - انتاج</li></ul>"
)
ITEMS = ["ميكانيكا قوى محركة", "آلات كهربائية", "بترول - انتاج"]


def test_only_descriptions_that_speak_of_specializations_go_to_the_model(monkeypatch):
    calls = []
    monkeypatch.setattr(
        specializations, "_model_json", lambda system, user: calls.append(user) or {"specializations": ITEMS}
    )
    assert specializations.extract("<p>Duties: drive the trucks.</p>") == []
    assert specializations.extract(None) == []
    assert not calls
    assert specializations.extract(DESCRIPTION) == ITEMS
    assert len(calls) == 1


def test_a_failed_model_call_leaves_the_list_for_the_next_sync(monkeypatch):
    monkeypatch.setattr(specializations, "_model_json", lambda system, user: None)
    assert specializations.extract(DESCRIPTION) is None


def test_the_list_is_trimmed_without_repeats():
    assert specializations.clean_items([" بترول - انتاج. ", "بترول - إنتاج", "", None, "Chemistry"]) == [
        "بترول - انتاج",
        "Chemistry",
    ]


def test_plain_words_match_without_the_model_and_the_rest_in_one_call(monkeypatch):
    calls = []

    def model(system, user):
        calls.append(user)
        return {"matches": {"Petroleum Production": 3, "Chemistry": None}}

    monkeypatch.setattr(specializations, "_model_json", model)
    found = specializations.match(ITEMS, ["الات كهربائيه", "Petroleum Production", "Chemistry", " "])
    assert found == {"الات كهربائيه": 1, "Petroleum Production": 2, "Chemistry": specializations.NO_MATCH}
    assert len(calls) == 1 and "الات كهربائيه" not in calls[0]


def test_the_applicant_page_gets_the_list_and_the_applicant_entry():
    stored = {"items": ITEMS, "matches": {"Petroleum Production": 2, "Chemistry": -1}}
    assert specializations.for_applicant(stored, "Petroleum  Production") == {
        "items": ITEMS,
        "major": "Petroleum Production",
        "match": 2,
    }
    assert specializations.for_applicant(stored, "Chemistry")["match"] == specializations.NO_MATCH
    assert specializations.for_applicant(stored, "Geology")["match"] is None
    assert specializations.for_applicant(stored, None)["major"] is None
    assert specializations.for_applicant({"items": []}, "Chemistry") is None
    assert specializations.for_applicant(None, "Chemistry") is None


class SpecStore:
    def __init__(self, stored=None):
        self.stored = stored
        self.saved = []

    async def job_specializations(self, job_id):
        return self.stored

    async def save_job_specializations(self, job_id, value):
        self.stored = value
        self.saved.append(value)


def test_the_sync_reads_a_changed_description_once_and_compares_new_majors_only(monkeypatch):
    monkeypatch.setattr(specializations, "extract", lambda description: ITEMS)
    asked = []
    monkeypatch.setattr(
        specializations, "match", lambda items, majors: asked.append(sorted(majors)) or {m: 0 for m in majors}
    )
    store = SpecStore()
    vacancy = {"BRIEF_DESCRIPTION": DESCRIPTION}
    asyncio.run(sync._sync_specializations(store, {"id": "job-1"}, vacancy, ["A", "B", None]))
    assert store.stored["items"] == ITEMS and store.stored["matches"] == {"A": 0, "B": 0}
    asyncio.run(sync._sync_specializations(store, {"id": "job-1"}, vacancy, ["A", "C"]))
    assert asked == [["A", "B"], ["C"]]
    assert store.stored["matches"] == {"A": 0, "B": 0, "C": 0}


def test_a_store_without_specializations_skips_them():
    class Bare:
        pass

    asyncio.run(sync._sync_specializations(Bare(), {"id": "job-1"}, {"BRIEF_DESCRIPTION": DESCRIPTION}, ["A"]))
