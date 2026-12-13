"""Reservations for clinic visits, lab collection slots and pharmacy pick-ups."""
from datetime import datetime, timedelta

from app.core.common import ServiceError, audit, clean, find, new_id, now_iso
from app.core.events import emit

KINDS = {"clinic": "زيارة عيادة", "lab": "سحب عينة", "pharmacy": "استلام دواء"}
ACTIVE = {"requested", "confirmed", "checked_in"}
STATUSES = {"requested", "confirmed", "checked_in", "completed", "cancelled", "no_show"}
FMT = "%Y-%m-%dT%H:%M"


def parse_dt(text, label="الموعد"):
    try:
        return datetime.strptime(text, FMT)
    except (TypeError, ValueError) as exc:
        raise ServiceError(f"{label} غير صالح.") from exc


def _overlaps(a_start, a_end, b_start, b_end):
    return a_start < b_end and b_start < a_end


def available_slots(data, provider_id, day, now=None):
    """Free slot start times (``YYYY-MM-DDTHH:MM``) for a provider on ``day`` (date)."""
    profile = find(data["provider_profiles"], provider_id, "مقدم الخدمة")
    now = now or datetime.now()
    windows = profile.get("weekly_hours", {}).get(str(day.weekday()), [])
    step = timedelta(minutes=profile.get("slot_minutes") or 20)
    taken = [
        (parse_dt(a["start_at"]), parse_dt(a["end_at"])) for a in data["appointments"]
        if a["provider_id"] == provider_id and a["status"] in ACTIVE
        and a["start_at"].startswith(day.isoformat())
    ]
    slots = []
    for start_text, end_text in windows:
        cursor = datetime.combine(day, datetime.strptime(start_text, "%H:%M").time())
        end = datetime.combine(day, datetime.strptime(end_text, "%H:%M").time())
        while cursor + step <= end:
            if cursor > now and not any(_overlaps(cursor, cursor + step, s, e) for s, e in taken):
                slots.append(cursor.strftime(FMT))
            cursor += step
    return slots


def book(store, values, actor=None, source="staff", now=None):
    kind = values.get("kind", "clinic")
    if kind not in KINDS:
        raise ServiceError("نوع الحجز غير صالح.")
    start = parse_dt(values.get("start_at", ""))
    reason = clean(values, "reason", 300)
    patient_id, provider_id = values.get("patient_id", ""), values.get("provider_id", "") or None
    now = now or datetime.now()

    def op(data):
        find(data["patients"], patient_id, "المريض")
        minutes = 20
        if provider_id:
            profile = find(data["provider_profiles"], provider_id, "مقدم الخدمة")
            minutes = profile.get("slot_minutes") or 20
            if source == "public" and not (profile["published"] and profile["verification_status"] == "verified"):
                raise ServiceError("مقدم الخدمة غير متاح للحجز.")
            if values.get("start_at") not in available_slots(data, provider_id, start.date(), now):
                raise ServiceError("هذا الموعد غير متاح. اختر وقتاً آخر.")
        elif start <= now:
            raise ServiceError("لا يمكن الحجز في وقت مضى.")
        end = start + timedelta(minutes=minutes)
        if any(a["patient_id"] == patient_id and a["status"] in ACTIVE
               and _overlaps(start, end, parse_dt(a["start_at"]), parse_dt(a["end_at"]))
               for a in data["appointments"]):
            raise ServiceError("لدى المريض موعد آخر في الوقت نفسه.")
        appointment = {
            "id": new_id(), "org_id": data["organizations"][0]["id"] if data["organizations"] else None,
            "kind": kind, "patient_id": patient_id, "provider_id": provider_id,
            "start_at": start.strftime(FMT), "end_at": end.strftime(FMT),
            "status": "requested" if source == "public" else "confirmed",
            "reason": reason, "source": source, "created_at": now_iso(),
            "created_by": actor["id"] if actor else None, "cancelled_reason": "", "encounter_id": None,
        }
        data["appointments"].append(appointment)
        audit(data, actor, "appointment.created", appointment["id"])
        emit(data, "appointment.created", {"id": appointment["id"], "kind": kind,
                                           "start_at": appointment["start_at"]})
        return appointment
    return store.update(op)


def set_status(store, appointment_id, status, actor, reason=""):
    if status not in STATUSES:
        raise ServiceError("حالة الموعد غير صالحة.")

    def op(data):
        appt = find(data["appointments"], appointment_id, "الموعد")
        if appt["status"] in {"completed", "cancelled", "no_show"}:
            raise ServiceError("الموعد مغلق ولا يمكن تغيير حالته.")
        if status == "cancelled" and not reason.strip():
            raise ServiceError("اكتب سبب الإلغاء.")
        appt["status"] = status
        if status == "cancelled":
            appt["cancelled_reason"] = reason.strip()[:300]
        audit(data, actor, f"appointment.{status}", appointment_id)
        emit(data, "appointment.updated", {"id": appt["id"], "status": status})
        return appt
    return store.update(op)
