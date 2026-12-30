from sqlalchemy import select

from app import models
from app.crypto import protect


def populate_tables(connection, config):
    for model, name, sign in [
        (models.Fiat_currency, "Euro", "€"),
        (models.Crypto_currency, "bitcoin", "btc"),
        (models.Crypto_currency, "Monero", "xmr"),
    ]:
        table = model.__table__
        if connection.scalar(select(table.c.id).where(table.c.sign == sign)) is None:
            connection.execute(table.insert().values(name=name, sign=sign))
    connection.execute(models.CheckRun.__table__.insert().values(id=1))
    connection.execute(
        models.Store.__table__.insert().values(
            id=1,
            owner_key=config["OWNER_PUBLIC_KEY"],
            key_check=protect(config["DATA_KEY"], "allium", {"version": 1}),
        )
    )
