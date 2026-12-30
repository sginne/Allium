import io
from pathlib import Path

import pytest
from conftest import ONION, PASSWORD, SHOP, field, item_values, post_form, sign_in
from PIL import Image

from app import create_app, db
from app import settings as config
from app.models import Item, Picture


def test_production_no_login_bypass(client):
    assert client.get("/admin_add", base_url=SHOP).status_code == 303
    client.set_cookie("masterkey", "legacy", domain="shop.example")
    for value in ("", "wrong"):
        assert post_form(client, "/admin", {"master_key": value}).status_code == 401
    assert client.get("/admin_modify", base_url=SHOP).status_code == 303
    assert client.post("/admin", base_url=SHOP, data={"master_key": PASSWORD}).status_code == 400
    assert client.get("/admin", base_url="http://shop.example").status_code == 400
    assert client.get("/admin", base_url="https://unlisted.example").status_code == 400
    assert client.get("/admin", base_url="http://unlisted.onion").status_code == 400


@pytest.mark.parametrize("base,secure", [(SHOP, True), (ONION, False)])
def test_sessions_and_logout(app, client, base, secure):
    result = sign_in(client, base)
    assert result.status_code == 303
    header = result.headers["Set-Cookie"]
    assert ("; Secure" in header) is secure
    assert "HttpOnly" in header and "SameSite=Lax" in header and "Domain=" not in header
    cookie = client.get_cookie("allium_session", domain=base.split("//")[1])
    admin = client.get("/admin", base_url=base)
    assert b"Check all unpaid" in admin.data
    assert "no-store" in admin.headers["Cache-Control"]
    assert "frame-ancestors 'none'" in admin.headers["Content-Security-Policy"]
    assert client.get("/logout", base_url=base).status_code == 405
    assert post_form(client, "/logout", base=base).status_code == 303
    client.set_cookie("allium_session", cookie.value, domain=base.split("//")[1])
    assert client.get("/admin_add", base_url=base).status_code == 303


def test_login_rate_limit_persists_across_workers(settings, client):
    for _ in range(settings.get("LOGIN_ATTEMPTS", 5)):
        assert post_form(client, "/admin", {"master_key": "wrong"}).status_code == 401
    second = create_app(settings).test_client()
    assert sign_in(second).status_code == 429


def test_csrf_origin_and_get_cannot_modify(admin, product):
    for path in [
        "/logout",
        "/admin/orders/check",
        "/admin_modify/delete/1",
        "/admin/orders/1/backup",
    ]:
        assert admin.get(path, base_url=SHOP).status_code == 405
        assert admin.post(path, base_url=SHOP).status_code == 400
    assert admin.get("/reset", base_url=SHOP).status_code == 404
    token = field(admin.get("/admin", base_url=SHOP), "csrf_token")
    denied = admin.post(
        "/admin_modify/delete/1",
        base_url=SHOP,
        data={"csrf_token": token},
        headers={"Origin": "https://other.example"},
    )
    assert denied.status_code == 403
    assert admin.get("/item/1/", base_url=SHOP).status_code == 200


def test_dev_entry_requires_loopback_and_direct_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEV_DIR", tmp_path / "development")
    app = create_app(development=True)
    client = app.test_client()
    assert app.config["HOST"] == "127.0.0.1"
    assert app.config["BTC_NETWORK"] == "regtest"
    assert app.config["XMR_NETWORK"] == "stage"
    login = client.get("/admin")
    assert b"BTC regtest" in login.data and b"Public test services" not in login.data
    assert client.get("/admin", environ_overrides={"REMOTE_ADDR": "192.0.2.2"}).status_code == 403
    for name in ("X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP", "Forwarded", "Via"):
        assert client.get("/admin", headers={name: "127.0.0.1"}).status_code == 403
    assert client.get("/admin", base_url=ONION).status_code == 400
    assert post_form(client, "/admin", base="http://localhost").status_code == 303
    assert client.get("/admin_add").status_code == 200
    assert create_app(development=True).secret_key == app.secret_key


def test_faucet_is_opt_in_isolated_and_never_uses_production(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEV_DIR", tmp_path)
    monkeypatch.setenv("ALLIUM_CONFIG", str(tmp_path / "does-not-exist.cfg"))
    with pytest.raises(ValueError, match="development"):
        create_app(faucet=True)
    isolated = create_app(development=True)
    faucet = create_app(development=True, faucet=True)
    assert faucet.secret_key != isolated.secret_key
    assert faucet.config["DATABASE_PATH"] != isolated.config["DATABASE_PATH"]
    assert faucet.config["BTC_NETWORK"] == "signet"
    assert faucet.config["BTC_BACKEND"] == "esplora"
    assert faucet.config["XMR_NETWORK"] == "stage"
    assert faucet.config["TICKER_URL"] == ""
    for coin in ("BTC", "XMR"):
        with pytest.raises(ValueError, match="networks"):
            create_app({coin + "_NETWORK": "main"}, development=True, faucet=True)
    client = faucet.test_client()
    login = client.get("/admin")
    assert b"BTC signet" in login.data and b"XMR stagenet" in login.data
    assert b"Public test services" in login.data
    assert post_form(client, "/admin", base="http://localhost").status_code == 303
    assert b"Public test services" in client.get("/admin").data


def test_malformed_referrer_and_foreign_host_denied(admin):
    token = field(admin.get("/admin", base_url=SHOP), "csrf_token")
    for referer in ("https://[", "https://other.invalid/admin", "http://shop.example/admin"):
        response = admin.post(
            "/logout", base_url=SHOP, headers={"Referer": referer}, data={"csrf_token": token}
        )
        assert response.status_code == 403
    assert (
        admin.get("/admin", base_url=SHOP, headers={"Host": "not-trusted.onion"}).status_code == 400
    )
    assert admin.get("/admin_add", base_url=SHOP).status_code == 200


def test_catalogue_escapes_text_and_supports_markup(admin, app):
    description = """<script>x()</script> ''italic'' **bold** ![-onion-] ![-a" onclick="x-]"""
    values = item_values(
        description=description,
        short_description="<script>x</script>",
        name="& <b>onion",
        amount_palette="1, 2, 4",
    )
    assert post_form(admin, "/admin_add", values).status_code == 303
    result = admin.get("/item/1/", base_url=SHOP)
    assert result.status_code == 200
    assert b"<script>" not in result.data and b"&lt;script&gt;" in result.data
    assert b"<i>italic</i>" in result.data and b"<b>bold</b>" in result.data
    assert b"/picture/onion" in result.data and b"/order/1/4/" in result.data
    with app.app_context():
        item = db.session.get(Item, 1)
        assert item.description == description
        assert item.short_description == values["short_description"]
        assert item.amount_palette == "1 2 4" and item.amount == 5


def test_image_input_output_and_delete(admin, app):
    assert (
        post_form(admin, "/admin_add_picture", {"name": "bad", "picture": "invalid"}).status_code
        == 400
    )
    unsupported = io.BytesIO()
    Image.new("RGB", (1, 1)).save(unsupported, "TIFF")
    unsupported.seek(0)
    assert (
        post_form(
            admin,
            "/admin_add_picture",
            {"name": "image", "imageFile": (unsupported, "pretend.jpg")},
        ).status_code
        == 400
    )
    photo = io.BytesIO()
    Image.new("RGB", (1200, 1000), "blue").save(photo, "PNG")
    photo.seek(0)
    assert (
        post_form(
            admin, "/admin_add_picture", {"name": "onion", "imageFile": (photo, "test.png")}
        ).status_code
        == 303
    )
    response = admin.get("/picture/onion", base_url=SHOP)
    assert response.mimetype == "image/jpeg"
    with Image.open(io.BytesIO(response.data)) as image:
        assert image.width <= 800 and image.height <= 600
    assert post_form(admin, "/admin_modify_picture/delete/1").status_code == 303
    assert admin.get("/picture/onion", base_url=SHOP).data == Path("images/0.jpg").read_bytes()
    with app.app_context():
        assert db.session.get(Picture, 1) is None


def test_disabled_and_stale_configuration_rejected(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("ALLIUM_CONFIG", str(tmp_path / "missing.cfg"))
    with pytest.raises(RuntimeError, match="config.py init"):
        create_app()
    for change in [
        {"OWNER_PUBLIC_KEY": ""},
        {"ADMIN_PASSWORD_HASH": "demo"},
        {"TRUSTED_HOSTS": [".example"]},
        {"XMR_CONFIRMATIONS": 0},
        {"XMR_DAEMON_URL": "http://thirdparty.invalid"},
        {"BTC_BACKEND": "esplora", "BTC_ESPLORA_URL": ONION},
        {"SOCKS_PROXY": "socks5://127.0.0.1:9050"},
    ]:
        with pytest.raises(ValueError):
            create_app({**settings, **change})
