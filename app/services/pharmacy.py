"""Pharmacy: drug catalog, batch/expiry stock (FEFO), prescription dispensing and POS."""
from datetime import date, timedelta

from app.core.common import ServiceError, audit, clean, find, new_id, now_iso, parse_number, short_code
from app.core.events import emit
from app.services.billing import create_invoice_in
from app.services.medical import allergy_conflicts, get_profile

EXPIRY_WARNING_DAYS = 90
MOVEMENTS = ("receive", "sale", "adjustment", "write_off", "return", "return_discard")


def create_supplier(store, values, actor):
    name = clean(values, "name", 120)
    if not name:
        raise ServiceError("اسم المورد مطلوب.")

    def op(data):
        if any(s["name"].casefold() == name.casefold() for s in data["suppliers"]):
            raise ServiceError("المورد مسجل بالفعل.")
        supplier = {"id": new_id(), "name": name, "phone": clean(values, "phone", 30),
                    "address": clean(values, "address", 200), "active": True}
        data["suppliers"].append(supplier)
        audit(data, actor, "supplier.created", supplier["id"])
        return supplier
    return store.update(op)


def create_drug(store, values, actor):
    generic = clean(values, "generic_name", 160)
    if not generic:
        raise ServiceError("الاسم العلمي مطلوب.")
    price = parse_number(values.get("price", ""), "السعر", minimum=0, maximum=1_000_000)
    reorder = parse_number(values.get("reorder_level", "0") or 0, "حد إعادة الطلب", minimum=0, places=3)
    controlled = values.get("controlled") == "yes"

    def op(data):
        sku = clean(values, "sku", 40).upper() or f"D-{new_id()[:6].upper()}"
        if any(d["sku"] == sku for d in data["drugs"]):
            raise ServiceError("رمز الصنف مستخدم بالفعل.")
        barcode = clean(values, "barcode", 40)
        if barcode and any(d["barcode"] == barcode for d in data["drugs"]):
            raise ServiceError("الباركود مستخدم بالفعل.")
        drug = {
            "id": new_id(), "sku": sku, "barcode": barcode, "generic_name": generic,
            "brand_name": clean(values, "brand_name", 160), "strength": clean(values, "strength", 60),
            "form": clean(values, "form", 60), "unit": clean(values, "unit", 32) or "علبة",
            "price": price, "reorder_level": reorder, "controlled": controlled,
            "requires_prescription": controlled or values.get("requires_prescription") == "yes",
            "active": True, "created_at": now_iso(),
        }
        data["drugs"].append(drug)
        audit(data, actor, "drug.created", drug["id"])
        return drug
    return store.update(op)


def _parse_receive(values, today):
    quantity = parse_number(values.get("quantity", ""), "الكمية", minimum=0.001, maximum=1_000_000, places=3)
    cost = parse_number(values.get("unit_cost", "0") or 0, "تكلفة الوحدة", minimum=0)
    try:
        expiry = date.fromisoformat(values.get("expiry_date", ""))
    except ValueError as exc:
        raise ServiceError("تاريخ الانتهاء غير صالح.") from exc
    if expiry <= today:
        raise ServiceError("لا يمكن استلام دفعة منتهية الصلاحية.")
    batch_number = clean(values, "batch_number", 60)
    if not batch_number:
        raise ServiceError("رقم التشغيلة مطلوب.")
    return quantity, cost, expiry, batch_number


def _receive_in(data, values, actor, today, drug_id, supplier_id=None):
    quantity, cost, expiry, batch_number = _parse_receive(values, today)
    drug = find(data["drugs"], drug_id, "الدواء")
    if supplier_id:
        find(data["suppliers"], supplier_id, "المورد")
    batch = next((b for b in data["drug_batches"]
                  if b["drug_id"] == drug["id"] and b["batch_number"] == batch_number), None)
    if batch:
        if batch["expiry_date"] != expiry.isoformat():
            raise ServiceError("رقم التشغيلة موجود بتاريخ انتهاء مختلف؛ راجع البيانات.")
        batch["quantity_received"] = round(batch["quantity_received"] + quantity, 3)
        batch["quantity_on_hand"] = round(batch["quantity_on_hand"] + quantity, 3)
    else:
        batch = {"id": new_id(), "drug_id": drug["id"], "batch_number": batch_number,
                 "expiry_date": expiry.isoformat(), "quantity_received": quantity,
                 "quantity_on_hand": quantity, "unit_cost": cost, "supplier_id": supplier_id,
                 "received_at": now_iso(), "received_by": actor["id"] if actor else None}
        data["drug_batches"].append(batch)
    _movement(data, drug["id"], batch["id"], "receive", quantity, "batch", batch["id"], "", actor)
    audit(data, actor, "stock.received", batch["id"])
    return batch


def receive_batch(store, values, actor, today=None):
    today = today or date.today()
    _parse_receive(values, today)  # fail fast before taking the lock

    def op(data):
        return _receive_in(data, values, actor, today, values.get("drug_id", ""), values.get("supplier_id") or None)
    return store.update(op)


def create_purchase_order(store, supplier_id, lines, notes, actor):
    clean_lines = []
    for line in lines:
        qty = parse_number(line.get("quantity", ""), "الكمية", minimum=0.001, maximum=1_000_000, places=3)
        cost = parse_number(line.get("unit_cost", "0") or 0, "التكلفة", minimum=0)
        clean_lines.append({"drug_id": line["drug_id"], "quantity": qty, "unit_cost": cost, "received_quantity": 0.0})
    if not clean_lines:
        raise ServiceError("أضف صنفاً واحداً على الأقل.")

    def op(data):
        find(data["suppliers"], supplier_id, "المورد")
        for line in clean_lines:
            find(data["drugs"], line["drug_id"], "الدواء")
        po = {"id": new_id(), "number": short_code("PO"), "supplier_id": supplier_id, "status": "ordered",
              "notes": (notes or "").strip()[:300], "created_at": now_iso(), "created_by": actor["id"],
              "received_at": None, "lines": clean_lines}
        data["purchase_orders"].append(po)
        audit(data, actor, "purchase_order.created", po["id"])
        return po
    return store.update(op)


def receive_purchase_order(store, po_id, entries, actor, today=None):
    """``entries``: one dict per line index with batch_number, expiry_date and received quantity.
    Lines with an empty quantity are skipped (partial receipt); the PO closes when all are complete."""
    today = today or date.today()

    def op(data):
        po = find(data["purchase_orders"], po_id, "أمر الشراء")
        if po["status"] == "received":
            raise ServiceError("أمر الشراء مستلم بالكامل.")
        for index, entry in enumerate(entries):
            if not (entry.get("quantity") or "").strip():
                continue
            line = po["lines"][index]
            qty = parse_number(entry["quantity"], "الكمية", minimum=0.001, places=3)
            if line["received_quantity"] + qty > line["quantity"] + 0.0005:
                raise ServiceError("الكمية المستلمة تتجاوز المطلوبة في أمر الشراء.")
            _receive_in(data, {**entry, "unit_cost": line["unit_cost"]}, actor, today, line["drug_id"], po["supplier_id"])
            line["received_quantity"] = round(line["received_quantity"] + qty, 3)
        done = all(l["received_quantity"] + 0.0005 >= l["quantity"] for l in po["lines"])
        po["status"] = "received" if done else "partially_received"
        po["received_at"] = now_iso() if done else po["received_at"]
        audit(data, actor, "purchase_order.received", po_id)
        return po
    return store.update(op)


def return_sale(store, sale_id, lines, reason, restock, actor):
    """Customer return. Refund is credited to the invoice. Returned medicine is NOT restocked
    unless ``restock`` is set explicitly (many regulators forbid re-selling dispensed medicine);
    controlled drugs are never restocked."""
    from app.services.billing import apply_credit_in
    reason = (reason or "").strip()
    if not reason:
        raise ServiceError("اكتب سبب المرتجع.")
    wanted = {}
    for line in lines:
        qty = parse_number(line.get("quantity", ""), "الكمية", minimum=0.001, places=3)
        wanted[line["drug_id"]] = round(wanted.get(line["drug_id"], 0) + qty, 3)
    if not wanted:
        raise ServiceError("حدد صنفاً واحداً على الأقل للإرجاع.")

    def op(data):
        sale = find(data["sales"], sale_id, "عملية البيع")
        returned = {}
        for ret in data["sale_returns"]:
            if ret["sale_id"] == sale_id:
                for l in ret["lines"]:
                    returned[l["drug_id"]] = round(returned.get(l["drug_id"], 0) + l["quantity"], 3)
        ret_lines, total = [], 0.0
        for drug_id, qty in wanted.items():
            sold = next((l for l in sale["lines"] if l["drug_id"] == drug_id), None)
            if sold is None:
                raise ServiceError("الصنف غير موجود في عملية البيع.")
            if qty + returned.get(drug_id, 0) > sold["quantity"] + 0.0005:
                raise ServiceError(f"كمية الإرجاع تتجاوز المباع للصنف {sold['drug_name']}.")
            drug = find(data["drugs"], drug_id, "الدواء")
            if drug["controlled"] and actor["role"] not in {"pharmacist", "admin"}:
                raise ServiceError("إرجاع الأدوية المراقبة يتطلب صيدلياً.")
            remaining = qty
            for alloc in sold["allocations"]:  # give stock back to the batches it came from, in order
                take = round(min(alloc["quantity"], remaining), 3)
                if take <= 0:
                    continue
                batch = find(data["drug_batches"], alloc["batch_id"], "التشغيلة")
                if restock and not drug["controlled"]:
                    batch["quantity_on_hand"] = round(batch["quantity_on_hand"] + take, 3)
                _movement(data, drug_id, batch["id"], "return" if restock and not drug["controlled"] else "return_discard",
                          take if restock and not drug["controlled"] else 0, "sale_return", sale_id, reason, actor)
                ret_lines.append({"drug_id": drug_id, "batch_id": batch["id"], "quantity": take,
                                  "amount": round(take * sold["unit_price"], 2)})
                remaining = round(remaining - take, 3)
                if remaining <= 0:
                    break
            total += round(qty * sold["unit_price"], 2)
        ret = {"id": new_id(), "sale_id": sale_id, "number": short_code("RET"), "reason": reason[:300],
               "total": round(total, 2), "restock": bool(restock), "created_at": now_iso(),
               "created_by": actor["id"], "lines": ret_lines}
        data["sale_returns"].append(ret)
        apply_credit_in(data, sale["invoice_id"], ret["total"], f"مرتجع {ret['number']}", actor)
        if sale["prescription_id"]:
            rx = find(data["prescriptions"], sale["prescription_id"], "الوصفة")
            for drug_id, qty in wanted.items():
                item = next((i for i in rx["items"] if i.get("drug_id") == drug_id), None)
                if item:
                    item["dispensed_quantity"] = max(0.0, round(item["dispensed_quantity"] - qty, 3))
            rx["status"] = "issued" if all(i["dispensed_quantity"] <= 0 for i in rx["items"]) else "partially_dispensed"
            rx["dispensed_at"] = None
        audit(data, actor, "sale.returned", ret["id"])
        return ret
    return store.update(op)


def _movement(data, drug_id, batch_id, kind, quantity, ref_type, ref_id, reason, actor):
    data["stock_movements"].append({
        "id": new_id(), "drug_id": drug_id, "batch_id": batch_id, "movement_type": kind,
        "quantity": quantity, "ref_type": ref_type, "ref_id": ref_id, "reason": reason,
        "at": now_iso(), "by": actor["id"] if actor else None,
    })


def sellable_batches(data, drug_id, today=None):
    """Non-expired batches with stock, earliest expiry first (FEFO)."""
    today = (today or date.today()).isoformat()
    return sorted((b for b in data["drug_batches"]
                   if b["drug_id"] == drug_id and b["quantity_on_hand"] > 0 and b["expiry_date"] > today),
                  key=lambda b: (b["expiry_date"], b["received_at"]))


def stock_on_hand(data, drug_id, today=None):
    return round(sum(b["quantity_on_hand"] for b in sellable_batches(data, drug_id, today)), 3)


def adjust_batch(store, batch_id, delta, reason, actor, write_off=False):
    reason = (reason or "").strip()
    if not reason:
        raise ServiceError("اكتب سبب التسوية.")
    delta = parse_number(delta, "الكمية", places=3)
    if delta == 0:
        raise ServiceError("الكمية يجب ألا تساوي صفراً.")

    def op(data):
        batch = find(data["drug_batches"], batch_id, "التشغيلة")
        if batch["quantity_on_hand"] + delta < -0.0005:
            raise ServiceError("التسوية تجعل الرصيد سالباً.")
        batch["quantity_on_hand"] = round(batch["quantity_on_hand"] + delta, 3)
        _movement(data, batch["drug_id"], batch_id, "write_off" if write_off else "adjustment",
                  delta, "batch", batch_id, reason, actor)
        audit(data, actor, "stock.written_off" if write_off else "stock.adjusted", batch_id)
        return batch
    return store.update(op)


def sell(store, lines, actor, patient_id=None, prescription_id=None, allergy_override="", today=None):
    """Dispense/sell. ``lines``: [{drug_id, quantity}]. FEFO allocation, all-or-nothing."""
    allergy_override = (allergy_override or "").strip()
    wanted = {}
    for line in lines:
        qty = parse_number(line.get("quantity", ""), "الكمية", minimum=0.001, maximum=100000, places=3)
        wanted[line["drug_id"]] = round(wanted.get(line["drug_id"], 0) + qty, 3)
    if not wanted:
        raise ServiceError("أضف صنفاً واحداً على الأقل.")

    def op(data):
        patient = find(data["patients"], patient_id, "المريض") if patient_id else None
        rx = find(data["prescriptions"], prescription_id, "الوصفة") if prescription_id else None
        if rx:
            _link_items(data, rx)
            if rx["status"] not in {"issued", "partially_dispensed"}:
                raise ServiceError("الوصفة غير قابلة للصرف.")
            if patient_id and rx["patient_id"] != patient_id:
                raise ServiceError("الوصفة لا تخص هذا المريض.")
            patient = find(data["patients"], rx["patient_id"], "المريض")
        drugs = {d_id: find(data["drugs"], d_id, "الدواء") for d_id in wanted}
        for drug in drugs.values():
            if not drug["active"]:
                raise ServiceError(f"الصنف {drug['generic_name']} غير نشط.")
            if drug["requires_prescription"] and not rx:
                raise ServiceError(f"الصنف {drug['generic_name']} يتطلب وصفة طبية.")
            if drug["controlled"] and actor["role"] not in {"pharmacist", "admin"}:
                raise ServiceError("صرف الأدوية المراقبة يتطلب صيدلياً.")
        if rx:
            for d_id, qty in wanted.items():
                item = next((i for i in rx["items"] if i.get("drug_id") == d_id), None)
                if item is None:
                    raise ServiceError(f"{drugs[d_id]['generic_name']} غير موجود في الوصفة.")
                if item["dispensed_quantity"] + qty > item["quantity"] + 0.0005:
                    raise ServiceError(f"الكمية تتجاوز المتبقي في الوصفة للصنف {drugs[d_id]['generic_name']}.")
        if patient:
            conflicts = allergy_conflicts(get_profile(data, patient["id"]),
                                          [n for d in drugs.values() for n in (d["generic_name"], d["brand_name"])])
            if conflicts and not allergy_override:
                raise ServiceError("تحذير حساسية: " + "، ".join(conflicts) + ". اكتب سبب التجاوز للمتابعة.")
        sale_lines, total = [], 0.0
        sale_id = new_id()
        for d_id, qty in wanted.items():
            remaining, allocations = qty, []
            for batch in sellable_batches(data, d_id, today):
                take = round(min(batch["quantity_on_hand"], remaining), 3)
                allocations.append({"batch_id": batch["id"], "batch_number": batch["batch_number"], "quantity": take})
                batch["quantity_on_hand"] = round(batch["quantity_on_hand"] - take, 3)
                _movement(data, d_id, batch["id"], "sale", -take, "sale", sale_id, "", actor)
                remaining = round(remaining - take, 3)
                if remaining <= 0:
                    break
            if remaining > 0:
                raise ServiceError(f"الرصيد غير كافٍ للصنف {drugs[d_id]['generic_name']} "
                                   f"(المتاح {qty - remaining:g}).")
            line_total = round(qty * drugs[d_id]["price"], 2)
            total += line_total
            sale_lines.append({"drug_id": d_id, "drug_name": drugs[d_id]["generic_name"], "quantity": qty,
                               "unit_price": drugs[d_id]["price"], "total": line_total, "allocations": allocations})
        invoice = create_invoice_in(
            data, "pharmacy", patient["id"] if patient else None,
            [{"description": l["drug_name"], "quantity": l["quantity"], "unit_price": l["unit_price"],
              "ref_type": "drug", "ref_id": l["drug_id"]} for l in sale_lines],
            actor, "sale", sale_id)
        sale = {"id": sale_id, "org_id": invoice["org_id"], "number": short_code("SALE"),
                "patient_id": patient["id"] if patient else None, "prescription_id": prescription_id,
                "invoice_id": invoice["id"], "total": round(total, 2), "status": "completed",
                "created_at": now_iso(), "created_by": actor["id"],
                "pharmacist_id": actor["id"] if actor["role"] == "pharmacist" else None, "lines": sale_lines}
        data["sales"].append(sale)
        if rx:
            for line in sale_lines:
                next(i for i in rx["items"] if i.get("drug_id") == line["drug_id"])["dispensed_quantity"] = round(
                    next(i for i in rx["items"] if i.get("drug_id") == line["drug_id"])["dispensed_quantity"]
                    + line["quantity"], 3)
            done = all(i["dispensed_quantity"] + 0.0005 >= i["quantity"] for i in rx["items"])
            rx["status"] = "dispensed" if done else "partially_dispensed"
            rx["dispensed_at"] = now_iso() if done else rx["dispensed_at"]
        audit(data, actor, "sale.completed", sale_id)
        emit(data, "pharmacy.sale.completed", {"number": sale["number"], "total": sale["total"]})
        return sale
    return store.update(op)


def _link_items(data, rx):
    for item in rx["items"]:
        if item.get("drug_id"):
            continue
        name = item["drug_name"].casefold()
        match = next((d for d in data["drugs"]
                      if name in {d["generic_name"].casefold(), d["brand_name"].casefold()}), None)
        if match:
            item["drug_id"] = match["id"]


def link_prescription_items(store, prescription_id, actor):
    def op(data):
        rx = find(data["prescriptions"], prescription_id, "الوصفة")
        _link_items(data, rx)
        return rx
    return store.update(op)


def map_prescription_item(store, prescription_id, index, drug_id, actor):
    """Pharmacist resolves a free-text prescription line to a catalog drug."""
    def op(data):
        rx = find(data["prescriptions"], prescription_id, "الوصفة")
        find(data["drugs"], drug_id, "الدواء")
        if not 0 <= index < len(rx["items"]):
            raise ServiceError("بند الوصفة غير موجود.")
        rx["items"][index]["drug_id"] = drug_id
        audit(data, actor, "prescription.item_mapped", prescription_id)
        return rx
    return store.update(op)


def alerts(data, today=None):
    today = today or date.today()
    soon = (today + timedelta(days=EXPIRY_WARNING_DAYS)).isoformat()
    drugs = {d["id"]: d for d in data["drugs"]}
    low = []
    for drug in data["drugs"]:
        if drug["active"]:
            on_hand = stock_on_hand(data, drug["id"], today)
            if on_hand <= drug["reorder_level"]:
                low.append({"drug": drug, "on_hand": on_hand})
    expiring = [{"batch": b, "drug": drugs[b["drug_id"]]} for b in data["drug_batches"]
                if b["quantity_on_hand"] > 0 and today.isoformat() < b["expiry_date"] <= soon]
    expired = [{"batch": b, "drug": drugs[b["drug_id"]]} for b in data["drug_batches"]
               if b["quantity_on_hand"] > 0 and b["expiry_date"] <= today.isoformat()]
    return {"low_stock": low, "expiring": sorted(expiring, key=lambda x: x["batch"]["expiry_date"]),
            "expired": expired}
