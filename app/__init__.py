from datetime import UTC, datetime
from pathlib import Path

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from sqlalchemy import event

db = SQLAlchemy()
csrf = CSRFProtect()


def configure_connection(connection, record):
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA secure_delete = ON")
    connection.execute("PRAGMA busy_timeout = 15000")


def create_app(config=None, *, development=False, faucet=False, migrate=False, backup=None):
    """Build the shop without starting a scheduler or contacting payment nodes."""
    from . import models, settings
    from .currency.common import display
    from .currency.registry import CURRENCIES
    from .migrations import backup_database, upgrade, verify
    from .routes import register
    from .security import secure_app
    from .utils import markup

    app = Flask(__name__, static_url_path="/static")
    settings.configure(app, config or {}, development, faucet)
    app.static_folder = str(
        Path(app.root_path) / "templates" / app.config["TEMPLATE_NAME"] / "static"
    )
    path = app.config.get("DATABASE_PATH")
    if path:
        if backup is not None:
            backup_database(path, backup)
        if migrate or development or app.testing:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not path.exists():
                path.touch(mode=0o600)
        elif not path.is_file():
            raise RuntimeError("Initialize the shop with 'python config.py migrate'.")
    db.init_app(app)
    with app.app_context():
        event.listen(db.engine, "connect", configure_connection)
        if migrate or development or app.testing:
            upgrade(db.engine, app.config)
            if migrate and path and path.stat().st_mode & 0o077:
                path.chmod(0o600)
        else:
            verify(db.engine, app.config)

    secure_app(app)
    csrf.init_app(app)
    register(app)
    app.jinja_env.filters.update(
        markup=markup,
        money=lambda units, code: display(units, CURRENCIES[code].decimals),
        price=lambda number: format(number, "f"),
        utc=lambda timestamp: datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M UTC"),
    )
    app.jinja_env.globals.update(statuses=models.Status)
    return app
