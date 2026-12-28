"""Reference & security tests for contracts/oracle/StakedOracle.slx (v3.0.0)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Set, Tuple

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CONTRACT_PATH = os.path.join(ROOT, "contracts", "oracle", "StakedOracle.slx")
ABI_PATH = os.path.join(ROOT, "abi", "StakedOracle.abi.json")

MAX_PROVIDERS = 32
DEFAULT_MIN_STAKE = 10_000_000_000
DEFAULT_CYCLE_TOPOS = 24
DEFAULT_MAX_DEV_BPS = 500
DEFAULT_CB_BPS = 2000
DEFAULT_SLASH_BPS = 500
DEFAULT_REWARD_PER_CYCLE = 10_000_000


class OracleError(Exception):
    pass


@dataclass
class OracleV3Sim:
    topo: int = 100
    min_stake: int = DEFAULT_MIN_STAKE
    cycle_topos: int = DEFAULT_CYCLE_TOPOS
    max_dev_bps: int = DEFAULT_MAX_DEV_BPS
    cb_bps: int = DEFAULT_CB_BPS
    slash_bps: int = DEFAULT_SLASH_BPS
    reward_per_cycle: int = DEFAULT_REWARD_PER_CYCLE
    slots: List[str] = field(default_factory=list)
    reg: Set[str] = field(default_factory=set)
    stakes: Dict[str, int] = field(default_factory=dict)
    pending: Dict[str, int] = field(default_factory=dict)
    active: Dict[str, bool] = field(default_factory=dict)
    feeder: Dict[str, str] = field(default_factory=dict)
    feeder_owner: Dict[str, str] = field(default_factory=dict)
    rewards: Dict[str, int] = field(default_factory=dict)
    total_staked: int = 0
    fees_owed: int = 0
    unclaimed_rewards: int = 0
    xel_bal: int = 0
    subs: Dict[Tuple[int, int, str], int] = field(default_factory=dict)
    px: int = 0
    twap_hist: List[int] = field(default_factory=list)
    cb: bool = False
    bypass_once: bool = False
    has_agg: bool = False
    last_cyc: int = 0

    def register(self, owner: str, feeder: str, dep: int) -> None:
        if feeder in self.feeder_owner and self.feeder_owner[feeder] != owner:
            raise OracleError("feederdup")
        new_st = self.stakes.get(owner, 0) + dep
        if new_st < self.min_stake:
            raise OracleError("lowstake")
        if owner not in self.reg:
            self.slots.append(owner)
            self.reg.add(owner)
        else:
            old_f = self.feeder.get(owner)
            if old_f and old_f != feeder:
                del self.feeder_owner[old_f]
        self.stakes[owner] = new_st
        self.active[owner] = True
        self.feeder[owner] = feeder
        self.feeder_owner[feeder] = owner
        self.total_staked += dep
        self.xel_bal += dep

    def submit(self, caller: str, feed: int, price: int) -> int:
        owner = self.feeder_owner.get(caller, caller)
        if not self.active.get(owner):
            raise OracleError("notprov")
        cyc = self.topo // self.cycle_topos
        if (feed, cyc, owner) in self.subs:
            raise OracleError("dup")
        self.subs[(feed, cyc, owner)] = price
        return cyc

    def aggregate(self, feed: int, cyc: int) -> int:
        if self.cb:
            raise OracleError("cb")
        if cyc >= self.topo // self.cycle_topos:
            raise OracleError("open_cyc")
        if self.has_agg and cyc <= self.last_cyc:
            raise OracleError("stale_cyc")
        items = [(self.subs[(feed, cyc, o)], self.stakes[o], o)
                 for o in self.slots if self.active.get(o) and (feed, cyc, o) in self.subs]
        if len(items) < 3:
            raise OracleError("quorum")
        items.sort(key=lambda x: x[0])
        tot = sum(w for _, w, _ in items)
        cum = 0
        med = items[0][0]
        for p, w, _ in items:
            cum += w
            if cum >= (tot + 1) // 2:
                med = p
                break
        if self.px > 0 and not self.bypass_once:
            if abs(med - self.px) * 10_000 // self.px > self.cb_bps:
                self.cb = True
                self.last_cyc = cyc
                self.has_agg = True
                return 0
        self.bypass_once = False
        honest = []
        for o in self.slots:
            if (feed, cyc, o) in self.subs:
                pk = self.subs[(feed, cyc, o)]
                if abs(pk - med) * 10_000 // med > self.max_dev_bps:
                    sl = self.stakes.get(o, 0) * self.slash_bps // 10_000
                    sl_p = self.pending.get(o, 0) * self.slash_bps // 10_000
                    self.stakes[o] = self.stakes.get(o, 0) - sl
                    self.pending[o] = self.pending.get(o, 0) - sl_p
                    self.total_staked -= (sl + sl_p)
                    self.fees_owed += (sl + sl_p) // 2
                elif self.active.get(o):
                    honest.append(o)
        self.px = med
        self.twap_hist = (self.twap_hist + [med])[-3:]
        self.last_cyc = cyc
        self.has_agg = True
        avail = max(0, self.xel_bal - self.total_staked - self.fees_owed - self.unclaimed_rewards)
        pot = min(self.reward_per_cycle, avail)
        if honest and pot > 0:
            share = pot // len(honest)
            for h in honest:
                self.rewards[h] = self.rewards.get(h, 0) + share
            self.unclaimed_rewards += share * len(honest)
        return med


def test_sybil_slot_reuse_cold_hot_and_closed_cycle_rewards():
    sim = OracleV3Sim(xel_bal=5 * 10**8)
    sim.register("a", "fa", 100 * 10**8)
    sim.register("b", "fb", 100 * 10**8)
    sim.register("c", "fc", 100 * 10**8)
    # Sybil attempt: re-registering "a" reuses slot 0 and keeps len == 3
    sim.register("a", "fa2", 1 * 10**8)
    assert len(sim.slots) == 3
    assert "fa" not in sim.feeder_owner and sim.feeder_owner["fa2"] == "a"

    cyc = sim.submit("fa2", 0, 100_000_000)
    sim.submit("fb", 0, 100_000_000)
    sim.submit("fc", 0, 150_000_000)
    with pytest.raises(OracleError, match="open_cyc"):
        sim.aggregate(0, cyc)

    sim.topo += 24
    assert sim.aggregate(0, cyc) == 100_000_000
    assert sim.stakes["c"] == 95 * 10**8
    assert sim.rewards["a"] == sim.rewards["b"] == DEFAULT_REWARD_PER_CYCLE // 2
    assert sim.twap_hist == [100_000_000]


def test_contract_v3_security_markers_and_abi():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert 'VERSION: string = "StakedOracle v3.1.0"' in code
    assert "ScheduledExecution::new_at_topoheight" in code
    assert "MAX_UNBOND_TOPOS" in code and "MAX_CYCLE_TOPOS" in code
    assert "fire_rpc_event(" in code
    assert "get_contract_caller()" in code
    assert "PROV_REG_PREFIX" in code
    assert "gov_reset_cb_with_anchor" in code
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {
        "register_provider", "set_feeder", "remove_inactive_provider",
        "submit_price", "aggregate_feed", "claim_rewards", "fund_rewards", "flush_fees",
    } <= names
