"""Reservations for clinic visits, lab collection slots and pharmacy pick-ups."""
from datetime import datetime, timedelta

from app.core.common import ServiceError, audit, clean, find, new_id, now_iso
from app.core.events import emit
from app.services import notifications

KINDS = {"clinic": "زيارة عيادة", "lab": "سحب عينة", "pharmacy": "استلام دواء",
         "lab_home": "سحب عينة منزلي", "home_visit": "زيارة طبيب منزلية"}
HOME_KINDS = {"lab_home", "home_visit"}
LAB_KINDS = {"lab", "lab_home"}
# Walk-in lab collection has no provider calendar: fixed hours with a per-slot capacity.
LAB_HOURS = ("08:00", "20:00")
LAB_STEP_MINUTES = 30
LAB_CAPACITY = {"lab": 4, "lab_home": 2}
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


def lab_slots(data, day, kind="lab", now=None):
    """Free collection times for a lab visit; each slot holds ``LAB_CAPACITY[kind]`` bookings."""
    now = now or datetime.now()
    step = timedelta(minutes=LAB_STEP_MINUTES)
    cursor = datetime.combine(day, datetime.strptime(LAB_HOURS[0], "%H:%M").time())
    end = datetime.combine(day, datetime.strptime(LAB_HOURS[1], "%H:%M").time())
    booked = {}
    for a in data["appointments"]:
        if a["kind"] == kind and a["status"] in ACTIVE and a["start_at"].startswith(day.isoformat()):
            booked[a["start_at"]] = booked.get(a["start_at"], 0) + 1
    slots = []
    while cursor + step <= end:
        text = cursor.strftime(FMT)
        if cursor > now and booked.get(text, 0) < LAB_CAPACITY.get(kind, 1):
            slots.append(text)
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
    address = clean(values, "address", 300)
    if kind in HOME_KINDS and not address:
        raise ServiceError("أدخل عنوان الزيارة المنزلية.")
    raw_tests = values.getlist("requested_tests") if hasattr(values, "getlist") else (values.get("requested_tests") or [])
    requested = [t for t in dict.fromkeys(raw_tests) if t]
    if len(requested) > 30:
        raise ServiceError("عدد التحاليل المطلوبة أكبر من المسموح.")
    outside = source in ("public", "patient")

    def op(data):
        find(data["patients"], patient_id, "المريض")
        minutes = 20
        if provider_id:
            profile = find(data["provider_profiles"], provider_id, "مقدم الخدمة")
            minutes = profile.get("slot_minutes") or 20
            if outside and not (profile["published"] and profile["verification_status"] == "verified"):
                raise ServiceError("مقدم الخدمة غير متاح للحجز.")
            if kind == "home_visit" and not profile.get("offers_home_visits"):
                raise ServiceError("مقدم الخدمة لا يقدّم زيارات منزلية.")
            if kind == "home_visit" and profile["kind"] not in ("doctor", "nurse"):
                raise ServiceError("نوع الحجز لا يناسب مقدم الخدمة.")
            if values.get("start_at") not in available_slots(data, provider_id, start.date(), now):
                raise ServiceError("هذا الموعد غير متاح. اختر وقتاً آخر.")
        elif kind == "home_visit":
            raise ServiceError("اختر طبيباً للزيارة المنزلية.")
        elif start <= now:
            raise ServiceError("لا يمكن الحجز في وقت مضى.")
        elif outside and kind in LAB_KINDS:
            if values.get("start_at") not in lab_slots(data, start.date(), kind, now):
                raise ServiceError("هذا الموعد غير متاح. اختر وقتاً آخر.")
            minutes = LAB_STEP_MINUTES
        if requested:
            valid = {t["id"] for t in data["tests"] if t["active"] and t.get("template_approved", True)}
            if any(t not in valid for t in requested):
                raise ServiceError("أحد التحاليل المطلوبة غير متاح.")
        if requested and kind not in LAB_KINDS:
            raise ServiceError("التحاليل تُطلب مع حجوزات المختبر فقط.")
        end = start + timedelta(minutes=minutes)
        if any(a["patient_id"] == patient_id and a["status"] in ACTIVE
               and _overlaps(start, end, parse_dt(a["start_at"]), parse_dt(a["end_at"]))
               for a in data["appointments"]):
            raise ServiceError("لدى المريض موعد آخر في الوقت نفسه.")
        appointment = {
            "id": new_id(), "org_id": data["organizations"][0]["id"] if data["organizations"] else None,
            "kind": kind, "patient_id": patient_id, "provider_id": provider_id,
            "start_at": start.strftime(FMT), "end_at": end.strftime(FMT),
            "status": "requested" if outside else "confirmed",
            "reason": reason, "source": source, "created_at": now_iso(),
            "created_by": actor["id"] if actor else None, "cancelled_reason": "", "encounter_id": None,
            "address": address, "requested_tests": requested, "order_id": None,
        }
        data["appointments"].append(appointment)
        when = start.strftime("%Y-%m-%d %H:%M")
        if outside:
            notifications.notify_patient(data, patient_id, "appointment", appointment["id"],
                                         f"استلمنا طلب حجزك ({KINDS[kind]}) بتاريخ {when}. سنؤكده قريباً.", "طلب حجز")
        else:
            notifications.notify_patient(data, patient_id, "appointment", appointment["id"],
                                         f"تم تأكيد موعدك ({KINDS[kind]}) بتاريخ {when}.", "تأكيد موعد")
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
        if status in ("confirmed", "cancelled") and (actor or {}).get("role") != "patient":
            text = {"confirmed": "تم تأكيد موعدك", "cancelled": "تم إلغاء موعدك"}[status]
            notifications.notify_patient(data, appt["patient_id"], "appointment", appointment_id,
                                         f"{text} ({KINDS[appt['kind']]}) بتاريخ {appt['start_at'].replace('T', ' ')}.",
                                         "تحديث الموعد")
        audit(data, actor, f"appointment.{status}", appointment_id)
        emit(data, "appointment.updated", {"id": appt["id"], "status": status})
        return appt
    return store.update(op)
