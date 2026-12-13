import json
import sqlite3
from datetime import date, datetime, timedelta

import pytest
from werkzeug.datastructures import MultiDict

from app.core.sqlexport import check_integrity, export_sql
from app.core.common import ServiceError
from app.services import accounts, appointments, billing, clinic, integrations, medical, pharmacy
from app.services.lab import (approve_order, create_order, create_patient, create_test, enter_result,
                              update_sample)


def md(**kwargs):
    m = MultiDict()
    for key, value in kwargs.items():
        for v in (value if isinstance(value, list) else [value]):
            m.add(key, v)
    return m


@pytest.fixture
def store(app):
    return app.extensions["json_store"]


@pytest.fixture
def admin(make_user):
    return make_user("admin", "admin")


def next_weekday_slot(profile_hours_day=None):
    day = date.today() + timedelta(days=1)
    return day


def doctor_with_hours(store, make_user):
    user = make_user("drali", "doctor")
    profile = accounts.ensure_profile(store, user)
    day = date.today() + timedelta(days=1)
    hours = {str(day.weekday()): [["09:00", "11:00"]]}

    def op(data):
        p = next(x for x in data["provider_profiles"] if x["id"] == profile["id"])
        p.update(weekly_hours=hours, slot_minutes=30, consultation_fee=300.0, verification_status="verified",
                 published=True, full_name="د. علي", specialty="باطنة")
    store.update(op)
    return user, profile["id"], day


# ------------------------------------------------------------------ storage
def test_each_collection_is_its_own_file_and_only_changed_files_are_rewritten(app, store, admin):
    directory = store.dir
    assert (directory / "users.json").exists() and (directory / "patients.json").exists()
    before = (directory / "patients.json").stat().st_mtime_ns
    store.update(lambda d: d["inventory_items"].append(
        {"id": "i1", "name": "x", "unit": "u", "reorder_level": 0, "created_at": "t"}))
    assert (directory / "patients.json").stat().st_mtime_ns == before
    payload = json.loads((directory / "inventory_items.json").read_text("utf-8"))
    assert payload["collection"] == "inventory_items" and payload["records"][0]["id"] == "i1"


def test_legacy_single_file_store_is_migrated(tmp_path):
    from app import create_app
    legacy = tmp_path / "store.json"
    legacy.write_text(json.dumps({"users": [], "patients": [{"id": "p1", "name": "قديم", "phone": "1",
                                                          "medical_record_number": "MR-1"}],
                                  "demo_seeded": True}, ensure_ascii=False), "utf-8")
    app = create_app({"TESTING": True, "SECRET_KEY": "k", "DATA_FILE": str(legacy)})
    data = app.extensions["json_store"].read()
    assert data["patients"][0]["name"] == "قديم" and data["demo_seeded"] is True
    assert not legacy.exists() and (tmp_path / "store.json.migrated").exists()


def full_flow(store, make_user):
    """Create data across every module and return the actors."""
    admin = make_user("admin", "admin")
    doctor, provider_id, day = doctor_with_hours(store, make_user)
    pharmacist = make_user("pharma", "pharmacist")
    patient = create_patient(store, {"name": "مريض", "phone": "0100"}, admin)
    medical.update_profile(store, patient["id"], md(allergies="Penicillin", blood_type="A+"), doctor)
    test = create_test(store, {"name": "سكر", "price": "50", "code": "GLU"}, admin)
    drug = pharmacy.create_drug(store, {"generic_name": "Paracetamol", "price": "10", "strength": "500mg",
                                        "reorder_level": "5"}, pharmacist)
    pharmacy.receive_batch(store, {"drug_id": drug["id"], "batch_number": "B1", "quantity": "20",
                                   "expiry_date": (date.today() + timedelta(days=400)).isoformat()}, pharmacist)
    appt = appointments.book(store, {"patient_id": patient["id"], "provider_id": provider_id,
                                     "start_at": f"{day.isoformat()}T09:00"}, admin)
    enc = clinic.start_encounter(store, patient["id"], provider_id, doctor, appt["id"])
    medical.record_vitals(store, patient["id"], md(systolic="120", diastolic="80", weight_kg="70", height_cm="170"),
                          doctor, enc["id"])
    clinic.save_notes(store, enc["id"], md(chief_complaint="صداع", assessment="Tension", diagnoses="Headache"), doctor)
    clinic.order_labs(store, enc["id"], [test["id"]], doctor)
    rx = clinic.prescribe(store, enc["id"], md(drug_name="Paracetamol", dose="1", frequency="tid",
                                              duration_days="3", quantity="9", drug_id=""), doctor)
    clinic.close_encounter(store, enc["id"], doctor)
    pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "9"}], pharmacist, prescription_id=rx["id"])
    return admin


def test_export_sql_loads_into_sqlite_with_foreign_keys_enforced(app, store, make_user):
    full_flow(store, make_user)
    data = store.read()
    assert check_integrity(data) == []
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(export_sql(data))
    assert db.execute("SELECT count(*) FROM patients").fetchone()[0] == len(data["patients"])
    assert db.execute("SELECT count(*) FROM order_items").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM prescription_items").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM sale_lines").fetchone()[0] == 1
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    # joins work: every invoice line is reachable from its invoice
    assert db.execute("SELECT count(*) FROM invoice_lines l JOIN invoices i ON i.id = l.parent_id").fetchone()[0] >= 3


def test_integrity_check_reports_dangling_reference(app, store, make_user):
    admin = make_user("admin", "admin")
    store.update(lambda d: d["appointments"].append({
        "id": "a", "kind": "clinic", "patient_id": "missing", "provider_id": None,
        "start_at": "2030-01-01T09:00", "end_at": "2030-01-01T09:20", "status": "confirmed"}))
    assert any("appointments[a].patient_id" in p for p in check_integrity(store.read()))


# --------------------------------------------------- accounts & providers
def test_self_registration_requires_invite_then_approval_then_verification(app, store, login, make_user):
    admin = make_user("admin", "admin")
    org = store.read()["organizations"][0]
    form = md(username="drsara", password="very-long-password", confirm_password="very-long-password",
              kind="doctor", full_name="د. سارة", license_number="EG-123", specialty="جلدية",
              invite_code="wrong")
    with pytest.raises(ServiceError, match="رمز الدعوة"):
        accounts.register_provider(store, form)
    form["invite_code"] = org["invite_code"]
    user = accounts.register_provider(store, form)
    client = app.test_client()
    pending = client.post("/login", data={"username": "drsara", "password": "very-long-password"})
    assert pending.status_code == 200  # blocked, stays on login page
    accounts.set_user_approval(store, user["id"], True, admin)
    client = login("drsara", "very-long-password")
    assert client.get("/profile").status_code == 200
    profile = next(p for p in store.read()["provider_profiles"] if p["user_id"] == user["id"])
    assert accounts.public_directory(store.read()) == []  # not verified, not published
    with pytest.raises(ServiceError, match="التحقق"):
        accounts.update_profile(store, profile["id"], md(full_name="د. سارة", published="yes"), user)
    accounts.verify_provider(store, profile["id"], True, admin)
    accounts.update_profile(store, profile["id"], md(full_name="د. سارة", published="yes",
                                                     start_0="09:00", end_0="12:00"), user)
    assert [p["id"] for p in accounts.public_directory(store.read())] == [profile["id"]]
    assert client.get("/providers").status_code == 200
    # changing the license voids verification and unpublishes
    accounts.update_profile(store, profile["id"], md(full_name="د. سارة", license_number="NEW-1"), user)
    assert accounts.public_directory(store.read()) == []


def test_provider_cannot_edit_someone_elses_profile(app, store, make_user):
    a, b = make_user("a", "doctor"), make_user("b", "doctor")
    pa = accounts.ensure_profile(store, a)
    with pytest.raises(ServiceError, match="آخر"):
        accounts.update_profile(store, pa["id"], md(full_name="x"), b)


# ------------------------------------------------------------ appointments
def test_booking_prevents_double_booking_and_off_schedule_slots(app, store, make_user):
    admin = make_user("admin", "admin")
    doctor, provider_id, day = doctor_with_hours(store, make_user)
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    other = create_patient(store, {"name": "ن", "phone": "2"}, admin)
    slots = appointments.available_slots(store.read(), provider_id, day)
    assert slots == [f"{day}T09:00", f"{day}T09:30", f"{day}T10:00", f"{day}T10:30"]
    appointments.book(store, {"patient_id": patient["id"], "provider_id": provider_id, "start_at": slots[0]}, admin)
    with pytest.raises(ServiceError, match="غير متاح"):
        appointments.book(store, {"patient_id": other["id"], "provider_id": provider_id, "start_at": slots[0]}, admin)
    with pytest.raises(ServiceError, match="غير متاح"):
        appointments.book(store, {"patient_id": other["id"], "provider_id": provider_id,
                                  "start_at": f"{day}T14:00"}, admin)
    appt = store.read()["appointments"][0]
    appointments.set_status(store, appt["id"], "cancelled", admin, "اعتذر")
    assert slots[0] in appointments.available_slots(store.read(), provider_id, day)


def test_public_booking_creates_requested_appointment(app, store, make_user):
    make_user("admin", "admin")
    doctor, provider_id, day = doctor_with_hours(store, make_user)
    client = app.test_client()
    assert client.get(f"/providers/{provider_id}").status_code == 200
    response = client.post(f"/providers/{provider_id}", data={"name": "زائر", "phone": "0111", "start_at": f"{day}T09:30"})
    assert response.status_code == 302
    appt = store.read()["appointments"][0]
    assert appt["status"] == "requested" and appt["source"] == "public"


# ------------------------------------------------------------------- clinic
def test_clinic_flow_links_lab_order_prescription_and_invoice(app, store, make_user):
    full_flow(store, make_user)
    data = store.read()
    enc = data["encounters"][0]
    assert enc["status"] == "closed" and data["appointments"][0]["status"] == "completed"
    order = data["orders"][0]
    assert order["encounter_id"] == enc["id"] and order["source"] == "clinic" and order["invoice_id"]
    modules = {i["module"] for i in data["invoices"]}
    assert modules == {"lab", "clinic", "pharmacy"}
    assert data["prescriptions"][0]["status"] == "dispensed"
    assert data["vitals"][0]["bmi"] == 24.2


def test_prescribing_blocks_allergy_unless_overridden(app, store, make_user):
    admin = make_user("admin", "admin")
    doctor, provider_id, _ = doctor_with_hours(store, make_user)
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    medical.update_profile(store, patient["id"], md(allergies="penicillin"), doctor)
    enc = clinic.start_encounter(store, patient["id"], provider_id, doctor)
    form = md(drug_name="Penicillin V", quantity="10", dose="1", frequency="bid", duration_days="5")
    with pytest.raises(ServiceError, match="حساسية"):
        clinic.prescribe(store, enc["id"], form, doctor)
    form["allergy_override_reason"] = "no alternative, monitored"
    rx = clinic.prescribe(store, enc["id"], form, doctor)
    assert "تجاوز حساسية" in rx["notes"]


def test_doctor_cannot_touch_another_doctors_encounter(app, store, make_user):
    admin = make_user("admin", "admin")
    doctor, provider_id, _ = doctor_with_hours(store, make_user)
    other = make_user("drb", "doctor")
    accounts.ensure_profile(store, other)
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    enc = clinic.start_encounter(store, patient["id"], provider_id, doctor)
    with pytest.raises(ServiceError, match="آخر"):
        clinic.save_notes(store, enc["id"], md(assessment="x"), other)
    with pytest.raises(ServiceError, match="تقييم"):
        clinic.close_encounter(store, enc["id"], doctor)


# ----------------------------------------------------------------- pharmacy
def stock_drug(store, pharmacist, price="10", batches=(("B1", 200, 5), ("B2", 100, 5)), **extra):
    drug = pharmacy.create_drug(store, {"generic_name": extra.pop("generic_name", "Amoxicillin"), "price": price,
                                        **extra}, pharmacist)
    for number, days, qty in batches:
        pharmacy.receive_batch(store, {"drug_id": drug["id"], "batch_number": number, "quantity": str(qty),
                                       "expiry_date": (date.today() + timedelta(days=days)).isoformat()}, pharmacist)
    return drug


def test_sales_use_earliest_expiry_first_and_all_or_nothing(app, store, make_user):
    pharmacist = make_user("ph", "pharmacist")
    drug = stock_drug(store, pharmacist, batches=(("LATE", 300, 5), ("SOON", 100, 5)))
    sale = pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "7"}], pharmacist)
    assert [(a["batch_number"], a["quantity"]) for a in sale["lines"][0]["allocations"]] == [("SOON", 5.0), ("LATE", 2.0)]
    assert pharmacy.stock_on_hand(store.read(), drug["id"]) == 3
    with pytest.raises(ServiceError, match="غير كافٍ"):
        pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "4"}], pharmacist)
    assert pharmacy.stock_on_hand(store.read(), drug["id"]) == 3  # nothing deducted on failure
    assert sale["total"] == 70.0 and len(store.read()["stock_movements"]) == 4


def test_expired_batches_are_never_sold_and_are_flagged(app, store, make_user):
    pharmacist = make_user("ph", "pharmacist")
    drug = stock_drug(store, pharmacist, batches=(("OK", 100, 2),))
    store.update(lambda d: d["drug_batches"].append({
        "id": "old", "drug_id": drug["id"], "batch_number": "OLD", "expiry_date": "2020-01-01",
        "quantity_received": 50, "quantity_on_hand": 50, "unit_cost": 1, "supplier_id": None,
        "received_at": "2019-01-01T00:00:00+00:00", "received_by": None}))
    with pytest.raises(ServiceError, match="غير كافٍ"):
        pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "3"}], pharmacist)
    alerts = pharmacy.alerts(store.read())
    assert [a["batch"]["batch_number"] for a in alerts["expired"]] == ["OLD"]
    pharmacy.adjust_batch(store, "old", -50, "إعدام منتهي", pharmacist, write_off=True)
    assert pharmacy.alerts(store.read())["expired"] == []
    with pytest.raises(ServiceError, match="سالباً"):
        pharmacy.adjust_batch(store, "old", -1, "x", pharmacist)


def test_prescription_only_and_controlled_rules(app, store, make_user):
    admin = make_user("admin", "admin")
    pharmacist, assistant = make_user("ph", "pharmacist"), make_user("as", "pharmacy_assistant")
    drug = stock_drug(store, pharmacist, requires_prescription="yes", generic_name="Cefixime")
    with pytest.raises(ServiceError, match="وصفة"):
        pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "1"}], pharmacist)
    controlled = stock_drug(store, pharmacist, controlled="yes", generic_name="Tramadol")
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    rx = store.update(lambda d: d["prescriptions"].append({
        "id": "rx1", "number": "RX-1", "patient_id": patient["id"], "encounter_id": None, "provider_id": None,
        "status": "issued", "notes": "", "created_at": "t", "created_by": None, "source": "external",
        "external_ref": "", "dispensed_at": None,
        "items": [{"drug_id": None, "drug_name": "tramadol", "dose": "", "frequency": "", "duration_days": 1,
                   "quantity": 2, "instructions": "", "dispensed_quantity": 0.0}]}))
    with pytest.raises(ServiceError, match="صيدلي"):
        pharmacy.sell(store, [{"drug_id": controlled["id"], "quantity": "1"}], assistant, prescription_id="rx1")
    pharmacy.sell(store, [{"drug_id": controlled["id"], "quantity": "1"}], pharmacist, prescription_id="rx1")
    assert store.read()["prescriptions"][0]["status"] == "partially_dispensed"  # name auto-linked, 1 of 2
    with pytest.raises(ServiceError, match="تتجاوز"):
        pharmacy.sell(store, [{"drug_id": controlled["id"], "quantity": "2"}], pharmacist, prescription_id="rx1")
    pharmacy.sell(store, [{"drug_id": controlled["id"], "quantity": "1"}], pharmacist, prescription_id="rx1")
    assert store.read()["prescriptions"][0]["status"] == "dispensed"


def test_pos_allergy_check_for_identified_customer(app, store, make_user):
    admin = make_user("admin", "admin")
    pharmacist = make_user("ph", "pharmacist")
    doctor = make_user("dr", "doctor")
    drug = stock_drug(store, pharmacist, generic_name="Amoxicillin")
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    medical.update_profile(store, patient["id"], md(allergies="amoxicillin"), doctor)
    with pytest.raises(ServiceError, match="حساسية"):
        pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "1"}], pharmacist, patient_id=patient["id"])
    pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "1"}], pharmacist, patient_id=patient["id"],
                  allergy_override="تحقق مع الطبيب")


# ------------------------------------------------------------------ billing
def test_payments_update_invoice_and_lab_order(app, store, make_user):
    admin = make_user("admin", "admin")
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    test = create_test(store, {"name": "س", "price": "100"}, admin)
    order = create_order(store, patient["id"], [test["id"]], admin)
    invoice = store.read()["invoices"][0]
    billing.record_payment(store, invoice["id"], md(amount="40", method="cash"), admin)
    assert store.read()["orders"][0]["paid"] == 40 and store.read()["invoices"][0]["status"] == "partial"
    with pytest.raises(ServiceError, match="المتبقي"):
        billing.record_payment(store, invoice["id"], md(amount="100", method="cash"), admin)
    billing.record_payment(store, invoice["id"], md(amount="60", method="card"), admin)
    assert store.read()["invoices"][0]["status"] == "paid"


# --------------------------------------------------------------------- API
def token_for(store, admin, *scopes, name="partner"):
    _, plain = integrations.create_token(store, md(name=name, scopes=list(scopes)), admin)
    return {"Authorization": f"Bearer {plain}"}


def test_api_requires_valid_token_and_scope(app, store, make_user):
    admin = make_user("admin", "admin")
    client = app.test_client()
    assert client.get("/api/v1/lab/tests").status_code == 401
    headers = token_for(store, admin, "patients:read")
    assert client.get("/api/v1/lab/tests", headers=headers).status_code == 403
    assert client.get("/api/v1/patients?phone=1", headers=headers).status_code == 200
    stored = store.read()["api_tokens"][0]
    assert headers["Authorization"][7:] not in json.dumps(stored)  # only the hash is stored
    integrations.revoke_token(store, stored["id"], admin)
    assert client.get("/api/v1/patients?phone=1", headers=headers).status_code == 401


def test_external_clinic_orders_lab_and_reads_approved_result(app, store, make_user):
    admin = make_user("admin", "admin")
    create_test(store, {"name": "سكر", "price": "50", "code": "GLU"}, admin)
    headers = token_for(store, admin, "lab:write", "lab:read", "fhir:read")
    client = app.test_client()
    body = {"patient": {"name": "مريض خارجي", "phone": "0122", "national_id": "29901010101010"},
            "test_codes": ["GLU"]}
    created = client.post("/api/v1/lab/orders", json=body, headers=headers)
    assert created.status_code == 201
    number = created.get_json()["number"]
    assert client.post("/api/v1/lab/orders", json={**body, "test_codes": ["NOPE"]}, headers=headers).status_code == 422
    # same patient is matched, not duplicated
    client.post("/api/v1/lab/orders", json=body, headers=headers)
    assert len(store.read()["patients"]) == 1
    pending = client.get(f"/api/v1/lab/orders/{number}", headers=headers).get_json()
    assert "results" not in pending
    order = next(o for o in store.read()["orders"] if o["number"] == number)
    for sample in store.read()["samples"]:
        if sample["order_id"] == order["id"]:
            update_sample(store, sample["id"], "مستلمة", admin)
    enter_result(store, order["id"], order["test_items"][0]["test_id"], "95 mg/dL", admin)
    approve_order(store, order["id"], admin)
    done = client.get(f"/api/v1/lab/orders/{number}", headers=headers).get_json()
    assert done["status"] == "معتمد" and done["results"][0]["values"] == "95 mg/dL"
    bundle = client.get(f"/api/v1/fhir/DiagnosticReport?patient={order['patient_id']}", headers=headers).get_json()
    assert bundle["total"] == 1 and bundle["entry"][0]["resource"]["contained"][0]["valueString"] == "95 mg/dL"
    patient_json = client.get(f"/api/v1/fhir/Patient/{order['patient_id']}", headers=headers).get_json()
    assert patient_json["resourceType"] == "Patient"


def test_external_prescription_is_idempotent_and_dispensable(app, store, make_user):
    admin = make_user("admin", "admin")
    pharmacist = make_user("ph", "pharmacist")
    drug = stock_drug(store, pharmacist, generic_name="Metformin")
    headers = token_for(store, admin, "prescriptions:write", "prescriptions:read")
    client = app.test_client()
    body = {"external_ref": "CLINIC-9", "provider_name": "د. خارجي",
            "patient": {"name": "ع", "phone": "0133"},
            "items": [{"drug_name": "metformin", "quantity": 30, "duration_days": 30, "dose": "500"}]}
    first = client.post("/api/v1/prescriptions", json=body, headers=headers)
    assert first.status_code == 201
    assert client.post("/api/v1/prescriptions", json=body, headers=headers).status_code == 409
    rx = store.read()["prescriptions"][0]
    pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "5"}], pharmacist, prescription_id=rx["id"])
    status = client.get(f"/api/v1/prescriptions/{rx['number']}", headers=headers).get_json()
    assert status["status"] == "partially_dispensed" and status["items"][0]["dispensed_quantity"] == 5


def test_webhooks_are_queued_signed_and_delivered(app, store, make_user):
    admin = make_user("admin", "admin")
    integrations.create_subscription(store, md(url="https://partner.example/hook", events=["patient.created"]),
                                     admin, allow_insecure=True)
    create_patient(store, {"name": "م", "phone": "1"}, admin)
    assert [e["event"] for e in store.read()["webhook_events"]] == ["patient.created"]
    sent = []
    result = integrations.deliver_pending(store, lambda url, body, headers: sent.append((url, body, headers)),
                                          allow_insecure=True)
    assert result == {"delivered": 1, "failed": 0}
    url, body, headers = sent[0]
    secret = store.read()["webhook_subscriptions"][0]["secret"]
    assert headers["X-Absher-Signature"] == integrations.sign(secret, body)
    assert store.read()["webhook_events"][0]["status"] == "delivered"

    def boom(*args):
        raise RuntimeError("down")
    create_patient(store, {"name": "ن", "phone": "2"}, admin)
    assert integrations.deliver_pending(store, boom, allow_insecure=True)["failed"] == 1
    assert store.read()["webhook_events"][1]["status"] == "pending"  # retried later


def test_webhook_rejects_non_https_and_private_destinations(app, store, make_user):
    admin = make_user("admin", "admin")
    with pytest.raises(ServiceError, match="https"):
        integrations.create_subscription(store, md(url="http://x.example/h", events=["patient.created"]), admin)
    integrations.create_subscription(store, md(url="https://127.0.0.1/h", events=["patient.created"]), admin)
    create_patient(store, {"name": "م", "phone": "1"}, admin)
    result = integrations.deliver_pending(store, lambda *a: pytest.fail("must not send"))
    assert result["failed"] == 1 and "public" in store.read()["webhook_events"][0]["last_error"]


# --------------------------------------------------------- access & pages
def test_every_page_renders_for_admin(app, store, make_user, login):
    full_flow(store, make_user)
    client = login("admin")
    data = store.read()
    enc, rx = data["encounters"][0], data["prescriptions"][0]
    urls = ["/dashboard", "/patients", f"/patients/{data['patients'][0]['id']}", "/appointments",
            "/billing", f"/billing/{data['invoices'][0]['id']}", "/profile" if False else "/users",
            "/admin/organization", "/admin/integrations", "/admin/data", "/admin/connectors", "/admin/import", "/reports", "/admin/audit",
            "/clinic/", f"/clinic/encounters/{enc['id']}", "/clinic/prescriptions",
            "/pharmacy/", "/pharmacy/drugs", "/pharmacy/stock", "/pharmacy/prescriptions",
            f"/pharmacy/prescriptions/{rx['id']}", "/pharmacy/pos", "/catalog", "/orders", "/inventory",
            "/providers", "/signup"]
    for url in urls:
        response = client.get(url)
        assert response.status_code == 200, url


def test_role_boundaries(app, store, make_user, login):
    full_flow(store, make_user)
    make_user("recep", "receptionist")
    make_user("tech", "technician")
    pharm = login("pharma")
    assert pharm.get("/clinic/").status_code == 302
    assert pharm.get("/orders").status_code == 302
    assert pharm.get("/pharmacy/pos").status_code == 200
    assert pharm.get("/admin/integrations").status_code == 302
    recep = login("recep")
    assert recep.get("/appointments").status_code == 200
    enc_id = store.read()["encounters"][0]["id"]
    assert recep.post("/clinic/encounters/start", data={"patient_id": "x"}).status_code == 302
    assert recep.get("/pharmacy/").status_code == 302
    tech = login("tech")
    assert tech.get("/billing").status_code == 302
    doc = login("drali")
    assert doc.get(f"/clinic/encounters/{enc_id}").status_code == 200
    assert doc.get("/admin/organization").status_code == 302


def test_disabling_a_module_hides_it(app, store, make_user, login):
    make_user("admin", "admin")
    store.update(lambda d: d["organizations"][0].update(modules=["lab"]))
    client = login("admin")
    assert client.get("/pharmacy/").status_code == 302
    assert client.get("/clinic/").status_code == 302
    assert client.get("/orders").status_code == 200
