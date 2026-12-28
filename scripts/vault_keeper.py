#!/usr/bin/env python3
"""
vault_keeper.py — Liquidation keeper, revenue-pipeline trigger, and health monitor
for XelisVault Core v19 (VaultEngine v5, StakedOracle v3, FeeRouter v1, Governance v3).

Capabilities:
  - Scans vaults with exact VaultEngine redistribution math (preview_vault_with_redistribution).
  - Finds & sorts underwater vaults in both Normal Mode (CR < LCR) and Recovery Mode (CR < MCR).
  - Triggers fee flushing (`VaultEngine.flush_fees`, `StakedOracle.flush_fees`),
    `FeeRouter.distribute`, and `Governance.sync_rewards` once accrued pots pass thresholds.
  - Read-only `--status-only` / `--json` mode requires NO wallet and emits webhook alerts.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "sdk" / "xvault"))

from xvault.core import (  # noqa: E402
    CoreDeployment,
    ONE,
    cr_bps,
    debt_of_shares,
    preview_vault_with_redistribution,
    read_core_snapshot,
    read_vault,
)
from xvault.protocol import (  # noqa: E402
    DaemonClient,
    FEE_ROUTER_ENTRY_IDS,
    GOVERNANCE_ENTRY_IDS,
    NETWORKS,
    ORACLE_ENTRY_IDS,
    VAULT_ENTRY_IDS,
    WalletClient,
    val_u64,
)


def find_liquidation_candidates(
    vaults: list[dict[str, Any]],
    price: int,
    now_idx: int,
    l_coll: int,
    l_sh: int,
    l_pr: int,
    lcr_bps: int,
    mcr_bps: int,
    recovery_mode: bool,
) -> list[dict[str, Any]]:
    """Return liquidatable vaults sorted ascending by CR (most underwater first)."""
    if price <= 0:
        return []
    threshold = mcr_bps if recovery_mode else lcr_bps
    out: list[dict[str, Any]] = []
    for v in vaults:
        if "raw_coll" in v and "raw_shares" in v and "raw_principal" in v:
            coll, shares, principal = preview_vault_with_redistribution(
                int(v["raw_coll"]),
                int(v["raw_shares"]),
                int(v["raw_principal"]),
                int(v.get("rc", 0)),
                int(v.get("rd", 0)),
                int(v.get("rp", 0)),
                l_coll,
                l_sh,
                l_pr,
            )
        else:
            coll = int(v.get("coll", 0))
            shares = int(v.get("shares", 0))
            principal = int(v.get("principal", 0))
        if shares <= 0:
            continue
        debt = debt_of_shares(shares, now_idx)
        if debt <= 0:
            continue
        ratio = cr_bps(coll, debt, price)
        if ratio < threshold:
            out.append({
                "vid": int(v["vid"]),
                "owner": v.get("owner"),
                "coll": coll,
                "shares": shares,
                "principal": principal,
                "debt": debt,
                "cr_bps": ratio,
                "threshold_bps": threshold,
            })
    out.sort(key=lambda item: (item["cr_bps"], item["vid"]))
    return out


def evaluate_hygiene_actions(
    vault_status: dict[str, Any],
    oracle_status: dict[str, Any],
    fee_router_status: dict[str, Any],
    min_flush_xel: int,
    min_flush_xusd: int,
) -> list[str]:
    """Return ordered fee/reward hygiene entry calls to trigger."""
    actions: list[str] = []
    if vault_status.get("fees_xel", 0) >= min_flush_xel or vault_status.get("fees_xusd", 0) >= min_flush_xusd:
        actions.append("vault_flush_fees")
    if oracle_status.get("fees_owed", 0) >= min_flush_xel:
        actions.append("oracle_flush_fees")
    pend_fr = (
        fee_router_status.get("pending_stakers_xel", 0)
        + fee_router_status.get("pending_oracle_xel", 0)
    )
    if (
        actions
        or pend_fr >= min_flush_xel
        or fee_router_status.get("pending_stakers_xusd", 0) >= min_flush_xusd
    ):
        actions.append("fee_router_distribute")
    if (
        fee_router_status.get("pending_stakers_xel", 0) >= min_flush_xel
        or fee_router_status.get("pending_stakers_xusd", 0) >= min_flush_xusd
        or "fee_router_distribute" in actions
    ):
        actions.append("gov_sync_rewards")
    return actions


def build_health_alerts(
    snapshot: dict[str, Any],
    cur_topo: int,
    liquidatable_count: int = 0,
) -> list[str]:
    """Return human-readable critical/warning alerts for monitoring webhooks."""
    alerts: list[str] = []
    oracle = snapshot.get("oracle") or {}
    feed = oracle.get("feed") or {}
    vault = snapshot.get("vault") or {}
    gov = snapshot.get("governance") or {}

    if feed.get("cb_tripped"):
        alerts.append("CRITICAL: StakedOracle circuit breaker is TRIPPED")
    if feed.get("paused"):
        alerts.append("WARNING: StakedOracle feed is PAUSED")
    last_topo = int(feed.get("last_topo", 0))
    max_stale = int(feed.get("max_stale_topos", 360))
    if last_topo > 0 and cur_topo - last_topo > max_stale:
        alerts.append(
            f"CRITICAL: StakedOracle price is STALE ({cur_topo - last_topo} > {max_stale} topos)"
        )
    if vault.get("shutdown"):
        alerts.append("CRITICAL: VaultEngine GLOBAL SHUTDOWN is active")
    if vault.get("paused"):
        alerts.append("WARNING: VaultEngine is PAUSED")
    if vault.get("recovery_mode"):
        tcr = int(vault.get("tcr_bps", 0)) / 100.0
        alerts.append(f"CRITICAL: VaultEngine RECOVERY MODE active (TCR {tcr:.2f}%)")
    if gov.get("paused"):
        alerts.append("WARNING: Governance is PAUSED")
    if liquidatable_count > 0:
        alerts.append(f"ACTION: {liquidatable_count} vault(s) eligible for liquidation")

    total_debt = int(vault.get("total_debt", 0))
    sp_dep = int(vault.get("sp_total_dep", 0))
    if total_debt > 0 and sp_dep * 10 < total_debt:
        alerts.append(
            f"WARNING: Low Stability Pool coverage ({sp_dep / ONE:.2f} xUSD vs {total_debt / ONE:.2f} xUSD debt)"
        )
    return alerts


def send_webhook(url: str, alerts: list[str], network: str, topo: int) -> None:
    content = f"[XelisVault {network} #{topo}]\n" + "\n".join(f"- {a}" for a in alerts)
    try:
        requests.post(url, json={"content": content, "text": content}, timeout=8.0)
    except Exception:
        pass


def scan_all_vaults(daemon: DaemonClient, vault_status: dict[str, Any]) -> list[dict[str, Any]]:
    contract = vault_status["contract"]
    count = int(vault_status.get("vault_count", 0))
    l_coll = int(vault_status.get("l_coll", 0))
    l_sh = int(vault_status.get("l_shares", 0))
    l_pr = int(vault_status.get("l_principal", 0))
    vaults: list[dict[str, Any]] = []
    for vid in range(count):
        v = read_vault(daemon, contract, vid, l_coll=l_coll, l_sh=l_sh, l_pr=l_pr)
        if v is not None and v["shares"] > 0:
            vaults.append(v)
    return vaults


def run_cycle(
    daemon: DaemonClient,
    dep: CoreDeployment,
    wallet: Optional[WalletClient],
    min_flush_xel: int,
    min_flush_xusd: int,
    dry_run: bool,
    status_only: bool,
) -> dict[str, Any]:
    snap = read_core_snapshot(daemon, dep)
    cur_topo = int(snap["topoheight"])
    v_status = snap.get("vault") or {}
    o_status = snap.get("oracle") or {}
    f_status = snap.get("fee_router") or {}

    vaults = scan_all_vaults(daemon, v_status) if v_status.get("contract") else []
    candidates = find_liquidation_candidates(
        vaults=vaults,
        price=int(v_status.get("price", 0)),
        now_idx=int(v_status.get("fee_index", 0)),
        l_coll=int(v_status.get("l_coll", 0)),
        l_sh=int(v_status.get("l_shares", 0)),
        l_pr=int(v_status.get("l_principal", 0)),
        lcr_bps=int(v_status.get("liq_cr_bps", 15_000)),
        mcr_bps=int(v_status.get("min_cr_bps", 20_000)),
        recovery_mode=bool(v_status.get("recovery_mode", False)),
    )
    hygiene = evaluate_hygiene_actions(v_status, o_status, f_status, min_flush_xel, min_flush_xusd)
    alerts = build_health_alerts(snap, cur_topo, len(candidates))

    report: dict[str, Any] = {
        "topoheight": cur_topo,
        "network": dep.network,
        "active_vaults": len(vaults),
        "liquidation_candidates": candidates,
        "hygiene_actions": hygiene,
        "alerts": alerts,
        "executed": [],
    }

    if status_only or wallet is None:
        return report

    c = dep.contracts
    for cand in candidates:
        vid = cand["vid"]
        if dry_run:
            report["executed"].append(f"dry-run:liquidate({vid})")
            continue
        tx = wallet.invoke(
            c["VaultEngine"],
            VAULT_ENTRY_IDS["liquidate"],
            params=[val_u64(vid)],
            max_gas=8_000_000,
            permission="none",
        )
        wallet.wait_contract_execution(daemon, tx, timeout=60)
        report["executed"].append({"action": "liquidate", "vid": vid, "tx": tx})

    action_map = {
        "vault_flush_fees": (c.get("VaultEngine"), VAULT_ENTRY_IDS["flush_fees"]),
        "oracle_flush_fees": (c.get("StakedOracle"), ORACLE_ENTRY_IDS["flush_fees"]),
        "fee_router_distribute": (c.get("FeeRouter"), FEE_ROUTER_ENTRY_IDS["distribute"]),
        "gov_sync_rewards": (c.get("Governance"), GOVERNANCE_ENTRY_IDS["sync_rewards"]),
    }
    for act in hygiene:
        target, entry_id = action_map[act]
        if not target:
            continue
        if dry_run:
            report["executed"].append(f"dry-run:{act}")
            continue
        tx = wallet.invoke(target, entry_id, params=[], max_gas=6_000_000, permission="none")
        wallet.wait_contract_execution(daemon, tx, timeout=60)
        report["executed"].append({"action": act, "tx": tx})

    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="VaultEngine v5 liquidation keeper & health monitor")
    ap.add_argument("--network", choices=("testnet", "mainnet", "devnet"), default="testnet")
    ap.add_argument("--state", type=Path, default=None)
    ap.add_argument("--daemon-url", default=None)
    ap.add_argument("--wallet-url", default=os.environ.get("XELIS_WALLET_URL", "http://127.0.0.1:18082/json_rpc"))
    ap.add_argument("--wallet-user", default=os.environ.get("XELIS_WALLET_USER", "wallet"))
    ap.add_argument("--wallet-pass", default=os.environ.get("XELIS_WALLET_PASS", "testpass"))
    ap.add_argument("--min-flush-xel", type=int, default=10 * ONE)
    ap.add_argument("--min-flush-xusd", type=int, default=10 * ONE)
    ap.add_argument("--poll-seconds", type=float, default=20.0)
    ap.add_argument("--webhook-url", default=os.environ.get("XVAULT_ALERT_WEBHOOK", ""))
    ap.add_argument("--status-only", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)

    state_path = args.state or (REPO_ROOT / "deployments" / f"{args.network}-core.json")
    dep = CoreDeployment.load(state_path)
    if not dep.contracts.get("VaultEngine"):
        print(f"No VaultEngine deployment found in {state_path}", file=sys.stderr)
        return 2

    daemon = DaemonClient(args.daemon_url or NETWORKS[args.network]["daemon"])
    wallet = None if args.status_only else WalletClient(args.wallet_url, (args.wallet_user, args.wallet_pass))
    last_alert_sig = ""

    while True:
        try:
            report = run_cycle(
                daemon=daemon,
                dep=dep,
                wallet=wallet,
                min_flush_xel=args.min_flush_xel,
                min_flush_xusd=args.min_flush_xusd,
                dry_run=args.dry_run,
                status_only=args.status_only,
            )
            if args.json:
                print(json.dumps(report, indent=2), flush=True)
            else:
                print(f"[vault-keeper] topo={report['topoheight']} vaults={report['active_vaults']} liq={len(report['liquidation_candidates'])} hygiene={report['hygiene_actions']} alerts={report['alerts']}", flush=True)

            sig = "|".join(report["alerts"])
            if args.webhook_url and sig and sig != last_alert_sig:
                send_webhook(args.webhook_url, report["alerts"], dep.network, report["topoheight"])
                last_alert_sig = sig
            elif not sig:
                last_alert_sig = ""
        except Exception as exc:
            print(f"[vault-keeper] ERROR: {exc}", file=sys.stderr, flush=True)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    sys.exit(main())
