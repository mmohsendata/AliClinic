"""Per-tenant notification connectors (SMS / WhatsApp) with encrypted credentials.

Providers: ``gateway`` (any https endpoint you control; POST JSON {to,message,channel}),
``twilio_sms`` and ``twilio_whatsapp`` (Twilio Messages API). Secrets are encrypted at rest with a key
derived from the app SECRET_KEY, so a copied data folder alone does not reveal them.
"""
import base64
import hashlib
import json
import urllib.parse
import urllib.request

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app

from app.core.common import ServiceError, audit

PROVIDERS = {"": "بدون", "gateway": "بوابة مخصصة (HTTPS JSON)", "twilio_sms": "Twilio — SMS",
             "twilio_whatsapp": "Twilio — WhatsApp"}
SECRET_FIELDS = ("auth_token", "gateway_token")

_urlopen = urllib.request.urlopen  # replaced in tests


def _fernet():
    key = hashlib.sha256(("absher-integrations:" + current_app.config["SECRET_KEY"]).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _enc(value):
    return _fernet().encrypt(value.encode()).decode() if value else ""


def _dec(value):
    try:
        return _fernet().decrypt(value.encode()).decode() if value else ""
    except InvalidToken as exc:
        raise ServiceError("تعذر فك تشفير بيانات الاتصال (تغيّر SECRET_KEY؟). أعد إدخالها.") from exc


def normalize_phone(phone, country_code="20"):
    digits = "".join(ch for ch in phone if ch.isdigit() or ch == "+")
    if digits.startswith("+"):
        return digits
    if digits.startswith("00"):
        return "+" + digits[2:]
    if digits.startswith("0"):
        return f"+{country_code}{digits[1:]}"
    return f"+{digits}"


def save_settings(store, values, actor):
    provider = values.get("provider", "")
    if provider not in PROVIDERS:
        raise ServiceError("مزود غير صالح.")
    country = "".join(ch for ch in values.get("default_country_code", "20") if ch.isdigit())[:4] or "20"

    def op(data):
        settings = data["integration_settings"]
        old = settings.get("notify_config", {})
        config = {"account_sid": values.get("account_sid", "").strip()[:80], "from": values.get("from", "").strip()[:40],
                  "gateway_url": values.get("gateway_url", "").strip()[:300]}
        for field in SECRET_FIELDS:  # blank = keep the stored secret
            config[field + "_enc"] = _enc(values.get(field, "").strip()) if values.get(field, "").strip() else old.get(field + "_enc", "")
        if provider == "gateway" and not config["gateway_url"].startswith("https://"):
            raise ServiceError("رابط البوابة يجب أن يبدأ بـ https://")
        if provider.startswith("twilio") and not (config["account_sid"] and config["from"] and config["auth_token_enc"]):
            raise ServiceError("Twilio يتطلب Account SID و Auth Token ورقم المرسل.")
        settings.update(notify_provider=provider, notify_config=config, default_country_code=country)
        audit(data, actor, "connector.saved", provider or "none")
    store.update(op)


def sender_for(store):
    """Return ``send(to, message, channel)`` for the tenant's configured provider, or None."""
    settings = store.read()["integration_settings"]
    provider, config, country = settings["notify_provider"], settings["notify_config"], settings["default_country_code"]
    if not provider:
        return None

    def post(url, body: bytes, headers):
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with _urlopen(request, timeout=15) as response:  # noqa: S310 - https enforced when saved / fixed Twilio host
            if response.status >= 300:
                raise RuntimeError(f"HTTP {response.status}")

    if provider == "gateway":
        def send(to, message, channel):
            headers = {"Content-Type": "application/json"}
            token = _dec(config.get("gateway_token_enc", ""))
            if token:
                headers["Authorization"] = f"Bearer {token}"
            post(config["gateway_url"], json.dumps({"to": normalize_phone(to, country), "message": message,
                                                    "channel": channel}).encode(), headers)
        return send

    sid, token = config["account_sid"], _dec(config["auth_token_enc"])

    def send(to, message, channel):
        prefix = "whatsapp:" if provider == "twilio_whatsapp" else ""
        body = urllib.parse.urlencode({"To": prefix + normalize_phone(to, country), "From": prefix + config["from"],
                                       "Body": message}).encode()
        auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
        post(f"https://api.twilio.com/2010-04-01/Accounts/{urllib.parse.quote(sid)}/Messages.json", body,
             {"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"})
    return send
