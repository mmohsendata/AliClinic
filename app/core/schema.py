"""Single source of truth for the data model.

Every collection stored on disk is declared here with typed columns, a primary
key, unique constraints, foreign keys and child tables. The same declaration
drives (a) load-time defaults, (b) the integrity checker and (c) the SQL
exporter, so moving from files to PostgreSQL/SQLite is mechanical:

    flask --app run.py data export-sql > schema_and_data.sql

Field types: text, int, real, bool, date (YYYY-MM-DD), ts (ISO-8601), json.
Fields present in a record but not declared are preserved in an ``extra`` JSON
column on export, so nothing is lost while the model evolves.
"""
from dataclasses import dataclass, field

SCHEMA_VERSION = 7


@dataclass(frozen=True)
class Child:
    """A nested array of objects that becomes its own table on export."""

    table: str
    fields: dict
    fks: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Collection:
    name: str
    module: str  # core | lab | clinic | pharmacy
    fields: dict
    required: tuple = ()
    unique: tuple = ()  # each entry is a tuple of field names
    fks: dict = field(default_factory=dict)  # field -> "collection.field"
    children: dict = field(default_factory=dict)  # array field -> Child
    kind: str = "table"  # table | singleton
    default: object = None


def _c(name, module, fields, **kwargs):
    return Collection(name=name, module=module, fields=fields, **kwargs)


T, I, R, B, D, S, J = "text", "int", "real", "bool", "date", "ts", "json"

COLLECTIONS: dict[str, Collection] = {
    c.name: c
    for c in [
        # ------------------------------------------------------------- core
        _c("organizations", "core", {
            "id": T, "name": T, "legal_name": T, "tax_number": T,
            "license_number": T, "modules": J, "phone": T, "address": T,
            "invite_code": T, "created_at": S, "max_users": I, "tenant_id": T,
        }, required=("id", "name")),
        _c("branches", "core", {
            "id": T, "org_id": T, "name": T, "address": T, "phone": T, "active": B,
        }, required=("id", "name"), fks={"org_id": "organizations.id"}),
        _c("users", "core", {
            "id": T, "org_id": T, "username": T, "password_hash": T, "role": T,
            "active": B, "must_change_password": B, "display_name": T,
            "email": T, "phone": T, "approval_status": T, "created_at": S,
            "mfa_secret": T, "mfa_enabled": B, "mfa_last_step": I, "session_version": I,
            "patient_id": T,
        }, required=("id", "username", "role"), unique=(("username",),),
            fks={"org_id": "organizations.id", "patient_id": "patients.id"}),
        _c("provider_profiles", "core", {
            "id": T, "org_id": T, "user_id": T, "kind": T, "full_name": T,
            "specialty": T, "license_number": T, "bio": T, "languages": T,
            "consultation_fee": R, "slot_minutes": I, "weekly_hours": J,
            "published": B, "calendar_token_hash": T, "verification_status": T, "verified_by": T,
            "verified_at": S, "created_at": S, "updated_at": S,
            "offers_home_visits": B, "home_visit_fee": R,
        }, required=("id", "user_id", "kind"), unique=(("user_id",),),
            fks={"user_id": "users.id", "org_id": "organizations.id"}),
        _c("patients", "core", {
            "id": T, "org_id": T, "medical_record_number": T, "name": T,
            "english_name": T, "gender": T, "date_of_birth": D, "phone": T,
            "national_id": T, "email": T, "address": T, "emergency_contact": T,
            "is_demo": B, "created_at": S, "notify_sms": B, "notify_email": B,
        }, required=("id", "name", "phone", "medical_record_number"),
            unique=(("medical_record_number",), ("phone",))),
        _c("medical_profiles", "core", {
            "id": T, "patient_id": T, "blood_type": T, "allergies": J,
            "chronic_conditions": J, "current_medications": J,
            "family_history": T, "notes": T, "updated_at": S, "updated_by": T,
        }, required=("id", "patient_id"), unique=(("patient_id",),),
            fks={"patient_id": "patients.id", "updated_by": "users.id"}),
        _c("vitals", "core", {
            "id": T, "patient_id": T, "encounter_id": T, "recorded_at": S,
            "recorded_by": T, "weight_kg": R, "height_cm": R, "bmi": R,
            "systolic": I, "diastolic": I, "heart_rate": I,
            "temperature_c": R, "spo2": I, "glucose_mg_dl": R,
        }, required=("id", "patient_id"),
            fks={"patient_id": "patients.id", "recorded_by": "users.id",
                 "encounter_id": "encounters.id"}),
        _c("appointments", "core", {
            "id": T, "org_id": T, "kind": T, "patient_id": T, "provider_id": T,
            "start_at": S, "end_at": S, "status": T, "reason": T,
            "source": T, "created_at": S, "created_by": T, "cancelled_reason": T,
            "encounter_id": T, "address": T, "requested_tests": J, "order_id": T,
        }, required=("id", "kind", "patient_id", "start_at", "end_at", "status"),
            fks={"patient_id": "patients.id", "provider_id": "provider_profiles.id",
                 "created_by": "users.id"}),
        _c("invoices", "core", {
            "id": T, "org_id": T, "number": T, "module": T, "patient_id": T,
            "source_type": T, "source_id": T, "subtotal": R, "discount": R,
            "total": R, "paid": R, "status": T, "created_at": S, "created_by": T,
        }, required=("id", "number", "module", "total", "status"),
            unique=(("number",),),
            fks={"patient_id": "patients.id", "created_by": "users.id"},
            children={"lines": Child("invoice_lines", {
                "description": T, "quantity": R, "unit_price": R, "total": R,
                "ref_type": T, "ref_id": T})}),
        _c("payments", "core", {
            "id": T, "invoice_id": T, "amount": R, "method": T, "reference": T,
            "at": S, "by": T,
        }, required=("id", "invoice_id", "amount"),
            fks={"invoice_id": "invoices.id", "by": "users.id"}),
        _c("access_grants", "core", {
            "id": T, "patient_id": T, "provider_id": T, "scopes": J, "source": T,
            "granted_at": S, "expires_at": S, "revoked": B, "revoked_at": S,
        }, required=("id", "patient_id", "provider_id"),
            fks={"patient_id": "patients.id", "provider_id": "provider_profiles.id"}),
        _c("pharmacy_requests", "pharmacy", {
            "id": T, "number": T, "patient_id": T, "prescription_id": T, "status": T,
            "fulfilment": T, "address": T, "notes": T, "reject_reason": T, "created_at": S,
            "updated_at": S, "handled_by": T, "sale_ids": J,
        }, required=("id", "number", "patient_id", "status"), unique=(("number",),),
            fks={"patient_id": "patients.id", "prescription_id": "prescriptions.id", "handled_by": "users.id"},
            children={"items": Child("pharmacy_request_items", {
                "drug_id": T, "drug_name": T, "quantity": R}, fks={"drug_id": "drugs.id"})}),
        _c("message_threads", "core", {
            "id": T, "patient_id": T, "provider_id": T, "subject": T, "status": T, "created_at": S,
            "last_at": S, "last_sender": T, "patient_unread": I, "staff_unread": I,
        }, required=("id", "patient_id", "subject", "status"),
            fks={"patient_id": "patients.id", "provider_id": "provider_profiles.id"},
            children={"messages": Child("thread_messages", {
                "id": T, "sender_role": T, "sender_id": T, "sender_name": T, "body": T, "at": S})}),
        _c("payment_sessions", "core", {
            "id": T, "invoice_id": T, "patient_id": T, "amount": R, "status": T, "provider": T,
            "reference": T, "created_at": S, "expires_at": S, "paid_at": S,
        }, required=("id", "invoice_id", "amount", "status"),
            fks={"invoice_id": "invoices.id", "patient_id": "patients.id"}),
        _c("api_tokens", "core", {
            "id": T, "org_id": T, "name": T, "token_hash": T, "prefix": T,
            "scopes": J, "active": B, "created_at": S, "created_by": T,
            "last_used_at": S,
        }, required=("id", "name", "token_hash"), unique=(("token_hash",),),
            fks={"created_by": "users.id"}),
        _c("webhook_subscriptions", "core", {
            "id": T, "org_id": T, "url": T, "events": J, "secret": T,
            "active": B, "created_at": S, "created_by": T,
        }, required=("id", "url"), fks={"created_by": "users.id"}),
        _c("webhook_events", "core", {
            "id": T, "subscription_id": T, "event": T, "payload": J,
            "status": T, "attempts": I, "created_at": S, "delivered_at": S,
            "last_error": T,
        }, required=("id", "subscription_id", "event"),
            fks={"subscription_id": "webhook_subscriptions.id"}),
        _c("login_attempts", "core", {"id": T, "key": T, "at": S}, required=("id", "key")),
        _c("notifications", "core", {
            "id": T, "patient_id": T, "channel": T, "kind": T, "ref_id": T,
            "to": T, "message": T, "send_at": S, "status": T, "attempts": I,
            "sent_at": S, "last_error": T, "created_at": S, "title": T, "read_at": S,
        }, required=("id", "kind", "message", "status"),
            fks={"patient_id": "patients.id"}),
        _c("report_shares", "core", {
            "id": T, "order_id": T, "token_hash": T, "expires_at": S,
            "created_by": T, "created_at": S, "views": I, "revoked": B,
        }, required=("id", "order_id", "token_hash"), unique=(("token_hash",),),
            fks={"order_id": "orders.id", "created_by": "users.id"}),
        _c("audit_logs", "core", {
            "id": T, "actor_id": T, "actor_name": T, "action": T,
            "record_id": T, "at": S,
        }, required=("id", "action")),
        _c("attendance_profiles", "core", {"id": T, "user_id": T, "enabled": B, "hourly_rate": R,
                                           "extra_info": T, "updated_at": S, "updated_by": T},
           required=("id", "user_id"), fks={"user_id": "users.id"}),
        _c("attendance_schedules", "core", {"id": T, "user_id": T, "weekdays": J, "start_date": D, "end_date": D,
                                            "shift_start": T, "shift_end": T, "hours_per_shift": R,
                                            "created_at": S, "created_by": T},
           required=("id", "user_id"), fks={"user_id": "users.id"}),
        _c("attendance_sessions", "core", {"id": T, "user_id": T, "schedule_id": T, "shift_date": D,
                                           "scheduled_start": S, "late_minutes": I, "hourly_rate": R,
                                           "started_at": S, "last_activity_at": S, "ended_at": S,
                                           "active": B, "close_reason": T},
           required=("id", "user_id"), fks={"user_id": "users.id"}),
        _c("attendance_excuses", "core", {"id": T, "user_id": T, "schedule_id": T, "shift_date": D, "reason": T,
                                          "status": T, "submitted_at": S, "reviewed_at": S, "reviewed_by": T,
                                          "review_note": T},
           required=("id", "user_id"), fks={"user_id": "users.id"}),
        _c("integration_settings", "core", {"notify_provider": T, "notify_config": J, "default_country_code": T},
           kind="singleton", default={"notify_provider": "", "notify_config": {}, "default_country_code": "20"}),
        _c("site_settings", "core", {
            "brand_name": T, "tagline": T, "logo_data": T, "primary_color": T, "accent_color": T, "color_scheme": T,
            "font_scale": T, "corner_style": T, "report_header": T, "report_footer": T, "contact_phone": T,
            "contact_email": T, "contact_address": T, "currency": T, "welcome_text": T, "patient_signup": B,
            "provider_signup": B, "show_directory": B, "payments_mode": T, "payments_checkout_url": T,
            "payments_secret_enc": T, "smtp_host": T, "smtp_port": I, "smtp_user": T, "smtp_password_enc": T,
            "smtp_from": T, "smtp_tls": B},
           kind="singleton", default={
               "brand_name": "", "tagline": "", "logo_data": "", "primary_color": "#0b746b", "accent_color": "#e4a844",
               "color_scheme": "light", "font_scale": "normal", "corner_style": "rounded", "report_header": "",
               "report_footer": "", "contact_phone": "", "contact_email": "", "contact_address": "", "currency": "ج.م",
               "welcome_text": "", "patient_signup": True, "provider_signup": True, "show_directory": True,
               "payments_mode": "", "payments_checkout_url": "", "payments_secret_enc": "", "smtp_host": "",
               "smtp_port": 587, "smtp_user": "", "smtp_password_enc": "", "smtp_from": "", "smtp_tls": True}),
        _c("attendance_settings", "core", {"idle_timeout_minutes": I,
                                           "late_grace_minutes": I},
           kind="singleton", default={"idle_timeout_minutes": 10,
                                      "late_grace_minutes": 5}),
        # -------------------------------------------------------------- lab
        _c("tests", "lab", {
            "id": T, "code": T, "name": T, "english_name": T, "category": T,
            "price": R, "sample_type": T, "active": B, "reference_range": T,
            "result_template": J, "reference_source_url": T,
            "reference_verified": B, "template_approved": B,
            "inventory_recipe": J, "is_demo": B,
        }, required=("id", "code", "name"), unique=(("code",),)),
        _c("orders", "lab", {
            "id": T, "number": T, "patient_id": T, "patient_name": T,
            "total": R, "paid": R, "status": T, "created_at": S,
            "created_by": T, "approved_at": S, "approved_by": T,
            "encounter_id": T, "referring_provider_id": T, "source": T,
            "invoice_id": T, "is_demo": B, "report_comment": T, "report_comment_visible": B,
            "report_comment_source": T, "report_comment_by": T, "report_comment_at": S,
        }, required=("id", "number", "patient_id", "status"),
            unique=(("number",),),
            fks={"patient_id": "patients.id", "created_by": "users.id",
                 "approved_by": "users.id", "encounter_id": "encounters.id",
                 "referring_provider_id": "provider_profiles.id",
                 "invoice_id": "invoices.id"},
            children={"test_items": Child("order_items", {
                "test_id": T, "name": T, "price": R,
                "result_template": J, "reference_source_url": T,
                "reference_verified": B, "template_approved": B,
                "inventory_recipe": J}, fks={"test_id": "tests.id"})}),
        _c("samples", "lab", {
            "id": T, "order_id": T, "test_id": T, "identifier": T, "status": T,
            "timeline": J, "rejection_reason": T, "is_demo": B,
        }, required=("id", "order_id", "test_id", "identifier"),
            unique=(("identifier",),),
            fks={"order_id": "orders.id", "test_id": "tests.id"}),
        _c("results", "lab", {
            "id": T, "order_id": T, "test_id": T, "status": T, "value": T,
            "values": J, "versions": J, "approved_at": S, "approved_by": T,
            "is_demo": B,
        }, required=("id", "order_id", "test_id"),
            unique=(("order_id", "test_id"),),
            fks={"order_id": "orders.id", "test_id": "tests.id",
                 "approved_by": "users.id"}),
        _c("inventory_items", "lab", {
            "id": T, "name": T, "unit": T, "reorder_level": R, "created_at": S,
        }, required=("id", "name", "unit"), unique=(("name",),)),
        _c("inventory_transactions", "lab", {
            "id": T, "transaction_type": T, "item_id": T, "item_name": T,
            "quantity": R, "unit": T, "unit_cost": R, "supplier": T,
            "reference": T, "order_id": T, "test_id": T, "at": S, "by": T,
        }, required=("id", "transaction_type", "item_id", "quantity"),
            fks={"item_id": "inventory_items.id", "order_id": "orders.id",
                 "test_id": "tests.id", "by": "users.id"}),
        # ----------------------------------------------------------- clinic
        _c("encounters", "clinic", {
            "id": T, "org_id": T, "number": T, "patient_id": T,
            "provider_id": T, "appointment_id": T, "status": T,
            "chief_complaint": T, "subjective": T, "objective": T,
            "assessment": T, "plan": T, "diagnoses": J, "started_at": S,
            "closed_at": S, "created_by": T,
        }, required=("id", "number", "patient_id", "status"),
            unique=(("number",),),
            fks={"patient_id": "patients.id", "provider_id": "provider_profiles.id",
                 "appointment_id": "appointments.id", "created_by": "users.id"}),
        _c("prescriptions", "clinic", {
            "id": T, "org_id": T, "number": T, "patient_id": T,
            "encounter_id": T, "provider_id": T, "status": T, "notes": T,
            "created_at": S, "created_by": T, "source": T, "external_ref": T,
            "dispensed_at": S,
        }, required=("id", "number", "patient_id", "status"),
            unique=(("number",),),
            fks={"patient_id": "patients.id", "encounter_id": "encounters.id",
                 "provider_id": "provider_profiles.id", "created_by": "users.id"},
            children={"items": Child("prescription_items", {
                "drug_id": T, "drug_name": T, "dose": T, "frequency": T,
                "duration_days": I, "quantity": R, "instructions": T,
                "dispensed_quantity": R}, fks={"drug_id": "drugs.id"})}),
        # --------------------------------------------------------- pharmacy
        _c("suppliers", "pharmacy", {
            "id": T, "name": T, "phone": T, "address": T, "active": B,
        }, required=("id", "name"), unique=(("name",),)),
        _c("drugs", "pharmacy", {
            "id": T, "sku": T, "barcode": T, "generic_name": T,
            "brand_name": T, "strength": T, "form": T, "unit": T,
            "price": R, "reorder_level": R, "controlled": B,
            "requires_prescription": B, "active": B, "created_at": S,
        }, required=("id", "sku", "generic_name"), unique=(("sku",),)),
        _c("drug_batches", "pharmacy", {
            "id": T, "drug_id": T, "batch_number": T, "expiry_date": D,
            "quantity_received": R, "quantity_on_hand": R, "unit_cost": R,
            "supplier_id": T, "received_at": S, "received_by": T,
        }, required=("id", "drug_id", "batch_number", "expiry_date"),
            unique=(("drug_id", "batch_number"),),
            fks={"drug_id": "drugs.id", "supplier_id": "suppliers.id",
                 "received_by": "users.id"}),
        _c("stock_movements", "pharmacy", {
            "id": T, "drug_id": T, "batch_id": T, "movement_type": T,
            "quantity": R, "ref_type": T, "ref_id": T, "reason": T, "at": S,
            "by": T,
        }, required=("id", "drug_id", "movement_type", "quantity"),
            fks={"drug_id": "drugs.id", "batch_id": "drug_batches.id",
                 "by": "users.id"}),
        _c("sales", "pharmacy", {
            "id": T, "org_id": T, "number": T, "patient_id": T,
            "prescription_id": T, "invoice_id": T, "total": R, "status": T,
            "created_at": S, "created_by": T, "pharmacist_id": T,
        }, required=("id", "number", "total", "status"), unique=(("number",),),
            fks={"patient_id": "patients.id", "prescription_id": "prescriptions.id",
                 "invoice_id": "invoices.id", "created_by": "users.id"},
            children={"lines": Child("sale_lines", {
                "drug_id": T, "drug_name": T, "quantity": R, "unit_price": R,
                "total": R, "allocations": J}, fks={"drug_id": "drugs.id"})}),
        _c("purchase_orders", "pharmacy", {
            "id": T, "number": T, "supplier_id": T, "status": T, "notes": T,
            "created_at": S, "created_by": T, "received_at": S,
        }, required=("id", "number", "supplier_id", "status"), unique=(("number",),),
            fks={"supplier_id": "suppliers.id", "created_by": "users.id"},
            children={"lines": Child("purchase_order_lines", {
                "drug_id": T, "quantity": R, "unit_cost": R, "received_quantity": R},
                fks={"drug_id": "drugs.id"})}),
        _c("sale_returns", "pharmacy", {
            "id": T, "sale_id": T, "number": T, "reason": T, "total": R,
            "restock": B, "created_at": S, "created_by": T,
        }, required=("id", "sale_id", "number"), unique=(("number",),),
            fks={"sale_id": "sales.id", "created_by": "users.id"},
            children={"lines": Child("sale_return_lines", {
                "drug_id": T, "batch_id": T, "quantity": R, "amount": R},
                fks={"drug_id": "drugs.id", "batch_id": "drug_batches.id"})}),
    ]
}


PLATFORM_COLLECTIONS: dict[str, Collection] = {
    c.name: c
    for c in [
        _c("tenants", "platform", {
            "id": T, "slug": T, "name": T, "status": T, "modules": J, "plan": T, "max_users": I,
            "contact_email": T, "suspended_reason": T, "created_at": S,
        }, required=("id", "slug", "name", "status"), unique=(("slug",),)),
        _c("platform_admins", "platform", {
            "id": T, "username": T, "password_hash": T, "active": B, "must_change_password": B,
            "mfa_secret": T, "mfa_enabled": B, "mfa_last_step": I, "session_version": I, "created_at": S,
        }, required=("id", "username"), unique=(("username",),)),
        _c("login_attempts", "platform", {"id": T, "key": T, "at": S}, required=("id", "key")),
        _c("platform_audit", "platform", {"id": T, "actor_id": T, "actor_name": T, "action": T,
                                          "record_id": T, "at": S}, required=("id", "action")),
    ]
}


def empty_store(registry=None) -> dict:
    result = {}
    for name, coll in (registry or COLLECTIONS).items():
        result[name] = dict(coll.default) if coll.kind == "singleton" else []
    return result
