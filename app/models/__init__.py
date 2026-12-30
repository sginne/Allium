"""Persistent store. All payment quantities are integers in native atomic units."""

import enum
from decimal import Decimal

from sqlalchemy.types import TypeDecorator

from app import db


class ExactPrice(TypeDecorator):
    """SQLite NUMERIC has floating affinity. Product prices round-trip as text."""

    impl = db.String(64)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return format(Decimal(str(value)), "f")

    def process_result_value(self, value, dialect):
        return Decimal(value)


class Status(enum.Enum):
    placed = "placed"
    partially_paid = "partially_paid"
    fully_paid = "fully_paid"
    acknowledged = "acknowledged"
    processed = "processed"
    archived = "archived"
    cancelled = "cancelled"


UNPAID = (Status.placed, Status.partially_paid)


class Fiat_currency(db.Model):
    __tablename__ = "fiat_currency"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(32), nullable=False)
    sign = db.Column(db.String(8), nullable=False)


class Crypto_currency(db.Model):
    __tablename__ = "crypto_currency"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(32), nullable=False)
    sign = db.Column(db.String(8), nullable=False)


class Item(db.Model):
    __tablename__ = "items"
    __table_args__ = (
        db.CheckConstraint("amount >= -1"),
        db.CheckConstraint("fiat_crypto_main_flag IN ('fiat','crypto')"),
    )

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False)
    description = db.Column(db.Text, default="", nullable=False)
    short_description = db.Column(db.Text, default="", nullable=False)
    amount_palette = db.Column(db.String(256), default="1 2 3 4 5", nullable=False)
    pic_name = db.Column(db.String(64), default="", nullable=False)
    amount = db.Column(db.Integer, default=0, nullable=False)
    price_fiat = db.Column(ExactPrice, nullable=False, default=0)
    price_fiat_id = db.Column(db.Integer, db.ForeignKey("fiat_currency.id"), nullable=False)
    price_fiat_relation = db.relationship(Fiat_currency, lazy="joined")
    price_crypto = db.Column(ExactPrice, nullable=False, default=0)
    price_crypto_id = db.Column(db.Integer, db.ForeignKey("crypto_currency.id"), nullable=False)
    price_crypto_relation = db.relationship(Crypto_currency, lazy="joined")
    fiat_crypto_main_flag = db.Column(db.String(6), default="fiat", nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)
    revision = db.Column(db.Integer, nullable=False, default=1)

    @property
    def coin(self):
        return self.price_crypto_relation.sign.upper()

    @property
    def quantities(self):
        return [n for n in map(int, self.amount_palette.split()) if self.available(n)]

    def available(self, quantity):
        return self.active and quantity > 0 and (self.amount == -1 or self.amount >= quantity)


class Picture(db.Model):
    __tablename__ = "pictures"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False, index=True)
    picture = db.Column(db.Text, nullable=False)


class Orders(db.Model):
    __tablename__ = "orders"
    __table_args__ = (
        db.CheckConstraint("quantity IS NULL OR quantity > 0"),
        db.CheckConstraint("price_atomic > 0 AND required_confirmations > 0"),
        db.CheckConstraint("total_received >= confirmed_received AND confirmed_received >= 0"),
        db.Index("orders_by_status", "status", "id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    receipt = db.Column(db.String(64), nullable=False, unique=True)
    item_id = db.Column(db.Integer, db.ForeignKey("items.id"))
    quantity = db.Column(db.Integer)
    reserved = db.Column(db.Boolean, nullable=False, default=False)
    ordered_name = db.Column(db.Text, nullable=False)
    date = db.Column(db.BigInteger, nullable=False)
    status = db.Column(db.Enum(Status, native_enum=False), nullable=False, default=Status.placed)
    legacy_status = db.Column(db.String(32))
    currency = db.Column(db.String(8), nullable=False)
    network = db.Column(db.String(12), nullable=False)
    public_wallet = db.Column(db.String(128), nullable=False, unique=True)
    sealed_wallet = db.Column(db.Text, nullable=False)
    details = db.Column(db.LargeBinary, nullable=False)
    price_atomic = db.Column(db.BigInteger, nullable=False)
    required_confirmations = db.Column(db.Integer, nullable=False)
    total_received = db.Column(db.BigInteger, nullable=False, default=0)
    confirmed_received = db.Column(db.BigInteger, nullable=False, default=0)
    final_balance = db.Column(db.BigInteger)
    n_tx = db.Column(db.Integer, nullable=False, default=0)
    confirmations = db.Column(db.Integer, nullable=False, default=0)
    checked_at = db.Column(db.Float)
    attempted_at = db.Column(db.Float)
    check_error = db.Column(db.String(200))


class CheckRun(db.Model):
    """One local shop, one active manual check, shared by every WSGI worker."""

    __tablename__ = "check_run"
    id = db.Column(db.Integer, primary_key=True)
    started = db.Column(db.BigInteger)
    finished = db.Column(db.BigInteger)
    last_batch = db.Column(db.Float)
    total = db.Column(db.Integer, default=0, nullable=False)
    completed = db.Column(db.Integer, default=0, nullable=False)
    failed = db.Column(db.Integer, default=0, nullable=False)
    skipped = db.Column(db.Integer, default=0, nullable=False)
    message = db.Column(db.String(128))


class Throttle(db.Model):
    __tablename__ = "throttle"
    key = db.Column(db.String(96), primary_key=True)
    until = db.Column(db.Float, nullable=False, index=True)
    count = db.Column(db.Integer, default=0, nullable=False)


class AdminSession(db.Model):
    __tablename__ = "admin_sessions"
    digest = db.Column(db.String(64), primary_key=True)
    expires = db.Column(db.BigInteger, nullable=False)


class Rate(db.Model):
    __tablename__ = "rates"
    coin = db.Column(db.String(8), primary_key=True)
    source = db.Column(db.String(64), nullable=False)
    price = db.Column(ExactPrice, nullable=False)
    updated = db.Column(db.BigInteger, nullable=False)


class Store(db.Model):
    __tablename__ = "store"
    id = db.Column(db.Integer, primary_key=True)
    owner_key = db.Column(db.String(64), nullable=False)
    key_check = db.Column(db.LargeBinary, nullable=False)
