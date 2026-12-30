from flask import Blueprint

from app import db
from app.fiat import cached_rates
from app.models import Item

from . import page

base_blueprint = Blueprint("base", __name__)


@base_blueprint.get("/")
def base():
    items = db.session.scalars(db.select(Item).filter_by(active=True).order_by(Item.id)).all()
    return page("base", items=items, rates=cached_rates())
