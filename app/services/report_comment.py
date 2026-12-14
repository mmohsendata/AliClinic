"""Interpretive comment on a lab report: generated from the results, then owned by the reviewer.

The text is rule-based (reference-range flags), not a diagnosis. It is generated once, can be edited or
regenerated, and can be hidden so it is left off the printed and shared report. Every change is audited.
"""
from app.core.common import ServiceError, audit, find, now_iso

MAX_LEN = 2000
CLOSING = "يُنصح بمراجعة الطبيب المعالج لتفسير هذه النتائج في ضوء الحالة السريرية والتاريخ المرضي."


def _label(row):
    name = row["test_name"] + (f" — {row['component_name']}" if row.get("component_name") else "")
    unit = f" {row['unit']}" if row.get("unit") else ""
    return f"{name} ({row['value']}{unit})"


def generate_comment(rows, has_draft_references=False):
    evaluable = [r for r in rows if r.get("flag")]
    if not evaluable:
        return ("لا توجد نطاقات مرجعية مضبوطة لتقييم هذه النتائج آلياً؛ يُرجى مراجعتها يدوياً "
                "قبل اعتماد أي تفسير.")
    critical = [r for r in evaluable if r["flag"] in ("LL", "HH")]
    high = [r for r in evaluable if r["flag"] in ("H",)]
    low = [r for r in evaluable if r["flag"] in ("L",)]
    lines = []
    if not (critical or high or low):
        lines.append(f"جميع النتائج المقيَّمة ({len(evaluable)}) ضمن النطاقات المرجعية للمختبر.")
    else:
        normal = len(evaluable) - len(critical) - len(high) - len(low)
        lines.append(f"من أصل {len(evaluable)} نتيجة مقيَّمة: {normal} ضمن النطاق الطبيعي، "
                     f"{len(high) + len(low) + len(critical)} خارج النطاق المرجعي.")
        if critical:
            lines.append("⚠ قيم حرجة: " + "، ".join(
                _label(r) + (" مرتفعة جداً" if r["flag"] == "HH" else " منخفضة جداً") for r in critical)
                + ". يجب إبلاغ الطبيب المعالج فوراً.")
        if high:
            lines.append("قيم مرتفعة: " + "، ".join(_label(r) for r in high) + ".")
        if low:
            lines.append("قيم منخفضة: " + "، ".join(_label(r) for r in low) + ".")
        lines.append(CLOSING)
    unevaluated = len(rows) - len(evaluable)
    if unevaluated:
        lines.append(f"ملاحظة: {unevaluated} نتيجة بلا نطاق مرجعي ولم تُقيَّم آلياً.")
    if has_draft_references:
        lines.append("ملاحظة: بعض النطاقات المرجعية لم تُعتمد محلياً بعد.")
    return "\n".join(lines)[:MAX_LEN]


def _stamp(order, text, visible, source, actor):
    order["report_comment"] = text
    order["report_comment_visible"] = visible
    order["report_comment_source"] = source
    order["report_comment_by"] = actor["id"] if actor else None
    order["report_comment_at"] = now_iso()


def ensure_comment(store, order_id, actor, build):
    """Generate the comment the first time a report is opened by a reviewer. ``build(data, order)`` -> report dict."""
    def op(data):
        order = find(data["orders"], order_id, "الطلب")
        if "report_comment" in order:
            return order
        built = build(data, order)
        _stamp(order, generate_comment(built["rows"], built["has_draft_references"]), True, "auto", actor)
        audit(data, actor, "report.comment.generated", order_id)
        return order
    return store.update(op)


def save_comment(store, order_id, text, visible, actor):
    text = (text or "").strip()
    if len(text) > MAX_LEN:
        raise ServiceError(f"التعليق أطول من {MAX_LEN} حرفاً.")

    def op(data):
        order = find(data["orders"], order_id, "الطلب")
        _stamp(order, text, bool(visible) and bool(text), "edited", actor)
        audit(data, actor, "report.comment.edited" + ("" if order["report_comment_visible"] else ":hidden"), order_id)
        return order
    return store.update(op)


def regenerate_comment(store, order_id, actor, build):
    def op(data):
        order = find(data["orders"], order_id, "الطلب")
        built = build(data, order)
        _stamp(order, generate_comment(built["rows"], built["has_draft_references"]),
               order.get("report_comment_visible", True), "auto", actor)
        audit(data, actor, "report.comment.regenerated", order_id)
        return order
    return store.update(op)


def set_visible(store, order_id, visible, actor):
    def op(data):
        order = find(data["orders"], order_id, "الطلب")
        if visible and not (order.get("report_comment") or "").strip():
            raise ServiceError("لا يوجد نص تعليق لإظهاره.")
        order["report_comment_visible"] = bool(visible)
        order["report_comment_by"] = actor["id"] if actor else None
        order["report_comment_at"] = now_iso()
        audit(data, actor, "report.comment." + ("shown" if visible else "hidden"), order_id)
        return order
    return store.update(op)
