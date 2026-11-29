"""FastAPI application: event intake, operations API and the dashboard.

Authentication
  POST /api/events            Bearer token (the Nagios handler)
  GET  /api/*  and  /         HTTP Basic (the dashboard user)
  POST operator actions       HTTP Basic + "X-Requested-With: autohealops" header (CSRF guard),
                              or the Bearer token (scripts)

Run:  uvicorn incident_engine.main:create_app --factory --host 127.0.0.1 --port 8000
Bind to 127.0.0.1 and reach it through an SSH tunnel; do not expose it publicly.
"""
from __future__ import annotations

import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

from . import metrics as metrics_mod
from . import models as m
from .config import Settings
from .engine import Engine
from .executor import AnsibleExecutor
from .health import HttpHealth
from .models import EventIn, InjectionIn
from .notifier import Notifier
from .policies import describe as describe_policies
from .store import Store

log = logging.getLogger("autohealops.api")
_basic = HTTPBasic(auto_error=False)
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "autohealops"


def _same(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode(), b.encode())


def build_engine(settings: Settings) -> Engine:
    store = Store(settings.db_path)
    notifier = Notifier(settings)
    if settings.executor == "simulated":
        from .simulation import SimulatedCluster, SimulatedExecutor, SimulatedHealth
        cluster = SimulatedCluster()
        engine = Engine(settings, store, SimulatedExecutor(cluster), SimulatedHealth(cluster), notifier)
        engine.cluster = cluster  # type: ignore[attr-defined]
        return engine
    return Engine(settings, store, AnsibleExecutor(settings), HttpHealth(settings), notifier)


def create_app(settings: Optional[Settings] = None, engine: Optional[Engine] = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.validate()
    engine = engine or build_engine(settings)
    store = engine.store

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        engine.start()
        yield
        engine.shutdown()

    app = FastAPI(title="AutoHealOps incident engine", version="1.0.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)  # no public API docs endpoint
    app.state.engine, app.state.settings = engine, settings

    # ----------------------------------------------------------------- auth dependencies
    def _bearer_ok(authorization: Optional[str]) -> bool:
        if not authorization or not authorization.lower().startswith("bearer "):
            return False
        return bool(settings.event_token) and _same(authorization[7:].strip(), settings.event_token)

    def _basic_ok(creds: Optional[HTTPBasicCredentials]) -> bool:
        if creds is None:
            return False
        ok_user = _same(creds.username, settings.dashboard_user)
        ok_pass = bool(settings.dashboard_password) and _same(creds.password, settings.dashboard_password)
        return ok_user and ok_pass

    def _unauthorized() -> HTTPException:
        return HTTPException(401, "authentication required", headers={"WWW-Authenticate": 'Basic realm="AutoHealOps"'})

    def viewer(creds: Optional[HTTPBasicCredentials] = Depends(_basic)) -> str:
        if settings.insecure_dev and not settings.dashboard_password:
            return "dev"
        if not _basic_ok(creds):
            raise _unauthorized()
        return creds.username  # type: ignore[union-attr]

    def operator(request: Request, creds: Optional[HTTPBasicCredentials] = Depends(_basic),
                 authorization: Optional[str] = Header(default=None)) -> str:
        if _bearer_ok(authorization):
            return "script"
        if settings.insecure_dev and not settings.dashboard_password:
            return "dev"
        if not _basic_ok(creds):
            raise _unauthorized()
        if request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            raise HTTPException(403, "missing CSRF header")
        return creds.username  # type: ignore[union-attr]

    def token_only(authorization: Optional[str] = Header(default=None)) -> str:
        if settings.insecure_dev and not settings.event_token:
            return "dev"
        if not _bearer_ok(authorization):
            raise HTTPException(401, "invalid token", headers={"WWW-Authenticate": "Bearer"})
        return "token"

    # ----------------------------------------------------------------- public
    @app.get("/healthz")
    def healthz() -> Dict[str, str]:
        return {"status": "ok"}

    # ----------------------------------------------------------------- intake (Nagios handler)
    @app.post("/api/events", status_code=202)
    def receive_event(ev: EventIn, _: str = Depends(token_only)) -> Dict[str, Any]:
        return engine.handle_event(ev)

    @app.post("/api/test/injections", status_code=202)
    def record_injection(body: InjectionIn, who: str = Depends(operator)) -> Dict[str, Any]:
        """Mark that a fault was injected deliberately (used by scripts/simulate_failure.sh)."""
        try:
            engine.record_injection(body.host, body.scenario, who)
        except PermissionError as exc:
            raise HTTPException(403, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        return {"recorded": True}

    # ----------------------------------------------------------------- read API
    @app.get("/api/config")
    def config(_: str = Depends(viewer)) -> Dict[str, Any]:
        return {
            "executor": settings.executor, "test_mode": settings.test_mode,
            "simulated": settings.executor == "simulated",
            "hosts": sorted(settings.hosts), "policies": describe_policies(),
            "limits": {"max_attempts": settings.max_attempts, "cooldown_s": settings.cooldown_s,
                       "flap_max_recoveries": settings.flap_max_recoveries, "flap_window_s": settings.flap_window_s},
            "now": time.time(),
        }

    @app.get("/api/services")
    def services(_: str = Depends(viewer)) -> Dict[str, Any]:
        return {"services": store.list_service_states(), "now": time.time()}

    @app.get("/api/incidents")
    def incidents(limit: int = Query(50, ge=1, le=500), status: Optional[str] = None,
                  include_test: bool = True, _: str = Depends(viewer)) -> Dict[str, Any]:
        statuses = [s for s in (status or "").split(",") if s] or None
        if statuses and not set(statuses) <= set(m.OPEN_STATUSES + m.TERMINAL_STATUSES):
            raise HTTPException(422, "unknown status")
        return {"incidents": store.list_incidents(limit, statuses, include_test=None if include_test else False)}

    @app.get("/api/incidents/{incident_id}")
    def incident(incident_id: int, _: str = Depends(viewer)) -> Dict[str, Any]:
        inc = store.get_incident(incident_id)
        if not inc:
            raise HTTPException(404, "incident not found")
        return {"incident": inc, "attempts": store.list_attempts(incident_id),
                "timeline": store.list_audit(limit=500, incident_id=incident_id)}

    @app.get("/api/metrics")
    def metrics(include_test: bool = True, window_hours: Optional[float] = Query(None, gt=0, le=24 * 365),
                _: str = Depends(viewer)) -> Dict[str, Any]:
        return metrics_mod.compute(store, include_test=None if include_test else False,
                                   window_s=window_hours * 3600 if window_hours else None)

    @app.get("/api/availability")
    def availability(minutes: int = Query(30, ge=1, le=1440), _: str = Depends(viewer)) -> Dict[str, Any]:
        since = time.time() - minutes * 60
        samples = store.health_samples(since, limit=2000)
        return {"samples": [{"ts": s["ts"], "ok": bool(s["ok"]), "host": s["host"]} for s in samples],
                "summary": store.health_summary(since)}

    @app.get("/api/audit")
    def audit(limit: int = Query(100, ge=1, le=500), _: str = Depends(viewer)) -> Dict[str, Any]:
        return {"audit": store.list_audit(limit)}

    # ----------------------------------------------------------------- operator actions
    @app.post("/api/incidents/{incident_id}/approve", status_code=202)
    def approve(incident_id: int, who: str = Depends(operator)) -> Dict[str, Any]:
        try:
            return engine.approve(incident_id, who)
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/incidents/{incident_id}/reject")
    def reject(incident_id: int, who: str = Depends(operator)) -> Dict[str, Any]:
        try:
            return engine.reject(incident_id, who)
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/test/inject", status_code=202)
    def inject(body: InjectionIn, who: str = Depends(operator)) -> Dict[str, Any]:
        try:
            return engine.inject(body.host, body.scenario, who)
        except PermissionError as exc:
            raise HTTPException(403, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    # ----------------------------------------------------------------- dashboard
    dash_dir = settings.dashboard_dir or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dashboard")
    if os.path.isdir(dash_dir):
        app.mount("/static", StaticFiles(directory=dash_dir), name="static")

        @app.get("/", include_in_schema=False)
        def index(_: str = Depends(viewer)) -> FileResponse:
            return FileResponse(os.path.join(dash_dir, "index.html"), headers={"Cache-Control": "no-store"})

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error")
        return JSONResponse({"detail": "internal error"}, status_code=500)

    return app
