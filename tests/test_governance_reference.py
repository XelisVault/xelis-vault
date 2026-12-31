"""Reference & security tests for contracts/governance/Governance.slx (v3.0.0)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Set, Tuple

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CONTRACT_PATH = os.path.join(ROOT, "contracts", "governance", "Governance.slx")
ABI_PATH = os.path.join(ROOT, "abi", "Governance.abi.json")

BOOST_CAP_TOPOS = 6_307_200
MAX_LOCK_TOPOS = 630_720_000
MIN_LOCK_TOPOS = 120_960
VOTING_PERIOD_TOPOS = 120_960
MIN_DELAY_TOPOS = 17_280
BPS_SCALE = 10_000
REWARD_SCALE = 10**12


class GovError(Exception):
    pass


@dataclass
class GovernanceV3Sim:
    deployer: str
    topo: int = 100
    guardians: Set[str] = field(default_factory=set)
    quorum: int = 1
    total_vp: int = 0
    acc_x: int = 0
    unclaimed_x: int = 0
    stakes: Dict[str, dict] = field(default_factory=dict)
    checkpoints: Dict[str, List[Tuple[int, int]]] = field(default_factory=dict)
    proposals: Dict[int, dict] = field(default_factory=dict)
    votes: Set[Tuple[int, str]] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.guardians.add(self.deployer)

    def _record_ck(self, who: str, vp: int) -> None:
        cks = self.checkpoints.setdefault(who, [])
        if cks and cks[-1][0] == self.topo:
            cks[-1] = (self.topo, vp)
        else:
            cks.append((self.topo, vp))

    def _vp_at(self, who: str, t: int) -> int:
        cks = self.checkpoints.get(who, [])
        val = 0
        for ct, cv in cks:
            if ct <= t:
                val = cv
            else:
                break
        return val

    def stake(self, who: str, amt: int, lock_topos: int) -> None:
        assert MIN_LOCK_TOPOS <= lock_topos <= MAX_LOCK_TOPOS
        st = self.stakes.setdefault(who, {"am": 0, "vp": 0, "ul": 0, "rx": 0, "px": 0})
        if st["vp"] > 0:
            ent = st["vp"] * self.acc_x // REWARD_SCALE
            if ent > st["rx"]:
                st["px"] += ent - st["rx"]
        eff_lock = min(lock_topos, BOOST_CAP_TOPOS)
        boost = BPS_SCALE + eff_lock * BPS_SCALE // BOOST_CAP_TOPOS
        add_vp = amt * boost // BPS_SCALE
        st["am"] += amt
        st["vp"] += add_vp
        st["ul"] = max(st["ul"], self.topo + lock_topos)
        st["rx"] = st["vp"] * self.acc_x // REWARD_SCALE
        self.total_vp += add_vp
        self._record_ck(who, st["vp"])

    def add_xel_rewards(self, amt: int) -> None:
        if self.total_vp > 0:
            self.acc_x += amt * REWARD_SCALE // self.total_vp
            self.unclaimed_x += amt

    def propose(self, who: str, target: str) -> int:
        if target == "self":
            raise GovError("badtarget")
        vp = self.stakes.get(who, {}).get("vp", 0)
        if self.total_vp >= 100 and vp * BPS_SCALE < self.total_vp * 100:
            raise GovError("lowvp")
        pid = len(self.proposals)
        self.proposals[pid] = {"pr": who, "st": self.topo, "en": self.topo + VOTING_PERIOD_TOPOS, "yf": 0, "no": 0, "ca": False}
        return pid

    def vote(self, who: str, pid: int, support: bool) -> int:
        p = self.proposals[pid]
        vp = self._vp_at(who, p["st"])
        st = self.stakes.get(who, {"am": 0, "ul": 0})
        if self.topo >= st["ul"]:
            vp = min(vp, st["am"])
        if vp <= 0:
            raise GovError("novp")
        p["yf" if support else "no"] += vp
        return vp

    def cancel_proposal(self, who: str, pid: int) -> None:
        if who != self.proposals[pid]["pr"]:
            raise GovError("notauth")
        self.proposals[pid]["ca"] = True


def test_checkpointed_mid_vote_stake_expired_boost_and_rewards():
    sim = GovernanceV3Sim("g1")
    sim.stake("alice", 1000, BOOST_CAP_TOPOS)  # 2x = 2000 VP
    sim.stake("bob", 1000, MIN_LOCK_TOPOS)
    sim.add_xel_rewards(3000)

    sim.topo += 10
    pid = sim.propose("alice", "vault")
    sim.topo += 10
    # Alice stakes MORE mid-vote: still votes using pre-proposal checkpoint (2000 VP)!
    sim.stake("alice", 500, MIN_LOCK_TOPOS)
    assert sim.vote("alice", pid, True) == 2000
    assert sim.stakes["alice"]["px"] > 1900

    # Single guardian cannot cancel Alice's proposal
    with pytest.raises(GovError, match="notauth"):
        sim.cancel_proposal("g1", pid)

    # Anti-self-call
    with pytest.raises(GovError, match="badtarget"):
        sim.propose("alice", "self")

    # Expired lock drops voting boost back to 1x
    sim.topo += BOOST_CAP_TOPOS + 100
    pid2 = sim.propose("alice", "vault")
    assert sim.vote("alice", pid2, True) == 1500  # capped at raw amount!


def test_10yr_lock_caps_boost_at_2x():
    sim = GovernanceV3Sim("g1")
    ten_years = 63_072_000  # 10 * BOOST_CAP_TOPOS
    sim.stake("founder", 1_500_000, ten_years)
    assert sim.stakes["founder"]["vp"] == 3_000_000  # capped strictly at 2.0x, NOT 11x/20x
    assert sim.stakes["founder"]["ul"] == sim.topo + ten_years


def test_contract_v3_security_markers_and_abi():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert 'VERSION: string = "Governance v3.2.0"' in code
    assert "BOOST_CAP_TOPOS: u64 = 6307200" in code
    assert "MAX_LOCK_TOPOS: u64 = 630720000" in code
    assert "fire_rpc_event(" in code
    assert "is_contract_callable(target, chunk)" in code
    assert "target != get_contract_hash()" in code
    assert "GOP_CANCEL_PROP" in code and "GOP_GLOBAL_SHUTDOWN" in code
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {
        "stake", "extend_lock", "unstake", "sync_rewards", "claim_rewards",
        "propose", "vote", "queue_proposal", "execute_proposal",
        "cancel_proposal", "propose_guardian_op", "confirm_guardian_op",
        "execute_guardian_op", "set_assets",
    } <= names
