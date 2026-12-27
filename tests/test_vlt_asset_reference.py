"""Reference & security tests for contracts/token/VLTAsset.slx (v1.0.0)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CONTRACT_PATH = os.path.join(ROOT, "contracts", "token", "VLTAsset.slx")
ABI_PATH = os.path.join(ROOT, "abi", "VLTAsset.abi.json")

TOTAL_SUPPLY = 10_000_000 * 10**8
MAX_VESTING_TOPOS = 31_536_000


class TokenError(Exception):
    pass


@dataclass
class VLTAssetSim:
    admin: str
    topo: int = 100
    vlt_created: bool = False
    genesis_done: bool = False
    gov_locked: bool = False
    gov: str | None = None
    allocated: int = 0
    vest_locked: int = 0
    vestings: Dict[int, dict] = field(default_factory=dict)
    balances: Dict[str, int] = field(default_factory=dict)
    burned: int = 0

    def init_vlt(self, caller: str) -> None:
        if self.genesis_done:
            raise TokenError("sealed")
        if caller != self.admin:
            raise TokenError("notauth")
        if self.vlt_created:
            raise TokenError("exists")
        self.vlt_created = True
        self.balances["contract"] = TOTAL_SUPPLY

    def create_vesting(self, caller: str, ben: str, amt: int, cliff: int, dur: int, rev: bool) -> int:
        if self.genesis_done:
            raise TokenError("sealed")
        if caller != self.admin:
            raise TokenError("notauth")
        if not self.vlt_created:
            raise TokenError("novlt")
        if amt <= 0 or dur <= 0 or dur > MAX_VESTING_TOPOS or cliff > dur:
            raise TokenError("badparam")
        if self.allocated + amt > TOTAL_SUPPLY:
            raise TokenError("overcap")
        vid = len(self.vestings)
        self.vestings[vid] = {
            "bn": ben, "am": amt, "cl": 0, "st": self.topo,
            "cf": self.topo + cliff, "en": self.topo + dur, "rv": rev, "rk": False,
        }
        self.allocated += amt
        self.vest_locked += amt
        return vid

    def release(self, caller: str, dest: str, amt: int) -> None:
        if self.genesis_done:
            raise TokenError("sealed")
        if caller != self.admin:
            raise TokenError("notauth")
        if self.allocated + amt > TOTAL_SUPPLY:
            raise TokenError("overcap")
        self.allocated += amt
        self.balances["contract"] -= amt
        self.balances[dest] = self.balances.get(dest, 0) + amt

    def finalize_genesis(self, caller: str) -> None:
        if self.genesis_done:
            raise TokenError("sealed")
        if caller != self.admin:
            raise TokenError("notauth")
        if self.allocated != TOTAL_SUPPLY:
            raise TokenError("unalloc")
        self.genesis_done = True

    def vested(self, vid: int) -> int:
        v = self.vestings[vid]
        if v["rk"]:
            return v["am"]
        if self.topo < v["cf"]:
            return 0
        if self.topo >= v["en"]:
            return v["am"]
        return v["am"] * (self.topo - v["st"]) // (v["en"] - v["st"])

    def claim_vested(self, caller: str, vid: int) -> int:
        v = self.vestings[vid]
        if caller != v["bn"]:
            raise TokenError("notben")
        vest = self.vested(vid)
        if vest <= v["cl"]:
            raise TokenError("nothing")
        pay = vest - v["cl"]
        v["cl"] = vest
        self.vest_locked -= pay
        self.balances["contract"] -= pay
        self.balances[caller] = self.balances.get(caller, 0) + pay
        return pay

    def gov_revoke_vesting(self, gov_caller: str | None, treasury: str | None, vid: int) -> int:
        if self.gov_locked and gov_caller != self.gov:
            raise TokenError("notgov")
        v = self.vestings[vid]
        if not v["rv"]:
            raise TokenError("irrev")
        if v["rk"]:
            raise TokenError("revoked")
        vest = self.vested(vid)
        unvested = v["am"] - vest
        v["am"] = vest
        v["rk"] = True
        self.vest_locked -= unvested
        if unvested > 0:
            self.balances["contract"] -= unvested
            if treasury is None:
                self.burned += unvested
            else:
                self.balances[treasury] = self.balances.get(treasury, 0) + unvested
        return unvested


def test_fixed_supply_genesis_seal_and_vesting_lifecycle():
    sim = VLTAssetSim("admin")
    sim.init_vlt("admin")
    sim.gov = "gov"
    sim.gov_locked = True
    vid_team = sim.create_vesting("admin", "team", 2_000_000 * 10**8, 1000, 2000, True)
    sim.release("admin", "community", 8_000_000 * 10**8)
    sim.finalize_genesis("admin")

    with pytest.raises(TokenError, match="sealed"):
        sim.release("admin", "admin", 1)
    with pytest.raises(TokenError, match="nothing"):
        sim.claim_vested("team", vid_team)

    # Halfway through vesting (after cliff): 50% vested, revoke leaves 50% claimable
    sim.topo += 1000
    assert sim.claim_vested("team", vid_team) == 1_000_000 * 10**8
    sim.topo += 500  # 75% vested
    with pytest.raises(TokenError, match="notgov"):
        sim.gov_revoke_vesting("eoa", "treasury", vid_team)
    assert sim.gov_revoke_vesting("gov", "treasury", vid_team) == 500_000 * 10**8
    assert sim.claim_vested("team", vid_team) == 500_000 * 10**8
    assert sum(sim.balances.values()) + sim.burned == TOTAL_SUPPLY


def test_contract_fixed_supply_zero_mint_and_abi():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert "MaxSupplyMode::Fixed { max_supply: TOTAL_SUPPLY }" in code
    assert ".mint(" not in code
    assert "fire_rpc_event(" in code
    assert "get_contract_caller()" in code
    assert "pub fn gov_revoke_vesting(treasury_contract: Hash, vid: u64) -> u64" in code
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {
        "init_vlt", "set_governance", "lock_governance", "create_vesting",
        "release_genesis_contract", "release_genesis_address", "finalize_genesis",
        "claim_vested",
    } <= names
