"""Management analytics and CSV exports."""
import csv
import io
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

EXPORTS = {
    "patients": ("patients", ["medical_record_number", "name", "gender", "date_of_birth", "phone", "national_id", "created_at"]),
    "invoices": ("invoices", ["number", "module", "patient_id", "subtotal", "discount", "total", "paid", "status", "created_at"]),
    "payments": ("payments", ["invoice_id", "amount", "method", "reference", "at"]),
    "appointments": ("appointments", ["kind", "patient_id", "provider_id", "start_at", "status", "source", "reason"]),
    "sales": ("sales", ["number", "patient_id", "total", "status", "created_at"]),
    "lab_orders": ("orders", ["number", "patient_name", "total", "paid", "status", "created_at", "approved_at", "source"]),
}


def _safe(value):
    """Neutralise spreadsheet formula injection in exported cells."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def to_csv(data, name):
    collection, columns = EXPORTS[name]
    out = io.StringIO()
    out.write("﻿")  # BOM so Excel opens Arabic correctly
    writer = csv.writer(out)
    writer.writerow(columns)
    for record in data[collection]:
        writer.writerow([_safe(record.get(c)) for c in columns])
    return out.getvalue()


def overview(data, days=30, today=None):
    today = today or date.today()
    start = (today - timedelta(days=days - 1)).isoformat()
    in_range = lambda stamp: (stamp or "")[:10] >= start  # noqa: E731

    billed = defaultdict(float)
    for inv in data["invoices"]:
        if in_range(inv["created_at"]):
            billed[inv["module"]] += inv["total"]
    collected = round(sum(p["amount"] for p in data["payments"] if in_range(p["at"])), 2)
    by_day = defaultdict(float)
    for p in data["payments"]:
        if in_range(p["at"]):
            by_day[p["at"][:10]] += p["amount"]

    tests = Counter()
    for order in data["orders"]:
        if in_range(order["created_at"]):
            for item in order["test_items"]:
                tests[item["name"]] += 1
    drugs = Counter()
    for sale in data["sales"]:
        if in_range(sale["created_at"]):
            for line in sale["lines"]:
                drugs[line["drug_name"]] += line["quantity"]

    appts = [a for a in data["appointments"] if a["start_at"][:10] >= start and a["start_at"][:10] <= today.isoformat()]
    status = Counter(a["status"] for a in appts)
    closed = status["completed"] + status["no_show"]
    turnaround = []
    for order in data["orders"]:
        if order.get("approved_at") and in_range(order["created_at"]):
            delta = datetime.fromisoformat(order["approved_at"]) - datetime.fromisoformat(order["created_at"])
            turnaround.append(delta.total_seconds() / 3600)
    receivable = [i for i in data["invoices"] if i["total"] - i["paid"] > 0.001]
    return {
        "days": days,
        "billed": {k: round(v, 2) for k, v in sorted(billed.items())},
        "billed_total": round(sum(billed.values()), 2),
        "collected": collected,
        "collected_by_day": dict(sorted((k, round(v, 2)) for k, v in by_day.items())),
        "top_tests": tests.most_common(8),
        "top_drugs": [(n, round(q, 2)) for n, q in drugs.most_common(8)],
        "appointments": dict(status),
        "no_show_rate": round(100 * status["no_show"] / closed, 1) if closed else None,
        "lab_turnaround_hours": round(sum(turnaround) / len(turnaround), 1) if turnaround else None,
        "new_patients": sum(1 for p in data["patients"] if in_range(p["created_at"])),
        "receivable": round(sum(i["total"] - i["paid"] for i in receivable), 2),
        "receivable_count": len(receivable),
    }
