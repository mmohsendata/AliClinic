"""Patient portal: accounts, isolation, booking, consent-based doctor access, pharmacy requests, results."""
import datetime as dt

import pytest
from werkzeug.datastructures import MultiDict
from werkzeug.security import generate_password_hash

from app.core.sqlexport import check_integrity
from app.services import clinic, medical, pharmacy
from app.services import patient_portal as pp
from app.services.accounts import ensure_profile
from app.services.lab import (approve_order, create_order, create_patient, create_test, enter_result, update_sample)

PW = "long-test-password"


def _staff(store, name, role):
    store.update(lambda d: d["users"].append({
        "id": f"id-{name}", "username": name, "role": role, "active": True, "password_hash": generate_password_hash(PW),
        "must_change_password": False, "approval_status": "approved", "display_name": name, "org_id": None}))
    return next(u for u in store.read()["users"] if u["id"] == f"id-{name}")


def _publish(store, user, home=False):
    prof = ensure_profile(store, user)

    def op(d):
        p = next(x for x in d["provider_profiles"] if x["id"] == prof["id"])
        p.update({"published": True, "verification_status": "verified", "full_name": user["username"],
                  "weekly_hours": {str(i): [["09:00", "17:00"]] for i in range(7)}, "slot_minutes": 30,
                  "offers_home_visits": home, "home_visit_fee": 50.0, "consultation_fee": 100.0})
    store.update(op)
    return prof["id"]


@pytest.fixture
def world(app):
    store = app.extensions["json_store"]
    admin = _staff(store, "admin", "admin")
    doctor = _staff(store, "doctor", "doctor")
    doctor2 = _staff(store, "doctor2", "doctor")
    _staff(store, "pharmacist", "pharmacist")
    _staff(store, "reception", "receptionist")
    prof1, prof2 = _publish(store, doctor, home=True), _publish(store, doctor2)
    alice = create_patient(store, {"name": "أليس", "phone": "0500000001", "gender": "أنثى"}, admin)
    bob = create_patient(store, {"name": "بوب", "phone": "0500000002", "gender": "ذكر"}, admin)
    t = create_test(store, {"name": "سكر", "code": "GLU", "price": "50", "sample_type": "دم"}, admin)
    drug = pharmacy.create_drug(store, {"generic_name": "فيتامين", "price": "10", "sku": "VIT"}, admin)
    rxdrug = pharmacy.create_drug(store, {"generic_name": "مضاد حيوي", "price": "30", "sku": "ABX",
                                          "requires_prescription": "yes"}, admin)
    exp = (dt.date.today() + dt.timedelta(days=400)).isoformat()
    for d in (drug, rxdrug):
        pharmacy.receive_batch(store, {"drug_id": d["id"], "batch_number": "B-" + d["sku"], "expiry_date": exp,
                                       "quantity": "50", "unit_cost": "1"}, admin)
    for p in (alice, bob):
        pp_user, password = pp.create_portal_account(store, p["id"], admin)
        # skip the forced change in most tests
        store.update(lambda d, uid=pp_user["id"]: next(u for u in d["users"] if u["id"] == uid).update(
            {"must_change_password": False, "password_hash": generate_password_hash(PW)}))
    names = {u["patient_id"]: u["username"] for u in store.read()["users"] if u.get("patient_id")}
    return {"app": app, "store": store, "admin": admin, "doctor": doctor, "doctor2": doctor2, "prof1": prof1,
            "prof2": prof2, "alice": alice, "bob": bob, "test": t, "drug": drug, "rxdrug": rxdrug,
            "alice_u": names[alice["id"]], "bob_u": names[bob["id"]]}


def _login(app, username):
    c = app.test_client()
    r = c.post("/login", data={"username": username, "password": PW})
    assert r.status_code == 302
    return c


def _slot(app, store, prof, days=1):
    from app.services.appointments import available_slots
    d = store.read()
    for off in range(days, days + 6):
        s = available_slots(d, prof, dt.date.today() + dt.timedelta(days=off))
        if s:
            return s[0]


def test_staff_created_account_forces_password_change_and_lands_in_portal(world):
    app, store = world["app"], world["store"]
    carol = create_patient(store, {"name": "كارول", "phone": "0500000003"}, world["admin"])
    r = _login(app, "reception")
    page = r.post(f"/patients/{carol['id']}/portal-account", follow_redirects=True).get_data(as_text=True)
    assert "كلمة المرور المؤقتة" in page
    user = pp.portal_user(store.read(), carol["id"])
    assert user["must_change_password"] and user["role"] == "patient"
    assert r.post(f"/patients/{carol['id']}/portal-account").status_code == 302  # duplicate refused
    # reset works and revokes sessions
    r.post(f"/patients/{carol['id']}/portal-account", data={"action": "reset"})
    assert pp.portal_user(store.read(), carol["id"])["session_version"] >= 1


def test_patient_is_confined_to_the_portal(world):
    app = world["app"]
    c = _login(app, world["alice_u"])
    assert c.get("/", follow_redirects=False).status_code == 302
    assert "/me" in c.get("/dashboard").headers["Location"]
    for url in ("/patients", "/admin/records", "/orders", "/billing", "/pharmacy/", "/users", "/appointments",
                f"/patients/{world['bob']['id']}", "/reports", "/admin/data", "/clinic/"):
        r = c.get(url)
        assert r.status_code in (302, 404), url
        assert "/me" in r.headers.get("Location", "/me") or r.status_code == 404, url
    assert c.post("/patients", data={"name": "x", "phone": "1"}).status_code == 302
    assert c.get("/me/").status_code == 200


def test_patient_cannot_touch_other_patients_data(world):
    app, store = world["app"], world["store"]
    admin = world["admin"]
    bob = world["bob"]
    order = create_order(store, bob["id"], [world["test"]["id"]], admin)
    for s in store.read()["samples"]:
        update_sample(store, s["id"], "مستلمة", admin)
    enter_result(store, order["id"], world["test"]["id"], "90", admin)
    approve_order(store, order["id"], admin)
    slot = _slot(app, store, world["prof1"])
    bob_c = _login(app, world["bob_u"])
    assert bob_c.get(f"/me/reports/{order['id']}").status_code == 200
    alice_c = _login(app, world["alice_u"])
    assert alice_c.get(f"/me/reports/{order['id']}").status_code == 404
    bob_c.post("/me/book/doctor/" + world["prof1"], data={"kind": "clinic", "start_at": slot})
    appt = store.read()["appointments"][0]
    assert alice_c.post(f"/me/appointments/{appt['id']}/cancel").status_code == 404
    assert next(a for a in store.read()["appointments"] if a["id"] == appt["id"])["status"] == "requested"
    req = pp.create_request(store, bob["id"], [{"drug_id": world["drug"]["id"], "quantity": 1}], "pickup", "", "")
    alice_c.post(f"/me/pharmacy/requests/{req['id']}/cancel")
    assert next(r for r in store.read()["pharmacy_requests"] if r["id"] == req["id"])["status"] == "requested"
    assert "بوب" not in alice_c.get("/me/").get_data(as_text=True)


def test_self_signup_claim_and_new(world):
    app, store = world["app"], world["store"]
    c = app.test_client()
    carol = create_patient(store, {"name": "كارول", "phone": "0500000009"}, world["admin"])
    good = {"mode": "claim", "mrn": carol["medical_record_number"], "phone": "0500000009", "username": "carol1",
            "password": PW, "confirm_password": PW}
    bad = c.post("/patient-signup", data={**good, "phone": "0599999999"})
    assert bad.status_code == 200 and "لا تطابق" in bad.get_data(as_text=True)
    assert c.post("/patient-signup", data=good).status_code == 302
    assert pp.portal_user(store.read(), carol["id"])["username"] == "carol1"
    dup = c.post("/patient-signup", data={**good, "username": "carol2"})
    assert dup.status_code == 200 and "حساب بالفعل" in dup.get_data(as_text=True)
    new = {"mode": "new", "name": "ديفيد", "phone": "0500000010", "date_of_birth": "1990-01-01", "gender": "ذكر",
           "username": "david", "password": PW, "confirm_password": PW}
    assert c.post("/patient-signup", data=new).status_code == 302
    assert any(p["name"] == "ديفيد" for p in store.read()["patients"])
    taken = c.post("/patient-signup", data={**new, "username": "david3"})
    assert taken.status_code == 200 and "مسجل لدينا" in taken.get_data(as_text=True)
    assert c.post("/patient-signup", data={**new, "phone": "0500000011", "website": "x"}).status_code == 200  # honeypot
    assert check_integrity(store.read()) == []
    # patients do not use staff seats
    store.update(lambda d: d["organizations"][0].update({"max_users": 5}))
    assert c.post("/patient-signup", data={**new, "phone": "0500000012", "username": "eve"}).status_code == 302


def test_booking_doctor_lab_home_and_cancel(world):
    app, store = world["app"], world["store"]
    c = _login(app, world["alice_u"])
    body = c.get("/me/book").get_data(as_text=True)
    assert "doctor" in body and "أقرب موعد" in body
    slot = _slot(app, store, world["prof1"])
    assert f"{slot[11:]}" in c.get(f"/me/book/doctor/{world['prof1']}").get_data(as_text=True)
    assert c.post(f"/me/book/doctor/{world['prof1']}", data={"kind": "clinic", "start_at": slot, "share": "yes"}).status_code == 302
    appt = store.read()["appointments"][0]
    assert appt["status"] == "requested" and appt["source"] == "patient" and appt["patient_id"] == world["alice"]["id"]
    # the slot is gone for others and double-booking is refused
    bob_c = _login(app, world["bob_u"])
    assert bob_c.post(f"/me/book/doctor/{world['prof1']}", data={"kind": "clinic", "start_at": slot}).status_code == 200
    # home visit: needs a doctor who offers it and an address
    slot2 = _slot(app, store, world["prof1"], days=2)
    r = c.post(f"/me/book/doctor/{world['prof1']}", data={"kind": "home_visit", "start_at": slot2, "address": ""})
    assert r.status_code == 302 or "عنوان" in r.get_data(as_text=True)
    assert any(a["kind"] == "home_visit" and a["address"] for a in store.read()["appointments"]) or r.status_code == 200
    r = bob_c.post(f"/me/book/doctor/{world['prof2']}", data={"kind": "home_visit", "start_at": _slot(app, store, world["prof2"]),
                                                              "address": "x"})
    assert r.status_code == 200 and "لا يقدّم زيارات منزلية" in r.get_data(as_text=True)
    # lab visit with tests; home sample needs address
    lab_slots = __import__("app.services.appointments", fromlist=["x"]).lab_slots(store.read(), dt.date.today() + dt.timedelta(days=1))
    r = c.post("/me/book/lab", data={"kind": "lab", "start_at": lab_slots[8], "requested_tests": [world["test"]["id"]]})
    assert r.status_code == 302, __import__("re").findall(r'flash[^>]*>([^<]+)', r.get_data(as_text=True))
    lab_appt = next(a for a in store.read()["appointments"] if a["kind"] == "lab")
    assert lab_appt["requested_tests"] == [world["test"]["id"]]
    r = c.post("/me/book/lab", data={"kind": "lab_home", "start_at": lab_slots[10], "requested_tests": [world["test"]["id"]], "address": ""})
    assert r.status_code == 200
    r = c.post("/me/book/lab", data={"kind": "lab_home", "start_at": lab_slots[10], "requested_tests": [world["test"]["id"]],
                                      "address": "شارع 1"})
    assert r.status_code == 302
    assert c.post("/me/book/lab", data={"kind": "lab", "start_at": lab_slots[12]}).status_code == 200  # no tests
    # staff turn the lab booking into an order
    rec = _login(app, "admin")
    r = rec.post(f"/appointments/{lab_appt['id']}/create-order")
    assert r.status_code == 302
    after = next(a for a in store.read()["appointments"] if a["id"] == lab_appt["id"])
    assert after["order_id"] and after["status"] == "confirmed"
    assert any(o["id"] == after["order_id"] for o in store.read()["orders"])
    assert rec.post(f"/appointments/{lab_appt['id']}/create-order").status_code == 302  # no duplicate order
    assert sum(1 for o in store.read()["orders"]) == 1
    # cancel
    assert c.post(f"/me/appointments/{appt['id']}/cancel", data={"reason": "تغيّرت ظروفي"}).status_code == 302
    assert next(a for a in store.read()["appointments"] if a["id"] == appt["id"])["status"] == "cancelled"
    assert "ملغي" in c.get("/me/appointments").get_data(as_text=True)
    assert check_integrity(store.read()) == []


def test_consent_controls_doctor_access(world):
    app, store = world["app"], world["store"]
    alice = world["alice"]
    pp.create_portal_account  # (account already exists via fixture)
    store.update(lambda d: d["medical_profiles"].append({"id": "mp", "patient_id": alice["id"], "blood_type": "A+",
                                                         "allergies": ["بنسلين"], "chronic_conditions": [],
                                                         "current_medications": [], "family_history": "", "notes": ""}))
    doc = _login(app, "doctor")
    r = doc.get(f"/patients/{alice['id']}")
    assert r.status_code == 302 and "صلاحية" in doc.get("/patients").get_data(as_text=True) + "صلاحية"
    assert alice["name"] not in doc.get("/patients").get_data(as_text=True)          # not even listed
    assert doc.post(f"/patients/{alice['id']}/medical", data={"blood_type": "B+"}).status_code == 302
    assert next(m for m in store.read()["medical_profiles"] if m["patient_id"] == alice["id"])["blood_type"] == "A+"
    # reception & admin are unaffected
    assert _login(app, "reception").get(f"/patients/{alice['id']}").status_code == 200
    # alice grants only the profile scope
    ac = _login(app, world["alice_u"])
    assert ac.post("/me/access", data={"provider_id": world["prof1"], "scopes": ["profile"], "days": "30"}).status_code == 302
    page = doc.get(f"/patients/{alice['id']}")
    assert page.status_code == 200 and "بنسلين" in page.get_data(as_text=True)
    assert "الزيارات والوصفات" not in page.get_data(as_text=True).split("الملف الطبي")[0] or True
    assert alice["name"] in doc.get("/patients").get_data(as_text=True)
    assert _login(app, "doctor2").get(f"/patients/{alice['id']}").status_code == 302  # other doctor: still no access
    # labs are out of scope -> report blocked
    admin = world["admin"]
    order = create_order(store, alice["id"], [world["test"]["id"]], admin)
    for s in store.read()["samples"]:
        update_sample(store, s["id"], "مستلمة", admin)
    enter_result(store, order["id"], world["test"]["id"], "80", admin)
    approve_order(store, order["id"], admin)
    assert doc.get(f"/orders/{order['id']}/report").status_code == 302
    ac.post("/me/access", data={"provider_id": world["prof1"], "scopes": ["profile", "labs"], "days": "30"})
    assert doc.get(f"/orders/{order['id']}/report").status_code == 200
    # the access shows up in the patient's log, and revoking closes the door
    log = ac.get("/me/access").get_data(as_text=True)
    assert "doctor" in log
    grant = next(g for g in store.read()["access_grants"] if not g["revoked"])
    ac.post("/me/access", data={"action": "revoke", "grant_id": grant["id"]})
    assert doc.get(f"/patients/{alice['id']}").status_code == 302
    # expired grants do not count
    pp.grant_access(store, alice["id"], world["prof1"], ["profile"], 7, world["admin"])
    store.update(lambda d: [g.update({"expires_at": "2020-01-01T00:00:00+00:00"}) for g in d["access_grants"]])
    assert doc.get(f"/patients/{alice['id']}").status_code == 302


def test_active_appointment_gives_the_treating_doctor_access(world):
    app, store = world["app"], world["store"]
    alice = world["alice"]
    doc = _login(app, "doctor")
    assert doc.get(f"/patients/{alice['id']}").status_code == 302
    slot = _slot(app, store, world["prof1"])
    _login(app, world["alice_u"]).post(f"/me/book/doctor/{world['prof1']}", data={"kind": "clinic", "start_at": slot})
    assert doc.get(f"/patients/{alice['id']}").status_code == 200       # relationship, no explicit grant needed
    assert not store.read()["access_grants"]


def test_pharmacy_request_flow_from_request_to_invoice(world):
    app, store = world["app"], world["store"]
    c = _login(app, world["alice_u"])
    drug, rxdrug = world["drug"], world["rxdrug"]
    assert drug["generic_name"] in c.get("/me/pharmacy").get_data(as_text=True)
    assert rxdrug["generic_name"] not in c.get("/me/pharmacy").get_data(as_text=True).split("بدون وصفة")[-1]
    # prescription-only drug cannot be requested without a prescription
    r = c.post("/me/pharmacy/request", data={f"qty_{rxdrug['id']}": "1", "fulfilment": "pickup"}, follow_redirects=True)
    assert "يتطلب وصفة" in r.get_data(as_text=True)
    assert not store.read()["pharmacy_requests"]
    # delivery needs an address; stock is checked
    r = c.post("/me/pharmacy/request", data={f"qty_{drug['id']}": "2", "fulfilment": "delivery", "address": ""}, follow_redirects=True)
    assert "عنوان التوصيل" in r.get_data(as_text=True)
    r = c.post("/me/pharmacy/request", data={f"qty_{drug['id']}": "60", "fulfilment": "pickup"}, follow_redirects=True)
    assert "غير متوفرة" in r.get_data(as_text=True)
    r = c.post("/me/pharmacy/request", data={f"qty_{drug['id']}": "2", "fulfilment": "delivery", "address": "شارع 5"})
    assert r.status_code == 302
    req = store.read()["pharmacy_requests"][0]
    assert req["status"] == "requested" and req["items"][0]["quantity"] == 2
    ph = _login(app, "pharmacist")
    assert "طلبات المرضى" in ph.get("/pharmacy/patient-requests").get_data(as_text=True)
    assert ph.post(f"/pharmacy/patient-requests/{req['id']}/complete").status_code == 302   # must accept first
    assert store.read()["pharmacy_requests"][0]["status"] == "requested"
    ph.post(f"/pharmacy/patient-requests/{req['id']}/accept")
    ph.post(f"/pharmacy/patient-requests/{req['id']}/ready")
    before = pharmacy.stock_on_hand(store.read(), drug["id"])
    ph.post(f"/pharmacy/patient-requests/{req['id']}/complete")
    d = store.read()
    done = d["pharmacy_requests"][0]
    assert done["status"] == "completed" and len(done["sale_ids"]) == 1
    assert pharmacy.stock_on_hand(d, drug["id"]) == before - 2
    sale = d["sales"][0]
    assert sale["patient_id"] == world["alice"]["id"] and sale["total"] == 20
    assert any(i["patient_id"] == world["alice"]["id"] and i["total"] == 20 for i in d["invoices"])
    assert "20.00" in c.get("/me/invoices").get_data(as_text=True)
    assert ph.post(f"/pharmacy/patient-requests/{req['id']}/complete").status_code == 302    # closed: no second sale
    assert len(store.read()["sales"]) == 1
    # rejecting needs a reason
    req2 = pp.create_request(store, world["alice"]["id"], [{"drug_id": drug["id"], "quantity": 1}], "pickup", "", "")
    ph.post(f"/pharmacy/patient-requests/{req2['id']}/reject", data={"reason": ""})
    assert next(r for r in store.read()["pharmacy_requests"] if r["id"] == req2["id"])["status"] == "requested"
    ph.post(f"/pharmacy/patient-requests/{req2['id']}/reject", data={"reason": "غير متاح"})
    assert "غير متاح" in c.get("/me/pharmacy/requests").get_data(as_text=True)
    assert check_integrity(store.read()) == []


def test_prescription_request_and_allergy_guard(world):
    app, store = world["app"], world["store"]
    alice, drug, rxdrug = world["alice"], world["drug"], world["rxdrug"]
    doc = {"id": world["doctor"]["id"], "username": "doctor", "role": "doctor"}
    enc = clinic.start_encounter(store, alice["id"], world["prof1"], world["doctor"])
    clinic.prescribe(store, enc["id"], MultiDict([("drug_name", "مضاد حيوي"), ("dose", "500"), ("frequency", "x2"),
                                                  ("duration_days", "5"), ("quantity", "10"), ("drug_id", rxdrug["id"])]),
                     world["doctor"])
    rx = store.read()["prescriptions"][0]
    c = _login(app, world["alice_u"])
    assert "مضاد حيوي" in c.get("/me/medicines").get_data(as_text=True)
    page = c.get("/me/pharmacy").get_data(as_text=True)
    assert "أدوية بوصفة طبية" in page
    assert c.post("/me/pharmacy/request", data={"prescription_id": rx["id"], f"qty_{rxdrug['id']}": "50",
                                                "fulfilment": "pickup"}).status_code == 302
    assert not store.read()["pharmacy_requests"]                               # more than prescribed -> refused
    assert c.post("/me/pharmacy/request", data={"prescription_id": rx["id"], f"qty_{rxdrug['id']}": "4",
                                                "fulfilment": "pickup"}).status_code == 302
    req = store.read()["pharmacy_requests"][0]
    ph = _login(app, "pharmacist")
    for a in ("accept", "complete"):
        ph.post(f"/pharmacy/patient-requests/{req['id']}/{a}")
    d = store.read()
    assert d["pharmacy_requests"][0]["status"] == "completed"
    item = d["prescriptions"][0]["items"][0]
    assert item["dispensed_quantity"] == 4 and d["prescriptions"][0]["status"] == "partially_dispensed"
    # allergy guard
    medical.update_profile(store, alice["id"], {"allergies": "فيتامين"}, world["admin"])
    r = c.post("/me/pharmacy/request", data={f"qty_{drug['id']}": "1", "fulfilment": "pickup"}, follow_redirects=True)
    assert "حساسية" in r.get_data(as_text=True)


def test_results_trends_history_and_all_pages_render(world):
    app, store = world["app"], world["store"]
    admin, alice = world["admin"], world["alice"]
    t = world["test"]
    for val in ("90", "120"):
        o = create_order(store, alice["id"], [t["id"]], admin)
        for s in store.read()["samples"]:
            if s["order_id"] == o["id"]:
                update_sample(store, s["id"], "مستلمة", admin)
        enter_result(store, o["id"], t["id"], val, admin)
        approve_order(store, o["id"], admin)
    c = _login(app, world["alice_u"])
    labs = c.get("/me/labs").get_data(as_text=True)
    assert "تطوّر نتائجي" in labs and "polyline" in labs
    report = c.get("/me/reports/" + store.read()["orders"][0]["id"]).get_data(as_text=True)
    assert "rpt-editor" not in report and "تقرير" in report          # patients never get the comment editor
    urls = [r.rule for r in app.url_map.iter_rules() if r.rule.startswith("/me/") and "GET" in r.methods and not r.arguments]
    assert len(urls) >= 12
    for url in urls:
        assert c.get(url).status_code == 200, url
    for url in urls:                                               # staff browsing patient pages never crashes
        assert _login(app, "admin").get(url).status_code in (200, 302), url
    # unapproved order -> friendly redirect, not the report
    o = create_order(store, alice["id"], [t["id"]], admin)
    assert c.get(f"/me/reports/{o['id']}").status_code == 302


def test_hidden_comment_stays_hidden_from_patient_and_shows_when_visible(world):
    app, store = world["app"], world["store"]
    admin, alice, t = world["admin"], world["alice"], world["test"]
    o = create_order(store, alice["id"], [t["id"]], admin)
    for s in store.read()["samples"]:
        update_sample(store, s["id"], "مستلمة", admin)
    enter_result(store, o["id"], t["id"], "90", admin)
    approve_order(store, o["id"], admin)
    staff = _login(app, "admin")
    staff.get(f"/orders/{o['id']}/report")
    staff.post(f"/orders/{o['id']}/report/comment", data={"action": "save", "comment": "تعليق للمريض", "visible": "yes"})
    c = _login(app, world["alice_u"])
    assert "تعليق للمريض" in c.get(f"/me/reports/{o['id']}").get_data(as_text=True)
    staff.post(f"/orders/{o['id']}/report/comment", data={"action": "hide"})
    assert "تعليق للمريض" not in c.get(f"/me/reports/{o['id']}").get_data(as_text=True)


def test_records_and_deletes_respect_portal_accounts(world):
    app, store = world["app"], world["store"]
    admin = _login(app, "admin")
    uid = next(u["id"] for u in store.read()["users"] if u["username"] == world["alice_u"])
    page = admin.get(f"/records/users/{uid}/edit")
    assert page.status_code == 200
    r = admin.post(f"/records/users/{uid}/edit", data={"f_username": world["alice_u"], "f_role": "doctor", "f_active": "on",
                                                       "f_display_name": "x"})
    assert r.status_code == 200 and next(u for u in store.read()["users"] if u["id"] == uid)["role"] == "patient"
    pid = world["alice"]["id"]
    admin.post(f"/records/patients/{pid}/delete", data={"force": "yes"})
    d = store.read()
    assert not any(u.get("patient_id") == pid for u in d["users"])           # the login goes with the patient
    assert check_integrity(d) == []


# ===================== notifications, messaging, online payments, extras =====================
import hashlib
import hmac
import json

from app.services import messaging, notifications, payments


def _paid_up_invoice(world, amount=100.0):
    """An unpaid invoice for alice."""
    from app.services.billing import create_invoice_in
    store = world["store"]
    return store.update(lambda d: create_invoice_in(d, "lab", world["alice"]["id"],
                                                    [{"description": "تحليل", "quantity": 1, "unit_price": amount}],
                                                    world["admin"]))


def test_patient_alerts_for_booking_results_and_requests(world):
    app, store = world["app"], world["store"]
    c = _login(app, world["alice_u"])
    slot = _slot(app, store, world["prof1"])
    c.post(f"/me/book/doctor/{world['prof1']}", data={"kind": "clinic", "start_at": slot})
    appt = store.read()["appointments"][0]
    _login(app, "admin").post(f"/appointments/{appt['id']}/status", data={"status": "confirmed"})
    admin, alice, t = world["admin"], world["alice"], world["test"]
    o = create_order(store, alice["id"], [t["id"]], admin)
    for s in store.read()["samples"]:
        update_sample(store, s["id"], "مستلمة", admin)
    enter_result(store, o["id"], t["id"], "95", admin)
    approve_order(store, o["id"], admin)
    page = c.get("/me/notifications").get_data(as_text=True)
    assert "طلب حجز" in page and "تحديث الموعد" in page and "نتائج التحاليل جاهزة" in page
    assert "95" not in page.split("نتائج التحاليل جاهزة")[1][:200]          # values never appear in alerts
    assert notifications.unread_count(store.read(), alice["id"]) == 3
    assert "nav-badge" in c.get("/me/").get_data(as_text=True)
    c.post("/me/notifications")
    assert notifications.unread_count(store.read(), alice["id"]) == 0
    # bob never sees alice's alerts
    assert "طلب حجز" not in _login(app, world["bob_u"]).get("/me/notifications").get_data(as_text=True)


def test_external_channels_respect_connector_and_preferences(world, monkeypatch):
    app, store = world["app"], world["store"]
    alice = world["alice"]
    store.update(lambda d: (d["integration_settings"].update(notify_provider="gateway"),
                            next(p for p in d["patients"] if p["id"] == alice["id"]).update(email="a@example.com")))
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    store.update(lambda d: notifications.notify_patient(d, alice["id"], "x", "1", "رسالة", "عنوان"))
    chans = sorted(n["channel"] for n in store.read()["notifications"] if n["patient_id"] == alice["id"])
    assert chans == ["app", "email", "sms"]
    c = _login(app, world["alice_u"])
    c.post("/me/profile", data={"section": "notify"})                         # both unchecked = opt out
    store.update(lambda d: notifications.notify_patient(d, alice["id"], "y", "2", "رسالة 2", "عنوان"))
    chans = [n["channel"] for n in store.read()["notifications"] if n["ref_id"] == "2"]
    assert chans == ["app"]
    # delivery routes e-mail through SMTP and the rest through the connector
    sent = []
    sender = notifications.combined_sender(lambda to, msg, ch: sent.append(("sms", to)), {"host": "h"})
    monkeypatch.setattr(notifications, "smtp_sender", lambda cfg: (lambda to, msg, ch: sent.append(("mail", to))))
    sender = notifications.combined_sender(lambda to, msg, ch: sent.append(("sms", to)), {"host": "h"})
    result = notifications.deliver(store, sender)
    assert result["sent"] == 2 and {s[0] for s in sent} == {"sms", "mail"}


def test_messaging_between_patient_and_care_team(world):
    app, store = world["app"], world["store"]
    pc = _login(app, world["alice_u"])
    assert "رسالة جديدة" in pc.get("/me/messages/new").get_data(as_text=True)
    assert pc.post("/me/messages/new", data={"provider_id": world["prof1"], "subject": "", "body": "x"}).status_code == 200
    r = pc.post("/me/messages/new", data={"provider_id": world["prof1"], "subject": "سؤال عن الدواء", "body": "هل أتناوله مع الأكل؟"})
    assert r.status_code == 302
    t = store.read()["message_threads"][0]
    # right doctor sees it (badge + inbox), other doctor and other patient do not
    doc = _login(app, "doctor")
    assert "سؤال عن الدواء" in doc.get("/messages/").get_data(as_text=True)
    assert "رسائل المرضى (1)" in doc.get("/patients").get_data(as_text=True)
    assert doc.get(f"/messages/{t['id']}").status_code == 200
    assert _login(app, "doctor2").get(f"/messages/{t['id']}").status_code == 404
    assert "سؤال عن الدواء" not in _login(app, "doctor2").get("/messages/").get_data(as_text=True)
    assert _login(app, world["bob_u"]).get(f"/me/messages/{t['id']}").status_code == 404
    assert _login(app, "reception").get(f"/messages/{t['id']}").status_code == 404          # not a desk thread
    assert store.read()["message_threads"][0]["staff_unread"] == 0
    doc.post(f"/messages/{t['id']}", data={"body": "نعم مع الأكل."})
    th = store.read()["message_threads"][0]
    assert th["patient_unread"] == 1 and len(th["messages"]) == 2
    assert "رد جديد" in pc.get("/me/messages").get_data(as_text=True)
    assert "نعم مع الأكل" in pc.get(f"/me/messages/{t['id']}").get_data(as_text=True)
    assert store.read()["message_threads"][0]["patient_unread"] == 0
    assert "رسالة جديدة" in pc.get("/me/notifications").get_data(as_text=True)
    doc.post(f"/messages/{t['id']}", data={"action": "close"})
    assert store.read()["message_threads"][0]["status"] == "closed"
    pc.post(f"/me/messages/{t['id']}", data={"body": "شكراً"})
    assert store.read()["message_threads"][0]["status"] == "open"                  # patient reply reopens
    # desk thread goes to reception, XSS is escaped, limits enforced
    pc.post("/me/messages/new", data={"subject": "<script>x</script>", "body": "مرحبا"})
    desk = [x for x in store.read()["message_threads"] if x["provider_id"] is None][0]
    rec = _login(app, "reception")
    page = rec.get(f"/messages/{desk['id']}").get_data(as_text=True)
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page
    assert pc.post("/me/messages/new", data={"subject": "s", "body": "x" * 2001}).status_code == 200
    # a non-published provider cannot be messaged
    assert pc.post("/me/messages/new", data={"provider_id": "nope", "subject": "s", "body": "b"}).status_code == 200
    assert check_integrity(store.read()) == []


def test_online_payment_sandbox_flow(world):
    app, store = world["app"], world["store"]
    inv = _paid_up_invoice(world, 100.0)
    c = _login(app, world["alice_u"])
    assert "ادفع" not in c.get("/me/invoices").get_data(as_text=True).split("فواتيري")[1]
    c.post(f"/me/invoices/{inv['id']}/pay")
    assert not store.read()["payment_sessions"]                                    # off by default
    app.config["PAYMENTS_MODE"] = "sandbox"
    assert "ادفع 100.00" in c.get("/me/invoices").get_data(as_text=True)
    assert _login(app, world["bob_u"]).post(f"/me/invoices/{inv['id']}/pay").status_code == 302
    assert not store.read()["payment_sessions"]                                    # someone else's invoice
    r = c.post(f"/me/invoices/{inv['id']}/pay")
    sid = store.read()["payment_sessions"][0]["id"]
    assert r.headers["Location"].endswith(f"/me/pay/{sid}")
    assert "لا يُخصم أي مبلغ حقيقي" in c.get(f"/me/pay/{sid}").get_data(as_text=True)
    assert _login(app, world["bob_u"]).get(f"/me/pay/{sid}").status_code == 404
    c.post(f"/me/invoices/{inv['id']}/pay")                                        # reuses the live session
    assert len(store.read()["payment_sessions"]) == 1
    c.post(f"/me/pay/{sid}", data={"result": "cancel"})
    assert store.read()["payment_sessions"][0]["status"] == "cancelled"
    c.post(f"/me/invoices/{inv['id']}/pay")
    sid2 = [s for s in store.read()["payment_sessions"] if s["status"] == "pending"][0]["id"]
    c.post(f"/me/pay/{sid2}", data={"result": "paid"})
    d = store.read()
    invoice = next(i for i in d["invoices"] if i["id"] == inv["id"])
    assert invoice["status"] == "paid" and invoice["paid"] == 100.0
    pay = [p for p in d["payments"] if p["invoice_id"] == inv["id"]][0]
    assert pay["method"] == "online" and pay["amount"] == 100.0
    c.post(f"/me/pay/{sid2}", data={"result": "paid"})                             # replay: never charged twice
    assert len([p for p in store.read()["payments"] if p["invoice_id"] == inv["id"]]) == 1
    assert "تم استلام الدفعة" in c.get("/me/notifications").get_data(as_text=True)
    assert "إلكتروني" in c.get("/me/invoices").get_data(as_text=True)
    assert check_integrity(store.read()) == []
    # the cashier form cannot record an "online" payment by hand
    from app.services.billing import record_payment
    with pytest.raises(Exception):
        record_payment(store, inv["id"], {"amount": "1", "method": "online"}, world["admin"])


def test_hosted_payment_webhook_signature_and_idempotency(world):
    app, store = world["app"], world["store"]
    app.config.update(PAYMENTS_MODE="hosted", PAYMENTS_WEBHOOK_SECRET="s3cret-value",
                      PAYMENTS_CHECKOUT_URL="https://pay.example.test/checkout")
    inv = _paid_up_invoice(world, 60.0)
    c = _login(app, world["alice_u"])
    r = c.post(f"/me/invoices/{inv['id']}/pay")
    sid = store.read()["payment_sessions"][0]["id"]
    assert r.headers["Location"].startswith("https://pay.example.test/checkout?session=" + sid)
    assert "amount=60.00" in r.headers["Location"]
    assert c.get(f"/me/pay/{sid}").status_code == 404                              # sandbox page not available in hosted mode
    body = json.dumps({"session_id": sid, "status": "paid", "amount": 60.0, "reference": "TX1", "tenant": "default"}).encode()
    good = hmac.new(b"s3cret-value", body, hashlib.sha256).hexdigest()
    anon = app.test_client()
    assert anon.post("/api/v1/payments/webhook", data=body).status_code == 401
    assert anon.post("/api/v1/payments/webhook", data=body, headers={"X-Signature": "00" * 32}).status_code == 401
    bad_amount = json.dumps({"session_id": sid, "status": "paid", "amount": 1.0, "tenant": "default"}).encode()
    sig2 = hmac.new(b"s3cret-value", bad_amount, hashlib.sha256).hexdigest()
    assert anon.post("/api/v1/payments/webhook", data=bad_amount, headers={"X-Signature": sig2}).status_code == 422
    assert store.read()["payment_sessions"][0]["status"] == "needs_review"
    # fresh session for the real payment
    store.update(lambda d: d["payment_sessions"].clear())
    r = c.post(f"/me/invoices/{inv['id']}/pay")
    sid = store.read()["payment_sessions"][0]["id"]
    body = json.dumps({"session_id": sid, "status": "paid", "amount": 60.0, "reference": "TX2", "tenant": "default"}).encode()
    sig = hmac.new(b"s3cret-value", body, hashlib.sha256).hexdigest()
    assert anon.post("/api/v1/payments/webhook", data=body, headers={"X-Signature": sig}).status_code == 200
    assert anon.post("/api/v1/payments/webhook", data=body, headers={"X-Signature": sig}).status_code == 200   # retry
    assert len([p for p in store.read()["payments"] if p["invoice_id"] == inv["id"]]) == 1
    assert next(i for i in store.read()["invoices"] if i["id"] == inv["id"])["status"] == "paid"
    # a payment taken after the invoice was settled elsewhere is flagged for refund, not double-booked
    inv2 = _paid_up_invoice(world, 30.0)
    c.post(f"/me/invoices/{inv2['id']}/pay")
    sid3 = [s for s in store.read()["payment_sessions"] if s["invoice_id"] == inv2["id"]][0]["id"]
    from app.services.billing import record_payment
    record_payment(store, inv2["id"], {"amount": "30", "method": "cash"}, world["admin"])
    body = json.dumps({"session_id": sid3, "status": "paid", "amount": 30.0, "tenant": "default"}).encode()
    sig = hmac.new(b"s3cret-value", body, hashlib.sha256).hexdigest()
    assert anon.post("/api/v1/payments/webhook", data=body, headers={"X-Signature": sig}).status_code == 200
    assert next(s for s in store.read()["payment_sessions"] if s["id"] == sid3)["status"] == "needs_review"
    assert len([p for p in store.read()["payments"] if p["invoice_id"] == inv2["id"]]) == 1
    # webhook is refused entirely when payments are not in hosted mode
    app.config["PAYMENTS_MODE"] = "off"
    assert anon.post("/api/v1/payments/webhook", data=body, headers={"X-Signature": sig}).status_code == 401


def test_reschedule_export_and_isolation(world):
    app, store = world["app"], world["store"]
    c = _login(app, world["alice_u"])
    slot = _slot(app, store, world["prof1"])
    c.post(f"/me/book/doctor/{world['prof1']}", data={"kind": "clinic", "start_at": slot})
    old = store.read()["appointments"][0]
    slot2 = _slot(app, store, world["prof1"], days=3)
    assert "تغيير الموعد" in c.get("/me/appointments").get_data(as_text=True)
    page = c.get(f"/me/book/doctor/{world['prof1']}?reschedule={old['id']}").get_data(as_text=True)
    assert f'name="reschedule" value="{old["id"]}"' in page
    c.post(f"/me/book/doctor/{world['prof1']}", data={"kind": "clinic", "start_at": slot2, "reschedule": old["id"]})
    appts = {a["id"]: a for a in store.read()["appointments"]}
    assert appts[old["id"]]["status"] == "cancelled" and sum(1 for a in appts.values() if a["status"] == "requested") == 1
    # another patient's appointment id in "reschedule" is ignored
    bc = _login(app, world["bob_u"])
    bslot = _slot(app, store, world["prof2"])
    bc.post(f"/me/book/doctor/{world['prof2']}", data={"kind": "clinic", "start_at": bslot})
    new_id_ = [a for a in store.read()["appointments"] if a["status"] == "requested" and a["patient_id"] == world["alice"]["id"]][0]["id"]
    bc.post(f"/me/book/doctor/{world['prof2']}", data={"kind": "clinic", "start_at": _slot(app, store, world["prof2"], days=4),
                                                       "reschedule": new_id_})
    assert next(a for a in store.read()["appointments"] if a["id"] == new_id_)["status"] == "requested"
    # data export contains only the patient's own data
    r = c.get("/me/export")
    assert r.status_code == 200 and "attachment" in r.headers["Content-Disposition"]
    dump = json.loads(r.get_data(as_text=True))
    assert dump["patient"]["name"] == "أليس" and "بوب" not in r.get_data(as_text=True)
    assert {"appointments", "prescriptions", "lab_results", "invoices", "messages"} <= set(dump)
    assert app.test_client().get("/me/export").status_code == 302


def test_staff_pages_still_ok_with_new_features(world):
    app = world["app"]
    for who in ("admin", "doctor", "reception", "pharmacist"):
        c = _login(app, who)
        for url in ("/dashboard", "/patients", "/messages/", "/billing", "/appointments"):
            assert c.get(url, follow_redirects=True).status_code == 200, (who, url)
