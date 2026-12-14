"""Organization, staff accounts, self-registration and provider profiles."""
import hmac
import re
from werkzeug.security import generate_password_hash

from app.core.access import ASSIGNABLE_ROLES, MODULES, SELF_SIGNUP_KINDS
from app.core.common import (ServiceError, audit, clean, find, new_id, new_secret,
                             now_iso, parse_number, split_list)

MIN_PASSWORD = 12
USERNAME_RE = re.compile(r"^[\w.\-@]{3,80}$")
DAY_NAMES = ["الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def ensure_org(store, name="", modules=None):
    """Create the single organization record (idempotent) and backfill org_id."""
    def op(data):
        if data["organizations"]:
            org = data["organizations"][0]
        else:
            org = {
                "id": new_id(), "name": name or "منشأتي", "legal_name": "",
                "tax_number": "", "license_number": "",
                "modules": sorted(modules or MODULES), "phone": "", "address": "",
                "invite_code": new_secret(9), "created_at": now_iso(),
            }
            data["organizations"].append(org)
        for user in data["users"]:
            user.setdefault("org_id", org["id"])
        return org
    return store.update(op)


def update_org(store, values, actor):
    modules = [m for m in values.getlist("modules") if m in MODULES]
    if not modules:
        raise ServiceError("فعّل وحدة واحدة على الأقل.")
    name = clean(values, "name", 120)
    if not name:
        raise ServiceError("اسم المنشأة مطلوب.")

    def op(data):
        org = data["organizations"][0]
        org.update({
            "name": name, "modules": sorted(modules),
            "legal_name": clean(values, "legal_name", 160),
            "tax_number": clean(values, "tax_number", 40),
            "license_number": clean(values, "license_number", 60),
            "phone": clean(values, "phone", 30), "address": clean(values, "address", 200),
        })
        if values.get("rotate_invite") == "yes":
            org["invite_code"] = new_secret(9)
        audit(data, actor, "org.updated", org["id"])
        return org
    return store.update(op)


def _check_quota(data):
    limit = (data["organizations"][0].get("max_users") if data["organizations"] else 0) or 0
    if limit and sum(1 for u in data["users"] if u["active"] and u["role"] != "patient") >= limit:
        raise ServiceError(f"بلغت الحد الأقصى للمستخدمين في باقتك ({limit}). تواصل مع مزود الخدمة للترقية.")


def _validate_credentials(username, password, confirm):
    if not USERNAME_RE.match(username or ""):
        raise ServiceError("اسم المستخدم 3-80 حرفاً (حروف وأرقام ونقطة وشرطة فقط).")
    if len(password) < MIN_PASSWORD:
        raise ServiceError("يجب أن تتكون كلمة المرور من 12 حرفاً على الأقل.")
    if password != confirm:
        raise ServiceError("كلمتا المرور غير متطابقتين.")


def create_user(store, values, actor):
    username = clean(values, "username", 80)
    role = values.get("role", "")
    _validate_credentials(username, values.get("password", ""), values.get("confirm_password", ""))
    if role not in ASSIGNABLE_ROLES:
        raise ServiceError("الدور المحدد غير صالح.")

    def op(data):
        _check_quota(data)
        if any(u["username"].casefold() == username.casefold() for u in data["users"]):
            raise ServiceError("اسم المستخدم مستخدم بالفعل.")
        user = {
            "id": new_id(), "org_id": data["organizations"][0]["id"] if data["organizations"] else None,
            "username": username, "password_hash": generate_password_hash(values["password"]),
            "role": role, "active": True, "must_change_password": True,
            "display_name": clean(values, "display_name", 120) or username,
            "email": "", "phone": "", "approval_status": "approved", "created_at": now_iso(),
        }
        data["users"].append(user)
        audit(data, actor, "user.created", user["id"])
        return user
    return store.update(op)


def register_provider(store, values):
    """Public self-registration for a doctor / pharmacist / lab specialist / nurse.

    Requires the organization's invite code; the account stays *pending* until an
    administrator approves it, and the profile stays unpublished until the
    license is verified.
    """
    username = clean(values, "username", 80)
    kind = values.get("kind", "")
    _validate_credentials(username, values.get("password", ""), values.get("confirm_password", ""))
    if kind not in SELF_SIGNUP_KINDS:
        raise ServiceError("نوع المهنة غير صالح.")
    full_name = clean(values, "full_name", 120)
    license_number = clean(values, "license_number", 60)
    if not full_name or not license_number:
        raise ServiceError("الاسم الكامل ورقم الترخيص المهني مطلوبان.")

    def op(data):
        org = data["organizations"][0]
        _check_quota(data)
        if not hmac.compare_digest(values.get("invite_code", "").strip(), org["invite_code"]):
            raise ServiceError("رمز الدعوة غير صحيح. اطلبه من مدير المنشأة.")
        if any(u["username"].casefold() == username.casefold() for u in data["users"]):
            raise ServiceError("اسم المستخدم مستخدم بالفعل.")
        role = SELF_SIGNUP_KINDS[kind][0]
        user = {
            "id": new_id(), "org_id": org["id"], "username": username,
            "password_hash": generate_password_hash(values["password"]), "role": role,
            "active": True, "must_change_password": False, "display_name": full_name,
            "email": clean(values, "email", 120), "phone": clean(values, "phone", 30),
            "approval_status": "pending", "created_at": now_iso(),
        }
        data["users"].append(user)
        data["provider_profiles"].append(_blank_profile(org["id"], user, kind, full_name, license_number,
                                                        clean(values, "specialty", 120)))
        audit(data, None, "user.self_registered", user["id"])
        return user
    return store.update(op)


def _blank_profile(org_id, user, kind, full_name, license_number, specialty):
    return {
        "id": new_id(), "org_id": org_id, "user_id": user["id"], "kind": kind,
        "full_name": full_name, "specialty": specialty, "license_number": license_number,
        "bio": "", "languages": "", "consultation_fee": 0.0, "slot_minutes": 20,
        "weekly_hours": {}, "offers_home_visits": False, "home_visit_fee": 0.0, "published": False, "verification_status": "pending",
        "verified_by": None, "verified_at": None, "created_at": now_iso(), "updated_at": now_iso(),
    }


def ensure_profile(store, user):
    """Staff created by an admin can still open their own professional profile."""
    def op(data):
        existing = next((p for p in data["provider_profiles"] if p["user_id"] == user["id"]), None)
        if existing:
            return existing
        kind = {"doctor": "doctor", "pharmacist": "pharmacist", "lab_specialist": "lab_specialist",
                "nurse": "nurse"}.get(user["role"], "staff")
        profile = _blank_profile(user.get("org_id"), user, kind, user.get("display_name") or user["username"], "", "")
        data["provider_profiles"].append(profile)
        return profile
    return store.update(op)


def parse_weekly_hours(values):
    hours = {}
    for day in range(7):
        start, end = values.get(f"start_{day}", "").strip(), values.get(f"end_{day}", "").strip()
        if not start and not end:
            continue
        if not (TIME_RE.match(start) and TIME_RE.match(end)) or start >= end:
            raise ServiceError(f"ساعات العمل ليوم {DAY_NAMES[day]} غير صالحة.")
        hours[str(day)] = [[start, end]]
    return hours


def update_profile(store, profile_id, values, actor):
    fee = parse_number(values.get("consultation_fee", "0") or 0, "رسوم الخدمة", minimum=0, maximum=1_000_000)
    slot = int(parse_number(values.get("slot_minutes", "20") or 20, "مدة الموعد", minimum=5, maximum=240, places=0))
    hours = parse_weekly_hours(values)
    publish = values.get("published") == "yes"
    home_fee = parse_number(values.get("home_visit_fee", "0") or 0, "رسوم الزيارة المنزلية", minimum=0, maximum=1_000_000)
    home = values.get("offers_home_visits") == "yes"

    def op(data):
        profile = find(data["provider_profiles"], profile_id, "الملف المهني")
        if profile["user_id"] != actor["id"] and actor["role"] != "admin":
            raise ServiceError("لا يمكنك تعديل ملف مهني لمستخدم آخر.")
        if publish and profile["verification_status"] != "verified":
            raise ServiceError("لا يمكن نشر الملف قبل التحقق من ترخيصك من الإدارة.")
        old_license = profile["license_number"]
        profile.update({
            "full_name": clean(values, "full_name", 120) or profile["full_name"],
            "specialty": clean(values, "specialty", 120), "bio": clean(values, "bio", 1000),
            "languages": clean(values, "languages", 120), "consultation_fee": fee,
            "slot_minutes": slot, "weekly_hours": hours, "published": publish,
            "offers_home_visits": home, "home_visit_fee": home_fee,
            "license_number": clean(values, "license_number", 60) or old_license,
            "updated_at": now_iso(),
        })
        if profile["license_number"] != old_license:  # changing the license voids verification
            profile.update({"verification_status": "pending", "verified_by": None,
                            "verified_at": None, "published": False})
        audit(data, actor, "provider.profile_updated", profile_id)
        return profile
    return store.update(op)


def set_user_approval(store, user_id, approve, actor):
    def op(data):
        user = find(data["users"], user_id, "المستخدم")
        user["approval_status"] = "approved" if approve else "rejected"
        audit(data, actor, "user.approved" if approve else "user.rejected", user_id)
        return user
    return store.update(op)


def verify_provider(store, profile_id, verified, actor):
    def op(data):
        profile = find(data["provider_profiles"], profile_id, "الملف المهني")
        if verified and not profile["license_number"]:
            raise ServiceError("أدخل رقم الترخيص قبل التحقق.")
        profile["verification_status"] = "verified" if verified else "rejected"
        profile["verified_by"] = actor["id"] if verified else None
        profile["verified_at"] = now_iso() if verified else None
        if not verified:
            profile["published"] = False
        audit(data, actor, "provider.verified" if verified else "provider.rejected", profile_id)
        return profile
    return store.update(op)


def public_directory(data, kind=None, query=""):
    query = query.strip().casefold()
    users = {u["id"]: u for u in data["users"]}
    result = []
    for p in data["provider_profiles"]:
        user = users.get(p["user_id"])
        if not (p["published"] and p["verification_status"] == "verified" and user
                and user["active"] and user.get("approval_status") == "approved"):
            continue
        if kind and p["kind"] != kind:
            continue
        if query and query not in (p["full_name"] + " " + p["specialty"]).casefold():
            continue
        result.append(p)
    return sorted(result, key=lambda p: p["full_name"])


def reset_password(store, user_id, actor):
    """Issue a one-time temporary password; revokes the user's sessions. Shown to the admin once."""
    temp = new_secret(12)

    def op(data):
        user = find(data["users"], user_id, "المستخدم")
        if user["id"] == actor["id"]:
            raise ServiceError("غيّر كلمة مرورك من صفحة حسابك.")
        user.update(password_hash=generate_password_hash(temp), must_change_password=True,
                    session_version=user.get("session_version", 0) + 1)
        audit(data, actor, "user.password_reset", user_id)
    store.update(op)
    return temp


def set_active(store, user_id, active, actor):
    def op(data):
        user = find(data["users"], user_id, "المستخدم")
        if user["id"] == actor["id"] and not active:
            raise ServiceError("لا يمكنك تعطيل حسابك.")
        if not active and user["role"] == "admin" and sum(
                1 for u in data["users"] if u["role"] == "admin" and u["active"]) <= 1:
            raise ServiceError("لا يمكن تعطيل آخر مدير نشط.")
        user["active"] = active
        user["session_version"] = user.get("session_version", 0) + 1
        audit(data, actor, "user.activated" if active else "user.deactivated", user_id)
    return store.update(op)
