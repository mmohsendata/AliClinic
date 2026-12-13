"""Multi-tenancy on the file store.

Isolation is structural: every tenant has its own data directory (and lock, backup, SQL export):

    DATA_DIR/
      _platform/            tenants registry, platform admins, platform audit   (PLATFORM_COLLECTIONS)
      tenants/<tenant_id>/  the complete per-tenant store                       (COLLECTIONS)

A request is bound to exactly one tenant (URL slug, login session, or API token) and all services
receive only that tenant's ``Store``, so cross-tenant reads are impossible by construction rather than
by remembering a WHERE clause. Moving to a database later: one schema (or ``tenant_id`` column) per
tenant, loaded from ``flask data export-sql --tenant <slug>``.
"""
import re
import shutil
from pathlib import Path

from werkzeug.security import generate_password_hash

from app.core.common import ServiceError, new_id, new_secret, now_iso
from app.core.schema import PLATFORM_COLLECTIONS
from app.core.store import Store

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}$")
RESERVED_SLUGS = {"platform", "api", "static", "admin", "o", "t", "login", "logout", "health", "ready",
                  "providers", "signup", "default-"}
STATUSES = ("active", "suspended")


class TenantManager:
    def __init__(self, data_dir, legacy_file=None):
        self.root = Path(data_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.legacy_file = legacy_file
        self.platform = Store(self.root / "_platform", registry=PLATFORM_COLLECTIONS)
        self._stores: dict[str, Store] = {}

    # ---------------------------------------------------------------- lookup
    def tenants(self):
        return self.platform.read()["tenants"]

    def get(self, tenant_id):
        return next((t for t in self.tenants() if t["id"] == tenant_id), None)

    def by_slug(self, slug):
        slug = (slug or "").strip().lower()
        return next((t for t in self.tenants() if t["slug"] == slug), None)

    def sole(self):
        tenants = self.tenants()
        return tenants[0] if len(tenants) == 1 else None

    def tenant_dir(self, tenant_id):
        return self.root / "tenants" / tenant_id

    def store_for(self, tenant) -> Store:
        tid = tenant["id"]
        if tid not in self._stores:
            legacy = self.legacy_file if tenant["slug"] == "default" else None
            self._stores[tid] = Store(self.tenant_dir(tid), legacy_file=legacy, tenant_id=tid)
        return self._stores[tid]

    # ------------------------------------------------------------ provisioning
    def create_tenant(self, name, slug, modules=("lab", "clinic", "pharmacy"), plan="standard", max_users=0,
                      contact_email="", admin_username="", tenant_id=None):
        """Create the registry row and an initialised store. Returns ``(tenant, temp_admin_password|None)``."""
        from app.services.accounts import ensure_org

        slug = (slug or "").strip().lower()
        if not SLUG_RE.match(slug) or slug in RESERVED_SLUGS:
            raise ServiceError("رمز المنشأة: 2-39 حرفاً إنجليزياً صغيراً/أرقاماً/شرطة، ولا يكون محجوزاً.")
        if not (name or "").strip():
            raise ServiceError("اسم المنشأة مطلوب.")
        modules = sorted(set(modules) & {"lab", "clinic", "pharmacy"})
        if not modules:
            raise ServiceError("فعّل وحدة واحدة على الأقل.")
        tenant = {"id": tenant_id or new_id().replace("-", "")[:12], "slug": slug, "name": name.strip()[:120],
                  "status": "active", "modules": modules, "plan": plan, "max_users": int(max_users or 0),
                  "contact_email": contact_email.strip()[:120], "suspended_reason": "", "created_at": now_iso()}

        def register(data):
            if any(t["slug"] == slug for t in data["tenants"]):
                raise ServiceError("رمز المنشأة مستخدم بالفعل.")
            data["tenants"].append(tenant)
        self.platform.update(register)
        store = self.store_for(tenant)
        org = ensure_org(store, tenant["name"], modules)
        store.update(lambda d: d["organizations"][0].update(tenant_id=tenant["id"], max_users=tenant["max_users"]))
        temp = None
        if admin_username:
            temp = new_secret(12)
            def add_admin(d):
                if any(u["username"].casefold() == admin_username.casefold() for u in d["users"]):
                    raise ServiceError("اسم المستخدم مستخدم بالفعل.")
                d["users"].append({"id": new_id(), "org_id": org["id"], "username": admin_username,
                                   "password_hash": generate_password_hash(temp), "role": "admin", "active": True,
                                   "must_change_password": True, "display_name": admin_username, "email": "",
                                   "phone": "", "approval_status": "approved", "created_at": now_iso()})
            store.update(add_admin)
        return tenant, temp

    def adopt_legacy_or_default(self, org_name="", modules=("lab", "clinic", "pharmacy")):
        """First start: move a pre-multitenancy store (collection files at DATA_DIR root) into a
        ``default`` tenant, or create an empty default tenant (importing DATA_FILE if present)."""
        if self.tenants():
            return
        tenant_id = new_id().replace("-", "")[:12]
        root_files = [p for p in self.root.glob("*.json")]
        if any(p.name == "users.json" for p in root_files):
            target = self.tenant_dir(tenant_id)
            target.mkdir(parents=True, exist_ok=True)
            for path in root_files:
                shutil.move(str(path), target / path.name)
            lock = self.root / ".lock"
            if lock.exists():
                lock.unlink()
        self.create_tenant(org_name or "المنشأة الرئيسية", "default", modules, tenant_id=tenant_id)

    def set_status(self, tenant_id, status, reason=""):
        if status not in STATUSES:
            raise ServiceError("حالة غير صالحة.")

        def op(data):
            tenant = next((t for t in data["tenants"] if t["id"] == tenant_id), None)
            if tenant is None:
                raise ServiceError("المنشأة غير موجودة.")
            tenant.update(status=status, suspended_reason=reason[:200] if status == "suspended" else "")
            return tenant
        return self.platform.update(op)

    def update_tenant(self, tenant_id, modules, max_users, plan):
        modules = sorted(set(modules) & {"lab", "clinic", "pharmacy"})
        if not modules:
            raise ServiceError("فعّل وحدة واحدة على الأقل.")

        def op(data):
            tenant = next((t for t in data["tenants"] if t["id"] == tenant_id), None)
            if tenant is None:
                raise ServiceError("المنشأة غير موجودة.")
            tenant.update(modules=modules, max_users=int(max_users or 0), plan=plan)
            return tenant
        tenant = self.platform.update(op)
        store = self.store_for(tenant)
        store.update(lambda d: d["organizations"][0].update(
            max_users=tenant["max_users"], modules=sorted(set(d["organizations"][0]["modules"]) & set(modules)) or modules))
        return tenant
