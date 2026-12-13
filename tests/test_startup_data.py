import pytest
from werkzeug.datastructures import MultiDict

from app.core.sqlexport import check_integrity
from app.services import lab, pharmacy, startup_data
from app.services.drug_classes import classes_of
from app.services.ranges import flag, parse_range
from tests.test_tenancy import user_in


def test_arabic_semicolon_in_sex_specific_ranges_is_understood():
    text = "ذكر: 13–18؛ أنثى: 12–16"
    assert parse_range(text, "M")[:2] == (13.0, 18.0) and parse_range(text, "F")[:2] == (12.0, 16.0)
    assert flag("11", text, "أنثى") == "L" and flag("11", text, "ذكر") == "L" and flag("17", text, "أنثى") == "H"


def test_seed_data_is_internally_consistent():
    codes = [r[0] for r in startup_data.LAB_TESTS]
    assert len(codes) == len(set(codes))
    from app.services.lab_templates import STARTER_TEMPLATES
    assert not set(codes) & {t["code"] for t in STARTER_TEMPLATES}
    for row in startup_data.LAB_TESTS:  # every non-empty range must be parseable (qualitative text is allowed)
        rng = row[6]
        if rng and any(ch.isdigit() for ch in rng):
            assert parse_range(rng, "M") is not None or parse_range(rng, "F") is not None, row
    keys = [(d[0], d[1], d[2]) for d in startup_data.FORMULARY]
    assert len(keys) == len(set(keys))
    assert all(d[5] is False or d[4] is True for d in startup_data.FORMULARY)  # controlled => prescription only


def test_seed_is_idempotent_unapproved_by_default_and_never_overwrites(app):
    store = app.extensions["json_store"]
    admin = user_in(store, "boss")
    first = startup_data.seed_startup(store, admin, ["lab", "pharmacy"])
    d = store.read()
    assert first["tests"] == len(d["tests"]) >= 70 and first["drugs"] == len(d["drugs"]) >= 100
    assert all(not t["template_approved"] and not t["reference_verified"] and t["price"] == 0 for t in d["tests"])
    assert first["unapproved_tests"] == len(d["tests"]) and first["unpriced_drugs"] == len(d["drugs"])
    # a business edit survives a second run
    store.update(lambda x: x["tests"][0].update(price=77.0))
    again = startup_data.seed_startup(store, admin, ["lab", "pharmacy"])
    assert again["tests"] == 0 and again["supplies"] == 0 and again["drugs"] == 0
    assert store.read()["tests"][0]["price"] == 77.0
    assert check_integrity(store.read()) == []


def test_unapproved_tests_cannot_be_ordered_until_reviewed_then_flags_work(app):
    store = app.extensions["json_store"]
    admin = user_in(store, "boss")
    startup_data.seed_startup(store, admin, ["lab"])
    patient = lab.create_patient(store, {"name": "سارة", "phone": "0500000001", "gender": "أنثى", "date_of_birth": "1990-01-01"}, admin)
    cbc = next(t for t in store.read()["tests"] if t["code"] == "CBC")
    with pytest.raises(Exception):
        lab.create_order(store, patient["id"], [cbc["id"]], admin)
    store2 = app.extensions["json_store"]
    store2.update(lambda x: next(t for t in x["tests"] if t["code"] == "CBC").update(template_approved=True))
    order = lab.create_order(store, patient["id"], [cbc["id"]], admin)
    assert order["id"]


def test_approve_flag_records_reviewer_and_pharmacy_allergy_screen_matches_seeded_names(app):
    store = app.extensions["json_store"]
    admin = user_in(store, "boss")
    startup_data.seed_startup(store, admin, ["lab", "pharmacy"], approve_lab=True)
    d = store.read()
    assert all(t["template_approved"] and t["template_approved_by"] == admin["id"] for t in d["tests"])
    amox = next(x for x in d["drugs"] if x["generic_name"] == "Amoxicillin")
    assert "penicillins" in classes_of(amox["generic_name"]) and amox["requires_prescription"]
    tramadol = next(x for x in d["drugs"] if x["generic_name"] == "Tramadol")
    assert tramadol["controlled"] and tramadol["requires_prescription"]


def test_admin_page_and_cli_seed(app, login):
    store = app.extensions["json_store"]
    user_in(store, "owner")
    c = app.test_client()
    c.post("/login", data={"username": "owner", "password": "long-test-password"})
    assert c.post("/admin/data/seed-startup", data={"modules": []}).status_code == 302
    r = c.post("/admin/data/seed-startup", data={"modules": ["lab", "pharmacy"]}, follow_redirects=True)
    assert r.status_code == 200 and len(store.read()["drugs"]) >= 100
    out = app.test_cli_runner().invoke(args=["data", "seed-startup"])
    assert out.exit_code == 0 and "tests: 0" in out.output
    assert 'list="specialties"' in app.test_client().get("/signup").get_data(as_text=True)
