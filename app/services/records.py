"""Generic, schema-driven edit and delete for every collection.

One rule set instead of 25 bespoke screens:

* **Edit** builds a form from the schema (text/number/date/bool/list fields, plus the editable columns of
  nested rows such as invoice lines). Identity, ownership, credentials, foreign keys and workflow-controlled
  fields (status, approvals, result templates) are never editable here, so an edit cannot bypass a workflow
  or break referential integrity.
* **Delete** follows the foreign-key graph. Records the target *owns* (a patient's vitals, an invoice's
  payments) go with it; optional back-links and "who did it" fields are cleared; anything else that still
  depends on the record blocks the delete and is listed, unless an administrator asks to remove the
  dependants as well.

Every change is audited. ``audit_logs`` is intentionally immutable.
"""
import json
from datetime import date, datetime

from app.core.access import ASSIGNABLE_ROLES, MODULES
from app.core.common import ServiceError, audit, new_id, now_iso, split_list
from app.core.schema import COLLECTIONS

ADMIN = "__admin__"

# collection -> (Arabic label, field used as the display title, edit permissions, delete permissions)
# A permission list means "any of"; ADMIN means the admin role only; None means not allowed at all.
CONFIG = {
    "patients": ("المرضى", "name", ("patients.write",), (ADMIN,)),
    "medical_profiles": ("الملفات الطبية", "patient_id", ("medical.write",), (ADMIN,)),
    "vitals": ("العلامات الحيوية", "recorded_at", ("medical.write",), ("medical.write",)),
    "appointments": ("المواعيد", "start_at", ("appointments.manage",), ("appointments.manage",)),
    "invoices": ("الفواتير", "number", ("billing.manage",), (ADMIN,)),
    "payments": ("المدفوعات", "reference", ("billing.manage",), (ADMIN,)),
    "users": ("المستخدمون", "username", (ADMIN,), (ADMIN,)),
    "provider_profiles": ("الملفات المهنية", "full_name", (ADMIN,), (ADMIN,)),
    "api_tokens": ("مفاتيح API", "name", (ADMIN,), (ADMIN,)),
    "webhook_subscriptions": ("اشتراكات Webhook", "url", (ADMIN,), (ADMIN,)),
    "webhook_events": ("أحداث Webhook", "event", None, (ADMIN,)),
    "notifications": ("الإشعارات", "kind", None, (ADMIN,)),
    "report_shares": ("روابط مشاركة التقارير", "id", None, ("lab.report",)),
    "attendance_profiles": ("إعدادات الحضور", "user_id", (ADMIN,), (ADMIN,)),
    "attendance_schedules": ("جداول الحضور", "user_id", (ADMIN,), (ADMIN,)),
    "attendance_sessions": ("جلسات الحضور", "user_id", (ADMIN,), (ADMIN,)),
    "attendance_excuses": ("أعذار الحضور", "user_id", (ADMIN,), (ADMIN,)),
    "tests": ("تحاليل المختبر", "name", ("lab.catalog.edit",), ("lab.catalog.edit",)),
    "orders": ("طلبات المختبر", "number", None, (ADMIN,)),
    "samples": ("العينات", "identifier", None, (ADMIN,)),
    "results": ("النتائج", "id", None, (ADMIN,)),
    "inventory_items": ("أصناف مخزون المختبر", "name", ("lab.inventory",), ("lab.inventory",)),
    "inventory_transactions": ("حركات مخزون المختبر", "reference", ("lab.inventory",), (ADMIN,)),
    "encounters": ("الزيارات السريرية", "number", ("clinic.encounters",), (ADMIN,)),
    "prescriptions": ("الوصفات", "number", ("clinic.prescribe",), (ADMIN,)),
    "suppliers": ("الموردون", "name", ("pharmacy.catalog",), ("pharmacy.catalog",)),
    "drugs": ("الأدوية", "generic_name", ("pharmacy.catalog",), ("pharmacy.catalog",)),
    "drug_batches": ("تشغيلات الأدوية", "batch_number", ("pharmacy.stock",), ("pharmacy.stock",)),
    "stock_movements": ("حركات مخزون الصيدلية", "reason", None, (ADMIN,)),
    "sales": ("مبيعات الصيدلية", "number", None, (ADMIN,)),
    "purchase_orders": ("أوامر الشراء", "number", ("pharmacy.stock",), (ADMIN,)),
    "sale_returns": ("مرتجعات الصيدلية", "number", None, (ADMIN,)),
    "access_grants": ("مشاركات سجل المريض", "id", None, (ADMIN,)),
    "pharmacy_requests": ("طلبات المرضى للصيدلية", "number", None, (ADMIN,)),
    "message_threads": ("رسائل المرضى", "subject", None, (ADMIN,)),
    "payment_sessions": ("جلسات الدفع الإلكتروني", "id", None, (ADMIN,)),
    "branches": ("الفروع", "name", (ADMIN,), (ADMIN,)),
}
# audit_logs / login_attempts are deliberately absent: the audit trail must stay tamper-proof.

# Fields that are never edited through the generic form.
LOCKED = {
    "is_demo", "id", "org_id", "tenant_id", "created_at", "created_by", "password_hash", "token_hash", "prefix", "secret",
    "mfa_secret", "mfa_enabled", "mfa_last_step", "session_version", "calendar_token_hash", "must_change_password",
    "approval_status", "verification_status", "verified_by", "verified_at", "status", "paid", "approved_at",
    "approved_by", "invoice_id", "source_type", "source_id", "number", "medical_record_number", "updated_at",
    "updated_by", "modules", "scopes", "events", "weekly_hours", "result_template", "inventory_recipe", "payload",
    "timeline", "versions", "values", "allocations", "reference_verified", "template_approved", "notify_config",
    "reference_source_url", "token", "sent_at", "attempts", "last_error", "delivered_at", "views", "last_used_at",
    "dispensed_at", "received_at", "closed_at", "started_at",
    "cancelled_reason", "diagnoses", "quantity_received", "active_session", "external_ref", "source",
}
# Per-collection exceptions to LOCKED / extra locks.
UNLOCK = {"appointments": {"status"}, "invoices": {"discount"}}
EXTRA_LOCK = {
    "users": {"password_hash"},
    "payments": {"at"},
    "invoices": {"subtotal", "total"},
    "sales": {"total"},
    "tests": {"code"},
    "sale_returns": {"total"},
    "attendance_sessions": {"active", "close_reason", "scheduled_start", "last_activity_at"},
}
# Unlocked even though the global lock list names them.
FORCE_EDITABLE = {
    "encounters": {"diagnoses"},
    "attendance_sessions": {"started_at"},
}
LIST_FIELDS = {"allergies", "chronic_conditions", "current_medications", "diagnoses"}
MULTILINE = {"notes", "bio", "family_history", "address", "reason", "chief_complaint", "subjective", "objective",
             "assessment", "plan", "instructions", "message"}

APPOINTMENT_STATUSES = ("requested", "confirmed", "checked_in", "completed", "cancelled", "no_show")
SEX_CHOICES = ("", "male", "female", "ذكر", "أنثى")

FIELD_LABELS = {
    "id": "المعرّف", "created_at": "تاريخ الإنشاء", "medical_record_number": "رقم الملف", "number": "الرقم",
    "status": "الحالة", "patient_id": "المريض", "order_id": "الطلب", "created_by": "أنشأه", "is_demo": "تجريبي",
    "name": "الاسم", "english_name": "الاسم بالإنجليزية", "gender": "الجنس", "date_of_birth": "تاريخ الميلاد",
    "phone": "الهاتف", "fulfilment": "طريقة الاستلام", "address_note": "", "national_id": "رقم الهوية", "email": "البريد الإلكتروني", "address": "العنوان",
    "emergency_contact": "جهة اتصال الطوارئ", "blood_type": "فصيلة الدم", "allergies": "الحساسية (واحدة في كل سطر)",
    "chronic_conditions": "الأمراض المزمنة (واحد في كل سطر)", "current_medications": "الأدوية الحالية (واحد في كل سطر)",
    "family_history": "التاريخ العائلي", "notes": "ملاحظات", "recorded_at": "وقت التسجيل", "weight_kg": "الوزن (كجم)",
    "height_cm": "الطول (سم)", "bmi": "مؤشر كتلة الجسم", "systolic": "الضغط الانقباضي", "diastolic": "الضغط الانبساطي",
    "heart_rate": "النبض", "temperature_c": "الحرارة (°م)", "spo2": "تشبع الأكسجين", "glucose_mg_dl": "السكر (مجم/دل)",
    "kind": "النوع", "start_at": "البدء", "end_at": "الانتهاء", "status": "الحالة", "reason": "السبب",
    "module": "الوحدة", "subtotal": "المجموع الفرعي", "discount": "الخصم", "total": "الإجمالي", "paid": "المدفوع",
    "amount": "المبلغ", "method": "طريقة الدفع", "reference": "المرجع", "at": "الوقت", "username": "اسم المستخدم",
    "display_name": "الاسم المعروض", "role": "الدور", "active": "نشط", "full_name": "الاسم الكامل",
    "specialty": "التخصص", "license_number": "رقم الترخيص", "bio": "نبذة", "languages": "اللغات",
    "consultation_fee": "رسوم الكشف", "slot_minutes": "مدة الموعد (دقائق)", "published": "منشور في الدليل",
    "url": "الرابط", "code": "الرمز", "category": "التصنيف", "price": "السعر", "sample_type": "نوع العينة",
    "reference_range": "المدى المرجعي", "unit": "الوحدة", "reorder_level": "حد إعادة الطلب",
    "quantity": "الكمية", "unit_cost": "تكلفة الوحدة", "supplier": "المورّد", "chief_complaint": "الشكوى الرئيسية",
    "subjective": "ذاتي (S)", "objective": "موضوعي (O)", "assessment": "التقييم (A)", "plan": "الخطة (P)",
    "diagnoses": "التشخيصات (واحد في كل سطر)", "sku": "الرمز (SKU)", "barcode": "الباركود", "generic_name": "الاسم العلمي",
    "brand_name": "الاسم التجاري", "strength": "التركيز", "form": "الشكل الدوائي", "controlled": "دواء خاضع للرقابة",
    "requires_prescription": "يتطلب وصفة", "batch_number": "رقم التشغيلة", "expiry_date": "تاريخ الانتهاء",
    "quantity_on_hand": "الكمية المتاحة", "quantity_received": "الكمية المستلمة", "restock": "إعادة للمخزون",
    "description": "الوصف", "unit_price": "سعر الوحدة", "dose": "الجرعة", "frequency": "التكرار",
    "duration_days": "المدة (أيام)", "instructions": "التعليمات", "drug_name": "الدواء", "test_items": "التحاليل",
    "message": "الرسالة", "channel": "القناة", "to": "إلى", "send_at": "موعد الإرسال", "enabled": "مفعّل",
    "hourly_rate": "أجر الساعة", "start_date": "من تاريخ", "end_date": "إلى تاريخ", "date": "التاريخ",
    "started_at": "بدأت", "ended_at": "انتهت", "item_name": "الصنف", "transaction_type": "نوع الحركة",
    "movement_type": "نوع الحركة", "identifier": "المعرّف", "patient_name": "اسم المريض",
    "max_users": "الحد الأقصى للمستخدمين", "shift_date": "تاريخ الوردية", "late_minutes": "دقائق التأخير",
    "extra_info": "معلومات إضافية", "shift_start": "بداية الوردية", "shift_end": "نهاية الوردية",
    "hours_per_shift": "ساعات الوردية", "review_note": "ملاحظة المراجعة", "close_reason": "سبب الإغلاق", "legal_name": "الاسم القانوني", "tax_number": "الرقم الضريبي",
}
COLLECTION_TITLES = {name: cfg[0] for name, cfg in CONFIG.items()}

# Fields that point to "who did it"; clearing them never blocks a delete.
ACTOR_FIELDS = {"created_by", "by", "recorded_by", "approved_by", "updated_by", "received_by", "verified_by",
                "pharmacist_id", "actor_id"}
# Optional back-links that are simply cleared when the target goes away.
LINK_FIELDS = {"invoice_id", "encounter_id", "appointment_id", "prescription_id", "referring_provider_id",
               "provider_id", "supplier_id", "batch_id"}
# (collection, field) pairs that are *owned by* the target and deleted with it.
OWNED = {
    ("medical_profiles", "patient_id"), ("vitals", "patient_id"), ("notifications", "patient_id"),
    ("payments", "invoice_id"), ("samples", "order_id"), ("results", "order_id"), ("report_shares", "order_id"),
    ("provider_profiles", "user_id"), ("attendance_profiles", "user_id"), ("attendance_schedules", "user_id"),
    ("attendance_sessions", "user_id"), ("attendance_excuses", "user_id"), ("webhook_events", "subscription_id"),
    ("drug_batches", "drug_id"), ("sale_returns", "sale_id"),
    ("access_grants", "patient_id"), ("access_grants", "provider_id"), ("users", "patient_id"),
    ("pharmacy_requests", "patient_id"), ("message_threads", "patient_id"), ("payment_sessions", "invoice_id"),
    ("payment_sessions", "patient_id"),
}


# ------------------------------------------------------------------ helpers
def _perms(coll, action):
    cfg = CONFIG.get(coll)
    if not cfg:
        return None
    return cfg[2] if action == "edit" else cfg[3]


def _module_ok(coll, org_modules):
    module = COLLECTIONS[coll].module
    return module not in MODULES or module in org_modules


def can(user, coll, action, org_modules, record=None, data=None):
    """May ``user`` edit/delete this collection (and this record, for provider-owned clinical rows)?"""
    perms = _perms(coll, action)
    if not perms or not user or coll not in COLLECTIONS or not _module_ok(coll, org_modules):
        return False
    if user["role"] == "admin":
        return True
    if ADMIN in perms:
        return False
    from app.core.access import has_permission
    if not any(has_permission(user, p) for p in perms):
        return False
    if record is not None and data is not None and coll in ("encounters", "prescriptions"):
        mine = next((p["id"] for p in data["provider_profiles"] if p["user_id"] == user["id"]), None)
        return bool(mine) and record.get("provider_id") == mine
    return True


def title_of(coll, record):
    field = CONFIG.get(coll, ("", "id"))[1]
    value = record.get(field) or record.get("name") or record.get("number") or record.get("id", "")
    return str(value)[:80]


def label_of(field):
    return FIELD_LABELS.get(field, field)


def find_record(data, coll, record_id):
    if coll not in CONFIG or coll not in COLLECTIONS:
        raise ServiceError("نوع السجل غير معروف.")
    record = next((r for r in data[coll] if r["id"] == record_id), None)
    if record is None:
        raise ServiceError("السجل غير موجود.")
    return record


def editable_fields(coll):
    spec = COLLECTIONS[coll]
    locked = (LOCKED | EXTRA_LOCK.get(coll, set())) - UNLOCK.get(coll, set())
    out = {}
    for name, ftype in spec.fields.items():
        if name in spec.fks or name == "id":
            continue
        if name in locked and name not in FORCE_EDITABLE.get(coll, set()):
            continue
        if ftype == "json" and name not in LIST_FIELDS:
            continue
        out[name] = "list" if name in LIST_FIELDS else ftype
    return out


def child_editable(coll):
    """{array_field: {column: type}} for nested rows (invoice lines, prescription items, ...)."""
    spec = COLLECTIONS[coll]
    out = {}
    for array_field, child in spec.children.items():
        cols = {c: t for c, t in child.fields.items()
                if c not in child.fks and t != "json" and c not in ("ref_type", "ref_id", "reference_source_url")
                and not c.endswith("_verified") and not c.endswith("_approved") and c != "dispensed_quantity"}
        if cols:
            out[array_field] = cols
    return out


def choices_for(coll, field):
    if coll == "appointments" and field == "status":
        return APPOINTMENT_STATUSES
    if coll == "users" and field == "role":
        return ASSIGNABLE_ROLES + ("patient",)
    return None


def form_spec(data, coll, record):
    fields = []
    for name, ftype in editable_fields(coll).items():
        value = record.get(name)
        if ftype == "list":
            value = "\n".join(value or [])
        elif ftype == "bool":
            value = bool(value)
        elif ftype == "ts":
            value = (value or "")[:16]  # datetime-local
        fields.append({"name": name, "type": ftype, "label": label_of(name), "value": "" if value is None else value,
                       "required": name in COLLECTIONS[coll].required, "choices": choices_for(coll, name),
                       "multiline": name in MULTILINE or ftype == "list"})
    children = []
    for array_field, cols in child_editable(coll).items():
        rows = [{"index": i, "values": {c: row.get(c, "") for c in cols}} for i, row in enumerate(record.get(array_field) or [])]
        children.append({"name": array_field, "label": label_of(array_field) if array_field in FIELD_LABELS else array_field,
                         "cols": [{"name": c, "label": label_of(c), "type": t} for c, t in cols.items()], "rows": rows})
    readonly = []
    for name in COLLECTIONS[coll].fields:
        if name not in editable_fields(coll) and name not in ("tenant_id", "org_id"):
            val = record.get(name)
            if isinstance(val, (dict, list)) or name in ("password_hash", "token_hash", "secret", "mfa_secret",
                                                         "calendar_token_hash", "prefix"):
                continue
            readonly.append({"name": name, "label": label_of(name), "value": "" if val is None else val})
    return fields, children, readonly


# --------------------------------------------------------------- coercion
def _coerce(ftype, raw, label, required):
    if ftype == "list":
        return split_list(raw or "")
    if ftype == "bool":
        return raw in ("on", "1", "true", "yes", True)
    text = (raw or "").strip()
    if text == "":
        if required:
            raise ServiceError(f"الحقل «{label}» مطلوب.")
        return None if ftype in ("int", "real", "date", "ts") else ""
    if ftype == "int":
        try:
            return int(float(text))
        except ValueError as exc:
            raise ServiceError(f"«{label}» يجب أن يكون رقماً صحيحاً.") from exc
    if ftype == "real":
        try:
            number = float(text)
        except ValueError as exc:
            raise ServiceError(f"«{label}» يجب أن يكون رقماً.") from exc
        if number != number or number in (float("inf"), float("-inf")):
            raise ServiceError(f"«{label}» يجب أن يكون رقماً صالحاً.")
        return round(number, 4)
    if ftype == "date":
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError as exc:
            raise ServiceError(f"«{label}» تاريخ غير صالح.") from exc
    if ftype == "ts":
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ServiceError(f"«{label}» وقت غير صالح.") from exc
        return parsed.isoformat(timespec="seconds")
    if len(text) > 4000:
        raise ServiceError(f"«{label}» أطول من المسموح.")
    return text


def _reconcile_invoice(data, invoice):
    for line in invoice.get("lines", []):
        line["total"] = round(float(line.get("quantity") or 0) * float(line.get("unit_price") or 0), 2)
    invoice["subtotal"] = round(sum(line["total"] for line in invoice.get("lines", [])), 2)
    invoice["discount"] = round(min(max(float(invoice.get("discount") or 0), 0.0), max(invoice["subtotal"], 0.0)), 2)
    invoice["total"] = round(invoice["subtotal"] - invoice["discount"], 2)
    invoice["paid"] = round(sum(p["amount"] for p in data["payments"] if p["invoice_id"] == invoice["id"]), 2)
    if invoice["paid"] >= invoice["total"] - 0.001:
        invoice["status"] = "paid"
    else:
        invoice["status"] = "partial" if invoice["paid"] > 0 else "unpaid"
    for order in data["orders"]:
        if order.get("invoice_id") == invoice["id"] or order["id"] == invoice.get("source_id") and invoice.get("source_type") == "lab_order":
            order["paid"] = invoice["paid"]


def _after_edit(data, coll, record, old):
    if coll == "invoices":
        _reconcile_invoice(data, record)
    elif coll == "payments":
        invoice = next((i for i in data["invoices"] if i["id"] == record["invoice_id"]), None)
        if invoice:
            _reconcile_invoice(data, invoice)
    elif coll == "appointments" and record.get("end_at") and record["end_at"] <= record["start_at"]:
        raise ServiceError("وقت الانتهاء يجب أن يكون بعد وقت البدء.")
    elif coll == "patients":
        for order in data["orders"]:
            if order["patient_id"] == record["id"]:
                order["patient_name"] = record["name"]
    elif coll == "drug_batches":
        delta = round(float(record.get("quantity_on_hand") or 0) - float(old.get("quantity_on_hand") or 0), 4)
        if delta:
            data["stock_movements"].append({
                "id": new_id(), "drug_id": record["drug_id"], "batch_id": record["id"], "movement_type": "adjustment",
                "quantity": delta, "ref_type": "record_edit", "ref_id": record["id"],
                "reason": "تعديل يدوي لسجل التشغيلة", "at": now_iso(), "by": None})


def _unique_check(data, coll, record, ignore_id):
    spec = COLLECTIONS[coll]
    for cols in spec.unique:
        if not all(c in editable_fields(coll) or c in record for c in cols):
            continue
        key = tuple(str(record.get(c, "")).casefold() for c in cols)
        if any(v == "" for v in key):
            continue
        for other in data[coll]:
            if other["id"] != ignore_id and tuple(str(other.get(c, "")).casefold() for c in cols) == key:
                raise ServiceError("توجد قيمة مكررة: " + "، ".join(label_of(c) for c in cols) + " مستخدمة في سجل آخر.")


def _admin_count(data, excluding=None):
    return sum(1 for u in data["users"] if u["role"] == "admin" and u["active"] and u["id"] != excluding)


# ------------------------------------------------------------------ editing
def update_record(store, coll, record_id, form, actor):
    if coll not in CONFIG or not CONFIG[coll][2]:
        raise ServiceError("هذا النوع من السجلات لا يُعدَّل من هنا.")

    def op(data):
        record = find_record(data, coll, record_id)
        old = json.loads(json.dumps(record))
        changes = {}
        for name, ftype in editable_fields(coll).items():
            label = label_of(name)
            if ftype == "bool":
                value = _coerce(ftype, form.get(f"f_{name}"), label, False)
            elif f"f_{name}" not in form:
                continue
            else:
                value = _coerce(ftype, form.get(f"f_{name}"), label, name in COLLECTIONS[coll].required)
            choices = choices_for(coll, name)
            if choices and value not in choices:
                raise ServiceError(f"قيمة «{label}» غير صالحة.")
            changes[name] = value
        if coll == "users":
            if (changes.get("role") == "patient") != (record["role"] == "patient"):
                raise ServiceError("لا يمكن تحويل حساب مريض إلى موظف أو العكس؛ أنشئ حساباً جديداً.")
            if changes.get("username"):
                if any(u["id"] != record_id and u["username"].casefold() == changes["username"].casefold() for u in data["users"]):
                    raise ServiceError("اسم المستخدم مستخدم بالفعل.")
            demoting = record["role"] == "admin" and (changes.get("role", "admin") != "admin" or not changes.get("active", True))
            if demoting and _admin_count(data, excluding=record_id) == 0:
                raise ServiceError("لا يمكن إزالة آخر مدير نشط في النظام.")
            if actor["id"] == record_id and not changes.get("active", True):
                raise ServiceError("لا يمكنك تعطيل حسابك بنفسك.")
        if coll == "appointments" and changes.get("status") == "cancelled" and not (record.get("cancelled_reason") or "").strip():
            record["cancelled_reason"] = "عُدّل يدوياً"
        for name, value in changes.items():
            record[name] = value
        for array_field, cols in child_editable(coll).items():
            rows = record.get(array_field) or []
            kept = []
            for i, row in enumerate(rows):
                if form.get(f"c_{array_field}_{i}__del"):
                    continue
                for col, ctype in cols.items():
                    key = f"c_{array_field}_{i}_{col}"
                    if key in form:
                        row[col] = _coerce(ctype, form.get(key), label_of(col), False)
                        if row[col] is None:
                            row[col] = 0 if ctype in ("int", "real") else ""
                kept.append(row)
            if len(kept) != len(rows) and not kept and coll in ("invoices", "sales", "orders", "prescriptions"):
                raise ServiceError("لا يمكن حذف كل البنود؛ احذف السجل بدلاً من ذلك.")
            record[array_field] = kept
        _unique_check(data, coll, record, record_id)
        if coll == "users" and old.get("role") != record.get("role"):
            record["session_version"] = record.get("session_version", 0) + 1
        _after_edit(data, coll, record, old)
        diff = [k for k in set(record) | set(old) if record.get(k) != old.get(k)]
        audit(data, actor, f"{coll}.edited:{','.join(sorted(diff))[:150]}", record_id)
        return record, diff
    return store.update(op)


# ----------------------------------------------------------------- deleting
def _dependants(data, coll, record_id):
    """[(dep_coll, dep_record, field, action)] with action in cascade|clear|block, plus embedded child refs."""
    found, embedded = [], []
    for name, spec in COLLECTIONS.items():
        if spec.kind != "table":
            continue
        for field_name, target in spec.fks.items():
            if target.split(".")[0] != coll:
                continue
            for rec in data[name]:
                if rec.get(field_name) != record_id:
                    continue
                if (name, field_name) in OWNED:
                    action = "cascade"
                elif field_name in ACTOR_FIELDS or field_name in LINK_FIELDS:
                    action = "block" if field_name in spec.required else "clear"
                else:
                    action = "block"
                found.append((name, rec, field_name, action))
        for array_field, child in spec.children.items():
            for field_name, target in child.fks.items():
                if target.split(".")[0] != coll:
                    continue
                for rec in data[name]:
                    for item in rec.get(array_field) or []:
                        if item.get(field_name) == record_id:
                            embedded.append((name, rec, array_field, field_name, item))
    return found, embedded


def impact(data, coll, record_id):
    """What deleting this record would touch: owned (removed), cleared, blocking, embedded."""
    found, embedded = _dependants(data, coll, record_id)
    summary = {"owned": {}, "unlink": {}, "blocking": {}, "embedded": {}}
    rename = {"cascade": "owned", "clear": "unlink", "block": "blocking"}
    for name, _rec, _f, action in found:
        key = rename[action]
        summary[key][name] = summary[key].get(name, 0) + 1
    for name, *_ in embedded:
        summary["embedded"][name] = summary["embedded"].get(name, 0) + 1
    return summary


def _delete_tree(data, coll, record_id, force, removed, depth=0):
    if (coll, record_id) in removed:
        return
    if depth > 8:
        raise ServiceError("سلسلة السجلات المرتبطة أعمق من المسموح.")
    found, embedded = _dependants(data, coll, record_id)
    blockers = [(n, r, f) for n, r, f, a in found if a == "block"]
    if blockers and not force:
        names = sorted({COLLECTION_TITLES.get(n, n) for n, _r, _f in blockers})
        raise ServiceError("لا يمكن الحذف لأن سجلات أخرى تعتمد عليه: " + "، ".join(names) +
                           ". احذفها أولاً" + (" أو اختر «حذف السجلات المرتبطة» (للمدير)." ))
    removed.add((coll, record_id))
    for name, rec, field_name, action in found:
        if action == "clear":
            rec[field_name] = ""
        else:  # cascade, or forced block
            _delete_tree(data, name, rec["id"], force, removed, depth + 1)
    for name, rec, array_field, field_name, item in embedded:
        if (name, rec["id"]) not in removed:
            item[field_name] = ""


def delete_record(store, coll, record_id, actor, force=False):
    if coll not in CONFIG or not CONFIG[coll][3]:
        raise ServiceError("لا يمكن حذف هذا النوع من السجلات.")

    def op(data):
        record = find_record(data, coll, record_id)
        if coll == "users":
            if record_id == actor["id"]:
                raise ServiceError("لا يمكنك حذف حسابك بنفسك.")
            if record["role"] == "admin" and record["active"] and _admin_count(data, excluding=record_id) == 0:
                raise ServiceError("لا يمكن حذف آخر مدير نشط في النظام.")
        if force and actor["role"] != "admin":
            raise ServiceError("حذف السجلات المرتبطة متاح للمدير فقط.")
        removed = set()
        title = title_of(coll, record)
        _delete_tree(data, coll, record_id, force, removed)
        lost_payment_invoices = {p["invoice_id"] for p in data["payments"] if ("payments", p["id"]) in removed}
        for name, rid in removed:
            data[name] = [r for r in data[name] if r["id"] != rid]
        for invoice in data["invoices"]:
            if invoice["id"] in lost_payment_invoices:
                _reconcile_invoice(data, invoice)
        audit(data, actor, f"{coll}.deleted:{title}|related={len(removed) - 1}", record_id)
        return {"title": title, "removed": len(removed)}
    return store.update(op)


# ------------------------------------------------------------- browsing
def browse(data, coll, query="", limit=300):
    spec = COLLECTIONS[coll]
    needle = query.strip().casefold()
    rows = []
    for rec in reversed(data[coll]):
        text = " ".join(str(rec.get(f, "")) for f, t in spec.fields.items() if t in ("text", "date", "ts"))
        if needle and needle not in text.casefold():
            continue
        rows.append(rec)
        if len(rows) >= limit:
            break
    return rows
