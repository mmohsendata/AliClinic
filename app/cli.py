"""Operations CLI: integrity check, SQL export, backup/restore, webhook delivery."""
import shutil
import zipfile
from datetime import datetime
from pathlib import Path

import click
from flask import current_app
from flask.cli import AppGroup

from app.core.access import store
from app.core.clitools import each_active_tenant, resolve_tenant, tenant_scoped
from app.core.sqlexport import check_integrity, export_sql
from app.services import integrations

data_cli = AppGroup("data", help="Data store operations.")


@data_cli.command("check")
@tenant_scoped
def check():
    """Validate required fields, unique keys and foreign keys."""
    problems = check_integrity(store().read())
    for problem in problems:
        click.echo(problem)
    if problems:
        raise click.ClickException(f"{len(problems)} integrity problem(s) found.")
    click.echo("OK: no integrity problems.")


@data_cli.command("export-sql")
@click.option("--output", "-o", type=click.Path(dir_okay=False), default="-")
@tenant_scoped
def export_sql_command(output):
    """Emit SQLite/PostgreSQL-compatible DDL + INSERTs for the whole store."""
    script = export_sql(store().read())
    if output == "-":
        click.echo(script)
    else:
        Path(output).write_text(script, encoding="utf-8")
        click.echo(f"Wrote {output}")


def _passphrase(option):
    import os
    return option or os.environ.get("BACKUP_PASSPHRASE") or None


@data_cli.command("backup")
@click.option("--tenant", "tenant_slug", default=None, help="Tenant slug; omit with --all for the whole platform.")
@click.option("--all", "everything", is_flag=True, help="Whole platform (registry + every tenant).")
@click.option("--output", "-o", type=click.Path(dir_okay=False), default=None)
@click.option("--passphrase", default=None, help="Encrypt with AES-256-GCM (or set BACKUP_PASSPHRASE).")
def backup(tenant_slug, everything, output, passphrase):
    """Consistent archive of one tenant (default) or everything (--all); optionally encrypted."""
    from app.services import backup as svc
    manager, tenant = (current_app.extensions["tenants"], None) if everything else resolve_tenant(tenant_slug)
    passphrase = _passphrase(passphrase)
    blob = svc.make_archive(manager, None if everything else tenant["id"], passphrase)
    label = "platform" if everything else tenant["slug"]
    output = output or f"absher-{label}-{datetime.now():%Y%m%d-%H%M%S}.zip" + (".enc" if passphrase else "")
    Path(output).write_bytes(blob)
    click.echo(f"Backup written to {output} ({'encrypted' if passphrase else 'NOT encrypted'}).")


@data_cli.command("backup-verify")
@click.argument("archive", type=click.Path(exists=True, dir_okay=False))
@click.option("--passphrase", default=None)
def backup_verify(archive, passphrase):
    """Verify checksums, JSON validity and referential integrity of a backup without restoring it."""
    from app.core.common import ServiceError
    from app.services import backup as svc
    try:
        report = svc.verify_archive(Path(archive).read_bytes(), _passphrase(passphrase))
    except ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"scope={report['scope']} created={report['created_at']} tenants={','.join(report['tenants'])} files={report['files']}")
    for problem in report["problems"]:
        click.echo(f"PROBLEM: {problem}")
    if not report["ok"]:
        raise click.ClickException("Backup is NOT valid.")
    click.echo("OK: backup verified.")


@data_cli.command("restore")
@click.argument("archive", type=click.Path(exists=True, dir_okay=False))
@click.option("--tenant", "tenant_slug", default=None, help="Restore a tenant archive into this tenant (default: its original tenant).")
@click.option("--passphrase", default=None)
@click.option("--yes", is_flag=True, help="Confirm overwriting current data.")
def restore(archive, tenant_slug, passphrase, yes):
    """Verify, then restore. Current files are moved to <DATA_DIR>/_restore_backups/, never deleted."""
    from app.core.common import ServiceError
    from app.services import backup as svc
    if not yes:
        raise click.ClickException("Pass --yes to overwrite current data.")
    manager = current_app.extensions["tenants"]
    target = manager.by_slug(tenant_slug)["id"] if tenant_slug and manager.by_slug(tenant_slug) else None
    if tenant_slug and target is None:
        raise click.ClickException("Unknown tenant slug.")
    try:
        result = svc.restore_archive(manager, Path(archive).read_bytes(), _passphrase(passphrase), target)
    except ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Restored {', '.join(result['restored'])}; previous data kept in {result['previous']}.")


@data_cli.command("backup-run")
@click.option("--keep", default=None, type=int, help="Archives to keep per series (default BACKUP_KEEP or 14).")
@click.option("--dir", "directory", default=None, type=click.Path(file_okay=False), help="Backup folder (default BACKUP_DIR or <DATA_DIR>/_backups).")
def backup_run(keep, directory):
    """Scheduled job: one archive per tenant + one for the platform into a LOCAL folder, then prune old ones.
    Set BACKUP_PASSPHRASE to encrypt. Point BACKUP_DIR at a different disk / USB drive where possible."""
    import os
    from app.services import backup as svc
    manager = current_app.extensions["tenants"]
    dest = svc.LocalDestination(directory or svc.backup_dir(manager))
    passphrase = _passphrase(None)
    written = svc.run_scheduled(manager, dest, passphrase, keep or int(os.environ.get("BACKUP_KEEP", "14")))
    for name in written:
        click.echo(f"{dest.dir / name}")
    if not passphrase:
        click.echo("WARNING: backups are NOT encrypted (set BACKUP_PASSPHRASE).")


@data_cli.command("deliver-webhooks")
@click.option("--limit", default=100)
def deliver_webhooks(limit):
    """Send queued webhook events (run from cron / a scheduler every minute)."""
    for tenant in each_active_tenant():
        result = integrations.deliver_pending(
            store(), integrations.http_send, allow_insecure=current_app.config.get("ALLOW_INSECURE_WEBHOOKS", False),
            limit=limit)
        click.echo(f"[{tenant['slug']}] delivered={result['delivered']} failed={result['failed']}")




@data_cli.command("send-reminders")
@click.option("--hours", default=24, help="Queue reminders for appointments starting within N hours.")
def send_reminders(hours):
    """Queue upcoming-appointment reminders and deliver them through each tenant's configured connector."""
    from app.services import connectors, notifications, site_settings
    for tenant in each_active_tenant():
        queued = notifications.queue_appointment_reminders(store(), hours)
        sender = notifications.combined_sender(connectors.sender_for(store()), site_settings.smtp_config(store().read()))
        if sender is None:
            click.echo(f"[{tenant['slug']}] queued={queued}; no notification connector configured.")
            continue
        result = notifications.deliver(store(), sender)
        click.echo(f"[{tenant['slug']}] queued={queued} sent={result['sent']} failed={result['failed']}")




platform_cli = AppGroup("platform", help="Multi-tenant platform administration.")



@data_cli.command("seed-startup")
@click.option("--modules", default="lab,pharmacy", show_default=True, help="lab and/or pharmacy (clinic needs no catalogue).")
@click.option("--approve-lab/--no-approve-lab", default=False, help="Mark seeded lab ranges as reviewed/approved (only after a lab director reviewed them).")
@tenant_scoped
def seed_startup_cmd(modules, approve_lab):
    """Load starter lab tests + supplies and a pharmacy formulary (idempotent; prices 0; ranges unapproved unless --approve-lab)."""
    from app.services import startup_data
    data = store().read()
    admin = next((u for u in data["users"] if u["role"] == "admin" and u["active"]), None)
    if admin is None:
        raise click.ClickException("Create an admin first.")
    result = startup_data.seed_startup(store(), admin, [m.strip() for m in modules.split(",")], approve_lab)
    for key, value in result.items():
        click.echo(f"{key}: {value}")


@data_cli.command("seed-platform-demo")
@tenant_scoped
def seed_platform_demo():
    """Create clearly-marked demo staff, drugs and an appointment slot for sales demos (refuses if data exists)."""
    from datetime import date, timedelta
    from werkzeug.datastructures import MultiDict
    from werkzeug.security import generate_password_hash
    from app.core.common import new_id, new_secret, now_iso
    from app.services import accounts, pharmacy

    data = store().read()
    if data["drugs"] or data["provider_profiles"]:
        raise click.ClickException("Drugs or provider profiles already exist; refusing to seed.")
    admin = next((u for u in data["users"] if u["role"] == "admin" and u["active"]), None)
    if admin is None:
        raise click.ClickException("Create an admin first.")
    org_id = data["organizations"][0]["id"]
    credentials = []

    def staff(username, role, name):
        password = new_secret(12)
        user = {"id": new_id(), "org_id": org_id, "username": username, "password_hash": generate_password_hash(password),
                "role": role, "active": True, "must_change_password": True, "display_name": name, "email": "", "phone": "",
                "approval_status": "approved", "created_at": now_iso()}
        store().update(lambda d: d["users"].append(user))
        credentials.append((username, password))
        return user

    doctor = staff("demo.doctor", "doctor", "د. تجريبي")
    staff("demo.pharmacist", "pharmacist", "صيدلي تجريبي")
    profile = accounts.ensure_profile(store(), doctor)
    hours = {str(d): [["09:00", "14:00"]] for d in range(7)}
    def finish(d):
        p = next(x for x in d["provider_profiles"] if x["id"] == profile["id"])
        p.update(specialty="باطنة (تجريبي)", license_number="DEMO-0001", consultation_fee=200.0, slot_minutes=20,
                 weekly_hours=hours, verification_status="verified", published=True, verified_by=admin["id"], verified_at=now_iso())
    store().update(finish)
    for name, price, strength in (("Paracetamol", "15", "500mg"), ("Amoxicillin", "40", "500mg"), ("Ibuprofen", "25", "400mg")):
        drug = pharmacy.create_drug(store(), {"generic_name": name, "price": price, "strength": strength, "form": "أقراص",
                                              "reorder_level": "10"}, admin)
        pharmacy.receive_batch(store(), {"drug_id": drug["id"], "batch_number": "DEMO-1", "quantity": "100",
                                         "expiry_date": (date.today() + timedelta(days=500)).isoformat()}, admin)
    click.echo("Demo data created. One-time passwords (must be changed at first login):")
    for username, password in credentials:
        click.echo(f"  {username}: {password}")


@platform_cli.command("create-admin")
@click.option("--username", prompt=True)
def platform_create_admin(username):
    """Create a platform administrator (can provision/suspend tenants and download platform backups)."""
    from getpass import getpass
    from uuid import uuid4
    from werkzeug.security import generate_password_hash
    password = getpass("Password (14+ chars): ")
    if len(password) < 14:
        raise click.ClickException("Password must have 14+ characters.")
    manager = current_app.extensions["tenants"]

    def create(data):
        if any(a["username"] == username for a in data["platform_admins"]):
            raise click.ClickException("Username exists.")
        data["platform_admins"].append({"id": str(uuid4()), "username": username, "password_hash": generate_password_hash(password),
                                        "active": True, "must_change_password": True, "mfa_secret": "", "mfa_enabled": False,
                                        "mfa_last_step": 0, "session_version": 0, "created_at": ""})
    manager.platform.update(create)
    click.echo("Platform admin created; sign in at /platform/login and change the password.")


@platform_cli.command("create-tenant")
@click.option("--name", prompt=True)
@click.option("--slug", prompt=True)
@click.option("--modules", default="lab,clinic,pharmacy", show_default=True)
@click.option("--admin-username", default="admin", show_default=True)
@click.option("--max-users", default=0, show_default=True, help="0 = unlimited")
@click.option("--seed/--no-seed", default=False, help="Also load the starter lab catalogue / pharmacy formulary.")
def platform_create_tenant(name, slug, modules, admin_username, max_users, seed):
    """Provision a new business: isolated data directory, organization record and first admin."""
    from app.core.common import ServiceError
    try:
        tenant, temp = current_app.extensions["tenants"].create_tenant(
            name, slug, [m.strip() for m in modules.split(",")], max_users=max_users, admin_username=admin_username)
    except ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    if seed:
        from app.services import startup_data
        mgr = current_app.extensions["tenants"]
        st = mgr.store_for(tenant)
        admin = next(u for u in st.read()["users"] if u["role"] == "admin")
        counts = startup_data.seed_startup(st, admin, [m for m in tenant["modules"] if m in ("lab", "pharmacy")])
        click.echo("Starter data loaded: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    click.echo(f"Tenant {tenant['slug']} ({tenant['id']}) created. Login: /o/{tenant['slug']}/login  user={admin_username}  temporary password={temp}")


@platform_cli.command("list-tenants")
def platform_list_tenants():
    for t in current_app.extensions["tenants"].tenants():
        click.echo(f"{t['slug']:<24} {t['status']:<10} {','.join(t['modules']):<22} {t['name']}")
