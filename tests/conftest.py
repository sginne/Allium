import re

import pytest
from werkzeug.security import generate_password_hash

from app import create_app, db
from app.crypto import owner_keys
from app.settings import make_secrets

PASSWORD = "Example-only passphrase for tests"
PASSWORD_HASH = generate_password_hash(PASSWORD, method="scrypt")
SHOP = "https://shop.example"
ONION = "http://" + "a" * 56 + ".onion"


@pytest.fixture
def owner():
    return owner_keys()


@pytest.fixture
def settings(tmp_path, owner):
    return {
        **make_secrets(owner[1]),
        "TESTING": True,
        "TRUSTED_HOSTS": ["shop.example", ONION[7:]],
        "ADMIN_PASSWORD_HASH": PASSWORD_HASH,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'shop.db'}",
        "EUR_RATES": {"BTC": "60000", "XMR": "160"},
        "TICKER_URL": "",
        "CHECK_SPACING": 1,
        "API_SPACING": 1,
    }


@pytest.fixture
def app(settings):
    shop = create_app(settings)
    yield shop
    with shop.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def client(app):
    return app.test_client()


def field(response, name):
    match = re.search(
        r'name="' + re.escape(name) + r'" value="([^"]+)"', response.get_data(as_text=True)
    )
    assert match, f"Missing {name} field (HTTP {response.status_code})"
    return match.group(1)


def sign_in(client, base=SHOP):
    token = field(client.get("/admin", base_url=base), "csrf_token")
    return client.post("/admin", base_url=base, data={"csrf_token": token, "master_key": PASSWORD})


@pytest.fixture
def admin(client):
    assert sign_in(client).status_code == 303
    return client


def post_form(client, path, data=None, *, source="/admin", base=SHOP):
    token = field(client.get(source, base_url=base), "csrf_token")
    return client.post(path, base_url=base, data={"csrf_token": token, **(data or {})})


def item_values(**kwargs):
    return {
        "name": "Onion",
        "description": "**Fresh** onions",
        "short_description": "Local",
        "amount": "5",
        "amount_palette": "1 2 3 4 5",
        "price_fiat": "10.00",
        "price_crypto": "0.001",
        "currency": "1",
        "coin": "BTC",
        **kwargs,
    }


@pytest.fixture
def product(admin):
    response = post_form(admin, "/admin_add", item_values())
    assert response.status_code == 303
    return 1


def checkout_form(client, quantity=1, coin="BTC"):
    url = f"/order/1/{quantity}/"
    response = client.get(url, base_url=SHOP)
    assert response.status_code == 200
    return url, {
        "csrf_token": field(response, "csrf_token"),
        "quote": field(response, "quote"),
        "currency": coin,
        "contact": "contact-only@example.invalid",
        "address": "Private delivery address",
    }


def place(client, quantity=1, coin="BTC"):
    url, data = checkout_form(client, quantity, coin)
    response = client.post(url, data=data, base_url=SHOP)
    assert response.status_code == 303
    return response.location
