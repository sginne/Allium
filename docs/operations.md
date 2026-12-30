# Operating an Allium shop

This deployment targets one Linux host and a local SQLite database. Use an unprivileged application account, a read-only code directory, a private directory for writable data and a local proxy for incoming traffic. One check at a time is enforced using a lock beside the database. Network filesystems and multiple replicas with independent disks are unsuitable for this arrangement.

## Before the first order

1. Install the [locked Python dependencies](../README.md#installation) on the application host and on the offline owner computer. Test the [development purchase](testing.ru.md) first.
2. On the offline computer run `python config.py owner-keygen /private/allium-owner.key`. Keep two protected copies of the private file. Only `allium-owner.key.pub` goes to the application host. Transfer that file intact, including its JSON field name. Compare `sha256sum` of the public file on both computers. The setup command rejects a private file supplied by mistake.
3. Choose the exact public hostname or onion hostname. Create a private configuration as the service user. The example [systemd unit](../deploy/allium.service) expects `/opt/allium/.venv`, a readable configuration under `/etc/allium` and writable shop data under `/var/lib/allium`. Prepare those directories with the appropriate owner first. Keep TLS private keys readable only by the proxy.
4. Configure both nodes or explicitly limit checkout to supported currencies. Choose rates. Review the backup and withdrawal procedure before opening checkout.

```bash
export ALLIUM_CONFIG=/etc/allium/production.cfg
python config.py init --public-key /private/allium-owner.key.pub --host shop.example
```

Repeat `--host` on the same invocation for an additional site. To serve only an onion address, provide only that hostname. Use a unique password of at least 14 characters. The configuration contains a scrypt hash, a random session secret, a data-encryption key and the owner's public key. File mode must be `0600`. Use the same `ALLIUM_CONFIG` for migration, the terminal editor, password rotation, backups and launch. Write overrides as literal Python assignments. The parser does not execute code or expand variables.

Example additional settings for the systemd layout, with credentials provisioned separately. Edit existing values in place. Do not copy example rates into a live shop.

```python
SQLALCHEMY_DATABASE_URI = "sqlite:////var/lib/allium/data.db"
PAYMENT_CURRENCIES = ("BTC", "XMR")
BTC_BACKEND = "core"
BTC_RPC_URL = "http://127.0.0.1:8332"
BTC_RPC_COOKIE = "/run/allium-bitcoin/.cookie"
XMR_DAEMON_URL = "http://127.0.0.1:18081"
XMR_WALLET_RPC = "/opt/monero/monero-wallet-rpc"
```

For a fresh shop run the following commands. For the unversioned 2022 schema, use the [upgrade procedure](#upgrading-an-existing-shop) first.

```bash
python config.py migrate
python config.py doctor
python run.py
```

`doctor` verifies the configuration, SQLite integrity, encrypted order data, receiving addresses and XMR view keys. It checks local dependencies and network settings for unpaid orders even after their coin is removed from checkout. It makes no node requests. Verify spending-key recovery separately on the offline computer. Confirm synchronization and exercise manual verification with test orders. The server will still issue addresses while a node is unreachable. Do not dispatch goods based on an unverified payment.

## Node selection

### Bitcoin

The default adapter creates compressed P2PKH addresses locally. Legacy Allium addresses use uncompressed public keys. Both are recoverable as [Wallet Import Format](https://developer.bitcoin.org/devguide/wallets.html) keys. Never convert an old recovery key to compressed form by hand.

Use a dedicated [Bitcoin Core](https://bitcoincore.org/en/download/) installation with `server=1`, `blockfilterindex=1` and access to historical blocks, preferably unpruned. Use version 29 or later. CI exercises 31.1. The node does not need a spending wallet. Keep RPC on loopback. Provision a readable cookie or set `BTC_RPC_AUTH` to the dedicated user's `username:password` in the protected configuration, paired with a corresponding Core `rpcauth` entry. The cookie setting takes precedence. Do not give the app access to your personal wallet or expose Core RPC on the Internet.

```ini
server=1
blockfilterindex=1
disablewallet=1
rpcbind=127.0.0.1
rpcallowip=127.0.0.1
```

For the [cookie](https://github.com/bitcoin/bitcoin/blob/master/doc/init.md) path above, configure `rpccookiefile=/run/allium-bitcoin/.cookie` on Core. Have the service manager create that directory on each boot with the node account as owner. If using a dedicated group shared only with Allium, set the directory's group and setgid bit, restrict it to mode `2750` and set `rpccookieperms=group` on Core. Verify the resulting cookie permissions after restart. Avoid granting access to the node's data directory. With dedicated RPC credentials instead, leave `BTC_RPC_COOKIE` empty.

Confirm the node network and index readiness with `bitcoin-cli getblockchaininfo` and `bitcoin-cli getindexinfo`. Allium needs `getblockchaininfo`, `getblockhash`, `getblockheader`, `getblockfilter`, `scanblocks`, `getdescriptoractivity` and `gettxout`. When upgrading an existing deployment with an RPC allowlist, add `getblockfilter` for the Allium user. Check the [Core RPC security guidance](https://github.com/bitcoin/bitcoin/blob/master/doc/JSON-RPC-interface.md) before sharing any RPC access.

Bitcoin Core updates block filters asynchronously. A scan can report completion while the newest filters are still missing. Each manual check requests the [basic filter](https://bitcoincore.org/en/doc/31.0.0/rpc/blockchain/getblockfilter/) for the chosen tip hash before scanning. If the filter is unavailable, the check reports an error and preserves the last successful payment result. Check the index and RPC permissions before retrying from the admin panel.

The scan starts at a block before the order's creation. Allium finds candidate blocks with [scanblocks](https://bitcoincore.org/en/doc/31.0.0/rpc/blockchain/scanblocks/) and asks [getdescriptoractivity](https://bitcoincore.org/en/doc/31.0.0/rpc/blockchain/getdescriptoractivity/) for receipts and spends. Each output contributes once. For recent unspent payments, [gettxout](https://bitcoincore.org/en/doc/31.0.0/rpc/blockchain/gettxout/) identifies [mining rewards](https://developer.bitcoin.org/devguide/block_chain.html) that must wait a further 100 blocks. A changed chain tip at the original height, an incomplete scan or a missing historical block results in a failed check. Unconfirmed receipts never settle an order. Total incoming and current unspent balance are distinct.

For an existing self-hosted Esplora index, set `BTC_BACKEND = "esplora"` and `BTC_ESPLORA_URL` to the API root. The [Esplora API](https://github.com/Blockstream/esplora/blob/master/API.md) must expose the genesis hash, tip height, address statistics and paginated confirmed transaction history. The adapter checks the network and reconciles output sums with the address totals. Public endpoints can log addresses, withhold information and misreport payments. Prefer your own node for valuable transactions. Allium never switches to a public API on failure.

### Monero

Use the [official CLI bundle](https://www.getmonero.org/downloads/) and [verify it](https://docs.getmonero.org/interacting/verify-monero-binaries/). CI exercises version 0.18.5.5. Run a synchronized `monerod` with RPC on loopback under its own account. Set `XMR_WALLET_RPC` to the executable from the same release. The service account needs permission to execute it and a private writable temporary directory. Check `monerod status` and the [daemon RPC reference](https://docs.getmonero.org/rpc-library/monerod-rpc/) for synchronization issues.

```bash
monerod --rpc-bind-ip 127.0.0.1 --rpc-bind-port 18081 --no-zmq
```

For lower storage requirements, [Monero supports `--prune-blockchain`](https://docs.getmonero.org/interacting/monerod-reference/) from the first synchronization. Operators with limited disk space on the web host can run their own nodes on a separate machine and bring their RPC ports to loopback over a protected tunnel. Keep node authentication and access controls in place.

Allium generates an independent spend key, derived view key and primary address in Python. Checkout requires no RPC call. For a manual check a fresh authenticated [monero-wallet-rpc](https://docs.getmonero.org/interacting/monero-wallet-rpc-reference/) process listens on loopback. Allium disables automatic refresh before creating a view-only wallet. It supplies the public address and view key, requests a refresh from a height before the order and reads incoming transfers. The process is stopped and the temporary files are removed at the end of the check. The owner's spend key is never passed to this process.

The daemon must report the correct network and be synchronized. Pool transactions, locked amounts and insufficient confirmations do not settle an invoice. A double-spend warning or ambiguous history requires review. A [view-only wallet](https://docs.getmonero.org/cold-storage/offline-transaction-signing/) cannot reliably determine spent outputs without key images. The shop therefore displays received and confirmed XMR and leaves the spendable balance to the owner's full wallet.

A scan can take minutes for old orders. Set `NODE_TIMEOUT` in seconds for the longest expected individual RPC. The normal default is 120, the public test profile uses 300. Keep system time accurate. A full node's own chain synchronization is independent of Allium. The application never maintains a live wallet or starts scheduled balance checks.

## Prices and connectivity

Products keep their selected EUR or crypto reference price. Direct payment in the pricing coin requires no rate. Conversion between BTC and XMR uses their two EUR rates. A quote lasts `QUOTE_SECONDS` (600 by default). A placed order keeps its original atomic amount, network and confirmation target even after settings or exchange rates change.

The default production configuration uses no external API. To enable automatic EUR quotes without registration, set `TICKER_URL = "https://api.kraken.com/0/public/Ticker?pair=XBTEUR,XMREUR"` or use a compatible [ticker](https://docs.kraken.com/api-reference/market-data/get-ticker-information). Only an order page missing a required conversion can refresh the shared cache. Changing the endpoint invalidates its cached rates. Previously signed offers keep their quoted prices until expiry. A change to the payment network requires a fresh offer. Existing receipts and manual checks never depend on the exchange. If a valid conversion is unavailable, the shop can still offer direct or explicitly priced alternatives. With no valid choices, checkout returns HTTP 503.

For independent rate control, enter your own current EUR per coin as strings. These are illustrative values for testing only.

```python
TICKER_URL = ""
EUR_RATES = {"BTC": "50000", "XMR": "200"}
```

Alternatively disable the ticker, leave `EUR_RATES = {}` and price every item in an accepted cryptocurrency. Only the matching coin will be offered for each such item. A single-currency tuple needs its trailing comma, for example `PAYMENT_CURRENCIES = ("XMR",)`. Removing a coin from checkout leaves earlier invoices and recovery available. Do not repoint an existing store to another payment network.

`SOCKS_PROXY = "socks5h://127.0.0.1:9050"` routes the optional ticker and Esplora requests through a SOCKS proxy with remote DNS. Onion API addresses require this option. HTTP without TLS is limited to loopback and proxied onion services. Redirects and inherited HTTP proxy credentials are disabled. Bitcoin Core and production Monero RPC stay local. Configure the node daemons' peer connections separately if they should use Tor. Publishing a hidden service does not automatically route outgoing traffic through Tor. The opt-in faucet profile connects directly to its public Monero test daemon.

## HTTPS and onion services

- [Gunicorn settings](https://gunicorn.org/reference/settings/) in [gunicorn.conf.py](../gunicorn.conf.py) bind only to `127.0.0.1`, use two threaded workers and accept the HTTPS indicator from the local proxy. Keep that port private. Prevent access from untrusted local processes and other containers.
- Adapt the two server blocks in [nginx.conf.example](../deploy/nginx.conf.example). They run inside the Nginx `http` context. Use the real clear-web hostname, valid certificate paths and exact onion hostname. Remove any unused block. The example [overwrites the forwarded protocol and host](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header), separates the two listeners, turns off access logging and allows up to 6 MiB per request. Review proxy, OS and crash logs so receipt URLs, addresses, secrets and personal data are never recorded. Run `nginx -t` before reloading.
- Follow the [Tor Project setup guide](https://community.torproject.org/onion-services/setup/) and the [torrc example](../deploy/torrc.example). Tor maps virtual port 80 to the local HTTP listener on `127.0.0.1:8081`. Copy the generated hostname to the onion block and `TRUSTED_HOSTS`. Keep the hidden service keys private and backed up. Maintain separation from other sites if their association should stay private. Serving the same name, images, inventory or addresses on both sites can correlate them.
- [allium.service](../deploy/allium.service) assumes a dedicated `allium` account, private configuration, application files under `/opt/allium` and the database at `/var/lib/allium/data.db`. Set this absolute database path before migrating. Under this unit the project directory is read-only and home directories are hidden. Keep executables and RPC credentials in allowed paths. After verifying the file locations, install the unit, reload systemd and start it. Use one process supervisor only.
- After deployment, check the shop and login page over HTTPS and from Tor Browser using the onion name. Confirm that a plain HTTP request to the public hostname is rejected. Test login, logout, a form with cookies enabled and all product pictures. The account uses a host-only HttpOnly SameSite=Lax cookie, with Secure over HTTPS. HTTP on a trusted onion name uses a separate host-only cookie. Login attempts are throttled. With the example proxy, users share the loopback login bucket. The application does not rely on forwarded client addresses.
- All actions that mutate shop data use POST and CSRF tokens. The UI needs no remote fonts, scripts, analytics or OAuth. The optional local script only adds picture paste and preview. Use **Add picture** for raster images, then the picture name in the product form. The description syntax supports `**bold**`, `''italic''` and `![-picture_name-]`. HTML entered as product text is escaped.

To repeat the proxy test with the installed Nginx and OpenSSL, run the following in a development environment. The test substitutes temporary hostnames, a throwaway certificate and loopback ports. It does not publish an onion service.

```bash
ALLIUM_TEST_WSGI=1 ALLIUM_TEST_NGINX=1 python -m pytest -q tests/test_wsgi.py
```

## Manual verification and inventory

Use **Check payment** beside an order or **Check all unpaid orders** at the top of the admin page. The latter snapshots all `placed` and `partially_paid` orders across every page. An individual check can recheck a paid or cancelled invoice. The browser may close after submitting. **Refresh results** reads progress from SQLite. The store never repeatedly checks an address to wait for confirmations.

| Default | Effect |
| --- | --- |
| `BTC_CONFIRMATIONS = 3`, `XMR_CONFIRMATIONS = 10` | Stored per order. Only sufficiently confirmed inputs count. XMR must be unlocked as well. |
| `CHECK_COOLDOWN = 60` | Minimum seconds between attempts for the same order, including failed attempts. |
| `BATCH_COOLDOWN = 60` | Minimum seconds between mass starts. Recently checked orders are skipped. |
| `CHECK_SPACING = 2` | Minimum seconds between successive order scans, including across requests. |
| `API_SPACING = 1` | Delay between calls to the external Esplora API. Public tests use two seconds. Increase for stricter providers. |
| `API_BACKOFF = 60` | Lower bound in seconds for rate-limit backoff. A longer `Retry-After` wins. The affected currency is skipped while the delay is active. |
| `LOGIN_ATTEMPTS = 5`, `LOGIN_WINDOW = 60` | Login attempt limit per connecting address. Successful login clears the counter. |
| `CHECKOUT_ATTEMPTS = 10`, `CHECKOUT_TOTAL = 100` | Per-browser and shop-wide limits within `CHECKOUT_WINDOW` (60 seconds). |

A conflicting run returns HTTP 409. A cooldown returns HTTP 429 and a `Retry-After` header. Check progress and the per-order error text. A failure keeps the last successful snapshot. The store counts incoming amounts and their confirmation depths, including split payments. An overpayment can cover an invoice. A reorganization can move a previously paid order back to a pending state when rechecked manually. A payment with sufficient total but insufficient confirmed funds should be left to confirm. Customers should not pay twice.

The stock reservation happens once at order creation. Payment and sweep do not subtract again. A retry of the same submitted form returns the existing receipt. Product edits check the displayed stock and revision. Removing a product retires it from the catalogue while preserving existing orders. New orders cannot exceed remaining finite stock.

Reservations never expire automatically. For an abandoned order, run an individual check. If it reports zero incoming funds and no errors, open the order, tick the cancellation box and confirm within ten minutes. This releases finite stock once. An address can still receive late funds. Retain the recovery record, recheck individually if needed, and resolve late payments manually. A late payment leaves a cancelled order cancelled.

The initiating worker handles the entire batch. Stop or restart the application only after it finishes if possible. After a crash the kernel releases the lock, saved results remain, and the dashboard flags an interrupted scan. Retry explicitly after the cooldown. Do not remove the lock file while any worker is running.

## Backups and withdrawal

**Test recovery before accepting funds.** A lost owner key or a missing sealed record can make funds permanently inaccessible. Protect the database, private site configuration, offline owner key and any Tor service keys as separate assets. Store snapshots on independent protected media. Losing `DATA_KEY` prevents access to customer data and XMR view keys. Losing the website configuration does not prevent offline recovery from a sealed record with the correct owner key.

```bash
python config.py backup /private/snapshot.db
python config.py export /private/snapshot.db 42 /private/order-42.sealed
```

`backup` makes a consistent SQLite snapshot and checks it. Supply a new destination each time. Include new orders in backups promptly. `export` reads a single sealed record without requiring site credentials. **Download encrypted wallet** in the admin UI produces the same record. Copy that file to the offline computer. Keep an independent record of the expected currency, payment address and creation time.

```bash
python config.py recover /private/order-42.sealed \
  --key /private/allium-owner.key \
  --out /private/order-42-recovery.json
```

The offline tool decrypts the record and re-derives the address before writing sensitive material to a new file with mode `0600`. Compare its address and network against the original invoice. A sealed box protects confidentiality but the public key alone permits creation of new sealed boxes. Treat a replacement file from a compromised server as untrusted. Never paste recovery data into a website, shell arguments, ticket or chat. Any wallet given spending material can spend the funds.

- **BTC**. On a trusted owner device open the destination wallet in [Electrum](https://electrum.org/download.html) on the same network. Use **Wallet → Private keys → Sweep**, enter the recovered `wif`, inspect the destination and fee, then sign and broadcast. [Electrum describes the difference between sweeping and importing](https://electrum.readthedocs.io/en/latest/faq.html#can-i-sweep-private-keys-from-other-bitcoin-clients). Review transaction privacy before combining addresses. Tiny outputs can be uneconomical to spend.
- **XMR**. In [Feather](https://docs.featherwallet.org/guides/seed-scheme) or the [official wallet](https://docs.getmonero.org/interacting/monero-wallet-cli-reference/), restore a separate wallet from the 25-word `mnemonic`. Set the restore height or date **before** the order. The JSON also includes the private spend and view keys for [key-based recovery](https://www.getmonero.org/resources/user-guides/restore_from_keys.html). Verify the primary address, synchronize and wait for unlocked funds. Check the destination in a separate wallet you control. In the interactive CLI use `sweep_all DESTINATION_ADDRESS` and review amount and fee before confirmation. Use the correct network throughout.

Receiving and spending are independent. After withdrawal, **Check payment** should still show the confirmed incoming amount. Keep the encrypted order record for possible late deposits. Check the external wallet for the actual spendable balance. Allium never signs withdrawals or initiates outgoing transfers.

## Upgrading an existing shop

1. Stop **all** old workers before copying anything. Save a protected snapshot of the existing database, its configuration and old application revision. The original default resolves to `app/db/data.db`. Some sites override it. Confirm the file and order count before migration. A new path creates an empty shop.
2. Legacy `allium.cfg` can contain a password. Do not publish it. Carry over the shop name, title, template, integer port and database location to a new private configuration. Use the current shipped defaults. Generate the offline owner key and initialize the new site as above. Pick a fresh password. Configure payment nodes and rates. Do not reuse the old administrator cookie, password or scheduler settings.
3. Rehearse on a copy. For a service deployment, arrange a consistent database copy in `/var/lib/allium`, owned by the service account. Point the private configuration to that copy. Use a new protected path for the pre-upgrade backup.

```bash
python config.py migrate --backup /private/pre-upgrade.db
python config.py doctor
```

4. The first migration uses a transaction and SQLite `user_version`. It checks legacy BTC key/address pairs, seals valid keys using the original uncompressed WIF convention, encrypts contact and delivery data and retains prior status and counters. Legacy numeric BTC prices are rounded up to whole satoshis. An invalid key, zero invoice, inconsistent schema or broken reference stops migration. Investigate the original record securely and retry on a new copy. Old backups may still contain **plaintext spending keys**. Protect disk snapshots, journals and backup media accordingly.
5. Check item and order counts, images, prices, balances and several independent wallet restores. The original table had no reliable product ID or quantity on orders. Stock cannot safely be inferred from display names. Reconcile inventory manually. Previous `fully_paid` flags were unreliable and are queued for fresh verification. Earlier fulfillment states are kept. Old payment URLs continue to work and suppress new payment prompts until a successful check.
6. Start the new server and manually recheck unpaid orders. Keep the old site offline. Rolling back requires the old code and the **pre-upgrade** snapshot. Preserve every new order and its sealed file before any rollback. There is deliberately no web route to erase the database.

## Operational limits

This is a small self-hosted storefront. Public APIs, test faucets and synchronized nodes can become unavailable. Verify your own infrastructure and backup restoration in a controlled environment before using real funds. Signing and validating a payment still depend on trustworthy software, a correct clock and an uncompromised host.

The [Python Monero library](https://monero-python.readthedocs.io/en/latest/seed.html) is pinned for local address and seed operations. Check interoperability with the official wallet on every upgrade. Review pinned software and upstream advisories, including the [current Pillow advisory](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9), before rollout. Run `pip-audit` from a separate tools environment against `requirements.txt`, `requirements-build.txt` and `requirements-dev.txt` using `--require-hashes --disable-pip`. An automated suite complements independent review of the production host and payment configuration.
