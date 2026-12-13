"""Clinic workflow: encounters (SOAP notes), lab ordering, prescribing."""
from app.core.common import ServiceError, audit, clean, find, new_id, now_iso, parse_number, short_code, split_list
from app.core.events import emit
from app.services import lab
from app.services.billing import create_invoice_in
from app.services.medical import allergy_conflicts, get_profile


def start_encounter(store, patient_id, provider_id, actor, appointment_id=None):
    def op(data):
        find(data["patients"], patient_id, "المريض")
        profile = find(data["provider_profiles"], provider_id, "مقدم الخدمة")
        if profile["user_id"] != actor["id"] and actor["role"] != "admin":
            raise ServiceError("لا يمكنك فتح زيارة باسم طبيب آخر.")
        if appointment_id:
            appt = find(data["appointments"], appointment_id, "الموعد")
            if appt["patient_id"] != patient_id:
                raise ServiceError("الموعد لا يخص هذا المريض.")
            if appt["status"] in {"cancelled", "no_show", "completed"}:
                raise ServiceError("لا يمكن بدء زيارة من موعد مغلق.")
        if any(e["patient_id"] == patient_id and e["provider_id"] == provider_id and e["status"] == "open"
               for e in data["encounters"]):
            raise ServiceError("توجد زيارة مفتوحة لهذا المريض مع الطبيب نفسه.")
        encounter = {
            "id": new_id(), "org_id": profile.get("org_id"), "number": short_code("ENC"),
            "patient_id": patient_id, "provider_id": provider_id, "appointment_id": appointment_id,
            "status": "open", "chief_complaint": "", "subjective": "", "objective": "",
            "assessment": "", "plan": "", "diagnoses": [], "started_at": now_iso(),
            "closed_at": None, "created_by": actor["id"],
        }
        data["encounters"].append(encounter)
        if appointment_id:
            appt["status"] = "checked_in"
            appt["encounter_id"] = encounter["id"]
        audit(data, actor, "encounter.started", encounter["id"])
        return encounter
    return store.update(op)


def _open_encounter(data, encounter_id, actor):
    encounter = find(data["encounters"], encounter_id, "الزيارة")
    if encounter["status"] != "open":
        raise ServiceError("الزيارة مغلقة ولا يمكن تعديلها.")
    provider = find(data["provider_profiles"], encounter["provider_id"], "مقدم الخدمة")
    if provider["user_id"] != actor["id"] and actor["role"] != "admin":
        raise ServiceError("هذه الزيارة تخص طبيباً آخر.")
    return encounter, provider


def save_notes(store, encounter_id, values, actor):
    def op(data):
        encounter, _ = _open_encounter(data, encounter_id, actor)
        encounter.update({
            "chief_complaint": clean(values, "chief_complaint", 300),
            "subjective": clean(values, "subjective", 4000), "objective": clean(values, "objective", 4000),
            "assessment": clean(values, "assessment", 4000), "plan": clean(values, "plan", 4000),
            "diagnoses": split_list(values.get("diagnoses", "")),
        })
        audit(data, actor, "encounter.notes_saved", encounter_id)
        return encounter
    return store.update(op)


def close_encounter(store, encounter_id, actor, bill=True):
    def op(data):
        encounter, provider = _open_encounter(data, encounter_id, actor)
        if not encounter["assessment"].strip() and not encounter["diagnoses"]:
            raise ServiceError("سجّل التقييم أو التشخيص قبل إغلاق الزيارة.")
        encounter["status"] = "closed"
        encounter["closed_at"] = now_iso()
        if encounter["appointment_id"]:
            find(data["appointments"], encounter["appointment_id"], "الموعد")["status"] = "completed"
        if bill and provider["consultation_fee"] > 0:
            create_invoice_in(
                data, "clinic", encounter["patient_id"],
                [{"description": f"كشف — {provider['full_name']}", "quantity": 1,
                  "unit_price": provider["consultation_fee"], "ref_type": "encounter",
                  "ref_id": encounter_id}],
                actor, "encounter", encounter_id)
        audit(data, actor, "encounter.closed", encounter_id)
        return encounter
    return store.update(op)


def order_labs(store, encounter_id, test_ids, actor):
    data = store.read()
    encounter, _ = _open_encounter(data, encounter_id, actor)
    return lab.create_order(store, encounter["patient_id"], test_ids, actor,
                            encounter_id=encounter_id, provider_id=encounter["provider_id"], source="clinic")


def _parse_items(data, values):
    names, doses = values.getlist("drug_name"), values.getlist("dose")
    freqs, days = values.getlist("frequency"), values.getlist("duration_days")
    qtys, drug_ids = values.getlist("quantity"), values.getlist("drug_id")
    notes = values.getlist("instructions")
    items = []
    for i, name in enumerate(names):
        name = name.strip()
        drug_id = drug_ids[i] if i < len(drug_ids) else ""
        if drug_id:
            drug = find(data["drugs"], drug_id, "الدواء")
            name = name or drug["generic_name"]
        if not name:
            continue
        items.append({
            "drug_id": drug_id or None, "drug_name": name[:160],
            "dose": (doses[i] if i < len(doses) else "").strip()[:80],
            "frequency": (freqs[i] if i < len(freqs) else "").strip()[:80],
            "duration_days": int(parse_number(days[i] if i < len(days) and days[i] else 1, "مدة العلاج",
                                              minimum=1, maximum=365, places=0)),
            "quantity": parse_number(qtys[i] if i < len(qtys) and qtys[i] else 1, "الكمية",
                                     minimum=0.001, maximum=10000, places=3),
            "instructions": (notes[i] if i < len(notes) else "").strip()[:200],
            "dispensed_quantity": 0.0,
        })
    if not items:
        raise ServiceError("أضف دواءً واحداً على الأقل.")
    if len(items) > 30:
        raise ServiceError("الحد الأقصى 30 دواءً في الوصفة.")
    return items


def prescribe(store, encounter_id, values, actor):
    override = (values.get("allergy_override_reason", "") or "").strip()

    def op(data):
        encounter, provider = _open_encounter(data, encounter_id, actor)
        items = _parse_items(data, values)
        conflicts = allergy_conflicts(get_profile(data, encounter["patient_id"]),
                                      [i["drug_name"] for i in items])
        if conflicts and not override:
            raise ServiceError("تحذير حساسية: " + "، ".join(conflicts) +
                               ". اكتب سبب التجاوز إن كان القرار سريرياً مقصوداً.")
        prescription = {
            "id": new_id(), "org_id": provider.get("org_id"), "number": short_code("RX"),
            "patient_id": encounter["patient_id"], "encounter_id": encounter_id,
            "provider_id": provider["id"], "status": "issued",
            "notes": clean(values, "notes", 500) + (f" [تجاوز حساسية: {override}]" if conflicts else ""),
            "created_at": now_iso(), "created_by": actor["id"], "source": "clinic",
            "external_ref": "", "dispensed_at": None, "items": items,
        }
        data["prescriptions"].append(prescription)
        audit(data, actor, "prescription.created", prescription["id"])
        emit(data, "prescription.created", {"number": prescription["number"], "source": "clinic"})
        return prescription
    return store.update(op)


def cancel_prescription(store, prescription_id, actor):
    def op(data):
        rx = find(data["prescriptions"], prescription_id, "الوصفة")
        provider = find(data["provider_profiles"], rx["provider_id"], "مقدم الخدمة") if rx["provider_id"] else None
        if actor["role"] != "admin" and not (provider and provider["user_id"] == actor["id"]):
            raise ServiceError("لا يمكنك إلغاء وصفة طبيب آخر.")
        if rx["status"] != "issued":
            raise ServiceError("لا يمكن إلغاء وصفة صُرف جزء منها أو أُغلقت.")
        rx["status"] = "cancelled"
        audit(data, actor, "prescription.cancelled", prescription_id)
        return rx
    return store.update(op)
