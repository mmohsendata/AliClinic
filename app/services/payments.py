"""Online payment of invoices by patients.

Modes (env ``PAYMENTS_MODE``):
* ``off``      - the pay button is hidden (default).
* ``sandbox``  - a built-in simulated checkout page. No real money moves; for demos and testing only.
* ``hosted``   - the patient is redirected to ``PAYMENTS_CHECKOUT_URL?session=<id>&amount=<n>&return=<url>``. Your payment
                 provider (or a small bridge in front of it) reports the outcome by POSTing JSON to
                 ``/api/v1/payments/webhook`` with header ``X-Signature: hex(HMAC_SHA256(PAYMENTS_WEBHOOK_SECRET, body))``.
No card data ever touches this application. A session pays the invoice's full remaining balance.
"""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

from app.core.common import ServiceError, audit, find, new_id, now_iso
from app.services import billing, notifications

MODES = ("off", "sandbox", "hosted")
TTL_MINUTES = 60
SYSTEM_ACTOR = {"id": None, "username": "online-payment", "role": "system"}


def sign(secret, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify(secret, body: bytes, header: str) -> bool:
    return bool(secret) and hmac.compare_digest(sign(secret, body), (header or "").strip().lower())


def _now():
    return datetime.now(timezone.utc)


def create_session(store, patient_id, invoice_id, provider):
    if provider not in ("sandbox", "hosted"):
        raise ServiceError("الدفع الإلكتروني غير مفعّل.")

    def op(data):
        invoice = find(data["invoices"], invoice_id, "الفاتورة")
        if invoice["patient_id"] != patient_id:
            raise ServiceError("الفاتورة غير موجودة.")
        due = round(invoice["total"] - invoice["paid"], 2)
        if due <= 0:
            raise ServiceError("الفاتورة مسددة بالكامل.")
        now = _now()
        for s in data["payment_sessions"]:  # reuse a live session instead of piling up new ones
            if s["invoice_id"] == invoice_id and s["status"] == "pending" and datetime.fromisoformat(s["expires_at"]) > now \
                    and abs(s["amount"] - due) < 0.001:
                return s
        session = {"id": new_id(), "invoice_id": invoice_id, "patient_id": patient_id, "amount": due, "status": "pending",
                   "provider": provider, "reference": "", "created_at": now_iso(),
                   "expires_at": (now + timedelta(minutes=TTL_MINUTES)).isoformat(timespec="seconds"), "paid_at": None}
        data["payment_sessions"].append(session)
        audit(data, None, "payment.session_created", session["id"])
        return session
    return store.update(op)


def complete_session(store, session_id, outcome, amount=None, reference="", provider=None):
    """Apply the provider's verdict. Idempotent: a paid session is never charged twice."""
    if outcome not in ("paid", "failed", "cancelled"):
        raise ServiceError("نتيجة غير صالحة.")

    def op(data):
        s = find(data["payment_sessions"], session_id, "جلسة الدفع")
        if provider and s["provider"] != provider:
            raise ServiceError("جلسة الدفع غير صالحة.")
        if s["status"] in ("paid", "needs_review"):
            return s
        if outcome != "paid":
            if s["status"] == "pending":
                s["status"] = outcome
            return s
        try:
            paid_amount = None if amount is None else float(amount)
        except (TypeError, ValueError) as exc:
            raise ServiceError("المبلغ غير صالح.") from exc
        if paid_amount is not None and abs(paid_amount - s["amount"]) > 0.001:
            s.update(status="needs_review", reference=f"amount mismatch: {amount}")
            audit(data, SYSTEM_ACTOR, "payment.amount_mismatch", s["id"])
            return s  # persisted for staff review (raising would roll the change back)
        invoice = find(data["invoices"], s["invoice_id"], "الفاتورة")
        try:
            billing.apply_payment_in(data, invoice["id"], s["amount"], "online", reference or s["id"][:8], SYSTEM_ACTOR)
        except ServiceError:
            s.update(status="needs_review", reference=(reference or "")[:80])  # paid elsewhere meanwhile: staff must refund
            audit(data, SYSTEM_ACTOR, "payment.needs_review", s["id"])
            return s
        s.update(status="paid", paid_at=now_iso(), reference=(reference or "")[:80])
        notifications.notify_patient(data, s["patient_id"], "payment", s["id"],
                                     f"تم استلام دفعتك بمبلغ {s['amount']:.2f} للفاتورة {invoice['number']}. شكراً لك.",
                                     "تم استلام الدفعة")
        return s
    return store.update(op)


def expire_old(store):
    now = _now()

    def op(data):
        n = 0
        for s in data["payment_sessions"]:
            if s["status"] == "pending" and datetime.fromisoformat(s["expires_at"]) <= now:
                s["status"] = "expired"
                n += 1
        return n
    return store.update(op)


def parse_webhook(body: bytes):
    try:
        payload = json.loads(body.decode())
        if not isinstance(payload, dict) or not isinstance(payload.get("session_id"), str) \
                or not isinstance(payload.get("tenant", "default"), str) or not isinstance(payload.get("status", "paid"), str):
            raise ValueError("bad payload")
        return payload["session_id"], payload.get("status", "paid"), payload.get("amount"), str(payload.get("reference", ""))[:80], \
            payload.get("tenant", "default")
    except (ValueError, KeyError, AttributeError, TypeError) as exc:
        raise ServiceError("طلب غير صالح.") from exc
