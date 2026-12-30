import math
import time

from flask import Blueprint, Response, abort, current_app, flash, redirect, request, url_for
from sqlalchemy import select

from app import db
from app.crypto import reveal
from app.currency.registry import CURRENCIES
from app.models import CheckRun, Item, Orders, Status
from app.security import admin_required, authenticated, login, wait_seconds
from app.security import logout as end_session
from app.utils.order_processing import exclusive, interrupted, start_check

from . import page

admin_blueprint = Blueprint("admin", __name__)


def dashboard():
    return redirect(url_for("admin.admin"), code=303)


def check_status():
    """Render one snapshot. Refreshing this page never schedules any checks."""
    run = db.session.get(CheckRun, 1)
    stopped = interrupted(run)
    now = time.time()
    backoff = {code: wait_seconds("backoff:" + code) for code in CURRENCIES}

    def cooldown(order):
        order_wait = (order.attempted_at or 0) + current_app.config["CHECK_COOLDOWN"] - now
        return math.ceil(max(order_wait, backoff[order.currency]))

    return {
        "run": run,
        "interrupted": stopped,
        "checking": bool(run.started and not run.finished and not stopped),
        "batch_wait": max(
            0, math.ceil((run.last_batch or 0) + current_app.config["BATCH_COOLDOWN"] - now)
        ),
        "cooldown": cooldown,
    }


@admin_blueprint.route("/admin", methods=["GET", "POST"])
def admin():
    if not authenticated():
        if request.method == "POST":
            if login(request.form.get("master_key", "")):
                return dashboard()
            return page("admin-login", invalid=True), 401
        return page("admin-login")
    orders = db.paginate(select(Orders).order_by(Orders.id.desc()), per_page=30, max_per_page=30)
    return page("admin", active="admin-console", orders=orders, **check_status())


@admin_blueprint.post("/logout")
@admin_required
def logout():
    end_session()
    return dashboard()


@admin_blueprint.post("/admin/orders/check")
@admin_blueprint.post("/admin/orders/<int:order_id>/check")
@admin_required
def check(order_id=None):
    start_check(order_id)
    if order_id is not None and request.form.get("return_to") == "details":
        return redirect(url_for("admin.details", order_id=order_id), code=303)
    number = request.form.get("page", type=int)
    if number is not None and 1 < number <= 2**31 - 1:
        return redirect(url_for("admin.admin", page=number), code=303)
    return dashboard()


@admin_blueprint.get("/admin/orders/<int:order_id>")
@admin_required
def details(order_id):
    order = db.get_or_404(Orders, order_id)
    fields = reveal(current_app.config["DATA_KEY"], order.public_wallet, order.details)
    return page(
        "admin-order",
        active="admin-console",
        order=order,
        contact=fields["contact_info"],
        address=fields["address"],
        **check_status(),
    )


@admin_blueprint.post("/admin/orders/<int:order_id>/backup")
@admin_required
def backup(order_id):
    order = db.get_or_404(Orders, order_id)
    return Response(
        order.sealed_wallet,
        content_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="order-{order.id}.sealed"'},
    )


@admin_blueprint.post("/admin/orders/<int:order_id>/cancel")
@admin_required
def cancel(order_id):
    if request.form.get("confirm") != "cancel":
        abort(400, "Confirm the cancellation.")
    with exclusive():
        db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        order = db.get_or_404(Orders, order_id)
        if (
            order.status != Status.placed
            or order.total_received
            or order.check_error
            or not order.checked_at
            or order.checked_at < time.time() - 600
            or not order.attempted_at
            or order.attempted_at > order.checked_at
        ):
            abort(409, "Check the unpaid order before cancelling it.")
        if order.reserved:
            item = db.session.get(Item, order.item_id)
            if item.amount != -1:
                item.amount += order.quantity
            order.reserved = False
        order.status = Status.cancelled
        db.session.commit()
    flash("Order cancelled. Keep its recovery file for possible late payments.")
    return dashboard()
