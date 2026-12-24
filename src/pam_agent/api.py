"""Local settings UI and a separate, narrowly scoped scheduler credential."""

import hmac
import os
import threading
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from .config import MAX_CONFIG, Config, Conflict, Schema, Settings
from .controller import Controller, journal, secret

STATIC = Path(__file__).with_name("static")


class Edit(Schema):
    config: Config
    revision: str


def create_app(settings: Settings) -> FastAPI:
    admin = secret("PAM_ADMIN_TOKEN")
    scheduler = os.getenv("PAM_SCHEDULER_TOKEN")
    if (
        len(admin) < 32
        or scheduler
        and (len(secret("PAM_SCHEDULER_TOKEN")) < 32 or admin == scheduler)
    ):
        raise ValueError("Use distinct random credentials of at least 32 characters")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    ticking = threading.Lock()

    @app.middleware("http")
    async def secure(request: Request, call_next):
        path = request.scope["path"]
        if path != "/" and not path.startswith("/static/"):
            expected = scheduler if path in {"/api/tick", "/api/maintain"} else admin
            supplied = request.headers.get("authorization", "")
            if not expected or not hmac.compare_digest(
                supplied.encode(), f"Bearer {expected}".encode()
            ):
                return JSONResponse({"detail": "Unauthorized"}, 401)
            if request.method == "POST":
                length = request.headers.get("content-length", "")
                if (
                    not length.isdecimal()
                    or len(length) > 7
                    or int(length) > MAX_CONFIG * 2
                    or request.headers.get("transfer-encoding")
                ):
                    return JSONResponse({"detail": "Expected a bounded request body"}, 413)
                if request.headers.get("content-type", "").split(";")[0] != "application/json":
                    return JSONResponse({"detail": "Expected JSON"}, 415)
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            }
        )
        return response

    @app.exception_handler(Conflict)
    async def conflict(request, error):
        return JSONResponse({"detail": "The configuration changed. Reload and try again."}, 409)

    @app.exception_handler(ValidationError)
    async def invalid(request, error):
        issue = error.errors(include_url=False, include_input=False, include_context=False)[0]
        location = " / ".join(map(str, issue["loc"]))
        return JSONResponse({"detail": f"Check {location or 'settings'} ({issue['type']})"}, 422)

    async def failure(request, error):
        return JSONResponse(
            {"detail": "Operation refused. Check policy, permissions and controller status."}, 400
        )

    for error in (RuntimeError, ValueError, OSError):
        app.add_exception_handler(error, failure)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/api/config")
    def read_settings():
        config, revision = settings.read()
        return {"config": config, "revision": revision}

    @app.post("/api/config")
    @app.post("/api/validate")
    async def edit_settings(request: Request):
        edit = Edit.model_validate_json(await request.body())
        config, revision = settings.update(
            edit.config, edit.revision, save=request.scope["path"] == "/api/config"
        )
        return {"config": config, "revision": revision}

    @app.get("/api/status")
    def status():
        state = journal(settings, settings.read()[0])
        return {"health": state.health(), "recent": state.recent()}

    @app.post("/api/maintain")
    def maintain():
        report = journal(settings, settings.read()[0]).maintain()
        report.pop("budget", None)
        return report

    @app.post("/api/tick")
    def tick():
        if not ticking.acquire(blocking=False):
            return JSONResponse({"detail": "Poll in progress"}, 409)
        try:
            with httpx.Client(trust_env=False) as http:
                from .coordination import tick as coordinate

                controller = Controller(settings, http)
                coordinate(controller)
                return controller.tick()
        finally:
            ticking.release()

    return app
