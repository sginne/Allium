"""Upgrade the unversioned Flask-SQLAlchemy 2.x schema from Allium 6de29a6."""

import re
import secrets
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import inspect, select

from app import db, models
from app.crypto import protect, wallet_backup
from app.currency.common import atomic
from app.currency.eur_btc import Bitcoin
from app.models.populate import populate_tables


def upgrade(connection, config):
    old = set(inspect(connection).get_table_names())
    supported = {
        "items",
        "orders",
        "pictures",
        "fiat_currency",
        "crypto_currency",
        "picture_containers",
    }
    if old and ("items" not in old or old - supported):
        raise RuntimeError("Unrecognized database. Migration stopped before making changes.")
    for name in ("items", "orders"):
        if name in old:
            connection.exec_driver_sql(f"ALTER TABLE {name} RENAME TO legacy_{name}")

    db.metadata.create_all(connection)
    if "pictures" in old:
        for index in models.Picture.__table__.indexes:
            index.create(connection, checkfirst=True)
    populate_tables(connection, config)
    if "items" in old:
        migrate_items(connection)
    if "orders" in old:
        migrate_orders(connection, config)
        connection.exec_driver_sql("DROP TABLE legacy_orders")
    if "items" in old:
        connection.exec_driver_sql("DROP TABLE legacy_items")


def migrate_items(connection):
    fiat = models.Fiat_currency.__table__
    crypto = models.Crypto_currency.__table__
    eur_id = connection.scalar(select(fiat.c.id).where(fiat.c.sign == "€"))
    btc_id = connection.scalar(select(crypto.c.id).where(crypto.c.sign == "btc"))
    for row in connection.exec_driver_sql("SELECT * FROM legacy_items").mappings():
        presets = re.split(r"[,\s]+", row.get("amount_palette") or "")
        quantities = [str(int(n)) for n in presets if n.isdecimal() and len(n) < 10 and int(n)]
        # Only the literal -1 has ever meant unlimited stock. SQLite's INTEGER
        # affinity also accepts fractional or malformed legacy input.
        amount = row["amount"]
        if type(amount) is not int or not -1 <= amount <= 2**31 - 1:
            raise RuntimeError(f"Invalid stock for item {row['id']}.")
        connection.execute(
            models.Item.__table__.insert().values(
                id=row["id"],
                name=row["name"],
                description=row.get("description") or "",
                short_description=row.get("short_description") or "",
                amount_palette=" ".join(quantities) or "1 2 3 4 5",
                amount=amount,
                pic_name=row.get("pic_name") or "",
                price_fiat=row["price_fiat"],
                price_crypto=row["price_crypto"],
                price_fiat_id=row.get("price_fiat_id") or eur_id,
                price_crypto_id=row.get("price_crypto_id") or btc_id,
                fiat_crypto_main_flag=row["fiat_crypto_main_flag"],
            )
        )


def migrate_orders(connection, config):
    for row in connection.exec_driver_sql("SELECT * FROM legacy_orders").mappings():
        try:
            wallet = Bitcoin.legacy_wallet(row["private_key"], row["public_wallet"])
            # Legacy EUR conversions used floats and sometimes sub-satoshi amounts.
            price = Decimal(str(row["price_crypto"])).quantize(
                Decimal("0.00000001"), rounding=ROUND_CEILING
            )
            units = atomic(price, 8)
            if not units:
                raise ValueError("Invalid invoice.")
        except (ValueError, TypeError, ArithmeticError):
            raise RuntimeError(
                f"Check key, wallet and price of legacy order {row['id']}."
            ) from None

        prior = str(row.get("status") or "placed")
        # Previous code could mark any invoice paid. Preserve the audit trail
        # and terminal fulfilment states, and re-check unpaid/unverified orders.
        status = {
            "acknowledged": models.Status.acknowledged,
            "aknowledged": models.Status.acknowledged,
            "processed": models.Status.processed,
            "archived": models.Status.archived,
        }.get(prior, models.Status.placed)
        details = {key: row.get(key) for key in ("address", "contact_info", "comment", "review")}
        details["legacy_counters"] = {
            key: row.get(key) for key in ("total_received", "final_balance", "n_tx")
        }
        created = int(row["date"])
        connection.execute(
            models.Orders.__table__.insert().values(
                id=row["id"],
                receipt=secrets.token_urlsafe(32),
                currency="BTC",
                network="main",
                ordered_name=row["ordered_name"],
                date=created,
                public_wallet=wallet.address,
                status=status,
                legacy_status=prior,
                price_atomic=units,
                required_confirmations=config["BTC_CONFIRMATIONS"],
                sealed_wallet=wallet_backup(
                    config["OWNER_PUBLIC_KEY"], "BTC", "main", wallet, created
                ),
                details=protect(config["DATA_KEY"], wallet.address, details),
            )
        )
