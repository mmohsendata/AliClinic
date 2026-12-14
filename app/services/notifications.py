"""Reminder/notification outbox. Messages are queued transactionally and delivered by a
pluggable sender (HTTPS gateway webhook) so any SMS/WhatsApp provider can be attached."""
import json
from datetime import datetime, timedelta

from app.core.common import find, new_id, now_iso

TEMPLATE = "تذكير: لديك موعد {when} في {org}. للإلغاء أو التعديل تواصل معنا: {phone}"


def queue_appointment_reminders(store, hours_ahead=24, now=None):
    """Queue one reminder per upcoming active appointment (idempotent)."""
    from app.services.appointments import ACTIVE, FMT, parse_dt
    now = now or datetime.now()
    horizon = now + timedelta(hours=hours_ahead)

    def op(data):
        org = data["organizations"][0] if data["organizations"] else {"name": "", "phone": ""}
        existing = {n["ref_id"] for n in data["notifications"] if n["kind"] == "appointment_reminder"}
        created = 0
        for appt in data["appointments"]:
            start = parse_dt(appt["start_at"])
            if appt["status"] not in ACTIVE or appt["id"] in existing or not (now < start <= horizon):
                continue
            patient = find(data["patients"], appt["patient_id"], "المريض")
            data["notifications"].append({
                "id": new_id(), "patient_id": patient["id"], "channel": "sms", "kind": "appointment_reminder",
                "ref_id": appt["id"], "to": patient["phone"],
                "message": TEMPLATE.format(when=start.strftime("%Y-%m-%d %H:%M"), org=org["name"], phone=org.get("phone", "")),
                "send_at": (start - timedelta(hours=hours_ahead)).strftime(FMT), "status": "pending",
                "attempts": 0, "sent_at": None, "last_error": "", "created_at": now_iso()})
            created += 1
        return created
    return store.update(op)


def deliver(store, send, limit=100, max_attempts=3):
    """``send(to, message, channel)`` raises on failure; failed items retry up to ``max_attempts``."""
    pending = [n for n in store.read()["notifications"] if n["status"] == "pending"][:limit]
    sent = failed = 0
    for note in pending:
        error = ""
        try:
            send(note["to"], note["message"], note["channel"])
        except Exception as exc:  # noqa: BLE001
            error = str(exc)[:200]

        def op(data, nid=note["id"], error=error):
            record = find(data["notifications"], nid, "الإشعار")
            record["attempts"] += 1
            if error:
                record["last_error"] = error
                if record["attempts"] >= max_attempts:
                    record["status"] = "failed"
            else:
                record.update(status="sent", sent_at=now_iso(), last_error="")
        store.update(op)
        sent, failed = (sent, failed + 1) if error else (sent + 1, failed)
    return {"sent": sent, "failed": failed}


def gateway_sender(url, token=""):
    """Sender posting JSON {to, message, channel} to an https SMS/WhatsApp gateway you control."""
    import urllib.request

    def send(to, message, channel):
        if not url.startswith("https://"):
            raise RuntimeError("gateway url must be https")
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
        req = urllib.request.Request(url, data=json.dumps({"to": to, "message": message, "channel": channel}).encode(),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10) as response:  # noqa: S310 - https enforced above
            if response.status >= 300:
                raise RuntimeError(f"HTTP {response.status}")
    return send


# ------------------------------------------------------- patient event alerts
def email_enabled(data=None):
    """True when e-mail can be sent: the business's own SMTP settings, else the SMTP_* environment."""
    from app.services import site_settings
    return site_settings.smtp_config(data if data is not None else {"site_settings": {}}) is not None


def notify_patient(data, patient_id, kind, ref_id, message, title="", now=None):
    """Queue an alert for a patient inside the caller's transaction.

    * in-app: always, for patients who have a portal account (shown in the portal, no delivery needed);
    * SMS/WhatsApp: when the tenant configured a connector and the patient did not opt out;
    * e-mail: when SMTP is configured, the patient has an address and did not opt out.
    Delivery of the external ones happens in ``deliver`` (``flask data send-reminders`` / a scheduler).
    """
    patient = next((p for p in data["patients"] if p["id"] == patient_id), None)
    if patient is None:
        return 0
    stamp = now_iso()
    base = {"patient_id": patient_id, "kind": kind, "ref_id": ref_id, "message": message, "title": title,
            "send_at": stamp, "attempts": 0, "last_error": "", "created_at": stamp, "read_at": None}
    queued = 0
    if any(u.get("patient_id") == patient_id and u["role"] == "patient" for u in data["users"]):
        data["notifications"].append({**base, "id": new_id(), "channel": "app", "to": "", "status": "sent", "sent_at": stamp})
        queued += 1
    if data["integration_settings"].get("notify_provider") and patient.get("notify_sms", True) and patient.get("phone"):
        data["notifications"].append({**base, "id": new_id(), "channel": "sms", "to": patient["phone"],
                                      "status": "pending", "sent_at": None})
        queued += 1
    if email_enabled(data) and patient.get("notify_email", True) and patient.get("email"):
        data["notifications"].append({**base, "id": new_id(), "channel": "email", "to": patient["email"],
                                      "status": "pending", "sent_at": None})
        queued += 1
    return queued


def unread_count(data, patient_id):
    return sum(1 for n in data["notifications"] if n["patient_id"] == patient_id and n["channel"] == "app" and not n.get("read_at"))


def mark_read(store, patient_id, notification_id=None):
    def op(data):
        for n in data["notifications"]:
            if n["patient_id"] == patient_id and n["channel"] == "app" and not n.get("read_at") \
                    and (notification_id is None or n["id"] == notification_id):
                n["read_at"] = now_iso()
    store.update(op)


def smtp_sender(cfg):
    """``send(to, message, channel)`` for channel ``email`` through the SMTP settings dict from ``site_settings.smtp_config``."""
    import smtplib
    from email.message import EmailMessage

    def send(to, message, channel):
        msg = EmailMessage()
        msg["From"] = cfg.get("from") or cfg.get("user") or "no-reply@localhost"
        msg["To"] = to
        msg["Subject"] = (message.split("\n", 1)[0])[:90]
        msg.set_content(message)
        with smtplib.SMTP(cfg["host"], int(cfg["port"]), timeout=15) as smtp:
            if cfg.get("tls", True):
                smtp.starttls()
            if cfg.get("user"):
                smtp.login(cfg["user"], cfg.get("password", ""))
            smtp.send_message(msg)
    return send


def combined_sender(sms_sender, smtp_cfg=None):
    """Route e-mail to SMTP (``smtp_cfg``) and everything else to the tenant's SMS/WhatsApp connector."""
    mail = smtp_sender(smtp_cfg) if smtp_cfg else None
    if mail is None and sms_sender is None:
        return None

    def send(to, message, channel):
        if channel == "email":
            if mail is None:
                raise RuntimeError("SMTP is not configured")
            return mail(to, message, channel)
        if sms_sender is None:
            raise RuntimeError("no SMS connector configured")
        return sms_sender(to, message, channel)
    return send
