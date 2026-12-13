import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
from werkzeug.datastructures import MultiDict
from werkzeug.security import check_password_hash

from app.core.common import ServiceError
from app.core.security import (lockout_remaining, new_totp_secret, record_failure, totp_now, verify_totp)
from app.core.sqlexport import check_integrity, export_sql
from app.services import accounts, appointments, billing, medical, notifications, pharmacy, reports, sharing
from app.services.lab import (approve_order, create_order, create_patient, create_test, enter_result,
                              update_sample)
from app.services.ranges import flag, parse_range
from tests.test_platform import doctor_with_hours, md, stock_drug


@pytest.fixture
def store(app):
    return app.extensions["json_store"]


# ----------------------------------------------------------------- security
def test_login_is_throttled_after_repeated_failures(app, make_user):
    make_user("bob", "receptionist")
    client = app.test_client()
    for _ in range(5):
        assert client.post("/login", data={"username": "bob", "password": "wrong"}).status_code == 200
    blocked = client.post("/login", data={"username": "bob", "password": "long-test-password"})
    assert blocked.status_code == 429  # even the right password is refused while locked
    # lock expires with the window
    data = app.extensions["json_store"].read()
    later = datetime.now(timezone.utc) + timedelta(minutes=16)
    assert lockout_remaining(data, "bob", "127.0.0.1", now=later) == 0


def test_successful_login_clears_failures(app, make_user):
    make_user("bob", "receptionist")
    client = app.test_client()
    for _ in range(3):
        client.post("/login", data={"username": "bob", "password": "wrong"})
    assert client.post("/login", data={"username": "bob", "password": "long-test-password"}).status_code == 302
    assert app.extensions["json_store"].read()["login_attempts"] == [] or all(
        not a["key"].startswith("user:bob") for a in app.extensions["json_store"].read()["login_attempts"])


def test_totp_matches_rfc6238_vector_and_rejects_replay():
    import base64
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp_now(secret, at=59)[-6:] == "287082"  # RFC 6238 SHA1 vector (T=59 -> 94287082)
    step = verify_totp(secret, "287082", at=59)
    assert step == 1
    assert verify_totp(secret, "287082", last_step=step, at=59) is None
    assert verify_totp(secret, "000000", at=59) is None and verify_totp(secret, "abc", at=59) is None


def test_mfa_login_flow(app, store, make_user):
    make_user("sec", "admin")
    client = app.test_client()
    client.post("/login", data={"username": "sec", "password": "long-test-password"})
    client.post("/account/security", data={"action": "start", "password": "long-test-password"})
    secret = next(u for u in store.read()["users"] if u["username"] == "sec")["mfa_secret"]
    assert client.post("/account/security", data={"action": "confirm", "code": "000000",
                                                  "password": "long-test-password"}).status_code == 302
    assert not next(u for u in store.read()["users"] if u["username"] == "sec")["mfa_enabled"]
    client.post("/account/security", data={"action": "confirm", "code": totp_now(secret), "password": "long-test-password"})
    assert next(u for u in store.read()["users"] if u["username"] == "sec")["mfa_enabled"]
    fresh = app.test_client()
    step1 = fresh.post("/login", data={"username": "sec", "password": "long-test-password"})
    assert step1.headers["Location"].endswith("/login/mfa")
    assert fresh.post("/login/mfa", data={"code": "123456"}).status_code == 200  # wrong code: stays on the form
    # the code used to enable MFA is already consumed (replay protection); wait for the next step by faking the counter
    store.update(lambda d: next(u for u in d["users"] if u["username"] == "sec").update(mfa_last_step=0))
    ok = fresh.post("/login/mfa", data={"code": totp_now(secret)})
    assert ok.status_code == 302 and fresh.get("/dashboard").status_code == 200
    # password alone never grants access
    only_password = app.test_client()
    only_password.post("/login", data={"username": "sec", "password": "long-test-password"})
    assert only_password.get("/dashboard").status_code == 302


def test_password_change_and_admin_reset_revoke_other_sessions(app, store, make_user):
    admin = make_user("admin", "admin")
    make_user("alice", "receptionist")
    a1, a2 = app.test_client(), app.test_client()
    for c in (a1, a2):
        c.post("/login", data={"username": "alice", "password": "long-test-password"})
        assert c.get("/patients").status_code == 200
    a1.post("/account/password", data={"password": "brand-new-password-1", "confirm_password": "brand-new-password-1"})
    assert a1.get("/patients").status_code == 200  # the session that changed it survives
    assert a2.get("/patients").status_code == 302  # others are revoked
    temp = accounts.reset_password(store, "id-alice", admin)
    assert a1.get("/patients").status_code == 302
    user = next(u for u in store.read()["users"] if u["username"] == "alice")
    assert check_password_hash(user["password_hash"], temp) and user["must_change_password"]
    with pytest.raises(ServiceError, match="آخر مدير"):
        accounts.set_active(store, "id-admin", False, {"id": "someone-else"})
    accounts.set_active(store, "id-alice", False, admin)
    assert app.test_client().post("/login", data={"username": "alice", "password": temp}).status_code == 200


def test_security_headers_present(app):
    response = app.test_client().get("/login")
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert response.headers["Cache-Control"] == "no-store"
    assert app.test_client().get("/ready").get_json() == {"status": "ready"}


def test_public_booking_honeypot_and_rate_limit(app, store, make_user):
    make_user("admin", "admin")
    _, provider_id, day = doctor_with_hours(store, make_user)
    client = app.test_client()
    bot = client.post(f"/providers/{provider_id}", data={"name": "bot", "phone": "999", "start_at": f"{day}T09:00", "website": "spam.example"})
    assert bot.status_code == 200 and store.read()["appointments"] == []
    for n in range(10):
        client.post(f"/providers/{provider_id}", data={"name": "x", "phone": f"0{n}", "start_at": f"{day}T09:00"})
    limited = client.post(f"/providers/{provider_id}", data={"name": "y", "phone": "0777", "start_at": f"{day}T10:00"})
    assert limited.status_code == 200 and len([a for a in store.read()["appointments"] if a["patient_id"]]) <= 10


# --------------------------------------------------------- lab flags/sharing
@pytest.mark.parametrize("value,rng,gender,expected", [
    ("5.0", "4.5-11.0", None, "N"), ("12", "4.5-11.0", None, "H"), ("3", "4.5-11.0", None, "L"),
    ("250", "<200", None, "H"), ("150", "<200", None, "N"), ("30", ">40", None, "L"),
    ("٥٫٢", "4.5 – 11", None, "N"),
    ("11", "M: 13.5-17.5; F: 12-15.5", "أنثى", "L"), ("11", "M: 13.5-17.5; F: 12-15.5", "ذكر", "L"),
    ("14", "M: 13.5-17.5; F: 12-15.5", "ذكر", "N"), ("14", "M: 13.5-17.5; F: 12-15.5", None, ""),
    ("6", "13-17 | crit <7 >20", None, "LL"), ("21", "13-17 | crit <7 >20", None, "HH"),
    ("positive", "4-5", None, ""), ("5", "see lab manual", None, ""), ("5", "", None, ""),
])
def test_abnormal_flags(value, rng, gender, expected):
    assert flag(value, rng, gender) == expected


def test_parse_range_shapes():
    assert parse_range("4.5-11.0") == (4.5, 11.0, None, None)
    assert parse_range("≤5.7") == (None, 5.7, None, None)
    assert parse_range("11-4") is None


def approved_order(store, admin, gender="ذكر", value="20"):
    patient = create_patient(store, {"name": "مريض", "phone": "0101234567", "gender": gender,
                                     "date_of_birth": "1990-05-05"}, admin)
    test = create_test(store, {"name": "Hb", "price": "30", "code": "HB"}, admin)
    from werkzeug.datastructures import MultiDict as M
    update_template = __import__("app.services.lab", fromlist=["update_test_template"]).update_test_template
    update_template(store, test["id"], M([("component_name", "Hemoglobin"), ("component_unit", "g/dL"),
                                          ("component_range", "M: 13.5-17.5; F: 12-15.5 | crit <7 >20"),
                                          ("approve_template", "yes")]), admin)
    order = create_order(store, patient["id"], [test["id"]], admin)
    for s in store.read()["samples"]:
        update_sample(store, s["id"], "مستلمة", admin)
    comp = store.read()["tests"][0]["result_template"][0]["id"]
    enter_result(store, order["id"], test["id"], "", admin, values={comp: value})
    approve_order(store, order["id"], admin)
    return order, patient


def test_report_marks_abnormal_and_critical_values(app, store, make_user, login):
    admin = make_user("admin", "admin")
    order, _ = approved_order(store, admin, "ذكر", "6")
    html = login("admin").get(f"/orders/{order['id']}/report").get_data(as_text=True)
    assert "منخفض جداً" in html and "قيم حرجة" in html


def test_shared_report_requires_identity_and_can_be_revoked(app, store, make_user):
    admin = make_user("admin", "admin")
    order, patient = approved_order(store, admin, "أنثى", "13")
    token = sharing.create_share(store, order["id"], admin)
    client = app.test_client()
    assert client.get(f"/r/{token}").status_code == 200
    assert client.post(f"/r/{token}", data={"proof": "0000"}).status_code == 403
    ok = client.post(f"/r/{token}", data={"proof": "4567"})
    assert ok.status_code == 200 and "Hemoglobin" in ok.get_data(as_text=True)
    assert client.post(f"/r/{token}", data={"proof": "1990-05-05"}).status_code == 200
    assert client.post("/r/not-a-token", data={"proof": "4567"}).status_code == 403
    assert store.read()["report_shares"][0]["views"] == 2
    assert token not in str(store.read()["report_shares"])  # only the hash is stored
    sharing.revoke_shares(store, order["id"], admin)
    assert client.post(f"/r/{token}", data={"proof": "4567"}).status_code == 403


def test_shared_report_rate_limited_and_expires(app, store, make_user):
    admin = make_user("admin", "admin")
    order, _ = approved_order(store, admin)
    token = sharing.create_share(store, order["id"], admin)
    for _ in range(6):
        with pytest.raises(ServiceError):
            sharing.open_share(store, token, "9999")
    with pytest.raises(ServiceError, match="محاولات كثيرة"):
        sharing.open_share(store, token, "4567")
    pending = create_order(store, "x", [], admin) if False else None
    token2 = sharing.create_share(store, order["id"], admin, days=1)
    with pytest.raises(ServiceError, match="غير صالح"):
        sharing.open_share(store, token2, "4567", now=datetime.now(timezone.utc) + timedelta(days=2))


def test_cannot_share_unapproved_order(app, store, make_user):
    admin = make_user("admin", "admin")
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    test = create_test(store, {"name": "x", "price": "1"}, admin)
    order = create_order(store, patient["id"], [test["id"]], admin)
    with pytest.raises(ServiceError, match="اعتماد"):
        sharing.create_share(store, order["id"], admin)


# ------------------------------------------------------------- allergy classes
@pytest.mark.parametrize("allergies,drug,hit", [
    (["penicillin"], "Amoxicillin", True), (["بنسلين"], "Ampicillin", True), (["NSAIDs"], "Ibuprofen", True),
    (["sulfa"], "Co-trimoxazole", True), (["penicillin"], "Cefixime", True),  # cross-reactivity caution
    (["penicillin"], "Paracetamol", False), (["NSAIDs"], "Paracetamol", False), ([], "Amoxicillin", False),
    (["macrolides"], "Azithromycin 500mg", True), (["aspirin"], "Ibuprofen", True),
])
def test_allergy_class_screening(allergies, drug, hit):
    assert bool(medical.allergy_conflicts({"allergies": allergies}, [drug])) is hit


def test_cross_reactivity_is_labelled():
    assert "تحسس متصالب" in medical.allergy_conflicts({"allergies": ["penicillin"]}, ["Cefixime"])[0]


# ------------------------------------------------------- purchase orders/returns
def test_purchase_order_partial_then_full_receipt(app, store, make_user):
    ph = make_user("ph", "pharmacist")
    sup = pharmacy.create_supplier(store, {"name": "مورد"}, ph)
    drug = pharmacy.create_drug(store, {"generic_name": "Zinc", "price": "5"}, ph)
    po = pharmacy.create_purchase_order(store, sup["id"], [{"drug_id": drug["id"], "quantity": "100", "unit_cost": "2"}], "", ph)
    exp = (date.today() + timedelta(days=300)).isoformat()
    pharmacy.receive_purchase_order(store, po["id"], [{"quantity": "60", "batch_number": "A", "expiry_date": exp}], ph)
    assert store.read()["purchase_orders"][0]["status"] == "partially_received"
    with pytest.raises(ServiceError, match="تتجاوز"):
        pharmacy.receive_purchase_order(store, po["id"], [{"quantity": "50", "batch_number": "B", "expiry_date": exp}], ph)
    pharmacy.receive_purchase_order(store, po["id"], [{"quantity": "40", "batch_number": "B", "expiry_date": exp}], ph)
    data = store.read()
    assert data["purchase_orders"][0]["status"] == "received" and pharmacy.stock_on_hand(data, drug["id"]) == 100
    assert data["drug_batches"][0]["unit_cost"] == 2 and data["drug_batches"][0]["supplier_id"] == sup["id"]
    with pytest.raises(ServiceError, match="بالكامل"):
        pharmacy.receive_purchase_order(store, po["id"], [{"quantity": "1", "batch_number": "C", "expiry_date": exp}], ph)


def paid_sale(store, make_user, **drug_extra):
    admin = make_user("admin", "admin")
    ph = make_user("ph", "pharmacist")
    drug = stock_drug(store, ph, price="10", batches=(("B1", 300, 20),), **drug_extra)
    sale = pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "5"}], ph)
    billing.record_payment(store, sale["invoice_id"], md(amount="50", method="cash"), ph)
    return ph, drug, sale


def test_return_credits_invoice_refunds_cash_and_discards_by_default(app, store, make_user):
    ph, drug, sale = paid_sale(store, make_user)
    ret = pharmacy.return_sale(store, sale["id"], [{"drug_id": drug["id"], "quantity": "2"}], "جرعة خاطئة", False, ph)
    data = store.read()
    assert ret["total"] == 20 and pharmacy.stock_on_hand(data, drug["id"]) == 15  # not restocked
    invoice = data["invoices"][0]
    assert invoice["total"] == 30 and invoice["paid"] == 30 and invoice["status"] == "paid"
    assert [p["amount"] for p in data["payments"]] == [50, -20]
    with pytest.raises(ServiceError, match="تتجاوز"):
        pharmacy.return_sale(store, sale["id"], [{"drug_id": drug["id"], "quantity": "4"}], "x", False, ph)
    with pytest.raises(ServiceError, match="سبب"):
        pharmacy.return_sale(store, sale["id"], [{"drug_id": drug["id"], "quantity": "1"}], " ", False, ph)
    assert check_integrity(data) == []


def test_return_restock_only_when_asked_and_never_for_controlled(app, store, make_user):
    ph, drug, sale = paid_sale(store, make_user)
    pharmacy.return_sale(store, sale["id"], [{"drug_id": drug["id"], "quantity": "2"}], "تغيير الدواء", True, ph)
    assert pharmacy.stock_on_hand(store.read(), drug["id"]) == 17


def test_controlled_drug_return_never_restocks(app, store, make_user):
    admin = make_user("admin", "admin")
    ph = make_user("ph", "pharmacist")
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    drug = stock_drug(store, ph, controlled="yes", generic_name="Tramadol", batches=(("B1", 300, 10),))
    store.update(lambda d: d["prescriptions"].append({
        "id": "rx", "number": "RX-1", "patient_id": patient["id"], "encounter_id": None, "provider_id": None,
        "status": "issued", "notes": "", "created_at": "t", "created_by": None, "source": "external",
        "external_ref": "", "dispensed_at": None,
        "items": [{"drug_id": drug["id"], "drug_name": "Tramadol", "dose": "", "frequency": "", "duration_days": 1,
                   "quantity": 4, "instructions": "", "dispensed_quantity": 0.0}]}))
    sale = pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": "4"}], ph, prescription_id="rx")
    assert store.read()["prescriptions"][0]["status"] == "dispensed"
    pharmacy.return_sale(store, sale["id"], [{"drug_id": drug["id"], "quantity": "4"}], "x", True, ph)
    data = store.read()
    assert pharmacy.stock_on_hand(data, drug["id"]) == 6  # controlled stock is not put back
    assert data["prescriptions"][0]["status"] == "issued" and data["prescriptions"][0]["items"][0]["dispensed_quantity"] == 0


def test_sql_export_includes_new_collections(app, store, make_user):
    ph, drug, sale = paid_sale(store, make_user)
    pharmacy.return_sale(store, sale["id"], [{"drug_id": drug["id"], "quantity": "1"}], "x", False, ph)
    sup = pharmacy.create_supplier(store, {"name": "s"}, ph)
    pharmacy.create_purchase_order(store, sup["id"], [{"drug_id": drug["id"], "quantity": "5"}], "", ph)
    data = store.read()
    assert check_integrity(data) == []
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(export_sql(data))
    for table, count in (("sale_returns", 1), ("sale_return_lines", 1), ("purchase_orders", 1), ("purchase_order_lines", 1)):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == count
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []


# ------------------------------------------------------- reminders / reports
def test_reminders_are_queued_once_delivered_and_retried(app, store, make_user):
    admin = make_user("admin", "admin")
    _, provider_id, day = doctor_with_hours(store, make_user)
    patient = create_patient(store, {"name": "م", "phone": "0100"}, admin)
    appt = appointments.book(store, {"patient_id": patient["id"], "provider_id": provider_id,
                                     "start_at": f"{day}T09:00"}, admin)
    start = datetime.strptime(appt["start_at"], appointments.FMT)
    now = start - timedelta(hours=10)
    assert notifications.queue_appointment_reminders(store, 24, now=now) == 1
    assert notifications.queue_appointment_reminders(store, 24, now=now) == 0  # idempotent
    assert notifications.queue_appointment_reminders(store, 24, now=start - timedelta(days=3)) == 0
    sent = []
    assert notifications.deliver(store, lambda to, msg, ch: sent.append((to, msg))) == {"sent": 1, "failed": 0}
    assert sent[0][0] == "0100" and "09:00" in sent[0][1]
    appointments.set_status(store, appt["id"], "cancelled", admin, "x")
    assert notifications.queue_appointment_reminders(store, 24, now=now) == 0


def test_failed_notifications_stop_after_max_attempts(app, store, make_user):
    admin = make_user("admin", "admin")
    store.update(lambda d: d["notifications"].append({
        "id": "n", "patient_id": None, "channel": "sms", "kind": "x", "ref_id": "r", "to": "1", "message": "m",
        "send_at": "", "status": "pending", "attempts": 0, "sent_at": None, "last_error": "", "created_at": "t"}))

    def boom(*a):
        raise RuntimeError("gateway down")
    for _ in range(3):
        notifications.deliver(store, boom)
    note = store.read()["notifications"][0]
    assert note["status"] == "failed" and note["attempts"] == 3


def test_reports_overview_exports_and_csv_injection_guard(app, store, make_user, login):
    from tests.test_platform import full_flow
    admin = full_flow(store, make_user)
    r = reports.overview(store.read())
    assert set(r["billed"]) == {"lab", "clinic", "pharmacy"} and r["new_patients"] == 1
    assert r["top_drugs"][0][0] == "Paracetamol" and r["receivable"] > 0
    patient_id = store.read()["patients"][0]["id"]
    store.update(lambda d: d["patients"][0].update(name="=HYPERLINK(\"http://evil\")"))
    client = login("admin")
    page = client.get("/reports?days=7")
    assert page.status_code == 200
    csv_text = client.get("/reports/export/patients.csv").get_data(as_text=True)
    assert "'=HYPERLINK" in csv_text and ",=HYPERLINK" not in csv_text
    assert client.get("/reports/export/nope.csv").status_code == 302
    client.get(f"/patients/{patient_id}")
    audit = client.get("/admin/audit?action=patient.viewed")
    assert audit.status_code == 200 and "patient.viewed" in audit.get_data(as_text=True)
    assert any(a["action"] == "export.patients" for a in store.read()["audit_logs"])
    assert login("pharma").get("/reports").status_code == 302


def test_demo_seed_command(app, store, make_user):
    make_user("admin", "admin")
    runner = app.test_cli_runner()
    result = runner.invoke(args=["data", "seed-platform-demo"])
    assert result.exit_code == 0, result.output
    assert "demo.doctor" in result.output
    data = store.read()
    assert len(data["drugs"]) == 3 and check_integrity(data) == []
    assert len(accounts.public_directory(data)) == 1
    assert runner.invoke(args=["data", "seed-platform-demo"]).exit_code != 0
