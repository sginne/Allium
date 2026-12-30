import re
from decimal import Decimal

from flask import Blueprint, abort, redirect, request, url_for
from sqlalchemy import select

from app import db
from app.currency.common import atomic
from app.currency.registry import CURRENCIES
from app.models import Crypto_currency, Fiat_currency, Item
from app.security import admin_required

from . import page
from .item import active_item

admin_item_blueprint = Blueprint("admin_item", __name__)


def _text(name, maximum):
    value = request.form.get(name, "").strip()
    if len(value) > maximum:
        abort(400, f"Invalid {name}.")
    return value


def _price(name, decimals):
    value = _text(name, 40) or "0"
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        abort(400, "Enter a non-negative decimal price.")
    try:
        atomic(value, decimals)
    except ValueError:
        abort(400, "Price outside the supported range or precision.")
    return Decimal(value)


def _values():
    name = _text("name", 64)
    currency = request.form.get("currency")
    coin = request.form.get("coin", "BTC")
    if not name or currency not in {"1", "2"} or coin not in CURRENCIES:
        abort(400, "Select a valid name and pricing currency.")
    try:
        amount = int(_text("amount", 12))
        palette = [int(n) for n in re.split(r"[,\s]+", _text("amount_palette", 256))]
    except ValueError:
        abort(400, "Enter a quantity and a space-separated list of presets.")
    if not -1 <= amount <= 2**31 - 1 or any(n <= 0 or n > 2**31 - 1 for n in palette):
        abort(400, "Invalid quantity.")
    fiat = _price("price_fiat", 2)
    crypto = _price("price_crypto", CURRENCIES[coin].decimals)
    if not (fiat if currency == "1" else crypto):
        abort(400, "The selected price must be positive.")
    return dict(
        name=name,
        description=_text("description", 4096),
        short_description=_text("short_description", 256),
        pic_name=_text("pic_name", 64),
        amount=amount,
        amount_palette=" ".join(map(str, dict.fromkeys(palette))),
        price_fiat=fiat,
        price_crypto=crypto,
        fiat_crypto_main_flag="fiat" if currency == "1" else "crypto",
        price_fiat_id=db.session.scalar(select(Fiat_currency.id).filter_by(sign="€")),
        price_crypto_id=db.session.scalar(select(Crypto_currency.id).filter_by(sign=coin.lower())),
    )


def _save():
    db.session.commit()
    return redirect(url_for("admin_item.modify_item"), code=303)


@admin_item_blueprint.route("/admin_add", methods=["GET", "POST"])
@admin_required
def add_item():
    if request.method == "POST":
        db.session.add(Item(**_values()))
        return _save()
    return page("admin-add", active="add-good", item=None, coins=CURRENCIES)


@admin_item_blueprint.get("/admin_modify")
@admin_required
def modify_item():
    items = db.session.scalars(select(Item).filter_by(active=True).order_by(Item.id)).all()
    return page("admin-modify", active="modify-good", items=items)


@admin_item_blueprint.route("/admin_modify/modify/<int:item_id>", methods=["GET", "POST"])
@admin_required
def edit_item(item_id):
    if request.method == "POST":
        db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        item = active_item(item_id)
        if request.form.get("revision") != str(item.revision) or request.form.get(
            "original_amount"
        ) != str(item.amount):
            abort(409, "Stock or product information changed. Reload the form.")
        for field, value in _values().items():
            setattr(item, field, value)
        item.revision += 1
        return _save()
    return page(
        "admin-modify-item", active="modify-good", item=active_item(item_id), coins=CURRENCIES
    )


@admin_item_blueprint.post("/admin_modify/delete/<int:item_id>")
@admin_required
def delete_item(item_id):
    # Existing invoices and reservations keep their original product reference.
    active_item(item_id).active = False
    return _save()
