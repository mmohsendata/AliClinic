"""Own-account security: two-factor authentication and active-session revocation."""
from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from app.core.access import current_user, login_required, store
from app.core.common import audit
from app.core.security import new_totp_secret, provisioning_uri, verify_totp

account = Blueprint("account", __name__, url_prefix="/account")


@account.route("/security", methods=["GET", "POST"])
@login_required
def security():
    user = current_user()
    if request.method == "POST":
        action = request.form.get("action")
        if not check_password_hash(user["password_hash"], request.form.get("password", "")):
            flash("كلمة المرور الحالية غير صحيحة.", "error")
        elif action == "start":
            secret = new_totp_secret()
            store().update(lambda d: next(u for u in d["users"] if u["id"] == user["id"]).update(
                mfa_secret=secret, mfa_enabled=False))
            flash("أضف المفتاح إلى تطبيق المصادقة ثم أدخل الرمز لتأكيد التفعيل.", "success")
        elif action == "confirm":
            step = verify_totp(user.get("mfa_secret", ""), request.form.get("code", "")) if user.get("mfa_secret") else None
            if step:
                def enable(data):
                    target = next(u for u in data["users"] if u["id"] == user["id"])
                    target.update(mfa_enabled=True, mfa_last_step=step)
                    audit(data, user, "auth.mfa_enabled", user["id"])
                store().update(enable)
                flash("تم تفعيل التحقق بخطوتين.", "success")
            else:
                flash("الرمز غير صحيح.", "error")
        elif action == "disable":
            def disable(data):
                target = next(u for u in data["users"] if u["id"] == user["id"])
                target.update(mfa_enabled=False, mfa_secret="")
                audit(data, user, "auth.mfa_disabled", user["id"])
            store().update(disable)
            flash("تم إيقاف التحقق بخطوتين.", "success")
        elif action == "revoke_sessions":
            def revoke(data):
                target = next(u for u in data["users"] if u["id"] == user["id"])
                target["session_version"] = target.get("session_version", 0) + 1
                session["sv"] = target["session_version"]
                audit(data, user, "auth.sessions_revoked", user["id"])
            store().update(revoke)
            flash("تم إنهاء جلساتك على الأجهزة الأخرى.", "success")
        return redirect(url_for("account.security"))
    fresh = current_user()
    uri = provisioning_uri(fresh["mfa_secret"], fresh["username"]) if fresh.get("mfa_secret") and not fresh.get("mfa_enabled") else None
    return render_template("account_security.html", mfa_enabled=fresh.get("mfa_enabled"), secret=fresh.get("mfa_secret") if uri else None, uri=uri)
