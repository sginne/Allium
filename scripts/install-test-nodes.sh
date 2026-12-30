#!/usr/bin/env bash
# Install only the requested, hash-pinned test tools into the project's .venv.
set -euo pipefail

if [[ $# != 1 || ( $1 != --faucet && $1 != --regtest ) ]]; then
    echo 'Usage: bash scripts/install-test-nodes.sh --faucet|--regtest' >&2
    exit 2
fi
if [[ $(uname -s) != Linux || $(uname -m) != x86_64 ]]; then
    echo 'These archives require Linux x86_64. Install binaries for your platform manually.' >&2
    exit 1
fi
if [[ ! -f .venv/pyvenv.cfg || ! -d .venv/bin ]]; then
    echo 'Create .venv and run this command from the project root.' >&2
    exit 1
fi

umask 077
work=$(mktemp -d .venv/.test-nodes.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT

fetch_archive() {
    local url=$1 checksum=$2 target=$3
    if [[ -n ${ALLIUM_NODE_ARCHIVES:-} ]]; then
        cp -- "$ALLIUM_NODE_ARCHIVES/${url##*/}" "$target"
    else
        curl --disable --fail --location --proto '=https' --proto-redir '=https' \
            --retry 3 --connect-timeout 15 --max-time 300 --output "$target" "$url"
    fi
    printf '%s  %s\n' "$checksum" "$target" | sha256sum --check
}

install_tool() {
    local name=${1##*/} target=".venv/bin/${1##*/}"
    if [[ -e $target || -L $target ]]; then
        if [[ -L $target || ! -f $target || ! -x $target ]] || ! cmp -s "$1" "$target"; then
            echo "Refusing to overwrite $target. Use a fresh .venv." >&2
            exit 1
        fi
    else
        chmod 700 "$1"
        ln -- "$1" "$target"
    fi
    echo "$name ready in .venv/bin"
}

xmr=0.18.5.5
fetch_archive "https://downloads.getmonero.org/cli/monero-linux-x64-v$xmr.tar.bz2" \
    143522112e46ff2a878e96986302da732fa51a34411e4a3a75e75c3775f82978 "$work/xmr.tar.bz2"
monero="monero-x86_64-linux-gnu-v$xmr"
members=("$monero/monero-wallet-rpc")
if [[ $1 == --regtest ]]; then
    members+=("$monero/monerod")
fi
tar -xjf "$work/xmr.tar.bz2" -C "$work" "${members[@]}"
for member in "${members[@]}"; do
    install_tool "$work/$member"
done

if [[ $1 == --regtest ]]; then
    btc=31.1
    fetch_archive "https://bitcoincore.org/bin/bitcoin-core-$btc/bitcoin-$btc-x86_64-linux-gnu.tar.gz" \
        b80d9c3e04da78fb6f0569685673418cf686fadba9042d926d13fb87ff503f9e "$work/btc.tar.gz"
    tar -xzf "$work/btc.tar.gz" -C "$work" "bitcoin-$btc/bin/bitcoind"
    install_tool "$work/bitcoin-$btc/bin/bitcoind"
fi
