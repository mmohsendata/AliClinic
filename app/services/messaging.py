"""Secure patient <-> care-team messages (text only, no attachments, not for emergencies)."""
from app.core.common import ServiceError, audit, clean, find, new_id, now_iso
from app.services import notifications

MAX_BODY = 2000
CLINICAL = {"doctor", "nurse"}


def _msg(role, sender_id, name, body):
    return {"id": new_id(), "sender_role": role, "sender_id": sender_id, "sender_name": name, "body": body, "at": now_iso()}


def _body(text):
    text = (text or "").strip()
    if not text:
        raise ServiceError("اكتب نص الرسالة.")
    if len(text) > MAX_BODY:
        raise ServiceError(f"الرسالة أطول من {MAX_BODY} حرفاً.")
    return text


def start_thread(store, patient_id, provider_id, subject, body, actor):
    subject = clean({"s": subject}, "s", 120)
    if not subject:
        raise ServiceError("اكتب عنوان الرسالة.")
    body = _body(body)

    def op(data):
        patient = find(data["patients"], patient_id, "المريض")
        if provider_id:
            prof = find(data["provider_profiles"], provider_id, "الطبيب")
            if prof["kind"] not in CLINICAL or not (prof["published"] and prof["verification_status"] == "verified"):
                raise ServiceError("لا يمكن مراسلة هذا الطبيب.")
        at = now_iso()
        thread = {"id": new_id(), "patient_id": patient_id, "provider_id": provider_id or None, "subject": subject,
                  "status": "open", "created_at": at, "last_at": at, "last_sender": "patient", "patient_unread": 0,
                  "staff_unread": 1, "messages": [_msg("patient", actor["id"], patient["name"], body)]}
        data["message_threads"].append(thread)
        audit(data, actor, "message.thread_started", thread["id"])
        return thread
    return store.update(op)


def patient_reply(store, thread_id, patient_id, body, actor):
    body = _body(body)

    def op(data):
        t = find(data["message_threads"], thread_id, "المحادثة")
        if t["patient_id"] != patient_id:
            raise ServiceError("المحادثة غير موجودة.")
        patient = find(data["patients"], patient_id, "المريض")
        t["messages"].append(_msg("patient", actor["id"], patient["name"], body))
        t.update(status="open", last_at=now_iso(), last_sender="patient", staff_unread=t["staff_unread"] + 1)
        return t
    return store.update(op)


def can_handle(user, thread, data):
    if user["role"] == "admin":
        return True
    if user["role"] == "receptionist":
        return thread["provider_id"] is None
    if user["role"] in CLINICAL:
        mine = next((p["id"] for p in data["provider_profiles"] if p["user_id"] == user["id"]), None)
        return bool(mine) and thread["provider_id"] == mine
    return False


def staff_reply(store, thread_id, body, actor):
    body = _body(body)

    def op(data):
        t = find(data["message_threads"], thread_id, "المحادثة")
        if not can_handle(actor, t, data):
            raise ServiceError("ليست لديك صلاحية على هذه المحادثة.")
        t["messages"].append(_msg("staff", actor["id"], actor.get("display_name") or actor["username"], body))
        t.update(last_at=now_iso(), last_sender="staff", patient_unread=t["patient_unread"] + 1, staff_unread=0)
        notifications.notify_patient(data, t["patient_id"], "message", t["id"],
                                     f"لديك رسالة جديدة بخصوص «{t['subject']}». افتح بوابة المريض للاطلاع عليها.",
                                     "رسالة جديدة")
        audit(data, actor, "message.replied", t["id"])
        return t
    return store.update(op)


def set_status(store, thread_id, status, actor):
    if status not in ("open", "closed"):
        raise ServiceError("حالة غير صالحة.")

    def op(data):
        t = find(data["message_threads"], thread_id, "المحادثة")
        if not can_handle(actor, t, data):
            raise ServiceError("ليست لديك صلاحية على هذه المحادثة.")
        t["status"] = status
        return t
    return store.update(op)


def mark_read(store, thread_id, side, patient_id=None, actor=None):
    def op(data):
        t = find(data["message_threads"], thread_id, "المحادثة")
        if side == "patient":
            if t["patient_id"] != patient_id:
                raise ServiceError("المحادثة غير موجودة.")
            t["patient_unread"] = 0
        elif can_handle(actor, t, data):
            t["staff_unread"] = 0
    store.update(op)


def staff_threads(data, user):
    rows = [t for t in data["message_threads"] if can_handle(user, t, data)]
    return sorted(rows, key=lambda t: t["last_at"], reverse=True)


def staff_unread(data, user):
    return sum(1 for t in staff_threads(data, user) if t["staff_unread"] > 0)


def patient_unread(data, patient_id):
    return sum(1 for t in data["message_threads"] if t["patient_id"] == patient_id and t["patient_unread"] > 0)
