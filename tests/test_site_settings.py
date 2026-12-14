"""Admin-configurable site settings: branding/theme, logo upload, portal switches, payments, e-mail."""
import base64
import hashlib
import hmac
import io
import json

import pytest

from app.services import notifications, site_settings
from tests.test_patient_portal import PW, _login, world  # noqa: F401  (fixture re-used)

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


@pytest.fixture(autouse=True)
def _app_context(world):
    with world["app"].app_context():
        yield


def _admin(world):
    return _login(world["app"], "admin")


def test_branding_applies_everywhere_and_validates_colors(world):
    c = _admin(world)
    r = c.post("/admin/settings", data={"action": "branding", "brand_name": "مركز النور", "tagline": "نعتني بك",
                                        "primary_color": "#1f5fbf", "accent_color": "#f0a030", "color_scheme": "dark",
                                        "font_scale": "large", "corner_style": "sharp", "currency": "SAR",
                                        "report_footer": "ساعات العمل ٩–٥", "logo": (io.BytesIO(PNG), "logo.png")},
               content_type="multipart/form-data")
    assert r.status_code == 302
    page = c.get("/dashboard").get_data(as_text=True)
    assert "مركز النور" in page and "#1f5fbf" in page and "data:image/png;base64," in page
    assert "--teal-dark" in page and "prefers-color-scheme" not in page and "background:#101a1e" in page  # dark scheme applied
    # public login page shows the brand too
    assert "مركز النور" in world["app"].test_client().get("/login").get_data(as_text=True)
    # the patient portal and the report pick up the same brand
    pc = _login(world["app"], world["alice_u"])
    assert "#1f5fbf" in pc.get("/me/").get_data(as_text=True)
    # bad colour is rejected and nothing changes
    bad = c.post("/admin/settings", data={"action": "branding", "primary_color": "red; } body{display:none", "accent_color": "#f0a030"},
                 follow_redirects=True)
    assert "لون غير صالح" in bad.get_data(as_text=True)
    assert site_settings.get(world["store"].read())["primary_color"] == "#1f5fbf"
    # audit trail
    assert any(a["action"] == "settings.saved" for a in world["store"].read()["audit_logs"])


@pytest.mark.parametrize("payload,name", [(b"<script>alert(1)</script>", "x.svg"), (b"GARBAGE" * 10, "x.png"), (b"\x89PNG\r\n\x1a\n" + b"0" * 160000, "big.png")])
def test_logo_upload_rejects_bad_files(world, payload, name):
    c = _admin(world)
    r = c.post("/admin/settings", data={"action": "branding", "primary_color": "#0b746b", "accent_color": "#e4a844",
                                        "logo": (io.BytesIO(payload), name)}, content_type="multipart/form-data", follow_redirects=True)
    assert "الشعار" in r.get_data(as_text=True) and site_settings.get(world["store"].read())["logo_data"] == ""


def test_svg_logo_is_only_embedded_as_an_image(world):
    c = _admin(world)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'
    c.post("/admin/settings", data={"action": "branding", "primary_color": "#0b746b", "accent_color": "#e4a844",
                                    "logo": (io.BytesIO(svg), "l.svg")}, content_type="multipart/form-data")
    assert site_settings.get(world["store"].read())["logo_data"].startswith("data:image/svg+xml;base64,")
    assert '<img src="data:image/svg+xml' in c.get("/dashboard").get_data(as_text=True)


def test_only_admins_can_open_settings(world):
    assert _login(world["app"], "doctor").get("/admin/settings").status_code in (302, 403)
    assert _login(world["app"], world["alice_u"]).get("/admin/settings").status_code in (302, 403, 404)
    assert world["app"].test_client().get("/admin/settings").status_code in (302, 401)


def test_portal_switches_hide_public_pages(world):
    c, anon = _admin(world), world["app"].test_client()
    assert anon.get("/patient-signup").status_code == 200
    c.post("/admin/settings", data={"action": "portal", "welcome_text": "أهلاً بكم"})            # every switch off
    assert anon.get("/patient-signup").status_code == 404
    assert anon.get("/signup").status_code == 404 and anon.get("/providers").status_code == 404
    login = anon.get("/login").get_data(as_text=True)
    assert "أهلاً بكم" in login and "أنشئ حسابك" not in login
    c.post("/admin/settings", data={"action": "portal", "patient_signup": "1"})
    assert anon.get("/patient-signup").status_code == 200


def test_payment_settings_override_environment_and_secret_is_encrypted(world):
    app, store = world["app"], world["store"]
    c = _admin(world)
    assert site_settings.payments_config(store.read())[0] == "off"
    assert "https://" in c.post("/admin/settings", data={"action": "payments", "payments_mode": "hosted"}, follow_redirects=True).get_data(as_text=True)
    c.post("/admin/settings", data={"action": "payments", "payments_mode": "hosted", "payments_checkout_url": "https://pay.example.test/c",
                                    "payments_secret": "tenant-secret-1"})
    raw = store.read()["site_settings"]
    assert "tenant-secret-1" not in json.dumps(raw)                                # encrypted at rest
    mode, url, secret = site_settings.payments_config(store.read())
    assert (mode, url, secret) == ("hosted", "https://pay.example.test/c", "tenant-secret-1")
    # a blank secret on re-save keeps the stored one
    c.post("/admin/settings", data={"action": "payments", "payments_mode": "hosted", "payments_checkout_url": "https://pay.example.test/c"})
    assert site_settings.payments_config(store.read())[2] == "tenant-secret-1"
    # the webhook now verifies against the BUSINESS secret, not the server env one
    app.config.update(PAYMENTS_MODE="off", PAYMENTS_WEBHOOK_SECRET="env-secret")
    body = json.dumps({"session_id": "nope", "status": "paid", "amount": 1, "tenant": "default"}).encode()
    anon = app.test_client()
    wrong = hmac.new(b"env-secret", body, hashlib.sha256).hexdigest()
    right = hmac.new(b"tenant-secret-1", body, hashlib.sha256).hexdigest()
    assert anon.post("/api/v1/payments/webhook", data=body, headers={"X-Signature": wrong}).status_code == 401
    assert anon.post("/api/v1/payments/webhook", data=body, headers={"X-Signature": right}).status_code == 422   # signature ok, unknown session
    # patient pay button follows the setting
    c.post("/admin/settings", data={"action": "payments", "payments_mode": "off"})
    assert site_settings.payments_config(store.read())[0] == "off"


def test_email_settings_drive_patient_email_alerts(world, monkeypatch):
    store = world["store"]
    c = _admin(world)
    assert site_settings.smtp_config(store.read()) is None and not notifications.email_enabled(store.read())
    c.post("/admin/settings", data={"action": "email", "smtp_host": "smtp.example.test", "smtp_port": "2525", "smtp_user": "u",
                                    "smtp_password": "pw-secret", "smtp_from": "clinic@example.test", "smtp_tls": "1"})
    assert "pw-secret" not in json.dumps(store.read()["site_settings"])
    cfg = site_settings.smtp_config(store.read())
    assert cfg["host"] == "smtp.example.test" and cfg["port"] == 2525 and cfg["password"] == "pw-secret" and cfg["tls"]
    assert notifications.email_enabled(store.read())
    sent = []
    monkeypatch.setattr(notifications, "smtp_sender", lambda cfg: (lambda to, msg, ch: sent.append((cfg["host"], to))))
    c.post("/admin/settings", data={"action": "email_test", "to": "me@example.test"})
    assert sent == [("smtp.example.test", "me@example.test")]
    assert c.post("/admin/settings", data={"action": "email", "smtp_host": "h", "smtp_port": "99999"}, follow_redirects=True).status_code == 200
    assert site_settings.smtp_config(store.read())["port"] == 2525                  # invalid port rejected


@pytest.mark.parametrize("body", [b"123", b"[1,2]", b"null", b'"x"', b'{"session_id": 5}', b'{"session_id": "a", "tenant": 7}',
                                  b'\xff\xfe', b"", b'{"session_id":"a","status":["paid"]}'])
def test_webhook_never_500s_on_malformed_bodies(world, body):
    r = world["app"].test_client().post("/api/v1/payments/webhook", data=body)
    assert r.status_code in (401, 422)


def test_signed_webhook_with_non_numeric_amount_is_rejected_cleanly(world):
    app = world["app"]
    app.config.update(PAYMENTS_MODE="hosted", PAYMENTS_WEBHOOK_SECRET="k")
    for amount in ("abc", [1], {"a": 1}):
        body = json.dumps({"session_id": "x", "status": "paid", "amount": amount, "tenant": "default"}).encode()
        sig = hmac.new(b"k", body, hashlib.sha256).hexdigest()
        assert app.test_client().post("/api/v1/payments/webhook", data=body, headers={"X-Signature": sig}).status_code == 422
