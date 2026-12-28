"""Unit tests for Core v19 operational tooling (math, deployer, oracle feeder, vault keeper, CLI)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "sdk" / "xvault"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import deploy_core  # noqa: E402
import oracle_feeder  # noqa: E402
import vault_keeper  # noqa: E402
from xvault import cli  # noqa: E402
from xvault.core import (  # noqa: E402
    CoreDeployment,
    FEE_SCALE,
    ONE,
    TOPOS_PER_YEAR,
    U64_MAX,
    VLT_TOTAL_SUPPLY,
    cr_bps,
    debt_of_shares,
    is_recovery_mode,
    preview_fee_index,
    preview_vault_with_redistribution,
)


# ---------------------------------------------------------------------------
# xvault.core exact math parity
# ---------------------------------------------------------------------------

def test_preview_fee_index_matches_vault_engine():
    idx = preview_fee_index(FEE_SCALE, 1000, 1000 + TOPOS_PER_YEAR, 200)
    assert idx == FEE_SCALE + (FEE_SCALE * 200) // 10_000
    assert preview_fee_index(FEE_SCALE, 1000, 1000, 200) == FEE_SCALE


def test_debt_of_shares_uses_ceiling_rounding():
    assert debt_of_shares(0, FEE_SCALE) == 0
    assert debt_of_shares(1, FEE_SCALE + 1) == 2
    assert debt_of_shares(100 * ONE, FEE_SCALE) == 100 * ONE


def test_cr_bps_and_recovery_mode():
    assert cr_bps(10 * ONE, 0, 10 * ONE) == U64_MAX
    # 100 XEL @ $2 = $200 collateral, $100 debt => 200% = 20_000 bps
    assert cr_bps(100 * ONE, 100 * ONE, 2 * ONE) == 20_000
    assert not is_recovery_mode(100 * ONE, 100 * ONE, FEE_SCALE, 2 * ONE, 20_000)
    assert is_recovery_mode(100 * ONE, 100 * ONE, FEE_SCALE, 2 * ONE, 22_000)


def test_preview_vault_with_redistribution():
    c, s, p = preview_vault_with_redistribution(
        coll=10 * ONE,
        shares=5 * ONE,
        principal=5 * ONE,
        rc=0, rd=0, rp=0,
        l_coll=FEE_SCALE // 5,  # +0.2 coll per share
        l_sh=FEE_SCALE // 10,   # +0.1 share per share
        l_pr=FEE_SCALE // 10,
    )
    assert c == 11 * ONE
    assert s == (55 * ONE) // 10
    assert p == (55 * ONE) // 10


def test_core_deployment_round_trip(tmp_path: Path):
    p = tmp_path / "testnet-core.json"
    dep = CoreDeployment(network="testnet", contracts={"VLTAsset": "aa" * 32})
    dep.save(p)
    loaded = CoreDeployment.load(p)
    assert loaded.network == "testnet"
    assert loaded.contracts["VLTAsset"] == "aa" * 32


# ---------------------------------------------------------------------------
# deploy_core.py validation & planning
# ---------------------------------------------------------------------------

def test_genesis_plan_example_is_valid():
    plan = json.loads((REPO_ROOT / "deployments/genesis-plan.example.json").read_text())
    assert deploy_core.validate_genesis_plan(plan) == []


def test_genesis_plan_rejects_oversupply_and_bad_vesting():
    bad = {
        "vestings": [
            {"beneficiary": "xet:a", "amount": VLT_TOTAL_SUPPLY, "cliff_topos": 100, "duration_topos": 50},
        ],
        "address_releases": [
            {"dest": "xet:b", "amount": 1},
        ],
    }
    errs = deploy_core.validate_genesis_plan(bad)
    assert any("cliff/duration" in e for e in errs)
    assert any("exceeds" in e for e in errs)


def test_validate_guardians():
    assert deploy_core.validate_guardians([], 0) == []
    assert deploy_core.validate_guardians(["xet:1", "xet:2", "xet:3"], 2) == []
    assert deploy_core.validate_guardians(["xet:1", "xet:2"], 2)
    assert deploy_core.validate_guardians(["xet:1", "xet:1", "xet:2"], 2)
    assert deploy_core.validate_guardians(["xet:1", "xet:2", "xet:3"], 1)


def test_build_deployment_plan_resumes_cleanly():
    dep = CoreDeployment(network="testnet")
    full = deploy_core.build_deployment_plan(dep, finalize_genesis=True, lock_governance=True)
    assert "deploy:VLTAsset" in full
    assert "irreversible:VLTAsset.finalize_genesis" in full
    assert "irreversible:VaultEngine.lock_governance" in full

    dep.contracts["VLTAsset"] = "11" * 32
    dep.steps["vlt_init"] = "22" * 32
    resumed = deploy_core.build_deployment_plan(dep)
    assert "deploy:VLTAsset" not in resumed
    assert "call:VLTAsset.init_vlt" not in resumed
    assert not any(s.startswith("irreversible:") for s in resumed)


# ---------------------------------------------------------------------------
# oracle_feeder.py consensus & cycle logic
# ---------------------------------------------------------------------------

def test_consensus_price_trims_outliers_and_rejects_spread():
    price, meta = oracle_feeder.compute_consensus_price(
        {"a": 2.00, "b": 2.02, "c": 2.01, "d": 50.00, "e": 0.10},
        max_spread_bps=300,
        min_sources=2,
    )
    assert price == 201_000_000
    assert meta["used_sources"] == ["a", "c", "b"]

    with pytest.raises(ValueError, match="spread too wide"):
        oracle_feeder.compute_consensus_price({"a": 1.0, "b": 2.0}, max_spread_bps=500, min_sources=2)

    with pytest.raises(ValueError, match="insufficient"):
        oracle_feeder.compute_consensus_price({"a": 1.0}, min_sources=2)


def test_oracle_bounds_and_cycle_decision():
    oracle_feeder.check_price_bounds(200_000_000, 1_000_000, 1_000_000_000)
    with pytest.raises(ValueError, match="below"):
        oracle_feeder.check_price_bounds(100, 1_000_000, 1_000_000_000)

    d = oracle_feeder.evaluate_cycle_action(
        topo=250, cycle_len=24, submitted_current=False,
        last_agg_topo=100, cb_tripped=False, feed_paused=False,
    )
    assert d["should_submit"] is True
    assert d["fallback_aggregate_cycle"] == d["cycle"] - 1

    d_cb = oracle_feeder.evaluate_cycle_action(
        topo=250, cycle_len=24, submitted_current=False,
        last_agg_topo=240, cb_tripped=True, feed_paused=False,
    )
    assert d_cb["should_submit"] is False
    assert d_cb["reason"] == "circuit_breaker_tripped"


# ---------------------------------------------------------------------------
# vault_keeper.py liquidations, hygiene, alerts
# ---------------------------------------------------------------------------

def test_find_liquidation_candidates_normal_and_recovery_mode():
    vaults = [
        {"vid": 0, "coll": 100 * ONE, "shares": 100 * ONE, "principal": 100 * ONE},  # CR=200%
        {"vid": 1, "coll": 80 * ONE, "shares": 100 * ONE, "principal": 100 * ONE},   # CR=160%
        {"vid": 2, "coll": 60 * ONE, "shares": 100 * ONE, "principal": 100 * ONE},   # CR=120%
        {"vid": 3, "coll": 50 * ONE, "shares": 0, "principal": 0},                   # empty
    ]
    normal = vault_keeper.find_liquidation_candidates(
        vaults, price=2 * ONE, now_idx=FEE_SCALE, l_coll=0, l_sh=0, l_pr=0,
        lcr_bps=15_000, mcr_bps=20_000, recovery_mode=False,
    )
    assert [c["vid"] for c in normal] == [2]

    rec = vault_keeper.find_liquidation_candidates(
        vaults, price=2 * ONE, now_idx=FEE_SCALE, l_coll=0, l_sh=0, l_pr=0,
        lcr_bps=15_000, mcr_bps=20_000, recovery_mode=True,
    )
    assert [c["vid"] for c in rec] == [2, 1]


def test_hygiene_actions_and_health_alerts():
    actions = vault_keeper.evaluate_hygiene_actions(
        {"fees_xel": 15 * ONE, "fees_xusd": 0},
        {"fees_owed": 0},
        {"pending_stakers_xel": 0, "pending_oracle_xel": 0, "pending_stakers_xusd": 0},
        min_flush_xel=10 * ONE,
        min_flush_xusd=10 * ONE,
    )
    assert actions == ["vault_flush_fees", "fee_router_distribute", "gov_sync_rewards"]

    alerts = vault_keeper.build_health_alerts(
        {
            "oracle": {"feed": {"cb_tripped": True, "last_topo": 100, "max_stale_topos": 360}},
            "vault": {"recovery_mode": True, "tcr_bps": 19_000, "total_debt": 1000 * ONE, "sp_total_dep": 50 * ONE},
            "governance": {"paused": False},
        },
        cur_topo=1000,
        liquidatable_count=2,
    )
    assert any("circuit breaker" in a for a in alerts)
    assert any("STALE" in a for a in alerts)
    assert any("RECOVERY MODE" in a for a in alerts)
    assert any("2 vault(s)" in a for a in alerts)
    assert any("Stability Pool" in a for a in alerts)


def test_cli_core_entries_parses():
    args = cli.build_parser().parse_args(["core", "entries"])
    assert args.core_cmd == "entries"
