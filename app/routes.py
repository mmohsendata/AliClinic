from functools import wraps
from datetime import datetime
from uuid import uuid4

import click
from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from app.core.access import (
    NoTenant,
    ASSIGNABLE_ROLES,
    MODULES,
    ROLE_LABELS,
    current_user,
    get_org,
    has_permission,
    login_required,
    org_modules,
    permission_required,
    roles_required,
    store,
)
from app.core.clitools import tenant_scoped
from app.core.common import ServiceError, audit
from app.core.security import clear_failures, lockout_remaining, record_failure, verify_totp
from app.services.accounts import create_user
from app.services.attendance import (
    WEEKDAYS,
    calculate_monthly_payroll,
    close_expired_sessions,
    configure_attendance_settings,
    configure_employee,
    disable_employee_attendance,
    end_attendance,
    record_attendance_activity,
    review_excuse,
    start_attendance,
    submit_excuse,
)
from app.services.lab import (
    build_report,
    LabError,
    approve_order,
    approve_predefined_template,
    create_inventory_item,
    create_order,
    create_patient,
    create_test,
    enter_result,
    get_predefined_templates,
    now_iso,
    record_inventory_purchase,
    remove_test_inventory_recipe,
    set_test_inventory_recipe,
    update_sample,
    update_test_template,
)

bp = Blueprint("main", __name__)

from app.services import site_settings
from app.services import records as _records
from app.services import report_comment
from app.services import patient_portal
from app.services import messaging
from app.web.reportview import render_report


@bp.app_context_processor
def inject_user():
    from flask import current_app, g
    manager = current_app.extensions["tenants"]
    try:
        active_user = current_user()
        data = store().read()
    except NoTenant:  # multi-tenant login page before an organization is chosen
        return {"user": None, "role_labels": ROLE_LABELS, "module_labels": MODULES, "active_modules": set(),
                "can": lambda permission: False, "rec_can": lambda *a, **k: False, "org": None, "demo_mode": False, "attendance_enabled": False,
                "multi_tenant": True, "tenant": None, "brand": site_settings.brand({"organizations": [], "site_settings": {}})}
    return {
        "multi_tenant": g.get("multi_tenant", False),
        "tenant": g.get("tenant"),
        "user": active_user,
        "role_labels": ROLE_LABELS,
        "module_labels": MODULES,
        "active_modules": org_modules(data),
        "can": lambda permission: has_permission(active_user, permission),
        "msg_unread": lambda: messaging.staff_unread(data, active_user) if active_user and active_user["role"] != "patient" else 0,
        "rec_can": lambda coll, action, record=None: _records.can(active_user, coll, action, org_modules(data), record, data),
        "org": get_org(data),
        "brand": site_settings.brand(data),
        "demo_mode": data.get("demo_seeded", False),
        "attendance_enabled": bool(
            active_user
            and (
                active_user["role"] == "admin"
                or any(
                    profile["user_id"] == active_user["id"] and profile.get("enabled")
                    for profile in data["attendance_profiles"]
                )
            )
        ),
    }


@bp.cli.command("create-admin")
@click.option("--username", prompt="اسم المستخدم")
@tenant_scoped
def create_admin(username):
    """Create the first active administrator; set a new password at first login."""
    from getpass import getpass
    from uuid import uuid4

    password = getpass("كلمة المرور الأولية (12 حرفاً على الأقل): ")
    if len(password) < 12:
        raise click.ClickException("يجب أن تتكون كلمة المرور من 12 حرفاً على الأقل.")

    def create(data):
        if any(user["role"] == "admin" and user["active"] for user in data["users"]):
            raise click.ClickException("يوجد مدير نظام نشط بالفعل.")
        data["users"].append(
            {
                "id": str(uuid4()),
                "username": username.strip(),
                "password_hash": generate_password_hash(password),
                "role": "admin",
                "active": True,
                "must_change_password": True,
            }
        )
    store().update(create)
    click.echo("تم إنشاء المدير. سجّل الدخول وغيّر كلمة المرور فوراً.")


@bp.cli.command("seed-demo")
@tenant_scoped
def seed_demo():
    """Add clearly marked fictional records to an otherwise empty data store."""
    data = store().read()
    collections = ("patients", "tests", "orders", "samples", "results")
    if data.get("demo_seeded") or any(data[key] for key in collections):
        raise click.ClickException(
            "بيانات التشغيل موجودة بالفعل؛ لم تتم إضافة بيانات تجريبية لتجنب خلطها."
        )
    actor = next(
        (user for user in data["users"] if user["active"] and user["role"] == "admin"),
        None,
    )
    if actor is None:
        raise click.ClickException("أنشئ حساب مدير نشطاً أولاً.")

    demo_patients = [
        create_patient(
            store(),
            {"name": "مريض تجريبي ١", "english_name": "Demo Patient One", "phone": "01000000001", "gender": "ذكر"},
            actor,
        ),
        create_patient(
            store(),
            {"name": "مريضة تجريبية ٢", "english_name": "Demo Patient Two", "phone": "01000000002", "gender": "أنثى"},
            actor,
        ),
        create_patient(
            store(),
            {"name": "مريض تجريبي ٣", "english_name": "Demo Patient Three", "phone": "01000000003", "gender": "غير محدد"},
            actor,
        ),
    ]
    demo_tests = [
        create_test(store(), {"name": "CBC — صورة دم كاملة (تجريبي)", "code": "DEMO-CBC", "price": "250", "sample_type": "دم كامل"}, actor),
        create_test(store(), {"name": "سكر صائم (تجريبي)", "code": "DEMO-GLU", "price": "100", "sample_type": "مصل الدم"}, actor),
        create_test(store(), {"name": "HbA1c (تجريبي)", "code": "DEMO-A1C", "price": "300", "sample_type": "دم كامل"}, actor),
        create_test(store(), {"name": "تحليل بول كامل (تجريبي)", "code": "DEMO-UA", "price": "150", "sample_type": "بول"}, actor),
    ]
    approved_order = create_order(
        store(), demo_patients[0]["id"], [demo_tests[0]["id"], demo_tests[1]["id"]], actor
    )
    for sample in store().read()["samples"]:
        if sample["order_id"] == approved_order["id"]:
            update_sample(store(), sample["id"], "مستلمة", actor)
    for item in approved_order["test_items"]:
        enter_result(
            store(), approved_order["id"], item["test_id"],
            "نتيجة تجريبية — غير صالحة للتشخيص", actor,
        )
    approve_order(store(), approved_order["id"], actor)

    pending_order = create_order(
        store(), demo_patients[1]["id"], [demo_tests[2]["id"], demo_tests[3]["id"]], actor
    )

    def mark_demo(records):
        for collection in collections:
            for record in records[collection]:
                record["is_demo"] = True
        records["demo_seeded"] = True
        records["demo_seeded_at"] = now_iso()

    store().update(mark_demo)
    click.echo(
        f"Demo records added: {len(demo_patients)} patients, {len(demo_tests)} tests, "
        f"2 orders ({approved_order['number']}, {pending_order['number']})."
    )


def _complete_login(user):
    from flask import g
    session.clear()
    session["user_id"] = user["id"]
    session["tid"] = g.tenant["id"]
    session["sv"] = user.get("session_version", 0)
    session.permanent = True
    start_attendance(store(), user["id"])
    store().update(lambda d: audit(d, user, "auth.login", user["id"]))
    if user.get("must_change_password"):
        return redirect(url_for("main.change_password"))
    return redirect(url_for("me.home" if user["role"] == "patient" else "main.dashboard"))


@bp.get("/login")
@bp.post("/login")
@bp.get("/o/<slug>/login")
@bp.post("/o/<slug>/login")
def login(slug=None):
    from flask import g
    if g.get("tenant") is None:
        if request.method == "POST":
            flash("أدخل رمز المنشأة الصحيح.", "error")
        return render_template("login.html"), (200 if request.method == "GET" else 400)
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        ip = request.remote_addr or "?"
        data = store().read()
        username_key = f"{g.tenant['slug']}/{username}"
        wait = lockout_remaining(data, username_key, ip)
        if wait:
            flash(f"محاولات كثيرة فاشلة. حاول بعد {wait // 60 + 1} دقيقة.", "error")
            return render_template("login.html"), 429
        user = next((item for item in data["users"] if item["username"] == username and item["active"]), None)
        if user and check_password_hash(user["password_hash"], password):
            status = user.get("approval_status", "approved")
            if status != "approved":
                flash("حسابك بانتظار موافقة مدير المنشأة." if status == "pending" else "تم رفض طلب حسابك.", "error")
                return render_template("login.html")
            clear_failures(store(), username_key, ip)
            if user.get("mfa_enabled"):
                session.clear()
                session["pending_mfa"] = user["id"]
                session["pending_tid"] = g.tenant["id"]
                return redirect(url_for("main.login_mfa"))
            return _complete_login(user)
        record_failure(store(), username_key, ip)
        flash("اسم المستخدم أو كلمة المرور غير صحيحة.", "error")
    return render_template("login.html")


@bp.get("/login/mfa")
@bp.post("/login/mfa")
def login_mfa():
    user_id = session.get("pending_mfa")
    user = next((u for u in store().read()["users"] if u["id"] == user_id and u["active"]), None)
    if user is None:
        return redirect(url_for("main.login"))
    if request.method == "POST":
        ip = request.remote_addr or "?"
        wait = lockout_remaining(store().read(), f"mfa-{user['username']}", ip)
        if wait:
            flash("محاولات كثيرة. حاول لاحقاً.", "error")
            return render_template("login_mfa.html"), 429
        step = verify_totp(user["mfa_secret"], request.form.get("code", ""), user.get("mfa_last_step", 0))
        if step:
            store().update(lambda d: next(u for u in d["users"] if u["id"] == user["id"]).update(mfa_last_step=step))
            return _complete_login(user)
        record_failure(store(), f"mfa-{user['username']}", ip)
        flash("رمز التحقق غير صحيح.", "error")
    return render_template("login_mfa.html")


@bp.post("/logout")
@login_required
def logout():
    end_attendance(store(), current_user()["id"])
    session.clear()
    return redirect(url_for("main.login"))


@bp.get("/account/password")
@bp.post("/account/password")
@login_required
def change_password():
    user = current_user()
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if len(password) < 12:
            flash("يجب أن تتكون كلمة المرور من 12 حرفاً على الأقل.", "error")
        elif password != confirm:
            flash("كلمتا المرور غير متطابقتين.", "error")
        else:
            def update(data):
                target = next(item for item in data["users"] if item["id"] == user["id"])
                target["password_hash"] = generate_password_hash(password)
                target["must_change_password"] = False
                target["session_version"] = target.get("session_version", 0) + 1
                session["sv"] = target["session_version"]  # keep this session, revoke all others
                audit(data, user, "auth.password_changed", user["id"])
            store().update(update)
            flash("تم تحديث كلمة المرور.", "success")
            return redirect(url_for("main.dashboard"))
    return render_template("change_password.html")


@bp.get("/dashboard")
@login_required
def dashboard():
    from datetime import date as _date

    from app.services import billing as billing_svc
    from app.services import pharmacy as pharmacy_svc

    data = store().read()
    today = _date.today().isoformat()
    return render_template(
        "dashboard.html",
        patients=len(data["patients"]),
        tests=len(data["tests"]),
        orders=len(data["orders"]),
        pending=sum(1 for order in data["orders"] if order["status"] == "بانتظار المراجعة"),
        revenue=sum(order["paid"] for order in data["orders"]),
        recent_orders=sorted(data["orders"], key=lambda item: item["created_at"], reverse=True)[:6],
        today_appointments=sum(1 for a in data["appointments"] if a["start_at"].startswith(today)
                               and a["status"] in {"requested", "confirmed", "checked_in"}),
        open_encounters=sum(1 for e in data["encounters"] if e["status"] == "open"),
        pharmacy_alerts=pharmacy_svc.alerts(data),
        money=billing_svc.summary(data),
    )


@bp.get("/users")
@bp.post("/users")
@roles_required("admin")
def users():
    if request.method == "POST":
        try:
            create_user(store(), request.form, current_user())
            flash("تم إنشاء المستخدم. سيُطلب منه تغيير كلمة المرور عند أول دخول.", "success")
            return redirect(url_for("main.users"))
        except ServiceError as exc:
            flash(str(exc), "error")
    data = store().read()
    return render_template("users.html", users=data["users"], assignable_roles=ASSIGNABLE_ROLES)


@bp.get("/patients")
@bp.post("/patients")
@permission_required("patients.read")
def patients():
    if request.method == "POST":
        if not has_permission(current_user(), "patients.write"):
            flash("ليس لديك صلاحية لتسجيل المرضى.", "error")
            return redirect(url_for("main.patients"))
        try:
            create_patient(store(), request.form, current_user())
            flash("تم تسجيل المريض بنجاح.", "success")
            return redirect(url_for("main.patients"))
        except LabError as exc:
            flash(str(exc), "error")
    data = store().read()
    query = request.args.get("q", "").strip().casefold()
    viewer = current_user()
    records = [
        item for item in data["patients"]
        if (viewer["role"] not in patient_portal.CLINICAL_ROLES or patient_portal.staff_scopes(data, viewer, item["id"]))
        and (not query or query in item["name"].casefold() or query in item["phone"].casefold()
        or query in item["medical_record_number"].casefold())
    ]
    return render_template("patients.html", patients=records)


@bp.get("/catalog")
@permission_required("lab.catalog.view", module="lab")
def catalog():
    data = store().read()
    existing_codes = {test["code"] for test in data["tests"]}
    predefined_templates = [
        {**template, "already_added": template["code"] in existing_codes}
        for template in get_predefined_templates()
    ]
    return render_template(
        "catalog.html", tests=data["tests"], predefined_templates=predefined_templates
    )


@bp.post("/catalog")
@permission_required("lab.catalog.edit", module="lab")
def catalog_create():
    try:
        create_test(store(), request.form, current_user())
        flash("تمت إضافة التحليل.", "success")
    except LabError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.catalog"))


@bp.post("/catalog/<test_id>/template")
@permission_required("lab.catalog.approve", module="lab")
def catalog_template(test_id):
    try:
        test = update_test_template(store(), test_id, request.form, current_user())
        if test["template_approved"]:
            flash("تم حفظ قالب النتائج واعتماده للطلبات.", "success")
        else:
            flash("تم حفظ القالب؛ ما زال بانتظار المراجعة والاعتماد.", "success")
    except LabError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.catalog"))


@bp.post("/catalog/predefined/<code>/approve")
@permission_required("lab.catalog.approve", module="lab")
def approve_catalog_template(code):
    try:
        test = approve_predefined_template(store(), code, request.form, current_user())
        flash(f"تمت مراجعة التحليل {test['name']} واعتماده في الكتالوج.", "success")
    except LabError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.catalog"))


@bp.get("/inventory")
@bp.post("/inventory")
@permission_required("lab.inventory", module="lab")
def inventory():
    if request.method == "POST":
        if current_user()["role"] != "admin":
            flash("تسجيل المشتريات وإعداد وصفات الاستخدام متاحان لمدير النظام فقط.", "error")
            return redirect(url_for("main.inventory"))
        action = request.form.get("action", "")
        try:
            if action == "add_item":
                create_inventory_item(store(), request.form, current_user())
                flash("تمت إضافة عنصر المخزون.", "success")
            elif action == "purchase":
                record_inventory_purchase(store(), request.form, current_user())
                flash("تم تسجيل عملية الشراء وإضافة الكمية إلى المخزون.", "success")
            elif action == "set_recipe":
                set_test_inventory_recipe(
                    store(), request.form.get("test_id", ""), request.form.get("item_id", ""),
                    request.form.get("quantity", ""), current_user(),
                )
                flash("تم حفظ كمية الاستخدام للتحليل.", "success")
            elif action == "remove_recipe":
                remove_test_inventory_recipe(
                    store(), request.form.get("test_id", ""), request.form.get("item_id", ""),
                    current_user(),
                )
                flash("تم حذف عنصر الاستخدام من وصفة التحليل.", "success")
            else:
                raise LabError("إجراء المخزون غير صالح.")
            return redirect(url_for("main.inventory"))
        except LabError as exc:
            flash(str(exc), "error")

    data = store().read()
    balances = {item["id"]: 0.0 for item in data["inventory_items"]}
    for transaction in data["inventory_transactions"]:
        if transaction["item_id"] in balances:
            delta = transaction["quantity"]
            balances[transaction["item_id"]] += (
                delta if transaction["transaction_type"] == "purchase" else -delta
            )
    items = [
        {
            **item,
            "balance": round(balances[item["id"]], 3),
            "low_stock": balances[item["id"]] <= item["reorder_level"],
        }
        for item in data["inventory_items"]
    ]
    tests = [
        {
            **test,
            "inventory_recipe": [
                {
                    **recipe,
                    "item_name": next(
                        (
                            item["name"]
                            for item in data["inventory_items"]
                            if item["id"] == recipe["item_id"]
                        ),
                        "عنصر غير متاح",
                    ),
                    "unit": next(
                        (
                            item["unit"]
                            for item in data["inventory_items"]
                            if item["id"] == recipe["item_id"]
                        ),
                        "",
                    ),
                }
                for recipe in test.get("inventory_recipe", [])
            ],
        }
        for test in data["tests"]
    ]
    return render_template(
        "inventory.html",
        items=items,
        tests=tests,
        transactions=sorted(
            data["inventory_transactions"], key=lambda item: item["at"], reverse=True
        )[:30],
    )


@bp.get("/attendance")
@bp.post("/attendance")
@login_required
def attendance():
    actor = current_user()
    data = store().read()
    profile = next(
        (
            item for item in data["attendance_profiles"]
            if item["user_id"] == actor["id"] and item.get("enabled")
        ),
        None,
    )
    if actor["role"] != "admin" and profile is None:
        flash("الحضور غير مفعل لهذا الحساب.", "error")
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        action = request.form.get("action", "")
        try:
            if actor["role"] == "admin":
                if action == "settings":
                    configure_attendance_settings(store(), request.form, actor)
                    flash("تم تحديث إعدادات الحضور.", "success")
                elif action == "configure_employee":
                    configure_employee(store(), request.form, actor)
                    flash("تم حفظ ملف الموظف وجدول الورديات.", "success")
                elif action == "disable_employee":
                    disable_employee_attendance(
                        store(), request.form.get("user_id", ""), actor
                    )
                    flash("تم إيقاف تتبع الحضور لهذا المستخدم.", "success")
                elif action in {"approve_excuse", "reject_excuse"}:
                    review_excuse(
                        store(),
                        request.form.get("excuse_id", ""),
                        "approved" if action == "approve_excuse" else "rejected",
                        actor,
                        request.form.get("review_note", ""),
                    )
                    flash("تمت مراجعة العذر.", "success")
                else:
                    raise LabError("إجراء الحضور غير صالح.")
            elif action == "submit_excuse":
                submit_excuse(store(), actor["id"], request.form)
                flash("تم إرسال العذر إلى المدير للمراجعة.", "success")
            else:
                raise LabError("إجراء الحضور غير صالح.")
            return redirect(url_for("main.attendance"))
        except LabError as exc:
            flash(str(exc), "error")

    data = store().read()
    current_time = datetime.now().astimezone()
    try:
        year = int(request.args.get("year", current_time.year))
        month = int(request.args.get("month", current_time.month))
        payroll = calculate_monthly_payroll(store(), year, month)
    except (ValueError, LabError):
        flash("الفترة المحددة غير صالحة.", "error")
        year, month = current_time.year, current_time.month
        payroll = calculate_monthly_payroll(store(), year, month)
    data = store().read()
    users_by_id = {item["id"]: item for item in data["users"]}
    profiles = [
        {
            **item,
            "username": users_by_id.get(item["user_id"], {}).get("username", "—"),
            "role": users_by_id.get(item["user_id"], {}).get("role", "—"),
            "active": users_by_id.get(item["user_id"], {}).get("active", False),
            "schedule": next(
                (
                    schedule for schedule in reversed(data["attendance_schedules"])
                    if schedule["user_id"] == item["user_id"]
                ),
                None,
            ),
        }
        for item in data["attendance_profiles"]
    ]
    pending_excuses = [
        {
            **excuse,
            "username": users_by_id.get(excuse["user_id"], {}).get("username", "—"),
        }
        for excuse in data["attendance_excuses"]
        if excuse["status"] == "pending"
    ]
    monthly_sessions = [
        {
            **record,
            "username": users_by_id.get(record["user_id"], {}).get("username", "—"),
        }
        for record in data["attendance_sessions"]
        if datetime.fromisoformat(record["started_at"]).astimezone().year == year
        and datetime.fromisoformat(record["started_at"]).astimezone().month == month
    ]
    own_sessions = sorted(
        [
            item for item in data["attendance_sessions"]
            if item["user_id"] == actor["id"]
        ],
        key=lambda item: item["started_at"],
        reverse=True,
    )[:10]
    own_excuses = sorted(
        [
            item for item in data["attendance_excuses"]
            if item["user_id"] == actor["id"]
        ],
        key=lambda item: item["submitted_at"],
        reverse=True,
    )[:10]
    selected_payroll = next(
        (item for item in payroll if item["user"]["id"] == actor["id"]), None
    )
    return render_template(
        "attendance.html",
        settings=data["attendance_settings"],
        profiles=profiles,
        employees=[
            item for item in data["users"] if item["active"] and item["role"] != "admin"
        ],
        pending_excuses=pending_excuses,
        monthly_sessions=sorted(
            monthly_sessions, key=lambda item: item["started_at"], reverse=True
        ),
        own_sessions=own_sessions,
        own_excuses=own_excuses,
        payroll=payroll,
        selected_payroll=selected_payroll,
        year=year,
        month=month,
        weekdays=WEEKDAYS,
    )


@bp.post("/attendance/activity")
@login_required
def attendance_activity():
    record_attendance_activity(store(), current_user()["id"])
    return {"status": "ok"}, 200


@bp.get("/orders")
@bp.post("/orders")
@permission_required("lab.orders", module="lab")
def orders():
    if request.method == "POST":
        try:
            test_ids = request.form.getlist("test_ids")
            order = create_order(store(), request.form.get("patient_id", ""), test_ids, current_user())
            flash(f"تم إنشاء الطلب {order['number']} بقيمة {order['total']:.2f} ج.م.", "success")
            return redirect(url_for("main.orders"))
        except LabError as exc:
            flash(str(exc), "error")
    data = store().read()
    return render_template("orders.html", orders=sorted(data["orders"], key=lambda item: item["created_at"], reverse=True),
                           patients=data["patients"], tests=[item for item in data["tests"] if item["active"]],
                           samples=data["samples"], results=data["results"])


@bp.post("/samples/<sample_id>/status")
@permission_required("lab.process", module="lab")
def sample_status(sample_id):
    try:
        update_sample(
            store(), sample_id, request.form.get("status", ""), current_user(),
            request.form.get("reason", ""),
        )
        flash("تم تحديث حالة العينة.", "success")
    except LabError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.orders"))


@bp.post("/orders/<order_id>/results")
@permission_required("lab.process", module="lab")
def result_entry(order_id):
    try:
        enter_result(
            store(), order_id, request.form.get("test_id", ""), request.form.get("value", ""),
            current_user(), request.form.get("reason", ""),
            {
                key.removeprefix("value_"): value
                for key, value in request.form.items()
                if key.startswith("value_")
            },
        )
        flash("تم حفظ النتيجة كمسودة.", "success")
    except LabError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.orders"))


@bp.post("/orders/<order_id>/approve")
@permission_required("lab.approve", module="lab")
def result_approval(order_id):
    try:
        approve_order(store(), order_id, current_user())
        flash("تم اعتماد نتائج الطلب وقفلها.", "success")
    except LabError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.orders"))


@bp.get("/orders/<order_id>/report")
@permission_required("lab.report", module="lab")
def report(order_id):
    data = store().read()
    order = next((item for item in data["orders"] if item["id"] == order_id), None)
    if order is None:
        flash("الطلب غير موجود.", "error")
        return redirect(url_for("main.orders"))
    if order["status"] not in {"معتمد", "مكتمل"}:
        flash("لا يمكن عرض تقرير قبل اعتماد النتائج.", "error")
        return redirect(url_for("main.orders"))
    if "labs" not in patient_portal.staff_scopes(data, current_user(), order["patient_id"]):
        flash("هذا المريض لم يمنحك صلاحية الاطلاع على نتائجه.", "error")
        return redirect(url_for("main.dashboard"))
    can_edit = has_permission(current_user(), "lab.approve")
    if can_edit and "report_comment" not in order:
        report_comment.ensure_comment(store(), order_id, current_user(), build_report)
        data = store().read()
        order = next(item for item in data["orders"] if item["id"] == order_id)
    return render_report(data, order, can_edit=can_edit)


@bp.post("/orders/<order_id>/report/comment")
@permission_required("lab.approve", module="lab")
def report_comment_update(order_id):
    action = request.form.get("action", "save")
    try:
        if action == "regenerate":
            report_comment.regenerate_comment(store(), order_id, current_user(), build_report)
            flash("أُعيد توليد التعليق من النتائج الحالية.", "success")
        elif action in ("hide", "show"):
            report_comment.set_visible(store(), order_id, action == "show", current_user())
            flash("أُظهر التعليق في التقرير." if action == "show" else "أُخفي التعليق عن التقرير.", "success")
        else:
            report_comment.save_comment(store(), order_id, request.form.get("comment", ""),
                                        request.form.get("visible") == "yes", current_user())
            flash("تم حفظ التعليق.", "success")
    except ServiceError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.report", order_id=order_id))
