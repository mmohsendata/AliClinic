"""Pharmacy module: catalog, batch stock, prescriptions queue, point of sale."""
from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.core.access import current_user, has_permission, permission_required, store
from app.core.common import ServiceError
from app.services import pharmacy as svc
from app.services import patient_portal as pp

pharmacy = Blueprint("pharmacy", __name__, url_prefix="/pharmacy")
M = "pharmacy"


def _err(exc):
    flash(str(exc), "error")


@pharmacy.get("/")
@permission_required("pharmacy.sell", "pharmacy.stock", module=M)
def home():
    data = store().read()
    sales = sorted(data["sales"], key=lambda s: s["created_at"], reverse=True)
    queue = [r for r in data["prescriptions"] if r["status"] in {"issued", "partially_dispensed"}]
    return render_template("pharmacy_home.html", alerts=svc.alerts(data), sales=sales[:8], queue=queue,
                           drug_count=len(data["drugs"]))


@pharmacy.route("/drugs", methods=["GET", "POST"])
@permission_required("pharmacy.catalog", "pharmacy.sell", module=M)
def drugs():
    if request.method == "POST":
        try:
            svc.create_drug(store(), request.form, current_user())
            flash("تمت إضافة الصنف.", "success")
            return redirect(url_for("pharmacy.drugs"))
        except ServiceError as exc:
            _err(exc)
    data = store().read()
    q = request.args.get("q", "").strip().casefold()
    rows = [{"drug": d, "on_hand": svc.stock_on_hand(data, d["id"])} for d in data["drugs"]
            if not q or q in (d["generic_name"] + d["brand_name"] + d["sku"] + d["barcode"]).casefold()]
    return render_template("pharmacy_drugs.html", rows=rows)


@pharmacy.route("/suppliers", methods=["GET", "POST"])
@permission_required("pharmacy.catalog", "pharmacy.stock", module=M)
def suppliers():
    if request.method == "POST":
        if not has_permission(current_user(), "pharmacy.catalog"):
            flash("ليس لديك صلاحية لإضافة موردين.", "error")
            return redirect(url_for("pharmacy.suppliers"))
        try:
            svc.create_supplier(store(), request.form, current_user())
            flash("تمت إضافة المورد.", "success")
            return redirect(url_for("pharmacy.suppliers"))
        except ServiceError as exc:
            _err(exc)
    data = store().read()
    counts = {}
    for b in data["drug_batches"]:
        counts[b["supplier_id"]] = counts.get(b["supplier_id"], 0) + 1
    return render_template("pharmacy_suppliers.html", suppliers=data["suppliers"], counts=counts,
                           orders={s["id"]: sum(1 for o in data["purchase_orders"] if o["supplier_id"] == s["id"])
                                   for s in data["suppliers"]})


@pharmacy.route("/stock", methods=["GET", "POST"])
@permission_required("pharmacy.stock", module=M)
def stock():
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action == "receive":
                svc.receive_batch(store(), request.form, current_user())
                flash("تم استلام الدفعة.", "success")
            elif action == "supplier":
                svc.create_supplier(store(), request.form, current_user())
                flash("تمت إضافة المورد.", "success")
            elif action in {"adjust", "write_off"}:
                delta = request.form.get("delta", "")
                if action == "write_off":
                    batch = next(b for b in store().read()["drug_batches"] if b["id"] == request.form.get("batch_id"))
                    delta = -batch["quantity_on_hand"]
                svc.adjust_batch(store(), request.form.get("batch_id", ""), delta, request.form.get("reason", ""),
                                 current_user(), write_off=action == "write_off")
                flash("تم تسجيل التسوية.", "success")
            return redirect(url_for("pharmacy.stock"))
        except (ServiceError, StopIteration) as exc:
            _err(exc if isinstance(exc, ServiceError) else ServiceError("التشغيلة غير موجودة."))
    data = store().read()
    drug_map = {d["id"]: d for d in data["drugs"]}
    batches = sorted((b for b in data["drug_batches"] if b["quantity_on_hand"] > 0), key=lambda b: b["expiry_date"])
    return render_template("pharmacy_stock.html", batches=batches, drug_map=drug_map, drugs=data["drugs"],
                           suppliers=data["suppliers"], alerts=svc.alerts(data),
                           movements=sorted(data["stock_movements"], key=lambda m: m["at"], reverse=True)[:25])


@pharmacy.get("/prescriptions")
@permission_required("pharmacy.dispense", module=M)
def queue():
    data = store().read()
    rows = sorted((r for r in data["prescriptions"]), key=lambda r: r["created_at"], reverse=True)
    return render_template("pharmacy_queue.html", rows=rows, patients={p["id"]: p for p in data["patients"]})


@pharmacy.route("/prescriptions/<prescription_id>", methods=["GET", "POST"])
@permission_required("pharmacy.dispense", module=M)
def dispense(prescription_id):
    data = store().read()
    rx = next((r for r in data["prescriptions"] if r["id"] == prescription_id), None)
    if rx is None:
        flash("الوصفة غير موجودة.", "error")
        return redirect(url_for("pharmacy.queue"))
    if request.method == "GET" and any(not i.get("drug_id") for i in rx["items"]):
        rx = svc.link_prescription_items(store(), prescription_id, current_user())
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action == "map":
                svc.map_prescription_item(store(), prescription_id, int(request.form.get("index", "-1")),
                                          request.form.get("drug_id", ""), current_user())
                flash("تم ربط البند بالصنف.", "success")
            else:
                lines = [{"drug_id": i["drug_id"], "quantity": request.form.get(f"qty_{n}", "0")}
                         for n, i in enumerate(rx["items"]) if i.get("drug_id") and float(request.form.get(f"qty_{n}") or 0) > 0]
                sale = svc.sell(store(), lines, current_user(), prescription_id=prescription_id,
                                allergy_override=request.form.get("allergy_override", ""))
                flash(f"تم الصرف — العملية {sale['number']}.", "success")
            return redirect(url_for("pharmacy.dispense", prescription_id=prescription_id))
        except (ServiceError, ValueError) as exc:
            _err(exc if isinstance(exc, ServiceError) else ServiceError("قيمة غير صالحة."))
    drug_map = {d["id"]: d for d in data["drugs"]}
    return render_template("pharmacy_dispense.html", rx=rx, patient=next(p for p in data["patients"] if p["id"] == rx["patient_id"]),
                           drugs=[d for d in data["drugs"] if d["active"]], drug_map=drug_map,
                           stock={d["id"]: svc.stock_on_hand(data, d["id"]) for d in data["drugs"]})


@pharmacy.route("/pos", methods=["GET", "POST"])
@permission_required("pharmacy.sell", module=M)
def pos():
    data = store().read()
    if request.method == "POST":
        by_barcode = {d["barcode"]: d["id"] for d in data["drugs"] if d["barcode"]}
        lines = []
        for d, b, q in zip(request.form.getlist("drug_id"), request.form.getlist("barcode"), request.form.getlist("quantity")):
            drug_id = d or by_barcode.get(b.strip(), "")
            if b.strip() and not drug_id:
                flash(f"باركود غير معروف: {b.strip()}", "error")
                return redirect(url_for("pharmacy.pos"))
            if drug_id and q:
                lines.append({"drug_id": drug_id, "quantity": q})
        try:
            sale = svc.sell(store(), lines, current_user(), patient_id=request.form.get("patient_id") or None,
                            allergy_override=request.form.get("allergy_override", ""))
            flash(f"تمت العملية {sale['number']} بقيمة {sale['total']:.2f}.", "success")
            return redirect(url_for("pharmacy.pos"))
        except ServiceError as exc:
            _err(exc)
    return render_template("pharmacy_pos.html", drugs=[d for d in data["drugs"] if d["active"]],
                           stock={d["id"]: svc.stock_on_hand(data, d["id"]) for d in data["drugs"]},
                           patients=data["patients"])


@pharmacy.route("/purchase-orders", methods=["GET", "POST"])
@permission_required("pharmacy.stock", module=M)
def purchase_orders():
    if request.method == "POST":
        lines = [{"drug_id": d, "quantity": q, "unit_cost": c} for d, q, c in zip(
            request.form.getlist("drug_id"), request.form.getlist("quantity"), request.form.getlist("unit_cost")) if d and q]
        try:
            po = svc.create_purchase_order(store(), request.form.get("supplier_id", ""), lines,
                                           request.form.get("notes", ""), current_user())
            flash(f"تم إنشاء أمر الشراء {po['number']}.", "success")
            return redirect(url_for("pharmacy.purchase_order", po_id=po["id"]))
        except ServiceError as exc:
            _err(exc)
    data = store().read()
    return render_template("pharmacy_pos_list.html", pos=sorted(data["purchase_orders"], key=lambda p: p["created_at"], reverse=True),
                           suppliers={s["id"]: s for s in data["suppliers"]}, drugs=data["drugs"])


@pharmacy.route("/purchase-orders/<po_id>", methods=["GET", "POST"])
@permission_required("pharmacy.stock", module=M)
def purchase_order(po_id):
    data = store().read()
    po = next((p for p in data["purchase_orders"] if p["id"] == po_id), None)
    if po is None:
        flash("أمر الشراء غير موجود.", "error")
        return redirect(url_for("pharmacy.purchase_orders"))
    if request.method == "POST":
        entries = [{"quantity": request.form.get(f"qty_{n}", ""), "batch_number": request.form.get(f"batch_{n}", ""),
                    "expiry_date": request.form.get(f"expiry_{n}", "")} for n in range(len(po["lines"]))]
        try:
            svc.receive_purchase_order(store(), po_id, entries, current_user())
            flash("تم تسجيل الاستلام في المخزون.", "success")
            return redirect(url_for("pharmacy.purchase_order", po_id=po_id))
        except ServiceError as exc:
            _err(exc)
    return render_template("pharmacy_po_detail.html", po=po, supplier=next(s for s in data["suppliers"] if s["id"] == po["supplier_id"]),
                           drug_map={d["id"]: d for d in data["drugs"]})


@pharmacy.get("/sales")
@permission_required("pharmacy.sell", module=M)
def sales():
    data = store().read()
    returned = {}
    for r in data["sale_returns"]:
        for l in r["lines"]:
            returned[(r["sale_id"], l["drug_id"])] = returned.get((r["sale_id"], l["drug_id"]), 0) + l["quantity"]
    return render_template("pharmacy_sales.html", sales=sorted(data["sales"], key=lambda s: s["created_at"], reverse=True)[:60],
                           returned=returned, patients={p["id"]: p for p in data["patients"]})


@pharmacy.post("/sales/<sale_id>/return")
@permission_required("pharmacy.sell", module=M)
def sale_return(sale_id):
    data = store().read()
    sale = next((s for s in data["sales"] if s["id"] == sale_id), None)
    try:
        if sale is None:
            raise ServiceError("عملية البيع غير موجودة.")
        lines = [{"drug_id": l["drug_id"], "quantity": request.form.get(f"qty_{n}", "")}
                 for n, l in enumerate(sale["lines"]) if request.form.get(f"qty_{n}", "").strip()]
        ret = svc.return_sale(store(), sale_id, lines, request.form.get("reason", ""),
                              request.form.get("restock") == "yes", current_user())
        flash(f"تم المرتجع {ret['number']} بقيمة {ret['total']:.2f}.", "success")
    except ServiceError as exc:
        _err(exc)
    return redirect(url_for("pharmacy.sales"))


@pharmacy.get("/patient-requests")
@permission_required("pharmacy.sell", module=M)
def patient_requests():
    data = store().read()
    rows = sorted(data["pharmacy_requests"], key=lambda r: (r["status"] in pp.REQUEST_FINAL, r["created_at"]), reverse=False)
    rows.sort(key=lambda r: r["status"] in pp.REQUEST_FINAL)
    return render_template("pharmacy_requests.html", rows=rows, final=pp.REQUEST_FINAL,
                           patients={p["id"]: p for p in data["patients"]})


@pharmacy.post("/patient-requests/<request_id>/<action>")
@permission_required("pharmacy.sell", module=M)
def patient_request_action(request_id, action):
    if action not in {"accept", "reject", "ready", "complete"}:
        flash("إجراء غير معروف.", "error")
        return redirect(url_for("pharmacy.patient_requests"))
    try:
        pp.staff_request_action(store(), request_id, action, current_user(), request.form.get("reason", ""))
        flash("تم تحديث الطلب." if action != "complete" else "تم تسليم الطلب وإصدار الفاتورة.", "success")
    except ServiceError as exc:
        _err(exc)
    return redirect(url_for("pharmacy.patient_requests"))
