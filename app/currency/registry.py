"""Adapters permitted for checkout and recovery, including disabled currencies."""

from .eur_btc import Bitcoin
from .eur_xmr import Monero

CURRENCIES = {adapter.code: adapter for adapter in (Bitcoin, Monero)}
