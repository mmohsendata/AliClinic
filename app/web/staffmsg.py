"""Staff inbox for patient messages (doctors/nurses see their own; reception and admin see the desk)."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.core.access import current_user, permission_required, store
from app.core.common import ServiceError
from app.services import messaging

staffmsg = Blueprint("staffmsg", __name__, url_prefix="/messages")


@staffmsg.get("/")
@permission_required("messages.handle")
def inbox():
    data = store().read()
    rows = messaging.staff_threads(data, current_user())
    patients = {p["id"]: p for p in data["patients"]}
    return render_template("messages_inbox.html", rows=rows, patients=patients,
                           providers={p["id"]: p for p in data["provider_profiles"]})


@staffmsg.route("/<thread_id>", methods=["GET", "POST"])
@permission_required("messages.handle")
def thread(thread_id):
    user = current_user()
    data = store().read()
    t = next((x for x in data["message_threads"] if x["id"] == thread_id), None)
    if t is None or not messaging.can_handle(user, t, data):
        abort(404)
    if request.method == "POST":
        try:
            if request.form.get("action") in ("close", "open"):
                messaging.set_status(store(), thread_id, "closed" if request.form["action"] == "close" else "open", user)
            else:
                messaging.staff_reply(store(), thread_id, request.form.get("body", ""), user)
                flash("تم إرسال الرد.", "success")
            return redirect(url_for("staffmsg.thread", thread_id=thread_id))
        except ServiceError as exc:
            flash(str(exc), "error")
    messaging.mark_read(store(), thread_id, "staff", actor=user)
    data = store().read()
    t = next(x for x in data["message_threads"] if x["id"] == thread_id)
    patient = next((p for p in data["patients"] if p["id"] == t["patient_id"]), None)
    return render_template("messages_thread.html", thread=t, patient=patient)
