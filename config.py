"""Offline owner tools and local Allium maintenance. No server starts on import."""

import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import click
from nacl.exceptions import CryptoError
from werkzeug.security import generate_password_hash

from app import create_app, db
from app.crypto import owner_keys, recover_backup
from app.settings import (
    ROOT,
    make_secrets,
    read_settings,
    serialize,
    site_file,
    validate_hosts,
    write_private,
)


def _replace(path, values):
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", delete=False
    ) as out:
        out.write(serialize(values))
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def _password():
    password = click.prompt("Administrator password", hide_input=True, confirmation_prompt=True)
    if not 14 <= len(password) <= 512:
        raise click.ClickException("Use a password of 14–512 characters.")
    return generate_password_hash(password, method="scrypt")


def _editor():
    import urwid

    path = site_file()
    if not path.is_file():
        raise click.ClickException("Run config.py init first.")
    overrides = read_settings(path)
    values = {**read_settings(ROOT / "allium.cfg"), **overrides}
    edits = {
        key: urwid.Edit(f"{key}: ", str(values[key]))
        for key in ("ALLIUM_TITLE", "ALLIUM_NAME", "PORT")
    }
    status = urwid.Text("Use config.py password to change the administrator password.")

    def cancel(button):
        raise urwid.ExitMainLoop()

    def save(button):
        port = edits["PORT"].edit_text
        if not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
            status.set_text("Invalid TCP port.")
            return
        overrides.update({key: edit.edit_text for key, edit in edits.items()})
        overrides["PORT"] = int(port)
        _replace(path, overrides)
        raise urwid.ExitMainLoop()

    pile = urwid.Pile(
        [
            *edits.values(),
            status,
            urwid.Button("Save and exit", save),
            urwid.Button("Cancel", cancel),
        ]
    )
    urwid.MainLoop(urwid.Filler(pile, valign="top")).run()


@click.group(invoke_without_command=True)
@click.pass_context
def cli(ctx):
    """Manage a shop. Without arguments, edit its branding and port."""
    if ctx.invoked_subcommand is None:
        _editor()


@cli.command("owner-keygen")
@click.argument("output", type=click.Path(path_type=Path))
def owner_keygen(output):
    """Run on the owner's offline computer. Copy only OUTPUT.pub to the server."""
    public_path = output.with_name(output.name + ".pub")
    if public_path.exists():
        raise click.ClickException("Public key file already exists.")
    private, public = owner_keys()
    write_private(output, private + "\n")
    # A raw private key and a raw public key have the same size. Mark the public
    # document so that init cannot seal every order to a private key by mistake.
    write_private(public_path, json.dumps({"owner_public_key": public}) + "\n")
    click.echo(f"Public key written to {public_path}. Back up the private file offline.")


@cli.command()
@click.option("--public-key", type=click.Path(path_type=Path, exists=True), required=True)
@click.option(
    "--host", multiple=True, required=True, help="Exact hostname. Repeat for a second site."
)
def init(public_key, host):
    """Create the private production configuration. Does not touch the database."""
    try:
        document = json.loads(public_key.read_text())
        if not isinstance(document, dict) or set(document) != {"owner_public_key"}:
            raise ValueError
        values = make_secrets(document["owner_public_key"])
    except (ValueError, TypeError):
        raise click.ClickException(
            "Expected the .pub file from owner-keygen. Keep the private key offline."
        ) from None
    values["TRUSTED_HOSTS"] = [name.lower() for name in host]
    validate_hosts(values["TRUSTED_HOSTS"])
    values["ADMIN_PASSWORD_HASH"] = _password()
    write_private(site_file(), serialize(values))
    click.echo(
        "Private configuration created. Review payment settings, then run config.py migrate."
    )


@cli.command()
def password():
    """Change the administrator password. Restart all workers after this command."""
    values = read_settings(site_file())
    values["ADMIN_PASSWORD_HASH"] = _password()
    _replace(site_file(), values)
    click.echo("Password updated. Restart Allium.")


@cli.command()
@click.option(
    "--backup",
    type=click.Path(path_type=Path),
    help="Exclusive backup file for an existing database.",
)
def migrate(backup):
    """Create or upgrade the database during maintenance."""
    app = create_app(migrate=True, backup=backup)
    with app.app_context():
        version = db.session.connection().exec_driver_sql("PRAGMA user_version").scalar_one()
        click.echo(f"Schema {version} ready.")


@cli.command()
def doctor():
    """Verify local configuration, schema, keys and payment dependencies offline."""
    import shutil

    from app.crypto import reveal
    from app.currency.common import PaymentError
    from app.currency.eur_btc import Bitcoin
    from app.currency.registry import CURRENCIES
    from app.fiat import quote
    from app.models import UNPAID, Item, Orders

    app = create_app()
    cfg = app.config
    required = set(cfg["PAYMENT_CURRENCIES"])
    with app.app_context():
        if db.session.connection().exec_driver_sql("PRAGMA quick_check").scalar_one() != "ok":
            raise click.ClickException("SQLite integrity check failed.")
        if db.session.connection().exec_driver_sql("PRAGMA foreign_key_check").first():
            raise click.ClickException("Broken database reference.")
        # Inspect invoices locally, including older coins removed from checkout.
        # Never pass contact details or a view key to the terminal or a node.
        for order in db.session.scalars(db.select(Orders).execution_options(yield_per=100)):
            try:
                adapter = CURRENCIES[order.currency]
                fields = reveal(cfg["DATA_KEY"], order.public_wallet, order.details)
                if adapter.needs_view_key:
                    adapter.validate(order.public_wallet, order.network, fields["view_key"])
                else:
                    adapter.validate(order.public_wallet, order.network)
            except (CryptoError, PaymentError, ValueError, TypeError, KeyError):
                raise click.ClickException(
                    f"Check encrypted data or address for order {order.id}."
                ) from None
            if order.status in UNPAID:
                required.add(order.currency)
                if order.network != cfg[order.currency + "_NETWORK"]:
                    raise click.ClickException(
                        f"Payment network mismatch for unpaid order {order.id}."
                    )
        if not cfg["TICKER_URL"]:
            for item in db.session.scalars(db.select(Item).filter_by(active=True)):
                if item.amount and not quote(item, 1):
                    raise click.ClickException(
                        f"Item {item.id} has no payable price. Configure rates or a direct coin price."
                    )
    if "XMR" in required and not shutil.which(cfg["XMR_WALLET_RPC"]):
        raise click.ClickException("Configure XMR_WALLET_RPC or install monero-wallet-rpc.")
    if "BTC" in required and cfg["BTC_BACKEND"] == "core":
        try:
            Bitcoin.credentials(cfg)
        except PaymentError as exc:
            raise click.ClickException(str(exc)) from None
    click.echo("Local configuration and SQLite checks passed. No node requests made.")


@cli.command()
@click.argument("output", type=click.Path(path_type=Path))
def backup(output):
    """Make a consistent, exclusive SQLite snapshot for the owner."""
    from app.migrations import backup_database

    app = create_app()
    backup_database(app.config["DATABASE_PATH"], output)
    click.echo("Database snapshot verified. Back up the private configuration separately.")


@cli.command()
@click.argument("database", type=click.Path(path_type=Path, exists=True))
@click.argument("order", type=int)
@click.argument("output", type=click.Path(path_type=Path))
def export(database, order, output):
    """Copy the sealed recovery record from an offline SQLite backup."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db_file:
        record = db_file.execute(
            "SELECT sealed_wallet FROM orders WHERE id = ?", (order,)
        ).fetchone()
    if record is None:
        raise click.ClickException("Order not found.")
    write_private(output, record[0])


@cli.command()
@click.argument("backup", type=click.Path(path_type=Path, exists=True))
@click.option("--key", type=click.Path(path_type=Path, exists=True), required=True)
@click.option("--out", type=click.Path(path_type=Path), required=True)
def recover(backup, key, out):
    """Open one .sealed record offline. The output contains spending secrets."""
    try:
        values = recover_backup(key.read_text().strip(), backup.read_text().strip())
    except (ValueError, KeyError, TypeError, CryptoError):
        raise click.ClickException("Wrong owner key or invalid wallet record.") from None
    write_private(out, json.dumps(values, indent=2) + "\n")
    click.echo("Recovery address verified. Keep the output file private.")


if __name__ == "__main__":
    try:
        cli()
    except (OSError, RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
