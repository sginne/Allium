"""Offline Monero wallets and one-shot scans with the official view-only wallet."""

import hashlib
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import certifi
from monero.address import Address
from monero.seed import Seed
from nacl.bindings import crypto_core_ed25519_scalar_reduce
from requests.auth import HTTPDigestAuth

from app.utils.http_module import Transport

from .common import Incoming, PaymentError, Wallet, display, summarize, tx_id, unsigned

NETWORKS = {"main": "main", "stage": "stage", "test": "test", "regtest": "main"}
DAEMONS = {"main": "mainnet", "stage": "stagenet", "test": "testnet", "regtest": "fakechain"}


class Monero:
    code = "XMR"
    decimals = 12
    needs_view_key = True

    @staticmethod
    def generate(network):
        # Canonical spend key keeps the 25 word mnemonic interoperable
        # with the official CLI, including its derived view key.
        seed = Seed(crypto_core_ed25519_scalar_reduce(secrets.token_bytes(64)).hex())
        address = str(seed.public_address(NETWORKS[network]))
        return Wallet(address, seed.secret_spend_key(), seed.secret_view_key())

    @staticmethod
    def recover(secret, network, address):
        seed = Seed(secret)
        if (
            str(seed.public_address(NETWORKS[network])) != address
            or seed.secret_spend_key() != secret
        ):
            raise ValueError("Recovery address mismatch.")
        return {"mnemonic": seed.phrase, "spend_key": secret, "view_key": seed.secret_view_key()}

    @staticmethod
    def validate(address, network, view_key):
        try:
            parsed = Address(address)
            if (
                parsed.net == NETWORKS[network]
                and str(parsed) == address
                and view_key
                and parsed.check_private_view_key(view_key)
            ):
                return
        except (ValueError, KeyError, TypeError, UnicodeError):
            pass
        raise PaymentError("Invalid Monero address, view key or network.")

    @classmethod
    def uri(cls, address, units):
        return f"monero:{address}?" + urlencode({"tx_amount": display(units, cls.decimals)})

    @classmethod
    def check(cls, invoice, config, pace):
        cls.validate(invoice.address, invoice.network, invoice.view_key)
        daemon = config["XMR_DAEMON_URL"].rstrip("/")
        node = Transport(
            daemon + "/json_rpc",
            timeout=config["NODE_TIMEOUT"],
            before_request=pace if config.get("FAUCET") else None,
        )
        info = node.rpc("get_info")
        if (
            info["status"] != "OK"
            or info["nettype"] != DAEMONS[invoice.network]
            or info.get("untrusted")
            or (invoice.network != "regtest" and info.get("synchronized") is not True)
        ):
            raise PaymentError("Monero daemon is not synced on the invoice network.")
        height = unsigned(info["height"])
        start = restore_height(node.rpc, height, invoice.created)
        with view_wallet(config, invoice.network) as rpc:
            wallet = rpc(
                "generate_from_keys",
                {
                    "filename": "view",
                    "address": invoice.address,
                    "viewkey": invoice.view_key,
                    "password": secrets.token_hex(32),
                    "restore_height": start,
                },
            )
            if wallet["address"] != invoice.address:
                raise PaymentError("Wrong Monero wallet returned.")
            rpc("refresh", {"start_height": start})
            wallet_height = unsigned(rpc("get_height")["height"])
            if wallet_height < height:
                raise PaymentError("Incomplete Monero wallet scan.")
            transfers = rpc("get_transfers", {"in": True, "pool": True, "account_index": 0})
            return incoming(invoice, transfers, wallet_height)


def restore_height(rpc, height, created):
    """Start well before issuance without assuming an exact block interval."""
    distance = 2160
    while height > distance:
        candidate = height - distance
        result = rpc("get_block_header_by_height", {"height": candidate})
        header = result["block_header"]
        if result["status"] != "OK" or header["height"] != candidate or header["orphan_status"]:
            raise PaymentError("Invalid Monero block header.")
        if unsigned(header["timestamp"]) < created - 2 * 86400:
            return candidate
        distance *= 2
    return 0


def daemon_tls(url):
    """Pin the hostname-verified server certificate for this one wallet process."""
    origin = urlsplit(url)
    if origin.scheme == "http" and origin.hostname in {"127.0.0.1", "localhost", "::1"}:
        return ["--daemon-ssl", "disabled"]
    if origin.scheme != "https":
        raise PaymentError("The Monero daemon requires HTTPS or loopback.")
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        with socket.create_connection((origin.hostname, origin.port), timeout=5) as conn:
            with context.wrap_socket(conn, server_hostname=origin.hostname) as secure:
                fingerprint = hashlib.sha256(secure.getpeercert(binary_form=True)).hexdigest()
    except OSError:
        raise PaymentError("Cannot verify the Monero daemon certificate.") from None
    return ["--daemon-ssl", "enabled", "--daemon-ssl-allowed-fingerprints", fingerprint]


@contextmanager
def view_wallet(config, network):
    """Start an authenticated, loopback-only process for this manual scan.

    A fresh wallet directory prevents a failed scan or a previous order from
    affecting this order. The private spend key never enters the process.
    """
    with tempfile.TemporaryDirectory(prefix="allium-view-") as directory:
        folder = Path(directory)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        password = secrets.token_hex(32)
        settings = folder / "wallet.conf"
        settings.write_text(f"rpc-login=allium:{password}\n")
        binary = shutil.which(config["XMR_WALLET_RPC"])
        if not binary:
            raise PaymentError("Install monero-wallet-rpc or configure its absolute path.")
        args = [
            str(Path(binary).resolve()),
            "--config-file",
            str(settings),
            "--wallet-dir",
            directory,
            "--shared-ringdb-dir",
            str(folder / "rings"),
            "--daemon-address",
            config["XMR_DAEMON_URL"],
            "--rpc-bind-ip",
            "127.0.0.1",
            "--rpc-bind-port",
            str(port),
            "--rpc-ssl",
            "disabled",
            "--no-initial-sync",
            "--no-dns",
            "--untrusted-daemon",
            "--log-file",
            str(folder / "wallet.log"),
            "--max-concurrency",
            "2",
        ]
        args.extend(daemon_tls(config["XMR_DAEMON_URL"]))
        if network in {"test", "stage"}:
            args.append("--" + DAEMONS[network])
        elif network == "regtest":
            # Fakechain activates the latest fork at block 1 (Monero #8600).
            args.append("--allow-mismatched-daemon-version")
        try:
            process = subprocess.Popen(
                args,
                cwd=directory,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": directory},
            )
        except OSError:
            raise PaymentError(
                "Install monero-wallet-rpc or configure its absolute path."
            ) from None
        try:
            wallet = Transport(
                f"http://127.0.0.1:{port}/json_rpc",
                auth=HTTPDigestAuth("allium", password),
                timeout=config["NODE_TIMEOUT"],
            )
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    wallet.rpc("get_version")
                    break
                except PaymentError:
                    time.sleep(0.1)
            else:
                raise PaymentError("Could not start the local Monero wallet.")
            wallet.rpc("auto_refresh", {"enable": False})
            yield wallet.rpc
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def incoming(invoice, transfers, wallet_height):
    if not isinstance(transfers, dict):
        raise PaymentError("Invalid Monero transfer list.")
    payments = {}
    for kind in ("in", "pool"):
        entries = transfers.get(kind, [])
        if not isinstance(entries, list):
            raise PaymentError("Invalid Monero transfer list.")
        for entry in entries:
            if entry["type"] != kind or entry["address"] != invoice.address:
                raise PaymentError("Unexpected Monero transfer.")
            if entry.get("double_spend_seen") is not False:
                raise PaymentError("Monero transfer requires double-spend review.")
            identifier = tx_id(entry["txid"])
            if identifier in payments:
                raise PaymentError("Duplicate Monero transaction.")
            depth = 0
            if kind == "in":
                height = unsigned(entry["height"], wallet_height - 1)
                if not height:
                    raise PaymentError("Invalid Monero block height.")
                depth = min(wallet_height - height, unsigned(entry["confirmations"]))
            payments[identifier] = Incoming(
                unsigned(entry["amount"]), depth, locked=entry.get("locked") is not False
            )
    # A view-only wallet cannot determine spent outputs without key images.
    return summarize(invoice, list(payments.values()))
