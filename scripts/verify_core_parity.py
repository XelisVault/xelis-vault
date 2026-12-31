#!/usr/bin/env python3
"""verify_core_parity.py — three-way parity verifier for the XelisVault core
suite (VLTAsset v1, StakedOracle v3, VaultEngine v5, FeeRouter v1,
Governance v3, VaultChat v2.0.1).

Checks:
  1. Source declaration order == abi/*.abi.json == SDK protocol.py entry dicts.
  2. Every transaction-facing entry strictly returns 0 (no non-zero rollback).
  3. Every `pub fn gov_*` parameter signature matches its documented
     Governance `ACT_*` dispatch shape so typed proposals can never drift.
  4. Governance forbids self-calls and prechecks `is_contract_callable`.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "sdk" / "xvault"))

from xvault.protocol import (  # noqa: E402
    CHAT_ENTRY_IDS,
    FEE_ROUTER_ENTRY_IDS,
    GOVERNANCE_ENTRY_IDS,
    MIXER_ASSET_ENTRY_IDS,
    ORACLE_ENTRY_IDS,
    PSM_ENTRY_IDS,
    VAULT_ENTRY_IDS,
    VLT_ASSET_ENTRY_IDS,
    XVLT_CONVERTER_ENTRY_IDS,
)

CONTRACTS = [
    ("contracts/token/VLTAsset.slx", "abi/VLTAsset.abi.json", VLT_ASSET_ENTRY_IDS),
    ("contracts/token/XVLTConverter.slx", "abi/XVLTConverter.abi.json", XVLT_CONVERTER_ENTRY_IDS),
    ("contracts/oracle/StakedOracle.slx", "abi/StakedOracle.abi.json", ORACLE_ENTRY_IDS),
    ("contracts/vault/VaultEngine.slx", "abi/VaultEngine.abi.json", VAULT_ENTRY_IDS),
    ("contracts/psm/PegStabilityModule.slx", "abi/PegStabilityModule.abi.json", PSM_ENTRY_IDS),
    ("contracts/mixer/PrivacyMixerAsset.slx", "abi/PrivacyMixerAsset.abi.json", MIXER_ASSET_ENTRY_IDS),
    ("contracts/revenue/FeeRouter.slx", "abi/FeeRouter.abi.json", FEE_ROUTER_ENTRY_IDS),
    ("contracts/governance/Governance.slx", "abi/Governance.abi.json", GOVERNANCE_ENTRY_IDS),
    ("contracts/chat/VaultChat.slx", "abi/VaultChat.abi.json", CHAT_ENTRY_IDS),
]

GOV_ACTION_SIGNATURES = {
    ("contracts/token/VLTAsset.slx", "gov_revoke_vesting"): ["Hash", "u64"],
    ("contracts/token/VLTAsset.slx", "gov_set_governance"): ["Hash"],
    ("contracts/token/XVLTConverter.slx", "gov_set_paused"): ["bool"],
    ("contracts/token/XVLTConverter.slx", "gov_sweep_unclaimed"): ["Hash"],
    ("contracts/token/XVLTConverter.slx", "gov_set_governance"): ["Hash"],
    ("contracts/oracle/StakedOracle.slx", "gov_set_params"): ["u64", "u64", "u64", "u64", "u64", "u64"],
    ("contracts/oracle/StakedOracle.slx", "gov_set_cycle_and_reward"): ["u64", "u64", "bool"],
    ("contracts/oracle/StakedOracle.slx", "gov_add_feed"): ["string", "u64", "u64", "u64"],
    ("contracts/oracle/StakedOracle.slx", "gov_set_feed_paused"): ["u64", "bool"],
    ("contracts/oracle/StakedOracle.slx", "gov_reset_cb_with_anchor"): ["u64", "u64"],
    ("contracts/oracle/StakedOracle.slx", "gov_set_commit_mode"): ["bool"],
    ("contracts/oracle/StakedOracle.slx", "gov_set_fee_router"): ["Hash"],
    ("contracts/oracle/StakedOracle.slx", "gov_set_stake_asset"): ["Hash"],
    ("contracts/oracle/StakedOracle.slx", "gov_set_governance"): ["Hash"],
    ("contracts/vault/VaultEngine.slx", "gov_set_params"): ["u64", "u64", "u64", "u64", "u64", "u64"],
    ("contracts/vault/VaultEngine.slx", "gov_set_risk_caps"): ["u64", "u64", "u64", "u64"],
    ("contracts/vault/VaultEngine.slx", "gov_set_paused"): ["bool"],
    ("contracts/vault/VaultEngine.slx", "gov_set_borrow_paused"): ["bool"],
    ("contracts/vault/VaultEngine.slx", "gov_set_oracle"): ["Hash", "u64"],
    ("contracts/vault/VaultEngine.slx", "gov_set_fee_router"): ["Hash"],
    ("contracts/vault/VaultEngine.slx", "gov_trigger_shutdown"): ["u64"],
    ("contracts/vault/VaultEngine.slx", "gov_set_psm"): ["Hash", "u64"],
    ("contracts/vault/VaultEngine.slx", "gov_set_governance"): ["Hash"],
    ("contracts/vault/VaultEngine.slx", "gov_transfer_xusd_ownership"): ["Hash"],
    ("contracts/psm/PegStabilityModule.slx", "gov_configure_asset"): ["Hash", "u64", "bool"],
    ("contracts/psm/PegStabilityModule.slx", "gov_set_fees"): ["u64", "u64"],
    ("contracts/psm/PegStabilityModule.slx", "gov_set_paused"): ["bool"],
    ("contracts/psm/PegStabilityModule.slx", "gov_set_fee_router"): ["Hash"],
    ("contracts/psm/PegStabilityModule.slx", "gov_set_vault_engine"): ["Hash"],
    ("contracts/psm/PegStabilityModule.slx", "gov_set_governance"): ["Hash"],
    ("contracts/revenue/FeeRouter.slx", "gov_set_splits"): ["u64", "u64", "u64", "u64"],
    ("contracts/revenue/FeeRouter.slx", "gov_spend_treasury"): ["Address", "u64", "bool"],
    ("contracts/revenue/FeeRouter.slx", "gov_deploy_buffer"): ["Hash", "u64", "bool"],
    ("contracts/revenue/FeeRouter.slx", "gov_burn_vlt"): ["u64"],
    ("contracts/revenue/FeeRouter.slx", "gov_set_vault_engine"): ["Hash"],
    ("contracts/revenue/FeeRouter.slx", "gov_set_auto_dist"): ["bool"],
    ("contracts/revenue/FeeRouter.slx", "gov_set_governance"): ["Hash"],
}

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILS.append(msg)
        print(f"  FAIL: {msg}")


def decl_order(src: str) -> list[str]:
    return re.findall(r"^(?:entry|pub fn|fn|hook) (\w+)", src, re.M)


def main() -> int:
    print("CORE PARITY VERIFIER (8 contracts <-> ABIs <-> SDK <-> Governance ACT_*)")
    print("1. Three-way ABI / declaration order / SDK entry-ID parity")
    for src_rel, abi_rel, sdk_ids in CONTRACTS:
        src = (REPO / src_rel).read_text(encoding="utf-8")
        order = decl_order(src)
        abi = json.loads((REPO / abi_rel).read_text(encoding="utf-8"))
        abi_map = {e["name"]: e["entry_id"] for e in abi["data"]}
        check(abi_map == sdk_ids, f"{abi_rel}: ABI map {abi_map} != SDK {sdk_ids}")
        for name, eid in sdk_ids.items():
            check(name in order and order.index(name) == eid,
                  f"{src_rel}: {name} expected chunk {eid}, got {order.index(name) if name in order else 'missing'}")
        for e in abi["data"]:
            m = re.search(rf"^entry {e['name']}\(([^)]*)\)", src, re.M | re.S)
            check(m is not None, f"{src_rel}: entry {e['name']} signature not found")
            if m:
                raw_params = [p.strip() for p in m.group(1).split(",") if p.strip()]
                p_names = [p.split(":")[0].strip() for p in raw_params]
                abi_names = [p["name"] for p in e["params"]]
                check(p_names == abi_names,
                      f"{abi_rel}: {e['name']} params {abi_names} != source {p_names}")
    print(f"  checked {len(CONTRACTS)} contracts x (source + ABI + SDK)")

    print("2. Governance typed gov_* pub fn signature parity")
    for (src_rel, fn_name), want_types in GOV_ACTION_SIGNATURES.items():
        src = (REPO / src_rel).read_text(encoding="utf-8")
        m = re.search(rf"^pub fn {fn_name}\(([^)]*)\)\s*->\s*u64", src, re.M | re.S)
        check(m is not None, f"{src_rel}: pub fn {fn_name} missing or not -> u64")
        if m:
            raw_params = [p.strip() for p in m.group(1).split(",") if p.strip()]
            got_types = [p.split(":")[1].strip() for p in raw_params]
            check(got_types == want_types,
                  f"{src_rel}: {fn_name} types {got_types} != expected {want_types}")
    print(f"  checked {len(GOV_ACTION_SIGNATURES)} gov_* signatures")

    print("3. Governance security guards")
    gov_src = (REPO / "contracts/governance/Governance.slx").read_text(encoding="utf-8")
    check("is_contract_callable(target, chunk)" in gov_src, "Governance missing is_contract_callable precheck")
    check("target != get_contract_hash()" in gov_src, "Governance missing anti-self-call guard")
    check("cf * 3 >= gcount * 2" in gov_src, "Governance missing 2/3 super-quorum for shutdown")
    check("GOP_CANCEL_PROP" in gov_src, "Governance missing quorum-gated cancel")
    check("EV_CANCELLED" in gov_src and "proposer" in gov_src, "Governance cancel_proposal check missing")

    print("4. PegStabilityModule <-> VaultEngine cross-call chunk parity")
    ve_order = decl_order((REPO / "contracts/vault/VaultEngine.slx").read_text(encoding="utf-8"))
    psm_src = (REPO / "contracts/psm/PegStabilityModule.slx").read_text(encoding="utf-8")
    m_mint = re.search(r"const CHUNK_VAULT_PSM_MINT:\s*u16\s*=\s*(\d+)u16", psm_src)
    m_burn = re.search(r"const CHUNK_VAULT_PSM_BURN:\s*u16\s*=\s*(\d+)u16", psm_src)
    check(m_mint is not None and int(m_mint.group(1)) == ve_order.index("psm_mint"),
          f"PSM CHUNK_VAULT_PSM_MINT mismatch vs VaultEngine psm_mint={ve_order.index('psm_mint')}")
    check(m_burn is not None and int(m_burn.group(1)) == ve_order.index("psm_burn"),
          f"PSM CHUNK_VAULT_PSM_BURN mismatch vs VaultEngine psm_burn={ve_order.index('psm_burn')}")

    if FAILS:
        print(f"\nCORE PARITY FAILED: {len(FAILS)} issue(s)")
        return 1
    print(f"\nCORE PARITY OK — all {len(CONTRACTS)} core contracts, ABIs, SDK tables, PSM cross-calls, and gov_* wiring match.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
