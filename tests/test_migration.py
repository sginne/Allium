import json
import sqlite3
import sys
from contextlib import closing

import pytest
from click.testing import CliRunner
from coincurve import PrivateKey
from conftest import PASSWORD, SHOP, place, sign_in

from app import create_app, db
from app.crypto import recover_backup, reveal
from app.currency.eur_btc import wallet_from_key
from app.models import Crypto_currency, Item, Orders, Status
from app.settings import read_settings, serialize, write_private
from app.utils.http_module import Transport
from config import cli


def legacy_database(path, *, break_key=False):
    """Match the unversioned schema with non-default currency IDs."""
    key = PrivateKey()
    wallet = wallet_from_key(key, "main", compressed=False)
    with closing(sqlite3.connect(path)) as old, old:
        old.executescript("""
        CREATE TABLE fiat_currency(id INTEGER PRIMARY KEY, name TEXT, sign TEXT);
        CREATE TABLE crypto_currency(id INTEGER PRIMARY KEY, name TEXT, sign TEXT);
        INSERT INTO fiat_currency VALUES (4, 'Euro', '€');
        INSERT INTO crypto_currency VALUES (7, 'bitcoin', 'btc');
        CREATE TABLE pictures(id INTEGER PRIMARY KEY, name TEXT, picture TEXT);
        INSERT INTO pictures VALUES (1, 'image', 'legacy');
        CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT, description TEXT, short_description TEXT,
            amount_palette TEXT, pic_name TEXT, amount INTEGER, price_fiat NUMERIC, price_crypto NUMERIC,
            price_fiat_id INTEGER REFERENCES fiat_currency(id),
            price_crypto_id INTEGER REFERENCES crypto_currency(id), fiat_crypto_main_flag TEXT);
        INSERT INTO items VALUES (10, 'onion', 'red', 'sweet', '1,2,3', 'image', 2, 20.25,
                                  0.00000001, 4, 7, 'crypto');
        CREATE TABLE orders(id INTEGER PRIMARY KEY, public_wallet TEXT, status VARCHAR(14) NOT NULL,
            private_key TEXT, price_crypto NUMERIC NOT NULL, ordered_name TEXT NOT NULL,
            contact_info TEXT NOT NULL, address TEXT, comment TEXT, review TEXT, date INTEGER NOT NULL,
            total_received NUMERIC NOT NULL, final_balance NUMERIC NOT NULL, n_tx NUMERIC NOT NULL,
            CONSTRAINT status CHECK (status IN ('placed', 'partially_paid', 'fully_paid',
                                                'acknowledged', 'processed', 'archived')));
        """)
        old.execute(
            """
            INSERT INTO orders VALUES (3, ?, 'fully_paid', ?, 0.001234561, '(onion)x3',
                                       'sample-contact', 'sample-address', 'note', 'review', 1648170151, 1, 0, 0)
        """,
            (wallet.address, "bad" if break_key else key.secret.hex()),
        )
    return wallet


def test_upgrades_idempotently_seals_legacy_key_and_reconciles_payments(settings, owner, tmp_path):
    path = tmp_path / "shop.db"
    previous = legacy_database(path)
    backup = tmp_path / "legacy.backup"
    create_app(settings, migrate=True, backup=backup)
    assert path.stat().st_mode & 0o777 == 0o600
    assert backup.stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(backup)) as old:
        assert old.execute("SELECT status FROM orders").fetchone()[0] == "fully_paid"
    app = create_app(settings, migrate=True)
    with app.app_context():
        order = db.session.get(Orders, 3)
        assert not order.reserved and order.item_id is None and order.quantity is None
        assert order.status == Status.placed and order.legacy_status == "fully_paid"
        assert order.currency == "BTC" and order.price_atomic == 123457
        assert order.total_received == 0 and order.checked_at is None
        assert recover_backup(owner[0], order.sealed_wallet)["wif"] == previous.secret
        details = reveal(settings["DATA_KEY"], previous.address, order.details)
        assert details["review"] == "review" and details["address"] == "sample-address"
        assert details["legacy_counters"]["total_received"] == 1
        item = db.session.get(Item, 10)
        assert item.amount == 2 and item.coin == "BTC" and item.quantities == [1, 2]
        assert [c.sign for c in db.session.scalars(db.select(Crypto_currency))] == ["btc", "xmr"]
    assert b"sample-address" not in path.read_bytes()
    client = app.test_client()
    result = client.get("/order/w/" + previous.address + "/", base_url=SHOP)
    assert result.status_code == 200 and b"sample-address" not in result.data
    assert b"0.00123457 BTC" in result.data
    assert b"Open wallet" not in result.data and b"do not pay again" in result.data


@pytest.mark.parametrize("stock", [-2, 1.5, "invalid", 2**31])
def test_invalid_legacy_stock_never_becomes_unlimited(settings, tmp_path, stock):
    path = tmp_path / "shop.db"
    legacy_database(path)
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("UPDATE items SET amount=?", (stock,))
    with pytest.raises(RuntimeError, match="Invalid stock for item 10"):
        create_app(settings, migrate=True)
    with closing(sqlite3.connect(path)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0
        assert con.execute("SELECT amount FROM items").fetchone()[0] == stock


def test_upgrade_failure_rolls_back_ddl_and_retries(settings, tmp_path):
    path = tmp_path / "shop.db"
    legacy_database(path, break_key=True)
    with pytest.raises(RuntimeError, match="legacy order 3"):
        create_app(settings, migrate=True)
    with closing(sqlite3.connect(path)) as con, con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0
        assert con.execute("SELECT private_key FROM orders").fetchone()[0] == "bad"
        assert con.execute("SELECT count(*) FROM items").fetchone()[0] == 1
        assert not con.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'legacy_%'"
        ).fetchall()
        key = PrivateKey()
        wallet = wallet_from_key(key, "main", compressed=False)
        con.execute(
            "UPDATE orders SET private_key=?, public_wallet=?", (key.secret.hex(), wallet.address)
        )
    create_app(settings, migrate=True)


def test_wrong_site_keys_or_newer_schema_stop_startup(app, settings, tmp_path):
    with pytest.raises(RuntimeError, match="owner public key"):
        create_app({**settings, "OWNER_PUBLIC_KEY": "ab" * 32})
    with pytest.raises(RuntimeError, match="data encryption key"):
        create_app({**settings, "DATA_KEY": "ff" * 32})
    with closing(sqlite3.connect(tmp_path / "shop.db")) as con, con:
        con.execute("PRAGMA user_version = 999")
    with pytest.raises(RuntimeError, match="schema version"):
        create_app(settings, migrate=True)


def test_production_setup_and_offline_owner_cli(tmp_path, monkeypatch):
    runner = CliRunner()
    key = tmp_path / "owner.key"
    public = tmp_path / "owner.key.pub"
    config_path = tmp_path / "production.cfg"
    database = tmp_path / "production.db"
    monkeypatch.setenv("ALLIUM_CONFIG", str(config_path))
    assert runner.invoke(cli, ["owner-keygen", str(key)]).exit_code == 0
    assert key.stat().st_mode & 0o777 == 0o600
    wrong_file = runner.invoke(cli, ["init", "--public-key", str(key), "--host", "shop.example"])
    assert wrong_file.exit_code != 0 and ".pub" in wrong_file.output
    assert not config_path.exists() and key.read_text().strip() not in wrong_file.output
    assert (
        runner.invoke(
            cli,
            ["init", "--public-key", str(public), "--host", "shop.example"],
            input=f"{PASSWORD}\n{PASSWORD}\n",
        ).exit_code
        == 0
    )
    assert config_path.stat().st_mode & 0o777 == 0o600
    config = read_settings(config_path)
    assert (
        key.read_text().strip() not in config_path.read_text()
        and PASSWORD not in config_path.read_text()
    )
    config.update(
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{database}",
        PAYMENT_CURRENCIES=("BTC",),
        BTC_BACKEND="esplora",
        BTC_ESPLORA_URL="http://127.0.0.1:7777",
        EUR_RATES={"BTC": "50000"},
        TICKER_URL="",
    )
    config_path.write_text(serialize(config))
    previous = legacy_database(database)
    with pytest.raises(RuntimeError, match="schema version"):
        create_app()
    assert runner.invoke(cli, ["migrate", "--backup", str(tmp_path / "prior.db")]).exit_code == 0
    assert runner.invoke(cli, ["migrate"]).exit_code == 0
    assert runner.invoke(cli, ["doctor"]).exit_code == 0
    assert sign_in(create_app().test_client()).status_code == 303
    file = tmp_path / "order.sealed"
    target = tmp_path / "recovery.json"
    snapshot = tmp_path / "snapshot.db"
    assert runner.invoke(cli, ["backup", str(snapshot)]).exit_code == 0
    assert runner.invoke(cli, ["backup", str(snapshot)]).exit_code != 0
    assert snapshot.stat().st_mode & 0o777 == 0o600
    assert runner.invoke(cli, ["export", str(snapshot), "3", str(file)]).exit_code == 0
    command = ["recover", str(file), "--key", str(key), "--out", str(target)]
    result = runner.invoke(cli, command)
    assert result.exit_code == 0 and previous.secret not in result.output
    assert target.stat().st_mode & 0o777 == 0o600
    assert json.loads(target.read_text())["wif"] == previous.secret
    assert runner.invoke(cli, command).exit_code != 0
    assert (
        runner.invoke(
            cli, ["password"], input="A new long passphrase\nA new long passphrase\n"
        ).exit_code
        == 0
    )
    assert sign_in(create_app().test_client()).status_code == 401


def test_config_reader_allows_only_literals(tmp_path):
    path = tmp_path / "site.cfg"
    path.write_text("ALLIUM_TITLE = 'Shop = good'\nPORT = 6000\n")
    assert read_settings(path)["ALLIUM_TITLE"] == "Shop = good"
    path.write_text("ALLIUM_TITLE = str(500)\n")
    with pytest.raises(ValueError):
        read_settings(path)


def test_offline_doctor_checks_disabled_unpaid_coin_and_detects_corrupt_data(
    app, product, client, settings, tmp_path, monkeypatch
):
    def forbid_network(*args, **kwargs):
        pytest.fail("doctor must run offline")

    monkeypatch.setattr(Transport, "request", forbid_network)
    place(client, 1, "XMR")
    site = tmp_path / "shop.cfg"
    monkeypatch.setenv("ALLIUM_CONFIG", str(site))
    production = {k: v for k, v in settings.items() if k != "TESTING"}
    production.update(
        PAYMENT_CURRENCIES=("BTC",),
        BTC_BACKEND="esplora",
        BTC_ESPLORA_URL="https://index.invalid",
        XMR_WALLET_RPC=str(tmp_path / "missing"),
    )
    write_private(site, serialize(production))
    runner = CliRunner()
    result = runner.invoke(cli, ["doctor"])
    assert result.exit_code == 1 and "XMR_WALLET_RPC" in result.output
    production["XMR_WALLET_RPC"] = sys.executable
    site.write_text(serialize(production))
    assert runner.invoke(cli, ["doctor"]).exit_code == 0
    site.write_text(serialize({**production, "XMR_NETWORK": "stage"}))
    result = runner.invoke(cli, ["doctor"])
    assert result.exit_code == 1 and "network mismatch" in result.output
    site.write_text(serialize(production))
    with app.app_context():
        order = db.session.get(Orders, 1)
        address = order.public_wallet
        order.details = b"damaged"
        db.session.commit()
    result = runner.invoke(cli, ["doctor"])
    assert result.exit_code == 1 and "order 1" in result.output
    assert address not in result.output
