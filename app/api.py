"""Token-authenticated JSON API (/api/v1) for integrations between businesses.

Typical flows: a clinic pushes a lab order or prescription to an independent
lab/pharmacy running this system; the lab polls/receives the approved result.
"""
from datetime import date
from functools import wraps

from flask import Blueprint, current_app, g, jsonify, request

from app.core.access import store
from app.core.common import ServiceError, audit, new_id, now_iso, parse_number, short_code
from app.core.events import emit
from app.services import appointments as appt_svc
from app.services import integrations as integ
from app.services.lab import LabError, create_order, create_patient

api = Blueprint("api", __name__, url_prefix="/api/v1")


def error(message, status=400):
    return jsonify({"error": message}), status


def token_required(scope):
    def decorate(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            resolved = integ.authenticate(current_app.extensions["tenants"], request.headers.get("Authorization", ""))
            if resolved is None:
                return error("invalid or missing bearer token", 401)
            g.tenant, g.tenant_store, token = resolved
            if scope not in token["scopes"]:
                return error(f"token lacks scope {scope}", 403)
            g.token = token
            g.actor = {"id": None, "username": f"api:{token['name']}", "role": "api",
                       "org_id": token.get("org_id")}
            integ.touch_token(store(), token["id"])
            try:
                return view(*args, **kwargs)
            except (ServiceError, LabError) as exc:
                return error(str(exc), 422)
        return wrapped
    return decorate


def _patient_json(p):
    return {k: p.get(k) for k in ("id", "medical_record_number", "name", "gender",
                                  "date_of_birth", "phone", "national_id")}


def resolve_patient(payload):
    """Find by national_id/phone or create. Returns patient dict."""
    payload = payload or {}
    phone = str(payload.get("phone", "")).strip()
    national_id = str(payload.get("national_id", "")).strip()
    data = store().read()
    found = next((p for p in data["patients"]
                  if (national_id and p.get("national_id") == national_id) or (phone and p["phone"] == phone)), None)
    return found or create_patient(store(), {k: str(v) for k, v in payload.items() if v is not None}, g.actor)


@api.get("/patients")
@token_required("patients:read")
def patients_search():
    phone, nid = request.args.get("phone", ""), request.args.get("national_id", "")
    if not phone and not nid:
        return error("provide phone or national_id", 400)
    rows = [p for p in store().read()["patients"]
            if (phone and p["phone"] == phone) or (nid and p.get("national_id") == nid)]
    return jsonify({"data": [_patient_json(p) for p in rows]})


@api.post("/patients")
@token_required("patients:write")
def patients_upsert():
    return jsonify(_patient_json(resolve_patient(request.get_json(silent=True)))), 201


@api.get("/lab/tests")
@token_required("lab:read")
def lab_tests():
    return jsonify({"data": [{"code": t["code"], "name": t["name"], "price": t["price"],
                              "sample_type": t["sample_type"]}
                             for t in store().read()["tests"] if t["active"]]})


@api.post("/lab/orders")
@token_required("lab:write")
def lab_order_create():
    body = request.get_json(silent=True) or {}
    codes = body.get("test_codes") or []
    if not isinstance(codes, list) or not codes:
        return error("test_codes must be a non-empty list")
    data = store().read()
    by_code = {t["code"]: t for t in data["tests"] if t["active"]}
    unknown = [c for c in codes if c not in by_code]
    if unknown:
        return error(f"unknown test codes: {', '.join(map(str, unknown))}", 422)
    patient = resolve_patient(body.get("patient"))
    order = create_order(store(), patient["id"], [by_code[c]["id"] for c in dict.fromkeys(codes)],
                         g.actor, source="api")
    return jsonify({"number": order["number"], "status": order["status"], "total": order["total"]}), 201


@api.get("/lab/orders/<number>")
@token_required("lab:read")
def lab_order_get(number):
    data = store().read()
    order = next((o for o in data["orders"] if o["number"] == number), None)
    if order is None:
        return error("order not found", 404)
    body = {"number": order["number"], "status": order["status"], "approved_at": order.get("approved_at")}
    if order["status"] in {"معتمد", "مكتمل"}:
        body["results"] = [
            {"test": item["name"],
             "values": [{"name": c["name"], "value": next((r for r in data["results"] if r["order_id"] == order["id"]
                                                          and r["test_id"] == item["test_id"]), {}).get("values", {}).get(c["id"]),
                         "unit": c.get("unit"), "reference_range": c.get("reference_range")}
                        for c in item.get("result_template", [])] or
             next((r for r in data["results"] if r["order_id"] == order["id"] and r["test_id"] == item["test_id"]), {}).get("value")}
            for item in order["test_items"]]
    return jsonify(body)


@api.post("/prescriptions")
@token_required("prescriptions:write")
def prescription_create():
    body = request.get_json(silent=True) or {}
    raw_items = body.get("items") or []
    if not isinstance(raw_items, list) or not raw_items or len(raw_items) > 30:
        return error("items must be a list of 1-30 drugs")
    external_ref = str(body.get("external_ref", ""))[:80]
    if external_ref and any(r.get("external_ref") == external_ref and r.get("source") == "external"
                            for r in store().read()["prescriptions"]):
        return error("external_ref already received", 409)
    patient = resolve_patient(body.get("patient"))
    items = []
    for raw in raw_items:
        name = str(raw.get("drug_name", "")).strip()
        if not name:
            return error("every item needs drug_name")
        items.append({"drug_id": None, "drug_name": name[:160], "dose": str(raw.get("dose", ""))[:80],
                      "frequency": str(raw.get("frequency", ""))[:80],
                      "duration_days": int(parse_number(raw.get("duration_days", 1), "duration_days", 1, 365, 0)),
                      "quantity": parse_number(raw.get("quantity", 1), "quantity", 0.001, 10000, 3),
                      "instructions": str(raw.get("instructions", ""))[:200], "dispensed_quantity": 0.0})

    def op(data):
        rx = {"id": new_id(), "org_id": g.actor.get("org_id"), "number": short_code("RX"),
              "patient_id": patient["id"], "encounter_id": None, "provider_id": None, "status": "issued",
              "notes": f"وارد من {g.actor['username']} — {str(body.get('provider_name', ''))[:100]}",
              "created_at": now_iso(), "created_by": None, "source": "external",
              "external_ref": external_ref, "dispensed_at": None, "items": items}
        data["prescriptions"].append(rx)
        audit(data, g.actor, "prescription.received", rx["id"])
        emit(data, "prescription.created", {"number": rx["number"], "source": "external"})
        return rx
    rx = store().update(op)
    return jsonify({"number": rx["number"], "status": rx["status"]}), 201


@api.get("/prescriptions/<number>")
@token_required("prescriptions:read")
def prescription_get(number):
    rx = next((r for r in store().read()["prescriptions"] if r["number"] == number), None)
    if rx is None:
        return error("prescription not found", 404)
    return jsonify({"number": rx["number"], "status": rx["status"], "dispensed_at": rx["dispensed_at"],
                    "items": [{"drug_name": i["drug_name"], "quantity": i["quantity"],
                               "dispensed_quantity": i["dispensed_quantity"]} for i in rx["items"]]})


@api.get("/providers/<provider_id>/slots")
@token_required("appointments:read")
def provider_slots(provider_id):
    try:
        day = date.fromisoformat(request.args.get("date", ""))
    except ValueError:
        return error("date must be YYYY-MM-DD")
    return jsonify({"data": appt_svc.available_slots(store().read(), provider_id, day)})


@api.post("/appointments")
@token_required("appointments:write")
def appointment_create():
    body = request.get_json(silent=True) or {}
    patient = resolve_patient(body.get("patient"))
    appt = appt_svc.book(store(), {"patient_id": patient["id"], "provider_id": body.get("provider_id"),
                                   "start_at": body.get("start_at", ""), "kind": body.get("kind", "clinic"),
                                   "reason": body.get("reason", "")}, None, source="public")
    return jsonify({"id": appt["id"], "status": appt["status"], "start_at": appt["start_at"]}), 201


@api.get("/fhir/Patient/<patient_id>")
@token_required("fhir:read")
def fhir_patient(patient_id):
    patient = next((p for p in store().read()["patients"] if p["id"] == patient_id), None)
    return (jsonify(integ.fhir_patient(patient)) if patient else error("not found", 404))


@api.get("/fhir/DiagnosticReport")
@token_required("fhir:read")
def fhir_reports():
    data = store().read()
    patient_id = request.args.get("patient", "")
    orders = [o for o in data["orders"] if o["status"] in {"معتمد", "مكتمل"}
              and (not patient_id or o["patient_id"] == patient_id)]
    return jsonify({"resourceType": "Bundle", "type": "searchset", "total": len(orders),
                    "entry": [{"resource": integ.fhir_diagnostic_report(data, o)} for o in orders]})


@api.post("/lab/orders/<number>/results")
@token_required("lab:write")
def lab_results_submit(number):
    """Instrument/middleware pushes DRAFT results; a reviewer still approves in the UI."""
    from app.services.lab import enter_result
    body = request.get_json(silent=True) or {}
    submitted = body.get("results")
    if not isinstance(submitted, list) or not submitted:
        return error("results must be a non-empty list")
    data = store().read()
    order = next((o for o in data["orders"] if o["number"] == number), None)
    if order is None:
        return error("order not found", 404)
    by_code = {t["id"]: t["code"] for t in data["tests"]}
    saved = []
    for entry in submitted:
        item = next((i for i in order["test_items"] if by_code.get(i["test_id"]) == entry.get("test_code")), None)
        if item is None:
            return error(f"test_code {entry.get('test_code')!r} is not part of this order", 422)
        existing = any(r["order_id"] == order["id"] and r["test_id"] == item["test_id"] for r in data["results"])
        values = None
        if item.get("result_template"):
            names = {c["name"]: c["id"] for c in item["result_template"]}
            ids = {c["id"] for c in item["result_template"]}
            raw = entry.get("values") or {}
            values = {}
            for key, value in raw.items():
                comp_id = key if key in ids else names.get(key)
                if comp_id is None:
                    return error(f"unknown component {key!r} for {entry.get('test_code')}", 422)
                values[comp_id] = str(value)
        enter_result(store(), order["id"], item["test_id"], str(entry.get("value", "")), g.actor,
                     reason="instrument update" if existing else "", values=values)
        saved.append(entry["test_code"])
    return jsonify({"saved": saved, "status": "draft - awaiting reviewer approval"}), 201


@api.post("/payments/webhook")
def payments_webhook():
    """Payment provider -> app. Signed with HMAC-SHA256 (header X-Signature) using PAYMENTS_WEBHOOK_SECRET."""
    from app.services import payments, site_settings
    body = request.get_data()
    try:
        session_id, status, amount, reference, slug = payments.parse_webhook(body)  # parse only to find the tenant; verified below
    except ServiceError:
        return error("invalid signature", 401)
    tenant = current_app.extensions["tenants"].by_slug(slug)
    if tenant is None or tenant["status"] != "active":
        return error("invalid signature", 401)  # same answer as a bad signature: do not reveal which tenants exist
    tstore = current_app.extensions["tenants"].store_for(tenant)
    mode, _url, secret = site_settings.payments_config(tstore.read())
    if mode != "hosted" or not payments.verify(secret, body, request.headers.get("X-Signature", "")):
        return error("invalid signature", 401)
    try:
        outcome = {"paid": "paid", "failed": "failed", "cancelled": "cancelled"}.get(status)
        if outcome is None:
            return error("unknown status", 422)
        session = payments.complete_session(tstore, session_id, outcome, amount, reference, provider="hosted")
        if session["status"] == "needs_review" and str(session["reference"]).startswith("amount mismatch"):
            return error("amount does not match the session", 422)
    except ServiceError as exc:
        return error(str(exc), 422)
    return jsonify({"ok": True})
