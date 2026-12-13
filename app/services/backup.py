"""Backups: consistent per-tenant / whole-platform archives, optional AES-256-GCM encryption,
verification, safe restore, local-disk destination with retention.

Archive layout (zip): ``manifest.json`` + ``_platform/*.json`` (platform scope) + ``tenants/<id>/*.json``.
Encrypted file = ``ABKP1`` | salt(16) | nonce(12) | AES-GCM(zip) with key = scrypt(passphrase).
"""
import hashlib
import hmac
import io
import json
import os
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.common import ServiceError
from app.core.schema import COLLECTIONS, PLATFORM_COLLECTIONS
from app.core.sqlexport import check_integrity
from app.core.store import Store

MAGIC = b"ABKP1"


# ------------------------------------------------------------------- crypto
def _key(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=2 ** 15, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)


def encrypt(blob: bytes, passphrase: str) -> bytes:
    salt, nonce = os.urandom(16), os.urandom(12)
    return MAGIC + salt + nonce + AESGCM(_key(passphrase, salt)).encrypt(nonce, blob, MAGIC)


def is_encrypted(blob: bytes) -> bool:
    return blob.startswith(MAGIC)


def decrypt(blob: bytes, passphrase: str) -> bytes:
    if not is_encrypted(blob):
        raise ServiceError("الملف غير مشفّر بهذا النظام.")
    salt, nonce, body = blob[5:21], blob[21:33], blob[33:]
    try:
        return AESGCM(_key(passphrase, salt)).decrypt(nonce, body, MAGIC)
    except Exception as exc:  # noqa: BLE001 - wrong passphrase or tampering are indistinguishable by design
        raise ServiceError("كلمة سر النسخة خاطئة أو الملف تالف/معدّل.") from exc


# ----------------------------------------------------------------- archives
def _read_dir_locked(store: Store):
    with store._lock():
        return {p.name: p.read_bytes() for p in sorted(store.dir.glob("*.json"))}


def make_archive(manager, tenant_id=None, passphrase=None) -> bytes:
    """``tenant_id=None`` -> whole platform. Returns zip bytes (encrypted when ``passphrase``)."""
    files, tenants = {}, []
    if tenant_id is None:
        for name, content in _read_dir_locked(manager.platform).items():
            files[f"_platform/{name}"] = content
        tenants = manager.tenants()
    else:
        tenant = manager.get(tenant_id)
        if tenant is None:
            raise ServiceError("المنشأة غير موجودة.")
        tenants = [tenant]
    for tenant in tenants:
        for name, content in _read_dir_locked(manager.store_for(tenant)).items():
            files[f"tenants/{tenant['id']}/{name}"] = content
    manifest = {"format": 1, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "scope": "platform" if tenant_id is None else "tenant", "tenants": tenants,
                "files": {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for name, content in files.items():
            archive.writestr(name, content)
    blob = buffer.getvalue()
    return encrypt(blob, passphrase) if passphrase else blob


def _open(blob: bytes, passphrase):
    if is_encrypted(blob):
        if not passphrase:
            raise ServiceError("النسخة مشفّرة؛ أدخل كلمة السر.")
        blob = decrypt(blob, passphrase)
    try:
        archive = zipfile.ZipFile(io.BytesIO(blob))
        manifest = json.loads(archive.read("manifest.json"))
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        raise ServiceError("ملف النسخة الاحتياطية غير صالح.") from exc
    return archive, manifest


def verify_archive(blob: bytes, passphrase=None) -> dict:
    """Checks hashes, JSON validity and (per tenant) foreign-key/unique integrity without touching live data."""
    archive, manifest = _open(blob, passphrase)
    problems = []
    for name, digest in manifest["files"].items():
        try:
            content = archive.read(name)
        except KeyError:
            problems.append(f"missing file {name}")
            continue
        if not hmac.compare_digest(hashlib.sha256(content).hexdigest(), digest):
            problems.append(f"checksum mismatch {name}")
    unexpected = set(archive.namelist()) - set(manifest["files"]) - {"manifest.json"}
    problems += [f"unexpected file {n}" for n in sorted(unexpected)]
    if not problems:
        with tempfile.TemporaryDirectory() as tmp:
            for tenant in manifest["tenants"]:
                target = Path(tmp) / tenant["id"]
                target.mkdir()
                prefix = f"tenants/{tenant['id']}/"
                for name in manifest["files"]:
                    if name.startswith(prefix):
                        (target / name[len(prefix):]).write_bytes(archive.read(name))
                try:
                    problems += [f"{tenant['slug']}: {p}" for p in check_integrity(Store(target).read())]
                except RuntimeError as exc:
                    problems.append(f"{tenant['slug']}: {exc}")
    return {"ok": not problems, "problems": problems, "scope": manifest["scope"], "created_at": manifest["created_at"],
            "tenants": [t["slug"] for t in manifest["tenants"]], "files": len(manifest["files"])}


def restore_archive(manager, blob: bytes, passphrase=None, tenant_id=None):
    """Restore a tenant archive into its (existing or re-created) tenant, or a platform archive wholesale.
    Current files are moved to ``<DATA_DIR>/_restore_backups/<ts>/`` first, never deleted."""
    report = verify_archive(blob, passphrase)
    if not report["ok"]:
        raise ServiceError("فشل التحقق من النسخة: " + "؛ ".join(report["problems"][:3]))
    archive, manifest = _open(blob, passphrase)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safety = manager.root / "_restore_backups" / stamp
    safety.mkdir(parents=True, exist_ok=True)

    def replace_dir(target: Path, prefix: str):
        if target.exists():
            shutil.move(str(target), str(safety / target.name))
        target.mkdir(parents=True, exist_ok=True)
        for name in manifest["files"]:
            if name.startswith(prefix):
                (target / name[len(prefix):]).write_bytes(archive.read(name))

    if manifest["scope"] == "platform":
        if tenant_id is not None:
            raise ServiceError("هذه نسخة للمنصة كاملة؛ استعدها بدون تحديد منشأة.")
        replace_dir(manager.platform.dir, "_platform/")
        for tenant in manifest["tenants"]:
            replace_dir(manager.tenant_dir(tenant["id"]), f"tenants/{tenant['id']}/")
        manager._stores.clear()
        return {"restored": [t["slug"] for t in manifest["tenants"]], "previous": str(safety)}
    source = manifest["tenants"][0]
    target_id = tenant_id or source["id"]
    if manager.get(target_id) is None:
        def add(data):
            data["tenants"].append(source)
        manager.platform.update(add)
    replace_dir(manager.tenant_dir(target_id), f"tenants/{source['id']}/")
    manager._stores.pop(target_id, None)
    return {"restored": [source["slug"]], "previous": str(safety)}


# -------------------------------------------------------------- destinations
class LocalDestination:
    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def put(self, name, data: bytes):
        tmp = self.dir / (name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, self.dir / name)

    def list(self, prefix=""):
        return sorted(p.name for p in self.dir.iterdir() if p.is_file() and p.name.startswith(prefix) and not p.name.endswith(".part"))

    def get(self, name):
        return (self.dir / name).read_bytes()

    def delete(self, name):
        (self.dir / name).unlink(missing_ok=True)


def backup_dir(manager, env=os.environ) -> Path:
    """Local backup folder: ``BACKUP_DIR`` (put it on a different disk/USB if you can) or ``<DATA_DIR>/_backups``."""
    return Path(env.get("BACKUP_DIR") or (manager.root / "_backups"))


def series_prefix(label: str) -> str:
    return f"absher-{label}-"


def series_names(dest: LocalDestination, label: str):
    """Exact series members only: slug ``a`` must never match files of tenant ``a-b``."""
    import re
    pat = re.compile(r"^" + re.escape(series_prefix(label)) + r"\d{8}T\d{6}Z\.zip(\.enc)?$")
    return [n for n in dest.list(series_prefix(label)) if pat.match(n)]


def list_backups(dest: LocalDestination, label: str):
    """Newest first: [{name, size, modified}] for one series (``platform`` or ``tenant-<slug>``)."""
    out = []
    for name in reversed(series_names(dest, label)):
        stat = (dest.dir / name).stat()
        out.append({"name": name, "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "encrypted": name.endswith(".enc")})
    return out


def safe_backup_path(dest: LocalDestination, label: str, name: str) -> Path:
    """Resolve a user-supplied file name inside the backup folder; reject anything else (path traversal)."""
    if name not in series_names(dest, label):
        raise ServiceError("النسخة غير موجودة.")
    return dest.dir / name


def run_scheduled(manager, dest: LocalDestination, passphrase=None, keep=14, now=None, only_tenant_id=None, include_platform=True):
    """Write one archive per tenant (+ the platform registry) into ``dest`` and prune old ones.
    Files are written to ``*.part`` then renamed, so a crash never leaves a half-written archive that looks valid."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    suffix = ".zip.enc" if passphrase else ".zip"
    jobs = []
    if include_platform and only_tenant_id is None:
        jobs.append(("platform", make_archive(manager, None, passphrase)))
    for tenant in manager.tenants():
        if only_tenant_id in (None, tenant["id"]):
            jobs.append((f"tenant-{tenant['slug']}", make_archive(manager, tenant["id"], passphrase)))
    written = []
    for label, blob in jobs:
        name = f"{series_prefix(label)}{stamp}{suffix}"
        dest.put(name, blob)
        for stale in (series_names(dest, label)[:-keep] if keep > 0 else []):
            dest.delete(stale)
        written.append(name)
    return written


def newest_age_hours(dest: LocalDestination, now=None):
    files = [p for p in dest.dir.iterdir() if p.is_file() and p.name.startswith("absher-") and not p.name.endswith(".part")]
    if not files:
        return None
    return ((now or datetime.now()).timestamp() - max(p.stat().st_mtime for p in files)) / 3600


def start_auto_backup(app, hours, check_every=300):
    """Optional in-process daily backup (``AUTO_BACKUP_HOURS``) for installs without cron. One daemon thread."""
    import logging
    import threading
    import time

    def loop():
        while True:
            time.sleep(check_every)
            try:
                with app.app_context():
                    manager = app.extensions["tenants"]
                    dest = LocalDestination(backup_dir(manager))
                    age = newest_age_hours(dest)
                    if age is None or age >= hours:
                        run_scheduled(manager, dest, os.environ.get("BACKUP_PASSPHRASE") or None,
                                      int(os.environ.get("BACKUP_KEEP", "14")))
            except Exception:  # noqa: BLE001 - never kill the web process because a backup failed
                logging.getLogger("absher.backup").exception("automatic backup failed")

    thread = threading.Thread(target=loop, name="absher-auto-backup", daemon=True)
    thread.start()
    return thread
