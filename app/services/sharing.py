"""Patient-facing secure result links: random token, expiry, identity check, revocable."""
import hashlib
from datetime import datetime, timedelta, timezone

from app.core.common import ServiceError, audit, find, new_id, new_secret, now_iso
from app.core.security import rate_limited

APPROVED = {"معتمد", "مكتمل"}


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_share(store, order_id, actor, days=14):
    token = new_secret(24)

    def op(data):
        order = find(data["orders"], order_id, "الطلب")
        if order["status"] not in APPROVED:
            raise ServiceError("لا يمكن مشاركة تقرير قبل اعتماد النتائج.")
        record = {"id": new_id(), "order_id": order_id, "token_hash": _hash(token),
                  "expires_at": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds"),
                  "created_by": actor["id"], "created_at": now_iso(), "views": 0, "revoked": False}
        data["report_shares"].append(record)
        audit(data, actor, "report.share_created", record["id"])
        return record
    store.update(op)
    return token


def revoke_shares(store, order_id, actor):
    def op(data):
        for share in data["report_shares"]:
            if share["order_id"] == order_id:
                share["revoked"] = True
        audit(data, actor, "report.share_revoked", order_id)
    store.update(op)


def _identity_ok(patient, proof):
    proof = (proof or "").strip()
    if not proof:
        return False
    if patient.get("date_of_birth") and proof == patient["date_of_birth"]:
        return True
    digits = "".join(ch for ch in patient["phone"] if ch.isdigit())
    return len(proof) == 4 and proof.isdigit() and digits.endswith(proof)


def open_share(store, token, proof, now=None):
    """Return ``(order_id)`` if token valid and identity proven; raises ServiceError otherwise."""
    digest = _hash(token)
    if rate_limited(store, f"share:{digest[:16]}", 6, 60):
        raise ServiceError("محاولات كثيرة. حاول لاحقاً.")
    now = now or datetime.now(timezone.utc)

    def op(data):
        share = next((s for s in data["report_shares"] if s["token_hash"] == digest), None)
        if share is None or share["revoked"] or datetime.fromisoformat(share["expires_at"]) < now:
            raise ServiceError("الرابط غير صالح أو منتهي.")
        order = find(data["orders"], share["order_id"], "الطلب")
        patient = find(data["patients"], order["patient_id"], "المريض")
        if not _identity_ok(patient, proof):
            raise ServiceError("بيانات التحقق غير صحيحة.")
        share["views"] += 1
        audit(data, None, "report.share_viewed", share["id"])
        return order["id"]
    return store.update(op)
