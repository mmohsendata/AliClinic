"""Clinic module: doctor's day, encounters (SOAP), labs and prescriptions."""
from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.core.access import current_user, has_permission, permission_required, store
from app.core.common import ServiceError
from app.services import clinic as svc
from app.services.medical import get_profile

clinic = Blueprint("clinic", __name__, url_prefix="/clinic")


def _err(exc):
    flash(str(exc), "error")


def _my_profile(data, user):
    return next((p for p in data["provider_profiles"] if p["user_id"] == user["id"]), None)


@clinic.get("/")
@permission_required("clinic.view", "clinic.encounters", module="clinic")
def home():
    data, user = store().read(), current_user()
    mine = _my_profile(data, user)
    scope = (lambda x: True) if user["role"] == "admin" or not mine else (lambda x: x["provider_id"] == mine["id"])
    today = date.today().isoformat()
    appts = sorted((a for a in data["appointments"] if a["kind"] == "clinic" and a["start_at"].startswith(today)
                    and a["status"] in {"requested", "confirmed", "checked_in"} and scope(a)), key=lambda a: a["start_at"])
    open_encounters = [e for e in data["encounters"] if e["status"] == "open" and scope(e)]
    return render_template("clinic_home.html", appts=appts, open_encounters=open_encounters, mine=mine,
                           patients={p["id"]: p for p in data["patients"]},
                           providers={p["id"]: p for p in data["provider_profiles"]},
                           all_patients=data["patients"],
                           doctors=[p for p in data["provider_profiles"] if p["kind"] == "doctor"],
                           can_encounter=has_permission(user, "clinic.encounters"))


@clinic.post("/encounters/start")
@permission_required("clinic.encounters", module="clinic")
def start():
    user, data = current_user(), store().read()
    provider_id = request.form.get("provider_id") or (_my_profile(data, user) or {}).get("id", "")
    try:
        enc = svc.start_encounter(store(), request.form.get("patient_id", ""), provider_id, user,
                                  request.form.get("appointment_id") or None)
        return redirect(url_for("clinic.encounter", encounter_id=enc["id"]))
    except ServiceError as exc:
        _err(exc)
        return redirect(url_for("clinic.home"))


@clinic.get("/encounters/<encounter_id>")
@permission_required("clinic.view", "clinic.encounters", module="clinic")
def encounter(encounter_id):
    data, user = store().read(), current_user()
    enc = next((e for e in data["encounters"] if e["id"] == encounter_id), None)
    if enc is None:
        flash("الزيارة غير موجودة.", "error")
        return redirect(url_for("clinic.home"))
    patient = next(p for p in data["patients"] if p["id"] == enc["patient_id"])
    return render_template(
        "encounter.html", enc=enc, patient=patient, profile=get_profile(data, patient["id"]),
        provider=next(p for p in data["provider_profiles"] if p["id"] == enc["provider_id"]),
        vitals=[v for v in data["vitals"] if v["encounter_id"] == enc["id"]],
        orders=[o for o in data["orders"] if o.get("encounter_id") == enc["id"]],
        prescriptions=[r for r in data["prescriptions"] if r["encounter_id"] == enc["id"]],
        tests=[t for t in data["tests"] if t["active"] and t.get("template_approved", True)] if "lab" in
        {m for o in data["organizations"] for m in o["modules"]} else [],
        drugs=[d for d in data["drugs"] if d["active"]],
        editable=enc["status"] == "open" and has_permission(user, "clinic.encounters")
        and (user["role"] == "admin" or (_my_profile(data, user) or {}).get("id") == enc["provider_id"]))


def _act(fn, encounter_id, success, *args):
    try:
        fn(store(), encounter_id, *args)
        flash(success, "success")
    except ServiceError as exc:
        _err(exc)
    return redirect(url_for("clinic.encounter", encounter_id=encounter_id))


@clinic.post("/encounters/<encounter_id>/notes")
@permission_required("clinic.encounters", module="clinic")
def notes(encounter_id):
    return _act(svc.save_notes, encounter_id, "تم حفظ الملاحظات.", request.form, current_user())


@clinic.post("/encounters/<encounter_id>/labs")
@permission_required("clinic.encounters", module="clinic")
def labs(encounter_id):
    return _act(svc.order_labs, encounter_id, "تم إرسال طلب التحاليل إلى المختبر.",
                request.form.getlist("test_ids"), current_user())


@clinic.post("/encounters/<encounter_id>/prescribe")
@permission_required("clinic.prescribe", module="clinic")
def prescribe(encounter_id):
    return _act(svc.prescribe, encounter_id, "تم إصدار الوصفة.", request.form, current_user())


@clinic.post("/encounters/<encounter_id>/close")
@permission_required("clinic.encounters", module="clinic")
def close(encounter_id):
    return _act(svc.close_encounter, encounter_id, "تم إغلاق الزيارة وإصدار الفاتورة.", current_user())


@clinic.get("/prescriptions")
@permission_required("clinic.view", "clinic.prescribe", module="clinic")
def prescriptions():
    data = store().read()
    rows = sorted(data["prescriptions"], key=lambda r: r["created_at"], reverse=True)
    return render_template("clinic_prescriptions.html", rows=rows, patients={p["id"]: p for p in data["patients"]})


@clinic.post("/prescriptions/<prescription_id>/cancel")
@permission_required("clinic.prescribe", module="clinic")
def cancel(prescription_id):
    try:
        svc.cancel_prescription(store(), prescription_id, current_user())
        flash("تم إلغاء الوصفة.", "success")
    except ServiceError as exc:
        _err(exc)
    return redirect(url_for("clinic.prescriptions"))
