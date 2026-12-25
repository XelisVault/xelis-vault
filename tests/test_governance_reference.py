"""Reference & security tests for contracts/governance/Governance.slx (v2)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, Set, Tuple

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CONTRACT_PATH = os.path.join(ROOT, "contracts", "governance", "Governance.slx")
ABI_PATH = os.path.join(ROOT, "abi", "Governance.abi.json")

MIN_GUARDIANS = 3
MAX_GUARDIANS = 7
MIN_LOCK_TOPOS = 120_960
MAX_LOCK_TOPOS = 6_307_200
VOTING_PERIOD_TOPOS = 120_960
MIN_DELAY_TOPOS = 17_280
MAX_DELAY_TOPOS = 120_960
QUORUM_BPS = 1000
APPROVAL_BPS = 5000
BPS_SCALE = 10_000


class GovError(Exception):
    pass


@dataclass
class GovernanceSim:
    deployer: str
    topo: int = 1000
    vlt_asset: str = "XEL"
    total_vp: int = 0
    paused: bool = False
    guardians: Set[str] = field(default_factory=set)
    quorum: int = 1
    stakes: Dict[str, dict] = field(default_factory=dict)
    proposals: Dict[int, dict] = field(default_factory=dict)
    votes: Set[Tuple[int, str]] = field(default_factory=set)
    gops: Dict[int, dict] = field(default_factory=dict)
    gconfs: Set[Tuple[int, str]] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.guardians.add(self.deployer)

    def set_vlt_asset(self, caller: str, asset: str) -> None:
        if caller not in self.guardians:
            raise GovError("notguard")
        if asset == "0" * 64:
            raise GovError("badasset")
        if self.total_vp != 0:
            raise GovError("locked")
        self.vlt_asset = asset

    def stake(self, caller: str, dep: int, lock_topos: int) -> int:
        if self.paused:
            raise GovError("paused")
        if not (MIN_LOCK_TOPOS <= lock_topos <= MAX_LOCK_TOPOS):
            raise GovError("badlock")
        boost_bps = BPS_SCALE + (lock_topos * BPS_SCALE // MAX_LOCK_TOPOS)
        add_vp = dep * boost_bps // BPS_SCALE
        cur = self.stakes.get(caller, {"am": 0, "vp": 0, "ul": 0, "lt": 0})
        cur["am"] += dep
        cur["vp"] += add_vp
        cur["ul"] = max(cur["ul"], self.topo + lock_topos)
        cur["lt"] = self.topo
        self.stakes[caller] = cur
        self.total_vp += add_vp
        return add_vp

    def unstake(self, caller: str) -> int:
        cur = self.stakes.get(caller)
        if not cur or cur["am"] == 0:
            raise GovError("nostake")
        if self.topo < cur["ul"]:
            raise GovError("locked")
        amt = cur["am"]
        self.total_vp -= cur["vp"]
        cur["am"] = cur["vp"] = cur["ul"] = 0
        return amt

    def propose(self, caller: str, target: str, chunk: int, delay: int) -> int:
        if not (MIN_DELAY_TOPOS <= delay <= MAX_DELAY_TOPOS):
            raise GovError("baddelay")
        if self.stakes.get(caller, {}).get("vp", 0) == 0:
            raise GovError("novp")
        pid = len(self.proposals)
        self.proposals[pid] = {
            "pr": caller, "tg": target, "ch": chunk,
            "st": self.topo, "en": self.topo + VOTING_PERIOD_TOPOS,
            "dl": delay, "tv": self.total_vp, "yf": 0, "no": 0,
            "et": 0, "ex": False, "ca": False,
        }
        return pid

    def vote(self, caller: str, pid: int, support: bool) -> int:
        p = self.proposals[pid]
        if p["ca"]:
            raise GovError("cancelled")
        if not (p["st"] <= self.topo <= p["en"]):
            raise GovError("closed")
        if (pid, caller) in self.votes:
            raise GovError("voted")
        st = self.stakes.get(caller)
        if not st or st["vp"] == 0:
            raise GovError("novp")
        if st["lt"] > p["st"]:
            raise GovError("postsnap")
        self.votes.add((pid, caller))
        if support:
            p["yf"] += st["vp"]
        else:
            p["no"] += st["vp"]
        return st["vp"]

    def queue_proposal(self, pid: int) -> int:
        p = self.proposals[pid]
        if self.topo <= p["en"]:
            raise GovError("voting")
        tot = p["yf"] + p["no"]
        if tot * BPS_SCALE < p["tv"] * QUORUM_BPS:
            raise GovError("quorum")
        if p["yf"] * BPS_SCALE <= tot * APPROVAL_BPS:
            raise GovError("rejected")
        p["et"] = self.topo + p["dl"]
        return p["et"]

    def execute_proposal(self, pid: int) -> None:
        p = self.proposals[pid]
        if p["et"] == 0:
            raise GovError("notqueued")
        if self.topo < p["et"]:
            raise GovError("timelock")
        if p["ex"]:
            raise GovError("executed")
        p["ex"] = True

    def propose_guardian_op(self, caller: str, op: int, addr: str, val: int) -> int:
        if caller not in self.guardians:
            raise GovError("notguard")
        gid = len(self.gops)
        self.gops[gid] = {"op": op, "ta": addr, "vl": val, "cf": 1, "ex": False}
        self.gconfs.add((gid, caller))
        return gid

    def confirm_guardian_op(self, caller: str, gid: int) -> int:
        if caller not in self.guardians:
            raise GovError("notguard")
        if (gid, caller) in self.gconfs:
            raise GovError("confirmed")
        self.gconfs.add((gid, caller))
        self.gops[gid]["cf"] += 1
        return self.gops[gid]["cf"]

    def execute_guardian_op(self, caller: str, gid: int) -> None:
        if caller not in self.guardians:
            raise GovError("notguard")
        g = self.gops[gid]
        if g["ex"]:
            raise GovError("executed")
        if g["cf"] < self.quorum:
            raise GovError("quorum")
        op = g["op"]
        if op == 1:
            if len(self.guardians) >= MAX_GUARDIANS:
                raise GovError("full")
            self.guardians.add(g["ta"])
        elif op == 2:
            if len(self.guardians) <= MIN_GUARDIANS:
                raise GovError("min_guard")
            self.guardians.remove(g["ta"])
        elif op == 3:
            if not (1 <= g["vl"] <= len(self.guardians)):
                raise GovError("badq")
            self.quorum = g["vl"]
        elif op == 4:
            self.paused = g["vl"] > 0
        g["ex"] = True


def test_boost_snapshot_anti_flash_vote_and_timelock():
    gov = GovernanceSim(deployer="g1")
    gov.set_vlt_asset("g1", "a" * 64)
    # Full lock gives 2x boost
    vp_alice = gov.stake("alice", 1000, MAX_LOCK_TOPOS)
    assert vp_alice == 2000
    # Cannot change VLT asset once stake exists
    with pytest.raises(GovError, match="locked"):
        gov.set_vlt_asset("g1", "b" * 64)

    pid = gov.propose("alice", "c" * 64, 1, MIN_DELAY_TOPOS)

    # Attacker stakes AFTER proposal start -> blocked by snapshot guard
    gov.topo += 1
    gov.stake("flash", 5000, MAX_LOCK_TOPOS)
    with pytest.raises(GovError, match="postsnap"):
        gov.vote("flash", pid, False)

    # Alice votes once; double vote blocked
    gov.vote("alice", pid, True)
    with pytest.raises(GovError, match="voted"):
        gov.vote("alice", pid, True)

    # Cannot queue during voting window
    with pytest.raises(GovError, match="voting"):
        gov.queue_proposal(pid)

    gov.topo += VOTING_PERIOD_TOPOS + 1
    eta = gov.queue_proposal(pid)
    with pytest.raises(GovError, match="timelock"):
        gov.execute_proposal(pid)
    gov.topo = eta
    gov.execute_proposal(pid)
    assert gov.proposals[pid]["ex"] is True


def test_quorum_gated_guardian_ops_and_min_guardians():
    gov = GovernanceSim(deployer="g1")
    for name in ("g2", "g3"):
        gid = gov.propose_guardian_op("g1", 1, name, 0)
        gov.execute_guardian_op("g1", gid)
    assert gov.guardians == {"g1", "g2", "g3"}

    # Raise quorum to 2
    gid_q = gov.propose_guardian_op("g1", 3, "", 2)
    gov.execute_guardian_op("g1", gid_q)
    assert gov.quorum == 2

    # Single guardian cannot execute pause without second confirmation
    gid_p = gov.propose_guardian_op("g1", 4, "", 1)
    with pytest.raises(GovError, match="quorum"):
        gov.execute_guardian_op("g1", gid_p)
    gov.confirm_guardian_op("g2", gid_p)
    gov.execute_guardian_op("g2", gid_p)
    assert gov.paused is True

    # Cannot drop below MIN_GUARDIANS (3)
    gid_r = gov.propose_guardian_op("g1", 2, "g3", 0)
    gov.confirm_guardian_op("g2", gid_r)
    with pytest.raises(GovError, match="min_guard"):
        gov.execute_guardian_op("g1", gid_r)


def test_governance_contract_security_properties_and_abi():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert "execute_emergency_withdraw" not in code
    assert "let _ =" not in code
    assert "postsnap" in code
    assert "set_vlt_asset" in code
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert "execute_emergency_withdraw" not in names
    assert {
        "stake", "unstake", "propose", "vote", "queue_proposal",
        "execute_proposal", "cancel_proposal", "propose_guardian_op",
        "confirm_guardian_op", "execute_guardian_op", "set_vlt_asset",
    } <= names
