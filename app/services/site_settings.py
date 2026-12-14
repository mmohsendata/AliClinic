"""Per-business settings an admin can change without touching files: branding, colors, portal switches, payments, e-mail.

Stored in the tenant's ``site_settings`` singleton. Secrets (payment webhook secret, SMTP password) are encrypted with the
same key scheme as the SMS connector. Blank / "use server default" falls back to the environment variables, so existing
deployments keep working unchanged.
"""
import base64
import colorsys
import os
import re

from flask import current_app

from app.core.common import ServiceError, audit
from app.services.connectors import _dec, _enc

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
SCHEMES = {"light": "فاتح", "dark": "داكن", "auto": "حسب جهاز المستخدم"}
FONT_SCALES = {"small": 14.5, "normal": 15.5, "large": 17.0}
FONT_LABELS = {"small": "صغير", "normal": "عادي", "large": "كبير"}
CORNERS = {"sharp": ("4px", "الحواف حادة"), "rounded": ("12px", "حواف مستديرة"), "pill": ("20px", "حواف مستديرة جداً")}
PAY_MODES = {"": "استخدام إعداد الخادم", "off": "معطّل", "sandbox": "تجريبي (بدون أموال حقيقية)", "hosted": "صفحة دفع خارجية + إشعار موقّع"}
PRESETS = {"الفيروزي": ("#0b746b", "#e4a844"), "الأزرق": ("#1f5fbf", "#f0a030"), "البنفسجي": ("#6b46c1", "#e4a844"),
           "الأخضر": ("#2f7d32", "#d9a441"), "العنّابي": ("#a1294b", "#d9a441"), "الرمادي الداكن": ("#34495e", "#e4a844")}
LOGO_MAX = 150 * 1024
_TYPES = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"))


def get(data):
    from app.core.schema import COLLECTIONS
    default = COLLECTIONS["site_settings"].default
    return {**default, **data.get("site_settings", {})}


def _color(value, field):
    value = (value or "").strip()
    if not HEX.match(value):
        raise ServiceError(f"لون غير صالح ({field}). استخدم صيغة مثل #0b746b.")
    return value.lower()


def _mix(hex_color, amount):
    """Lighten (amount>0, toward white) or darken (amount<0) a #rrggbb color."""
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    target = 255 if amount > 0 else 0
    f = abs(amount)
    return "#%02x%02x%02x" % tuple(round(c + (target - c) * f) for c in (r, g, b))


def _readable_on(hex_color):
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return "#ffffff" if 0.2126 * r + 0.7152 * g + 0.0722 * b < 0.6 else "#14303a"


def _scope_dark(css):
    """Dark rules never apply to printable lab reports (body.report-page); the root variables are re-pinned for them."""
    out = []
    for rule in css.split("}"):
        if "{" not in rule:
            continue
        sel, body = rule.split("{", 1)
        if sel.strip() == ":root":
            out.append(f"{sel}{{{body}}}.report-page{{--ink:#14303a;--muted:#5f747b;--line:#e3e9eb;--surface:#fff;--canvas:#eef2f2;--teal-soft:#e8f5f2}}")
        else:
            prefixed = ",".join("body:not(.report-page)" + ("" if x.strip() == "body" else " " + x.strip()) for x in sel.split(","))
            out.append(f"{prefixed}{{{body}}}")
    return "".join(out)


def theme_css(settings):
    """CSS variables + overrides for the tenant's colors, scheme, font size and corner style. Values are validated hex/enums."""
    p = settings["primary_color"] if HEX.match(settings.get("primary_color", "")) else "#0b746b"
    a = settings["accent_color"] if HEX.match(settings.get("accent_color", "")) else "#e4a844"
    radius = CORNERS.get(settings.get("corner_style"), CORNERS["rounded"])[0]
    size = FONT_SCALES.get(settings.get("font_scale"), 15.5)
    css = (f":root{{--teal:{p};--teal-dark:{_mix(p, -.22)};--teal-soft:{_mix(p, .88)};--accent:{a};--radius:{radius};"
           f"--on-primary:{_readable_on(p)}}}body{{font-size:{size}px}}"
           f".sidebar .brand-mark,.auth-card .brand-mark,.me-brand .brand-mark,.password-mark{{background:linear-gradient(145deg,{_mix(p, .12)},{_mix(p, -.25)})!important;color:var(--on-primary)!important}}"
           f".rpt-head{{background:linear-gradient(135deg,var(--teal),var(--teal-dark))}}.button.primary{{color:var(--on-primary)}}.panel,.kpi-card,.auth-card,.me-card{{border-radius:{radius}}}"
           f".button,input,select,textarea{{border-radius:calc({radius} * .7)}}")
    dark = (":root{--ink:#e7eef0;--muted:#a3b3b8;--line:#2a3a40;--surface:#18252a;--canvas:#101a1e;--teal-soft:" + _mix(p, -.6) + "}"
            "body{background:#101a1e;color:#e7eef0}.sidebar,.topbar,.panel,.kpi-card,.auth-card,.me-card,.me-top,.record-row{background:#18252a!important;"
            "border-color:#2a3a40!important;color:#e7eef0}input,select,textarea{background:#101a1e!important;color:#e7eef0!important;border-color:#2a3a40!important}"
            "th{background:#1d2c32!important;color:#a3b3b8!important}td,th{border-color:#2a3a40!important}.nav-links a{color:#b8c7cb!important}"
            ".nav-links a.active{background:var(--teal-soft)!important;color:#fff!important}.button.secondary{background:#18252a!important;color:#e7eef0!important;border-color:#2a3a40!important}"
            ".muted,small{color:#a3b3b8!important}.flash.success{background:#17382a!important;color:#9be0b9!important}.flash.error{background:#42201f!important;color:#f4b3ae!important}"
            ".badge{background:#243439!important;color:#c5d3d7!important}.auth-shell{background:#0c1417!important}"
            ".quick-action,.welcome-panel,.order-card,.check-card,.me-choice,.me-visit,.me-trend,.swatch,.switch-row,.pv-card,.logo-box img,[class*=\"-card\"],[class*=\"panel\"]{background:#18252a!important;color:#e7eef0!important;border-color:#2a3a40!important}"
            ".quick-action small,.kpi-label{color:#a3b3b8!important}.notice,.demo-notice{background:#2c2a1a!important;color:#e6d9a8!important;border-color:#4a4426!important}"
            ".me-nav a{color:#b8c7cb!important}.me-nav a.active{color:#fff!important}")
    scheme = settings.get("color_scheme")
    dark = _scope_dark(dark)
    if scheme == "dark":
        css += dark
    elif scheme == "auto":
        css += "@media(prefers-color-scheme:dark){" + dark + "}"
    return css


def brand(data):
    s = get(data)
    org = data["organizations"][0] if data["organizations"] else None
    name = s["brand_name"] or (org["name"] if org else "") or "Absher"
    return {"name": name, "tagline": s["tagline"] or "منصة إدارة المنشآت الطبية", "logo": s["logo_data"], "initial": name[:1],
            "css": theme_css(s), "primary": s["primary_color"], "welcome": s["welcome_text"], "report_header": s["report_header"],
            "report_footer": s["report_footer"], "phone": s["contact_phone"] or (org or {}).get("phone", ""),
            "email": s["contact_email"], "address": s["contact_address"] or (org or {}).get("address", ""),
            "currency": s["currency"], "patient_signup": s["patient_signup"], "provider_signup": s["provider_signup"],
            "show_directory": s["show_directory"]}


# ---------------------------------------------------------------- saving
def _save(store, actor, label, change):
    def op(data):
        settings = get(data)
        change(settings)
        data["site_settings"] = settings
        audit(data, actor, "settings.saved", label)
    store.update(op)


def _logo_from(upload):
    raw = upload.read(LOGO_MAX + 1)
    if not raw:
        return None
    if len(raw) > LOGO_MAX:
        raise ServiceError("حجم الشعار كبير؛ الحد الأقصى 150 كيلوبايت.")
    mime = next((m for sig, m in _TYPES if raw.startswith(sig)), None)
    if mime is None and raw[:12] == b"RIFF" + raw[4:8] and raw[8:12] == b"WEBP":
        mime = "image/webp"
    if mime is None and re.match(rb"^\s*(<\?xml[^>]*>\s*)?<svg[\s>]", raw[:400], re.I):
        mime = "image/svg+xml"
    if mime is None:
        raise ServiceError("نوع الشعار غير مدعوم. استخدم PNG أو JPG أو WEBP أو GIF أو SVG.")
    return f"data:{mime};base64," + base64.b64encode(raw).decode()


def save_branding(store, form, files, actor):
    primary, accent = _color(form.get("primary_color"), "الأساسي"), _color(form.get("accent_color"), "الثانوي")
    scheme, scale, corner = form.get("color_scheme", "light"), form.get("font_scale", "normal"), form.get("corner_style", "rounded")
    if scheme not in SCHEMES or scale not in FONT_SCALES or corner not in CORNERS:
        raise ServiceError("خيار غير صالح.")
    upload = files.get("logo")
    logo = _logo_from(upload) if upload and upload.filename else None

    def change(s):
        s.update(brand_name=form.get("brand_name", "").strip()[:80], tagline=form.get("tagline", "").strip()[:100],
                 primary_color=primary, accent_color=accent, color_scheme=scheme, font_scale=scale, corner_style=corner,
                 report_header=form.get("report_header", "").strip()[:300], report_footer=form.get("report_footer", "").strip()[:300],
                 contact_phone=form.get("contact_phone", "").strip()[:40], contact_email=form.get("contact_email", "").strip()[:120],
                 contact_address=form.get("contact_address", "").strip()[:200],
                 currency=(form.get("currency", "").strip() or "ج.م")[:8])
        if logo:
            s["logo_data"] = logo
        elif form.get("remove_logo"):
            s["logo_data"] = ""
    _save(store, actor, "branding", change)


def save_portal(store, form, actor):
    def change(s):
        s.update(patient_signup=bool(form.get("patient_signup")), provider_signup=bool(form.get("provider_signup")),
                 show_directory=bool(form.get("show_directory")), welcome_text=form.get("welcome_text", "").strip()[:400])
    _save(store, actor, "portal", change)


def save_payments(store, form, actor):
    mode = form.get("payments_mode", "")
    url = form.get("payments_checkout_url", "").strip()[:300]
    if mode not in PAY_MODES:
        raise ServiceError("وضع غير صالح.")
    if mode == "hosted" and not url.startswith("https://"):
        raise ServiceError("رابط صفحة الدفع يجب أن يبدأ بـ https://")
    secret = form.get("payments_secret", "").strip()

    def change(s):
        s.update(payments_mode=mode, payments_checkout_url=url)
        if secret:
            s["payments_secret_enc"] = _enc(secret)
        if mode == "hosted" and not (s["payments_secret_enc"] or current_app.config.get("PAYMENTS_WEBHOOK_SECRET")):
            raise ServiceError("أدخل السر المشترك للإشعارات الموقّعة (Webhook secret).")
    _save(store, actor, "payments", change)


def save_email(store, form, actor):
    host = form.get("smtp_host", "").strip()[:200]
    try:
        port = int(form.get("smtp_port") or 587)
    except ValueError as exc:
        raise ServiceError("المنفذ غير صالح.") from exc
    if not 1 <= port <= 65535:
        raise ServiceError("المنفذ غير صالح.")
    password = form.get("smtp_password", "").strip()

    def change(s):
        s.update(smtp_host=host, smtp_port=port, smtp_user=form.get("smtp_user", "").strip()[:200],
                 smtp_from=form.get("smtp_from", "").strip()[:200], smtp_tls=bool(form.get("smtp_tls")))
        if password:
            s["smtp_password_enc"] = _enc(password)
        if form.get("clear_password"):
            s["smtp_password_enc"] = ""
    _save(store, actor, "email", change)


# --------------------------------------------------- effective configuration
def payments_config(data):
    """(mode, checkout_url, webhook_secret) - the business's own setting wins, else the server environment."""
    s = get(data)
    mode = s["payments_mode"] or current_app.config.get("PAYMENTS_MODE", "off")
    mode = mode if mode in ("sandbox", "hosted") else "off"
    url = s["payments_checkout_url"] or current_app.config.get("PAYMENTS_CHECKOUT_URL", "")
    secret = _dec(s["payments_secret_enc"]) if s["payments_secret_enc"] else current_app.config.get("PAYMENTS_WEBHOOK_SECRET", "")
    return mode, url, secret


def smtp_config(data):
    """Dict for SMTP or None when no host is configured (business settings first, then SMTP_* environment)."""
    s = get(data)
    host = s["smtp_host"] or os.environ.get("SMTP_HOST", "")
    if not host:
        return None
    if s["smtp_host"]:
        return {"host": host, "port": s["smtp_port"], "user": s["smtp_user"], "from": s["smtp_from"] or s["smtp_user"],
                "password": _dec(s["smtp_password_enc"]) if s["smtp_password_enc"] else "", "tls": s["smtp_tls"]}
    return {"host": host, "port": int(os.environ.get("SMTP_PORT", "587")), "user": os.environ.get("SMTP_USER", ""),
            "from": os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER", ""), "password": os.environ.get("SMTP_PASSWORD", ""),
            "tls": os.environ.get("SMTP_TLS", "true").lower() != "false"}
