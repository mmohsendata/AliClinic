"""Edit / delete any record, plus an admin browser over every collection."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.core.access import current_user, login_required, org_modules, roles_required, store
from app.core.common import ServiceError
from app.core.schema import COLLECTIONS
from app.services import records as svc
from app.web.portal import safe_local_redirect

records = Blueprint("records", __name__)


def _guard(coll, record_id, action):
    """Return (data, record) or abort when the user may not perform ``action`` on it."""
    if coll not in svc.CONFIG or coll not in COLLECTIONS:
        abort(404)
    data = store().read()
    user = current_user()
    try:
        record = svc.find_record(data, coll, record_id)
    except ServiceError:
        abort(404)
    if not svc.can(user, coll, action, org_modules(data), record, data):
        flash("ليس لديك صلاحية لتنفيذ هذا الإجراء.", "error")
        return None, None
    return data, record


def _back(coll):
    return safe_local_redirect(request.values.get("next", ""), url_for("records.browse", coll=coll))


@records.route("/records/<coll>/<record_id>/edit", methods=["GET", "POST"])
@login_required
def edit(coll, record_id):
    data, record = _guard(coll, record_id, "edit")
    if record is None:
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        try:
            svc.update_record(store(), coll, record_id, request.form, current_user())
            flash(f"تم حفظ التعديلات على «{svc.title_of(coll, record)}».", "success")
            return redirect(_back(coll))
        except ServiceError as exc:
            flash(str(exc), "error")
        data = store().read()
        record = svc.find_record(data, coll, record_id)
    fields, children, readonly = svc.form_spec(data, coll, record)
    if request.method == "POST":  # keep what the user typed
        for field in fields:
            key = f"f_{field['name']}"
            if field["type"] == "bool":
                field["value"] = key in request.form
            elif key in request.form:
                field["value"] = request.form[key]
    return render_template("record_edit.html", coll=coll, record=record, fields=fields, children=children,
                           readonly=readonly, title=svc.title_of(coll, record), coll_label=svc.COLLECTION_TITLES[coll],
                           can_delete=svc.can(current_user(), coll, "delete", org_modules(data), record, data),
                           next_url=safe_local_redirect(request.values.get("next", ""), ""))


@records.route("/records/<coll>/<record_id>/delete", methods=["GET", "POST"])
@login_required
def delete(coll, record_id):
    data, record = _guard(coll, record_id, "delete")
    if record is None:
        return redirect(url_for("main.dashboard"))
    user = current_user()
    if request.method == "POST":
        force = request.form.get("force") == "yes"
        try:
            result = svc.delete_record(store(), coll, record_id, user, force=force)
            extra = f" مع {result['removed'] - 1} سجل مرتبط" if result["removed"] > 1 else ""
            flash(f"تم حذف «{result['title']}»{extra}.", "success")
            return redirect(_back(coll))
        except ServiceError as exc:
            flash(str(exc), "error")
            data = store().read()
    summary = svc.impact(data, coll, record_id)
    names = {k: {svc.COLLECTION_TITLES.get(n, n): c for n, c in v.items()} for k, v in summary.items()}
    return render_template("record_delete.html", coll=coll, record=record, title=svc.title_of(coll, record),
                           coll_label=svc.COLLECTION_TITLES[coll], impact=names, is_admin=user["role"] == "admin",
                           next_url=safe_local_redirect(request.values.get("next", ""), ""),
                           sensitive=coll in ("sales", "invoices", "payments", "drug_batches", "stock_movements",
                                              "sale_returns", "inventory_transactions", "purchase_orders"))


@records.get("/admin/records")
@roles_required("admin")
def index():
    data = store().read()
    modules = org_modules(data)
    rows = []
    for name, cfg in svc.CONFIG.items():
        if COLLECTIONS[name].module in ("lab", "clinic", "pharmacy") and COLLECTIONS[name].module not in modules:
            continue
        rows.append({"name": name, "label": cfg[0], "count": len(data[name]), "module": COLLECTIONS[name].module,
                     "editable": bool(cfg[2]), "deletable": bool(cfg[3])})
    return render_template("records_index.html", rows=rows)


@records.get("/admin/records/<coll>")
@roles_required("admin")
def browse(coll):
    if coll not in svc.CONFIG or coll not in COLLECTIONS:
        abort(404)
    data = store().read()
    if not svc.can(current_user(), coll, "delete", org_modules(data)):
        abort(404)
    query = request.args.get("q", "")
    rows = svc.browse(data, coll, query)
    spec = COLLECTIONS[coll]
    shown = [f for f, t in spec.fields.items()
             if t in ("text", "int", "real", "bool", "date", "ts") and f not in svc.LOCKED - {"number", "status", "paid"}
             and f not in spec.fks and f != "id"][:5]
    return render_template("records_browse.html", coll=coll, label=svc.COLLECTION_TITLES[coll], rows=rows, shown=shown,
                           labels={f: svc.label_of(f) for f in shown}, q=query, total=len(data[coll]),
                           title_of=svc.title_of, cfg=svc.CONFIG[coll])
