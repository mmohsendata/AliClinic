"""Cross-module pages: signup, provider profiles & directory, booking, patient 360, billing, admin."""
import io
import zipfile
from datetime import date, datetime, timedelta

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, send_file, url_for

from app.core.access import (MODULES, ROLE_LABELS, SELF_SIGNUP_KINDS, current_tenant, current_user, get_org,
                             has_permission, login_required, org_modules, permission_required, roles_required, store)
from app.core.common import ServiceError, audit
from app.core.sqlexport import check_integrity
from app.services import accounts, appointments, billing, integrations, medical
from app.services import patient_portal as pp
from app.services.appointments import KINDS as APPT_KINDS
from app.services.lab import create_patient
from app.web.reportview import render_report


def safe_local_redirect(target, fallback):
    """Only same-site relative paths; blocks open redirects (//evil.com, https://evil.com, backslash tricks)."""
    from urllib.parse import urlsplit
    if target:
        parts = urlsplit(target)
        if not parts.scheme and not parts.netloc and target.startswith("/") and not target.startswith(("//", "/\\")) and "\\" not in target:
            return target
        if parts.netloc == request.host and parts.scheme in ("http", "https") and "\\" not in target:
            return parts.path + ("?" + parts.query if parts.query else "")
    return fallback
from app.core.events import EVENTS

portal = Blueprint("portal", __name__)


def _flash_error(exc):
    flash(str(exc), "error")


# ------------------------------------------------------------ public pages
def _require_switch(name):
    """Public pages an admin can switch off in Settings > Portal."""
    from app.services import site_settings
    if not site_settings.get(store().read())[name]:
        abort(404)


@portal.route("/signup", methods=["GET", "POST"])
@portal.route("/o/<slug>/signup", methods=["GET", "POST"])
def signup(slug=None):
    _require_switch("provider_signup")
    if request.method == "POST":
        try:
            if request.form.get("website") or _limited(f"signup-ip:{request.remote_addr}", 10):
                raise ServiceError("تعذر إرسال الطلب. حاول لاحقاً.")
            accounts.register_provider(store(), request.form)
            flash("تم استلام طلبك. سيتم تفعيل حسابك بعد موافقة مدير المنشأة والتحقق من ترخيصك.", "success")
            return redirect(url_for("main.login"))
        except ServiceError as exc:
            _flash_error(exc)
    return render_template("signup.html", kinds=SELF_SIGNUP_KINDS)


def _limited(bucket, limit, minutes=60):
    from app.core.security import rate_limited
    return rate_limited(store(), bucket, limit, minutes)


@portal.route("/patient-signup", methods=["GET", "POST"])
@portal.route("/o/<slug>/patient-signup", methods=["GET", "POST"])
def patient_signup(slug=None):
    _require_switch("patient_signup")
    if request.method == "POST":
        try:
            if request.form.get("website") or _limited(f"psignup-ip:{request.remote_addr}", 8) \
                    or _limited(f"psignup-phone:{request.form.get('phone', '')}", 5, 24 * 60):
                raise ServiceError("تعذر إنشاء الحساب. حاول لاحقاً.")
            pp.register_patient(store(), request.form)
            flash("تم إنشاء حسابك. سجّل الدخول للمتابعة.", "success")
            return redirect(url_for("main.login"))
        except ServiceError as exc:
            _flash_error(exc)
    return render_template("patient_signup.html", mode=request.values.get("mode", "claim"))


@portal.get("/providers")
@portal.get("/o/<slug>/providers")
def directory(slug=None):
    _require_switch("show_directory")
    data = store().read()
    providers = accounts.public_directory(data, request.args.get("kind") or None, request.args.get("q", ""))
    return render_template("directory.html", providers=providers, kinds=SELF_SIGNUP_KINDS)


@portal.route("/providers/<provider_id>", methods=["GET", "POST"])
@portal.route("/o/<slug>/providers/<provider_id>", methods=["GET", "POST"])
def provider_page(provider_id, slug=None):
    data = store().read()
    profile = next((p for p in accounts.public_directory(data) if p["id"] == provider_id), None)
    if profile is None:
        flash("مقدم الخدمة غير متاح.", "error")
        return redirect(url_for("portal.directory"))
    if request.method == "POST":
        name, phone = request.form.get("name", "").strip(), request.form.get("phone", "").strip()
        try:
            if request.form.get("website"):  # honeypot: humans never fill this hidden field
                raise ServiceError("تعذر إرسال الطلب.")
            if _limited(f"book-ip:{request.remote_addr}", 10) or _limited(f"book-phone:{phone}", 5, 24 * 60):
                raise ServiceError("طلبات كثيرة. حاول لاحقاً أو تواصل مع المنشأة مباشرة.")
            if not name or not phone:
                raise ServiceError("الاسم ورقم الهاتف مطلوبان للحجز.")
            patient = next((p for p in data["patients"] if p["phone"] == phone), None) or create_patient(
                store(), {"name": name, "phone": phone}, {"id": None, "username": "public-booking"})
            appointments.book(store(), {"patient_id": patient["id"], "provider_id": provider_id,
                                        "start_at": request.form.get("start_at", ""), "kind": "clinic",
                                        "reason": request.form.get("reason", "")}, None, source="public")
            flash("تم إرسال طلب الحجز. ستتواصل معك المنشأة لتأكيده.", "success")
            return redirect(url_for("portal.provider_page", provider_id=provider_id))
        except ServiceError as exc:
            _flash_error(exc)
    days = []
    for offset in range(0, 7):
        day = date.today() + timedelta(days=offset)
        slots = appointments.available_slots(data, provider_id, day)
        if slots:
            days.append((day, slots))
    return render_template("provider_public.html", profile=profile, days=days)


# ---------------------------------------------------------- own profile
@portal.route("/profile", methods=["GET", "POST"])
@permission_required("profile.own")
def profile():
    user = current_user()
    prof = accounts.ensure_profile(store(), user)
    if request.method == "POST":
        try:
            accounts.update_profile(store(), prof["id"], request.form, user)
            flash("تم حفظ ملفك المهني.", "success")
            return redirect(url_for("portal.profile"))
        except ServiceError as exc:
            _flash_error(exc)
    prof = next(p for p in store().read()["provider_profiles"] if p["id"] == prof["id"])
    return render_template("profile.html", profile=prof, day_names=accounts.DAY_NAMES)


# ---------------------------------------------------------- appointments
@portal.route("/appointments", methods=["GET", "POST"])
@permission_required("appointments.manage", "appointments.own")
def appointments_page():
    user = current_user()
    manage = has_permission(user, "appointments.manage")
    data = store().read()
    own = next((p for p in data["provider_profiles"] if p["user_id"] == user["id"]), None)
    if request.method == "POST":
        form = request.form.to_dict()
        if not manage:
            form["provider_id"] = own["id"] if own else ""
        try:
            appointments.book(store(), form, user, source="staff")
            flash("تم تأكيد الحجز.", "success")
            return redirect(url_for("portal.appointments_page", day=form.get("start_at", "")[:10]))
        except ServiceError as exc:
            _flash_error(exc)
    try:
        day = date.fromisoformat(request.args.get("day", ""))
    except ValueError:
        day = date.today()
    rows = [a for a in data["appointments"] if a["start_at"].startswith(day.isoformat())
            and (manage or (own and a["provider_id"] == own["id"]))]
    providers = [p for p in data["provider_profiles"] if p["kind"] in {"doctor", "nurse"} or p["published"]]
    slots = {}
    chosen = request.args.get("provider_id") or (own["id"] if own else "")
    if chosen:
        try:
            slots = {s: s for s in appointments.available_slots(data, chosen, day)}
        except ServiceError:
            slots = {}
    return render_template("appointments.html", rows=sorted(rows, key=lambda a: a["start_at"]), day=day,
                           patients={p["id"]: p for p in data["patients"]}, all_patients=data["patients"],
                           providers={p["id"]: p for p in data["provider_profiles"]}, bookable=providers,
                           chosen=chosen, slots=list(slots), kinds=APPT_KINDS, manage=manage,
                           tests={t["id"]: t for t in data["tests"]})


@portal.post("/appointments/<appointment_id>/create-order")
@permission_required("lab.orders", module="lab")
def appointment_create_order(appointment_id):
    """Turn a patient's lab booking (requested tests) into a real lab order with samples and an invoice."""
    from app.services.lab import create_order
    data = store().read()
    appt = next((a for a in data["appointments"] if a["id"] == appointment_id), None)
    try:
        if appt is None or not appt.get("requested_tests"):
            raise ServiceError("لا توجد تحاليل مطلوبة في هذا الحجز.")
        if appt.get("order_id"):
            raise ServiceError("أُنشئ طلب المختبر لهذا الحجز بالفعل.")
        order = create_order(store(), appt["patient_id"], appt["requested_tests"], current_user(), source="patient-booking")
        store().update(lambda d: next(a for a in d["appointments"] if a["id"] == appointment_id).update(
            {"order_id": order["id"], "status": "confirmed" if appt["status"] == "requested" else appt["status"]}))
        flash(f"تم إنشاء طلب المختبر {order['number']}.", "success")
    except (ServiceError, StopIteration) as exc:
        _flash_error(exc if isinstance(exc, ServiceError) else ServiceError("تعذر إنشاء الطلب."))
    return redirect(safe_local_redirect(request.referrer, url_for("portal.appointments_page")))


@portal.post("/appointments/<appointment_id>/status")
@permission_required("appointments.manage", "appointments.own")
def appointment_status(appointment_id):
    try:
        appointments.set_status(store(), appointment_id, request.form.get("status", ""), current_user(),
                                request.form.get("reason", ""))
        flash("تم تحديث الموعد.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(safe_local_redirect(request.referrer, url_for("portal.appointments_page")))


# ------------------------------------------------------- patient 360 view
@portal.get("/patients/<patient_id>")
@permission_required("patients.read")
def patient_detail(patient_id):
    data = store().read()
    viewer = current_user()
    scopes = pp.staff_scopes(data, viewer, patient_id)
    if not scopes:
        flash("هذا المريض لم يمنحك صلاحية الاطلاع على سجله. اطلب منه مشاركته من بوابة المريض.", "error")
        return redirect(url_for("main.patients"))
    store().update(lambda d: audit(d, viewer, "patient.viewed", patient_id))
    try:
        summary = medical.patient_summary(data, patient_id)
    except ServiceError as exc:
        _flash_error(exc)
        return redirect(url_for("main.patients"))
    user = current_user()
    if not has_permission(user, "medical.read"):  # pharmacy/lab staff: identity + allergies only
        summary["vitals"], summary["encounters"] = [], []
    if "lab" not in org_modules(data) or not has_permission(user, "lab.report"):
        summary["lab_orders"] = []
    if "profile" not in scopes:
        summary["vitals"] = []
        summary["profile"] = {**summary["profile"], "allergies": [], "chronic_conditions": [], "current_medications": [],
                              "family_history": "", "notes": ""}
    if "visits" not in scopes:
        summary["encounters"], summary["prescriptions"] = [], []
    if "labs" not in scopes:
        summary["lab_orders"] = []
    portal_acct = pp.portal_user(data, patient_id)
    return render_template("patient_detail.html", providers={p["id"]: p for p in data["provider_profiles"]},
                           blood_types=medical.BLOOD_TYPES, can_edit=has_permission(user, "medical.write") and "profile" in scopes,
                           scopes=scopes, all_scopes=pp.ALL_SCOPES, portal_account=portal_acct,
                           can_manage_portal=has_permission(user, "patients.write") and user["role"] not in pp.CLINICAL_ROLES,
                           **summary)


@portal.post("/patients/<patient_id>/portal-account")
@permission_required("patients.write")
def patient_portal_account(patient_id):
    user = current_user()
    if user["role"] in pp.CLINICAL_ROLES:
        flash("إدارة حسابات المرضى متاحة لموظفي الاستقبال والإدارة.", "error")
        return redirect(url_for("portal.patient_detail", patient_id=patient_id))
    try:
        if request.form.get("action") == "reset":
            account, password = pp.reset_portal_password(store(), patient_id, user)
        else:
            account, password = pp.create_portal_account(store(), patient_id, user)
        flash(f"اسم المستخدم: {account['username']} — كلمة المرور المؤقتة: {password} — سلّمها للمريض الآن؛ لن تظهر مرة أخرى "
              "وسيُطلب منه تغييرها عند أول دخول.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("portal.patient_detail", patient_id=patient_id))


@portal.post("/patients/<patient_id>/medical")
@permission_required("medical.write")
def patient_medical(patient_id):
    if "profile" not in pp.staff_scopes(store().read(), current_user(), patient_id):
        flash("لا تملك صلاحية تعديل سجل هذا المريض.", "error")
        return redirect(url_for("main.patients"))
    try:
        medical.update_profile(store(), patient_id, request.form, current_user())
        flash("تم تحديث الملف الطبي.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("portal.patient_detail", patient_id=patient_id))


@portal.post("/patients/<patient_id>/vitals")
@permission_required("medical.write")
def patient_vitals(patient_id):
    if "profile" not in pp.staff_scopes(store().read(), current_user(), patient_id):
        flash("لا تملك صلاحية تسجيل قياسات لهذا المريض.", "error")
        return redirect(url_for("main.patients"))
    try:
        medical.record_vitals(store(), patient_id, request.form, current_user(),
                              request.form.get("encounter_id") or None)
        flash("تم تسجيل القياسات الحيوية.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(safe_local_redirect(request.form.get("next"), url_for("portal.patient_detail", patient_id=patient_id)))


# --------------------------------------------------------------- billing
@portal.get("/billing")
@permission_required("billing.read")
def billing_page():
    data = store().read()
    module = request.args.get("module") or None
    invoices = sorted((i for i in data["invoices"] if not module or i["module"] == module),
                      key=lambda i: i["created_at"], reverse=True)
    return render_template("billing.html", invoices=invoices, summary=billing.summary(data, module),
                           patients={p["id"]: p for p in data["patients"]}, methods=billing.METHODS, module=module)


@portal.post("/billing/<invoice_id>/pay")
@permission_required("billing.manage")
def invoice_pay(invoice_id):
    try:
        billing.record_payment(store(), invoice_id, request.form, current_user())
        flash("تم تسجيل الدفعة.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("portal.billing_page"))


@portal.get("/billing/<invoice_id>")
@permission_required("billing.read")
def invoice_print(invoice_id):
    data = store().read()
    invoice = next((i for i in data["invoices"] if i["id"] == invoice_id), None)
    if invoice is None:
        flash("الفاتورة غير موجودة.", "error")
        return redirect(url_for("portal.billing_page"))
    patient = next((p for p in data["patients"] if p["id"] == invoice["patient_id"]), None)
    return render_template("invoice.html", invoice=invoice, patient=patient,
                           payments=[p for p in data["payments"] if p["invoice_id"] == invoice_id])


# ----------------------------------------------------------------- admin
@portal.route("/admin/organization", methods=["GET", "POST"])
@roles_required("admin")
def organization():
    if request.method == "POST":
        try:
            accounts.update_org(store(), request.form, current_user())
            flash("تم حفظ بيانات المنشأة.", "success")
            return redirect(url_for("portal.organization"))
        except ServiceError as exc:
            _flash_error(exc)
    data = store().read()
    users = {u["id"]: u for u in data["users"]}
    return render_template("organization.html", org=get_org(data), modules=MODULES,
                           pending=[u for u in data["users"] if u.get("approval_status") == "pending"],
                           profiles=data["provider_profiles"], users=users, role_labels=ROLE_LABELS)


@portal.post("/admin/users/<user_id>/approval")
@roles_required("admin")
def user_approval(user_id):
    try:
        accounts.set_user_approval(store(), user_id, request.form.get("decision") == "approve", current_user())
        flash("تم تحديث حالة الحساب.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("portal.organization"))


@portal.post("/admin/users/<user_id>/reset-password")
@roles_required("admin")
def user_reset_password(user_id):
    try:
        temp = accounts.reset_password(store(), user_id, current_user())
        flash(f"كلمة المرور المؤقتة (تظهر مرة واحدة): {temp}", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("main.users"))


@portal.post("/admin/users/<user_id>/active")
@roles_required("admin")
def user_active(user_id):
    try:
        accounts.set_active(store(), user_id, request.form.get("active") == "1", current_user())
        flash("تم تحديث حالة الحساب.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("main.users"))


@portal.post("/admin/providers/<profile_id>/verify")
@roles_required("admin")
def provider_verify(profile_id):
    try:
        accounts.verify_provider(store(), profile_id, request.form.get("decision") == "verify", current_user())
        flash("تم تحديث حالة التحقق من الترخيص.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("portal.organization"))


@portal.route("/admin/integrations", methods=["GET", "POST"])
@roles_required("admin")
def integrations_page():
    from flask import current_app
    new_token = None
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action == "token":
                _, new_token = integrations.create_token(store(), request.form, current_user())
            elif action == "revoke":
                integrations.revoke_token(store(), request.form.get("id", ""), current_user())
                flash("تم إلغاء المفتاح.", "success")
            elif action == "webhook":
                integrations.create_subscription(store(), request.form, current_user(),
                                                 current_app.config.get("ALLOW_INSECURE_WEBHOOKS", False))
                flash("تمت إضافة نقطة استقبال الأحداث.", "success")
        except ServiceError as exc:
            _flash_error(exc)
    data = store().read()
    return render_template("integrations.html", tokens=data["api_tokens"], subs=data["webhook_subscriptions"],
                           queue={s: sum(1 for e in data["webhook_events"] if e["status"] == s)
                                  for s in ("pending", "delivered", "failed")},
                           scopes=integrations.SCOPES, events=EVENTS, new_token=new_token)


def _backup_dest():
    from flask import current_app
    from app.services import backup as svc
    return svc.LocalDestination(svc.backup_dir(current_app.extensions["tenants"]))


@portal.get("/admin/data")
@roles_required("admin")
def data_page():
    from flask import g
    from app.services import backup as svc
    dest = _backup_dest()
    return render_template("data_admin.html", problems=check_integrity(store().read()), dest_dir=str(dest.dir),
                           backups=svc.list_backups(dest, f"tenant-{g.tenant['slug']}"))


@portal.post("/admin/data/backup/save")
@roles_required("admin")
def data_backup_save():
    """Save an archive of this tenant to the server's local backup folder."""
    import os
    from flask import current_app, g
    from app.services import backup as svc
    passphrase = request.form.get("passphrase", "") or os.environ.get("BACKUP_PASSPHRASE") or None
    if passphrase is not None and len(passphrase) < 12:
        flash("كلمة سر النسخة 12 حرفاً على الأقل.", "error")
        return redirect(url_for("portal.data_page"))
    written = svc.run_scheduled(current_app.extensions["tenants"], _backup_dest(), passphrase,
                                int(os.environ.get("BACKUP_KEEP", "14")), only_tenant_id=g.tenant["id"], include_platform=False)
    actor = current_user()
    store().update(lambda d: audit(d, actor, "backup.saved_local", written[0]))
    flash(f"تم حفظ النسخة على قرص الخادم: {written[0]}" + ("" if passphrase else " (غير مشفّرة)"), "success")
    return redirect(url_for("portal.data_page"))


@portal.post("/admin/data/seed-startup")
@roles_required("admin")
def data_seed_startup():
    """Load the starter lab catalogue / lab supplies / pharmacy formulary (idempotent, price 0, ranges unapproved)."""
    from app.services import startup_data
    actor = current_user()
    modules = [m for m in request.form.getlist("modules") if m in ("lab", "pharmacy") and m in org_modules(store().read())]
    if not modules:
        flash("اختر وحدة مفعّلة واحدة على الأقل (المختبر أو الصيدلية).", "error")
        return redirect(url_for("portal.data_page"))
    approve = request.form.get("approve_lab") == "yes"
    result = startup_data.seed_startup(store(), actor, modules, approve_lab=approve)
    flash("تمت إضافة البيانات الأولية: " + "، ".join(f"{k}={v}" for k, v in result.items() if k in ("tests", "supplies", "drugs")), "success")
    if result["unapproved_tests"]:
        flash(f"{result['unapproved_tests']} تحليلاً بانتظار مراجعة النطاقات المرجعية واعتمادها من الكتالوج قبل استخدامها.", "info")
    if result["unpriced_tests"] or result["unpriced_drugs"]:
        flash(f"أسعار تنتظر التحديد: تحاليل={result['unpriced_tests']}، أدوية={result['unpriced_drugs']}.", "info")
    return redirect(url_for("portal.data_page"))


@portal.get("/admin/data/backups/<name>")
@roles_required("admin")
def data_backup_file(name):
    from flask import g
    from app.services import backup as svc
    try:
        path = svc.safe_backup_path(_backup_dest(), f"tenant-{g.tenant['slug']}", name)
    except ServiceError:
        abort(404)
    return send_file(path, as_attachment=True, download_name=name)


@portal.post("/admin/data/backups/<name>/verify")
@roles_required("admin")
def data_backup_verify(name):
    import os
    from flask import g
    from app.services import backup as svc
    try:
        path = svc.safe_backup_path(_backup_dest(), f"tenant-{g.tenant['slug']}", name)
        report = svc.verify_archive(path.read_bytes(), request.form.get("passphrase") or os.environ.get("BACKUP_PASSPHRASE") or None)
        flash("✔ النسخة سليمة ويمكن استعادتها." if report["ok"] else "✘ مشاكل: " + "؛ ".join(report["problems"][:3]),
              "success" if report["ok"] else "error")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("portal.data_page"))


@portal.post("/admin/data/backup")
@roles_required("admin")
def data_backup():
    """Download this tenant's backup; encrypted (AES-256-GCM) when a passphrase is supplied."""
    from flask import current_app, g
    from app.services import backup as backup_svc
    passphrase = request.form.get("passphrase", "") or None
    if passphrase is not None and len(passphrase) < 12:
        flash("كلمة سر النسخة 12 حرفاً على الأقل.", "error")
        return redirect(url_for("portal.data_page"))
    blob = backup_svc.make_archive(current_app.extensions["tenants"], g.tenant["id"], passphrase)
    actor = current_user()
    store().update(lambda d: audit(d, actor, "backup.downloaded", "encrypted" if passphrase else "plain"))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return send_file(io.BytesIO(blob), mimetype="application/octet-stream", as_attachment=True,
                     download_name=f"absher-{g.tenant['slug']}-{stamp}.zip" + (".enc" if passphrase else ""))


# ------------------------------------------------- shared lab report links
@portal.post("/orders/<order_id>/share")
@permission_required("lab.report", module="lab")
def share_create(order_id):
    from app.services import sharing
    try:
        token = sharing.create_share(store(), order_id, current_user())
        flash(f"رابط المريض (يظهر مرة واحدة، صالح 14 يوماً): {url_for('portal.shared_report', token=token, _external=True)} — "
              "يُطلب من المريض آخر 4 أرقام من هاتفه أو تاريخ ميلاده.", "success")
    except ServiceError as exc:
        _flash_error(exc)
    return redirect(url_for("main.orders"))


@portal.post("/orders/<order_id>/share/revoke")
@permission_required("lab.report", module="lab")
def share_revoke(order_id):
    from app.services import sharing
    sharing.revoke_shares(store(), order_id, current_user())
    flash("تم إلغاء روابط المشاركة لهذا الطلب.", "success")
    return redirect(url_for("main.orders"))


@portal.route("/r/<token>", methods=["GET", "POST"])
@portal.route("/o/<slug>/r/<token>", methods=["GET", "POST"])
def shared_report(token, slug=None):
    from app.services import sharing
    from app.services.lab import build_report
    if request.method == "POST":
        try:
            order_id = sharing.open_share(store(), token, request.form.get("proof", ""))
        except ServiceError as exc:
            flash(str(exc), "error")
            return render_template("shared_report_gate.html"), 403
        data = store().read()
        order = next(o for o in data["orders"] if o["id"] == order_id)
        return render_report(data, order)
    return render_template("shared_report_gate.html")


# --------------------------------------------------- reports & audit trail
@portal.get("/reports")
@roles_required("admin")
def reports_page():
    from app.services import reports
    days = request.args.get("days", "30")
    days = int(days) if days in {"7", "30", "90", "365"} else 30
    return render_template("reports.html", r=reports.overview(store().read(), days), exports=reports.EXPORTS)


@portal.get("/reports/export/<name>.csv")
@roles_required("admin")
def report_export(name):
    from app.services import reports
    if name not in reports.EXPORTS:
        flash("التصدير غير معروف.", "error")
        return redirect(url_for("portal.reports_page"))
    actor = current_user()
    store().update(lambda d: audit(d, actor, f"export.{name}", name))
    return Response(reports.to_csv(store().read(), name), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=absher-{name}.csv"})


@portal.get("/admin/audit")
@roles_required("admin")
def audit_page():
    data = store().read()
    action, record = request.args.get("action", "").strip(), request.args.get("record", "").strip()
    rows = [a for a in reversed(data["audit_logs"]) if (not action or action in a["action"]) and (not record or record == a["record_id"])]
    return render_template("audit.html", rows=rows[:200], total=len(rows))


# ------------------------------------------------ connectors / import / calendar
SETTINGS_TABS = {"branding": "الهوية والألوان", "portal": "البوابة والتسجيل", "payments": "الدفع الإلكتروني",
                 "email": "البريد الإلكتروني", "messages": "الرسائل (SMS / واتساب)"}


@portal.route("/admin/settings", methods=["GET", "POST"])
@roles_required("admin")
def settings_page():
    from app.services import notifications, site_settings
    tab = request.values.get("tab", "branding")
    if tab == "messages":
        return redirect(url_for("portal.connectors_page"))
    if tab not in SETTINGS_TABS:
        tab = "branding"
    if request.method == "POST":
        try:
            action = request.form.get("action", "")
            if action == "branding":
                site_settings.save_branding(store(), request.form, request.files, current_user())
            elif action == "portal":
                site_settings.save_portal(store(), request.form, current_user())
            elif action == "payments":
                site_settings.save_payments(store(), request.form, current_user())
            elif action == "email":
                site_settings.save_email(store(), request.form, current_user())
            elif action == "email_test":
                cfg = site_settings.smtp_config(store().read())
                if cfg is None:
                    raise ServiceError("لم يتم ضبط البريد بعد.")
                notifications.smtp_sender(cfg)(request.form.get("to", "").strip(), "رسالة تجريبية\nتم ضبط البريد بنجاح.", "email")
                flash("تم إرسال الرسالة التجريبية.", "success")
                return redirect(url_for("portal.settings_page", tab="email"))
            else:
                raise ServiceError("إجراء غير معروف.")
            flash("تم حفظ الإعدادات.", "success")
        except (ServiceError, OSError, RuntimeError) as exc:
            _flash_error(exc) if isinstance(exc, ServiceError) else flash(f"تعذر التنفيذ: {exc}", "error")
        return redirect(url_for("portal.settings_page", tab=request.form.get("action") if request.form.get("action") in SETTINGS_TABS else tab))
    data = store().read()
    settings = site_settings.get(data)
    mode, url, secret = site_settings.payments_config(data)
    return render_template("settings.html", tab=tab, tabs=SETTINGS_TABS, s=settings, ss=site_settings,
                           eff_mode=mode, has_secret=bool(secret), smtp=site_settings.smtp_config(data),
                           webhook=url_for("api.payments_webhook", _external=True),
                           tenant_slug=(current_tenant() or {}).get("slug", "default"))


@portal.route("/admin/connectors", methods=["GET", "POST"])
@roles_required("admin")
def connectors_page():
    from app.services import connectors, notifications
    if request.method == "POST":
        try:
            if request.form.get("action") == "test":
                sender = connectors.sender_for(store())
                if sender is None:
                    raise ServiceError("لم يتم ضبط مزود بعد.")
                sender(request.form.get("to", ""), "رسالة تجريبية من Absher", "sms")
                flash("تم إرسال الرسالة التجريبية.", "success")
            else:
                connectors.save_settings(store(), request.form, current_user())
                flash("تم حفظ إعدادات الإشعارات.", "success")
        except (ServiceError, OSError, RuntimeError) as exc:
            flash(f"تعذر التنفيذ: {exc}", "error")
        return redirect(url_for("portal.connectors_page"))
    data = store().read()
    settings = data["integration_settings"]
    queue = {s_: sum(1 for n in data["notifications"] if n["status"] == s_) for s_ in ("pending", "sent", "failed")}
    return render_template("connectors.html", settings=settings, providers=connectors.PROVIDERS, queue=queue)


@portal.route("/admin/import", methods=["GET", "POST"])
@roles_required("admin")
def import_page():
    from app.services import importer
    result = None
    if request.method == "POST":
        upload = request.files.get("file")
        try:
            if upload is None or not upload.filename:
                raise ServiceError("اختر ملف CSV.")
            result = importer.import_csv(store(), request.form.get("kind", ""), upload.read(importer.MAX_BYTES + 1),
                                         current_user(), dry_run=request.form.get("mode") != "import")
            flash(("معاينة فقط: لم يتم حفظ شيء." if result["dry_run"] else "تم الاستيراد.")
                  + f" ناجح {result['imported']} من {result['total']}.", "success" if not result["errors"] else "error")
        except ServiceError as exc:
            flash(str(exc), "error")
    return render_template("import.html", result=result, kinds=importer.TEMPLATES)


@portal.get("/admin/import/template/<kind>.csv")
@roles_required("admin")
def import_template(kind):
    from app.services import importer
    if kind not in importer.TEMPLATES:
        abort(404)
    return Response(importer.template_csv(kind), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=template-{kind}.csv"})


@portal.post("/profile/calendar")
@permission_required("profile.own")
def calendar_rotate():
    from app.services import calendar_feed
    user = current_user()
    prof = accounts.ensure_profile(store(), user)
    token = calendar_feed.rotate_token(store(), prof["id"], user)
    flash("رابط التقويم (يظهر مرة واحدة، أضفه كـ «اشتراك تقويم» في Google/Apple/Outlook): "
          + url_for("portal.calendar_feed", token=token, _external=True) + " — أي شخص يملك الرابط يرى جدولك؛ أعد إنشاءه لإلغاء القديم.", "success")
    return redirect(url_for("portal.profile"))


@portal.get("/calendar/<token>.ics")
@portal.get("/o/<slug>/calendar/<token>.ics")
def calendar_feed(token, slug=None):
    from app.services import calendar_feed as feed
    data = store().read()
    body = feed.build_ics(data, token, (get_org(data) or {}).get("name", ""))
    if body is None:
        abort(404)
    return Response(body, mimetype="text/calendar", headers={"Cache-Control": "private, max-age=300"})
