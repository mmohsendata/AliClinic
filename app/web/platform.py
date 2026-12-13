"""Platform console: provision and manage tenants. Separate login, never shares sessions with tenants."""
import io
import zipfile
from datetime import datetime
from functools import wraps

from flask import (Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from app.core.common import ServiceError, new_id, new_secret, now_iso
from app.core.security import (clear_failures, lockout_remaining, new_totp_secret, provisioning_uri, record_failure,
                               verify_totp)
from app.core.tenancy import TenantManager

platform = Blueprint("platform", __name__, url_prefix="/platform")


def manager() -> TenantManager:
    return current_app.extensions["tenants"]


def _audit(data, admin, action, record_id=""):
    data["platform_audit"].append({"id": new_id(), "actor_id": admin["id"] if admin else None,
                                   "actor_name": admin["username"] if admin else "system", "action": action,
                                   "record_id": record_id, "at": now_iso()})


def current_admin():
    admin_id = session.get("platform_admin")
    if not admin_id:
        return None
    return next((a for a in manager().platform.read()["platform_admins"]
                 if a["id"] == admin_id and a["active"] and a.get("session_version", 0) == session.get("platform_sv", 0)), None)


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        admin = current_admin()
        if admin is None:
            session.pop("platform_admin", None)
            return redirect(url_for("platform.login"))
        if admin.get("must_change_password") and request.endpoint != "platform.password":
            return redirect(url_for("platform.password"))
        return view(*args, **kwargs)
    return wrapped


def _begin(admin):
    session.clear()
    session["platform_admin"] = admin["id"]
    session["platform_sv"] = admin.get("session_version", 0)
    session.permanent = True
    manager().platform.update(lambda d: _audit(d, admin, "platform.login"))
    return redirect(url_for("platform.password" if admin["must_change_password"] else "platform.home"))


@platform.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username, ip = request.form.get("username", "").strip(), request.remote_addr or "?"
        data = manager().platform.read()
        if lockout_remaining(data, f"platform/{username}", ip):
            flash("محاولات كثيرة فاشلة. حاول لاحقاً.", "error")
            return render_template("platform_login.html"), 429
        admin = next((a for a in data["platform_admins"] if a["username"] == username and a["active"]), None)
        if admin and check_password_hash(admin["password_hash"], request.form.get("password", "")):
            clear_failures(manager().platform, f"platform/{username}", ip)
            if admin["mfa_enabled"]:
                session.clear()
                session["platform_pending"] = admin["id"]
                return redirect(url_for("platform.login_mfa"))
            return _begin(admin)
        record_failure(manager().platform, f"platform/{username}", ip)
        flash("بيانات الدخول غير صحيحة.", "error")
    return render_template("platform_login.html")


@platform.route("/login/mfa", methods=["GET", "POST"])
def login_mfa():
    admin = next((a for a in manager().platform.read()["platform_admins"] if a["id"] == session.get("platform_pending")), None)
    if admin is None:
        return redirect(url_for("platform.login"))
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if lockout_remaining(manager().platform.read(), f"platform-mfa/{admin['username']}", ip):
            flash("محاولات كثيرة.", "error")
            return render_template("login_mfa.html"), 429
        step = verify_totp(admin["mfa_secret"], request.form.get("code", ""), admin.get("mfa_last_step", 0))
        if step:
            manager().platform.update(lambda d: next(a for a in d["platform_admins"] if a["id"] == admin["id"]).update(mfa_last_step=step))
            return _begin(admin)
        record_failure(manager().platform, f"platform-mfa/{admin['username']}", ip)
        flash("الرمز غير صحيح.", "error")
    return render_template("login_mfa.html")


@platform.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("platform.login"))


@platform.route("/password", methods=["GET", "POST"])
@admin_required
def password():
    admin = current_admin()
    if request.method == "POST":
        new, confirm = request.form.get("password", ""), request.form.get("confirm_password", "")
        if len(new) < 14 or new != confirm:
            flash("كلمة المرور 14 حرفاً على الأقل ومتطابقة.", "error")
        else:
            def op(data):
                a = next(x for x in data["platform_admins"] if x["id"] == admin["id"])
                a.update(password_hash=generate_password_hash(new), must_change_password=False,
                         session_version=a.get("session_version", 0) + 1)
                session["platform_sv"] = a["session_version"]
                _audit(data, admin, "platform.password_changed")
            manager().platform.update(op)
            return redirect(url_for("platform.home"))
    return render_template("platform_password.html")


@platform.route("/security", methods=["GET", "POST"])
@admin_required
def security():
    admin = current_admin()
    if request.method == "POST":
        action = request.form.get("action")
        if not check_password_hash(admin["password_hash"], request.form.get("password", "")):
            flash("كلمة المرور غير صحيحة.", "error")
        elif action == "start":
            secret = new_totp_secret()
            manager().platform.update(lambda d: next(a for a in d["platform_admins"] if a["id"] == admin["id"]).update(mfa_secret=secret, mfa_enabled=False))
        elif action == "confirm":
            step = verify_totp(admin.get("mfa_secret", ""), request.form.get("code", "")) if admin.get("mfa_secret") else None
            if step:
                manager().platform.update(lambda d: next(a for a in d["platform_admins"] if a["id"] == admin["id"]).update(mfa_enabled=True, mfa_last_step=step))
                flash("تم تفعيل التحقق بخطوتين.", "success")
            else:
                flash("الرمز غير صحيح.", "error")
        return redirect(url_for("platform.security"))
    fresh = current_admin()
    pending = bool(fresh.get("mfa_secret")) and not fresh["mfa_enabled"]
    return render_template("platform_security.html", mfa=fresh["mfa_enabled"], secret=fresh["mfa_secret"] if pending else None,
                           uri=provisioning_uri(fresh["mfa_secret"], fresh["username"], "Absher Platform") if pending else None)


@platform.get("/")
@admin_required
def home():
    mgr = manager()
    rows = []
    for tenant in mgr.tenants():
        data = mgr.store_for(tenant).read()
        rows.append({"tenant": tenant, "users": sum(1 for u in data["users"] if u["active"]),
                     "patients": len(data["patients"]), "invoices": len(data["invoices"])})
    from app.services import backup as svc
    dest = _dest()
    return render_template("platform_home.html", rows=rows, audit=list(reversed(mgr.platform.read()["platform_audit"]))[:15],
                           dest_dir=str(dest.dir), backups=svc.list_backups(dest, "platform")[:10])


@platform.post("/tenants")
@admin_required
def tenant_create():
    admin = current_admin()
    try:
        tenant, temp = manager().create_tenant(
            request.form.get("name", ""), request.form.get("slug", ""), request.form.getlist("modules"),
            request.form.get("plan", "standard"), request.form.get("max_users") or 0,
            request.form.get("contact_email", ""), request.form.get("admin_username", "").strip() or "admin")
        manager().platform.update(lambda d: _audit(d, admin, "tenant.created", tenant["id"]))
        flash(f"تم إنشاء المنشأة {tenant['slug']}. مدير المنشأة: {request.form.get('admin_username') or 'admin'} — كلمة مرور مؤقتة (تظهر مرة واحدة): {temp}", "success")
    except (ServiceError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("platform.home"))


@platform.post("/tenants/<tenant_id>")
@admin_required
def tenant_update(tenant_id):
    admin = current_admin()
    try:
        action = request.form.get("action")
        if action == "suspend":
            manager().set_status(tenant_id, "suspended", request.form.get("reason", ""))
        elif action == "activate":
            manager().set_status(tenant_id, "active")
        elif action == "settings":
            manager().update_tenant(tenant_id, request.form.getlist("modules"), request.form.get("max_users") or 0,
                                    request.form.get("plan", "standard"))
        elif action == "reset_admin":
            store = manager().store_for(manager().get(tenant_id))
            from app.services.accounts import reset_password
            target = next((u for u in store.read()["users"] if u["role"] == "admin" and u["active"]), None)
            if target is None:
                raise ServiceError("لا يوجد مدير نشط.")
            temp = reset_password(store, target["id"], {"id": "platform"})
            flash(f"كلمة مرور مؤقتة للمدير {target['username']} (مرة واحدة): {temp}", "success")
        manager().platform.update(lambda d: _audit(d, admin, f"tenant.{action}", tenant_id))
        flash("تم التحديث.", "success")
    except (ServiceError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("platform.home"))


def _dest():
    from app.services import backup as svc
    return svc.LocalDestination(svc.backup_dir(manager()))


@platform.post("/backup/save")
@admin_required
def backup_save():
    """Archive the platform registry + every tenant into the server's local backup folder."""
    import os
    from app.services import backup as svc
    passphrase = request.form.get("passphrase", "") or os.environ.get("BACKUP_PASSPHRASE") or None
    if passphrase is not None and len(passphrase) < 12:
        flash("كلمة السر 12 حرفاً على الأقل.", "error")
        return redirect(url_for("platform.home"))
    written = svc.run_scheduled(manager(), _dest(), passphrase, int(os.environ.get("BACKUP_KEEP", "14")))
    manager().platform.update(lambda d: _audit(d, current_admin(), "platform.backup_saved_local", str(len(written))))
    flash(f"تم حفظ {len(written)} نسخة في {_dest().dir}" + ("" if passphrase else " (غير مشفّرة)"), "success")
    return redirect(url_for("platform.home"))


@platform.get("/backups/<name>")
@admin_required
def backup_file(name):
    from app.services import backup as svc
    label = "platform" if name.startswith("absher-platform-") else next(
        (f"tenant-{t['slug']}" for t in manager().tenants() if name.startswith(f"absher-tenant-{t['slug']}-")), None)
    try:
        path = svc.safe_backup_path(_dest(), label or "?", name)
    except ServiceError:
        abort(404)
    return send_file(path, as_attachment=True, download_name=name)


@platform.post("/backup")
@admin_required
def backup():
    """Download a whole-platform backup (registry + every tenant). Encrypted when a passphrase is given."""
    from app.services import backup as backup_svc
    passphrase = request.form.get("passphrase", "")
    blob = backup_svc.make_archive(manager(), tenant_id=None, passphrase=passphrase or None)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"absher-platform-{stamp}.zip" + (".enc" if passphrase else "")
    manager().platform.update(lambda d: _audit(d, current_admin(), "platform.backup_downloaded"))
    return send_file(io.BytesIO(blob), mimetype="application/octet-stream", as_attachment=True, download_name=name)
