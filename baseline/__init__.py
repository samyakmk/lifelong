import os
import secrets
import sqlite3
import tempfile
from datetime import timedelta
from pathlib import Path

from flask import Flask, abort, redirect, request, url_for

from . import db
from .google_staff import StaffGoogleClient
from .openai_chat import DEFAULT_CHAT_MODEL

DEFAULT_INSTANCE = Path(__file__).resolve().parent.parent / "instance"


def instance_directory():
    configured = os.environ.get("LIFELONG_INSTANCE_DIR") or os.environ.get("BASELINE_INSTANCE_DIR")
    return Path(configured or DEFAULT_INSTANCE).resolve()


def session_key(directory):
    path = directory / ".session-key"
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
            temporary.write(secrets.token_bytes(32))
        draft = Path(temporary.name)
        try:
            os.link(draft, path)
        except FileExistsError:
            # Another process initialized this instance first.
            pass
        finally:
            draft.unlink()
    return path.read_bytes()


def create_app(instance_path=None, *, chat_api_key=None, staff_google_settings=None):
    deployment = os.environ.get("LIFELONG_DEPLOYMENT", "local")
    if deployment not in {"local", "member", "staff"}:
        raise RuntimeError("LIFELONG_DEPLOYMENT must be local, member, or staff.")
    if deployment == "local" and os.environ.get("K_SERVICE"):
        raise RuntimeError("Cloud Run requires LIFELONG_DEPLOYMENT=member or staff.")

    directory = Path(instance_path or instance_directory()).resolve()
    app = Flask(__name__, instance_path=str(directory), static_folder=None)
    app.config.from_mapping(
        DEPLOYMENT=deployment,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
        MAX_CONTENT_LENGTH=16 * 1024,
        CHATGPT_API_KEY=os.environ.get("CHATGPT_API_KEY") if deployment == "member" else chat_api_key,
        CHAT_MODEL=os.environ.get("LIFELONG_CHAT_MODEL") or DEFAULT_CHAT_MODEL,
    )
    if deployment == "local":
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        app.config.from_mapping(
            DATABASE=directory / "baseline.sqlite3",
            SECRET_KEY=session_key(directory),
            SESSION_COOKIE_NAME="baseline_member",
            TRUSTED_HOSTS=["127.0.0.1", "localhost", "[::1]"],
        )
        database_error = sqlite3.Error
    else:
        from psycopg import Error

        from .postgres import settings_from_env

        secret = os.environ.get("FLASK_SECRET_KEY", "")
        hosts = os.environ.get("LIFELONG_TRUSTED_HOSTS", "").split()
        if len(secret.encode()) < 32 or not hosts:
            raise RuntimeError("Set FLASK_SECRET_KEY (32 bytes or more) and LIFELONG_TRUSTED_HOSTS.")
        app.config.from_mapping(
            POSTGRES=settings_from_env(),
            SECRET_KEY=secret,
            SESSION_COOKIE_NAME=f"__Host-lifelong-{deployment}",
            SESSION_COOKIE_SECURE=True,
            TRUSTED_HOSTS=hosts,
        )
        if deployment == "staff":
            app.before_request(staff_site_routes)
        database_error = Error

    from .web import web
    from .web.staff import staff
    from .api import api
    from .schedule import visit_time

    app.register_blueprint(web)
    if deployment != "member":
        settings = {**(staff_google_settings or {}), **os.environ}
        app.config["STAFF_GOOGLE"] = StaffGoogleClient.from_settings(settings)
        app.register_blueprint(staff)
    if deployment != "staff":
        app.register_blueprint(api)
    app.add_template_filter(visit_time, "visit_time")
    app.teardown_appcontext(db.close_db)

    @app.get("/readyz")
    def ready():
        try:
            db.get_db().execute("SELECT order_id FROM lab_imports LIMIT 0")
        except database_error as error:
            app.logger.warning("Database readiness check failed (%s)", type(error).__name__)
            return {"status": "unavailable"}, 503, {"Cache-Control": "no-store"}
        return {"status": "ready"}, 200, {"Cache-Control": "no-store"}

    if deployment == "local":
        with app.app_context():
            db.initialize_sqlite()
    return app


def staff_site_routes():
    if request.endpoint == "web.landing":
        return redirect(url_for("staff.index"), code=303)
    if request.blueprint != "staff" and request.endpoint not in {"web.static", "ready"}:
        abort(404)
