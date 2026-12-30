"""Separate the merchant's offline spending key from the shop's data key."""

import base64
import json

from nacl.public import PrivateKey, PublicKey, SealedBox
from nacl.secret import SecretBox

from app.currency.registry import CURRENCIES


def owner_keys():
    key = PrivateKey.generate()
    return bytes(key).hex(), bytes(key.public_key).hex()


def wallet_backup(public_key, coin, network, wallet, created):
    payload = json.dumps(
        {
            "version": 1,
            "currency": coin,
            "network": network,
            "address": wallet.address,
            "created": created,
            "secret": wallet.secret,
        }
    ).encode()
    encrypted = SealedBox(PublicKey(bytes.fromhex(public_key))).encrypt(payload)
    return base64.b64encode(encrypted).decode("ascii")


def recover_backup(private_key, backup):
    box = SealedBox(PrivateKey(bytes.fromhex(private_key)))
    data = json.loads(box.decrypt(base64.b64decode(backup, validate=True)))
    if data["version"] != 1:
        raise ValueError("Unsupported backup version.")
    adapter = CURRENCIES[data["currency"]]
    keys = adapter.recover(data.pop("secret"), data["network"], data["address"])
    return {**data, **keys}


def protect(key, address, fields):
    plaintext = json.dumps([address, fields]).encode()
    return bytes(SecretBox(bytes.fromhex(key)).encrypt(plaintext))


def reveal(key, address, ciphertext):
    wallet, fields = json.loads(SecretBox(bytes.fromhex(key)).decrypt(ciphertext))
    if wallet != address:
        raise ValueError("Order data belongs to another wallet.")
    return fields
