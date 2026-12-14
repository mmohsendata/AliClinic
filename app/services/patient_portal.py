"""Patient self-service: accounts, consent grants, pharmacy requests, history and result trends.

Rules worth knowing:
* A patient account is a ``users`` row with role ``patient`` and a ``patient_id``; it can only ever see its own data
  (every portal query filters on that id; there is no way to pass another patient's id).
* Doctors and nurses see the clinical record of a patient *who has a portal account* only with the patient's consent
  (an active grant), or while they have an active appointment / open encounter with that patient. Patients without a
  portal account keep the previous behaviour.
"""
import secrets
from datetime import datetime, timedelta, timezone

from werkzeug.security import generate_password_hash

from app.core.common import ServiceError, audit, clean, find, new_id, now_iso, short_code
from app.services import accounts, notifications
from app.services.appointments import ACTIVE

SCOPES = {"profile": "الملف الطبي والقياسات الحيوية", "visits": "الزيارات والوصفات", "labs": "نتائج التحاليل"}
GRANT_DAYS = {7: "أسبوع", 30: "شهر", 90: "3 أشهر", 365: "سنة"}
CLINICAL_ROLES = {"doctor", "nurse"}
ALL_SCOPES = frozenset(SCOPES)
REQUEST_FINAL = {"completed", "rejected", "cancelled"}


def _now():
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ accounts
def portal_user(data, patient_id):
    return next((u for u in data["users"] if u.get("patient_id") == patient_id and u["role"] == "patient"), None)


def _unique_username(data, base):
    name, n = base, 1
    taken = {u["username"].casefold() for u in data["users"]}
    while name.casefold() in taken:
        n += 1
        name = f"{base}{n}"
    return name


def _new_user(data, patient, username, password, must_change):
    user = {
        "id": new_id(), "org_id": patient.get("org_id"), "username": username,
        "password_hash": generate_password_hash(password), "role": "patient", "active": True,
        "must_change_password": must_change, "display_name": patient["name"], "email": patient.get("email", ""),
        "phone": patient.get("phone", ""), "approval_status": "approved", "created_at": now_iso(),
        "patient_id": patient["id"],
    }
    data["users"].append(user)
    return user


def create_portal_account(store, patient_id, actor):
    """Staff creates a login for an existing patient. Returns (user, one-time password)."""
    password = secrets.token_urlsafe(10) + "aA1"

    def op(data):
        patient = find(data["patients"], patient_id, "المريض")
        if portal_user(data, patient_id):
            raise ServiceError("لدى المريض حساب بالفعل. استخدم «إعادة تعيين كلمة المرور».")
        user = _new_user(data, patient, _unique_username(data, patient["medical_record_number"].lower()),
                         password, True)
        audit(data, actor, "patient.portal_account_created", patient_id)
        return user
    return store.update(op), password


def reset_portal_password(store, patient_id, actor):
    password = secrets.token_urlsafe(10) + "aA1"

    def op(data):
        user = portal_user(data, patient_id)
        if user is None:
            raise ServiceError("لا يوجد حساب لهذا المريض.")
        user.update({"password_hash": generate_password_hash(password), "must_change_password": True,
                     "active": True, "session_version": user.get("session_version", 0) + 1})
        audit(data, actor, "patient.portal_password_reset", patient_id)
        return user
    return store.update(op), password


def register_patient(store, values):
    """Public self-registration. mode=claim links an existing record (MRN + phone [+ national id]);
    mode=new creates the patient record too."""
    from app.services.lab import create_patient
    username = clean(values, "username", 80)
    accounts._validate_credentials(username, values.get("password", ""), values.get("confirm_password", ""))
    mode = values.get("mode", "claim")
    phone = clean(values, "phone", 30)

    if mode == "new":
        if not clean(values, "name", 120) or not phone:
            raise ServiceError("الاسم ورقم الهاتف مطلوبان.")
        if not values.get("date_of_birth", "").strip():
            raise ServiceError("تاريخ الميلاد مطلوب.")
        before = store.read()
        if any(u["username"].casefold() == username.casefold() for u in before["users"]):
            raise ServiceError("اسم المستخدم مستخدم بالفعل.")
        if any(p["phone"] == phone for p in before["patients"]):
            raise ServiceError("رقم الهاتف مسجل لدينا. اختر «لدي ملف بالفعل» وأدخل رقم ملفك.")
        patient = create_patient(store, {**{k: values.get(k, "") for k in (
            "name", "english_name", "gender", "date_of_birth", "national_id", "email", "address")},
            "phone": phone}, None)
        patient_id = patient["id"]
    else:
        mrn = clean(values, "mrn", 40).upper()

        def check(data):
            patient = next((p for p in data["patients"] if p["medical_record_number"].upper() == mrn), None)
            nid = clean(values, "national_id", 40)
            ok = (patient and patient["phone"] == phone
                  and (not patient.get("national_id") or patient["national_id"] == nid))
            if not ok:  # one message for every mismatch: no hint about which field was wrong
                raise ServiceError("البيانات لا تطابق أي ملف. تأكد من رقم الملف والهاتف"
                                   " (ورقم الهوية إن كان مسجلاً) أو راجع المنشأة.")
            if portal_user(data, patient["id"]):
                raise ServiceError("لهذا الملف حساب بالفعل. سجّل الدخول أو اطلب إعادة تعيين كلمة المرور من المنشأة.")
            return patient["id"]
        patient_id = store.update(check)

    def op(data):
        if any(u["username"].casefold() == username.casefold() for u in data["users"]):
            raise ServiceError("اسم المستخدم مستخدم بالفعل.")
        if portal_user(data, patient_id):
            raise ServiceError("لهذا الملف حساب بالفعل.")
        patient = find(data["patients"], patient_id, "المريض")
        user = _new_user(data, patient, username, values["password"], False)
        audit(data, None, "patient.self_registered:" + mode, patient_id)
        return user
    return store.update(op)


def update_contact(store, patient_id, values, actor):
    phone = clean(values, "phone", 30)
    if not phone:
        raise ServiceError("رقم الهاتف مطلوب.")

    def op(data):
        patient = find(data["patients"], patient_id, "المريض")
        if any(p["phone"] == phone and p["id"] != patient_id for p in data["patients"]):
            raise ServiceError("رقم الهاتف مستخدم في ملف آخر.")
        patient.update({"phone": phone, "email": clean(values, "email", 120), "address": clean(values, "address", 200),
                        "emergency_contact": clean(values, "emergency_contact", 120)})
        for user in data["users"]:
            if user.get("patient_id") == patient_id:
                user["phone"], user["email"] = patient["phone"], patient["email"]
        audit(data, actor, "patient.contact_updated", patient_id)
        return patient
    return store.update(op)


def update_preferences(store, patient_id, values, actor):
    def op(data):
        patient = find(data["patients"], patient_id, "المريض")
        patient["notify_sms"] = values.get("notify_sms") == "yes"
        patient["notify_email"] = values.get("notify_email") == "yes"
        audit(data, actor, "patient.preferences_updated", patient_id)
        return patient
    return store.update(op)


# ------------------------------------------------------------- consent grants
def _active(grant, now):
    if grant.get("revoked"):
        return False
    exp = grant.get("expires_at")
    return not exp or datetime.fromisoformat(exp) > now


def active_grants(data, patient_id, now=None):
    now = now or _now()
    return [g for g in data["access_grants"] if g["patient_id"] == patient_id and _active(g, now)]


def grant_access(store, patient_id, provider_id, scopes, days, actor, source="patient"):
    scopes = [s for s in dict.fromkeys(scopes) if s in SCOPES]
    if not scopes:
        raise ServiceError("اختر نوعاً واحداً على الأقل من البيانات للمشاركة.")
    try:
        days = int(days)
    except (TypeError, ValueError) as exc:
        raise ServiceError("مدة المشاركة غير صالحة.") from exc
    if days not in GRANT_DAYS:
        raise ServiceError("مدة المشاركة غير صالحة.")

    def op(data):
        profile = find(data["provider_profiles"], provider_id, "الطبيب")
        if profile["kind"] not in ("doctor", "nurse"):
            raise ServiceError("المشاركة متاحة للأطباء والتمريض فقط.")
        expires = (_now() + timedelta(days=days)).isoformat(timespec="seconds")
        grant = next((g for g in data["access_grants"] if g["patient_id"] == patient_id
                      and g["provider_id"] == provider_id and _active(g, _now())), None)
        if grant is None:
            grant = {"id": new_id(), "patient_id": patient_id, "provider_id": provider_id, "revoked": False,
                     "revoked_at": None, "granted_at": now_iso()}
            data["access_grants"].append(grant)
        grant.update({"scopes": scopes, "expires_at": expires, "source": source})
        audit(data, actor, "access.granted:" + profile["full_name"][:60], patient_id)
        return grant
    return store.update(op)


def revoke_grant(store, patient_id, grant_id, actor):
    def op(data):
        grant = find(data["access_grants"], grant_id, "المشاركة")
        if grant["patient_id"] != patient_id:
            raise ServiceError("المشاركة غير موجودة.")
        grant.update({"revoked": True, "revoked_at": now_iso()})
        audit(data, actor, "access.revoked", patient_id)
        return grant
    return store.update(op)


def staff_scopes(data, user, patient_id, now=None):
    """Which parts of a patient's record may this staff user open? (frozenset of SCOPES)"""
    if user["role"] not in CLINICAL_ROLES or portal_user(data, patient_id) is None:
        return ALL_SCOPES
    profile = next((p for p in data["provider_profiles"] if p["user_id"] == user["id"]), None)
    if profile is None:
        return frozenset()
    if any(a["patient_id"] == patient_id and a["provider_id"] == profile["id"] and a["status"] in ACTIVE
           for a in data["appointments"]):
        return ALL_SCOPES
    if any(e["patient_id"] == patient_id and e["provider_id"] == profile["id"] and e["status"] == "open"
           for e in data["encounters"]):
        return ALL_SCOPES
    granted = set()
    for g in active_grants(data, patient_id, now):
        if g["provider_id"] == profile["id"]:
            granted |= set(g.get("scopes") or [])
    return frozenset(granted)


# --------------------------------------------------------- pharmacy requests
def _stock(data, drug_id):
    from app.services.pharmacy import stock_on_hand
    return stock_on_hand(data, drug_id)


def create_request(store, patient_id, items, fulfilment, address, notes, prescription_id=None):
    from app.core.common import parse_number
    from app.services.medical import allergy_conflicts, get_profile
    from app.services.pharmacy import _link_items
    if fulfilment not in ("pickup", "delivery"):
        raise ServiceError("اختر الاستلام من الصيدلية أو التوصيل.")
    address = (address or "").strip()[:300]
    if fulfilment == "delivery" and not address:
        raise ServiceError("أدخل عنوان التوصيل.")
    merged = {}
    for item in items:
        qty = parse_number(item.get("quantity", ""), "الكمية", minimum=1, maximum=100, places=0)
        merged[item["drug_id"]] = merged.get(item["drug_id"], 0) + qty
    if not merged:
        raise ServiceError("اختر دواءً واحداً على الأقل.")

    def op(data):
        find(data["patients"], patient_id, "المريض")
        rx = None
        if prescription_id:
            rx = find(data["prescriptions"], prescription_id, "الوصفة")
            if rx["patient_id"] != patient_id or rx["status"] not in {"issued", "partially_dispensed"}:
                raise ServiceError("الوصفة غير صالحة للطلب.")
            _link_items(data, rx)
        drugs = {}
        for drug_id, qty in merged.items():
            drug = find(data["drugs"], drug_id, "الدواء")
            drugs[drug_id] = drug
            if not drug["active"]:
                raise ServiceError(f"الصنف {drug['generic_name']} غير متاح.")
            if drug["requires_prescription"] or drug["controlled"]:
                item = next((i for i in (rx["items"] if rx else []) if i.get("drug_id") == drug_id), None)
                if item is None:
                    raise ServiceError(f"{drug['generic_name']} يتطلب وصفة طبية؛ اختره من وصفتك.")
                if qty > item["quantity"] - item["dispensed_quantity"] + 0.0005:
                    raise ServiceError(f"الكمية تتجاوز المتبقي في الوصفة للصنف {drug['generic_name']}.")
            if _stock(data, drug_id) < qty:
                raise ServiceError(f"الكمية المطلوبة من {drug['generic_name']} غير متوفرة حالياً.")
        conflicts = allergy_conflicts(get_profile(data, patient_id),
                                      [n for d in drugs.values() for n in (d["generic_name"], d["brand_name"])])
        if conflicts:
            raise ServiceError("تحذير حساسية: " + "، ".join(conflicts) + ". تواصل مع الصيدلي قبل طلب هذا الدواء.")
        request = {
            "id": new_id(), "number": short_code("RQ"), "patient_id": patient_id,
            "prescription_id": prescription_id or None, "status": "requested", "fulfilment": fulfilment,
            "address": address if fulfilment == "delivery" else "", "notes": (notes or "").strip()[:500],
            "reject_reason": "", "created_at": now_iso(), "updated_at": now_iso(), "handled_by": None,
            "sale_ids": [],
            "items": [{"drug_id": d, "drug_name": drugs[d]["generic_name"], "quantity": q} for d, q in merged.items()],
        }
        data["pharmacy_requests"].append(request)
        audit(data, None, "pharmacy_request.created", request["id"])
        return request
    return store.update(op)


def cancel_request(store, request_id, patient_id):
    def op(data):
        req = find(data["pharmacy_requests"], request_id, "الطلب")
        if req["patient_id"] != patient_id:
            raise ServiceError("الطلب غير موجود.")
        if req["status"] not in {"requested", "accepted"}:
            raise ServiceError("لا يمكن إلغاء الطلب في حالته الحالية.")
        req.update({"status": "cancelled", "updated_at": now_iso()})
        audit(data, None, "pharmacy_request.cancelled", request_id)
        return req
    return store.update(op)


def staff_request_action(store, request_id, action, actor, reason=""):
    """accept | reject | ready | complete (sells and invoices)."""
    from app.services import pharmacy

    def load():
        return find(store.read()["pharmacy_requests"], request_id, "الطلب")

    req = load()
    if req["status"] in REQUEST_FINAL:
        raise ServiceError("الطلب مغلق.")
    if action == "complete":
        if req["status"] not in {"accepted", "ready"}:
            raise ServiceError("اقبل الطلب أولاً.")
        data = store.read()
        rx_lines, otc_lines = [], []
        for item in req["items"]:
            drug = find(data["drugs"], item["drug_id"], "الدواء")
            (rx_lines if drug["requires_prescription"] or drug["controlled"] else otc_lines).append(
                {"drug_id": item["drug_id"], "quantity": item["quantity"]})
        sale_ids = list(req.get("sale_ids") or [])

        def remember(sale):
            sale_ids.append(sale["id"])  # persisted at once so a retry never sells the same lines twice
            store.update(lambda d: find(d["pharmacy_requests"], request_id, "الطلب").__setitem__("sale_ids", list(sale_ids)))
        if otc_lines and "otc" not in (req.get("sold_parts") or []) and not sale_ids:
            remember(pharmacy.sell(store, otc_lines, actor, patient_id=req["patient_id"]))
        if rx_lines and len(sale_ids) < (2 if otc_lines else 1):
            remember(pharmacy.sell(store, rx_lines, actor, patient_id=req["patient_id"],
                                   prescription_id=req["prescription_id"]))

    def op(data):
        r = find(data["pharmacy_requests"], request_id, "الطلب")
        if action == "accept" and r["status"] == "requested":
            r["status"] = "accepted"
        elif action == "reject" and r["status"] in {"requested", "accepted", "ready"}:
            if not reason.strip():
                raise ServiceError("اكتب سبب الرفض.")
            r["status"], r["reject_reason"] = "rejected", reason.strip()[:300]
        elif action == "ready" and r["status"] == "accepted":
            r["status"] = "ready"
        elif action == "complete":
            r["status"], r["sale_ids"] = "completed", sale_ids
        else:
            raise ServiceError("الإجراء غير متاح في حالة الطلب الحالية.")
        r.update({"updated_at": now_iso(), "handled_by": actor["id"]})
        text = {"accept": "تم قبول طلب الأدوية", "ready": "طلب الأدوية جاهز للاستلام" if r["fulfilment"] == "pickup"
                else "طلب الأدوية جاهز وسيصلك قريباً", "complete": "تم تسليم طلب الأدوية",
                "reject": "نعتذر، تعذّر تنفيذ طلب الأدوية" + (f" ({r['reject_reason']})" if r["reject_reason"] else "")}[action]
        notifications.notify_patient(data, r["patient_id"], "pharmacy_request", r["id"], f"{text} رقم {r['number']}.",
                                     "طلب الصيدلية")
        audit(data, actor, f"pharmacy_request.{action}", request_id)
        return r
    return store.update(op)


# ---------------------------------------------------------- views / trends
def medicines(data, patient_id):
    """Everything prescribed to the patient, newest first, with how much was already dispensed."""
    out = []
    for rx in sorted((p for p in data["prescriptions"] if p["patient_id"] == patient_id),
                     key=lambda p: p["created_at"], reverse=True):
        for item in rx["items"]:
            out.append({"rx": rx, "item": item,
                        "remaining": max(0.0, round(item["quantity"] - item.get("dispensed_quantity", 0), 3)),
                        "active": rx["status"] in {"issued", "partially_dispensed"}})
    return out


def sparkline(values, width=120, height=32):
    """SVG polyline points for a list of numbers (None if fewer than 2 points)."""
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    step = width / (len(values) - 1)
    return " ".join(f"{round(i * step, 1)},{round(height - 3 - (v - lo) / span * (height - 6), 1)}"
                    for i, v in enumerate(values))


def result_trends(data, patient_id):
    """Per measured component: chronological numeric points from approved reports, flagged."""
    from app.services.lab import build_report
    from app.services.ranges import to_number
    series = {}
    orders = sorted((o for o in data["orders"] if o["patient_id"] == patient_id and o["status"] in {"معتمد", "مكتمل"}),
                    key=lambda o: o.get("approved_at") or o["created_at"])
    for order in orders:
        for row in build_report(data, order)["rows"]:
            num = to_number(row["value"])
            if num is None:
                continue
            key = row["test_name"] + (f" — {row['component_name']}" if row["component_name"] else "")
            entry = series.setdefault(key, {"name": key, "unit": row["unit"], "range": row["reference_range"], "points": []})
            entry["points"].append({"date": (order.get("approved_at") or order["created_at"])[:10], "value": num,
                                    "flag": row["flag"], "order_id": order["id"]})
    out = []
    for entry in series.values():
        entry["spark"] = sparkline([p["value"] for p in entry["points"]])
        entry["last"] = entry["points"][-1]
        out.append(entry)
    return sorted(out, key=lambda e: e["name"])


def access_log(data, patient_id, limit=40):
    own = {u["id"] for u in data["users"] if u.get("patient_id") == patient_id}
    rows = [a for a in data["audit_logs"] if a["action"] == "patient.viewed" and a["record_id"] == patient_id
            and a.get("actor_id") not in own]
    users = {u["id"]: u for u in data["users"]}
    return [{"at": a["at"], "who": a["actor_name"], "role": users.get(a["actor_id"], {}).get("role", "")}
            for a in reversed(rows)][:limit]
