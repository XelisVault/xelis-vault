"""Reference & static-contract tests for PegStabilityModule v1.0.0 and VaultEngine v5.2.0 PSM hooks."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PSM_SRC = (REPO / "contracts" / "psm" / "PegStabilityModule.slx").read_text(encoding="utf-8")
VAULT_SRC = (REPO / "contracts" / "vault" / "VaultEngine.slx").read_text(encoding="utf-8")
GOV_SRC = (REPO / "contracts" / "governance" / "Governance.slx").read_text(encoding="utf-8")

BPS_SCALE = 10_000


class _PsmModel:
    """Exact mirror of PegStabilityModule v1.0.0 + VaultEngine v5.2.0 accounting."""

    def __init__(self, global_ceiling: int, fee_in_bps: int = 10, fee_out_bps: int = 10) -> None:
        self.global_ceiling = global_ceiling
        self.fee_in_bps = fee_in_bps
        self.fee_out_bps = fee_out_bps
        self.paused = False
        self.shutdown = False
        self.assets: dict[str, dict] = {}
        self.reserve_bal: dict[str, int] = {}
        self.psm_minted = 0
        self.cdp_principal = 0
        self.fees_xusd = 0
        self.xusd_supply = 0
        self.router_xusd = 0

    def configure_asset(self, asset: str, ceiling: int, enabled: bool) -> None:
        if asset in ("XEL", "xUSD"):
            raise ValueError("badasset")
        entry = self.assets.setdefault(asset, {"en": False, "cl": 0, "bk": 0})
        entry["cl"] = ceiling
        entry["en"] = enabled

    def mint_cdp(self, amount: int) -> None:
        self.cdp_principal += amount
        self.xusd_supply += amount

    def swap_in(self, asset: str, dep: int) -> int:
        if self.paused or self.shutdown:
            raise ValueError("paused")
        cfg = self.assets.get(asset)
        if not cfg or not cfg["en"]:
            raise ValueError("disabled")
        if dep <= 0:
            raise ValueError("nodep")
        if cfg["bk"] + dep > cfg["cl"]:
            raise ValueError("aceil")
        if self.psm_minted + dep > self.global_ceiling:
            raise ValueError("psmceil")
        fee = (dep * self.fee_in_bps) // BPS_SCALE
        out_xusd = dep - fee
        if out_xusd <= 0:
            raise ValueError("dust")
        cfg["bk"] += dep
        self.reserve_bal[asset] = self.reserve_bal.get(asset, 0) + dep
        self.psm_minted += dep
        self.fees_xusd += fee
        self.xusd_supply += dep
        return out_xusd

    def swap_out(self, asset: str, dep_xusd: int) -> int:
        # UNGATED exit: works even when paused, disabled, or VaultEngine is in shutdown
        if dep_xusd <= 0:
            raise ValueError("nodep")
        fee = (dep_xusd * self.fee_out_bps) // BPS_SCALE
        net = dep_xusd - fee
        if net <= 0:
            raise ValueError("dust")
        cfg = self.assets.get(asset)
        if not cfg or cfg["bk"] < net or self.reserve_bal.get(asset, 0) < net:
            raise ValueError("nores")
        cfg["bk"] -= net
        self.reserve_bal[asset] -= net
        self.psm_minted -= net
        self.fees_xusd += fee
        self.xusd_supply -= net
        return net

    def flush_fees(self) -> int:
        if self.fees_xusd <= 0:
            raise ValueError("nofees")
        sent = self.fees_xusd
        self.fees_xusd = 0
        self.router_xusd += sent
        return sent

    def trigger_shutdown_supply(self) -> int:
        self.shutdown = True
        self.paused = True
        cdp_live = max(0, self.xusd_supply - self.psm_minted)
        return max(self.cdp_principal, cdp_live)


def test_psm_1to1_mint_redeem_and_fee_invariants() -> None:
    m = _PsmModel(global_ceiling=100_000 * 10**8, fee_in_bps=10, fee_out_bps=10)
    m.configure_asset("DAI", 50_000 * 10**8, True)
    m.mint_cdp(10_000 * 10**8)

    got = m.swap_in("DAI", 1_000 * 10**8)
    assert got == 999 * 10**8
    assert m.fees_xusd == 1 * 10**8
    assert m.reserve_bal["DAI"] == m.psm_minted == 1_000 * 10**8

    assert m.flush_fees() == 1 * 10**8
    assert m.router_xusd == 1 * 10**8
    assert m.fees_xusd == 0

    out = m.swap_out("DAI", 1_000 * 10**8)
    assert out == 999 * 10**8
    # Remaining 1 xUSD fee is still backed 1:1 by the 1 DAI retained in reserve
    assert m.reserve_bal["DAI"] == m.assets["DAI"]["bk"] == m.psm_minted == 1 * 10**8
    assert m.fees_xusd == 1 * 10**8


def test_psm_dual_debt_ceilings_and_forbids_xel_xusd() -> None:
    m = _PsmModel(global_ceiling=1_500 * 10**8)
    with pytest.raises(ValueError, match="badasset"):
        m.configure_asset("XEL", 1000, True)
    with pytest.raises(ValueError, match="badasset"):
        m.configure_asset("xUSD", 1000, True)

    m.configure_asset("DAI", 1_000 * 10**8, True)
    m.configure_asset("LUSD", 1_000 * 10**8, True)
    m.swap_in("DAI", 1_000 * 10**8)
    with pytest.raises(ValueError, match="aceil"):
        m.swap_in("DAI", 1)
    # Global VaultEngine ceiling caps sum across assets
    with pytest.raises(ValueError, match="psmceil"):
        m.swap_in("LUSD", 600 * 10**8)
    m.swap_in("LUSD", 500 * 10**8)
    assert m.psm_minted == 1_500 * 10**8


def test_psm_ungated_exit_and_shutdown_isolation() -> None:
    m = _PsmModel(global_ceiling=50_000 * 10**8, fee_in_bps=0, fee_out_bps=0)
    m.configure_asset("DAI", 50_000 * 10**8, True)
    m.mint_cdp(2_000 * 10**8)
    m.swap_in("DAI", 5_000 * 10**8)

    # Shutdown supply must EXCLUDE PSM-backed supply
    sh_supply = m.trigger_shutdown_supply()
    assert sh_supply == 2_000 * 10**8
    # Pause & disable asset -> new mints blocked, redemptions still succeed 1:1
    m.configure_asset("DAI", 50_000 * 10**8, False)
    with pytest.raises(ValueError, match="paused"):
        m.swap_in("DAI", 100 * 10**8)
    assert m.swap_out("DAI", 5_000 * 10**8) == 5_000 * 10**8
    assert m.reserve_bal["DAI"] == 0
    assert m.psm_minted == 0
    assert m.xusd_supply == 2_000 * 10**8


def test_psm_contract_guards_and_governance_shapes() -> None:
    assert 'const VERSION: string = "PegStabilityModule v1.1.0"' in PSM_SRC
    assert 'const VERSION: string = "VaultEngine v5.3.0"' in VAULT_SRC
    assert "only_psm()" in VAULT_SRC
    assert "psm_sup" in VAULT_SRC and "live_sup - psm_sup" in VAULT_SRC
    assert "claim_dep" in VAULT_SRC and "refund" in VAULT_SRC

    # Ensure zero reserve-drain admin function exists in PSM
    assert "emergency_rescue" not in PSM_SRC
    assert "withdraw_reserve" not in PSM_SRC

    # Verify ABI & cross-call chunk IDs match VaultEngine declaration order
    ve_order = re.findall(r"^(?:entry|pub fn|fn|hook) (\w+)", VAULT_SRC, re.M)
    assert "const CHUNK_VAULT_PSM_MINT: u16 = {}u16".format(ve_order.index("psm_mint")) in PSM_SRC
    assert "const CHUNK_VAULT_PSM_BURN: u16 = {}u16".format(ve_order.index("psm_burn")) in PSM_SRC
    assert json.loads((REPO / "abi" / "PegStabilityModule.abi.json").read_text())["data"]
    # Existing Governance v3.1 ACT_* shapes cover all new gov_* calls
    for const in ("ACT_HASH_U64", "ACT_HASH_U64_BOOL", "ACT_TWO_U64", "ACT_BOOL", "ACT_HASH"):
        assert f"const {const}: u8" in GOV_SRC


def test_governed_migration_guards() -> None:
    for rel in (
        "contracts/token/VLTAsset.slx",
        "contracts/oracle/StakedOracle.slx",
        "contracts/vault/VaultEngine.slx",
        "contracts/revenue/FeeRouter.slx",
        "contracts/psm/PegStabilityModule.slx",
    ):
        src = (REPO / rel).read_text(encoding="utf-8")
        assert "pub fn gov_set_governance(new_gov: Hash) -> u64" in src, rel
        fn_body = src.split("pub fn gov_set_governance(new_gov: Hash) -> u64", 1)[1]
        for token in ("only_gov()", '"badgov"', '"selfgov"', "Contract::new(new_gov).is_some()", '"nogov"'):
            assert token in fn_body, f"{rel} missing {token}"

    assert "pub fn gov_set_vault_engine(vault: Hash) -> u64" in PSM_SRC
    psm_ve = PSM_SRC.split("pub fn gov_set_vault_engine(vault: Hash) -> u64", 1)[1]
    for token in ("only_gov()", '"badvault"', '"selfvault"', "Contract::new(vault).is_some()", '"novault"'):
        assert token in psm_ve, token

    assert "pub fn gov_transfer_xusd_ownership(new_engine: Hash) -> u64" in VAULT_SRC
    tx_body = VAULT_SRC.split("pub fn gov_transfer_xusd_ownership(new_engine: Hash) -> u64", 1)[1]
    for token in (
        "only_gov()", "enter_guard()", "exit_guard()", '"badeng"', '"selfeng"',
        "Contract::new(new_engine).is_some()", '"noeng"', '"notpaused"', '"psmactive"',
        ".transfer_ownership(new_engine)", '"txownfail"',
    ):
        assert token in tx_body, token

    assert "entry adopt_xusd(xusd: Hash, carried_psm_minted: u64) -> u64" in VAULT_SRC
    ad_body = VAULT_SRC.split("entry adopt_xusd(xusd: Hash, carried_psm_minted: u64) -> u64", 1)[1]
    for token in (
        "only_bootstrap()", '"exists"', '"badxusd"', "asset.get_owner()",
        '"notowner"', "asset.is_mintable()", '"notmint"', "asset.get_supply()", '"badpsm"',
    ):
        assert token in ad_body, token

