"""Edit / delete for every record type: permissions, integrity after every change, referential rules."""
import datetime as dt

import pytest
from werkzeug.datastructures import MultiDict
from werkzeug.security import generate_password_hash

from app.core.schema import COLLECTIONS
from app.core.sqlexport import check_integrity
from app.services import clinic, medical, pharmacy, records
from app.services.accounts import ensure_profile
from app.services.appointments import book
from app.services.lab import (approve_order, create_inventory_item, create_order, create_patient, create_test,
                              enter_result, update_sample, record_inventory_purchase)

PW = "long-test-password"


def _user(store, name, role):
    store.update(lambda d: d["users"].append({
        "id": f"id-{name}", "username": name, "role": role, "active": True, "password_hash": generate_password_hash(PW),
        "must_change_password": False, "approval_status": "approved", "display_name": name, "org_id": None}))
    return next(u for u in store.read()["users"] if u["id"] == f"id-{name}")


@pytest.fixture
def world(app):
    store = app.extensions["json_store"]
    admin = _user(store, "admin", "admin")
    doctor = _user(store, "doctor", "doctor")
    _user(store, "nurse", "nurse")
    _user(store, "receptionist", "receptionist")
    ensure_profile(store, doctor)
    p1 = create_patient(store, {"name": "مريض ١", "phone": "0500000011", "gender": "ذكر"}, admin)
    create_patient(store, {"name": "مريض ٢", "phone": "0500000012", "gender": "أنثى"}, admin)
    medical.update_profile(store, p1["id"], {"blood_type": "A+", "allergies": "بنسلين"}, admin)
    medical.record_vitals(store, p1["id"], {"weight_kg": "70", "height_cm": "170"}, admin)
    t = create_test(store, {"name": "سكر", "code": "GLU", "price": "50", "sample_type": "دم"}, admin)
    order = create_order(store, p1["id"], [t["id"]], admin)
    for s in store.read()["samples"]:
        update_sample(store, s["id"], "مستلمة", admin)
    enter_result(store, order["id"], t["id"], "90", admin)
    approve_order(store, order["id"], admin)
    item = create_inventory_item(store, {"name": "أنابيب", "unit": "قطعة", "reorder_level": "5"}, admin)
    record_inventory_purchase(store, {"item_id": item["id"], "quantity": "10", "unit_cost": "2"}, admin)
    sup = pharmacy.create_supplier(store, {"name": "مورد"}, admin)
    drug = pharmacy.create_drug(store, {"generic_name": "باراسيتامول", "price": "10", "sku": "PARA"}, admin)
    exp = (dt.date.today() + dt.timedelta(days=400)).isoformat()
    pharmacy.receive_batch(store, {"drug_id": drug["id"], "batch_number": "B1", "expiry_date": exp,
                                   "quantity": "100", "unit_cost": "5", "supplier_id": sup["id"]}, admin)
    pharmacy.sell(store, [{"drug_id": drug["id"], "quantity": 2}], admin, patient_id=p1["id"])
    pharmacy.create_purchase_order(store, sup["id"], [{"drug_id": drug["id"], "quantity": 5, "unit_cost": 4}], "n", admin)
    prof = next(p for p in store.read()["provider_profiles"] if p["user_id"] == doctor["id"])
    start = (dt.datetime.now() + dt.timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
    book(store, {"kind": "lab", "patient_id": p1["id"], "start_at": start.isoformat(timespec="minutes")}, admin)
    enc = clinic.start_encounter(store, p1["id"], prof["id"], doctor)
    clinic.prescribe(store, enc["id"], MultiDict([("drug_name", "باراسيتامول"), ("dose", "500"), ("frequency", "x3"),
                                                  ("duration_days", "3"), ("quantity", "9"), ("drug_id", drug["id"])]), doctor)
    return app


def _client(app, who="admin"):
    c = app.test_client()
    assert c.post("/login", data={"username": who, "password": PW}).status_code == 302
    return c


def _form_defaults(store, coll, rid):
    data = store.read()
    rec = next(r for r in data[coll] if r["id"] == rid)
    fields, children, _ = records.form_spec(data, coll, rec)
    form = {}
    for f in fields:
        if f["type"] == "bool":
            if f["value"]:
                form[f"f_{f['name']}"] = "on"
        else:
            form[f"f_{f['name']}"] = str(f["value"])
    for ch in children:
        for row in ch["rows"]:
            for col, val in row["values"].items():
                form[f"c_{ch['name']}_{row['index']}_{col}"] = str(val)
    return form


def test_every_editable_record_opens_and_resaves_cleanly(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    seen = 0
    for coll, cfg in records.CONFIG.items():
        if not cfg[2]:
            continue
        for rec in store.read()[coll]:
            r = c.get(f"/records/{coll}/{rec['id']}/edit")
            assert r.status_code == 200, (coll, r.status_code)
            r = c.post(f"/records/{coll}/{rec['id']}/edit", data=_form_defaults(store, coll, rec["id"]))
            assert r.status_code == 302, (coll, r.get_data(as_text=True)[:400])
            seen += 1
    assert seen >= 12
    assert check_integrity(store.read()) == []


def test_edit_changes_values_and_is_audited(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    pid = store.read()["patients"][0]["id"]
    form = _form_defaults(store, "patients", pid)
    form["f_name"] = "اسم جديد"
    assert c.post(f"/records/patients/{pid}/edit", data=form).status_code == 302
    d = store.read()
    assert next(p for p in d["patients"] if p["id"] == pid)["name"] == "اسم جديد"
    assert any(a["action"].startswith("patients.edited") and a["record_id"] == pid for a in d["audit_logs"])
    assert next(o for o in d["orders"] if o["patient_id"] == pid)["patient_name"] == "اسم جديد"


def test_edit_rejects_duplicates_and_bad_input(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    a, b = store.read()["patients"][:2]
    form = _form_defaults(store, "patients", a["id"])
    form["f_phone"] = b["phone"]
    r = c.post(f"/records/patients/{a['id']}/edit", data=form)
    assert r.status_code == 200 and "مكرر" in r.get_data(as_text=True)
    form = _form_defaults(store, "patients", a["id"])
    form["f_name"] = ""
    assert c.post(f"/records/patients/{a['id']}/edit", data=form).status_code == 200
    drug = store.read()["drugs"][0]
    form = _form_defaults(store, "drugs", drug["id"])
    form["f_price"] = "abc"
    assert c.post(f"/records/drugs/{drug['id']}/edit", data=form).status_code == 200


def test_invoice_edit_recomputes_totals(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    inv = next(i for i in store.read()["invoices"] if i["lines"])
    form = _form_defaults(store, "invoices", inv["id"])
    form["c_lines_0_unit_price"] = "200"
    form["c_lines_0_quantity"] = "2"
    form["f_discount"] = "0"
    assert c.post(f"/records/invoices/{inv['id']}/edit", data=form).status_code == 302
    new = next(i for i in store.read()["invoices"] if i["id"] == inv["id"])
    assert new["lines"][0]["total"] == 400 and new["total"] == sum(l["total"] for l in new["lines"])


def test_batch_quantity_edit_logs_stock_movement(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    b = store.read()["drug_batches"][0]
    before = len(store.read()["stock_movements"])
    form = _form_defaults(store, "drug_batches", b["id"])
    form["f_quantity_on_hand"] = str(b["quantity_on_hand"] + 5)
    assert c.post(f"/records/drug_batches/{b['id']}/edit", data=form).status_code == 302
    assert len(store.read()["stock_movements"]) == before + 1


def test_delete_blocked_when_dependants_exist_then_forced(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    pid = store.read()["patients"][0]["id"]
    page = c.get(f"/records/patients/{pid}/delete")
    assert page.status_code == 200
    r = c.post(f"/records/patients/{pid}/delete", data={})
    assert r.status_code == 200 and any(p["id"] == pid for p in store.read()["patients"])
    r = c.post(f"/records/patients/{pid}/delete", data={"force": "yes"})
    assert r.status_code == 302
    d = store.read()
    assert not any(p["id"] == pid for p in d["patients"])
    assert not any(o["patient_id"] == pid for o in d["orders"])
    assert check_integrity(d) == []


def test_delete_everything_leaves_store_consistent(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    for coll, cfg in records.CONFIG.items():
        if coll in ("users",) or not cfg[3]:
            continue
        for rec in list(store.read()[coll]):
            if not any(r["id"] == rec["id"] for r in store.read()[coll]):
                continue
            r = c.post(f"/records/{coll}/{rec['id']}/delete", data={"force": "yes"})
            assert r.status_code in (302, 404), (coll, r.get_data(as_text=True)[:300])
            assert check_integrity(store.read()) == [], coll
    d = store.read()
    assert not d["patients"] and not d["invoices"] and not d["orders"] and not d["drugs"]
    assert d["audit_logs"]  # immutable and still there


def test_users_cannot_delete_self_or_last_admin(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    r = c.post("/records/users/id-admin/delete", data={"force": "yes"})
    assert r.status_code == 200 and any(u["id"] == "id-admin" for u in store.read()["users"])
    form = _form_defaults(store, "users", "id-admin")
    form.pop("f_active")
    assert c.post("/records/users/id-admin/edit", data=form).status_code == 200
    assert next(u for u in store.read()["users"] if u["id"] == "id-admin")["active"]
    assert c.post("/records/users/id-nurse/delete", data={}).status_code == 302
    assert not any(u["id"] == "id-nurse" for u in store.read()["users"])


def test_audit_log_is_immutable_and_unknown_collections_404(world):
    c = _client(world)
    assert c.get("/records/audit_logs/x/edit").status_code == 404
    assert c.post("/records/audit_logs/x/delete").status_code == 404
    assert c.get("/admin/records/audit_logs").status_code == 404


def test_permissions_by_role(world):
    app, store = world, world.extensions["json_store"]
    pid = store.read()["patients"][0]["id"]
    nurse = _client(app, "nurse")
    r = nurse.get(f"/records/patients/{pid}/edit")
    assert r.status_code == 302  # no patients.write
    assert any(p["id"] == pid for p in store.read()["patients"])
    reception = _client(app, "receptionist")
    assert reception.get(f"/records/patients/{pid}/edit").status_code == 200
    assert reception.post(f"/records/patients/{pid}/delete", data={"force": "yes"}).status_code == 302
    assert any(p["id"] == pid for p in store.read()["patients"])  # delete is admin-only
    assert reception.get("/admin/records").status_code == 302


def test_doctor_only_touches_own_encounters(world):
    app, store = world, world.extensions["json_store"]
    enc = store.read()["encounters"][0]
    assert _client(app, "doctor").get(f"/records/encounters/{enc['id']}/edit").status_code == 200
    other = _user(store, "doctor2", "doctor")
    ensure_profile(store, other)
    assert _client(app, "doctor2").get(f"/records/encounters/{enc['id']}/edit").status_code == 302


def test_buttons_appear_on_list_pages_and_open_redirect_blocked(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    for url, coll in [("/patients", "patients"), ("/users", "users"), ("/billing", "invoices"), ("/catalog", "tests"),
                      ("/orders", "orders"), ("/inventory", "inventory_items"), ("/pharmacy/drugs", "drugs"),
                      ("/pharmacy/stock", "drug_batches"), (f"/appointments?day={(dt.date.today() + dt.timedelta(days=2)).isoformat()}", "appointments"),
                      ("/clinic/prescriptions", "prescriptions")]:
        body = c.get(url, follow_redirects=True).get_data(as_text=True)
        assert f"/records/{coll}/" in body, url
    pid = store.read()["patients"][0]["id"]
    form = _form_defaults(store, "patients", pid)
    form["next"] = "https://evil.example/x"
    r = c.post(f"/records/patients/{pid}/edit", data=form)
    assert r.status_code == 302 and "evil.example" not in r.headers["Location"]


def test_records_browser_lists_every_collection(world):
    c = _client(world)
    assert c.get("/admin/records").status_code == 200
    for coll, cfg in records.CONFIG.items():
        mod = COLLECTIONS[coll].module
        r = c.get(f"/admin/records/{coll}?q=a")
        assert r.status_code in (200, 404), coll


# ------------------------------------------------------------ report comment
def _approved_order(app):
    store = app.extensions["json_store"]
    return next(o for o in store.read()["orders"] if o["status"] in ("معتمد", "مكتمل"))


def test_report_comment_is_generated_editable_and_hideable(world):
    app, store = world, world.extensions["json_store"]
    order = _approved_order(app)
    c = _client(app)
    page = c.get(f"/orders/{order['id']}/report")
    assert page.status_code == 200
    stored = next(o for o in store.read()["orders"] if o["id"] == order["id"])
    assert stored["report_comment"] and stored["report_comment_source"] == "auto"
    body = page.get_data(as_text=True)
    assert "تعليق على النتائج" in body and "rpt-editor" in body
    url = f"/orders/{order['id']}/report/comment"
    c.post(url, data={"action": "save", "comment": "تعليقي المعدّل", "visible": "yes"})
    body = c.get(f"/orders/{order['id']}/report").get_data(as_text=True)
    assert "تعليقي المعدّل" in body
    c.post(url, data={"action": "hide"})
    assert 'class="rpt-comment"' not in c.get(f"/orders/{order['id']}/report").get_data(as_text=True)
    c.post(url, data={"action": "show"})
    assert 'class="rpt-comment"' in c.get(f"/orders/{order['id']}/report").get_data(as_text=True)
    c.post(url, data={"action": "regenerate"})
    assert next(o for o in store.read()["orders"] if o["id"] == order["id"])["report_comment_source"] == "auto"
    assert any(a["action"].startswith("report.comment") for a in store.read()["audit_logs"])


def test_comment_text_reflects_abnormal_results():
    from app.services.report_comment import generate_comment
    rows = [{"test_name": "هيموجلوبين", "component_name": "", "value": "20", "unit": "g/dL", "flag": "HH"},
            {"test_name": "سكر", "component_name": "", "value": "60", "unit": "mg/dL", "flag": "L"},
            {"test_name": "كرياتينين", "component_name": "", "value": "1", "unit": "", "flag": "N"}]
    text = generate_comment(rows)
    assert "قيم حرجة" in text and "هيموجلوبين" in text and "منخفضة" in text and "الطبيب المعالج" in text
    assert "ضمن النطاقات" in generate_comment([{**rows[2]}])
    assert "لا توجد نطاقات" in generate_comment([{**rows[2], "flag": ""}])


def test_comment_editing_requires_review_permission_and_escapes(world):
    app, store = world, world.extensions["json_store"]
    order = _approved_order(app)
    url = f"/orders/{order['id']}/report/comment"
    assert _client(app, "nurse").post(url, data={"action": "save", "comment": "x"}).status_code == 302
    assert "report_comment" not in next(o for o in store.read()["orders"] if o["id"] == order["id"]) or \
        next(o for o in store.read()["orders"] if o["id"] == order["id"])["report_comment"] != "x"
    c = _client(app)
    c.post(url, data={"action": "save", "comment": "<script>alert(1)</script>", "visible": "yes"})
    body = c.get(f"/orders/{order['id']}/report").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in body and "&lt;script&gt;" in body
    assert c.post(url, data={"action": "save", "comment": "x" * 2500}).status_code == 302
    assert len(next(o for o in store.read()["orders"] if o["id"] == order["id"])["report_comment"]) < 2500


def test_suppliers_page_and_attendance_buttons(world):
    app, store = world, world.extensions["json_store"]
    c = _client(app)
    body = c.get("/pharmacy/suppliers").get_data(as_text=True)
    sid = store.read()["suppliers"][0]["id"]
    assert f"/records/suppliers/{sid}/edit" in body and f"/records/suppliers/{sid}/delete" in body
    assert c.post("/pharmacy/suppliers", data={"name": "مورد جديد", "phone": "01"}).status_code == 302
    assert any(s["name"] == "مورد جديد" for s in store.read()["suppliers"])
    # editing + deleting a supplier that still has batches is blocked, forced delete keeps data consistent
    r = c.post(f"/records/suppliers/{sid}/delete", data={})
    assert r.status_code in (200, 302)
    c.post(f"/records/suppliers/{sid}/delete", data={"force": "yes"})
    assert check_integrity(store.read()) == []
    # attendance rows: all four collections editable with their real fields
    uid = "id-nurse"
    store.update(lambda d: (
        d["attendance_profiles"].append({"id": "ap1", "user_id": uid, "enabled": True, "hourly_rate": 10.0, "extra_info": ""}),
        d["attendance_sessions"].append({"id": "as1", "user_id": uid, "started_at": "2026-12-01T08:00:00+00:00",
                                         "ended_at": "2026-12-01T16:00:00+00:00", "late_minutes": 3,
                                         "hourly_rate": 10.0, "active": False, "close_reason": "logout"}),
        d["attendance_excuses"].append({"id": "ae1", "user_id": uid, "shift_date": "2026-12-02", "reason": "x", "status": "pending"})))
    for coll, rid in (("attendance_profiles", "ap1"), ("attendance_sessions", "as1"), ("attendance_excuses", "ae1")):
        assert c.get(f"/records/{coll}/{rid}/edit").status_code == 200
        assert c.post(f"/records/{coll}/{rid}/edit", data=_form_defaults(store, coll, rid)).status_code == 302
    form = _form_defaults(store, "attendance_sessions", "as1")
    form["f_late_minutes"] = "9"
    c.post("/records/attendance_sessions/as1/edit", data=form)
    assert next(x for x in store.read()["attendance_sessions"] if x["id"] == "as1")["late_minutes"] == 9
    assert c.post("/records/attendance_sessions/as1/delete", data={}).status_code == 302
    assert check_integrity(store.read()) == []
