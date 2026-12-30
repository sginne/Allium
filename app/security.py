"""Local administration, CSRF boundaries and shared SQLite throttles."""

import hmac
import math
import secrets
import time
from functools import wraps
from ipaddress import ip_address
from urllib.parse import urlsplit

from flask import abort, current_app, redirect, request, session, url_for
from flask.sessions import SecureCookieSessionInterface
from sqlalchemy import case, delete
from sqlalchemy.dialects.sqlite import insert
from werkzeug.exceptions import SecurityError, TooManyRequests
from werkzeug.security import check_password_hash

from app import db
from app.models import AdminSession, Throttle


def onion_request():
    # Flask asks for cookie flags even while finalizing a rejected Host header.
    try:
        return request.host.partition(":")[0].lower().endswith(".onion")
    except SecurityError:
        return False


class ShopSessions(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        # A host-only cookie for an HTTP onion service must be usable without
        # switching the public HTTPS site's cookies to plaintext transport.
        return request.is_secure or (not app.config["DEVELOPMENT"] and not onion_request())


def secure_app(app):
    app.session_interface = ShopSessions()

    @app.before_request
    def check_origin():
        if app.config["DEVELOPMENT"]:
            try:
                local = ip_address(request.remote_addr).is_loopback
            except ValueError:
                local = False
            if not local or any(
                name.lower().startswith(("forwarded", "x-forwarded-", "x-real-ip", "via"))
                for name in request.headers.keys()
            ):
                abort(403)
        elif not request.is_secure and not onion_request():
            abort(400, "HTTPS required.")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("Origin")
            if origin and origin != request.host_url.rstrip("/"):
                abort(403)
            if request.referrer:
                try:
                    source = urlsplit(request.referrer)
                except ValueError:
                    abort(403)
                if (source.scheme, source.netloc) != (request.scheme, request.host):
                    abort(403)

    @app.after_request
    def secure_response(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; manifest-src 'self'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response


def reserve_attempt(key, duration, attempts=1):
    """Atomically consume a slot across all workers. No transaction during I/O."""
    now = time.time()
    expired = Throttle.until <= now
    stmt = insert(Throttle).values(key=key, until=now + duration, count=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=[Throttle.key],
        set_={
            "until": case((expired, now + duration), else_=Throttle.until),
            "count": case((expired, 1), else_=Throttle.count + 1),
        },
        where=expired | (Throttle.count < attempts),
    )
    accepted = db.session.execute(stmt).rowcount == 1
    if accepted:
        db.session.execute(delete(Throttle).where(expired))
    db.session.commit()
    return accepted


def delay(key, seconds):
    until = time.time() + seconds
    stmt = insert(Throttle).values(key=key, until=until, count=1)
    db.session.execute(
        stmt.on_conflict_do_update(
            index_elements=[Throttle.key],
            set_={"until": until, "count": 1},
            where=Throttle.until < until,
        )
    )
    db.session.commit()


def wait_seconds(key):
    slot = db.session.get(Throttle, key, populate_existing=True)
    return max(0, slot.until - time.time()) if slot else 0


def throttled(seconds, message):
    raise TooManyRequests(description=message, retry_after=max(1, math.ceil(seconds)))


def _digest(token):
    binding = current_app.config.get("ADMIN_PASSWORD_HASH", "local")
    return hmac.digest(binding.encode(), token.encode(), "sha256").hex()


def authenticated():
    token = session.get("admin")
    if not token:
        return False
    entry = db.session.get(AdminSession, _digest(token))
    return entry is not None and entry.expires > int(time.time())


def admin_required(view):
    @wraps(view)
    def protected(*args, **kwargs):
        if not authenticated():
            return redirect(url_for("admin.admin"), code=303)
        return view(*args, **kwargs)

    return protected


def login(password):
    config = current_app.config
    now = int(time.time())
    if not config["DEVELOPMENT"]:
        client = hmac.digest(
            config["SECRET_KEY"].encode(), (request.remote_addr or "").encode(), "sha256"
        )
        key = "login:" + client.hex()
        if not reserve_attempt(key, config["LOGIN_WINDOW"], config["LOGIN_ATTEMPTS"]):
            throttled(wait_seconds(key), "Too many sign-in attempts. Try again later.")
        if not 1 <= len(password) <= 512 or not check_password_hash(
            config["ADMIN_PASSWORD_HASH"], password
        ):
            return False
        db.session.execute(delete(Throttle).where(Throttle.key == key))
    token = secrets.token_urlsafe(32)
    db.session.execute(delete(AdminSession).where(AdminSession.expires <= now))
    db.session.add(AdminSession(digest=_digest(token), expires=now + config["SESSION_SECONDS"]))
    db.session.commit()
    session.clear()
    session.permanent = True
    session["admin"] = token
    return True


def logout():
    db.session.execute(delete(AdminSession).where(AdminSession.digest == _digest(session["admin"])))
    db.session.commit()
    session.clear()
