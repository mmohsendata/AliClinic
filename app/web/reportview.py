"""Shared rendering of the lab report (staff view and tokenised share view)."""
from flask import render_template

from app.services.lab import build_report


def render_report(data, order, can_edit=False):
    built = build_report(data, order)
    approver = next((u for u in data["users"] if u["id"] == order.get("approved_by")), None)
    comment = (order.get("report_comment") or "").strip()
    return render_template(
        "report.html", order=order, patient=built["patient"], report_rows=built["rows"],
        report_sources=built["sources"], has_draft_references=built["has_draft_references"],
        has_critical=built["has_critical"], summary=built["summary"],
        approver=(approver or {}).get("display_name") or (approver or {}).get("username", ""),
        comment=comment, comment_visible=bool(order.get("report_comment_visible")) and bool(comment),
        comment_source=order.get("report_comment_source", ""), can_edit=can_edit)
