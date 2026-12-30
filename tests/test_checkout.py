from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from conftest import SHOP, checkout_form, field, item_values, place, post_form
from nacl.exceptions import CryptoError
from sqlalchemy import select

from app import db
from app.crypto import recover_backup, reveal
from app.currency.common import PaymentError
from app.currency.eur_btc import Bitcoin
from app.currency.eur_xmr import Monero
from app.models import Item, Orders, Status
from app.utils.http_module import Transport


@pytest.mark.parametrize(
    ("coin", "amount", "uri"),
    [
        ("BTC", 33334, "bitcoin:"),
        ("XMR", 125000000000, "monero:"),
    ],
)
def test_checkout_and_offline_recovery(app, admin, product, owner, coin, amount, uri, monkeypatch):
    def no_io(*args, **kwargs):
        pytest.fail("No checks on the customer path or admin GET.")

    monkeypatch.setattr(Transport, "request", no_io)
    path, data = checkout_form(admin, 2, coin)
    result = admin.post(path, data=data, base_url=SHOP)
    assert result.status_code == 303
    assert admin.post(path, data=data, base_url=SHOP).location == result.location
    receipt = admin.get(result.location, base_url=SHOP)
    assert receipt.status_code == 200 and uri in receipt.get_data(as_text=True)
    assert (
        data["address"].encode() not in receipt.data
        and data["contact"].encode() not in receipt.data
    )
    admin_page = admin.get("/admin", base_url=SHOP)
    assert admin_page.status_code == 200 and b"Download encrypted wallet" in admin_page.data
    details = admin.get("/admin/orders/1", base_url=SHOP)
    assert details.status_code == 200 and data["address"].encode() in details.data
    backup = post_form(admin, "/admin/orders/1/backup")
    assert backup.mimetype == "application/octet-stream"
    assert "no-store" in backup.headers["Cache-Control"]
    assert "attachment" in backup.headers["Content-Disposition"]
    opened = recover_backup(owner[0], backup.data)
    with pytest.raises(CryptoError):
        recover_backup("00" * 32, backup.data)
    with app.app_context():
        order = db.session.scalars(select(Orders)).one()
        assert order.status == Status.placed
        assert order.price_atomic == amount and order.quantity == 2
        assert order.currency == coin and order.public_wallet == opened["address"]
        assert order.required_confirmations == app.config[coin + "_CONFIRMATIONS"]
        assert db.session.get(Item, 1).amount == 3
        assert order.public_wallet.encode() in receipt.data
        assert order.public_wallet not in result.location
        address = order.public_wallet
        fields = reveal(app.config["DATA_KEY"], address, order.details)
        if coin == "BTC":
            Bitcoin.validate(address, "main")
            assert "wif" in opened
        else:
            assert len(opened["mnemonic"].split()) == 25
            assert fields["view_key"] == opened["view_key"]
            Monero.validate(address, "main", opened["view_key"])
    assert admin.get("/order/w/" + address + "/", base_url=SHOP).status_code == 404
    raw = app.config["DATABASE_PATH"].read_bytes()
    assert data["address"].encode() not in raw and data["contact"].encode() not in raw
    for secret in ("wif", "view_key", "spend_key", "mnemonic"):
        if secret in opened:
            assert (
                opened[secret].encode() not in raw + admin_page.data + receipt.data + details.data
            )


def test_bad_inputs_and_signed_offer(admin, product, app):
    assert admin.get("/order/1/0/", base_url=SHOP).status_code == 400
    assert admin.get("/order/1/-1/", base_url=SHOP).status_code == 404
    assert admin.get("/order/1/6/", base_url=SHOP).status_code == 409
    assert admin.get("/order/999/1/", base_url=SHOP).status_code == 404
    path, valid = checkout_form(admin)
    for change in (
        {"address": "   "},
        {"contact": " "},
        {"currency": "ETH"},
        {"quote": "tampered"},
        {"csrf_token": ""},
        {"contact": "a" * 257},
    ):
        assert admin.post(path, data={**valid, **change}, base_url=SHOP).status_code == 400
    assert admin.post("/order/1/5/", data=valid, base_url=SHOP).status_code == 400
    another = app.test_client()
    _, new = checkout_form(another)
    assert (
        another.post(path, data={**new, "quote": valid["quote"]}, base_url=SHOP).status_code == 400
    )
    change = item_values(revision="1", original_amount="5", price_fiat="25")
    assert post_form(admin, "/admin_modify/modify/1", change).status_code == 303
    assert admin.post(path, data=valid, base_url=SHOP).status_code == 409
    with app.app_context():
        assert db.session.get(Item, 1).amount == 5
        assert not db.session.scalar(select(Orders))


def test_quote_survives_rate_change_and_order_keeps_currency(app, product, client):
    path, data = checkout_form(client, 1, "XMR")
    app.config["EUR_RATES"] = {"BTC": "70000", "XMR": "400"}
    result = client.post(path, data=data, base_url=SHOP)
    app.config["PAYMENT_CURRENCIES"] = ["BTC"]
    assert b"0.0625 XMR" in client.get(result.location, base_url=SHOP).data
    assert (
        b"XMR"
        not in client.get(path, base_url=SHOP).data.split(b"<fieldset>")[1].split(b"</fieldset>")[0]
    )


def test_network_change_requires_a_new_offer(app, product, client):
    path, data = checkout_form(client, 1, "BTC")
    app.config["BTC_NETWORK"] = "signet"
    assert client.post(path, data=data, base_url=SHOP).status_code == 409
    with app.app_context():
        assert db.session.get(Item, 1).amount == 5
        assert not db.session.scalar(select(Orders))


def test_exact_xmr_pricing_and_unlimited_stock(app, admin):
    values = item_values(currency="2", coin="XMR", price_crypto="0.000000000001", amount="-1")
    assert post_form(admin, "/admin_add", values).status_code == 303
    page = admin.get("/item/1/", base_url=SHOP)
    assert b"0.000000000001 XMR" in page.data
    app.config.update(EUR_RATES={}, TICKER_URL="")
    first = place(admin, 20, "XMR")
    second = place(admin, 20, "XMR")
    assert first != second
    with app.app_context():
        assert db.session.get(Item, 1).amount == -1
        orders = list(db.session.scalars(select(Orders)))
        assert all(o.price_atomic == 20 and not o.reserved for o in orders)
        assert orders[0].public_wallet != orders[1].public_wallet


def test_admin_stale_stock_form_and_remove_preserves_receipt(admin, product):
    edit = "/admin_modify/modify/1"
    before = admin.get(edit, base_url=SHOP)
    data = item_values(
        revision=field(before, "revision"), original_amount=field(before, "original_amount")
    )
    location = place(admin)
    assert post_form(admin, edit, data).status_code == 409
    assert post_form(admin, "/admin_modify/delete/1").status_code == 303
    assert admin.get("/item/1/", base_url=SHOP).status_code == 404
    assert admin.get(location, base_url=SHOP).status_code == 200


def test_no_free_orders_invalid_prices_or_stock(admin):
    for changes in (
        {"amount": "-2"},
        {"amount_palette": "1 0"},
        {"price_fiat": "NaN"},
        {"price_crypto": "1.000000001"},
        {"price_fiat": "0"},
        {"price_fiat": "1.123"},
        {"price_fiat": "1e9"},
        {"price_fiat": "-2"},
        {"amount": "7.5"},
        {"currency": "8"},
    ):
        assert post_form(admin, "/admin_add", item_values(**changes)).status_code == 400


@pytest.mark.parametrize("replay", [False, True])
def test_concurrent_reservations_cannot_oversell_or_duplicate(product, app, replay):
    clients = [app.test_client(), app.test_client()]
    offers = [checkout_form(client, 4) for client in clients]
    if replay:
        offers[1] = offers[0]
        cookie = clients[0].get_cookie("allium_session", domain="shop.example")
        clients[1].set_cookie("allium_session", cookie.value, domain="shop.example")
    start = Barrier(2)

    def send(i):
        start.wait(timeout=10)
        path, data = offers[i]
        return clients[i].post(path, data=data, base_url=SHOP)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, [0, 1]))
    assert sorted(result.status_code for result in results) == (
        [303, 303] if replay else [303, 409]
    )
    with app.app_context():
        assert db.session.get(Item, 1).amount == 1
        assert db.session.scalars(select(Orders)).one().quantity == 4


def test_failed_address_generation_leaves_inventory_intact(app, product, client, monkeypatch):
    def broken(network):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(Bitcoin, "generate", broken)
    path, data = checkout_form(client)
    with pytest.raises(RuntimeError, match="unavailable"):
        client.post(path, data=data, base_url=SHOP)
    with app.app_context():
        assert db.session.get(Item, 1).amount == 5


def test_missing_rate_does_not_create_an_order(app, product, client, monkeypatch):
    app.config.update(EUR_RATES={}, TICKER_URL="https://rates.example.invalid")
    calls = []

    def unavailable(*args):
        calls.append(1)
        raise PaymentError("Unavailable.")

    monkeypatch.setattr(Transport, "request", unavailable)
    for _ in range(2):
        result = client.get("/order/1/1/", base_url=SHOP)
        assert result.status_code == 503 and b"Make order" not in result.data
    assert len(calls) == 1


def test_cached_ticker_retains_decimal_precision(app, product, client, monkeypatch):
    app.config.update(EUR_RATES={}, TICKER_URL="https://rates.example.invalid")
    calls = []

    def prices(self):
        calls.append(1)
        return {
            "error": [],
            "result": {"XXBTZEUR": {"c": ["50000.00"]}, "XXMRZEUR": {"c": ["200.12"]}},
        }

    monkeypatch.setattr(Transport, "request", prices)
    for _ in range(2):
        assert b"0.0002 BTC" in client.get("/order/1/1/", base_url=SHOP).data
    assert len(calls) == 1
    app.config["TICKER_URL"] = ""
    assert client.get("/order/1/1/", base_url=SHOP).status_code == 503
    assert len(calls) == 1
    with app.app_context():
        assert db.session.get(Item, 1).price_fiat == Decimal("10.00")


def test_switching_ticker_discards_previous_provider_prices_and_throttles(
    app, product, client, monkeypatch
):
    from app.currency.common import RateLimited
    from app.models import Throttle
    from app.security import wait_seconds

    calls = []

    def prices(http):
        calls.append(http.url)
        if http.url == "https://new.invalid":
            raise RateLimited(1)
        return {"error": [], "result": {"XXBTZEUR": {"c": ["50000"]}, "XXMRZEUR": {"c": ["200"]}}}

    monkeypatch.setattr(Transport, "request", prices)
    app.config.update(EUR_RATES={}, TICKER_URL="https://old.invalid", API_BACKOFF=180)
    assert b"0.0002 BTC" in client.get("/order/1/1/", base_url=SHOP).data
    app.config["TICKER_URL"] = "https://new.invalid"
    for _ in range(2):
        assert client.get("/order/1/1/", base_url=SHOP).status_code == 503
    assert calls == ["https://old.invalid", "https://new.invalid"]
    with app.app_context():
        assert max(wait_seconds(k) for k in db.session.scalars(select(Throttle.key))) > 170


def test_global_checkout_limit_spans_fresh_sessions_and_preserves_receipt(app, product, client):
    app.config["CHECKOUT_TOTAL"] = 1
    path, data = checkout_form(client)
    first = client.post(path, data=data, base_url=SHOP)
    assert first.status_code == 303
    assert client.post(path, data=data, base_url=SHOP).location == first.location
    another = app.test_client()
    _, offer = checkout_form(another)
    blocked = another.post(path, data=offer, base_url=SHOP)
    assert blocked.status_code == 429 and "Retry-After" in blocked.headers
    with app.app_context():
        assert db.session.get(Item, 1).amount == 4


def test_concurrent_price_edit_during_rate_refresh_discards_offer(
    app, product, client, monkeypatch
):
    app.config.update(EUR_RATES={}, TICKER_URL="https://rates.example.invalid")

    def refresh(_):
        with app.app_context():
            item = db.session.get(Item, 1)
            item.price_fiat = Decimal("99")
            item.revision += 1
            db.session.commit()
        return {"error": [], "result": {"XXBTZEUR": {"c": ["50000"]}}}

    monkeypatch.setattr(Transport, "request", refresh)
    assert client.get("/order/1/1/", base_url=SHOP).status_code == 409
    assert b"0.00198 BTC" in client.get("/order/1/1/", base_url=SHOP).data
