"""API tokens, webhook subscriptions/delivery and FHIR-lite serialisation."""
import hashlib
import hmac
import ipaddress
import json
import socket
from urllib.parse import urlsplit

from app.core.common import ServiceError, audit, clean, find, new_id, new_secret, now_iso
from app.core.events import EVENTS

SCOPES = ("patients:read", "patients:write", "lab:read", "lab:write", "prescriptions:read",
          "prescriptions:write", "appointments:read", "appointments:write", "fhir:read")


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_token(store, values, actor):
    name = clean(values, "name", 80)
    scopes = [s for s in values.getlist("scopes") if s in SCOPES]
    if not name or not scopes:
        raise ServiceError("أدخل اسماً وحدد صلاحية واحدة على الأقل.")
    token = f"ak_{getattr(store, 'tenant_id', None) or '0'}.{new_secret(32)}"

    def op(data):
        record = {"id": new_id(), "org_id": actor.get("org_id"), "name": name, "token_hash": _hash(token),
                  "prefix": token[:8], "scopes": scopes, "active": True, "created_at": now_iso(),
                  "created_by": actor["id"], "last_used_at": None}
        data["api_tokens"].append(record)
        audit(data, actor, "api_token.created", record["id"])
        return record
    return store.update(op), token  # plaintext is shown once and never stored


def revoke_token(store, token_id, actor):
    def op(data):
        find(data["api_tokens"], token_id, "المفتاح")["active"] = False
        audit(data, actor, "api_token.revoked", token_id)
    return store.update(op)


def authenticate(manager, authorization_header):
    """Resolve ``Authorization: Bearer ak_<tenant>.<secret>`` to ``(tenant, store, token_record)`` or None.
    The token itself selects the tenant, so a key can never read another tenant's data."""
    if not authorization_header or not authorization_header.startswith("Bearer "):
        return None
    token = authorization_header[7:].strip()
    prefix, _, _ = token.partition(".")
    if not prefix.startswith("ak_"):
        return None
    tenant = manager.get(prefix[3:])
    if tenant is None or tenant["status"] != "active":
        return None
    store = manager.store_for(tenant)
    digest = _hash(token)
    record = next((t for t in store.read()["api_tokens"]
                   if t["active"] and hmac.compare_digest(t["token_hash"], digest)), None)
    return (tenant, store, record) if record else None


def touch_token(store, token_id):
    def op(data):
        for t in data["api_tokens"]:
            if t["id"] == token_id:
                t["last_used_at"] = now_iso()
    store.update(op)


def _is_public_host(hostname):
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def create_subscription(store, values, actor, allow_insecure=False):
    url = clean(values, "url", 300)
    parts = urlsplit(url)
    if parts.scheme != "https" and not (allow_insecure and parts.scheme == "http"):
        raise ServiceError("رابط الاستقبال يجب أن يبدأ بـ https://")
    if not parts.hostname or parts.username or parts.password:
        raise ServiceError("رابط الاستقبال غير صالح.")
    events = [e for e in values.getlist("events") if e in EVENTS]
    if not events:
        raise ServiceError("اختر حدثاً واحداً على الأقل.")
    secret = new_secret(24)

    def op(data):
        record = {"id": new_id(), "org_id": actor.get("org_id"), "url": url, "events": events,
                  "secret": secret, "active": True, "created_at": now_iso(), "created_by": actor["id"]}
        data["webhook_subscriptions"].append(record)
        audit(data, actor, "webhook.created", record["id"])
        return record
    return store.update(op)


def sign(secret, body: bytes):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def deliver_pending(store, send, allow_insecure=False, limit=100, max_attempts=5):
    """Deliver queued events. ``send(url, body, headers)`` must raise on failure."""
    data = store.read()
    subs = {s["id"]: s for s in data["webhook_subscriptions"]}
    pending = [e for e in data["webhook_events"]
               if e["status"] == "pending" and e["attempts"] < max_attempts][:limit]
    delivered = failed = 0
    for event in pending:
        sub = subs.get(event["subscription_id"])
        error = ""
        if not sub or not sub["active"]:
            error = "subscription inactive"
        else:
            host = urlsplit(sub["url"]).hostname
            if not (allow_insecure or _is_public_host(host)):
                error = "destination is not a public address"
            else:
                body = json.dumps({"id": event["id"], "event": event["event"], "created_at": event["created_at"],
                                   "data": event["payload"]}, ensure_ascii=False).encode()
                try:
                    send(sub["url"], body, {"Content-Type": "application/json",
                                            "X-Absher-Event": event["event"],
                                            "X-Absher-Signature": sign(sub["secret"], body)})
                except Exception as exc:  # noqa: BLE001 - recorded, retried later
                    error = str(exc)[:200]

        def op(d, event_id=event["id"], error=error):
            record = find(d["webhook_events"], event_id, "الحدث")
            record["attempts"] += 1
            if error:
                record["last_error"] = error
                if record["attempts"] >= max_attempts:
                    record["status"] = "failed"
            else:
                record.update(status="delivered", delivered_at=now_iso(), last_error="")
        store.update(op)
        failed, delivered = (failed + 1, delivered) if error else (failed, delivered + 1)
    return {"delivered": delivered, "failed": failed}


def http_send(url, body, headers):
    import urllib.request
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - scheme validated
        if response.status >= 300:
            raise RuntimeError(f"HTTP {response.status}")


# ----------------------------------------------------------------- FHIR-lite
def fhir_patient(patient):
    resource = {
        "resourceType": "Patient", "id": patient["id"],
        "identifier": [{"system": "urn:absher:mrn", "value": patient["medical_record_number"]}],
        "name": [{"text": patient["name"]}],
        "gender": {"ذكر": "male", "أنثى": "female"}.get(patient.get("gender"), "unknown"),
        "telecom": [{"system": "phone", "value": patient["phone"]}],
    }
    if patient.get("national_id"):
        resource["identifier"].append({"system": "urn:absher:national-id", "value": patient["national_id"]})
    if patient.get("date_of_birth"):
        resource["birthDate"] = patient["date_of_birth"]
    return resource


def fhir_diagnostic_report(data, order):
    """Approved lab order -> DiagnosticReport with contained Observations (values as strings)."""
    observations = []
    for item in order["test_items"]:
        result = next((r for r in data["results"] if r["order_id"] == order["id"] and r["test_id"] == item["test_id"]), None)
        if not result:
            continue
        components = item.get("result_template") or []
        if components:
            for comp in components:
                observations.append({
                    "resourceType": "Observation", "id": f"{result['id']}-{comp['id']}", "status": "final",
                    "code": {"text": f"{item['name']} — {comp['name']}"},
                    "valueString": f"{result.get('values', {}).get(comp['id'], '')} {comp.get('unit', '')}".strip(),
                    "note": [{"text": f"reference: {comp.get('reference_range', '')}"}] if comp.get("reference_range") else [],
                })
        else:
            observations.append({"resourceType": "Observation", "id": result["id"], "status": "final",
                                 "code": {"text": item["name"]}, "valueString": result.get("value", "")})
    return {
        "resourceType": "DiagnosticReport", "id": order["id"], "status": "final",
        "identifier": [{"system": "urn:absher:lab-order", "value": order["number"]}],
        "code": {"text": "Laboratory report"}, "subject": {"reference": f"Patient/{order['patient_id']}"},
        "issued": order.get("approved_at"), "contained": observations,
        "result": [{"reference": f"#{o['id']}"} for o in observations],
    }
