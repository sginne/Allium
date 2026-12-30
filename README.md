# Alliu₷hop

A small, self-hosted shop for a single merchant. Allium accepts Bitcoin (BTC) and Monero (XMR) on the clear web and on Tor onion services. Customers need no account. The administrator signs in with a local password. The shop owns its infrastructure and can operate without a payment processor, an identity provider or a third-party price feed.

**[Тестовая покупка на русском языке](docs/testing.ru.md)** covers lightweight wallets, Signet and Stagenet faucets, partial payments, manual checks and recovery. **[Production and recovery](docs/operations.md)** covers installation of nodes, HTTPS, Tor, migration, backups and sweeping funds.

## How it works

1. Set a product price in EUR, BTC or XMR, a quantity and purchase presets. `-1` means unlimited stock. The customer selects an available quantity and a payment currency. Prices use exact arithmetic and round up once, to a satoshi or a piconero, after multiplying by quantity.
2. Allium signs a short-lived quote and binds it to the browser. At checkout, Python generates a fresh address and seals its spending secret to the owner's public key. An SQLite transaction reserves stock and saves the invoice. Retrying the same form returns the existing receipt. Editing a price invalidates outstanding offers for that item.
3. Customers save their private receipt link. It displays the amount, address, payment URI and the last manual result. The merchant opens **Admin → Check payment** or **Check all unpaid orders**. Each action starts one finite run. There is no scheduler, timer, wallet polling on page views or verification at startup.
4. Only incoming payments that have reached the order's confirmation threshold count towards settlement. XMR must also be unlocked. Allium retains incoming history after a sweep. Download the encrypted wallet record, open it offline with the owner key and transfer funds in a separate wallet. The HTTP application has no spending endpoint.

The server generates secrets in memory. An active compromise at checkout can capture them or change a displayed address. The owner key protects previously sealed records. Each order has its own independent secret, so the owner key **alone cannot recover missing order records**. Back up both the database and the owner key independently.

## Installation

The locked targets are CPython 3.11–3.13 on Linux x86_64 with glibc 2.34 or newer. Use SQLite on a local filesystem with working POSIX locks. Run commands from the repository root as an unprivileged user.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-build.txt
python -m pip install --require-hashes --no-build-isolation -r requirements.txt
python -m pip check
```

Use `requirements-dev.txt` in place of `requirements.txt` to include pytest, coverage and Ruff. `requirements.in` lists direct application dependencies. The lock files pin transitive packages and acceptable distribution hashes. The build file pins pip, setuptools, packaging and wheel for the source distributions of `monero` and `varint`.

To prepare an offline installation on a matching system, download the distributions once **after** installing the build tools.

```bash
python -m pip download --require-hashes --dest packages -r requirements-build.txt
python -m pip download --require-hashes --no-build-isolation --dest packages -r requirements-dev.txt
```

Copy the project and `packages/` to the destination. Repeat both install commands with `--no-index --find-links packages`. No online installation is required on the computer that stores the owner's private key.

## Local development

```bash
python run.py --dev
```

Visit [the shop](http://127.0.0.1:5000/) and [the local admin](http://127.0.0.1:5000/admin). This mode creates an isolated database, sample EUR rates and a development key under `instance/development/`. A single click signs in. It accepts direct loopback requests only, rejects forwarding headers, and uses Bitcoin Regtest and Monero Stagenet. Set `BTC_RPC_COOKIE` and any local node paths in its generated `dev.cfg` to use your own nodes.

For an interactive purchase with free test coins, use the separate [faucet profile](docs/testing.ru.md).

```bash
python run.py --dev --faucet
```

This selects default Bitcoin Signet and Monero Stagenet, writes to `instance/development/faucet/` and enables public test endpoints for manual checks. XMR verification needs the official `monero-wallet-rpc` binary. Install it on the application host or set `XMR_WALLET_RPC` to its absolute path. Neither developer mode should be published. Never put real money in development wallets.

## Production quick start

Read [operations](docs/operations.md) before accepting real payments. Existing installations must follow the [upgrade procedure](docs/operations.md#upgrading-an-existing-shop). Keep the original database and secrets until recovery has been tested.

On a separate, offline owner computer, generate a new recovery key pair.

```bash
python config.py owner-keygen /private/allium-owner.key
```

Back up the private file offline and move only `allium-owner.key.pub` to the server. On the application host, choose a real hostname. Repeat `--host` for each additional hostname, including the full v3 onion name without a scheme, port or path.

```bash
python config.py init --public-key /private/allium-owner.key.pub --host shop.example
```

This prompts for a password and creates `instance/production.cfg` with mode `0600`. Set `ALLIUM_CONFIG` to an absolute path for another location and use it consistently for all maintenance commands and Gunicorn. Put site-specific settings and credentials there. Public defaults live in [allium.cfg](allium.cfg). Configure the BTC and XMR nodes and enabled currencies before continuing. Production defaults to direct crypto pricing with no external API. Set [EUR rates or a ticker](docs/operations.md#prices-and-connectivity) for fiat pricing and conversion between coins.

```bash
python config.py migrate
python config.py doctor
python run.py
```

Gunicorn listens on `127.0.0.1:5000` by default. Terminate HTTPS at a trusted local reverse proxy. Plain HTTP is accepted for an explicitly trusted onion hostname. The production admin requires the configured password and a valid form token. Run `python config.py password` and restart all workers to change the password and revoke earlier sessions. Running `python config.py` without arguments opens the terminal editor for branding and port.

## Automated checks

Use the development dependencies and activate `.venv`. For the optional node tests on Linux x86_64, run `bash scripts/install-test-nodes.sh --regtest` once. The [installer](scripts/install-test-nodes.sh) downloads the official Bitcoin Core and Monero archives using curl, verifies the pinned SHA-256 sums before extraction and installs three executables under `.venv/bin`. The `--faucet` option installs just `monero-wallet-rpc`. An existing, different binary is left intact. For an offline install, point `ALLIUM_NODE_ARCHIVES` to a local directory containing `monero-linux-x64-v0.18.5.5.tar.bz2` and, for Regtest, `bitcoin-31.1-x86_64-linux-gnu.tar.gz`.

```bash
python -m pip check
ruff check .
ruff format --check .
python -m pytest --cov=app --cov-report=term-missing
ALLIUM_TEST_WSGI=1 python -m pytest -q tests/test_wsgi.py
ALLIUM_TEST_NODES=1 python -m pytest -q tests/test_nodes.py
```

The default suite uses temporary databases and synthetic data. WSGI tests launch the production server on loopback. Node tests use `bitcoind`, `monerod` and `monero-wallet-rpc` from `PATH`, generate temporary local chains, fund orders, check pending and confirmed payments, recover the encrypted wallets, sweep test funds and check the same invoices again. They use no public faucet, live wallet or real funds. Set `ALLIUM_MONERO_BIN` to an alternative directory for the two Monero binaries.

[CI](.github/workflows/tests.yml) runs the locked installation, lint, formatting, WSGI and application tests on all three supported Python versions. The 3.13 job also verifies SHA-256 sums of Bitcoin Core 31.1 and Monero CLI 0.18.5.5 before running the node tests.

The dependency audit on 2026-12-30 reported [CVE-2026-137940 in Pillow 13.0.0](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9). No fixed version was listed. The affected `ImageMath` operations are absent here. Admin uploads are restricted to JPEG, PNG, GIF and WebP, capped at 4 MiB and 16 megapixels and re-encoded to JPEG. Retest and refresh the lock when a fix ships.

## Project notes

The last upstream revision reviewed was `6de29a6`. The early payment logic in `76be962` could mark any order paid while the provider was blocking requests. The delay setting in `a6142e1` did not match the worker. The new implementation replaces that worker, the temporary password bypass and the destructive HTTP reset route. [AGENTS.md](AGENTS.md) describes the architecture, historical constraints and development workflow.

Allium follows the author's earlier Laffka project. Its purpose is to let people run their own small shops and retain control over their funds.

### Слава Україні!

> I am Timo, and I am ukrainian, been living in Finland, since 1994.
> Still am ukraїnian.
>
> Development is bit chaotic due to the war.

The project is donation-funded. Contributions are voluntary.
