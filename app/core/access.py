"""Authentication helpers, role -> permission matrix and module gating."""
from functools import wraps

from flask import current_app, flash, g, has_request_context, redirect, request, session, url_for

MODULES = {"lab": "المختبر", "clinic": "العيادة", "pharmacy": "الصيدلية"}

ROLE_LABELS = {
    "admin": "مدير النظام",
    "receptionist": "موظف استقبال",
    "technician": "فني مختبر",
    "reviewer": "مراجع نتائج",
    "lab_specialist": "أخصائي مختبر",
    "doctor": "طبيب",
    "nurse": "ممرض/ة",
    "pharmacist": "صيدلي",
    "pharmacy_assistant": "مساعد صيدلي",
    "patient": "مريض",
}
ASSIGNABLE_ROLES = tuple(r for r in ROLE_LABELS if r != "patient")

# Roles a person may pick when registering themselves (admin approval required).
SELF_SIGNUP_KINDS = {
    "doctor": ("doctor", "طبيب"),
    "pharmacist": ("pharmacist", "صيدلي"),
    "lab_specialist": ("lab_specialist", "أخصائي مختبر"),
    "nurse": ("nurse", "ممرض/ة"),
}

PERMISSIONS = {
    "admin": {"*"},
    "patient": {"portal.patient"},
    "receptionist": {
        "patients.read", "patients.write", "medical.read", "appointments.manage",
        "billing.read", "billing.manage", "lab.catalog.view", "lab.catalog.edit", "lab.orders",
        "lab.report", "clinic.view", "messages.handle",
    },
    "technician": {"patients.read", "lab.process", "lab.inventory", "lab.report"},
    "reviewer": {"patients.read", "lab.catalog.view", "lab.catalog.approve",
                 "lab.approve", "lab.report"},
    "lab_specialist": {
        "patients.read", "patients.write", "lab.catalog.view", "lab.catalog.approve", "lab.catalog.edit",
        "lab.orders", "lab.process", "lab.approve", "lab.inventory", "lab.report",
        "appointments.own", "billing.read", "billing.manage", "profile.own",
    },
    "doctor": {
        "patients.read", "patients.write", "medical.read", "medical.write",
        "appointments.own", "clinic.encounters", "clinic.prescribe",
        "clinic.view", "lab.orders", "lab.report", "profile.own",
        "billing.read", "messages.handle",
    },
    "nurse": {
        "patients.read", "medical.read", "medical.write", "clinic.view",
        "appointments.own", "profile.own", "messages.handle",
    },
    "pharmacist": {
        "patients.read", "patients.write", "medical.read",
        "pharmacy.catalog", "pharmacy.stock", "pharmacy.sell", "pharmacy.dispense",
        "billing.read", "billing.manage", "profile.own",
    },
    "pharmacy_assistant": {
        "patients.read", "pharmacy.sell", "pharmacy.stock", "billing.read",
    },
}


class NoTenant(RuntimeError):
    pass


def tenants():
    return current_app.extensions["tenants"]


def store():
    """The current tenant's store. Bound per request (URL slug / session / API token) or per CLI call."""
    bound = g.get("tenant_store")
    if bound is not None:
        return bound
    sole = tenants().sole()
    if sole is not None:
        return tenants().store_for(sole)
    raise NoTenant("no tenant selected")


def current_tenant():
    if g.get("tenant") is not None:
        return g.tenant
    return tenants().sole()


def get_org(data):
    return data["organizations"][0] if data["organizations"] else None


def org_modules(data):
    """Modules enabled by the tenant admin AND allowed for the tenant by the platform."""
    org = get_org(data)
    enabled = set(org["modules"]) if org else set(MODULES)
    tenant = current_tenant()
    return enabled & set(tenant["modules"]) if tenant else enabled


def has_permission(user, permission):
    if not user:
        return False
    grants = PERMISSIONS.get(user["role"], set())
    return "*" in grants or permission in grants


def current_user():
    user_id = session.get("user_id")
    tenant = current_tenant()
    if not user_id or tenant is None:
        return None
    # A session must belong to this tenant. Sessions without a tenant id (created before multi-tenancy
    # was introduced) stay valid only while the deployment has a single tenant.
    if session.get("tid") != tenant["id"] and not (session.get("tid") is None and not g.get("multi_tenant")):
        return None
    return next(
        (u for u in store().read()["users"]
         if u["id"] == user_id and u["active"] and u.get("approval_status", "approved") == "approved"
         and u.get("session_version", 0) == session.get("sv", 0)),
        None,
    )


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            session.clear()
            flash("سجّل الدخول أولاً للمتابعة.", "error")
            return redirect(url_for("main.login"))
        if user.get("must_change_password") and request.endpoint != "main.change_password":
            return redirect(url_for("main.change_password"))
        return view(*args, **kwargs)
    return wrapped


def roles_required(*roles):
    def decorate(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if current_user()["role"] not in roles:
                flash("ليس لديك صلاحية لتنفيذ هذا الإجراء.", "error")
                return redirect(url_for("main.dashboard"))
            return view(*args, **kwargs)
        return wrapped
    return decorate


def permission_required(*permissions, module=None):
    """Allow if the user holds ANY listed permission and the org enabled ``module``."""
    def decorate(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            user = current_user()
            if module and module not in org_modules(store().read()):
                flash("هذه الوحدة غير مفعّلة لمؤسستك.", "error")
                return redirect(url_for("main.dashboard"))
            if not any(has_permission(user, p) for p in permissions):
                flash("ليس لديك صلاحية لتنفيذ هذا الإجراء.", "error")
                return redirect(url_for("main.dashboard"))
            return view(*args, **kwargs)
        return wrapped
    return decorate
