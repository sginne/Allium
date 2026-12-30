from flask import Blueprint, abort

from app import db
from app.fiat import cached_rates
from app.models import Item

from . import page

item_blueprint = Blueprint("item", __name__)


def active_item(item_id):
    if item_id > 2**63 - 1:
        abort(404)
    item = db.get_or_404(Item, item_id)
    if not item.active:
        abort(404)
    return item


@item_blueprint.get("/item/<int:item_id>/")
def item(item_id):
    return page("item", item=active_item(item_id), rates=cached_rates())
