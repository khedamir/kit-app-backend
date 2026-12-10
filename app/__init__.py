from flask import Flask
from dotenv import load_dotenv
import os
from werkzeug.middleware.proxy_fix import ProxyFix
from . import models

from .extensions import db, migrate, jwt, cors
from .scheduler import init_scheduler

def create_app():
    # Resolve the project's .env independently of the process working directory.
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

    app = Flask(__name__)

    if os.getenv("TRUST_CADDY_PROXY") == "true":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    database_url = os.getenv("DATABASE_URL")
    if database_url and database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+psycopg2://", 1)
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["JWT_SECRET_KEY"] = os.getenv("JWT_SECRET_KEY", "dev-jwt-secret")
    app.config["UPLOAD_FOLDER"] = os.getenv(
        "UPLOAD_FOLDER",
        os.path.abspath(os.path.join(app.root_path, "..", "uploads")),
    )
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    max_upload_mb = int(os.getenv("MAX_UPLOAD_MB", "20"))
    app.config["MAX_CONTENT_LENGTH"] = max(1, max_upload_mb) * 1024 * 1024

    cors.init_app(
        app,
        resources={
            r"/*": {
                "origins": ["http://localhost:5173", "http://127.0.0.1:5173"],
                "methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                "allow_headers": ["Content-Type", "Authorization"],
            }
        },
    )

    db.init_app(app)
    migrate.init_app(app, db)
    jwt.init_app(app)

    from .api import api_bp
    app.register_blueprint(api_bp, url_prefix="/api/v1")

    # Планировщик фоновых задач (начисление баллов за оценки и финализация месяцев)
    if os.getenv("SCHEDULER_ENABLED", "true").lower() not in ("false", "0", "no"):
        init_scheduler(app)

    @app.cli.command("purge-expired-accounts")
    def purge_expired_accounts_command():
        """Permanently erase student accounts whose retention deadline passed."""
        import click
        from .services.account_lifecycle import purge_expired_students
        click.echo(f"Purged accounts: {purge_expired_students()}")

    @app.cli.command("sync-journal-profiles")
    def sync_journal_profiles_command():
        """Refresh personal data of active students from the college journal."""
        import click
        from .services.profile_sync import sync_student_profiles
        click.echo(f"Updated profiles: {sync_student_profiles()}")

    return app
