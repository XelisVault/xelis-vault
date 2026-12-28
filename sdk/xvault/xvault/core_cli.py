"""
xvault.core_cli — `xvault core ...` CLI commands for Core v19
(VLTAsset, StakedOracle v3, VaultEngine v5, FeeRouter, Governance v3, VaultChat v2).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .core import (
    CoreDeployment,
    ONE,
    cr_bps,
    debt_of_shares,
    fmt_atomic,
    read_core_snapshot,
    read_vault,
    read_vault_status,
)
from .protocol import (
    CHAT_ENTRY_IDS,
    DaemonClient,
    FEE_ROUTER_ENTRY_IDS,
    GOVERNANCE_ENTRY_IDS,
    NETWORKS,
    ORACLE_ENTRY_IDS,
    VAULT_ENTRY_IDS,
    VLT_ASSET_ENTRY_IDS,
    WALLET_AUTH,
    WALLET_URL,
    WalletClient,
    ZERO_HASH,
    val_u64,
)


def _load_dep(args) -> CoreDeployment:
    return CoreDeployment.load(Path(args.state))


def _daemon(args, dep: CoreDeployment) -> DaemonClient:
    net = getattr(args, "network", None) or dep.network or "testnet"
    url = getattr(args, "daemon", None) or NETWORKS[net]["daemon"]
    return DaemonClient(url)


def _wallet(args) -> WalletClient:
    url = getattr(args, "wallet_url", None) or WALLET_URL
    return WalletClient(url, WALLET_AUTH)


def _send_or_print(args, daemon: DaemonClient, contract: str, entry_id: int,
                   params: list, deposits: dict | None = None,
                   max_gas: int = 6_000_000) -> None:
    print(f"  contract : {contract}")
    print(f"  entry_id : {entry_id}")
    print(f"  params   : {json.dumps(params)}")
    if deposits:
        print(f"  deposits : {json.dumps(deposits)}")
    if not getattr(args, "broadcast", False):
        print("  (dry-run: pass --broadcast to submit via local wallet)")
        return
    w = _wallet(args)
    tx = w.invoke(contract, entry_id, params=params, deposits=deposits, max_gas=max_gas)
    print(f"  tx_hash  : {tx}")
    w.wait_contract_execution(daemon, tx, timeout=90)
    print("  status   : confirmed (exit_code = 0)")


def cmd_core_entries(_args) -> None:
    tables = [
        ("VLTAsset", VLT_ASSET_ENTRY_IDS),
        ("StakedOracle", ORACLE_ENTRY_IDS),
        ("VaultEngine", VAULT_ENTRY_IDS),
        ("FeeRouter", FEE_ROUTER_ENTRY_IDS),
        ("Governance", GOVERNANCE_ENTRY_IDS),
        ("VaultChat", CHAT_ENTRY_IDS),
    ]
    for name, table in tables:
        print(f"\n[{name}]")
        for k, v in table.items():
            print(f"  {v:3d}  {k}")


def cmd_core_status(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    snap = read_core_snapshot(d, dep)
    if args.json:
        print(json.dumps(snap, indent=2))
        return
    print(f"=== XelisVault Core v19 ({snap['network']} @ topo #{snap['topoheight']:,}) ===")
    if "vlt" in snap:
        v = snap["vlt"]
        print(f"\n[VLTAsset] {v['contract']}")
        print(f"  VLT asset    : {v['vlt_asset']}")
        print(f"  allocated    : {fmt_atomic(v['allocated'])} VLT  (genesis_done={v['genesis_done']}, gov_locked={v['gov_locked']})")
    if "oracle" in snap:
        o = snap["oracle"]
        f = o["feed"]
        print(f"\n[StakedOracle] {o['contract']}")
        print(f"  feed #{o['feed_id']} ({f['name']}) : ${fmt_atomic(f['price'])}  TWAP ${fmt_atomic(f['twap'])}  last_topo={f['last_topo']}  cb={f['cb_tripped']}  paused={f['paused']}")
        print(f"  providers    : {o['provider_count']}  staked={fmt_atomic(o['total_staked'])}  fees_owed={fmt_atomic(o['fees_owed'])} XEL  gov_locked={o['gov_locked']}")
    if "vault" in snap:
        ve = snap["vault"]
        tcr = "inf" if ve["tcr_bps"] >= (1 << 63) else f"{ve['tcr_bps']/100:.2f}%"
        print(f"\n[VaultEngine] {ve['contract']}")
        print(f"  xUSD asset   : {ve['xusd_asset']}")
        print(f"  vaults       : {ve['vault_count']}  coll={fmt_atomic(ve['total_coll'])} XEL  debt={fmt_atomic(ve['total_debt'])} xUSD  TCR={tcr}")
        print(f"  stability    : {fmt_atomic(ve['sp_total_dep'])} xUSD  bad_debt={fmt_atomic(ve['bad_debt'])}  recovery={ve['recovery_mode']}  paused={ve['paused']}  shutdown={ve['shutdown']}")
        print(f"  pending fees : {fmt_atomic(ve['fees_xel'])} XEL / {fmt_atomic(ve['fees_xusd'])} xUSD  gov_locked={ve['gov_locked']}")
    if "fee_router" in snap:
        fr = snap["fee_router"]
        print(f"\n[FeeRouter] {fr['contract']}")
        print(f"  splits bps   : stakers={fr['split_stakers_bps']} buffer={fr['split_buffer_bps']} oracle={fr['split_oracle_bps']} treasury={fr['split_treasury_bps']}")
        print(f"  buffer/trs   : buf={fmt_atomic(fr['buffer_xel'])} XEL / {fmt_atomic(fr['buffer_xusd'])} xUSD  trs={fmt_atomic(fr['treasury_xel'])} XEL / {fmt_atomic(fr['treasury_xusd'])} xUSD")
    if "governance" in snap:
        g = snap["governance"]
        print(f"\n[Governance] {g['contract']}")
        print(f"  staked/vp    : {fmt_atomic(g['total_staked'])} VLT  VP={fmt_atomic(g['total_vp'])}")
        print(f"  proposals    : {g['prop_count']}  guardian_ops={g['gprop_count']}  guardians={g['guardian_count']} (quorum {g['guardian_quorum']})")


def cmd_core_vault_info(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    vs = read_vault_status(d, dep.contracts["VaultEngine"], dep.contracts.get("StakedOracle"))
    v = read_vault(d, dep.contracts["VaultEngine"], args.vid, vs["l_coll"], vs["l_shares"], vs["l_principal"])
    if v is None:
        raise RuntimeError(f"vault #{args.vid} does not exist")
    debt = debt_of_shares(v["shares"], vs["fee_index"])
    ratio = cr_bps(v["coll"], debt, vs["price"]) if vs["price"] > 0 else 0
    thresh = vs["min_cr_bps"] if vs["recovery_mode"] else vs["liq_cr_bps"]
    info = {
        **v,
        "debt": debt,
        "cr_bps": ratio,
        "liq_threshold_bps": thresh,
        "liquidatable": debt > 0 and vs["price"] > 0 and ratio < thresh,
    }
    print(json.dumps(info, indent=2))


def cmd_core_open_vault(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    amt = int(round(args.xel * ONE))
    _send_or_print(args, d, dep.contracts["VaultEngine"], VAULT_ENTRY_IDS["open_vault"],
                   [], deposits={ZERO_HASH: {"amount": amt}})


def cmd_core_borrow(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    amt = int(round(args.xusd * ONE))
    _send_or_print(args, d, dep.contracts["VaultEngine"], VAULT_ENTRY_IDS["borrow"],
                   [val_u64(args.vid), val_u64(amt)])


def cmd_core_repay(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    amt = int(round(args.xusd * ONE))
    xusd = dep.assets["xUSD"]
    _send_or_print(args, d, dep.contracts["VaultEngine"], VAULT_ENTRY_IDS["repay"],
                   [val_u64(args.vid)], deposits={xusd: {"amount": amt}})


def cmd_core_sp_deposit(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    amt = int(round(args.xusd * ONE))
    xusd = dep.assets["xUSD"]
    _send_or_print(args, d, dep.contracts["VaultEngine"], VAULT_ENTRY_IDS["sp_deposit"],
                   [], deposits={xusd: {"amount": amt}})


def cmd_core_sp_claim(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    _send_or_print(args, d, dep.contracts["VaultEngine"], VAULT_ENTRY_IDS["sp_claim"], [])


def cmd_core_liquidate(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    _send_or_print(args, d, dep.contracts["VaultEngine"], VAULT_ENTRY_IDS["liquidate"],
                   [val_u64(args.vid)], max_gas=8_000_000)


def cmd_core_redeem(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    amt = int(round(args.xusd * ONE))
    min_xel = int(round(args.min_xel * ONE))
    xusd = dep.assets["xUSD"]
    _send_or_print(args, d, dep.contracts["VaultEngine"], VAULT_ENTRY_IDS["redeem"],
                   [val_u64(min_xel)], deposits={xusd: {"amount": amt}}, max_gas=10_000_000)


def cmd_core_distribute_fees(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    steps = [
        (dep.contracts["VaultEngine"], VAULT_ENTRY_IDS["flush_fees"]),
        (dep.contracts["StakedOracle"], ORACLE_ENTRY_IDS["flush_fees"]),
        (dep.contracts["FeeRouter"], FEE_ROUTER_ENTRY_IDS["distribute"]),
        (dep.contracts["Governance"], GOVERNANCE_ENTRY_IDS["sync_rewards"]),
    ]
    for contract, entry_id in steps:
        _send_or_print(args, d, contract, entry_id, [])


def cmd_core_claim_vested(args) -> None:
    dep = _load_dep(args)
    d = _daemon(args, dep)
    _send_or_print(args, d, dep.contracts["VLTAsset"], VLT_ASSET_ENTRY_IDS["claim_vested"],
                   [val_u64(args.vest_id)])


def register_subparser(sub: Any) -> None:
    core = sub.add_parser("core", help="Core v19 (xUSD / VLT / Oracle / FeeRouter / Governance)")
    cs = core.add_subparsers(dest="core_cmd", required=True)

    def add_common(p):
        p.add_argument("--state", required=True, help="deployments/<network>-core.json")
        p.add_argument("--network", choices=("mainnet", "testnet", "devnet"))
        p.add_argument("--daemon")
        p.add_argument("--wallet-url")

    sp = cs.add_parser("entries", help="list verified Core v19 entry IDs")
    sp.set_defaults(func=cmd_core_entries)

    sp = cs.add_parser("status", help="read live status across all Core v19 contracts")
    add_common(sp)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_core_status)

    sp = cs.add_parser("vault-info", help="inspect a single vault with redistribution preview")
    add_common(sp)
    sp.add_argument("--vid", type=int, required=True)
    sp.set_defaults(func=cmd_core_vault_info)

    sp = cs.add_parser("open-vault", help="open a new XEL CDP vault")
    add_common(sp)
    sp.add_argument("--xel", type=float, required=True)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_open_vault)

    sp = cs.add_parser("borrow", help="borrow xUSD from a vault")
    add_common(sp)
    sp.add_argument("--vid", type=int, required=True)
    sp.add_argument("--xusd", type=float, required=True)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_borrow)

    sp = cs.add_parser("repay", help="repay xUSD debt on a vault")
    add_common(sp)
    sp.add_argument("--vid", type=int, required=True)
    sp.add_argument("--xusd", type=float, required=True)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_repay)

    sp = cs.add_parser("sp-deposit", help="deposit xUSD into the Stability Pool")
    add_common(sp)
    sp.add_argument("--xusd", type=float, required=True)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_sp_deposit)

    sp = cs.add_parser("sp-claim", help="claim Stability Pool XEL + xUSD gains")
    add_common(sp)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_sp_claim)

    sp = cs.add_parser("liquidate", help="liquidate an underwater vault")
    add_common(sp)
    sp.add_argument("--vid", type=int, required=True)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_liquidate)

    sp = cs.add_parser("redeem", help="redeem xUSD against lowest-CR vaults via BTreeStore")
    add_common(sp)
    sp.add_argument("--xusd", type=float, required=True)
    sp.add_argument("--min-xel", type=float, default=0.0)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_redeem)

    sp = cs.add_parser("distribute-fees", help="flush fees -> distribute -> sync Governance rewards")
    add_common(sp)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_distribute_fees)

    sp = cs.add_parser("claim-vested", help="claim unlocked VLT vesting")
    add_common(sp)
    sp.add_argument("--vest-id", type=int, required=True)
    sp.add_argument("--broadcast", action="store_true")
    sp.set_defaults(func=cmd_core_claim_vested)
