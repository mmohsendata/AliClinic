"""Longitudinal medical profile: allergies, conditions, medications, vitals."""
from app.core.common import ServiceError, audit, clean, find, new_id, now_iso, parse_number, split_list

BLOOD_TYPES = ("", "A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-")


def get_profile(data, patient_id):
    return next((p for p in data["medical_profiles"] if p["patient_id"] == patient_id), None) or {
        "patient_id": patient_id, "blood_type": "", "allergies": [], "chronic_conditions": [],
        "current_medications": [], "family_history": "", "notes": "",
    }


def update_profile(store, patient_id, values, actor):
    blood = values.get("blood_type", "")
    if blood not in BLOOD_TYPES:
        raise ServiceError("فصيلة الدم غير صالحة.")

    def op(data):
        find(data["patients"], patient_id, "المريض")
        profile = next((p for p in data["medical_profiles"] if p["patient_id"] == patient_id), None)
        if profile is None:
            profile = {"id": new_id(), "patient_id": patient_id}
            data["medical_profiles"].append(profile)
        profile.update({
            "blood_type": blood, "allergies": split_list(values.get("allergies", "")),
            "chronic_conditions": split_list(values.get("chronic_conditions", "")),
            "current_medications": split_list(values.get("current_medications", "")),
            "family_history": clean(values, "family_history", 1000), "notes": clean(values, "notes", 2000),
            "updated_at": now_iso(), "updated_by": actor["id"],
        })
        audit(data, actor, "medical_profile.updated", patient_id)
        return profile
    return store.update(op)


def record_vitals(store, patient_id, values, actor, encounter_id=None):
    def num(key, label, lo, hi, places=1):
        raw = (values.get(key, "") or "").strip()
        return parse_number(raw, label, minimum=lo, maximum=hi, places=places) if raw else None

    weight, height = num("weight_kg", "الوزن", 0.5, 500), num("height_cm", "الطول", 20, 260)
    reading = {
        "weight_kg": weight, "height_cm": height,
        "bmi": round(weight / (height / 100) ** 2, 1) if weight and height else None,
        "systolic": num("systolic", "الضغط الانقباضي", 40, 300, 0),
        "diastolic": num("diastolic", "الضغط الانبساطي", 20, 200, 0),
        "heart_rate": num("heart_rate", "النبض", 20, 300, 0),
        "temperature_c": num("temperature_c", "الحرارة", 30, 45),
        "spo2": num("spo2", "تشبع الأكسجين", 50, 100, 0),
        "glucose_mg_dl": num("glucose_mg_dl", "السكر", 10, 1500),
    }
    if all(v is None for k, v in reading.items() if k != "bmi"):
        raise ServiceError("أدخل قياساً حيوياً واحداً على الأقل.")
    for key in ("systolic", "diastolic", "heart_rate", "spo2"):
        if reading[key] is not None:
            reading[key] = int(reading[key])
    if (reading["systolic"] is None) != (reading["diastolic"] is None):
        raise ServiceError("أدخل الضغط الانقباضي والانبساطي معاً.")
    if reading["systolic"] and reading["systolic"] <= reading["diastolic"]:
        raise ServiceError("الضغط الانقباضي يجب أن يكون أكبر من الانبساطي.")

    def op(data):
        find(data["patients"], patient_id, "المريض")
        record = {"id": new_id(), "patient_id": patient_id, "encounter_id": encounter_id,
                  "recorded_at": now_iso(), "recorded_by": actor["id"], **reading}
        data["vitals"].append(record)
        audit(data, actor, "vitals.recorded", record["id"])
        return record
    return store.update(op)


def allergy_conflicts(profile, names):
    """Allergies that match a drug by name, by drug class, or by documented cross-reactivity."""
    from app.services.drug_classes import CROSS, allergy_classes, classes_of

    hits = set()
    for allergy in profile.get("allergies", []):
        a = allergy.casefold()
        a_classes = allergy_classes(allergy)
        for name in names:
            n = (name or "").casefold()
            if not n:
                continue
            d_classes = classes_of(n)
            if a in n or n in a or (a_classes & d_classes):
                hits.add(allergy)
            elif any(CROSS.get(c, set()) & d_classes for c in a_classes):
                hits.add(f"{allergy} (تحسس متصالب محتمل)")
    return sorted(hits)


def patient_summary(data, patient_id):
    patient = find(data["patients"], patient_id, "المريض")
    return {
        "patient": patient,
        "profile": get_profile(data, patient_id),
        "vitals": sorted((v for v in data["vitals"] if v["patient_id"] == patient_id),
                         key=lambda v: v["recorded_at"], reverse=True),
        "appointments": sorted((a for a in data["appointments"] if a["patient_id"] == patient_id),
                               key=lambda a: a["start_at"], reverse=True),
        "encounters": sorted((e for e in data["encounters"] if e["patient_id"] == patient_id),
                             key=lambda e: e["started_at"], reverse=True),
        "lab_orders": sorted((o for o in data["orders"] if o["patient_id"] == patient_id),
                             key=lambda o: o["created_at"], reverse=True),
        "prescriptions": sorted((p for p in data["prescriptions"] if p["patient_id"] == patient_id),
                                key=lambda p: p["created_at"], reverse=True),
        "invoices": sorted((i for i in data["invoices"] if i["patient_id"] == patient_id),
                           key=lambda i: i["created_at"], reverse=True),
    }
