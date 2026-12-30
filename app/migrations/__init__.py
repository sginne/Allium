"""Versioned, transactional SQLite upgrades. Only run from the maintenance CLI."""

import sqlite3
from contextlib import closing

from nacl.exceptions import CryptoError
from sqlalchemy import inspect, select

from app import db, models
from app.crypto import reveal

from . import v1

VERSION = 1


def backup_database(source, destination):
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        destination.touch(exist_ok=False, mode=0o600)
        with closing(sqlite3.connect(destination)) as backup:
            original.backup(backup)
            if backup.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Backup integrity check failed.")


def upgrade(engine, config):
    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = connection.exec_driver_sql("PRAGMA user_version").scalar_one()
        if current == 0:
            v1.upgrade(connection, config)
            connection.exec_driver_sql("PRAGMA user_version = 1")
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
            raise RuntimeError("The database contains broken references.")
        _verify(connection, config)
        connection.commit()


def verify(engine, config):
    with engine.connect() as connection:
        _verify(connection, config)


def _verify(connection, config):
    if connection.exec_driver_sql("PRAGMA user_version").scalar_one() != VERSION:
        raise RuntimeError(
            "Unknown schema version. Check backups and run 'python config.py migrate'."
        )
    inspector = inspect(connection)
    for table in db.metadata.sorted_tables:
        if not inspector.has_table(table.name) or set(table.columns.keys()) - {
            col["name"] for col in inspector.get_columns(table.name)
        }:
            raise RuntimeError(f"Incomplete table: {table.name}")
    store = connection.execute(select(models.Store.__table__)).mappings().one_or_none()
    if store is None or store["owner_key"] != config["OWNER_PUBLIC_KEY"]:
        raise RuntimeError("Restore the owner public key for this database.")
    if connection.scalar(select(models.CheckRun.id).filter_by(id=1)) is None:
        raise RuntimeError("Missing payment check state.")
    try:
        reveal(config["DATA_KEY"], "allium", store["key_check"])
    except (ValueError, CryptoError):
        raise RuntimeError("Restore the data encryption key for this database.") from None
