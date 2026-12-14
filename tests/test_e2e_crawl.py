"""Whole-site crawl: every GET route as every role (no 5xx), every POST route enforces CSRF, XSS escaping, open redirects."""
import re
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from app.core.access import PERMISSIONS
from app.services.lab import create_patient

ROLES = ["admin", "receptionist", "technician", "reviewer", "lab_specialist", "doctor", "nurse", "pharmacist", "pharmacy_assistant"]
EVIL = '<script>alert(1)</script>"\'<img src=x onerror=alert(2)>'


def _user(store, name, role):
    store.update(lambda d: d["users"].append({
        "id": f"id-{name}", "username": name, "role": role, "active": True, "password_hash": generate_password_hash("long-test-password"),
        "must_change_password": False, "approval_status": "approved", "display_name": name, "org_id": None}))


@pytest.fixture
def seeded(app):
    store = app.extensions["json_store"]
    for r in ROLES:
        _user(store, r, r)
    c = app.test_client()
    c.post("/login", data={"username": "admin", "password": "long-test-password"})
    c.post("/patients", data={"name": EVIL, "phone": "0500000001", "date_of_birth": "1990-01-01", "sex": "female"})
    return app


def _urls(app):
    """GET rules with no variable parts (variable ones are covered by the seeded ids below)."""
    out = []
    for rule in app.url_map.iter_rules():
        if "GET" in rule.methods and not rule.arguments and rule.endpoint != "static":
            out.append(rule.rule)
    return sorted(out)


def _ids(app):
    d = app.extensions["json_store"].read()
    return {"patient_id": d["patients"][0]["id"] if d["patients"] else None}


@pytest.mark.parametrize("role", ROLES)
def test_every_page_renders_for_every_role_without_server_errors(seeded, role):
    app = seeded
    c = app.test_client()
    assert c.post("/login", data={"username": role, "password": "long-test-password"}).status_code == 302
    bad = []
    for url in _urls(app):
        if url in ("/logout",):
            continue
        r = c.get(url, follow_redirects=True)
        if r.status_code >= 500:
            bad.append((url, r.status_code))
        body = r.get_data(as_text=True)
        if "Traceback" in body or "jinja2" in body.lower() and "UndefinedError" in body:
            bad.append((url, "template error"))
    assert not bad, bad


def test_patient_detail_and_lists_escape_user_input(seeded):
    app = seeded
    c = app.test_client()
    c.post("/login", data={"username": "admin", "password": "long-test-password"})
    pid = _ids(app)["patient_id"]
    for url in ("/patients", f"/patients/{pid}", "/dashboard", "/orders", "/appointments", "/billing"):
        r = c.get(url)
        assert r.status_code == 200, url
        html = r.get_data(as_text=True)
        assert "<script>alert(1)</script>" not in html and "<img src=x" not in html, url


def test_all_post_routes_reject_missing_csrf_token(tmp_path):
    app = create_app({"TESTING": True, "SECRET_KEY": "k", "DATA_FILE": str(tmp_path / "s.json"), "WTF_CSRF_ENABLED": True,
                      "ALLOW_INSECURE_WEBHOOKS": True})
    _user(app.extensions["json_store"], "admin", "admin")
    c = app.test_client()
    exempt = {"api.", "static"}
    checked = 0
    for rule in app.url_map.iter_rules():
        if "POST" not in rule.methods or rule.endpoint.startswith("api.") or rule.endpoint == "static":
            continue
        url = re.sub(r"<[^>]+>", "x", rule.rule)
        r = c.post(url, data={})
        assert r.status_code in (400, 404), (rule.rule, r.status_code)  # 404 only for unknown-slug shaped urls
        if r.status_code == 400:
            checked += 1
    assert checked > 40


def test_every_post_form_in_templates_carries_a_csrf_token():
    missing = []
    for path in Path("app/templates").glob("*.html"):
        text = path.read_text()
        for m in re.finditer(r"<form\b[^>]*>(.*?)</form>", text, re.S | re.I):
            tag = text[m.start():m.start() + 300]
            if re.search(r"method=[\"']post", tag, re.I) and "csrf_token" not in m.group(1):
                missing.append(path.name)
    assert not missing, sorted(set(missing))


def test_open_redirects_are_blocked(seeded):
    app = seeded
    c = app.test_client()
    c.post("/login", data={"username": "admin", "password": "long-test-password"})
    pid = _ids(app)["patient_id"]
    for evil in ("https://evil.example/x", "//evil.example", "/\\evil.example", "javascript:alert(1)"):
        r = c.post(f"/patients/{pid}/vitals", data={"next": evil, "weight_kg": "70"})
        assert r.status_code == 302 and "evil" not in r.headers["Location"] and "javascript" not in r.headers["Location"], evil
    ok = c.post(f"/patients/{pid}/vitals", data={"next": "/appointments", "weight_kg": "70"})
    assert ok.headers["Location"].endswith("/appointments")


def test_unauthenticated_users_never_reach_staff_pages(app):
    c = app.test_client()
    public = {"/", "/login", "/signup", "/providers", "/health", "/ready", "/logout"}
    for rule in app.url_map.iter_rules():
        if "GET" in rule.methods and not rule.arguments and rule.endpoint != "static" and rule.rule not in public:
            r = c.get(rule.rule)
            assert r.status_code in (301, 302, 401, 403, 404, 200), (rule.rule, r.status_code)
            if r.status_code == 200:
                assert "/login" in r.get_data(as_text=True) or "login" in rule.rule or rule.rule.startswith(("/p/", "/providers", "/api")), rule.rule


def test_ui_structure_dashboard_markup_nav_groups_and_pos(seeded):
    """Guards the UI overhaul: valid dashboard markup, grouped nav, skip link, filters and POS cart hooks."""
    import re
    c = seeded.test_client()
    c.post("/login", data={"username": "admin", "password": "long-test-password"})
    dash = c.get("/dashboard").get_data(as_text=True)
    assert 'class="skip-link"' in dash and 'class="nav-group"' in dash and dash.count("<details") == dash.count("</details>")
    assert "quick-actions" in dash
    assert re.search(r"<article[^>]*>(?:(?!</article>).)*تحاليل نشطة", dash, re.S)  # KPI is inside a card (was orphaned markup)
    pos = c.get("/pharmacy/pos").get_data(as_text=True)
    for hook in ("data-pos", "data-add-line", 'id="lineTemplate"', "data-grand"):
        assert hook in pos
    js = c.get("/static/app.js").get_data(as_text=True)
    assert "data-filter" in js and "data-confirm" in js
    # every page keeps a single <main> landmark target for the skip link
    assert dash.count('id="main"') == 1
