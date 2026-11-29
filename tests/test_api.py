import pytest
from fastapi.testclient import TestClient

from conftest import HOST, make_env
from incident_engine.main import create_app

TOKEN = "t" * 24
BEARER = {"Authorization": f"Bearer {TOKEN}"}
AUTH = ("admin", "pw-12345678")
CSRF = {"X-Requested-With": "autohealops"}


@pytest.fixture
def client(tmp_path):
    e = make_env(tmp_path)
    app = create_app(e.settings, e.engine)
    with TestClient(app) as c:
        c.env = e  # type: ignore[attr-defined]
        yield c


def event(**kw):
    body = {"host": HOST, "service": "AutoHeal HTTP Health", "state": "CRITICAL", "state_type": "HARD", "attempt": 3}
    body.update(kw)
    return body


# ----------------------------------------------------------------------------- authentication
def test_healthz_is_public(client):
    assert client.get("/healthz").json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/", "/api/config", "/api/incidents", "/api/metrics", "/api/services",
                                  "/api/audit", "/api/availability", "/api/incidents/1"])
def test_read_endpoints_require_basic_auth(client, path):
    r = client.get(path)
    assert r.status_code == 401 and "Basic" in r.headers["www-authenticate"]
    assert client.get(path, auth=("admin", "wrong")).status_code == 401
    assert client.get(path, headers=BEARER).status_code == 401, "the event token must not grant dashboard access"


def test_events_require_the_bearer_token(client):
    assert client.post("/api/events", json=event()).status_code == 401
    assert client.post("/api/events", json=event(), headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post("/api/events", json=event(), auth=AUTH).status_code == 401, "dashboard password is not an event token"
    assert client.post("/api/events", json=event(state="OK"), headers=BEARER).status_code == 202


def test_no_public_api_docs(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


# ----------------------------------------------------------------------------- input validation
@pytest.mark.parametrize("override", [
    {"host": "x; rm -rf /"}, {"service": "$(id)"}, {"state": "BOOM"}, {"state_type": "MAYBE"},
    {"attempt": -1}, {"output": "z" * 501}, {"source": "Bad Source!"},
])
def test_invalid_events_are_rejected(client, override):
    assert client.post("/api/events", json=event(**override), headers=BEARER).status_code == 422
    assert client.env.calls == []


# ----------------------------------------------------------------------------- end to end through the API
def test_event_to_recovery_visible_through_the_api(client):
    e = client.env
    e.cluster.stop_nginx()
    r = client.post("/api/events", json=event(output="HTTP CRITICAL: connection refused"), headers=BEARER)
    assert r.status_code == 202 and r.json()["decision"] == "remediating"
    assert e.engine.wait_idle(15)

    inc = client.get("/api/incidents", auth=AUTH).json()["incidents"]
    assert len(inc) == 1 and inc[0]["status"] == "recovered"
    detail = client.get(f"/api/incidents/{inc[0]['id']}", auth=AUTH).json()
    assert [a["action"] for a in detail["timeline"]][-1] == "recovered"
    assert detail["attempts"][0]["outcome"] == "success"

    m = client.get("/api/metrics", auth=AUTH).json()
    assert m["recovery"]["success_rate_percent"] == 100.0 and m["incidents"]["total"] == 1
    svc = client.get("/api/services", auth=AUTH).json()["services"]
    assert svc[0]["service"] == "AutoHeal HTTP Health"
    assert client.get("/api/incidents/9999", auth=AUTH).status_code == 404
    assert client.get("/api/incidents?status=bogus", auth=AUTH).status_code == 422


def test_dashboard_page_is_served_after_login(client):
    r = client.get("/", auth=AUTH)
    assert r.status_code == 200 and "AutoHealOps" in r.text
    assert client.get("/static/app.js").status_code == 200


# ----------------------------------------------------------------------------- operator actions + CSRF
def test_operator_actions_need_the_csrf_header(tmp_path):
    from dataclasses import replace
    e = make_env(tmp_path, manual_approval_groups=frozenset({"nginx"}))
    with TestClient(create_app(e.settings, e.engine)) as c:
        e.cluster.stop_nginx()
        iid = c.post("/api/events", json=event(), headers=BEARER).json()["incident_id"]
        assert c.post(f"/api/incidents/{iid}/approve", auth=AUTH).status_code == 403          # no CSRF header
        assert c.post(f"/api/incidents/{iid}/approve", headers=CSRF).status_code == 401       # no credentials
        assert c.post(f"/api/incidents/{iid}/approve", auth=AUTH, headers=CSRF).status_code == 202
        assert e.engine.wait_idle(15)
        assert e.store.get_incident(iid)["status"] == "recovered"
        assert c.post(f"/api/incidents/{iid}/approve", auth=AUTH, headers=CSRF).status_code == 409
        # scripts may use the bearer token instead
        e.cluster.stop_nginx()
        iid2 = c.post("/api/events", json=event(), headers=BEARER).json()["incident_id"]
        assert c.post(f"/api/incidents/{iid2}/reject", headers=BEARER).status_code == 200


def test_test_mode_endpoints(client, tmp_path):
    assert client.post("/api/test/inject", json={"host": HOST, "scenario": "nginx_stop"}, auth=AUTH).status_code == 403
    r = client.post("/api/test/inject", json={"host": HOST, "scenario": "nginx_stop"}, auth=AUTH, headers=CSRF)
    assert r.status_code == 202
    assert client.env.engine.wait_idle(10) and not client.env.cluster.http_ok()
    assert client.post("/api/test/inject", json={"host": HOST, "scenario": "format_disk"},
                       auth=AUTH, headers=CSRF).status_code == 422
    assert client.post("/api/test/inject", json={"host": "other", "scenario": "nginx_stop"},
                       auth=AUTH, headers=CSRF).status_code == 422
    assert client.post("/api/test/injections", json={"host": HOST, "scenario": "nginx_break"},
                       headers=BEARER).status_code == 202

    e2 = make_env(tmp_path / "off", test_mode=False) if (tmp_path / "off").mkdir() is None else None
    with TestClient(create_app(e2.settings, e2.engine)) as c2:
        assert c2.post("/api/test/inject", json={"host": HOST, "scenario": "nginx_stop"},
                       auth=AUTH, headers=CSRF).status_code == 403


def test_app_refuses_to_start_without_secrets(tmp_path):
    from incident_engine.config import Settings
    with pytest.raises(RuntimeError):
        create_app(Settings(db_path=str(tmp_path / "x.db"), executor="simulated"))
