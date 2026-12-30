import time
from threading import Event

import pytest
from conftest import SHOP, place, post_form
from werkzeug.exceptions import Conflict, TooManyRequests

from app import create_app, db
from app.currency.common import PaymentError, RateLimited, Receipt
from app.currency.eur_btc import Bitcoin
from app.currency.eur_xmr import Monero
from app.models import CheckRun, Item, Orders, Status, Throttle
from app.utils.order_processing import start_check


def run(app, order_id=None):
    with app.app_context():
        task = start_check(order_id)
    task.join(10)
    assert not task.is_alive()


def reset_cooldowns(app):
    with app.app_context():
        db.session.get(CheckRun, 1).last_batch = None
        db.session.execute(db.update(Orders).values(attempted_at=None))
        db.session.execute(db.delete(Throttle))
        db.session.commit()


def wait_for_run(app):
    for _ in range(200):
        with app.app_context():
            status = db.session.get(CheckRun, 1)
            if status.finished:
                return
        time.sleep(0.02)
    pytest.fail("Payment check did not finish")


def test_only_authenticated_post_triggers_manual_checks(app, admin, product, monkeypatch):
    location = place(admin)
    calls = []

    def pay(invoice, config, pace):
        calls.append(invoice)
        return Receipt(invoice.amount, invoice.amount, 1, invoice.required, invoice.amount)

    monkeypatch.setattr(Bitcoin, "check", pay)
    visitor = app.test_client()
    for path in (location, "/", "/admin", "/item/1/", "/order/1/1/"):
        assert visitor.get(path, base_url=SHOP).status_code == 200
    assert visitor.get("/admin/orders/check", base_url=SHOP).status_code == 405
    assert post_form(visitor, "/admin/orders/check").status_code == 303
    assert not calls
    assert post_form(admin, "/admin/orders/1/check").status_code == 303
    wait_for_run(app)
    assert len(calls) == 1
    denied = post_form(admin, "/admin/orders/1/check")
    assert denied.status_code == 429
    assert 0 < int(denied.headers["Retry-After"]) <= 60
    result = admin.get(location, base_url=SHOP)
    assert b"fully paid" in result.data and b"Open wallet" not in result.data
    assert calls[0].address.encode() in result.data and b"Last checked" in result.data
    assert post_form(admin, "/admin/orders/check").status_code == 303
    wait_for_run(app)
    assert post_form(admin, "/admin/orders/check").status_code == 429
    assert len(calls) == 1
    with app.app_context():
        assert db.session.get(Item, 1).amount == 4
        assert db.session.get(Orders, 1).status == Status.fully_paid


def test_order_lifecycle_swept_and_chain_reorganization(app, admin, product, monkeypatch):
    location = place(admin, 3)
    with app.app_context():
        order = db.session.get(Orders, 1)
        assert order.price_atomic == 50000
    values = [
        (Receipt(0, 0, 0, 0, 0), Status.placed),
        (Receipt(100, 100, 1, 4, 100), Status.partially_paid),
        (Receipt(50000, 100, 2, 1, 50000), Status.partially_paid),
        (Receipt(51000, 51000, 2, 5, 51000), Status.fully_paid),
        (Receipt(51000, 51000, 2, 6, 0), Status.fully_paid),
        (Receipt(51000, 100, 2, 1, 51000), Status.partially_paid),
    ]
    for receipt, status in values:
        reset_cooldowns(app)
        monkeypatch.setattr(Bitcoin, "check", lambda *_, response=receipt: response)
        run(app, 1)
        with app.app_context():
            order = db.session.get(Orders, 1)
            assert order.status == status
            assert order.total_received == receipt.total
            assert order.final_balance == receipt.balance
            assert order.confirmed_received == receipt.confirmed
            assert order.confirmations == receipt.confirmations
            assert db.session.get(Item, 1).amount == 2
        page = admin.get(location, base_url=SHOP)
        if receipt.total == 100:
            assert b"?amount=0.000499" in page.data
        if receipt.total >= 50000:
            assert b"Open wallet" not in page.data


def test_mixed_batch_continues_after_failure_preserves_previous_snapshot(
    app, admin, product, monkeypatch
):
    for coin in ["BTC", "BTC", "XMR", "BTC", "BTC"]:
        place(admin, 1, coin)
    with app.app_context():
        first = db.session.get(Orders, 1)
        first.status = Status.partially_paid
        first.confirmed_received = first.total_received = 999
        first.checked_at = 100
        db.session.get(Orders, 4).status = Status.fully_paid
        db.session.get(Orders, 5).status = Status.processed
        db.session.commit()
    processed = []

    def btc(invoice, config, pace):
        processed.append("BTC")
        if len(processed) == 1:
            raise PaymentError("Provider unavailable.")
        return Receipt(0, 0, 0, 0, 0)

    def xmr(invoice, config, pace):
        processed.append("XMR")
        Monero.validate(invoice.address, invoice.network, invoice.view_key)
        return Receipt(invoice.amount, invoice.amount, 1, 12)

    monkeypatch.setattr(Bitcoin, "check", btc)
    monkeypatch.setattr(Monero, "check", xmr)
    run(app)
    assert processed == ["BTC", "BTC", "XMR"]
    with app.app_context():
        summary = db.session.get(CheckRun, 1)
        assert (summary.total, summary.completed, summary.failed) == (3, 2, 1)
        first = db.session.get(Orders, 1)
        assert first.confirmed_received == 999 and first.checked_at == 100
        assert first.status == Status.partially_paid and first.check_error
        assert db.session.get(Orders, 3).status == Status.fully_paid
        assert db.session.get(Orders, 4).attempted_at is None
        assert db.session.get(Orders, 5).attempted_at is None


def test_backoff_persists_and_skips_provider(app, settings, admin, product, monkeypatch):
    place(admin)
    place(admin)
    calls = []

    def limited(invoice, config, pace):
        calls.append(invoice.address)
        raise RateLimited(120)

    monkeypatch.setattr(Bitcoin, "check", limited)
    run(app)
    assert len(calls) == 1
    other = create_app(settings)
    with other.app_context():
        state = db.session.get(CheckRun, 1)
        assert (state.failed, state.skipped) == (1, 1)
        assert db.session.get(Throttle, "backoff:BTC").until >= time.time() + 110
        with pytest.raises(TooManyRequests):
            start_check(2)
        with pytest.raises(TooManyRequests):
            start_check()


def test_single_and_all_cannot_overlap_across_workers(app, settings, product, client, monkeypatch):
    place(client)
    other = create_app(settings)
    entered, leave = Event(), Event()

    def blocked(*_):
        entered.set()
        assert leave.wait(timeout=10)
        return Receipt(0, 0, 0, 0)

    monkeypatch.setattr(Bitcoin, "check", blocked)
    with app.app_context():
        task = start_check(1)
    try:
        assert entered.wait(timeout=5)
        with other.app_context():
            for order_id in (1, None):
                with pytest.raises(Conflict):
                    start_check(order_id)
    finally:
        leave.set()
        task.join(10)
    assert not task.is_alive()


def test_cancellation_requires_zero_and_releases_once(app, admin, product, monkeypatch):
    location = place(admin, 3)
    url = "/admin/orders/1/cancel"
    confirm = {"confirm": "cancel"}
    assert post_form(admin, url, confirm).status_code == 409
    monkeypatch.setattr(Bitcoin, "check", lambda *_: Receipt(0, 0, 0, 0))
    run(app, 1)
    assert post_form(admin, url, confirm).status_code == 303
    assert post_form(admin, url, confirm).status_code == 409
    assert b"Open wallet" not in admin.get(location, base_url=SHOP).data
    reset_cooldowns(app)
    monkeypatch.setattr(Bitcoin, "check", lambda *_: Receipt(50000, 50000, 1, 6))
    run(app, 1)
    with app.app_context():
        order = db.session.get(Orders, 1)
        assert order.status == Status.cancelled and order.total_received == 50000
        assert not order.reserved
        assert db.session.get(Item, 1).amount == 5
    assert b"Late payment" in admin.get("/admin", base_url=SHOP).data


def test_failed_check_cannot_release_stock(app, admin, product, monkeypatch):
    receipt = place(admin)

    def failed(*args):
        raise KeyError("private response text")

    monkeypatch.setattr(Bitcoin, "check", failed)
    run(app, 1)
    assert post_form(admin, "/admin/orders/1/cancel", {"confirm": "cancel"}).status_code == 409
    assert b"private response text" not in admin.get("/admin", base_url=SHOP).data
    page = admin.get(receipt, base_url=SHOP)
    assert b"Latest check failed" in page.data and b"private response text" not in page.data
    with app.app_context():
        assert db.session.get(Item, 1).amount == 4


def test_interrupted_run_shows_warning_without_automatic_restart(app, admin, product):
    place(admin)
    with app.app_context():
        db.session.get(CheckRun, 1).started = int(time.time()) - 100
        db.session.commit()
    assert b"Check interrupted" in admin.get("/admin", base_url=SHOP).data
    with app.app_context():
        assert db.session.get(Orders, 1).attempted_at is None


@pytest.mark.parametrize(
    "receipt",
    [
        Receipt(99999, 99999, 1, 1),
        Receipt(100, 99999, 1, 10),
        Receipt(99999, 99999, 0, 10),
        Receipt(99999, 99999, 1, 10, 100000),
    ],
)
def test_inconsistent_adapter_snapshot_cannot_mark_paid(app, admin, product, monkeypatch, receipt):
    place(admin)
    monkeypatch.setattr(Bitcoin, "check", lambda *_: receipt)
    run(app, 1)
    with app.app_context():
        order = db.session.get(Orders, 1)
        assert order.status == Status.placed
        assert order.check_error and order.checked_at is None


def test_esplora_spacing_and_retry_after_with_mixed_batch(app, admin, product, monkeypatch):
    import io
    import json

    import requests

    from app.currency.eur_btc import GENESIS

    app.config.update(
        BTC_BACKEND="esplora", BTC_ESPLORA_URL="https://index.invalid/api", API_SPACING=4
    )
    place(admin)
    place(admin)
    place(admin, coin="XMR")

    class Clock:
        now = int(time.time()) + 0.875

        def time(self):
            return self.now

        def sleep(self, duration):
            self.now += duration

    clock = Clock()
    monkeypatch.setattr("app.security.time", clock)
    monkeypatch.setattr("app.utils.order_processing.time", clock)
    requests_at = []

    def endpoint(self, method, url, **kwargs):
        requests_at.append(clock.now)
        assert method == "GET"
        result = requests.Response()
        result.status_code = 200
        if url.endswith("/block-height/0"):
            result.raw = io.BytesIO(GENESIS["main"].encode())
        elif url.endswith("/blocks/tip/height"):
            result.raw = io.BytesIO(b"15000")
        elif len(requests_at) == 3:
            result.status_code = 429
            result.headers["Retry-After"] = "123"
            result.raw = io.BytesIO()
        else:
            stats = {"tx_count": 0, "funded_txo_sum": 0, "spent_txo_sum": 0}
            result.raw = io.BytesIO(
                json.dumps(
                    {"address": url.split("/")[-1], "chain_stats": stats, "mempool_stats": stats}
                ).encode()
            )
        return result

    monkeypatch.setattr(requests.Session, "request", endpoint)
    monkeypatch.setattr(Monero, "check", lambda *_: Receipt(0, 0, 0, 0))
    run(app)
    assert len(requests_at) == 3
    assert requests_at[1] - requests_at[0] == requests_at[2] - requests_at[1] == 4
    assert b"Refresh in" in admin.get("/admin", base_url=SHOP).data
    with app.app_context():
        summary = db.session.get(CheckRun, 1)
        assert (summary.completed, summary.failed, summary.skipped) == (1, 1, 1)
        assert db.session.get(Orders, 3).checked_at
        assert db.session.get(Orders, 2).attempted_at is None
    clock.now = requests_at[-1] + 122.999
    with app.app_context(), pytest.raises(TooManyRequests):
        start_check(2)
    clock.now += 0.002
    assert len(requests_at) == 3
    run(app, 2)
    assert len(requests_at) == 6
    with app.app_context():
        assert db.session.get(Orders, 2).checked_at is not None
