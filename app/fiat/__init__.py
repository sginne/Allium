"""On-demand quotes. Price lookup is independent of payment verification."""

import hashlib
import math
import time
from decimal import Decimal
from fractions import Fraction

from flask import current_app
from sqlalchemy.dialects.sqlite import insert

from app import db
from app.currency.common import MAX_ATOMIC, PaymentError, RateLimited
from app.currency.registry import CURRENCIES
from app.models import Rate
from app.security import delay, reserve_attempt
from app.utils.http_module import Transport


def rate_value(value):
    rate = Decimal(str(value))
    if (
        not rate.is_finite()
        or not Decimal("0.00000001") <= rate <= 10**12
        or rate.as_tuple().exponent < -18
    ):
        raise ValueError("Invalid EUR rate.")
    return rate


def _source(url):
    # Distinguish providers without persisting endpoint query strings.
    return hashlib.sha256(url.encode()).hexdigest()


def cached_rates():
    cfg = current_app.config
    cutoff = int(time.time()) - cfg["RATE_TTL"]
    result = (
        {
            rate.coin: rate.price
            for rate in db.session.scalars(
                db.select(Rate).where(
                    Rate.updated >= cutoff, Rate.source == _source(cfg["TICKER_URL"])
                )
            )
        }
        if cfg["TICKER_URL"]
        else {}
    )
    result.update({coin: rate_value(value) for coin, value in cfg["EUR_RATES"].items()})
    return result


def _refresh_rates():
    cfg = current_app.config
    source = _source(cfg["TICKER_URL"])
    key = "ticker:" + source
    if not cfg["TICKER_URL"] or not reserve_attempt(
        key, max(cfg["API_SPACING"], cfg["HTTP_TIMEOUT"] + 1)
    ):
        return
    try:
        data = Transport(
            cfg["TICKER_URL"], proxy=cfg["SOCKS_PROXY"], timeout=cfg["HTTP_TIMEOUT"]
        ).request()
        if data["error"]:
            raise PaymentError("Ticker error.")
        for coin, pair in {"BTC": "XXBTZEUR", "XMR": "XXMRZEUR"}.items():
            if pair not in data["result"]:
                continue
            values = dict(
                source=source,
                price=rate_value(data["result"][pair]["c"][0]),
                updated=int(time.time()),
            )
            db.session.execute(
                insert(Rate)
                .values(coin=coin, **values)
                .on_conflict_do_update(index_elements=["coin"], set_=values)
            )
        db.session.commit()
    except RateLimited as exc:
        db.session.rollback()
        delay(key, max(cfg["API_BACKOFF"], exc.seconds))
    except (PaymentError, KeyError, TypeError, IndexError, ValueError, ArithmeticError):
        db.session.rollback()
        current_app.logger.warning("EUR ticker unavailable.")


def quote(item, quantity):
    """Round up once, after multiplying and converting the entire order."""
    enabled = current_app.config["PAYMENT_CURRENCIES"]
    source = item.coin if item.fiat_crypto_main_flag == "crypto" else "EUR"
    price = item.price_crypto if source != "EUR" else item.price_fiat
    if not price.is_finite() or price <= 0:
        return {}
    rates = cached_rates()
    if any(
        code != source and (code not in rates or (source != "EUR" and source not in rates))
        for code in enabled
    ):
        _refresh_rates()
        rates = cached_rates()
    rates["EUR"] = Decimal(1)
    result = {}
    for coin in enabled:
        gross = Fraction(price) * quantity
        if coin != source:
            if source not in rates or coin not in rates:
                continue
            gross *= Fraction(rates[source]) / Fraction(rates[coin])
        due = math.ceil(gross * 10 ** CURRENCIES[coin].decimals)
        if 0 < due <= MAX_ATOMIC:
            result[coin] = due
    return result
