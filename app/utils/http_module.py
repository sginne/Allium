"""Bounded JSON transport for payment nodes and optional public endpoints."""

import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

from app.currency.common import PaymentError, RateLimited


def validate_url(url, *, local=False, proxy=None):
    parsed = urlsplit(url)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    onion = (parsed.hostname or "").endswith(".onion")
    if (
        not parsed.hostname
        or parsed.port == 0
        or "\\" in url
        or any(c.isspace() for c in url)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.scheme not in {"https", "http"}
        or (local and not loopback)
        or (not loopback and not onion and parsed.scheme != "https")
        or (onion and not proxy)
    ):
        raise ValueError("Use a local node, HTTPS or an onion address with SOCKS5h.")
    if proxy:
        target = urlsplit(proxy)
        if (
            target.scheme != "socks5h"
            or not target.hostname
            or not target.port
            or target.path not in ("", "/")
            or target.query
            or target.fragment
        ):
            raise ValueError("Use socks5h:// with a host and port for remote DNS.")


def retry_seconds(value):
    if value and value.isdigit() and len(value) <= 10:
        return max(1, int(value))
    try:
        until = parsedate_to_datetime(value)
        return max(1, int((until - datetime.now(UTC)).total_seconds()) + 1)
    except (ValueError, TypeError, OverflowError):
        return 60


class Transport:
    def __init__(self, url, *, auth=None, timeout=15, proxy=None, before_request=None):
        validate_url(url, proxy=proxy)
        self.url = url.rstrip("/")
        self.auth = auth
        self.timeout = timeout
        self.proxy = proxy
        self.before_request = before_request

    def request(self, path="", *, payload=None, plain=False):
        if self.before_request:
            self.before_request()
        deadline = time.monotonic() + self.timeout
        try:
            with requests.Session() as session:
                # A node cookie, local RPC or Tor request must never follow an
                # ambient proxy, .netrc credentials, or an HTTP redirect.
                session.trust_env = False
                if self.proxy:
                    session.proxies.update(http=self.proxy, https=self.proxy)
                with session.request(
                    "POST" if payload is not None else "GET",
                    self.url + path,
                    json=payload,
                    auth=self.auth,
                    allow_redirects=False,
                    stream=True,
                    timeout=(5, self.timeout),
                    headers={"Accept-Encoding": "identity"},
                ) as response:
                    if response.status_code == 429 or (
                        response.status_code == 503 and "Retry-After" in response.headers
                    ):
                        raise RateLimited(retry_seconds(response.headers.get("Retry-After")))
                    if response.status_code != 200:
                        raise PaymentError("Payment service unavailable.")
                    body = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        body.extend(chunk)
                        if len(body) > 8 * 1024 * 1024 or time.monotonic() > deadline:
                            raise PaymentError("Response exceeded the size or time limit.")
                    if plain:
                        return body.decode("ascii").strip()
                    return json.loads(body, parse_float=Decimal)
        except (requests.RequestException, ValueError, RecursionError, OSError):
            raise PaymentError("Invalid response or connection failure.") from None

    def rpc(self, method, params=None):
        result = self.request(
            payload={
                "jsonrpc": "2.0",
                "id": "allium",
                "method": method,
                "params": {} if params is None else params,
            }
        )
        if (
            not isinstance(result, dict)
            or result.get("id") != "allium"
            or result.get("error")
            or "result" not in result
        ):
            raise PaymentError("The local node reported an RPC error.")
        return result["result"]
