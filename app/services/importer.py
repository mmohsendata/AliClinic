"""CSV onboarding import for patients, drugs (with opening stock) and lab tests.

Every row goes through the same service functions as the UI, so all business rules and uniqueness checks
apply. ``dry_run`` executes against a throw-away copy of the tenant data, so the report is exactly what a
real import would produce.
"""
import csv
import io
import shutil
import tempfile
from datetime import date, timedelta
from pathlib import Path

from werkzeug.datastructures import MultiDict

from app.core.common import ServiceError, audit
from app.core.store import Store

MAX_ROWS = 5000
MAX_BYTES = 2 * 1024 * 1024
TEMPLATES = {
    "patients": ["name", "phone", "gender", "date_of_birth", "national_id", "email", "address"],
    "drugs": ["generic_name", "brand_name", "strength", "form", "sku", "barcode", "price", "reorder_level",
              "controlled", "requires_prescription", "opening_stock", "batch_number", "expiry_date", "unit_cost"],
    "tests": ["code", "name", "english_name", "category", "price", "sample_type"],
}
_TRUE = {"yes", "y", "true", "1", "نعم"}


def template_csv(kind):
    return "\ufeff" + ",".join(TEMPLATES[kind]) + "\n"


def _row_patient(store, row, actor):
    from app.services.lab import create_patient
    create_patient(store, row, actor)


def _row_test(store, row, actor):
    from app.services.lab import create_test
    create_test(store, row, actor)


def _row_drug(store, row, actor):
    from app.services import pharmacy
    row = dict(row)
    for key in ("controlled", "requires_prescription"):
        row[key] = "yes" if row.get(key, "").strip().lower() in _TRUE else ""
    drug = pharmacy.create_drug(store, row, actor)
    if row.get("opening_stock", "").strip():
        expiry = row.get("expiry_date", "").strip() or (date.today() + timedelta(days=365)).isoformat()
        pharmacy.receive_batch(store, {"drug_id": drug["id"], "quantity": row["opening_stock"],
                                       "batch_number": row.get("batch_number", "").strip() or "OPENING",
                                       "expiry_date": expiry, "unit_cost": row.get("unit_cost", "0")}, actor)


HANDLERS = {"patients": _row_patient, "drugs": _row_drug, "tests": _row_test}


def _run(store, kind, rows, actor):
    imported, errors = 0, []
    for number, row in rows:
        try:
            HANDLERS[kind](store, row, actor)
            imported += 1
        except ServiceError as exc:
            errors.append({"row": number, "error": str(exc)})
    return imported, errors


def import_csv(store, kind, raw: bytes, actor, dry_run=True):
    if kind not in HANDLERS:
        raise ServiceError("نوع الاستيراد غير معروف.")
    if len(raw) > MAX_BYTES:
        raise ServiceError("الملف أكبر من 2MB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ServiceError("احفظ الملف بترميز UTF-8.") from exc
    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip() for h in (reader.fieldnames or [])]
    unknown = [h for h in headers if h not in TEMPLATES[kind]]
    if unknown or not headers:
        raise ServiceError(f"أعمدة غير معروفة: {', '.join(unknown) or 'لا يوجد رأس'}. الأعمدة المسموحة: {', '.join(TEMPLATES[kind])}")
    rows = [(i, {k.strip(): (v or "").strip() for k, v in r.items() if k}) for i, r in enumerate(reader, start=2)]
    rows = [(i, r) for i, r in rows if any(r.values())]
    if len(rows) > MAX_ROWS:
        raise ServiceError(f"الحد الأقصى {MAX_ROWS} صف في الملف الواحد.")
    if dry_run:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "copy"
            with store._lock():
                shutil.copytree(store.dir, copy, ignore=shutil.ignore_patterns(".lock", "*.tmp"))
            imported, errors = _run(Store(copy), kind, rows, actor)
    else:
        imported, errors = _run(store, kind, rows, actor)
        store.update(lambda d: audit(d, actor, f"import.{kind}", f"{imported}/{len(rows)}"))
    return {"dry_run": dry_run, "total": len(rows), "imported": imported, "errors": errors}
