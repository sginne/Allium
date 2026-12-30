"""One explicit admin request starts one finite, serialized run. No scheduler."""

import fcntl
import os
import threading
import time
from contextlib import contextmanager

from flask import abort, current_app
from sqlalchemy import select

from app import db
from app.crypto import reveal
from app.currency.common import Invoice, PaymentError, RateLimited
from app.currency.registry import CURRENCIES
from app.models import UNPAID, CheckRun, Orders, Status
from app.security import delay, throttled, wait_seconds


def _try_acquire():
    # SQLite deployments share a local filesystem. Kernel locks survive worker
    # hand-offs, but are released automatically if the checking process crashes.
    path = current_app.config.get("DATABASE_PATH")
    if path:
        fd = os.open(str(path) + ".checks.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except OSError:
            os.close(fd)
            raise
        return lambda: os.close(fd)
    lock = current_app.extensions.setdefault("check_lock", threading.Lock())
    return lock.release if lock.acquire(blocking=False) else None


def _acquire():
    release = _try_acquire()
    if release is None:
        abort(409, "A payment check is already running.")
    return release


def interrupted(run):
    """A worker may have died after committing its progress. Never restart on GET."""
    if not run.started or run.finished:
        return False
    release = _try_acquire()
    if release is None:
        return False
    release()
    db.session.refresh(run)
    return not run.finished


@contextmanager
def exclusive():
    release = _acquire()
    try:
        yield
    finally:
        release()


def start_check(order_id=None):
    """Claim the run before returning to the browser. Snapshot the work once."""
    app = current_app._get_current_object()
    release = _acquire()
    try:
        now = time.time()
        run = db.session.get(CheckRun, 1)
        if order_id is None:
            if run.last_batch and now < run.last_batch + app.config["BATCH_COOLDOWN"]:
                throttled(
                    run.last_batch + app.config["BATCH_COOLDOWN"] - now,
                    "Wait before starting another batch.",
                )
            ids = list(
                db.session.scalars(
                    select(Orders.id)
                    .where(Orders.status.in_(UNPAID))
                    .order_by(Orders.attempted_at, Orders.id)
                )
            )
            run.last_batch = now
        else:
            order = db.get_or_404(Orders, order_id)
            remaining = _cooling_down(order, now)
            if remaining:
                throttled(remaining, "Order or provider is cooling down.")
            ids = [order_id]
        run.started, run.finished = int(now), None
        run.total = len(ids)
        run.completed = run.failed = run.skipped = 0
        run.message = "Checking payments."
        db.session.commit()
        worker = threading.Thread(
            target=_worker,
            args=(app, ids, order_id is None, release),
            daemon=True,
            name="allium-manual-check",
        )
        worker.start()
        return worker
    except BaseException:
        release()
        raise


def _worker(app, ids, batch, release):
    try:
        with app.app_context():
            try:
                for order_id in ids:
                    _check_one(order_id, batch=batch)
                _finish("Manual payment check complete.")
            except Exception:
                db.session.rollback()
                app.logger.error("Manual payment run interrupted. Check database availability.")
                _finish("Run interrupted. Start a new check when ready.")
    finally:
        release()


def _finish(message):
    run = db.session.get(CheckRun, 1)
    run.finished = int(time.time())
    run.message = message
    db.session.commit()


def _cooling_down(order, now):
    return max(
        (order.attempted_at or 0) + current_app.config["CHECK_COOLDOWN"] - now,
        wait_seconds("backoff:" + order.currency),
    )


def _pace(key, spacing):
    remaining = wait_seconds(key)
    if remaining:
        time.sleep(remaining)
    delay(key, spacing)


def _check_one(order_id, *, batch):
    config = current_app.config
    order = db.session.get(Orders, order_id)
    if (batch and order.status not in UNPAID) or _cooling_down(order, time.time()):
        db.session.get(CheckRun, 1).skipped += 1
        db.session.commit()
        return
    _pace("payment:start", config["CHECK_SPACING"])
    order.attempted_at = time.time()
    db.session.commit()
    # Do not keep SQLite locks during slow node calls.
    try:
        currency = order.currency
        if config[currency + "_NETWORK"] != order.network:
            raise PaymentError("Invoice network does not match the configured node.")
        adapter = CURRENCIES[currency]
        view = None
        if adapter.needs_view_key:
            view = reveal(config["DATA_KEY"], order.public_wallet, order.details)["view_key"]
        invoice = Invoice(
            currency,
            order.network,
            order.public_wallet,
            order.price_atomic,
            order.required_confirmations,
            order.date,
            view,
        )
        db.session.remove()
        receipt = adapter.check(
            invoice, config, lambda: _pace("requests:" + currency, config["API_SPACING"])
        )
        receipt.validate(invoice)
    except RateLimited as exc:
        delay("backoff:" + currency, max(exc.seconds, config["API_BACKOFF"]))
        _failure(order_id, str(exc))
    except PaymentError as exc:
        _failure(order_id, str(exc))
    except Exception as exc:
        # A malformed response must neither leak key material nor abort a batch.
        db.session.rollback()
        current_app.logger.warning("Order %d check failed (%s).", order_id, type(exc).__name__)
        _failure(order_id, "Invalid payment data. Review the node and try again.")
    else:
        _record(order_id, receipt)


def _failure(order_id, message):
    db.session.get(Orders, order_id).check_error = message
    db.session.get(CheckRun, 1).failed += 1
    db.session.commit()


def _record(order_id, receipt):
    # Re-read after the network round trip, serialized against cancellation.
    db.session.remove()
    db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    order = db.session.get(Orders, order_id)
    order.total_received = receipt.total
    order.confirmed_received = receipt.confirmed
    order.confirmations = receipt.confirmations
    order.n_tx = receipt.transactions
    order.final_balance = receipt.balance
    order.checked_at = time.time()
    order.check_error = None
    if order.status in (*UNPAID, Status.fully_paid):
        if receipt.confirmed >= order.price_atomic:
            order.status = Status.fully_paid
        elif receipt.total:
            order.status = Status.partially_paid
        else:
            order.status = Status.placed
    db.session.get(CheckRun, 1).completed += 1
    db.session.commit()
