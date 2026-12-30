"""Local P2PKH generation and incoming BTC history, independent of custody."""

import hashlib
import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode

import base58
from coincurve import PrivateKey

from app.utils.http_module import Transport

from .common import Incoming, PaymentError, Wallet, atomic, display, summarize, tx_id, unsigned

# Testnet, regtest and Signet share address prefixes. Verify the actual
# network even when a server accepts a valid address belonging to another.
GENESIS = {
    "main": "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f",
    "test": "000000000933ea01ad0ee984209779baaec3ced90fa3f408719526f8d77f4943",
    "signet": "00000008819873e925422c1ff0f99f7cc9bbb232af63a077a480a3633bee1ef6",
    "regtest": "0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206",
}
COINBASE_MATURITY = 100


def prefixes(network):
    if network == "main":
        return b"\x00", b"\x80"
    if network in ("test", "regtest", "signet"):
        return b"\x6f", b"\xef"
    raise ValueError("Unknown Bitcoin network")


def wallet_from_key(key, network, *, compressed):
    address_prefix, wif_prefix = prefixes(network)
    public = key.public_key.format(compressed=compressed)
    identifier = hashlib.new("ripemd160", hashlib.sha256(public).digest()).digest()
    address = base58.b58encode_check(address_prefix + identifier).decode("ascii")
    encoded = wif_prefix + key.secret + (b"\x01" if compressed else b"")
    return Wallet(address, base58.b58encode_check(encoded).decode("ascii"))


class Bitcoin:
    code = "BTC"
    decimals = 8
    needs_view_key = False

    @staticmethod
    def generate(network):
        return wallet_from_key(PrivateKey(), network, compressed=True)

    @staticmethod
    def legacy_wallet(secret_hex, address):
        # Original Allium used an uncompressed key. Compressed WIF would
        # recover a different address even for exactly the same secret.
        raw = bytes.fromhex(secret_hex)
        if len(raw) != 32:
            raise ValueError("Invalid legacy key.")
        wallet = wallet_from_key(PrivateKey(raw), "main", compressed=False)
        if wallet.address != address:
            raise ValueError("Legacy key does not match the stored address.")
        return wallet

    @staticmethod
    def recover(secret, network, address):
        _, expected = prefixes(network)
        payload = base58.b58decode_check(secret)
        compressed = len(payload) == 34 and payload[-1] == 1
        if payload[:1] != expected or (len(payload) != 33 and not compressed):
            raise ValueError("Invalid WIF.")
        wallet = wallet_from_key(PrivateKey(payload[1:33]), network, compressed=compressed)
        if wallet.address != address or wallet.secret != secret:
            raise ValueError("Recovery address mismatch.")
        return {"wif": secret}

    @staticmethod
    def validate(address, network):
        try:
            payload = base58.b58decode_check(address)
            if (
                len(payload) == 21
                and payload[:1] == prefixes(network)[0]
                and base58.b58encode_check(payload).decode("ascii") == address
            ):
                return
        except (ValueError, TypeError, UnicodeError):
            pass
        raise PaymentError("Invalid Bitcoin address or network.")

    @classmethod
    def uri(cls, address, units):
        return f"bitcoin:{address}?" + urlencode({"amount": display(units, cls.decimals)})

    @classmethod
    def check(cls, invoice, config, pace):
        cls.validate(invoice.address, invoice.network)
        if config["BTC_BACKEND"] == "esplora":
            http = Transport(
                config["BTC_ESPLORA_URL"],
                proxy=config["SOCKS_PROXY"],
                timeout=config["HTTP_TIMEOUT"],
                before_request=pace,
            )
            return esplora_history(invoice, http)
        http = Transport(
            config["BTC_RPC_URL"], auth=cls.credentials(config), timeout=config["NODE_TIMEOUT"]
        )
        return core_history(invoice, http.rpc)

    @staticmethod
    def credentials(config):
        cookie_file = config.get("BTC_RPC_COOKIE")
        if cookie_file:
            try:
                credentials = Path(cookie_file).expanduser().read_text().strip()
            except (OSError, UnicodeError):
                raise PaymentError("Bitcoin Core authentication file unavailable.") from None
        else:
            credentials = config["BTC_RPC_AUTH"]
        user, _, password = credentials.partition(":")
        if not user or not password:
            raise PaymentError("Configure local Bitcoin Core authentication.")
        return user, password


def _scan_start(rpc, tip, created):
    # Search backwards until well before creation, including for migrated
    # invoices. Do not query chain data when issuing a new address.
    distance = 432
    while tip > distance:
        height = tip - distance
        header = rpc("getblockheader", [rpc("getblockhash", [height])])
        if unsigned(header["mediantime"]) < created - 2 * 86400:
            return height
        distance *= 2
    return 0


def _require_tip_filter(rpc, block_hash):
    # Core updates its filter index asynchronously. scanblocks can report a
    # completed, empty range while those filters are missing. getblockfilter
    # synchronizes with the index and reads the exact tip we intend to scan.
    result = rpc("getblockfilter", [block_hash, "basic"])
    if isinstance(result, dict):
        header, data = result.get("header"), result.get("filter")
        if (
            isinstance(header, str)
            and re.fullmatch(r"[0-9a-f]{64}", header)
            and isinstance(data, str)
            and len(data) % 2 == 0
            and re.fullmatch(r"[0-9a-f]+", data)
        ):
            return
    raise PaymentError("Bitcoin Core did not return a valid filter for the selected tip.")


def core_history(invoice, rpc):
    info = rpc("getblockchaininfo")
    if info["chain"] != invoice.network or info["initialblockdownload"] is not False:
        raise PaymentError("Bitcoin Core is not synced on the invoice network.")
    tip = unsigned(info["blocks"])
    start = _scan_start(rpc, tip, invoice.created)
    descriptor = [f"addr({invoice.address})"]
    _require_tip_filter(rpc, info["bestblockhash"])
    scan = rpc("scanblocks", ["start", descriptor, start, tip])
    if scan["completed"] is not True or scan["from_height"] != start or scan["to_height"] != tip:
        raise PaymentError("Incomplete Bitcoin Core scan.")
    blocks = scan["relevant_blocks"]
    if not isinstance(blocks, list) or len(blocks) > 2000:
        raise PaymentError("Unexpected Bitcoin history size.")
    result = rpc("getdescriptoractivity", [blocks, descriptor, True])
    outputs = {}
    spent = set()
    for event in result["activity"]:
        if event["type"] == "spend":
            if event["prevout_spk"]["address"] != invoice.address:
                raise PaymentError("Unexpected Bitcoin input.")
            spent.add((tx_id(event["prevout_txid"]), unsigned(event["prevout_vout"])))
            continue
        if event["type"] != "receive" or event["output_spk"]["address"] != invoice.address:
            raise PaymentError("Unexpected Bitcoin output.")
        key = (tx_id(event["txid"]), unsigned(event["vout"]))
        if key in outputs:
            raise PaymentError("Duplicate Bitcoin output.")
        depth = 0
        if "height" in event or "blockhash" in event:
            if event["blockhash"] not in blocks:
                raise PaymentError("Unrecognized block.")
            depth = tip - unsigned(event["height"], tip) + 1
        outputs[key] = (atomic(event["amount"], Bitcoin.decimals), depth)
    if not spent.issubset(outputs):
        raise PaymentError("Incomplete Bitcoin history.")

    by_tx = {}
    balance = 0
    for key, (amount, depth) in outputs.items():
        tx, index = key
        previous = by_tx.get(tx, Incoming(0, depth))
        if previous.depth != depth:
            raise PaymentError("Inconsistent Bitcoin transaction.")
        locked = previous.locked
        # getdescriptoractivity does not identify mining rewards. An immature
        # coinbase cannot have a confirmed spend. Check one recent UTXO per tx.
        if tx not in by_tx and key not in spent and 0 < depth <= COINBASE_MATURITY:
            output = rpc("gettxout", [tx, index, False])
            if (
                not output
                or type(output["coinbase"]) is not bool
                or unsigned(output["confirmations"]) < depth
                or output["scriptPubKey"]["address"] != invoice.address
                or atomic(output["value"], Bitcoin.decimals) != amount
            ):
                raise PaymentError("Inconsistent Bitcoin output.")
            locked = output["coinbase"]
        if amount:
            by_tx[tx] = Incoming(previous.amount + amount, depth, locked=locked)
        if key not in spent:
            balance += amount
    if rpc("getblockhash", [tip]) != info["bestblockhash"]:
        raise PaymentError("Bitcoin chain changed during the scan.")
    return summarize(invoice, list(by_tx.values()), balance)


def esplora_history(invoice, http):
    """Cross-check paginated history against chain and mempool totals."""
    if http.request("/block-height/0", plain=True) != GENESIS[invoice.network]:
        raise PaymentError("Esplora network does not match the invoice.")
    path = "/address/" + invoice.address
    tip = unsigned(http.request("/blocks/tip/height"))
    stats = http.request(path)
    if stats["address"] != invoice.address:
        raise PaymentError("Wrong address in Bitcoin response.")
    chain, pending = stats["chain_stats"], stats["mempool_stats"]
    mined = unsigned(chain["funded_txo_sum"])
    waiting = unsigned(pending["funded_txo_sum"])
    spent = unsigned(chain["spent_txo_sum"]) + unsigned(pending["spent_txo_sum"])
    remaining = unsigned(chain["tx_count"], 2500)
    payments = []
    seen = set()
    cursor = ""
    while remaining:
        page = http.request(path + "/txs/chain" + cursor)
        if not isinstance(page, list) or not 1 <= len(page) <= min(25, remaining):
            raise PaymentError("Incomplete or changed Bitcoin history.")
        for transaction in page:
            identifier = tx_id(transaction["txid"])
            status = transaction["status"]
            if identifier in seen or status["confirmed"] is not True:
                raise PaymentError("Inconsistent Bitcoin transaction history.")
            seen.add(identifier)
            depth = tip - unsigned(status["block_height"], tip) + 1
            amount = sum(
                unsigned(output["value"])
                for output in transaction["vout"]
                if output.get("scriptpubkey_address") == invoice.address
            )
            if amount:
                coinbase = transaction["vin"][0]["is_coinbase"]
                if type(coinbase) is not bool:
                    raise PaymentError("Invalid Bitcoin input.")
                payments.append(
                    Incoming(amount, depth, locked=coinbase and depth <= COINBASE_MATURITY)
                )
        remaining -= len(page)
        cursor = "/" + identifier
    if sum(payment.amount for payment in payments) != mined:
        raise PaymentError("Bitcoin totals changed during the scan.")
    if waiting:
        payments.append(Incoming(waiting, 0))
    receipt = summarize(invoice, payments, mined + waiting - spent)
    return replace(receipt, transactions=len(seen) + unsigned(pending["tx_count"]))
