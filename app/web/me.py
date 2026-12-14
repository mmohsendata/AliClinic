"""Patient portal (/me): own profile, history, results, medicines, bookings, pharmacy requests, consent."""
from datetime import date, datetime, timedelta
from functools import wraps

import json

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for

from app.core.access import current_user, login_required, org_modules, store
from app.core.common import ServiceError
from app.services import accounts, appointments, medical, messaging, notifications, payments, site_settings, patient_portal as pp
from app.services.pharmacy import stock_on_hand
from app.web.portal import _limited
from app.web.reportview import render_report

me = Blueprint("me", __name__, url_prefix="/me")
FINAL_ORDER = {"معتمد", "مكتمل"}


@me.app_context_processor
def _counts():
    def counts():
        user = current_user()
        if not user or user["role"] != "patient":
            return {"messages": 0, "alerts": 0}
        data = store().read()
        return {"messages": messaging.patient_unread(data, user["patient_id"]),
                "alerts": notifications.unread_count(data, user["patient_id"])}
    return {"me_counts": counts}


def patient_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        user = current_user()
        if user["role"] != "patient" or not user.get("patient_id"):
            return redirect(url_for("main.dashboard"))
        return view(*args, **kwargs)
    return wrapped


def _ctx():
    """(data, patient, user) for the signed-in patient — the only patient id any /me query ever uses."""
    user = current_user()
    data = store().read()
    patient = next((p for p in data["patients"] if p["id"] == user["patient_id"]), None)
    if patient is None:
        abort(404)
    return data, patient, user


def _err(exc):
    flash(str(exc), "error")


def _doctors(data):
    return [p for p in accounts.public_directory(data) if p["kind"] in ("doctor", "nurse")]


def _day(arg):
    try:
        day = date.fromisoformat(arg)
    except (TypeError, ValueError):
        return date.today()
    return min(max(day, date.today()), date.today() + timedelta(days=60))


# ------------------------------------------------------------------ home
@me.get("/")
@patient_required
def home():
    data, patient, user = _ctx()
    pid = patient["id"]
    now = datetime.now().strftime(appointments.FMT)
    upcoming = sorted((a for a in data["appointments"] if a["patient_id"] == pid and a["status"] in appointments.ACTIVE
                       and a["start_at"] >= now), key=lambda a: a["start_at"])
    results = [o for o in data["orders"] if o["patient_id"] == pid and o["status"] in FINAL_ORDER]
    results.sort(key=lambda o: o.get("approved_at") or o["created_at"], reverse=True)
    unpaid = [i for i in data["invoices"] if i["patient_id"] == pid and i["status"] != "paid"]
    return render_template(
        "me_home.html", patient=patient, upcoming=upcoming[:5], results=results[:4], unpaid=unpaid,
        providers={p["id"]: p for p in data["provider_profiles"]},
        active_medicines=[m for m in pp.medicines(data, pid) if m["active"] and m["remaining"] > 0][:6],
        open_requests=[r for r in data["pharmacy_requests"] if r["patient_id"] == pid and r["status"] not in pp.REQUEST_FINAL],
        grants=pp.active_grants(data, pid), modules=org_modules(data))


# --------------------------------------------------------------- profile
@me.route("/profile", methods=["GET", "POST"])
@patient_required
def profile():
    data, patient, user = _ctx()
    if request.method == "POST":
        try:
            if request.form.get("section") == "notify":
                pp.update_preferences(store(), patient["id"], request.form, user)
                flash("تم حفظ تفضيلات التنبيهات.", "success")
            elif request.form.get("section") == "medical":
                medical.update_profile(store(), patient["id"], request.form, user)
                flash("تم حفظ ملفك الطبي.", "success")
            else:
                pp.update_contact(store(), patient["id"], request.form, user)
                flash("تم حفظ بيانات التواصل.", "success")
            return redirect(url_for("me.profile"))
        except ServiceError as exc:
            _err(exc)
        data, patient, user = _ctx()
    return render_template("me_profile.html", patient=patient, profile=medical.get_profile(data, patient["id"]),
                           blood_types=medical.BLOOD_TYPES,
                           vitals=sorted((v for v in data["vitals"] if v["patient_id"] == patient["id"]),
                                         key=lambda v: v["recorded_at"], reverse=True)[:10])


@me.post("/vitals")
@patient_required
def add_vitals():
    data, patient, user = _ctx()
    try:
        medical.record_vitals(store(), patient["id"], request.form, user)
        flash("تم تسجيل قياساتك.", "success")
    except ServiceError as exc:
        _err(exc)
    return redirect(url_for("me.profile"))


# --------------------------------------------------------------- history
@me.get("/history")
@patient_required
def history():
    data, patient, user = _ctx()
    pid = patient["id"]
    providers = {p["id"]: p for p in data["provider_profiles"]}
    encounters = sorted((e for e in data["encounters"] if e["patient_id"] == pid),
                        key=lambda e: e["started_at"], reverse=True)
    return render_template("me_history.html", patient=patient, encounters=encounters, providers=providers,
                           vitals=sorted((v for v in data["vitals"] if v["patient_id"] == pid),
                                         key=lambda v: v["recorded_at"], reverse=True)[:20],
                           rx={r["encounter_id"]: r for r in data["prescriptions"] if r["patient_id"] == pid})


@me.get("/medicines")
@patient_required
def medicines():
    data, patient, user = _ctx()
    return render_template("me_medicines.html", patient=patient, rows=pp.medicines(data, patient["id"]),
                           providers={p["id"]: p for p in data["provider_profiles"]},
                           pharmacy="pharmacy" in org_modules(data))


# ------------------------------------------------------------------- labs
@me.get("/labs")
@patient_required
def labs():
    data, patient, user = _ctx()
    pid = patient["id"]
    orders = sorted((o for o in data["orders"] if o["patient_id"] == pid), key=lambda o: o["created_at"], reverse=True)
    return render_template("me_labs.html", patient=patient, orders=orders, trends=pp.result_trends(data, pid),
                           final=FINAL_ORDER)


@me.get("/reports/<order_id>")
@patient_required
def report(order_id):
    data, patient, user = _ctx()
    order = next((o for o in data["orders"] if o["id"] == order_id and o["patient_id"] == patient["id"]), None)
    if order is None:
        abort(404)
    if order["status"] not in FINAL_ORDER:
        flash("النتائج لم تُعتمد بعد؛ ستظهر هنا فور اعتمادها.", "error")
        return redirect(url_for("me.labs"))
    return render_report(data, order, can_edit=False)


# ------------------------------------------------------------ appointments
@me.get("/appointments")
@patient_required
def my_appointments():
    data, patient, user = _ctx()
    rows = sorted((a for a in data["appointments"] if a["patient_id"] == patient["id"]),
                  key=lambda a: a["start_at"], reverse=True)
    tests = {t["id"]: t for t in data["tests"]}
    return render_template("me_appointments.html", rows=rows, kinds=appointments.KINDS, tests=tests,
                           providers={p["id"]: p for p in data["provider_profiles"]}, active=appointments.ACTIVE,
                           now=datetime.now().strftime(appointments.FMT))


@me.post("/appointments/<appointment_id>/cancel")
@patient_required
def cancel_appointment(appointment_id):
    data, patient, user = _ctx()
    appt = next((a for a in data["appointments"] if a["id"] == appointment_id and a["patient_id"] == patient["id"]), None)
    if appt is None:
        abort(404)
    try:
        if appt["status"] not in appointments.ACTIVE:
            raise ServiceError("لا يمكن إلغاء هذا الموعد.")
        appointments.set_status(store(), appointment_id, "cancelled", user,
                                request.form.get("reason", "").strip() or "ألغاه المريض")
        flash("تم إلغاء الموعد.", "success")
    except ServiceError as exc:
        _err(exc)
    return redirect(url_for("me.my_appointments"))


def _finish_reschedule(old_id, patient, user):
    """After the replacement booking succeeded, release the old slot (only the patient's own active booking)."""
    if not old_id:
        return
    data = store().read()
    old = next((a for a in data["appointments"] if a["id"] == old_id and a["patient_id"] == patient["id"]), None)
    if old and old["status"] in appointments.ACTIVE:
        appointments.set_status(store(), old_id, "cancelled", user, "أُعيدت جدولته")


@me.get("/book")
@patient_required
def book():
    data, patient, user = _ctx()
    mods = org_modules(data)
    docs = _doctors(data)
    q = request.args.get("q", "").strip().casefold()
    if q:
        docs = [d for d in docs if q in (d["full_name"] + " " + d["specialty"]).casefold()]
    home = request.args.get("home") == "1"
    if home:
        docs = [d for d in docs if d.get("offers_home_visits")]
    soon = {}
    for d in docs:  # next free slot, so patients can compare doctors at a glance
        for off in range(0, 14):
            slots = appointments.available_slots(data, d["id"], date.today() + timedelta(days=off))
            if slots:
                soon[d["id"]] = slots[0]
                break
    return render_template("me_book.html", doctors=docs, soon=soon, q=request.args.get("q", ""), home=home, mods=mods)


@me.route("/book/doctor/<provider_id>", methods=["GET", "POST"])
@patient_required
def book_doctor(provider_id):
    data, patient, user = _ctx()
    profile = next((p for p in _doctors(data) if p["id"] == provider_id), None)
    if profile is None:
        flash("الطبيب غير متاح للحجز.", "error")
        return redirect(url_for("me.book"))
    if request.method == "POST":
        kind = request.form.get("kind", "clinic")
        try:
            if _limited(f"me-book:{user['id']}", 15, 60):
                raise ServiceError("طلبات حجز كثيرة. حاول لاحقاً.")
            if kind not in ("clinic", "home_visit"):
                raise ServiceError("نوع الحجز غير صالح.")
            appt = appointments.book(store(), {
                "kind": kind, "patient_id": patient["id"], "provider_id": provider_id,
                "start_at": request.form.get("start_at", ""), "reason": request.form.get("reason", ""),
                "address": request.form.get("address", "") or patient.get("address", "") if kind == "home_visit" else ""},
                user, source="patient")
            if request.form.get("share") == "yes":
                pp.grant_access(store(), patient["id"], provider_id, list(pp.SCOPES), 90, user, source="booking")
            _finish_reschedule(request.form.get("reschedule"), patient, user)
            flash("تم إرسال طلب الحجز. ستصلك الموافقة من المنشأة.", "success")
            return redirect(url_for("me.my_appointments"))
        except ServiceError as exc:
            _err(exc)
    days = []
    for offset in range(0, 14):
        day = date.today() + timedelta(days=offset)
        slots = appointments.available_slots(data, provider_id, day)
        if slots:
            days.append((day, slots))
    return render_template("me_book_doctor.html", profile=profile, days=days, patient=patient,
                           reschedule=request.args.get("reschedule", ""),
                           shared=any(g["provider_id"] == provider_id for g in pp.active_grants(data, patient["id"])))


@me.route("/book/lab", methods=["GET", "POST"])
@patient_required
def book_lab():
    data, patient, user = _ctx()
    if "lab" not in org_modules(data):
        abort(404)
    kind = request.values.get("kind", "lab")
    kind = kind if kind in ("lab", "lab_home") else "lab"
    tests = sorted((t for t in data["tests"] if t["active"] and t.get("template_approved", True)), key=lambda t: t["name"])
    if request.method == "POST":
        try:
            if _limited(f"me-book:{user['id']}", 15, 60):
                raise ServiceError("طلبات حجز كثيرة. حاول لاحقاً.")
            if not request.form.getlist("requested_tests"):
                raise ServiceError("اختر تحليلاً واحداً على الأقل.")
            appointments.book(store(), {
                "kind": kind, "patient_id": patient["id"], "start_at": request.form.get("start_at", ""),
                "reason": request.form.get("reason", ""), "requested_tests": request.form.getlist("requested_tests"),
                "address": (request.form.get("address", "") or patient.get("address", "")) if kind == "lab_home" else ""},
                user, source="patient")
            _finish_reschedule(request.form.get("reschedule"), patient, user)
            flash("تم إرسال طلب التحاليل. ستصلك الموافقة من المختبر.", "success")
            return redirect(url_for("me.my_appointments"))
        except ServiceError as exc:
            _err(exc)
    days = []
    for offset in range(0, 7):
        day = date.today() + timedelta(days=offset)
        slots = appointments.lab_slots(data, day, kind)
        if slots:
            days.append((day, slots))
    return render_template("me_book_lab.html", kind=kind, tests=tests, days=days, patient=patient,
                           reschedule=request.args.get("reschedule", ""))


# --------------------------------------------------------------- pharmacy
@me.get("/pharmacy")
@patient_required
def pharmacy():
    data, patient, user = _ctx()
    if "pharmacy" not in org_modules(data):
        abort(404)
    drugs = [{"drug": d, "in_stock": stock_on_hand(data, d["id"]) > 0} for d in sorted(
        (d for d in data["drugs"] if d["active"] and not d["requires_prescription"] and not d["controlled"]),
        key=lambda d: d["generic_name"].casefold())]
    rx_rows = [m for m in pp.medicines(data, patient["id"]) if m["active"] and m["remaining"] > 0]
    drug_map = {d["id"]: d for d in data["drugs"]}
    return render_template("me_pharmacy.html", drugs=drugs, patient=patient, rx_rows=rx_rows, drug_map=drug_map)


@me.post("/pharmacy/request")
@patient_required
def pharmacy_request():
    data, patient, user = _ctx()
    if "pharmacy" not in org_modules(data):
        abort(404)
    items = [{"drug_id": k[4:], "quantity": v} for k, v in request.form.items() if k.startswith("qty_") and v.strip() not in ("", "0")]
    try:
        if _limited(f"me-rx:{user['id']}", 10, 60):
            raise ServiceError("طلبات كثيرة. حاول لاحقاً.")
        req = pp.create_request(store(), patient["id"], items, request.form.get("fulfilment", "pickup"),
                                request.form.get("address", "") or patient.get("address", ""),
                                request.form.get("notes", ""), request.form.get("prescription_id") or None)
        flash(f"تم إرسال طلبك {req['number']} إلى الصيدلية. الدفع عند الاستلام.", "success")
        return redirect(url_for("me.pharmacy_requests"))
    except ServiceError as exc:
        _err(exc)
    return redirect(url_for("me.pharmacy"))


@me.get("/pharmacy/requests")
@patient_required
def pharmacy_requests():
    data, patient, user = _ctx()
    rows = sorted((r for r in data["pharmacy_requests"] if r["patient_id"] == patient["id"]),
                  key=lambda r: r["created_at"], reverse=True)
    return render_template("me_requests.html", rows=rows, final=pp.REQUEST_FINAL)


@me.post("/pharmacy/requests/<request_id>/cancel")
@patient_required
def pharmacy_request_cancel(request_id):
    data, patient, user = _ctx()
    try:
        pp.cancel_request(store(), request_id, patient["id"])
        flash("تم إلغاء الطلب.", "success")
    except ServiceError as exc:
        _err(exc)
    return redirect(url_for("me.pharmacy_requests"))


# ----------------------------------------------------------------- billing
@me.get("/invoices")
@patient_required
def invoices():
    data, patient, user = _ctx()
    rows = sorted((i for i in data["invoices"] if i["patient_id"] == patient["id"]), key=lambda i: i["created_at"], reverse=True)
    payments_by = {}
    for pay in data["payments"]:
        payments_by.setdefault(pay["invoice_id"], []).append(pay)
    return render_template("me_invoices.html", rows=rows, payments=payments_by, pay_mode=_pay_mode(),
                           due=round(sum(i["total"] - i["paid"] for i in rows if i["status"] != "paid"), 2))


# ----------------------------------------------------------------- consent
@me.route("/access", methods=["GET", "POST"])
@patient_required
def access():
    data, patient, user = _ctx()
    if request.method == "POST":
        try:
            if request.form.get("action") == "revoke":
                pp.revoke_grant(store(), patient["id"], request.form.get("grant_id", ""), user)
                flash("تم إلغاء المشاركة.", "success")
            else:
                pp.grant_access(store(), patient["id"], request.form.get("provider_id", ""),
                                request.form.getlist("scopes"), request.form.get("days", "30"), user)
                flash("تمت مشاركة سجلك مع الطبيب.", "success")
            return redirect(url_for("me.access"))
        except ServiceError as exc:
            _err(exc)
        data, patient, user = _ctx()
    providers = {p["id"]: p for p in data["provider_profiles"]}
    return render_template("me_access.html", grants=pp.active_grants(data, patient["id"]), providers=providers,
                           doctors=_doctors(data), scopes=pp.SCOPES, durations=pp.GRANT_DAYS,
                           log=pp.access_log(data, patient["id"]))


# ----------------------------------------------------------------- messages
@me.get("/messages")
@patient_required
def messages():
    data, patient, user = _ctx()
    rows = sorted((t for t in data["message_threads"] if t["patient_id"] == patient["id"]), key=lambda t: t["last_at"], reverse=True)
    return render_template("me_messages.html", rows=rows, providers={p["id"]: p for p in data["provider_profiles"]})


@me.route("/messages/new", methods=["GET", "POST"])
@patient_required
def message_new():
    data, patient, user = _ctx()
    if request.method == "POST":
        try:
            if _limited(f"me-msg:{user['id']}", 10, 60):
                raise ServiceError("رسائل كثيرة. حاول لاحقاً.")
            thread = messaging.start_thread(store(), patient["id"], request.form.get("provider_id") or None,
                                            request.form.get("subject", ""), request.form.get("body", ""), user)
            flash("تم إرسال رسالتك.", "success")
            return redirect(url_for("me.message_thread", thread_id=thread["id"]))
        except ServiceError as exc:
            _err(exc)
    return render_template("me_message_new.html", doctors=_doctors(data), chosen=request.args.get("to", ""))


@me.route("/messages/<thread_id>", methods=["GET", "POST"])
@patient_required
def message_thread(thread_id):
    data, patient, user = _ctx()
    thread = next((t for t in data["message_threads"] if t["id"] == thread_id and t["patient_id"] == patient["id"]), None)
    if thread is None:
        abort(404)
    if request.method == "POST":
        try:
            if _limited(f"me-msg:{user['id']}", 30, 60):
                raise ServiceError("رسائل كثيرة. حاول لاحقاً.")
            messaging.patient_reply(store(), thread_id, patient["id"], request.form.get("body", ""), user)
            return redirect(url_for("me.message_thread", thread_id=thread_id))
        except ServiceError as exc:
            _err(exc)
    messaging.mark_read(store(), thread_id, "patient", patient_id=patient["id"])
    thread = next(t for t in store().read()["message_threads"] if t["id"] == thread_id)
    provider = next((p for p in data["provider_profiles"] if p["id"] == thread["provider_id"]), None)
    return render_template("me_message_thread.html", thread=thread, provider=provider)


# ------------------------------------------------------------ notifications
@me.route("/notifications", methods=["GET", "POST"])
@patient_required
def alerts():
    data, patient, user = _ctx()
    if request.method == "POST":
        notifications.mark_read(store(), patient["id"], request.form.get("id") or None)
        return redirect(url_for("me.alerts"))
    rows = sorted((n for n in data["notifications"] if n["patient_id"] == patient["id"] and n["channel"] == "app"),
                  key=lambda n: n["created_at"], reverse=True)[:60]
    return render_template("me_alerts.html", rows=rows)


# ------------------------------------------------------------------ payments
def _pay_mode():
    return site_settings.payments_config(store().read())[0]


@me.post("/invoices/<invoice_id>/pay")
@patient_required
def invoice_pay(invoice_id):
    data, patient, user = _ctx()
    mode = _pay_mode()
    try:
        if mode == "off":
            raise ServiceError("الدفع الإلكتروني غير مفعّل؛ يمكنك السداد في المنشأة.")
        if _limited(f"me-pay:{user['id']}", 20, 60):
            raise ServiceError("محاولات كثيرة. حاول لاحقاً.")
        session = payments.create_session(store(), patient["id"], invoice_id, mode)
    except ServiceError as exc:
        _err(exc)
        return redirect(url_for("me.invoices"))
    if mode == "hosted":
        from urllib.parse import urlencode
        base = site_settings.payments_config(data)[1]
        if not base.startswith("https://"):
            flash("بوابة الدفع غير مضبوطة. تواصل مع المنشأة.", "error")
            return redirect(url_for("me.invoices"))
        return redirect(f"{base}{'&' if '?' in base else '?'}" + urlencode(
            {"session": session["id"], "amount": f"{session['amount']:.2f}",
             "return": url_for("me.invoices", _external=True)}))
    return redirect(url_for("me.pay", session_id=session["id"]))


@me.route("/pay/<session_id>", methods=["GET", "POST"])
@patient_required
def pay(session_id):
    """Built-in simulated checkout (PAYMENTS_MODE=sandbox). Never moves real money."""
    data, patient, user = _ctx()
    session = next((s for s in data["payment_sessions"] if s["id"] == session_id and s["patient_id"] == patient["id"]
                    and s["provider"] == "sandbox"), None)
    if session is None or _pay_mode() != "sandbox":
        abort(404)
    invoice = next(i for i in data["invoices"] if i["id"] == session["invoice_id"])
    if request.method == "POST":
        outcome = "paid" if request.form.get("result") == "paid" else "cancelled"
        try:
            payments.complete_session(store(), session_id, outcome, session["amount"], "sandbox", provider="sandbox")
            flash("تم الدفع بنجاح (تجريبي)." if outcome == "paid" else "تم إلغاء عملية الدفع.",
                  "success" if outcome == "paid" else "error")
        except ServiceError as exc:
            _err(exc)
        return redirect(url_for("me.invoices"))
    return render_template("me_pay.html", session=session, invoice=invoice)


# ------------------------------------------------------------------- export
@me.get("/export")
@patient_required
def export():
    """Everything the system holds about the signed-in patient, as one JSON file (data portability)."""
    from app.services.lab import build_report
    data, patient, user = _ctx()
    pid = patient["id"]
    own = lambda coll: [r for r in data[coll] if r.get("patient_id") == pid]  # noqa: E731
    orders = [o for o in data["orders"] if o["patient_id"] == pid and o["status"] in FINAL_ORDER]
    payload = {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "patient": {k: v for k, v in patient.items() if k != "org_id"},
        "medical_profile": medical.get_profile(data, pid),
        "vitals": own("vitals"), "appointments": own("appointments"),
        "visits": [{k: e.get(k) for k in ("number", "started_at", "chief_complaint", "diagnoses", "assessment", "plan")}
                   for e in own("encounters")],
        "prescriptions": own("prescriptions"),
        "lab_results": [{"order": o["number"], "date": (o.get("approved_at") or o["created_at"])[:10],
                         "rows": [{k: r[k] for k in ("test_name", "component_name", "value", "unit", "reference_range", "flag")}
                                  for r in build_report(data, o)["rows"]]} for o in orders],
        "invoices": own("invoices"), "pharmacy_requests": own("pharmacy_requests"),
        "messages": [{"subject": t["subject"], "messages": t["messages"]} for t in own("message_threads")],
    }
    return Response(json.dumps(payload, ensure_ascii=False, indent=2, default=str), mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=my-health-data.json"})
