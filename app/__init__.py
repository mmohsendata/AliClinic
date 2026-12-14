import os
from pathlib import Path
from uuid import uuid4

from flask import Flask, abort, flash, g, redirect, request, session, url_for
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash

from app.core.access import NoTenant
from app.core.common import ServiceError
from app.core.tenancy import TenantManager
from app.api import api
from app.routes import bp
from app.services.accounts import ensure_org
from app.core.security import install_headers
from app.web.account import account
from app.web.platform import platform
from app.web.clinic import clinic
from app.web.pharmacy import pharmacy
from app.web.portal import portal
from app.web.records import records
from app.web.me import me
from app.web.staffmsg import staffmsg

csrf = CSRFProtect()


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY"),
        DATA_FILE=os.environ.get(
            "DATA_FILE", str(Path(app.root_path).parent / "data" / "store.json")
        ),
        DATA_DIR=os.environ.get("DATA_DIR", ""),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
        PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
        WTF_CSRF_TIME_LIMIT=60 * 60,
        PAYMENTS_MODE=os.environ.get("PAYMENTS_MODE", "off"),
        PAYMENTS_WEBHOOK_SECRET=os.environ.get("PAYMENTS_WEBHOOK_SECRET", ""),
        PAYMENTS_CHECKOUT_URL=os.environ.get("PAYMENTS_CHECKOUT_URL", ""),
    )
    if test_config:
        app.config.update(test_config)
    if not app.config["SECRET_KEY"]:
        raise RuntimeError("Set SECRET_KEY in the environment before starting the app.")

    # DATA_DIR layout: _platform/ (tenant registry) + tenants/<id>/ (one file per collection each).
    # A pre-multitenancy store (files at the root) or legacy DATA_FILE becomes the "default" tenant.
    data_dir = app.config["DATA_DIR"] or str(Path(app.config["DATA_FILE"]).parent / "db")
    modules = [m.strip() for m in os.environ.get("ENABLED_MODULES", "lab,clinic,pharmacy").split(",") if m.strip()]
    manager = TenantManager(data_dir, legacy_file=app.config["DATA_FILE"])
    manager.adopt_legacy_or_default(os.environ.get("ORG_NAME", ""), modules)
    app.extensions["tenants"] = manager
    from app.services.startup_data import SPECIALTIES
    app.jinja_env.globals["SPECIALTIES"] = SPECIALTIES
    default = manager.by_slug("default") or manager.tenants()[0]
    app.extensions["json_store"] = manager.store_for(default)  # the default tenant (single-business installs)
    ensure_org(app.extensions["json_store"], os.environ.get("ORG_NAME", ""), modules)
    bootstrap_admin(app.extensions["json_store"])
    bootstrap_platform_admin(manager)
    csrf.init_app(app)
    install_headers(app)
    for blueprint in (bp, portal, account, clinic, pharmacy, records, me, staffmsg, api, platform):
        app.register_blueprint(blueprint)
    csrf.exempt(api)  # token-authenticated, no cookies
    app.cli.add_command(bp.cli)
    auto_hours = os.environ.get("AUTO_BACKUP_HOURS", "")
    if auto_hours and not app.testing and not app.config.get("DISABLE_AUTO_BACKUP"):
        from app.services.backup import start_auto_backup
        start_auto_backup(app, float(auto_hours))
    from app.cli import data_cli, platform_cli
    app.cli.add_command(data_cli)
    app.cli.add_command(platform_cli)

    @app.before_request
    def bind_tenant():
        g.tenant = None
        g.tenant_store = None
        g.multi_tenant = len(manager.tenants()) > 1
        path = request.path
        if request.endpoint in (None, "static") or path in ("/health", "/ready") or path.startswith(("/platform", "/api/")):
            return None
        slug = (request.view_args or {}).get("slug")
        tenant = None
        if slug:
            tenant = manager.by_slug(slug)
            if tenant is None:
                abort(404)
        else:
            if request.endpoint == "main.login" and request.method == "POST" and request.form.get("org"):
                tenant = manager.by_slug(request.form["org"])
            if tenant is None:
                tid = session.get("tid") or session.get("pending_tid")
                tenant = manager.get(tid) if tid else None
            if tenant is None:
                tenant = manager.sole()
        if tenant is not None and tenant["status"] != "active":
            return ("<h1>الخدمة موقوفة مؤقتاً لهذه المنشأة — تواصل مع مزود الخدمة.</h1>", 403)
        g.tenant = tenant
        g.tenant_store = manager.store_for(tenant) if tenant else None
        return None

    PATIENT_OK = {"main.login", "main.login_mfa", "main.logout", "main.change_password", "portal.patient_signup", "index",
                  "health", "ready", "static"}

    @app.before_request
    def keep_patients_in_their_portal():
        """A patient session may only reach the patient portal, auth pages and its own account security."""
        if not session.get("user_id") or request.endpoint is None:
            return None
        ep = request.endpoint
        if ep in PATIENT_OK or ep.startswith(("me.", "account.", "api.", "platform.")) or g.get("tenant_store") is None:
            return None
        from app.core.access import current_user
        user = current_user()
        if user and user["role"] == "patient":
            return redirect(url_for("me.home"))
        return None

    @app.url_defaults
    def add_tenant_slug(endpoint, values):
        if "slug" not in values and g.get("multi_tenant") and g.get("tenant") and app.url_map.is_endpoint_expecting(endpoint, "slug"):
            values["slug"] = g.tenant["slug"]

    @app.errorhandler(NoTenant)
    def no_tenant(_):
        flash("أدخل رمز المنشأة لتسجيل الدخول.", "error")
        return redirect(url_for("main.login"))

    @app.errorhandler(ServiceError)
    def unhandled_service_error(exc):
        """Safety net: a rule violation a view forgot to catch (e.g. a stale/unknown id) becomes a friendly message, not a 500."""
        if request.path.startswith("/api/"):
            return {"error": str(exc)}, 422
        flash(str(exc), "error")
        from urllib.parse import urlparse
        ref = request.referrer or ""
        same_site = urlparse(ref).netloc == request.host and urlparse(ref).path != request.path
        return redirect(ref if same_site and request.method == "POST" else "/")

    @app.get("/")
    def index():
        return redirect(url_for("main.dashboard"))

    @app.get("/health")
    def health():
        return {"status": "ok"}, 200

    @app.get("/ready")
    def ready():
        """Readiness: the data store must be readable and consistent enough to load."""
        try:
            manager.platform.read()
            for tenant in manager.tenants():
                manager.store_for(tenant).read()
        except RuntimeError as exc:
            return {"status": "unavailable", "error": str(exc)[:120]}, 503
        return {"status": "ready"}, 200

    return app


def bootstrap_admin(json_store):
    username = os.environ.get("BOOTSTRAP_ADMIN_USERNAME", "").strip()
    password = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD", "")
    if not username and not password:
        return
    if not username or not password:
        raise RuntimeError(
            "Set both BOOTSTRAP_ADMIN_USERNAME and BOOTSTRAP_ADMIN_PASSWORD, or unset both."
        )

    def create_if_missing(data):
        if any(user["role"] == "admin" and user["active"] for user in data["users"]):
            return
        if len(password) < 16:
            raise RuntimeError(
                "BOOTSTRAP_ADMIN_PASSWORD must contain at least 16 characters."
            )
        if any(user["username"].casefold() == username.casefold() for user in data["users"]):
            raise RuntimeError(
                "BOOTSTRAP_ADMIN_USERNAME is already assigned to another account."
            )
        data["users"].append(
            {
                "id": str(uuid4()),
                "username": username,
                "password_hash": generate_password_hash(password),
                "role": "admin",
                "active": True,
                "must_change_password": True,
                "org_id": data["organizations"][0]["id"] if data["organizations"] else None,
                "approval_status": "approved",
            }
        )

    json_store.update(create_if_missing)


def bootstrap_platform_admin(manager):
    username = os.environ.get("PLATFORM_ADMIN_USERNAME", "").strip()
    password = os.environ.get("PLATFORM_ADMIN_PASSWORD", "")
    if not username and not password:
        return
    if not username or not password or len(password) < 16:
        raise RuntimeError("Set both PLATFORM_ADMIN_USERNAME and PLATFORM_ADMIN_PASSWORD (16+ characters), or unset both.")

    def create(data):
        if any(a["active"] for a in data["platform_admins"]):
            return
        data["platform_admins"].append({
            "id": str(uuid4()), "username": username, "password_hash": generate_password_hash(password),
            "active": True, "must_change_password": True, "mfa_secret": "", "mfa_enabled": False,
            "mfa_last_step": 0, "session_version": 0, "created_at": ""})
    manager.platform.update(create)
