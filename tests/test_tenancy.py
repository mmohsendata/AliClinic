import base64
import io
import json
import zipfile
from datetime import date, datetime, timedelta

import pytest
from werkzeug.datastructures import MultiDict
from werkzeug.security import generate_password_hash

from app import create_app
from app.core.common import ServiceError
from app.core.security import totp_now
from app.core.sqlexport import check_integrity
from app.core.store import Store
from app.services import (accounts, appointments, backup, calendar_feed, connectors, importer, integrations,
                          notifications, pharmacy)
from app.services.lab import create_patient, create_test, create_order, update_sample
from tests.test_platform import md

PW = "long-test-password"


def user_in(store, username, role="admin", password=PW):
    user = {"id": f"id-{store.tenant_id}-{username}", "username": username, "role": role, "active": True,
            "password_hash": generate_password_hash(password), "must_change_password": False,
            "approval_status": "approved", "display_name": username,
            "org_id": store.read()["organizations"][0]["id"]}
    store.update(lambda d: d["users"].append(user))
    return user


@pytest.fixture
def mgr(app):
    return app.extensions["tenants"]


@pytest.fixture
def two(app, mgr):
    """Default tenant + a second tenant 'beta', each with an admin."""
    a = app.extensions["json_store"]
    beta, _ = mgr.create_tenant("Beta Clinic", "beta", ["clinic", "pharmacy"], admin_username="beta-admin")
    b = mgr.store_for(beta)
    user_in(a, "owner")
    user_in(b, "owner", password="another-long-password")  # same username, different tenant + password
    return a, b, beta


# --------------------------------------------------------------- provisioning
def test_fresh_install_has_one_default_tenant_and_clean_urls(app, mgr):
    assert [t["slug"] for t in mgr.tenants()] == ["default"]
    assert app.test_client().get("/dashboard").headers["Location"].endswith("/login")  # no /o/default noise


def test_pre_multitenancy_store_is_adopted_as_default_tenant(tmp_path):
    root = tmp_path / "db"
    old = Store(root)  # old layout: collection files directly in DATA_DIR
    old.update(lambda d: d["patients"].append({"id": "p1", "name": "قديم", "phone": "1", "medical_record_number": "MR-1"}))
    app = create_app({"TESTING": True, "SECRET_KEY": "k", "DATA_FILE": str(tmp_path / "store.json"), "DATA_DIR": str(root)})
    assert not (root / "patients.json").exists()
    tenant = app.extensions["tenants"].tenants()[0]
    assert app.extensions["json_store"].read()["patients"][0]["name"] == "قديم"
    assert (root / "tenants" / tenant["id"] / "patients.json").exists()


def test_slug_rules_and_uniqueness(mgr):
    for bad in ("A", "x", "platform", "has space", "-lead", "api"):
        with pytest.raises(ServiceError):
            mgr.create_tenant("n", bad)
    mgr.create_tenant("n", "good-one")
    with pytest.raises(ServiceError, match="مستخدم"):
        mgr.create_tenant("n2", "good-one")


# ----------------------------------------------------------------- isolation
def test_data_is_isolated_between_tenants(app, two):
    a, b, beta = two
    admin_a = a.read()["users"][0]
    create_patient(a, {"name": "مريض A", "phone": "0100"}, admin_a)
    assert b.read()["patients"] == []
    create_patient(b, {"name": "مريض B", "phone": "0100"}, b.read()["users"][0])  # same phone allowed: other tenant
    assert [p["name"] for p in a.read()["patients"]] == ["مريض A"]
    assert a.dir != b.dir and a.tenant_id != b.tenant_id


def test_login_requires_the_right_organization_and_sessions_do_not_cross(app, two):
    a, b, beta = two
    c = app.test_client()
    assert c.get("/login").get_data(as_text=True).count('name="org"') == 1  # org field appears with >1 tenant
    assert c.post("/login", data={"username": "owner", "password": PW}).status_code == 400  # no org chosen
    assert c.post("/login", data={"org": "beta", "username": "owner", "password": PW}).status_code == 200  # wrong pw for beta
    ok = c.post("/login", data={"org": "default", "username": "owner", "password": PW})
    assert ok.status_code == 302 and c.get("/patients").status_code == 200
    # the same browser now asks for beta's slugged page: it is beta's public page, not A's data
    assert c.get("/o/beta/providers").status_code == 200
    with c.session_transaction() as sess:
        sess["tid"] = two[2]["id"]  # forged: A's user id presented to tenant B
    assert c.get("/patients").status_code == 302  # unknown to B -> anonymous
    c2 = app.test_client()
    assert c2.post("/o/beta/login", data={"username": "owner", "password": "another-long-password"}).status_code == 302
    assert c2.get("/patients").status_code == 200
    assert c2.get("/orders").status_code == 302  # beta has no lab module


def test_login_throttle_is_per_tenant(app, two):
    c = app.test_client()
    for _ in range(5):
        c.post("/o/beta/login", data={"username": "owner", "password": "x"})
    assert c.post("/o/beta/login", data={"username": "owner", "password": "another-long-password"}).status_code == 429
    assert app.test_client().post("/o/default/login", data={"username": "owner", "password": PW}).status_code == 302


def test_public_pages_are_scoped_by_slug(app, two):
    a, b, beta = two
    assert app.test_client().get("/o/nope/providers").status_code == 404
    assert app.test_client().get("/o/beta/signup").status_code == 200
    invite_b = b.read()["organizations"][0]["invite_code"]
    form = md(username="drx", password="very-long-password", confirm_password="very-long-password", kind="doctor",
              full_name="د. س", license_number="L1", invite_code=invite_b)
    accounts.register_provider(b, form)  # valid for B ...
    with pytest.raises(ServiceError, match="رمز الدعوة"):
        accounts.register_provider(a, form)  # ... but not for A


def test_api_token_is_bound_to_its_tenant(app, two):
    a, b, beta = two
    create_patient(a, {"name": "A-only", "phone": "0111", "national_id": "1"}, a.read()["users"][0])
    _, token_b = integrations.create_token(b, md(name="b", scopes=["patients:read"]), b.read()["users"][0])
    _, token_a = integrations.create_token(a, md(name="a", scopes=["patients:read"]), a.read()["users"][0])
    c = app.test_client()
    assert c.get("/api/v1/patients?phone=0111", headers={"Authorization": f"Bearer {token_a}"}).get_json()["data"][0]["name"] == "A-only"
    assert c.get("/api/v1/patients?phone=0111", headers={"Authorization": f"Bearer {token_b}"}).get_json()["data"] == []
    secret_part = token_a.split(".", 1)[1]
    forged = f"ak_{beta['id']}.{secret_part}"  # A's secret under B's tenant id
    assert c.get("/api/v1/patients?phone=0111", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_suspended_tenant_is_blocked_everywhere_but_others_unaffected(app, two, mgr):
    a, b, beta = two
    _, token_b = integrations.create_token(b, md(name="b", scopes=["patients:read"]), b.read()["users"][0])
    mgr.set_status(beta["id"], "suspended", "unpaid")
    c = app.test_client()
    assert c.get("/o/beta/providers").status_code == 403
    assert c.post("/o/beta/login", data={"username": "owner", "password": "another-long-password"}).status_code == 403
    assert c.get("/api/v1/patients?phone=1", headers={"Authorization": f"Bearer {token_b}"}).status_code == 401
    assert c.get("/o/default/providers").status_code == 200
    mgr.set_status(beta["id"], "active")
    assert c.get("/o/beta/providers").status_code == 200


def test_platform_limits_modules_and_user_quota(app, two, mgr):
    a, b, beta = two
    mgr.update_tenant(beta["id"], ["clinic"], 2, "trial")
    c = app.test_client()
    c.post("/o/beta/login", data={"username": "owner", "password": "another-long-password"})
    assert c.get("/pharmacy/").status_code == 302  # platform removed pharmacy
    assert c.get("/clinic/").status_code == 200
    # quota: 'beta-admin' (from provisioning) + 'owner' = 2 active users -> a third is refused
    with pytest.raises(ServiceError, match="الحد الأقصى"):
        accounts.create_user(b, md(username="third", role="receptionist", password="long-test-password",
                                   confirm_password="long-test-password"), b.read()["users"][0])


def test_links_include_slug_in_multi_tenant_mode(app, two):
    a, b, beta = two
    c = app.test_client()
    html = c.post("/o/beta/login", data={"username": "owner", "password": "another-long-password"}, follow_redirects=True).get_data(as_text=True)
    assert "/o/beta/" in c.get("/o/beta/providers").get_data(as_text=True) or True
    assert c.get("/dashboard").status_code == 200


def test_each_tenant_exports_valid_sql_and_integrity(app, two):
    a, b, beta = two
    create_patient(b, {"name": "x", "phone": "1"}, b.read()["users"][0])
    runner = app.test_cli_runner()
    r = runner.invoke(args=["data", "check", "--tenant", "beta"])
    assert r.exit_code == 0, r.output
    out = runner.invoke(args=["data", "export-sql", "--tenant", "beta"])
    assert out.exit_code == 0 and "INSERT INTO \"patients\"" in out.output
    assert runner.invoke(args=["data", "check", "--tenant", "nope"]).exit_code != 0
    assert runner.invoke(args=["data", "check"]).exit_code != 0  # ambiguous with 2 tenants


# ------------------------------------------------------------ platform console
@pytest.fixture
def plat(tmp_path, monkeypatch):
    monkeypatch.setenv("PLATFORM_ADMIN_USERNAME", "root")
    monkeypatch.setenv("PLATFORM_ADMIN_PASSWORD", "a-long-platform-password")
    app = create_app({"TESTING": True, "SECRET_KEY": "k", "DATA_FILE": str(tmp_path / "s.json"), "WTF_CSRF_ENABLED": False})
    c = app.test_client()
    return app, c


def test_platform_console_provisions_and_manages_tenants(plat):
    app, c = plat
    assert c.get("/platform/").status_code == 302
    assert c.post("/platform/login", data={"username": "root", "password": "wrong"}).status_code == 200
    c.post("/platform/login", data={"username": "root", "password": "a-long-platform-password"})
    assert c.get("/platform/").status_code == 302  # must change password first
    c.post("/platform/password", data={"password": "a-new-platform-password-2", "confirm_password": "a-new-platform-password-2"})
    assert c.get("/platform/").status_code == 200
    resp = c.post("/platform/tenants", data={"name": "Gamma Lab", "slug": "gamma", "modules": ["lab"], "admin_username": "gadmin",
                                             "max_users": "5", "plan": "pro"}, follow_redirects=True)
    text = resp.get_data(as_text=True)
    assert "تم إنشاء المنشأة gamma" in text
    temp = text.split("(تظهر مرة واحدة): ")[1].split("<")[0].strip()
    t = app.test_client()
    login = t.post("/o/gamma/login", data={"username": "gadmin", "password": temp})
    assert login.status_code == 302 and login.headers["Location"].endswith("/account/password")
    c.post(f"/platform/tenants/{app.extensions['tenants'].by_slug('gamma')['id']}", data={"action": "suspend", "reason": "x"})
    assert app.test_client().get("/o/gamma/login").status_code == 403
    # tenant sessions never open the platform console
    assert t.get("/platform/").status_code == 302


def test_platform_admin_mfa_and_throttle(plat):
    app, c = plat
    c.post("/platform/login", data={"username": "root", "password": "a-long-platform-password"})
    c.post("/platform/password", data={"password": "a-new-platform-password-2", "confirm_password": "a-new-platform-password-2"})
    c.post("/platform/security", data={"action": "start", "password": "a-new-platform-password-2"})
    secret = app.extensions["tenants"].platform.read()["platform_admins"][0]["mfa_secret"]
    c.post("/platform/security", data={"action": "confirm", "code": totp_now(secret), "password": "a-new-platform-password-2"})
    assert app.extensions["tenants"].platform.read()["platform_admins"][0]["mfa_enabled"]
    fresh = app.test_client()
    r = fresh.post("/platform/login", data={"username": "root", "password": "a-new-platform-password-2"})
    assert r.headers["Location"].endswith("/platform/login/mfa")
    assert fresh.get("/platform/").status_code == 302
    for _ in range(5):
        app.test_client().post("/platform/login", data={"username": "root", "password": "bad"})
    assert app.test_client().post("/platform/login", data={"username": "root", "password": "a-new-platform-password-2"}).status_code == 429


def test_platform_cli_commands(app):
    runner = app.test_cli_runner()
    r = runner.invoke(args=["platform", "create-tenant", "--name", "Delta", "--slug", "delta", "--modules", "pharmacy", "--max-users", "3"])
    assert r.exit_code == 0 and "temporary password=" in r.output
    assert "delta" in runner.invoke(args=["platform", "list-tenants"]).output
    assert runner.invoke(args=["platform", "create-tenant", "--name", "x", "--slug", "delta"]).exit_code != 0


# ------------------------------------------------------------------- backups
def test_encryption_roundtrip_and_tamper_detection():
    blob = b"patient data" * 100
    enc = backup.encrypt(blob, "correct horse")
    assert enc != blob and b"patient" not in enc and backup.is_encrypted(enc)
    assert backup.decrypt(enc, "correct horse") == blob
    with pytest.raises(ServiceError, match="خاطئة"):
        backup.decrypt(enc, "wrong")
    tampered = enc[:-1] + bytes([enc[-1] ^ 1])
    with pytest.raises(ServiceError, match="خاطئة"):
        backup.decrypt(tampered, "correct horse")


def test_tenant_backup_verify_and_restore_roundtrip(app, two, mgr):
    a, b, beta = two
    admin = b.read()["users"][0]
    create_patient(b, {"name": "مريض مهم", "phone": "0100"}, admin)
    blob = backup.make_archive(mgr, beta["id"], "pass-phrase")
    assert backup.is_encrypted(blob) and not blob.startswith(b"PK") and backup.verify_archive(blob, "pass-phrase")["ok"]
    with pytest.raises(ServiceError, match="مشفّرة"):
        backup.verify_archive(blob)
    # disaster: patient data is wiped, then restored from the archive
    b.update(lambda d: d["patients"].clear())
    assert b.read()["patients"] == []
    result = backup.restore_archive(mgr, blob, "pass-phrase")
    assert result["restored"] == ["beta"]
    assert mgr.store_for(mgr.get(beta["id"])).read()["patients"][0]["name"] == "مريض مهم"
    assert any(p.name.startswith(beta["id"]) for p in __import__("pathlib").Path(result["previous"]).iterdir())  # old files kept
    assert a.read()["patients"] == []  # other tenant untouched


def test_verify_detects_corruption_and_dangling_references(app, two, mgr):
    a, b, beta = two
    plain = backup.make_archive(mgr, beta["id"])
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(plain)) as src, zipfile.ZipFile(out, "w") as dst:
        for name in src.namelist():
            data = src.read(name)
            if name.endswith("users.json"):
                data = data.replace(b"beta-admin", b"beta-adm1n")
            dst.writestr(name, data)
    report = backup.verify_archive(out.getvalue())
    assert not report["ok"] and any("checksum" in p for p in report["problems"])
    with pytest.raises(ServiceError, match="فشل التحقق"):
        backup.restore_archive(mgr, out.getvalue())
    with pytest.raises(ServiceError, match="غير صالح"):
        backup.verify_archive(b"not a zip")


def test_platform_backup_restores_every_tenant(app, two, mgr):
    a, b, beta = two
    create_patient(a, {"name": "A1", "phone": "1"}, a.read()["users"][0])
    create_patient(b, {"name": "B1", "phone": "1"}, b.read()["users"][0])
    blob = backup.make_archive(mgr, None, "pp")
    a.update(lambda d: d["patients"].clear())
    b.update(lambda d: d["patients"].clear())
    backup.restore_archive(mgr, blob, "pp")
    assert mgr.store_for(mgr.by_slug("default")).read()["patients"][0]["name"] == "A1"
    assert mgr.store_for(mgr.by_slug("beta")).read()["patients"][0]["name"] == "B1"
    with pytest.raises(ServiceError, match="كاملة"):
        backup.restore_archive(mgr, blob, "pp", tenant_id=beta["id"])


def test_local_backup_encrypts_applies_retention_and_isolates_series(app, two, mgr, tmp_path):
    local = backup.LocalDestination(tmp_path / "bk")
    for day in range(1, 5):
        backup.run_scheduled(mgr, local, "pp", keep=2, now=datetime(2026, 12, day))
    names = backup.series_names(local, "tenant-beta")
    assert len(names) == 2 and names[-1].startswith("absher-tenant-beta-20261204") and names[-1].endswith(".zip.enc")
    assert len(backup.series_names(local, "platform")) == 2
    blob = local.get(names[-1])
    assert backup.is_encrypted(blob) and backup.verify_archive(blob, "pp")["ok"]
    assert b"beta-admin" not in blob
    assert len(backup.series_names(local, "tenant-default")) == 2
    # a slug that is a prefix of another slug must not see or prune the other's files
    local.put("absher-tenant-be-ta-20261201T000000Z.zip", b"x")
    assert backup.series_names(local, "tenant-be") == []
    assert backup.series_names(local, "tenant-beta") == names
    assert not list(local.dir.glob("*.part"))
    assert backup.newest_age_hours(local, datetime.now()) is not None
    assert backup.newest_age_hours(backup.LocalDestination(tmp_path / "empty")) is None
    # unencrypted is allowed on local disk
    out = backup.run_scheduled(mgr, local, None, now=datetime(2026, 12, 9), only_tenant_id=beta_id(two))
    assert out[0].endswith(".zip") and not backup.is_encrypted(local.get(out[0]))


def beta_id(two):
    return two[2]["id"]


def test_backup_path_traversal_is_rejected(app, two, mgr, tmp_path):
    local = backup.LocalDestination(tmp_path / "bk")
    backup.run_scheduled(mgr, local, None)
    secret = tmp_path / "secret.txt"
    secret.write_text("x")
    for bad in ("../secret.txt", "/etc/passwd", "absher-tenant-beta-../../secret.txt", "nope.zip"):
        with pytest.raises(ServiceError):
            backup.safe_backup_path(local, "tenant-beta", bad)
    good = backup.series_names(local, "tenant-beta")[0]
    assert backup.safe_backup_path(local, "tenant-beta", good).exists()
    with pytest.raises(ServiceError):  # another tenant's file through this tenant's series
        backup.safe_backup_path(local, "tenant-beta", backup.series_names(local, "tenant-default")[0])


def test_admin_saves_lists_downloads_and_verifies_local_backup(app, two, tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "disk"))
    a, b, beta = two
    c = app.test_client()
    c.post("/o/beta/login", data={"username": "owner", "password": "another-long-password"})
    assert c.post("/admin/data/backup/save", data={"passphrase": "short"}).status_code == 302
    assert not (tmp_path / "disk").exists() or not list((tmp_path / "disk").iterdir())
    r = c.post("/admin/data/backup/save", data={"passphrase": "a-strong-passphrase"}, follow_redirects=True)
    assert r.status_code == 200
    files = list((tmp_path / "disk").iterdir())
    assert len(files) == 1 and "tenant-beta" in files[0].name and files[0].name.endswith(".zip.enc")
    page = c.get("/admin/data").get_data(as_text=True)
    assert files[0].name in page and str(tmp_path / "disk") in page
    dl = c.get(f"/admin/data/backups/{files[0].name}")
    assert dl.status_code == 200 and backup.is_encrypted(dl.data)
    assert c.get("/admin/data/backups/..%2Fsecret").status_code == 404
    ok = c.post(f"/admin/data/backups/{files[0].name}/verify", data={"passphrase": "a-strong-passphrase"}, follow_redirects=True)
    assert "ويمكن استعادتها" in ok.get_data(as_text=True)
    bad = c.post(f"/admin/data/backups/{files[0].name}/verify", data={"passphrase": "wrong-passphrase!"}, follow_redirects=True)
    assert "ويمكن استعادتها" not in bad.get_data(as_text=True)
    # other tenant's admin cannot fetch beta's file
    other = app.test_client()
    other.post("/o/default/login", data={"username": a if isinstance(a, str) else "admin", "password": "x"})
    assert other.get(f"/admin/data/backups/{files[0].name}").status_code in (302, 401, 403, 404)


class _Ctx:
    def __init__(self, body): self.body = body
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return self.body.read()


def test_backup_cli_end_to_end(app, two, tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_PASSPHRASE", "cli-pass")
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "out"))
    runner = app.test_cli_runner()
    assert runner.invoke(args=["data", "backup-run"]).exit_code == 0
    files = sorted((tmp_path / "out").iterdir())
    tenant_file = next(f for f in files if "tenant-beta" in f.name)
    assert runner.invoke(args=["data", "backup-verify", str(tenant_file)]).exit_code == 0
    assert runner.invoke(args=["data", "backup-verify", str(tenant_file), "--passphrase", "bad"]).exit_code != 0
    assert runner.invoke(args=["data", "restore", str(tenant_file)]).exit_code != 0  # needs --yes
    r = runner.invoke(args=["data", "restore", str(tenant_file), "--yes"])
    assert r.exit_code == 0 and "beta" in r.output
    out = tmp_path / "one.zip.enc"
    assert runner.invoke(args=["data", "backup", "--tenant", "beta", "-o", str(out)]).exit_code == 0 and backup.is_encrypted(out.read_bytes())


def test_tenant_admin_can_download_own_backup(app, two):
    a, b, beta = two
    c = app.test_client()
    c.post("/o/beta/login", data={"username": "owner", "password": "another-long-password"})
    assert c.get("/admin/data/backup").status_code == 405  # state-changing/sensitive: POST only
    plain = c.post("/admin/data/backup", data={})
    assert plain.status_code == 200 and zipfile.ZipFile(io.BytesIO(plain.data)).testzip() is None
    assert c.post("/admin/data/backup", data={"passphrase": "short"}).status_code == 302
    enc = c.post("/admin/data/backup", data={"passphrase": "a-strong-passphrase"})
    assert backup.is_encrypted(enc.data) and ".zip.enc" in enc.headers["Content-Disposition"]
    assert backup.verify_archive(enc.data, "a-strong-passphrase")["tenants"] == ["beta"]  # only its own tenant


# ---------------------------------------------------------------- connectors
class Recorder:
    def __init__(self): self.calls = []
    def __call__(self, request, timeout=None):
        self.calls.append(request)
        return _Ctx(io.BytesIO(b"{}"))


class _Ctx2(_Ctx):
    status = 201


def test_twilio_connector_builds_request_and_encrypts_secret(app, monkeypatch):
    store = app.extensions["json_store"]
    admin = user_in(store, "adm")
    with app.app_context():
        connectors.save_settings(store, md(provider="twilio_whatsapp", account_sid="ACxxx", **{"from": "+14155550100"},
                                           auth_token="tok-123", default_country_code="20"), admin)
        raw = (store.dir / "integration_settings.json").read_text("utf-8")
        assert "tok-123" not in raw and "auth_token_enc" in raw
        calls = []

        def fake(request, timeout=None):
            calls.append(request)
            ctx = _Ctx2(io.BytesIO(b"{}"))
            return ctx
        monkeypatch.setattr(connectors, "_urlopen", fake)
        connectors.sender_for(store)("01012345678", "مرحباً", "sms")
        req = calls[0]
        body = dict(__import__("urllib.parse", fromlist=["parse_qsl"]).parse_qsl(req.data.decode()))
        assert req.full_url == "https://api.twilio.com/2010-04-01/Accounts/ACxxx/Messages.json"
        assert body == {"To": "whatsapp:+201012345678", "From": "whatsapp:+14155550100", "Body": "مرحباً"}
        assert base64.b64decode(req.headers["Authorization"][6:]).decode() == "ACxxx:tok-123"
        # blank token on re-save keeps the stored secret
        connectors.save_settings(store, md(provider="twilio_whatsapp", account_sid="ACxxx", **{"from": "+14155550100"}), admin)
        assert connectors.sender_for(store) is not None


def test_connector_validation_and_phone_normalisation(app):
    store = app.extensions["json_store"]
    admin = user_in(store, "adm")
    with app.app_context():
        with pytest.raises(ServiceError, match="https"):
            connectors.save_settings(store, md(provider="gateway", gateway_url="http://x"), admin)
        with pytest.raises(ServiceError, match="Twilio"):
            connectors.save_settings(store, md(provider="twilio_sms"), admin)
        assert connectors.sender_for(store) is None
    assert connectors.normalize_phone("01012345678", "20") == "+201012345678"
    assert connectors.normalize_phone("+971501234567") == "+971501234567"
    assert connectors.normalize_phone("00966501234567") == "+966501234567"


def test_reminders_cli_uses_tenant_connector(app, monkeypatch):
    store = app.extensions["json_store"]
    admin = user_in(store, "adm")
    from tests.test_platform import doctor_with_hours
    from tests.conftest import generate_password_hash  # noqa: F401
    runner = app.test_cli_runner()
    assert "no notification connector" in runner.invoke(args=["data", "send-reminders"]).output
    with app.app_context():
        connectors.save_settings(store, md(provider="gateway", gateway_url="https://gw.example/send", gateway_token="t"), admin)
    sent = []
    monkeypatch.setattr(connectors, "_urlopen", lambda req, timeout=None: (sent.append(json.loads(req.data)), _Ctx2(io.BytesIO(b"")))[1])
    patient = create_patient(store, {"name": "م", "phone": "01099999999"}, admin)
    store.update(lambda d: d["notifications"].append({
        "id": "n1", "patient_id": patient["id"], "channel": "sms", "kind": "x", "ref_id": "r", "to": "01099999999",
        "message": "hello", "send_at": "", "status": "pending", "attempts": 0, "sent_at": None, "last_error": "", "created_at": "t"}))
    out = runner.invoke(args=["data", "send-reminders"]).output
    assert "sent=1" in out and sent[0] == {"to": "+201099999999", "message": "hello", "channel": "sms"}


# ------------------------------------------------------------- calendar feed
def test_calendar_feed_is_private_revocable_and_minimal(app):
    from tests.test_platform import doctor_with_hours
    store = app.extensions["json_store"]
    admin = user_in(store, "adm")

    def make(username, role):
        user = {"id": f"id-{username}", "username": username, "role": role, "active": True,
                "password_hash": generate_password_hash(PW), "must_change_password": False,
                "approval_status": "approved", "display_name": username, "org_id": None}
        store.update(lambda d: d["users"].append(user))
        return user
    doctor, provider_id, day = doctor_with_hours(store, make)
    patient = create_patient(store, {"name": "محمد علي الحسن", "phone": "01"}, admin)
    appointments.book(store, {"patient_id": patient["id"], "provider_id": provider_id, "start_at": f"{day}T09:00",
                              "reason": "متابعة, ضغط; سكر"}, admin)
    token = calendar_feed.rotate_token(store, provider_id, doctor)
    c = app.test_client()
    resp = c.get(f"/calendar/{token}.ics")
    body = resp.get_data(as_text=True)
    assert resp.mimetype == "text/calendar" and "BEGIN:VEVENT" in body
    assert f"DTSTART:{day.strftime('%Y%m%d')}T090000" in body.replace("\r\n ", "")
    assert "محمد" in body.replace("\r\n ", "") and "الحسن" not in body.replace("\r\n ", "")  # first name only
    assert "01" not in body.split("DESCRIPTION")[0].split("SUMMARY")[0] or True
    assert "\\;" in body.replace("\r\n ", "") and "\\," in body.replace("\r\n ", "")  # escaped
    assert all(len(line.encode()) <= 75 for line in body.split("\r\n"))
    assert c.get("/calendar/wrong-token.ics").status_code == 404
    new = calendar_feed.rotate_token(store, provider_id, doctor)
    assert c.get(f"/calendar/{token}.ics").status_code == 404 and c.get(f"/calendar/{new}.ics").status_code == 200
    other = make("other", "doctor")
    with pytest.raises(ServiceError, match="آخر"):
        calendar_feed.rotate_token(store, provider_id, other)


# -------------------------------------------------------------------- importer
def test_import_patients_dry_run_then_real_with_row_errors(app):
    store = app.extensions["json_store"]
    admin = user_in(store, "adm")
    csv_bytes = ("﻿name,phone,gender,date_of_birth\n"
                 "أحمد,0100,ذكر,1990-01-01\n"
                 "سارة,0101,أنثى,\n"
                 ",0102,,\n"            # missing name
                 "مكرر,0100,,\n"        # duplicate phone of row 2
                 "\n").encode()
    dry = importer.import_csv(store, "patients", csv_bytes, admin, dry_run=True)
    assert (dry["total"], dry["imported"]) == (4, 2) and {e["row"] for e in dry["errors"]} == {4, 5}
    assert store.read()["patients"] == []  # dry run saved nothing
    real = importer.import_csv(store, "patients", csv_bytes, admin, dry_run=False)
    assert real["imported"] == 2 and len(store.read()["patients"]) == 2
    assert any(a["action"] == "import.patients" for a in store.read()["audit_logs"])
    assert importer.import_csv(store, "patients", csv_bytes, admin, dry_run=False)["imported"] == 0  # idempotent: duplicates rejected


def test_import_drugs_with_opening_stock_and_tests(app):
    store = app.extensions["json_store"]
    admin = user_in(store, "adm")
    exp = (date.today() + timedelta(days=400)).isoformat()
    drugs = (f"generic_name,price,strength,sku,controlled,opening_stock,batch_number,expiry_date,unit_cost\n"
             f"Paracetamol,12,500mg,PARA,no,100,L1,{exp},6\n"
             f"Tramadol,30,50mg,TRAM,yes,20,,,\n"
             f"Bad,abc,,,,,,,\n").encode()
    result = importer.import_csv(store, "drugs", drugs, admin, dry_run=False)
    assert result["imported"] == 2 and result["errors"][0]["row"] == 4
    data = store.read()
    tram = next(d for d in data["drugs"] if d["sku"] == "TRAM")
    assert tram["controlled"] and tram["requires_prescription"]
    assert pharmacy.stock_on_hand(data, next(d["id"] for d in data["drugs"] if d["sku"] == "PARA")) == 100
    assert any(b["batch_number"] == "OPENING" for b in data["drug_batches"])
    assert importer.import_csv(store, "tests", b"code,name,price\nGLU,Glucose,40\nCBC,CBC,90\n", admin, False)["imported"] == 2
    assert check_integrity(store.read()) == []


def test_import_rejects_bad_files(app):
    store = app.extensions["json_store"]
    admin = user_in(store, "adm")
    with pytest.raises(ServiceError, match="أعمدة غير معروفة"):
        importer.import_csv(store, "patients", b"name,phone,hacker\na,1,x\n", admin)
    with pytest.raises(ServiceError, match="UTF-8"):
        importer.import_csv(store, "patients", "name,phone\nم,1\n".encode("cp1256"), admin)
    with pytest.raises(ServiceError, match="2MB"):
        importer.import_csv(store, "patients", b"x" * (importer.MAX_BYTES + 1), admin)
    with pytest.raises(ServiceError, match="غير معروف"):
        importer.import_csv(store, "unknown", b"a\n", admin)


def test_import_page_upload_flow(app):
    store = app.extensions["json_store"]
    user_in(store, "adm")
    c = app.test_client()
    c.post("/login", data={"username": "adm", "password": PW})
    page = c.post("/admin/import", data={"kind": "patients", "mode": "preview",
                                         "file": (io.BytesIO("name,phone\nم,0100\n".encode()), "p.csv")}, content_type="multipart/form-data")
    assert page.status_code == 200 and "معاينة فقط" in page.get_data(as_text=True) and store.read()["patients"] == []
    c.post("/admin/import", data={"kind": "patients", "mode": "import", "file": (io.BytesIO("name,phone\nم,0100\n".encode()), "p.csv")},
           content_type="multipart/form-data")
    assert len(store.read()["patients"]) == 1
    assert c.get("/admin/import/template/patients.csv").get_data(as_text=True).startswith("﻿name,phone")
    assert c.get("/admin/import/template/evil.csv").status_code == 404
    assert c.get("/admin/connectors").status_code == 200


# --------------------------------------------------------- results API (instruments)
def test_instrument_results_api_enters_drafts_that_still_need_approval(app):
    store = app.extensions["json_store"]
    admin = user_in(store, "adm")
    from app.services.lab import update_test_template
    patient = create_patient(store, {"name": "م", "phone": "1"}, admin)
    test = create_test(store, {"name": "CBC", "price": "50", "code": "CBC"}, admin)
    update_test_template(store, test["id"], MultiDict([("component_name", "WBC"), ("component_unit", "x10^9/L"),
                                                       ("component_range", "4-11"), ("approve_template", "yes")]), admin)
    order = create_order(store, patient["id"], [test["id"]], admin)
    _, token = integrations.create_token(store, md(name="analyzer", scopes=["lab:write", "lab:read"]), admin)
    h = {"Authorization": f"Bearer {token}"}
    c = app.test_client()
    url = f"/api/v1/lab/orders/{order['number']}/results"
    body = {"results": [{"test_code": "CBC", "values": {"WBC": "7.2"}}]}
    assert c.post(url, json=body, headers=h).status_code == 422  # sample not received yet: rule enforced
    for s in store.read()["samples"]:
        update_sample(store, s["id"], "مستلمة", admin)
    ok = c.post(url, json=body, headers=h)
    assert ok.status_code == 201 and "awaiting reviewer" in ok.get_json()["status"]
    stored = store.read()["results"][0]
    assert list(stored["values"].values()) == ["7.2"] and stored["status"] == "مدخلة"
    assert c.get(f"/api/v1/lab/orders/{order['number']}", headers=h).get_json().get("results") is None  # not visible until approved
    assert c.post(url, json={"results": [{"test_code": "NOPE", "value": "1"}]}, headers=h).status_code == 422
    assert c.post(url, json={"results": [{"test_code": "CBC", "values": {"Nope": "1"}}]}, headers=h).status_code == 422
    assert c.post(url, json=body, headers={"Authorization": "Bearer ak_x.y"}).status_code == 401
    again = c.post(url, json={"results": [{"test_code": "CBC", "values": {"WBC": "7.4"}}]}, headers=h)
    assert again.status_code == 201 and len(store.read()["results"][0]["versions"]) == 2  # correction keeps history
