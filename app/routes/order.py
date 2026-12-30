"""Signed checkout offers, stock reservations and read-only payment receipts."""

import secrets
import time

from flask import Blueprint, abort, current_app, redirect, request, session, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

from app import db
from app.crypto import protect, wallet_backup
from app.currency.registry import CURRENCIES
from app.fiat import cached_rates, quote
from app.models import Orders, Status
from app.security import reserve_attempt, throttled, wait_seconds

from . import page
from .item import active_item

order_blueprint = Blueprint("order", __name__)


def _signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="allium-checkout-v1")


def _offer(item, amount, prices):
    return _signer().dumps(
        {
            "item": item.id,
            "amount": amount,
            "revision": item.revision,
            "prices": prices,
            "networks": {coin: current_app.config[coin + "_NETWORK"] for coin in prices},
            "checkout": session.setdefault("checkout", secrets.token_urlsafe(24)),
            "receipt": secrets.token_urlsafe(32),
        }
    )


def _validate_offer(item_id, amount):
    try:
        offer = _signer().loads(
            request.form.get("quote", ""), max_age=current_app.config["QUOTE_SECONDS"]
        )
    except BadData:
        abort(400, "Invalid or expired offer. Reload the order page.")
    if (
        offer["item"] != item_id
        or offer["amount"] != amount
        or offer["checkout"] != session.get("checkout")
    ):
        abort(400, "This offer belongs to a different checkout.")
    return offer


def _receipt_redirect(receipt):
    return redirect(url_for("order.done_order", wallet=receipt), code=303)


@order_blueprint.get("/order/w/<wallet>/")
def done_order(wallet):
    order = db.session.scalar(db.select(Orders).where(Orders.receipt == wallet))
    if order is None:
        # Keep old payment links working without exposing new orders by public address.
        order = db.session.scalar(
            db.select(Orders).where(
                Orders.public_wallet == wallet, Orders.legacy_status.is_not(None)
            )
        )
    if order is None:
        abort(404)
    outstanding = max(0, order.price_atomic - order.total_received)
    link = None
    legacy_review = order.legacy_status is not None and order.checked_at is None
    if not legacy_review and outstanding and order.status in (Status.placed, Status.partially_paid):
        link = CURRENCIES[order.currency].uri(order.public_wallet, outstanding)
    return page(
        "payment",
        order=order,
        outstanding=outstanding,
        link=link,
        legacy_review=legacy_review,
        rates=cached_rates(),
    )


@order_blueprint.route("/order/<int:item_id>/<int:amount>/", methods=["GET", "POST"])
def order(item_id, amount):
    if not 1 <= amount <= 2**31 - 1:
        abort(400, "Invalid quantity.")
    if request.method == "POST":
        return _place_order(item_id, amount)
    item = active_item(item_id)
    if not item.available(amount):
        abort(409, "Insufficient stock.")
    # A ticker refresh can commit its own transaction and expire the product
    # object. Never sign an old price with a newly edited revision.
    revision = item.revision
    prices = quote(item, amount)
    if item.revision != revision or not item.available(amount):
        abort(409, "Stock or price changed. Reload the item.")
    return page(
        "order",
        item=item,
        amount=amount,
        prices=prices,
        rates=cached_rates(),
        offer=_offer(item, amount, prices) if prices else None,
    ), 200 if prices else 503


def _place_order(item_id, amount):
    cfg = current_app.config
    offer = _validate_offer(item_id, amount)
    currency = request.form.get("currency")
    contact = request.form.get("contact", "").strip()
    address = request.form.get("address", "").strip()
    if currency not in offer["prices"] or currency not in cfg["PAYMENT_CURRENCIES"]:
        abort(400, "Select a quoted payment currency.")
    if not 1 <= len(contact) <= 256 or not 1 <= len(address) <= 4096:
        abort(400, "Provide valid delivery and contact details.")
    receipt = offer["receipt"]
    if db.session.scalar(db.select(Orders.id).filter_by(receipt=receipt)) is not None:
        return _receipt_redirect(receipt)
    network = cfg[currency + "_NETWORK"]
    if offer.get("networks", {}).get(currency) != network:
        abort(409, "Payment network changed. Reload the order page.")
    for key, limit in (
        ("checkout:" + offer["checkout"], cfg["CHECKOUT_ATTEMPTS"]),
        ("checkout:total", cfg["CHECKOUT_TOTAL"]),
    ):
        if not reserve_attempt(key, cfg["CHECKOUT_WINDOW"], limit):
            throttled(wait_seconds(key), "Too many orders. Try again shortly.")

    wallet = CURRENCIES[currency].generate(network)
    created = int(time.time())
    backup = wallet_backup(cfg["OWNER_PUBLIC_KEY"], currency, network, wallet, created)
    details = protect(
        cfg["DATA_KEY"],
        wallet.address,
        {
            "address": address,
            "contact_info": contact,
            "view_key": wallet.view_key,
        },
    )
    # Serialize writers before checking a retry, availability or the price
    # revision. Reserve and issue in the same short transaction.
    db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    if db.session.scalar(db.select(Orders.id).filter_by(receipt=receipt)) is not None:
        db.session.rollback()
        return _receipt_redirect(receipt)
    item = active_item(item_id)
    if item.revision != offer["revision"] or not item.available(amount):
        abort(409, "Stock or price changed. Reload the item.")
    limited = item.amount != -1
    if limited:
        item.amount -= amount
    db.session.add(
        Orders(
            receipt=receipt,
            item_id=item_id,
            quantity=amount,
            reserved=limited,
            ordered_name=f"({item.name})x{amount}",
            date=created,
            currency=currency,
            network=network,
            public_wallet=wallet.address,
            sealed_wallet=backup,
            details=details,
            price_atomic=offer["prices"][currency],
            required_confirmations=cfg[currency + "_CONFIRMATIONS"],
        )
    )
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, "Order could not be reserved. Reload the order page.")
    return _receipt_redirect(receipt)
