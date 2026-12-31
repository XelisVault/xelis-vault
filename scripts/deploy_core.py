#!/usr/bin/env python3
"""
deploy_core.py — Resumable deployer & genesis wirer for XelisVault Core v19.

Deploys and wires the 6 Core v19 contracts in strict dependency order:
  1. VLTAsset      -> init_vlt(vlt_asset_id)
  2. StakedOracle  -> set_stake_asset(VLT or XEL), add_feed(...)
  3. VaultEngine   -> init_xusd(xusd_asset_id), set_oracle(oracle, feed_id)
  4. FeeRouter     -> set_targets(oracle, xusd_asset, vlt_asset)
  5. Governance    -> set_assets(vlt_asset, xusd_asset), optional Guardian setup
  6. Cross-wiring  -> set_fee_router + set_governance on all 4 governed contracts
  7. Optional      -> VLT genesis plan allocations (vestings / releases)
  8. Explicit only -> --finalize-genesis and --lock-governance (IRREVERSIBLE)

State is saved atomically after every confirmed step to deployments/<network>-core.json
so interrupted deployments resume cleanly without duplicating transactions.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "sdk" / "xvault"))

from xvault.core import (  # noqa: E402
    CoreDeployment,
    MAX_VESTING_TOPOS,
    ONE,
    VLT_TOTAL_SUPPLY,
    read_core_snapshot,
)
from xvault.protocol import (  # noqa: E402
    DaemonClient,
    FEE_ROUTER_ENTRY_IDS,
    GOVERNANCE_ENTRY_IDS,
    NETWORKS,
    ORACLE_ENTRY_IDS,
    PSM_ENTRY_IDS,
    MIXER_ASSET_ENTRY_IDS,
    VAULT_ENTRY_IDS,
    VLT_ASSET_ENTRY_IDS,
    WalletClient,
    ZERO_HASH,
    val_addr,
    val_bool,
    val_hash,
    val_str,
    val_u8,
    val_u16,
    val_u64,
)

CONTRACT_SOURCES = {
    "VLTAsset": REPO_ROOT / "contracts/token/VLTAsset.slx",
    "StakedOracle": REPO_ROOT / "contracts/oracle/StakedOracle.slx",
    "VaultEngine": REPO_ROOT / "contracts/vault/VaultEngine.slx",
    "FeeRouter": REPO_ROOT / "contracts/revenue/FeeRouter.slx",
    "Governance": REPO_ROOT / "contracts/governance/Governance.slx",
    "VaultChat": REPO_ROOT / "contracts/chat/VaultChat.slx",
    "PegStabilityModule": REPO_ROOT / "contracts/psm/PegStabilityModule.slx",
    "PrivacyMixerAsset": REPO_ROOT / "contracts/mixer/PrivacyMixerAsset.slx",
}

ASSET_CREATE_DEPOSIT_XEL = 100_000_000  # 1.0 XEL earmarked (unused refunded by Asset::create delta)
GOP_ADD = 1
GOP_QUORUM = 3


def validate_genesis_plan(plan: dict[str, Any]) -> list[str]:
    """Validate a VLT genesis allocation plan against VLTAsset.slx rules."""
    errors: list[str] = []
    total = 0

    for idx, v in enumerate(plan.get("vestings") or []):
        amt = int(v.get("amount", 0))
        cliff = int(v.get("cliff_topos", 0))
        dur = int(v.get("duration_topos", 0))
        ben = str(v.get("beneficiary", "")).strip()
        if not ben:
            errors.append(f"vestings[{idx}]: missing beneficiary")
        if amt <= 0:
            errors.append(f"vestings[{idx}]: amount must be > 0")
        if cliff < 0 or dur <= 0 or cliff > dur or dur > MAX_VESTING_TOPOS:
            errors.append(
                f"vestings[{idx}]: invalid cliff/duration ({cliff}/{dur}, max {MAX_VESTING_TOPOS})"
            )
        total += amt

    for idx, r in enumerate(plan.get("contract_releases") or []):
        amt = int(r.get("amount", 0))
        dest = str(r.get("dest_contract", "")).strip()
        if not dest:
            errors.append(f"contract_releases[{idx}]: missing dest_contract")
        if amt <= 0:
            errors.append(f"contract_releases[{idx}]: amount must be > 0")
        total += amt

    for idx, r in enumerate(plan.get("address_releases") or []):
        amt = int(r.get("amount", 0))
        dest = str(r.get("dest", "")).strip()
        if not dest:
            errors.append(f"address_releases[{idx}]: missing dest")
        if amt <= 0:
            errors.append(f"address_releases[{idx}]: amount must be > 0")
        total += amt

    if total > VLT_TOTAL_SUPPLY:
        errors.append(
            f"total VLT allocation ({total}) exceeds VLT_TOTAL_SUPPLY ({VLT_TOTAL_SUPPLY})"
        )
    return errors


def validate_guardians(guardians: list[str], quorum: int) -> list[str]:
    """Validate Governance v3 multisig guardian configuration."""
    if not guardians:
        return []
    errors: list[str] = []
    clean = [g.strip() for g in guardians if g.strip()]
    if len(clean) != len(set(clean)):
        errors.append("guardian addresses must be unique")
    if len(clean) < 3 or len(clean) > 7:
        errors.append(f"guardian count must be between 3 and 7 (got {len(clean)})")
    if quorum < 2 or quorum > len(clean):
        errors.append(f"guardian quorum must be between 2 and {len(clean)} (got {quorum})")
    return errors


def build_deployment_plan(
    state: CoreDeployment,
    stake_asset: str = "vlt",
    feed_name: str = "XEL/USD",
    genesis_plan: Optional[dict[str, Any]] = None,
    finalize_genesis: bool = False,
    lock_governance: bool = False,
) -> list[str]:
    """Return ordered list of human-readable steps remaining for this deployment."""
    steps: list[str] = []
    for name in ("VLTAsset", "StakedOracle", "VaultEngine", "FeeRouter", "Governance", "VaultChat"):
        if name not in state.contracts:
            steps.append(f"deploy:{name}")

    if "vlt_init" not in state.steps:
        steps.append("call:VLTAsset.init_vlt")
    if "oracle_set_stake_asset" not in state.steps:
        steps.append(f"call:StakedOracle.set_stake_asset({stake_asset})")
    if "oracle_add_feed" not in state.steps:
        steps.append(f"call:StakedOracle.add_feed({feed_name})")
    if "vault_init_xusd" not in state.steps:
        steps.append("call:VaultEngine.init_xusd")
    if "vault_set_oracle" not in state.steps:
        steps.append("call:VaultEngine.set_oracle")
    if "fee_router_set_targets" not in state.steps:
        steps.append("call:FeeRouter.set_targets")
    if "governance_set_assets" not in state.steps:
        steps.append("call:Governance.set_assets")

    for label in (
        "vault_set_fee_router",
        "oracle_set_fee_router",
        "vlt_set_governance",
        "oracle_set_governance",
        "vault_set_governance",
        "fee_router_set_governance",
    ):
        if label not in state.steps:
            steps.append(f"wire:{label}")

    if genesis_plan:
        for i, v in enumerate(genesis_plan.get("vestings") or []):
            key = f"genesis_vesting_{i}_{v.get('label', i)}"
            if key not in state.steps:
                steps.append(f"genesis:{key}")
        for i, r in enumerate(genesis_plan.get("contract_releases") or []):
            key = f"genesis_contract_{i}_{r.get('label', i)}"
            if key not in state.steps:
                steps.append(f"genesis:{key}")
        for i, r in enumerate(genesis_plan.get("address_releases") or []):
            key = f"genesis_address_{i}_{r.get('label', i)}"
            if key not in state.steps:
                steps.append(f"genesis:{key}")

    if finalize_genesis and not state.genesis_finalized:
        steps.append("irreversible:VLTAsset.finalize_genesis")
    if lock_governance and not state.governance_locked:
        for name in ("VLTAsset", "StakedOracle", "VaultEngine", "FeeRouter"):
            key = f"lock_gov_{name}"
            if key not in state.steps:
                steps.append(f"irreversible:{name}.lock_governance")
    return steps


def compile_contract_hex(name: str, silex_cli: str) -> str:
    src = CONTRACT_SOURCES[name]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / f"{name}.slxc"
        subprocess.run([silex_cli, "compile", str(src), "-o", str(out)], check=True)
        return out.read_bytes().hex()


def verify_wiring(daemon: DaemonClient, state: CoreDeployment) -> list[str]:
    snap = read_core_snapshot(daemon, state)
    issues: list[str] = []
    gov = state.contracts.get("Governance")
    orc = state.contracts.get("StakedOracle")
    frt = state.contracts.get("FeeRouter")
    vlt_asset = snap.get("vlt", {}).get("vlt_asset")
    xusd_asset = snap.get("vault", {}).get("xusd_asset")

    if not vlt_asset:
        issues.append("VLTAsset has not created VLT asset yet")
    if not xusd_asset:
        issues.append("VaultEngine has not created xUSD asset yet")
    if snap.get("vault", {}).get("oracle") != orc:
        issues.append("VaultEngine.oracle does not match StakedOracle")
    if snap.get("vault", {}).get("fee_router") != frt:
        issues.append("VaultEngine.fee_router does not match FeeRouter")
    if snap.get("oracle", {}).get("fee_router") != frt:
        issues.append("StakedOracle.fee_router does not match FeeRouter")
    if snap.get("fee_router", {}).get("oracle") != orc:
        issues.append("FeeRouter.oracle does not match StakedOracle")
    for section in ("vlt", "oracle", "vault", "fee_router"):
        if snap.get(section, {}).get("gov") != gov:
            issues.append(f"{section}.gov does not match Governance")
    if snap.get("governance", {}).get("vlt_asset") != vlt_asset:
        issues.append("Governance.vlt_asset mismatch")
    if snap.get("governance", {}).get("xusd_asset") != xusd_asset:
        issues.append("Governance.xusd_asset mismatch")
    return issues


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deploy & wire XelisVault Core v19 contracts")
    ap.add_argument("--network", required=True, choices=("testnet", "mainnet", "devnet"))
    ap.add_argument("--state", type=Path, default=None)
    ap.add_argument("--daemon-url", default=None)
    ap.add_argument("--wallet-url", default=os.environ.get("XELIS_WALLET_URL", "http://127.0.0.1:18082/json_rpc"))
    ap.add_argument("--wallet-user", default=os.environ.get("XELIS_WALLET_USER", "wallet"))
    ap.add_argument("--wallet-pass", default=os.environ.get("XELIS_WALLET_PASS", "testpass"))
    ap.add_argument("--silex-cli", default=os.environ.get("SILEX_CLI", "silex-cli"))
    ap.add_argument("--stake-asset", choices=("vlt", "xel"), default="vlt")
    ap.add_argument("--feed-name", default="XEL/USD")
    ap.add_argument("--feed-min-usd", type=float, default=0.01)
    ap.add_argument("--feed-max-usd", type=float, default=10000.0)
    ap.add_argument("--feed-max-stale", type=int, default=360)
    ap.add_argument("--vlt-asset-id", type=int, default=1)
    ap.add_argument("--xusd-asset-id", type=int, default=2)
    ap.add_argument("--guardians", default="", help="Comma-separated 3..7 guardian addresses")
    ap.add_argument("--guardian-quorum", type=int, default=2)
    ap.add_argument("--genesis-plan", type=Path, default=None)
    ap.add_argument("--finalize-genesis", action="store_true")
    ap.add_argument("--lock-governance", action="store_true")
    ap.add_argument("--with-psm", action="store_true", help="Also deploy and wire PegStabilityModule v1.0.0")
    ap.add_argument("--psm-global-ceiling", type=int, default=10_000_000_000_000, help="VaultEngine global PSM ceiling in atomic xUSD (default 100k xUSD)")
    ap.add_argument("--with-xusd-mixer", action="store_true", help="Also deploy PrivacyMixerAsset v1.0.0 bound to xUSD (10/100/1000/10000)")
    ap.add_argument("--confirm-mainnet", action="store_true")
    ap.add_argument("--compile-check", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    state_path = args.state or (REPO_ROOT / "deployments" / f"{args.network}-core.json")
    state = CoreDeployment.load(state_path)
    state.network = args.network

    guardians = [g.strip() for g in args.guardians.split(",") if g.strip()]
    g_errs = validate_guardians(guardians, args.guardian_quorum)
    if g_errs:
        print("Guardian validation failed:", *g_errs, sep="\n  - ", file=sys.stderr)
        return 2

    genesis_plan = None
    if args.genesis_plan:
        genesis_plan = json.loads(args.genesis_plan.read_text(encoding="utf-8"))
        p_errs = validate_genesis_plan(genesis_plan)
        if p_errs:
            print("Genesis plan validation failed:", *p_errs, sep="\n  - ", file=sys.stderr)
            return 2

    if args.compile_check:
        for name in CONTRACT_SOURCES:
            hx = compile_contract_hex(name, args.silex_cli)
            print(f"compiled {name}: {len(hx)//2} bytes")

    plan = build_deployment_plan(
        state,
        stake_asset=args.stake_asset,
        feed_name=args.feed_name,
        genesis_plan=genesis_plan,
        finalize_genesis=args.finalize_genesis,
        lock_governance=args.lock_governance,
    )
    print(f"Network: {args.network} | State: {state_path}")
    print(f"Pending steps ({len(plan)}):")
    for step in plan:
        print(f"  - {step}")

    if args.dry_run:
        return 0

    if args.network == "mainnet" and not args.confirm_mainnet:
        print("Refusing mainnet write without --confirm-mainnet", file=sys.stderr)
        return 2

    daemon_url = args.daemon_url or NETWORKS[args.network]["daemon"]
    daemon = DaemonClient(daemon_url)
    wallet = WalletClient(args.wallet_url, (args.wallet_user, args.wallet_pass))

    daemon_net = str(daemon.get_info().get("network", "")).lower()
    wallet_net = wallet.get_network()
    if daemon_net != args.network or wallet_net != args.network:
        raise RuntimeError(
            f"network mismatch: expected {args.network}, daemon={daemon_net}, wallet={wallet_net}"
        )

    def run_deploy(name: str) -> str:
        if name in state.contracts:
            return state.contracts[name]
        module_hex = compile_contract_hex(name, args.silex_cli)
        tx = wallet.deploy_contract(module_hex, with_constructor=True, max_gas=10_000_000)
        wallet.wait_contract_execution(daemon, tx)
        state.contracts[name] = tx
        state.save(state_path)
        print(f"  [OK] deployed {name} -> {tx}")
        return tx

    def run_call(step_key: str, contract: str, entry_id: int, params: list[dict],
                 deposits: dict | None = None, max_gas: int = 8_000_000) -> None:
        if step_key in state.steps:
            return
        tx = wallet.invoke(contract, entry_id, params=params, deposits=deposits, max_gas=max_gas)
        wallet.wait_contract_execution(daemon, tx)
        state.steps[step_key] = tx
        state.save(state_path)
        print(f"  [OK] {step_key} -> {tx}")

    # 1. Deploy all 6 contracts
    vlt_c = run_deploy("VLTAsset")
    orc_c = run_deploy("StakedOracle")
    vault_c = run_deploy("VaultEngine")
    frt_c = run_deploy("FeeRouter")
    gov_c = run_deploy("Governance")
    run_deploy("VaultChat")

    # 2. Initialize assets & oracle feed
    run_call(
        "vlt_init", vlt_c, VLT_ASSET_ENTRY_IDS["init_vlt"],
        [val_u64(args.vlt_asset_id)],
        deposits={ZERO_HASH: {"amount": ASSET_CREATE_DEPOSIT_XEL}},
    )
    vlt_asset = daemon.read_key(vlt_c, "vlt")
    if not vlt_asset:
        raise RuntimeError("VLTAsset.vlt missing after init_vlt")
    state.assets["VLT"] = vlt_asset
    state.save(state_path)

    stake_hash = vlt_asset if args.stake_asset == "vlt" else ZERO_HASH
    run_call(
        "oracle_set_stake_asset", orc_c, ORACLE_ENTRY_IDS["set_stake_asset"],
        [val_hash(stake_hash)],
    )
    min_px = max(1, int(round(args.feed_min_usd * ONE)))
    max_px = int(round(args.feed_max_usd * ONE))
    run_call(
        "oracle_add_feed", orc_c, ORACLE_ENTRY_IDS["add_feed"],
        [val_str(args.feed_name), val_u64(min_px), val_u64(max_px), val_u64(args.feed_max_stale)],
    )
    state.oracle_feed_id = 0
    state.save(state_path)

    run_call(
        "vault_init_xusd", vault_c, VAULT_ENTRY_IDS["init_xusd"],
        [val_u64(args.xusd_asset_id)],
        deposits={ZERO_HASH: {"amount": ASSET_CREATE_DEPOSIT_XEL}},
    )
    xusd_asset = daemon.read_key(vault_c, "xua")
    if not xusd_asset:
        raise RuntimeError("VaultEngine.xua missing after init_xusd")
    state.assets["xUSD"] = xusd_asset
    state.save(state_path)

    # 3. Cross-wire contracts
    run_call(
        "vault_set_oracle", vault_c, VAULT_ENTRY_IDS["set_oracle"],
        [val_hash(orc_c), val_u64(state.oracle_feed_id)],
    )
    run_call(
        "fee_router_set_targets", frt_c, FEE_ROUTER_ENTRY_IDS["set_targets"],
        [val_hash(orc_c), val_hash(xusd_asset), val_hash(vlt_asset)],
    )
    run_call(
        "governance_set_assets", gov_c, GOVERNANCE_ENTRY_IDS["set_assets"],
        [val_hash(vlt_asset), val_hash(xusd_asset)],
    )
    run_call("vault_set_fee_router", vault_c, VAULT_ENTRY_IDS["set_fee_router"], [val_hash(frt_c)])
    run_call("oracle_set_fee_router", orc_c, ORACLE_ENTRY_IDS["set_fee_router"], [val_hash(frt_c)])
    run_call("fee_router_set_vault_engine", frt_c, FEE_ROUTER_ENTRY_IDS["set_vault_engine"], [val_hash(vault_c)])
    run_call("vlt_set_governance", vlt_c, VLT_ASSET_ENTRY_IDS["set_governance"], [val_hash(gov_c)])
    run_call("oracle_set_governance", orc_c, ORACLE_ENTRY_IDS["set_governance"], [val_hash(gov_c)])
    run_call("vault_set_governance", vault_c, VAULT_ENTRY_IDS["set_governance"], [val_hash(gov_c)])
    run_call("fee_router_set_governance", frt_c, FEE_ROUTER_ENTRY_IDS["set_governance"], [val_hash(gov_c)])

    # 3b. Optional PegStabilityModule v1.0.0 & PrivacyMixerAsset (xUSD)
    psm_c: Optional[str] = None
    if args.with_psm:
        psm_c = run_deploy("PegStabilityModule")
        run_call("psm_set_vault_engine", psm_c, PSM_ENTRY_IDS["set_vault_engine"], [val_hash(vault_c), val_hash(xusd_asset)])
        run_call("psm_set_fee_router", psm_c, PSM_ENTRY_IDS["set_fee_router"], [val_hash(frt_c)])
        run_call("psm_set_governance", psm_c, PSM_ENTRY_IDS["set_governance"], [val_hash(gov_c)])
        run_call("vault_set_psm", vault_c, VAULT_ENTRY_IDS["set_psm"], [val_hash(psm_c), val_u64(args.psm_global_ceiling)])

    if args.with_xusd_mixer:
        pmx_c = run_deploy("PrivacyMixerAsset")
        run_call(
            "xusd_mixer_init", pmx_c, MIXER_ASSET_ENTRY_IDS["init_asset"],
            [
                val_hash(xusd_asset),
                val_u64(10 * ONE),
                val_u64(100 * ONE),
                val_u64(1_000 * ONE),
                val_u64(10_000 * ONE),
                val_u64(2 * ONE),
            ],
        )

    # 4. Optional genesis allocations
    if genesis_plan:
        for i, v in enumerate(genesis_plan.get("vestings") or []):
            key = f"genesis_vesting_{i}_{v.get('label', i)}"
            run_call(
                key, vlt_c, VLT_ASSET_ENTRY_IDS["create_vesting"],
                [
                    val_addr(v["beneficiary"]),
                    val_u64(int(v["amount"])),
                    val_u64(int(v["cliff_topos"])),
                    val_u64(int(v["duration_topos"])),
                    val_bool(bool(v.get("revocable", False))),
                ],
            )
        for i, r in enumerate(genesis_plan.get("contract_releases") or []):
            key = f"genesis_contract_{i}_{r.get('label', i)}"
            dest_name = str(r["dest_contract"])
            dest_hash = state.contracts.get(dest_name, dest_name)
            run_call(
                key, vlt_c, VLT_ASSET_ENTRY_IDS["release_genesis_contract"],
                [val_hash(dest_hash), val_u64(int(r["amount"]))],
            )
        for i, r in enumerate(genesis_plan.get("address_releases") or []):
            key = f"genesis_address_{i}_{r.get('label', i)}"
            run_call(
                key, vlt_c, VLT_ASSET_ENTRY_IDS["release_genesis_address"],
                [val_addr(r["dest"]), val_u64(int(r["amount"]))],
            )

    # 5. Post-wiring verification
    issues = verify_wiring(daemon, state)
    if issues:
        raise RuntimeError("Post-wiring verification failed: " + "; ".join(issues))
    print("Post-wiring verification: PASS")

    if guardians:
        print(
            "NOTE: Governance constructor starts with deployer as single guardian (quorum=1). "
            f"Run guardian add ops (GOP_ADD={GOP_ADD}, GOP_QUORUM={GOP_QUORUM}) for: {guardians}"
        )

    # 6. Explicit irreversible finalization
    if args.finalize_genesis and not state.genesis_finalized:
        run_call("finalize_genesis", vlt_c, VLT_ASSET_ENTRY_IDS["finalize_genesis"], [])
        state.genesis_finalized = True
        state.save(state_path)

    if args.lock_governance and not state.governance_locked:
        run_call("lock_gov_VLTAsset", vlt_c, VLT_ASSET_ENTRY_IDS["lock_governance"], [])
        run_call("lock_gov_StakedOracle", orc_c, ORACLE_ENTRY_IDS["lock_governance"], [])
        run_call("lock_gov_VaultEngine", vault_c, VAULT_ENTRY_IDS["lock_governance"], [])
        run_call("lock_gov_FeeRouter", frt_c, FEE_ROUTER_ENTRY_IDS["lock_governance"], [])
        if psm_c is not None:
            run_call("lock_gov_PegStabilityModule", psm_c, PSM_ENTRY_IDS["lock_governance"], [])
        state.governance_locked = True
        state.save(state_path)

    print(f"Done. Deployment state saved to {state_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
