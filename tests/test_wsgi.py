"""Run the production launcher on loopback with two hostnames and synthetic data."""

import fcntl
import os
import re
import socket
import subprocess
import sys
import time

import pytest
import requests
from conftest import ONION, PASSWORD, SHOP, item_values

from app import create_app
from app.settings import ROOT, serialize, write_private

pytestmark = pytest.mark.skipif(
    os.environ.get("ALLIUM_TEST_WSGI") != "1", reason="requires loopback TCP"
)


def csrf(response):
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match, response.status_code
    return match.group(1)


@pytest.fixture
def production(tmp_path, settings, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = tmp_path / "shop.cfg"
    settings.pop("TESTING")
    settings.update(PORT=port, BTC_BACKEND="esplora", BTC_ESPLORA_URL="http://127.0.0.1:1")
    write_private(config, serialize(settings))
    monkeypatch.setenv("ALLIUM_CONFIG", str(config))
    create_app(migrate=True)
    target = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [sys.executable, "run.py"],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 45
        with requests.Session() as probe:
            probe.trust_env = False
            while time.monotonic() < deadline:
                if server.poll() is not None:
                    pytest.fail("Gunicorn failed to start.")
                try:
                    response = probe.get(target + "/", headers={"Host": ONION[7:]}, timeout=3)
                except (requests.ConnectionError, requests.Timeout):
                    time.sleep(0.2)
                    continue
                assert response.status_code == 200 and b"No items" in response.content
                break
            else:
                pytest.fail("Gunicorn did not serve a page within 45 seconds.")
        yield target
    finally:
        server.terminate()
        try:
            _, logs = server.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            _, logs = server.communicate()
        assert PASSWORD not in logs and "Traceback" not in logs


def test_production_wsgi(production, tmp_path):
    with requests.Session() as client:
        client.trust_env = False
        url = production + "/admin"
        assert client.get(url, timeout=10).status_code == 400
        assert client.get(url, headers={"Host": "shop.example"}, timeout=10).status_code == 400
        for site in [SHOP, ONION]:
            scheme, host = site.split("://")
            headers = {"Host": host, "X-Forwarded-Proto": scheme}
            page = client.get(url, headers=headers, timeout=10)
            assert "Master password" in page.text and "Enter local admin" not in page.text
            assert ("; Secure" in page.headers["Set-Cookie"]) == (site == SHOP)

            # This raw connection represents the local reverse proxy. Forward
            # the browser's host-specific cookie on its unencrypted last hop.
            def request(method, path, cookie, fields=None, headers=headers, site=site):
                return client.request(
                    method,
                    production + path,
                    timeout=10,
                    allow_redirects=False,
                    headers={**headers, "Origin": site, "Cookie": cookie.split(";", 1)[0]},
                    data=fields,
                )

            login = request(
                "POST",
                "/admin",
                page.headers["Set-Cookie"],
                {"csrf_token": csrf(page), "master_key": PASSWORD},
            )
            assert login.status_code == 303
            cookie = login.headers["Set-Cookie"]
            assert ("; Secure" in cookie) == (site == SHOP)
            dashboard = request("GET", "/admin", cookie)
            assert dashboard.status_code == 200 and "Check all unpaid" in dashboard.text
            cookie = dashboard.headers.get("Set-Cookie", cookie)
            added = request(
                "POST", "/admin_add", cookie, {"csrf_token": csrf(dashboard), **item_values()}
            )
            assert added.status_code == 303
            assert "Fresh" in client.get(production + "/", headers=headers, timeout=10).text
            # Hold the same kernel lock in a different process than Gunicorn.
            with (tmp_path / "shop.db.checks.lock").open("a") as busy:
                fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
                blocked = request(
                    "POST", "/admin/orders/check", cookie, {"csrf_token": csrf(dashboard)}
                )
                assert blocked.status_code == 409
            started = request(
                "POST", "/admin/orders/check", cookie, {"csrf_token": csrf(dashboard)}
            )
            assert started.status_code == (303 if site == SHOP else 429)
            logged_out = request("POST", "/logout", cookie, {"csrf_token": csrf(dashboard)})
            assert logged_out.status_code == 303
            assert request("GET", "/admin_add", cookie).status_code == 303


@pytest.mark.skipif(os.environ.get("ALLIUM_TEST_NGINX") != "1", reason="requires Nginx and OpenSSL")
def test_reverse_proxy(production, tmp_path):
    """Run the shipped proxy blocks on two private, unprivileged ports."""
    tls_key, tls_cert = tmp_path / "key.pem", tmp_path / "certificate.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-x509",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(tls_key),
            "-out",
            str(tls_cert),
        ],
        check=True,
        capture_output=True,
    )
    with socket.socket() as tls, socket.socket() as tor:
        tls.bind(("127.0.0.1", 0))
        tor.bind(("127.0.0.1", 0))
        tls_port = tls.getsockname()[1]
        tor_port = tor.getsockname()[1]
    onion = ONION.split("://")[1]
    blocks = (ROOT / "deploy/nginx.conf.example").read_text()
    blocks = (
        blocks.replace("listen 443 ssl", f"listen 127.0.0.1:{tls_port} ssl")
        .replace("127.0.0.1:8081", f"127.0.0.1:{tor_port}")
        .replace("http://127.0.0.1:5000", production)
        .replace("/etc/allium/tls/fullchain.pem", str(tls_cert))
        .replace("/etc/allium/tls/privkey.pem", str(tls_key))
        .replace("your-v3-address.onion", onion)
    )
    (tmp_path / "logs").mkdir()
    conf = tmp_path / "nginx.conf"
    conf.write_text("daemon off; master_process off; events {} http {\n" + blocks + "\n}")
    args = [os.environ.get("ALLIUM_NGINX", "nginx"), "-p", str(tmp_path), "-c", str(conf)]
    subprocess.run([*args, "-t"], check=True)
    proxy = subprocess.Popen(args, stdin=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", tls_port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        with requests.Session() as client:
            client.trust_env = False
            client.verify = str(tls_cert)
            for site, port in [(SHOP, tls_port), (ONION, tor_port)]:
                scheme, host = site.split("://")
                base = f"{scheme}://127.0.0.1:{port}"
                other = onion if site == SHOP else "shop.example"
                assert client.get(base + "/", headers={"Host": other}, timeout=5).status_code == 421
                headers = {"Host": host, "X-Forwarded-Proto": "http" if site == SHOP else "https"}
                page = client.get(base + "/admin", headers=headers, timeout=5)
                assert page.status_code == 200 and ("; Secure" in page.headers["Set-Cookie"]) == (
                    site == SHOP
                )
                assert ("Strict-Transport-Security" in page.headers) == (site == SHOP)
                login = client.post(
                    base + "/admin",
                    headers={**headers, "Origin": site},
                    timeout=5,
                    data={"csrf_token": csrf(page), "master_key": PASSWORD},
                    allow_redirects=False,
                )
                assert login.status_code == 303
                assert (
                    b"Check all unpaid"
                    in client.get(base + "/admin", headers=headers, timeout=5).content
                )
    finally:
        proxy.terminate()
        proxy.wait(timeout=10)
