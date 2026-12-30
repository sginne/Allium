import time
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from email.utils import formatdate
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from app.currency.common import (
    Incoming,
    Invoice,
    PaymentError,
    RateLimited,
    atomic,
    display,
    summarize,
)
from app.currency.eur_btc import GENESIS, Bitcoin, core_history, esplora_history
from app.currency.eur_xmr import Monero, incoming, restore_height
from app.utils.http_module import Transport, retry_seconds, validate_url


@pytest.fixture
def invoice():
    return Invoice("BTC", "main", Bitcoin.generate("main").address, 100, 3, 1700000000)


def test_atomic_units_and_round_trip():
    for decimals in (8, 12):
        for size in (0, 1, 21, 100000000, 1999999999, 2**63 - 1):
            assert atomic(display(size, decimals), decimals) == size
    assert atomic(Decimal("0.000000000001"), 12) == 1
    for invalid in ("-1", "NaN", "Infinity", "0.000000001", "-Infinity", "1e-999999999", 0.1, True):
        with pytest.raises(ValueError):
            atomic(invalid, 8)


def test_per_transfer_thresholds_and_unconfirmed_dust(invoice):
    receipt = summarize(invoice, [Incoming(1, 0), Incoming(40, 4), Incoming(60, 3)])
    assert receipt.confirmed == 100 and receipt.total == 101 and receipt.confirmations == 3
    assert summarize(invoice, [Incoming(100, 2)]).confirmed == 0
    assert summarize(invoice, [Incoming(50, 5), Incoming(50, 1)]).confirmed == 50
    assert summarize(invoice, []).total == 0
    with pytest.raises(PaymentError):
        summarize(replace(invoice, amount=0), [])
    for payment in (Incoming(-1, 1), Incoming(True, 1), Incoming(1, -1), Incoming(1, 1.0)):
        with pytest.raises(PaymentError):
            summarize(invoice, [payment])


@pytest.mark.parametrize(
    "adapter,scheme,parameter", [(Bitcoin, "bitcoin", "amount"), (Monero, "monero", "tx_amount")]
)
def test_payment_uri_integrity_and_address_validation(adapter, scheme, parameter):
    main, other = adapter.generate("main"), adapter.generate("test")
    link = urlsplit(adapter.uri(main.address, 1))
    assert link.scheme == scheme and link.path == main.address
    assert parse_qs(link.query) == {parameter: [display(1, adapter.decimals)]}
    extra = [main.view_key] if adapter is Monero else []
    adapter.validate(main.address, "main", *extra)
    for value in (main.address[:-1], main.address + "1", other.address, "../address", ""):
        with pytest.raises(PaymentError):
            adapter.validate(value, "main", *extra)
    if adapter is Monero:
        with pytest.raises(PaymentError):
            adapter.validate(main.address, "main", other.view_key)
    with pytest.raises(ValueError):
        adapter.recover(main.secret, "main", other.address)


@pytest.fixture
def core_tip():
    return {
        "chain": "main",
        "blocks": 100,
        "initialblockdownload": False,
        "bestblockhash": "b" * 64,
    }


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"filter": "00"},
        {"header": "a" * 64, "filter": ""},
        {"header": "a" * 64, "filter": "0"},
    ],
)
def test_core_missing_tip_filter_cannot_be_treated_as_zero(invoice, core_tip, response):
    def rpc(method, params=None):
        if method == "getblockchaininfo":
            return core_tip
        if method == "getblockfilter":
            assert params == [core_tip["bestblockhash"], "basic"]
            return response
        pytest.fail("Cannot trust an empty scan while the block filter index is behind.")

    with pytest.raises(PaymentError, match="filter"):
        core_history(invoice, rpc)


def test_core_rolls_up_outputs_and_ignores_outgoing_spend(invoice, core_tip):
    tx = "a" * 64
    output = {
        "type": "receive",
        "txid": tx,
        "output_spk": {"address": invoice.address},
        "amount": Decimal("0.00000050"),
        "height": 98,
        "blockhash": "block",
        "vout": 1,
    }
    calls = {
        "getblockchaininfo": core_tip,
        "getblockfilter": {"header": "c" * 64, "filter": "00"},
        "scanblocks": {
            "completed": True,
            "from_height": 0,
            "to_height": 100,
            "relevant_blocks": ["block"],
        },
        "getdescriptoractivity": {
            "activity": [
                output,
                {**output, "vout": 2},
                {
                    "type": "spend",
                    "prevout_txid": tx,
                    "prevout_vout": 1,
                    "prevout_spk": {"address": invoice.address},
                },
            ]
        },
        "getblockhash": core_tip["bestblockhash"],
        "gettxout": {
            "confirmations": 3,
            "coinbase": False,
            "scriptPubKey": {"address": invoice.address},
            "value": output["amount"],
        },
    }

    sequence = []

    def rpc(method, params=None):
        sequence.append(method)
        return calls[method]

    receipt = core_history(invoice, rpc)
    assert sequence[:3] == ["getblockchaininfo", "getblockfilter", "scanblocks"]
    assert receipt.confirmed == 100 and receipt.balance == 50 and receipt.transactions == 1
    calls["getblockhash"] = "reorg"
    with pytest.raises(PaymentError):
        core_history(invoice, rpc)
    calls["getblockhash"] = core_tip["bestblockhash"]
    calls["getdescriptoractivity"]["activity"] = [output]
    calls["gettxout"]["coinbase"] = True
    assert core_history(invoice, rpc).confirmed == 0
    calls["gettxout"]["confirmations"] = 1
    with pytest.raises(PaymentError, match="Inconsistent Bitcoin output"):
        core_history(invoice, rpc)
    calls["getdescriptoractivity"]["activity"].append(output)
    with pytest.raises(PaymentError):
        core_history(invoice, rpc)
    calls["scanblocks"]["completed"] = False
    with pytest.raises(PaymentError):
        core_history(invoice, rpc)


def test_esplora_paginates_and_reconciles_spent_vs_incoming(invoice):
    path = "/address/" + invoice.address
    transactions = [
        {
            "txid": f"{i:064x}",
            "status": {"block_height": 100 - i, "confirmed": True},
            "vin": [{"is_coinbase": False}],
            "vout": [
                {"scriptpubkey_address": invoice.address, "value": 4},
                {"scriptpubkey_address": "someone else", "value": 2000000},
            ],
        }
        for i in range(27)
    ]
    values = {
        "/block-height/0": GENESIS["main"],
        "/blocks/tip/height": 100,
        path: {
            "address": invoice.address,
            "chain_stats": {"tx_count": 27, "spent_txo_sum": 105, "funded_txo_sum": 108},
            "mempool_stats": {"tx_count": 1, "spent_txo_sum": 0, "funded_txo_sum": 8},
        },
        path + "/txs/chain": transactions[:25],
        path + "/txs/chain/" + transactions[24]["txid"]: transactions[25:],
    }

    class Endpoint:
        def request(self, route, **kwargs):
            return values[route]

    with pytest.raises(PaymentError, match="network"):
        esplora_history(replace(invoice, network="signet"), Endpoint())
    receipt = esplora_history(invoice, Endpoint())
    assert receipt.confirmed == 100 and receipt.total == 116 and receipt.balance == 11
    assert receipt.confirmations == 3
    transactions[12]["vin"][0]["is_coinbase"] = True
    assert esplora_history(invoice, Endpoint()).confirmed == 96
    transactions[12]["vin"][0]["is_coinbase"] = False
    values[path]["chain_stats"]["funded_txo_sum"] = 109
    with pytest.raises(PaymentError):
        esplora_history(invoice, Endpoint())
    values[path]["chain_stats"]["funded_txo_sum"] = 108
    transactions[12]["status"]["block_height"] = 101
    with pytest.raises(PaymentError):
        esplora_history(invoice, Endpoint())


def test_xmr_counts_only_unlocked_receipts(invoice):
    invoice = replace(invoice, currency="XMR", required=10)
    incoming_tx = {
        "txid": "a" * 64,
        "address": invoice.address,
        "type": "in",
        "amount": 55,
        "confirmations": 11,
        "height": 100,
        "double_spend_seen": False,
        "unlock_time": 0,
        "locked": False,
    }
    recent = {**incoming_tx, "txid": "b" * 64, "amount": 45, "height": 102}
    pool = {**incoming_tx, "txid": "c" * 64, "amount": 25, "type": "pool", "height": 0}
    history = {"in": [incoming_tx, recent], "pool": [pool]}
    first = incoming(invoice, history, 111)
    assert first.total == 125 and first.confirmed == 55 and first.confirmations == 9
    assert incoming(invoice, history, 112).confirmed == 100
    recent["locked"] = True
    assert incoming(invoice, history, 112).confirmed == 55
    assert incoming(invoice, history, 112).balance is None
    for invalid in (
        {"double_spend_seen": True},
        {"address": "other"},
        {"txid": "a" * 64},
        {"amount": 1.2},
        {"height": 140},
        {"type": "out"},
    ):
        with pytest.raises(PaymentError):
            incoming(invoice, {"in": [incoming_tx, {**recent, **invalid}]}, 112)


def test_restore_height_precedes_invoice(invoice):
    def rpc(method, params):
        assert method == "get_block_header_by_height"
        return {
            "status": "OK",
            "block_header": {
                "height": params["height"],
                "orphan_status": False,
                "timestamp": invoice.created - (10000 - params["height"]) * 60,
            },
        }

    height = restore_height(rpc, 10000, invoice.created)
    assert 0 < height < 10000 - 2880
    assert restore_height(rpc, 800, invoice.created) == 0


def test_monero_scan_uses_only_view_key_and_rejects_incomplete_scans(monkeypatch):
    wallet = Monero.generate("stage")
    invoice = Invoice("XMR", "stage", wallet.address, 100, 10, 1700000000, wallet.view_key)
    config = {"XMR_DAEMON_URL": "http://127.0.0.1:38081", "NODE_TIMEOUT": 30}
    info = {"status": "OK", "height": 500, "synchronized": True, "nettype": "stagenet"}
    height = {"height": 500}
    calls = []

    def daemon_rpc(self, method, params=None):
        assert self.url == "http://127.0.0.1:38081/json_rpc"
        assert method == "get_info" and params is None
        return info

    @contextmanager
    def view_wallet(settings, network):
        assert network == "stage"

        def wallet_rpc(method, params=None):
            calls.append(method)
            if method == "generate_from_keys":
                assert set(params) == {
                    "filename",
                    "address",
                    "viewkey",
                    "password",
                    "restore_height",
                }
                assert params["address"] == invoice.address and params["viewkey"] == wallet.view_key
                assert params["restore_height"] == 0
                return {"address": invoice.address}
            if method == "refresh":
                assert params == {"start_height": 0}
                return {}
            if method == "get_height":
                return height
            assert method == "get_transfers"
            assert params == {"in": True, "pool": True, "account_index": 0}
            return {}

        yield wallet_rpc

    monkeypatch.setattr(Transport, "rpc", daemon_rpc)
    monkeypatch.setattr("app.currency.eur_xmr.view_wallet", view_wallet)
    assert Monero.check(invoice, config, None).total == 0
    assert calls == ["generate_from_keys", "refresh", "get_height", "get_transfers"]
    height["height"] -= 1
    with pytest.raises(PaymentError, match="Incomplete"):
        Monero.check(invoice, config, None)
    assert calls[-1] == "get_height"
    calls.clear()
    for key, value in (("synchronized", False), ("nettype", "mainnet"), ("untrusted", True)):
        with monkeypatch.context() as change:
            change.setitem(info, key, value)
            with pytest.raises(PaymentError, match="not synced"):
                Monero.check(invoice, config, None)
    assert not calls


def test_transport_enforces_backoff_socks_and_no_redirects(monkeypatch):
    calls = []

    def too_many(session, *args, **kwargs):
        calls.append((session.trust_env, session.proxies["https"], kwargs["allow_redirects"]))
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "300"
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.Session, "request", too_many)
    proxy = "socks5h://127.0.0.1:9050"
    with pytest.raises(RateLimited) as result:
        Transport("https://provider.example", proxy=proxy).request()
    assert result.value.seconds == 300
    assert calls == [(False, proxy, False)]
    assert retry_seconds(None) == 60
    assert retry_seconds(formatdate(time.time() + 180, usegmt=True)) >= 179
    for url in (
        "http://example.org",
        "http://example.onion",
        "ftp://example.com",
        "https://name:pass@example.com",
    ):
        with pytest.raises(ValueError):
            validate_url(url)
    validate_url("http://example.onion", proxy=proxy)
