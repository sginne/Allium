"""Parse the shipped defaults and a private, literal-only site override."""

import ast
import os
import re
import secrets
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from nacl.public import PublicKey, SealedBox
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.crypto import owner_keys
from app.currency.registry import CURRENCIES
from app.utils.http_module import validate_url

ROOT = Path(__file__).resolve().parents[1]
DEV_DIR = ROOT / "instance" / "development"


def site_file():
    return Path(os.environ.get("ALLIUM_CONFIG", ROOT / "instance" / "production.cfg")).resolve()


def read_settings(path):
    settings = {}
    for statement in ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body:
        if (
            not isinstance(statement, ast.Assign)
            or len(statement.targets) != 1
            or not isinstance(statement.targets[0], ast.Name)
        ):
            raise ValueError(f"{path.name} must contain literal settings only.")
        settings[statement.targets[0].id] = ast.literal_eval(statement.value)
    return settings


def write_private(path, text):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with open(
        path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)
    ) as output:
        output.write(text)


def serialize(values):
    return "".join(f"{key} = {value!r}\n" for key, value in values.items())


def validate_owner(public_key):
    try:
        if not re.fullmatch(r"[a-f0-9]{64}", public_key):
            raise ValueError
        # Fail setup on an invalid/small-order key before accepting orders.
        SealedBox(PublicKey(bytes.fromhex(public_key))).encrypt(b"Allium")
    except (ValueError, TypeError, RuntimeError):
        raise ValueError("Invalid owner public key. Use the generated .pub file.") from None


def validate_hosts(hosts):
    if not isinstance(hosts, (list, tuple)) or not hosts:
        raise ValueError("Configure explicit TRUSTED_HOSTS.")
    for name in hosts:
        if (
            not isinstance(name, str)
            or len(name) > 253
            or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in name.split(".")
            )
        ):
            raise ValueError("Each trusted hostname must be exact, without a scheme, port or path.")


def make_secrets(public_key):
    validate_owner(public_key)
    return {
        "SECRET_KEY": secrets.token_hex(32),
        "DATA_KEY": secrets.token_hex(32),
        "OWNER_PUBLIC_KEY": public_key,
    }


def development_settings(faucet=False):
    directory = DEV_DIR / "faucet" if faucet else DEV_DIR
    settings = directory / "dev.cfg"
    database = directory / "development.db"
    if not settings.is_file():
        if database.exists():
            raise RuntimeError("Restore the development config before opening this database.")
        private, public = owner_keys()
        write_private(directory / "dev-owner.key", private + "\n")
        write_private(settings, serialize(make_secrets(public)))
    # Public test services are strictly opt-in and receive test data only.
    endpoints = (
        {
            "BTC_BACKEND": "esplora",
            "BTC_ESPLORA_URL": "https://mempool.space/signet/api",
            "XMR_DAEMON_URL": "https://stagenet.xmr.kernal.eu:38089",
            "BTC_RPC_URL": "http://127.0.0.1:38332",
            "API_SPACING": 2,
            "NODE_TIMEOUT": 300,
        }
        if faucet
        else {
            "BTC_BACKEND": "core",
            "BTC_RPC_URL": "http://127.0.0.1:18443",
            "XMR_DAEMON_URL": "http://127.0.0.1:38081",
        }
    )
    return {
        **endpoints,
        **read_settings(settings),
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database}",
        "HOST": "127.0.0.1",
        "TRUSTED_HOSTS": ["localhost", "127.0.0.1", "[::1]"],
        "BTC_NETWORK": "signet" if faucet else "regtest",
        "XMR_NETWORK": "stage",
        "TICKER_URL": "",
        "EUR_RATES": {"BTC": "50000", "XMR": "200"},
    }


def configure(app, overrides, development, faucet=False):
    defaults = read_settings(ROOT / "allium.cfg")
    if faucet and not development:
        raise ValueError("The faucet profile requires local development mode.")
    if development:
        defaults.update(development_settings(faucet))
    elif not overrides.get("TESTING"):
        path = site_file()
        if not path.is_file():
            raise RuntimeError("Run 'python config.py init' or use 'python run.py --dev' locally.")
        if path.stat().st_mode & 0o077:
            raise RuntimeError("Private configuration must have permissions 0600.")
        defaults.update(read_settings(path))
    app.config.update(defaults)
    app.config.update(overrides)
    cfg = app.config
    cfg.update(
        DEVELOPMENT=development,
        FAUCET=faucet,
        TESTING=overrides.get("TESTING", False),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"timeout": 15}, "hide_parameters": True},
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=not development,
        SESSION_COOKIE_NAME="allium_session",
        SESSION_COOKIE_DOMAIN=None,
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=timedelta(seconds=cfg["SESSION_SECONDS"]),
        WTF_CSRF_SSL_STRICT=False,
        WTF_CSRF_TIME_LIMIT=3600,
        MAX_CONTENT_LENGTH=6 * 1024 * 1024,
        MAX_FORM_MEMORY_SIZE=6 * 1024 * 1024,
        MAX_FORM_PARTS=32,
    )
    if not cfg["TESTING"]:
        cfg["WTF_CSRF_ENABLED"] = True
        cfg["WTF_CSRF_CHECK_DEFAULT"] = True
        cfg["DEBUG"] = False
    if not development:
        if not re.fullmatch(
            r"scrypt:[0-9]+:[0-9]+:[0-9]+\$[a-zA-Z0-9]+\$[0-9a-f]{128}",
            cfg.get("ADMIN_PASSWORD_HASH", ""),
        ):
            raise ValueError("Configure an administrator password with config.py.")
        validate_hosts(cfg.get("TRUSTED_HOSTS"))
    for name in ("SECRET_KEY", "DATA_KEY", "OWNER_PUBLIC_KEY"):
        if not re.fullmatch(r"[0-9a-f]{64}", cfg.get(name) or ""):
            raise ValueError(f"Configure a stable {name}.")
    if len({cfg["SECRET_KEY"], cfg["DATA_KEY"], cfg["OWNER_PUBLIC_KEY"]}) != 3:
        raise ValueError("Session, encryption and owner keys must be distinct.")
    validate_owner(cfg["OWNER_PUBLIC_KEY"])
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", cfg["TEMPLATE_NAME"]):
        raise ValueError("Invalid template directory.")
    if type(cfg["PORT"]) is not int or not 1 <= cfg["PORT"] <= 65535:
        raise ValueError("Invalid TCP port.")
    for name in (
        "QUOTE_SECONDS",
        "BTC_CONFIRMATIONS",
        "XMR_CONFIRMATIONS",
        "API_SPACING",
        "CHECK_COOLDOWN",
        "BATCH_COOLDOWN",
        "CHECK_SPACING",
        "API_BACKOFF",
        "SESSION_SECONDS",
        "LOGIN_WINDOW",
        "LOGIN_ATTEMPTS",
        "HTTP_TIMEOUT",
        "NODE_TIMEOUT",
        "RATE_TTL",
        "CHECKOUT_WINDOW",
        "CHECKOUT_ATTEMPTS",
        "CHECKOUT_TOTAL",
    ):
        if type(cfg[name]) is not int or cfg[name] < 1:
            raise ValueError(f"{name} must be a positive integer.")
    enabled = cfg["PAYMENT_CURRENCIES"]
    if (
        not isinstance(enabled, (list, tuple))
        or not enabled
        or set(enabled) - CURRENCIES.keys()
        or len(enabled) != len(set(enabled))
    ):
        raise ValueError("Invalid PAYMENT_CURRENCIES.")
    from app.fiat import rate_value

    if not isinstance(cfg["EUR_RATES"], dict) or set(cfg["EUR_RATES"]) - CURRENCIES.keys():
        raise ValueError("Invalid EUR_RATES.")
    for rate in cfg["EUR_RATES"].values():
        try:
            rate_value(rate)
        except (ValueError, ArithmeticError):
            raise ValueError("Invalid EUR_RATES value.") from None
    if cfg["BTC_NETWORK"] not in {"main", "test", "signet", "regtest"} or cfg[
        "XMR_NETWORK"
    ] not in {"main", "test", "stage", "regtest"}:
        raise ValueError("Invalid payment network.")
    if development and (
        cfg["BTC_NETWORK"] != ("signet" if faucet else "regtest") or cfg["XMR_NETWORK"] != "stage"
    ):
        raise ValueError("Development requires isolated test networks.")
    if cfg["BTC_BACKEND"] not in {"core", "esplora"}:
        raise ValueError("Unknown BTC_BACKEND.")
    if cfg["SOCKS_PROXY"] and urlsplit(cfg["SOCKS_PROXY"]).scheme != "socks5h":
        raise ValueError("Use a socks5h:// proxy for remote DNS.")
    validate_url(cfg["BTC_RPC_URL"], local=True)
    validate_url(cfg["XMR_DAEMON_URL"], local=not faucet)
    node = urlsplit(cfg["XMR_DAEMON_URL"])
    if node.path not in ("", "/") or node.query or not node.port:
        raise ValueError("Specify a Monero daemon origin with an explicit port.")
    if cfg["BTC_BACKEND"] == "esplora":
        validate_url(cfg["BTC_ESPLORA_URL"], proxy=cfg["SOCKS_PROXY"])
    if cfg["TICKER_URL"]:
        validate_url(cfg["TICKER_URL"], proxy=cfg["SOCKS_PROXY"])
    url = make_url(cfg["SQLALCHEMY_DATABASE_URI"])
    if url.drivername != "sqlite" or not url.database or url.query:
        raise ValueError("Use a local SQLite database.")
    if url.database == ":memory:":
        if not app.testing:
            raise ValueError("Production requires a persistent database.")
    else:
        # Flask-SQLAlchemy 2.x resolved the original db/data.db under app/.
        database = (Path(app.root_path) / url.database).resolve()
        cfg["SQLALCHEMY_DATABASE_URI"] = str(url.set(database=str(database)))
        cfg["DATABASE_PATH"] = database
        # File-backed SQLite should release its descriptors at the end of
        # each request and between manual scans, including during upgrades.
        cfg["SQLALCHEMY_ENGINE_OPTIONS"]["poolclass"] = NullPool
