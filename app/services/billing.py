"""Invoices and payments shared by lab, clinic and pharmacy."""
from app.core.common import ServiceError, audit, find, new_id, now_iso, parse_number, short_code
from app.core.events import emit

METHODS = ("cash", "card", "transfer", "insurance")


def create_invoice_in(data, module, patient_id, lines, actor, source_type="", source_id="", discount=0.0):
    """Create an invoice inside an open transaction. ``lines``: description, quantity, unit_price."""
    built = []
    for line in lines:
        qty, price = float(line["quantity"]), float(line["unit_price"])
        built.append({"description": line["description"], "quantity": qty, "unit_price": price,
                      "total": round(qty * price, 2), "ref_type": line.get("ref_type", ""),
                      "ref_id": line.get("ref_id", "")})
    subtotal = round(sum(line["total"] for line in built), 2)
    discount = min(max(float(discount), 0.0), subtotal)
    invoice = {
        "id": new_id(), "org_id": data["organizations"][0]["id"] if data["organizations"] else None,
        "number": short_code("INV"), "module": module, "patient_id": patient_id,
        "source_type": source_type, "source_id": source_id, "subtotal": subtotal,
        "discount": round(discount, 2), "total": round(subtotal - discount, 2), "paid": 0.0,
        "status": "unpaid" if subtotal - discount > 0 else "paid", "lines": built,
        "created_at": now_iso(), "created_by": actor["id"] if actor else None,
    }
    data["invoices"].append(invoice)
    return invoice


def apply_credit_in(data, invoice_id, amount, description, actor):
    """Reduce an invoice (return/credit note). Any amount already collected beyond the new
    total is recorded as a refund payment (negative) so cash reconciles."""
    invoice = find(data["invoices"], invoice_id, "الفاتورة")
    amount = min(round(float(amount), 2), invoice["total"])
    invoice["lines"].append({"description": description, "quantity": 1, "unit_price": -amount, "total": -amount,
                             "ref_type": "credit", "ref_id": ""})
    invoice["subtotal"] = round(invoice["subtotal"] - amount, 2)
    invoice["total"] = round(invoice["total"] - amount, 2)
    if invoice["paid"] > invoice["total"] + 0.001:
        refund = round(invoice["paid"] - invoice["total"], 2)
        data["payments"].append({"id": new_id(), "invoice_id": invoice_id, "amount": -refund, "method": "cash",
                                 "reference": description[:80], "at": now_iso(), "by": actor["id"] if actor else None})
        invoice["paid"] = invoice["total"]
    invoice["status"] = "paid" if invoice["paid"] >= invoice["total"] - 0.001 else ("partial" if invoice["paid"] > 0 else "unpaid")
    _sync_source(data, invoice)
    return invoice


def _sync_source(data, invoice):
    if invoice["source_type"] == "lab_order":
        for order in data["orders"]:
            if order["id"] == invoice["source_id"]:
                order["paid"] = invoice["paid"]


def apply_payment_in(data, invoice_id, amount, method, reference, actor):
    """Record a payment inside an open transaction (shared by the cashier and online payments)."""
    invoice = find(data["invoices"], invoice_id, "الفاتورة")
    due = round(invoice["total"] - invoice["paid"], 2)
    if amount > due + 0.001:
        raise ServiceError(f"المبلغ أكبر من المتبقي ({due:.2f}).")
    data["payments"].append({
        "id": new_id(), "invoice_id": invoice_id, "amount": amount, "method": method,
        "reference": (reference or "").strip()[:80], "at": now_iso(), "by": actor.get("id"),
    })
    invoice["paid"] = round(invoice["paid"] + amount, 2)
    invoice["status"] = "paid" if invoice["paid"] >= invoice["total"] - 0.001 else "partial"
    _sync_source(data, invoice)
    audit(data, actor, "invoice.payment_recorded", invoice_id)
    if invoice["status"] == "paid":
        emit(data, "invoice.paid", {"number": invoice["number"], "total": invoice["total"]})
    return invoice


def record_payment(store, invoice_id, values, actor):
    amount = parse_number(values.get("amount", ""), "المبلغ", minimum=0.01, maximum=10_000_000)
    method = values.get("method", "cash")
    if method not in METHODS:
        raise ServiceError("طريقة الدفع غير صالحة.")
    return store.update(lambda data: apply_payment_in(data, invoice_id, amount, method,
                                                      values.get("reference", ""), actor))


def summary(data, module=None):
    invoices = [i for i in data["invoices"] if not module or i["module"] == module]
    return {
        "billed": round(sum(i["total"] for i in invoices), 2),
        "collected": round(sum(i["paid"] for i in invoices), 2),
        "outstanding": round(sum(i["total"] - i["paid"] for i in invoices), 2),
        "count": len(invoices),
    }
