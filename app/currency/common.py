"""Shared invoice and receipt semantics. No Flask or network side effects."""

import re
from dataclasses import dataclass, field
from decimal import Decimal

MAX_ATOMIC = 2**63 - 1


class PaymentError(Exception):
    """Only fixed, non-sensitive messages may be shown in the admin UI."""


class RateLimited(PaymentError):
    def __init__(self, seconds):
        self.seconds = seconds
        super().__init__("Provider rate limit reached. Try again later.")


def unsigned(value, maximum=MAX_ATOMIC):
    if type(value) is not int or not 0 <= value <= maximum:
        raise PaymentError("Invalid integer in payment response.")
    return value


def tx_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise PaymentError("Invalid transaction ID.")
    return value


def atomic(amount, decimals):
    """Require exact, finite values at the currency's precision."""
    if type(amount) not in (str, Decimal, int):
        raise ValueError("Invalid amount")
    value = Decimal(amount)
    if (
        not value.is_finite()
        or not 0 <= value <= MAX_ATOMIC
        or not -64 <= value.as_tuple().exponent <= 64
    ):
        raise ValueError("Amount out of range")
    numerator, denominator = value.as_integer_ratio()
    units, remainder = divmod(numerator * 10**decimals, denominator)
    if remainder or units > MAX_ATOMIC:
        raise ValueError("Invalid precision or amount")
    return units


def display(units, decimals):
    whole, fraction = divmod(units, 10**decimals)
    return f"{whole}.{fraction:0{decimals}d}".rstrip("0").rstrip(".")


@dataclass(frozen=True)
class Wallet:
    address: str
    secret: str = field(repr=False)
    view_key: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Invoice:
    currency: str
    network: str
    address: str
    amount: int
    required: int
    created: int
    view_key: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Incoming:
    amount: int
    depth: int
    locked: bool = False


@dataclass(frozen=True)
class Receipt:
    total: int
    confirmed: int
    transactions: int
    confirmations: int
    balance: int | None = None

    def validate(self, invoice):
        """Only internally consistent snapshots may change an order's status."""
        unsigned(self.total)
        unsigned(self.confirmed, self.total)
        unsigned(self.confirmations)
        if not unsigned(self.transactions) and self.total:
            raise PaymentError("Payment without a transaction.")
        if self.confirmed >= invoice.amount and self.confirmations < invoice.required:
            raise PaymentError("Confirmation count does not cover the payment.")
        if self.balance is not None:
            unsigned(self.balance, self.total)


def summarize(invoice, payments, balance=None):
    """Depth of the least-confirmed payment needed to cover the invoice.

    Each entry is one distinct incoming transaction, in atomic units.
    A depth of zero reports a pending payment but never credits it.
    """
    if not unsigned(invoice.amount) or not unsigned(invoice.required):
        raise PaymentError("Invalid invoice.")
    total = confirmed = available = depth = 0
    for payment in sorted(payments, key=lambda p: p.depth, reverse=True):
        if not unsigned(payment.amount):
            raise PaymentError("Empty payment.")
        if available < invoice.amount:
            depth = payment.depth
        total += payment.amount
        unsigned(payment.depth)
        if payment.locked:
            continue
        available += payment.amount
        if payment.depth >= invoice.required:
            confirmed += payment.amount
    if balance is not None and unsigned(balance) > total:
        raise PaymentError("Invalid balance.")
    return Receipt(unsigned(total), confirmed, len(payments), depth, balance)
