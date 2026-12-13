"""Helpers shared by every module (lab, clinic, pharmacy, core)."""
import math
import secrets
from datetime import datetime, timezone
from uuid import uuid4


class ServiceError(ValueError):
    """A user-correctable business rule violation (message is shown in Arabic)."""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id():
    return str(uuid4())


def short_code(prefix, length=5):
    return f"{prefix}-{datetime.now().strftime('%Y%m%d')}-{uuid4().hex[:length].upper()}"


def audit(data, actor, action, record_id):
    data["audit_logs"].append({
        "id": new_id(),
        "actor_id": actor["id"] if actor else None,
        "actor_name": actor["username"] if actor else "system",
        "action": action,
        "record_id": record_id,
        "at": now_iso(),
    })


def find(records, record_id, label):
    record = next((item for item in records if item["id"] == record_id), None)
    if record is None:
        raise ServiceError(f"{label} غير موجود.")
    return record


def parse_number(value, label, minimum=None, maximum=None, places=2):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ServiceError(f"{label} يجب أن يكون رقماً.") from exc
    if not math.isfinite(number):
        raise ServiceError(f"{label} يجب أن يكون رقماً صالحاً.")
    if minimum is not None and number < minimum:
        raise ServiceError(f"{label} يجب ألا يقل عن {minimum}.")
    if maximum is not None and number > maximum:
        raise ServiceError(f"{label} يجب ألا يزيد عن {maximum}.")
    return round(number, places)


def clean(values, key, limit=200):
    text = (values.get(key, "") or "").strip()
    if len(text) > limit:
        raise ServiceError("أحد الحقول أطول من المسموح.")
    return text


def split_list(text, limit=50):
    """Split a comma/newline separated string into a de-duplicated list."""
    items = [part.strip() for chunk in (text or "").splitlines() for part in chunk.split("،") for part in part.split(",")]
    items = [item for item in dict.fromkeys(items) if item]
    if len(items) > limit:
        raise ServiceError("عدد العناصر أكبر من المسموح.")
    return items


def new_secret(nbytes=32):
    return secrets.token_urlsafe(nbytes)
