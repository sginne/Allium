"""Opt-in tests with isolated local chains. No connections to the real networks."""

import os
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager

import pytest
from conftest import SHOP, item_values, place, post_form

from app import db
from app.crypto import recover_backup
from app.currency.common import Invoice, PaymentError
from app.currency.eur_btc import Bitcoin
from app.currency.eur_xmr import view_wallet
from app.models import Item, Orders, Status
from app.utils.http_module import Transport
from app.utils.order_processing import start_check

pytestmark = pytest.mark.skipif(
    os.environ.get("ALLIUM_TEST_NODES") != "1", reason="local regtest binaries required"
)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def local_node(args, directory, ready):
    with (directory / "node.log").open("w") as log:
        proc = subprocess.Popen(
            args, cwd=directory, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
        )
        try:
            for _ in range(150):
                if proc.poll() is not None:
                    pytest.fail("Test node exited during startup.")
                try:
                    ready()
                    break
                except (PaymentError, OSError):
                    time.sleep(0.1)
            else:
                pytest.fail("Test node did not start.")
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def buy(app, admin, owner, coin, price):
    """Issue a real invoice, then open the owner's encrypted export offline."""
    app.config.update(CHECK_COOLDOWN=1, CHECK_SPACING=1)
    values = item_values(currency="2", coin=coin, price_crypto=price)
    assert post_form(admin, "/admin_add", values).status_code == 303
    receipt = place(admin, 1, coin)
    backup = post_form(admin, "/admin/orders/1/backup")
    keys = recover_backup(owner[0], backup.data)
    assert keys["address"].encode() in admin.get(receipt, base_url=SHOP).data
    assert keys["network"] == "regtest"
    return keys


def check_payment(app, expected, *, batch=False):
    """Run the same one-shot worker as the admin buttons, including database writes."""
    with app.app_context():
        attempted = db.session.get(Orders, 1).attempted_at
        if attempted:
            time.sleep(max(0, attempted + 1.01 - time.time()))
        worker = start_check(None if batch else 1)
    worker.join(120)
    assert not worker.is_alive()
    with app.app_context():
        order = db.session.get(Orders, 1)
        assert order.checked_at and not order.check_error, order.check_error
        assert order.status == expected
        assert db.session.get(Item, 1).amount == 4
        return order


def test_bitcoin_core(tmp_path, app, admin, owner):
    port = free_port()
    cookie = tmp_path / "regtest" / ".cookie"
    node = f"http://127.0.0.1:{port}"
    # Creating and importing wallets can take longer than a normal payment query.
    setup_timeout = 60

    def rpc(method, params=None):
        credentials = tuple(cookie.read_text().strip().split(":", 1))
        return Transport(node, auth=credentials, timeout=setup_timeout).rpc(method, params)

    with local_node(
        [
            "bitcoind",
            "-regtest",
            f"-datadir={tmp_path}",
            "-blockfilterindex=1",
            f"-rpcport={port}",
            "-listen=0",
            "-dnsseed=0",
            "-discover=0",
            "-connect=0",
            "-fallbackfee=0.0002",
        ],
        tmp_path,
        lambda: rpc("getblockchaininfo"),
    ):
        rpc("createwallet", ["sender"])
        miner = rpc("getnewaddress")
        rpc("generatetoaddress", [101, miner])
        config = {
            "BTC_BACKEND": "core",
            "BTC_RPC_URL": node,
            "BTC_RPC_COOKIE": str(cookie),
            "NODE_TIMEOUT": 30,
        }
        app.config.update(config, BTC_NETWORK="regtest", BTC_CONFIRMATIONS=2)
        keys = buy(app, admin, owner, "BTC", "0.0015")
        invoice = check_payment(app, Status.placed)
        assert invoice.price_atomic == 150000 and invoice.total_received == 0
        rpc("sendtoaddress", [keys["address"], "0.0015"])
        pending = check_payment(app, Status.partially_paid)
        assert pending.total_received == invoice.price_atomic and not pending.confirmed_received
        rpc("generatetoaddress", [1, miner])
        assert check_payment(app, Status.partially_paid).confirmations == 1
        rpc("generatetoaddress", [1, miner])
        assert (
            check_payment(app, Status.fully_paid, batch=True).confirmed_received
            == invoice.price_atomic
        )

        # Independently derive the address with Core, then spend in a separate
        # regtest wallet using the exported WIF. No spend RPC in application code.
        descriptor = f"pkh({keys['wif']})"
        info = rpc("getdescriptorinfo", [descriptor])
        assert rpc("deriveaddresses", [info["descriptor"]]) == [keys["address"]]
        rpc("createwallet", ["recipient", False, True])
        auth = tuple(cookie.read_text().strip().split(":", 1))
        recipient = Transport(node + "/wallet/recipient", auth=auth, timeout=setup_timeout)
        imported = recipient.rpc(
            "importdescriptors",
            [
                [
                    {
                        "desc": descriptor + "#" + info["checksum"],
                        "timestamp": 0,
                    }
                ]
            ],
        )
        assert imported[0]["success"]
        recipient.rpc("sendtoaddress", [miner, "0.0015", "", "", True])
        rpc("generatetoaddress", [1, miner])
        swept = check_payment(app, Status.fully_paid)
        assert swept.final_balance == 0 and swept.confirmed_received == invoice.price_atomic

        # A mining pool could send an immature coinbase directly to the order.
        address = Bitcoin.generate("regtest").address
        reward = Invoice("BTC", "regtest", address, 150000, 2, int(time.time()))
        rpc("generatetoaddress", [1, address])
        rpc("generatetoaddress", [2, miner])
        immature = Bitcoin.check(reward, config, None)
        assert immature.total >= reward.amount
        assert immature.confirmations == 3 and not immature.confirmed
        rpc("generatetoaddress", [97, miner])
        boundary = Bitcoin.check(reward, config, None)
        assert boundary.total == immature.total
        assert boundary.confirmations == 100 and not boundary.confirmed
        rpc("generatetoaddress", [1, miner])
        assert Bitcoin.check(reward, config, None).confirmed == immature.total


def test_monero_wallet(tmp_path, app, admin, owner):
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    node = Transport(url + "/json_rpc", timeout=60)
    binaries = os.environ.get("ALLIUM_MONERO_BIN")
    daemon = shutil.which("monerod", path=binaries)
    config = {
        "XMR_DAEMON_URL": url,
        "XMR_WALLET_RPC": shutil.which("monero-wallet-rpc", path=binaries),
        "NODE_TIMEOUT": 60,
    }
    assert config["XMR_WALLET_RPC"] and daemon
    with local_node(
        [
            daemon,
            "--regtest",
            "--offline",
            "--fixed-difficulty",
            "1",
            "--data-dir",
            str(tmp_path),
            "--log-file",
            str(tmp_path / "monerod.log"),
            "--no-zmq",
            "--disable-dns-checkpoints",
            "--check-updates",
            "disabled",
            "--rpc-bind-ip",
            "127.0.0.1",
            "--rpc-bind-port",
            str(port),
            "--max-concurrency",
            "2",
            "--non-interactive",
        ],
        tmp_path,
        lambda: node.rpc("get_info"),
    ):
        app.config.update(config, XMR_NETWORK="regtest")
        recovery = buy(app, admin, owner, "XMR", "1")
        with view_wallet(config, "regtest") as rpc:
            rpc("create_wallet", {"filename": "miner", "language": "English"})
            miner = rpc("get_address")["address"]
            node.rpc("generateblocks", {"amount_of_blocks": 80, "wallet_address": miner})
            rpc("refresh")
            invoice = check_payment(app, Status.placed)
            assert invoice.total_received == 0 and invoice.price_atomic == 10**12
            rpc(
                "transfer",
                {
                    "destinations": [
                        {"address": recovery["address"], "amount": invoice.price_atomic}
                    ]
                },
            )
            pending = check_payment(app, Status.partially_paid)
            assert (
                pending.total_received == invoice.price_atomic and pending.confirmed_received == 0
            )
            node.rpc("generateblocks", {"amount_of_blocks": 1, "wallet_address": miner})
            receipt = check_payment(app, Status.partially_paid)
            assert (
                receipt.total_received == invoice.price_atomic and receipt.confirmed_received == 0
            )
            node.rpc("generateblocks", {"amount_of_blocks": 10, "wallet_address": miner})
            receipt = check_payment(app, Status.fully_paid, batch=True)
            assert receipt.confirmed_received == invoice.price_atomic
        with view_wallet(config, "regtest") as recipient:
            restored = recipient(
                "restore_deterministic_wallet",
                {
                    "filename": "recipient",
                    "seed": recovery["mnemonic"],
                    "restore_height": 0,
                },
            )
            assert restored["address"] == recovery["address"]
            recipient("refresh")
            assert recipient("get_balance")["unlocked_balance"] == invoice.price_atomic
            recipient("sweep_all", {"address": miner})
            node.rpc("generateblocks", {"amount_of_blocks": 1, "wallet_address": miner})
        assert check_payment(app, Status.fully_paid).confirmed_received == invoice.price_atomic
