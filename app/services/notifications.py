"""Reminder/notification outbox. Messages are queued transactionally and delivered by a
pluggable sender (HTTPS gateway webhook) so any SMS/WhatsApp provider can be attached."""
import json
from datetime import datetime, timedelta

from app.core.common import find, new_id, now_iso
from app.services.appointments import ACTIVE, FMT, parse_dt

TEMPLATE = "تذكير: لديك موعد {when} في {org}. للإلغاء أو التعديل تواصل معنا: {phone}"


def queue_appointment_reminders(store, hours_ahead=24, now=None):
    """Queue one reminder per upcoming active appointment (idempotent)."""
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
