"""Outbound event outbox. Called inside store transactions so an event exists
if and only if the business change was committed."""
from app.core.common import new_id, now_iso

EVENTS = (
    "patient.created", "appointment.created", "appointment.updated",
    "lab.order.created", "lab.result.approved", "prescription.created",
    "pharmacy.sale.completed", "invoice.paid",
)


def emit(data, event, payload):
    for sub in data["webhook_subscriptions"]:
        if sub.get("active") and (event in sub.get("events", []) or "*" in sub.get("events", [])):
            data["webhook_events"].append({
                "id": new_id(), "subscription_id": sub["id"], "event": event,
                "payload": payload, "status": "pending", "attempts": 0,
                "created_at": now_iso(), "delivered_at": None, "last_error": "",
            })
