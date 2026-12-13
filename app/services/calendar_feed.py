"""Read-only iCalendar (.ics) feed of a provider's appointments for Google/Apple/Outlook calendars."""
import hashlib
from datetime import datetime, timedelta

from app.core.common import ServiceError, find, new_secret
from app.services.appointments import ACTIVE, parse_dt


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def rotate_token(store, profile_id, actor):
    token = new_secret(24)

    def op(data):
        profile = find(data["provider_profiles"], profile_id, "الملف المهني")
        if profile["user_id"] != actor["id"] and actor["role"] != "admin":
            raise ServiceError("لا يمكنك إنشاء رابط تقويم لمستخدم آخر.")
        profile["calendar_token_hash"] = _hash(token)
    store.update(op)
    return token


def _esc(text):
    return str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line):
    out, raw = [], line.encode()
    while len(raw) > 74:
        cut = 74
        while raw[cut] & 0xC0 == 0x80:  # never split a UTF-8 sequence
            cut -= 1
        out.append(raw[:cut].decode())
        raw = b" " + raw[cut:]
    out.append(raw.decode())
    return "\r\n".join(out)


def build_ics(data, token, org_name="", now=None):
    now = now or datetime.now()
    profile = next((p for p in data["provider_profiles"] if p.get("calendar_token_hash") == _hash(token)), None)
    if profile is None:
        return None
    patients = {p["id"]: p for p in data["patients"]}
    horizon = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Absher//Appointments//AR", "CALSCALE:GREGORIAN",
             f"X-WR-CALNAME:{_esc((org_name + ' — ' if org_name else '') + profile['full_name'])}"]
    for appt in data["appointments"]:
        if appt["provider_id"] != profile["id"] or appt["status"] not in ACTIVE or appt["start_at"] < horizon:
            continue
        first_name = patients[appt["patient_id"]]["name"].split()[0]  # minimise personal data in calendar apps
        lines += ["BEGIN:VEVENT", f"UID:{appt['id']}@absher",
                  f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%S')}",
                  f"DTSTART:{parse_dt(appt['start_at']).strftime('%Y%m%dT%H%M%S')}",
                  f"DTEND:{parse_dt(appt['end_at']).strftime('%Y%m%dT%H%M%S')}",
                  f"SUMMARY:{_esc('موعد — ' + first_name)}"]
        if appt["reason"]:
            lines.append(f"DESCRIPTION:{_esc(appt['reason'])}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"
