#!/usr/bin/env python3
"""
oracle_feeder.py — Multi-source price feeder daemon for StakedOracle v3.

Security & operations:
  - Uses a dedicated hot `feeder` wallet registered via `set_feeder()` so the
    provider's cold stake key never sits on an always-on server.
  - Fetches XEL/USD from multiple independent public exchanges/aggregators,
    trims extreme outliers when >= 4 sources reply, and rejects wide spreads.
  - Checks `sf:<feed_id>:<cycle>:<owner>` before submitting so it never pays
    gas for a duplicate submission in the same cycle.
  - Optional `--auto-aggregate` triggers permissionless fallback aggregation
    if a closed cycle was not finalized by native `ScheduledExecution`.
"""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import statistics
import struct
import sys
import time
from pathlib import Path
from typing import Any, Optional

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "sdk" / "xvault"))

from xvault.core import CoreDeployment, ONE, read_oracle_status  # noqa: E402
from xvault.protocol import (  # noqa: E402
    DaemonClient,
    NETWORKS,
    ORACLE_ENTRY_IDS,
    RPCError,
    WalletClient,
    val_u64,
)


def compute_commit_hash(feed_id: int, cycle: int, price_u64: int, salt: bytes) -> str:
    """Compute hex SHA-256 commitment matching StakedOracle v3.1.0 `commit_hash_bytes`."""
    h = hashlib.sha256()
    h.update(b"XV_ORC_V1:")
    h.update(struct.pack(">QQQ", int(feed_id), int(cycle), int(price_u64)))
    h.update(salt)
    return h.hexdigest()


def compute_consensus_price(
    quotes: dict[str, float],
    max_spread_bps: int = 500,
    min_sources: int = 2,
) -> tuple[int, dict[str, Any]]:
    """Compute a trimmed-median USD price (1e8 scaled) from source quotes."""
    valid: list[tuple[str, float]] = []
    for name, val in quotes.items():
        try:
            f = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f) and f > 0:
            valid.append((name, f))

    if len(valid) < min_sources:
        raise ValueError(f"insufficient valid price sources ({len(valid)} < {min_sources})")

    valid.sort(key=lambda item: item[1])
    trimmed = valid[1:-1] if len(valid) >= 4 else valid
    prices = [p for _, p in trimmed]
    med = float(statistics.median(prices))
    if med <= 0:
        raise ValueError("computed median price is non-positive")

    spread_bps = int(round(((prices[-1] - prices[0]) / med) * 10_000))
    if spread_bps > max_spread_bps:
        raise ValueError(
            f"source spread too wide ({spread_bps} bps > {max_spread_bps} bps): "
            + ", ".join(f"{k}={v:.6f}" for k, v in valid)
        )

    return int(round(med * ONE)), {
        "median_usd": med,
        "spread_bps": spread_bps,
        "used_sources": [k for k, _ in trimmed],
        "all_sources": {k: v for k, v in valid},
    }


def check_price_bounds(price_u64: int, min_price: int, max_price: int) -> None:
    if price_u64 <= 0:
        raise ValueError("price must be > 0")
    if min_price > 0 and price_u64 < min_price:
        raise ValueError(f"price {price_u64} below feed min_price {min_price}")
    if max_price > 0 and price_u64 > max_price:
        raise ValueError(f"price {price_u64} above feed max_price {max_price}")


def evaluate_cycle_action(
    topo: int,
    cycle_len: int,
    submitted_current: bool,
    last_agg_topo: int,
    cb_tripped: bool,
    feed_paused: bool,
) -> dict[str, Any]:
    """Decide whether to submit a price and/or run fallback aggregation."""
    if cycle_len <= 0:
        raise ValueError("cycle_len must be > 0")
    cycle = topo // cycle_len
    if feed_paused:
        return {
            "cycle": cycle,
            "should_submit": False,
            "fallback_aggregate_cycle": None,
            "reason": "feed_paused",
        }
    if cb_tripped:
        return {
            "cycle": cycle,
            "should_submit": False,
            "fallback_aggregate_cycle": None,
            "reason": "circuit_breaker_tripped",
        }

    fallback_cycle: Optional[int] = None
    if cycle > 0:
        prev_cycle_start = (cycle - 1) * cycle_len
        if last_agg_topo < prev_cycle_start:
            fallback_cycle = cycle - 1

    return {
        "cycle": cycle,
        "should_submit": not submitted_current,
        "fallback_aggregate_cycle": fallback_cycle,
        "reason": "already_submitted" if submitted_current else "submit_ready",
    }


def _http_json(url: str, timeout: float = 8.0) -> Any:
    r = requests.get(url, timeout=timeout, headers={"User-Agent": "xelisvault-oracle-feeder/1.0"})
    r.raise_for_status()
    return r.json()


def fetch_xel_usd_quotes() -> dict[str, float]:
    """Best-effort fetch from independent public XEL/USD & XEL/USDT markets."""
    quotes: dict[str, float] = {}
    fetchers = {
        "coingecko": lambda: float(_http_json("https://api.coingecko.com/api/v3/simple/price?ids=xelis&vs_currencies=usd")["xelis"]["usd"]),
        "coinpaprika": lambda: float(_http_json("https://api.coinpaprika.com/v1/tickers/xel-xelis")["quotes"]["USD"]["price"]),
        "mexc": lambda: float(_http_json("https://api.mexc.com/api/v3/ticker/price?symbol=XELUSDT")["price"]),
        "coinex": lambda: float(_http_json("https://api.coinex.com/v2/spot/ticker?market=XELUSDT")["data"][0]["last"]),
        "tradeogre": lambda: float(_http_json("https://tradeogre.com/api/v1/ticker/XEL-USDT")["price"]),
        "nonkyc": lambda: float(_http_json("https://api.nonkyc.io/api/v2/market/getbysymbol/XEL_USDT")["lastPrice"]),
    }
    for name, fn in fetchers.items():
        try:
            quotes[name] = fn()
        except Exception:
            continue
    return quotes


def run_once(
    daemon: DaemonClient,
    wallet: WalletClient,
    oracle_contract: str,
    feed_id: int,
    max_spread_bps: int,
    min_sources: int,
    auto_aggregate: bool,
    custom_price_usd: Optional[float],
    dry_run: bool,
) -> dict[str, Any]:
    topo = daemon.topoheight()
    status = read_oracle_status(daemon, oracle_contract, feed_id)
    feed = status["feed"]
    cycle_len = status["cycle_topos"]
    cycle = topo // cycle_len

    wallet_addr = wallet.address()
    owner_addr = daemon.read_key(oracle_contract, f"pfo:{wallet_addr}") or wallet_addr
    submitted_current = bool(daemon.read_key(oracle_contract, f"sf:{feed_id}:{cycle}:{owner_addr}"))

    decision = evaluate_cycle_action(
        topo=topo,
        cycle_len=cycle_len,
        submitted_current=submitted_current,
        last_agg_topo=feed["last_topo"],
        cb_tripped=feed["cb_tripped"],
        feed_paused=feed["paused"],
    )
    result: dict[str, Any] = {
        "topoheight": topo,
        "owner": owner_addr,
        "feeder": wallet_addr,
        **decision,
    }

    if auto_aggregate and decision["fallback_aggregate_cycle"] is not None:
        prev_c = decision["fallback_aggregate_cycle"]
        if dry_run:
            result["aggregate_action"] = f"dry-run:aggregate_feed({feed_id},{prev_c})"
        else:
            try:
                tx = wallet.invoke(
                    oracle_contract,
                    ORACLE_ENTRY_IDS["aggregate_feed"],
                    params=[val_u64(feed_id), val_u64(prev_c)],
                    max_gas=5_000_000,
                    permission="none",
                )
                wallet.wait_contract_execution(daemon, tx, timeout=60)
                result["aggregate_tx"] = tx
            except RPCError as exc:
                result["aggregate_error"] = str(exc)

    if not decision["should_submit"]:
        return result

    if custom_price_usd is not None:
        price_u64 = int(round(custom_price_usd * ONE))
        meta = {"median_usd": custom_price_usd, "spread_bps": 0, "used_sources": ["custom"]}
    else:
        quotes = fetch_xel_usd_quotes()
        price_u64, meta = compute_consensus_price(quotes, max_spread_bps=max_spread_bps, min_sources=min_sources)

    check_price_bounds(price_u64, feed["min_price"], feed["max_price"])
    result["price_u64"] = price_u64
    result["consensus"] = meta

    if dry_run:
        result["submit_action"] = f"dry-run:submit_price({feed_id},{price_u64})"
        return result

    tx = wallet.invoke(
        oracle_contract,
        ORACLE_ENTRY_IDS["submit_price"],
        params=[val_u64(feed_id), val_u64(price_u64)],
        max_gas=6_000_000,
        permission="none",
    )
    wallet.wait_contract_execution(daemon, tx, timeout=60)
    result["submit_tx"] = tx
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="StakedOracle v3 multi-source price feeder daemon")
    ap.add_argument("--network", choices=("testnet", "mainnet", "devnet"), default="testnet")
    ap.add_argument("--state", type=Path, default=None, help="Path to deployments/<net>-core.json")
    ap.add_argument("--oracle", default=None, help="StakedOracle contract hash (overrides --state)")
    ap.add_argument("--feed-id", type=int, default=0)
    ap.add_argument("--daemon-url", default=None)
    ap.add_argument("--wallet-url", default=os.environ.get("XELIS_WALLET_URL", "http://127.0.0.1:18082/json_rpc"))
    ap.add_argument("--wallet-user", default=os.environ.get("XELIS_WALLET_USER", "wallet"))
    ap.add_argument("--wallet-pass", default=os.environ.get("XELIS_WALLET_PASS", "testpass"))
    ap.add_argument("--max-spread-bps", type=int, default=500)
    ap.add_argument("--min-sources", type=int, default=2)
    ap.add_argument("--poll-seconds", type=float, default=15.0)
    ap.add_argument("--auto-aggregate", action="store_true")
    ap.add_argument("--custom-price-usd", type=float, default=None, help="Override API quotes (testnet/devnet)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    oracle_contract = args.oracle
    if not oracle_contract:
        state_path = args.state or (REPO_ROOT / "deployments" / f"{args.network}-core.json")
        dep = CoreDeployment.load(state_path)
        oracle_contract = dep.contracts.get("StakedOracle")
    if not oracle_contract:
        print("Missing StakedOracle contract hash (pass --oracle or --state)", file=sys.stderr)
        return 2

    if args.network == "mainnet" and args.custom_price_usd is not None:
        print("Refusing --custom-price-usd on mainnet", file=sys.stderr)
        return 2

    daemon = DaemonClient(args.daemon_url or NETWORKS[args.network]["daemon"])
    wallet = WalletClient(args.wallet_url, (args.wallet_user, args.wallet_pass))

    while True:
        try:
            res = run_once(
                daemon=daemon,
                wallet=wallet,
                oracle_contract=oracle_contract,
                feed_id=args.feed_id,
                max_spread_bps=args.max_spread_bps,
                min_sources=args.min_sources,
                auto_aggregate=args.auto_aggregate,
                custom_price_usd=args.custom_price_usd,
                dry_run=args.dry_run,
            )
            print(f"[oracle-feeder] {res}", flush=True)
        except Exception as exc:
            print(f"[oracle-feeder] ERROR: {exc}", file=sys.stderr, flush=True)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    sys.exit(main())
