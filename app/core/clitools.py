"""CLI helpers: bind a command to one tenant (``--tenant slug``) or run it for every active tenant."""
from functools import wraps

import click
from flask import current_app, g


def resolve_tenant(slug=None):
    manager = current_app.extensions["tenants"]
    tenant = manager.by_slug(slug) if slug else manager.sole()
    if tenant is None:
        raise click.ClickException("Unknown tenant; pass --tenant <slug>." if slug else "Several tenants exist; pass --tenant <slug>.")
    return manager, tenant


def tenant_scoped(fn):
    @click.option("--tenant", "tenant_slug", default=None, help="Tenant slug (default: the only/default tenant).")
    @wraps(fn)
    def wrapper(*args, tenant_slug=None, **kwargs):
        manager, tenant = resolve_tenant(tenant_slug)
        g.tenant, g.tenant_store = tenant, manager.store_for(tenant)
        return fn(*args, **kwargs)
    return wrapper


def each_active_tenant():
    manager = current_app.extensions["tenants"]
    for tenant in manager.tenants():
        if tenant["status"] == "active":
            g.tenant, g.tenant_store = tenant, manager.store_for(tenant)
            yield tenant
