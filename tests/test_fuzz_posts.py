"""Every POST/GET route must answer junk input with a 4xx/3xx - never a 500 - for every kind of user."""
import pytest

from tests.test_patient_portal import _login, world  # noqa: F401

JUNK = [{}, {"name": "'\"<script>", "id": "x" * 400, "quantity": "-5", "amount": "abc", "date": "2020-99-99", "patient_id": "nope"}]
SKIP = ("/logout", "/api/", "/static/")


@pytest.mark.parametrize("who", ["admin", "doctor", "reception", "pharmacist", "patient"])
def test_no_route_returns_500_on_junk(world, who):
    app = world["app"]
    app.config["PROPAGATE_EXCEPTIONS"] = False
    c = _login(app, world["alice_u"] if who == "patient" else who)
    failures = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static" or any(rule.rule.startswith(p) for p in SKIP):
            continue
        path = rule.rule
        for arg in rule.arguments:
            path = path.replace(f"<{arg}>", "x").replace(f"<int:{arg}>", "1")
        import re
        path = re.sub(r"<[^>]+>", "x", path)
        for method in rule.methods & {"GET", "POST"}:
            for payload in (JUNK if method == "POST" else [None]):
                r = c.post(path, data=payload) if method == "POST" else c.get(path)
                if r.status_code >= 500:
                    failures.append((method, path, r.status_code))
    assert not failures, failures


@pytest.mark.parametrize("who", ["admin", "doctor", "patient"])
def test_no_500_with_real_ids_and_junk_bodies(world, who):
    """Same sweep, but path ids point at real records (any collection) so the views get past the 'not found' guard."""
    import re
    app, store = world["app"], world["store"]
    app.config["PROPAGATE_EXCEPTIONS"] = False
    data = store.read()
    pool = ["x"]
    for coll in ("patients", "tests", "drugs", "providers", "provider_profiles", "users", "invoices", "orders", "appointments",
                 "access_grants", "pharmacy_requests", "message_threads", "payment_sessions", "samples", "notifications"):
        pool += [r["id"] for r in data.get(coll, [])[:1] if "id" in r]
    c = _login(app, world["alice_u"] if who == "patient" else who)
    failures = set()
    for rule in app.url_map.iter_rules():
        if "POST" not in rule.methods or rule.endpoint == "static" or any(rule.rule.startswith(p) for p in SKIP):
            continue
        if not rule.arguments - {"slug"}:
            continue
        for rid in pool:
            path = re.sub(r"<[^>]+>", rid, rule.rule)
            for payload in JUNK:
                if c.post(path, data=payload).status_code >= 500:
                    failures.add((rule.rule, rid[:8]))
    assert not failures, sorted(failures)
