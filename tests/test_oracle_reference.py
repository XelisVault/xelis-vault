"""Reference & security tests for contracts/oracle/StakedOracle.slx (v2)."""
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
DEFAULT_UNBOND_TOPOS = 241_920
DEFAULT_MIN_PROVIDERS = 3
DEFAULT_CYCLE_TOPOS = 5
DEFAULT_MAX_DEV_BPS = 500
DEFAULT_CB_BPS = 2000
DEFAULT_MAX_STALE = 100
DEFAULT_SLASH_BPS = 500


class OracleError(Exception):
    pass


@dataclass
class OracleSim:
    admin: str
    topo: int = 1000
    min_stake: int = DEFAULT_MIN_STAKE
    unbond_topos: int = DEFAULT_UNBOND_TOPOS
    min_providers: int = DEFAULT_MIN_PROVIDERS
    cycle_topos: int = DEFAULT_CYCLE_TOPOS
    max_dev_bps: int = DEFAULT_MAX_DEV_BPS
    cb_bps: int = DEFAULT_CB_BPS
    slash_bps: int = DEFAULT_SLASH_BPS
    stake_asset: str = "XEL"
    providers: List[str] = field(default_factory=list)
    stakes: Dict[str, int] = field(default_factory=dict)
    pending: Dict[str, int] = field(default_factory=dict)
    unlock: Dict[str, int] = field(default_factory=dict)
    active: Dict[str, bool] = field(default_factory=dict)
    total_staked: int = 0
    fees_owed: int = 0
    balance: int = 0
    burned: int = 0
    feeds: Dict[int, dict] = field(default_factory=dict)
    subs: Dict[Tuple[int, int, str], int] = field(default_factory=dict)

    def set_stake_asset(self, caller: str, asset: str) -> None:
        if caller != self.admin:
            raise OracleError("notauth")
        if asset == "0" * 64:
            raise OracleError("badasset")
        if len(self.providers) != 0:
            raise OracleError("locked")
        self.stake_asset = asset

    def register_provider(self, caller: str, dep: int) -> int:
        if self.active.get(caller, False):
            raise OracleError("exists")
        if len(self.providers) >= MAX_PROVIDERS:
            raise OracleError("full")
        if dep < self.min_stake:
            raise OracleError("lowstake")
        idx = len(self.providers)
        self.providers.append(caller)
        self.stakes[caller] = dep
        self.pending[caller] = 0
        self.unlock[caller] = 0
        self.active[caller] = True
        self.total_staked += dep
        self.balance += dep
        return idx

    def request_unstake(self, caller: str, amount: int) -> int:
        cur = self.stakes.get(caller, 0)
        if amount <= 0 or amount > cur:
            raise OracleError("insstake")
        rem = cur - amount
        if rem < self.min_stake:
            self.active[caller] = False
        self.stakes[caller] = rem
        self.pending[caller] = self.pending.get(caller, 0) + amount
        self.unlock[caller] = self.topo + self.unbond_topos
        return self.unlock[caller]

    def withdraw_unstake(self, caller: str) -> int:
        pend = self.pending.get(caller, 0)
        if pend <= 0:
            raise OracleError("nothing")
        if self.topo < self.unlock.get(caller, 0):
            raise OracleError("locked")
        self.pending[caller] = 0
        self.total_staked -= pend
        self.balance -= pend
        return pend

    def add_feed(self, caller: str, name: str, mn: int, mx: int, ms: int) -> int:
        if caller != self.admin:
            raise OracleError("notauth")
        fid = len(self.feeds)
        self.feeds[fid] = {"nm": name, "mn": mn, "mx": mx, "ms": ms, "px": 0, "tp": 0, "cb": False, "lc": 0}
        return fid

    def submit_price(self, caller: str, fid: int, price: int) -> int:
        if not self.active.get(caller, False):
            raise OracleError("notprov")
        if self.stakes.get(caller, 0) < self.min_stake:
            raise OracleError("lowstake")
        f = self.feeds[fid]
        if f["cb"]:
            raise OracleError("cb")
        if price < f["mn"] or price > f["mx"]:
            raise OracleError("range")
        cyc = self.topo // self.cycle_topos
        if (fid, cyc, caller) in self.subs:
            raise OracleError("dup")
        self.subs[(fid, cyc, caller)] = price
        return cyc

    def aggregate_feed(self, reporter: str, fid: int, cyc: int) -> int:
        f = self.feeds[fid]
        if f["cb"]:
            raise OracleError("cb")
        if cyc <= f["lc"]:
            raise OracleError("stale_cyc")
        items = []
        for addr in self.providers:
            if (fid, cyc, addr) in self.subs and self.active.get(addr, False):
                st = self.stakes.get(addr, 0)
                if st > 0:
                    items.append((self.subs[(fid, cyc, addr)], st, addr))
        if len(items) < self.min_providers:
            raise OracleError("quorum")
        items.sort(key=lambda x: x[0])
        total_w = sum(x[1] for x in items)
        half = (total_w + 1) // 2
        cum = 0
        median = items[0][0]
        for px, st, _ in items:
            cum += st
            if cum >= half:
                median = px
                break
        prev = f["px"]
        if prev > 0:
            jump_bps = abs(median - prev) * 10_000 // prev
            if jump_bps > self.cb_bps:
                f["cb"] = True
                f["lc"] = cyc
                return 0
        # Slash outliers across BOTH active and pending unbonding stake
        for px, _, addr in items:
            dev_bps = abs(px - median) * 10_000 // median
            if dev_bps > self.max_dev_bps:
                s_act = self.stakes[addr] * self.slash_bps // 10_000
                s_pnd = self.pending[addr] * self.slash_bps // 10_000
                slash = s_act + s_pnd
                if slash > 0:
                    self.stakes[addr] -= s_act
                    if self.stakes[addr] < self.min_stake:
                        self.active[addr] = False
                    self.pending[addr] -= s_pnd
                    self.total_staked -= slash
                    b_part = slash // 2
                    r_part = slash // 10
                    f_part = slash - b_part - r_part
                    self.burned += b_part
                    self.balance -= (b_part + r_part)
                    self.fees_owed += f_part
        f["px"] = median
        f["tp"] = self.topo
        f["lc"] = cyc
        return median

    def claim_fees(self, caller: str, amount: int) -> None:
        if caller != self.admin:
            raise OracleError("notauth")
        if amount <= 0 or amount > self.fees_owed:
            raise OracleError("badamt")
        avail = max(0, self.balance - self.total_staked)
        if amount > avail:
            raise OracleError("notavail")
        self.fees_owed -= amount
        self.balance -= amount

    def get_price(self, fid: int) -> Tuple[int, int, bool]:
        f = self.feeds[fid]
        fresh = (not f["cb"]) and f["px"] > 0 and self.topo <= f["tp"] + f["ms"]
        return (f["px"], f["tp"], fresh)


def test_sybil_split_invariance_weighted_median():
    """Splitting 100 XEL across 10 Sybil wallets gives IDENTICAL median weight."""
    s1 = OracleSim(admin="adm")
    s1.add_feed("adm", "XEL/USD", 1, 10**12, 100)
    s1.register_provider("whale", 100 * 10**9)
    s1.register_provider("h1", 40 * 10**9)
    s1.register_provider("h2", 40 * 10**9)
    c1 = s1.submit_price("whale", 0, 200_000_000)
    s1.submit_price("h1", 0, 100_000_000)
    s1.submit_price("h2", 0, 100_000_000)
    m1 = s1.aggregate_feed("rep", 0, c1)

    s2 = OracleSim(admin="adm")
    s2.add_feed("adm", "XEL/USD", 1, 10**12, 100)
    for i in range(10):
        s2.register_provider(f"sybil{i}", 10 * 10**9)
        s2.submit_price(f"sybil{i}", 0, 200_000_000)
    s2.register_provider("h1", 40 * 10**9)
    s2.register_provider("h2", 40 * 10**9)
    s2.submit_price("h1", 0, 100_000_000)
    c2 = s2.submit_price("h2", 0, 100_000_000)
    m2 = s2.aggregate_feed("rep", 0, c2)

    assert m1 == m2 == 200_000_000


def test_unbonding_delay_and_slashing_including_pending_stake():
    sim = OracleSim(admin="adm")
    sim.add_feed("adm", "XEL/USD", 1, 10**12, 100)
    sim.register_provider("p1", 50 * 10**9)
    sim.register_provider("p2", 50 * 10**9)
    sim.register_provider("bad", 50 * 10**9)

    cyc = sim.submit_price("p1", 0, 100_000_000)
    sim.submit_price("p2", 0, 100_000_000)
    sim.submit_price("bad", 0, 150_000_000)  # +50% outlier

    # Bad provider attempts to dodge slash by starting unbonding (stays active with 20 XEL)
    sim.request_unstake("bad", 30 * 10**9)
    assert sim.active["bad"] is True
    assert sim.stakes["bad"] == 20 * 10**9
    assert sim.pending["bad"] == 30 * 10**9

    # Cannot withdraw before unbonding delay
    with pytest.raises(OracleError, match="locked"):
        sim.withdraw_unstake("bad")

    median = sim.aggregate_feed("rep", 0, cyc)
    assert median == 100_000_000
    # BOTH active (20) and pending (30) were slashed by 5%
    assert sim.stakes["bad"] == 19 * 10**9
    assert sim.pending["bad"] == 28_500_000_000
    assert sim.balance == sim.total_staked + sim.fees_owed

    # Fee claim works and cannot exceed fees_owed
    sim.claim_fees("adm", sim.fees_owed)
    assert sim.balance == sim.total_staked
    with pytest.raises(OracleError, match="badamt"):
        sim.claim_fees("adm", 1)

    # Duplicate cycle aggregation rejected (replay protection)
    with pytest.raises(OracleError, match="stale_cyc"):
        sim.aggregate_feed("rep", 0, cyc)


def test_circuit_breaker_and_staleness():
    sim = OracleSim(admin="adm")
    sim.add_feed("adm", "XEL/USD", 1, 10**12, 100)
    for name in ("p1", "p2", "p3"):
        sim.register_provider(name, 20 * 10**9)
    c1 = sim.submit_price("p1", 0, 100_000_000)
    sim.submit_price("p2", 0, 100_000_000)
    sim.submit_price("p3", 0, 100_000_000)
    assert sim.aggregate_feed("rep", 0, c1) == 100_000_000
    assert sim.get_price(0)[2] is True

    # Stale after max_stale_topos
    sim.topo += 101
    assert sim.get_price(0)[2] is False

    # Sudden +50% jump trips circuit breaker
    c2 = sim.submit_price("p1", 0, 150_000_000)
    sim.submit_price("p2", 0, 150_000_000)
    sim.submit_price("p3", 0, 150_000_000)
    assert sim.aggregate_feed("rep", 0, c2) == 0
    assert sim.feeds[0]["cb"] is True
    assert sim.get_price(0)[2] is False


def test_oracle_contract_security_properties_and_abi():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert "force_update_price" not in code
    assert "execute_emergency_withdraw" not in code
    assert "AirdropTracker" not in code
    assert "let _ =" not in code
    assert "set_stake_asset" in code
    # No cross-calls inside financial paths
    assert "Contract::new" not in code
    # ABI parity
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert "force_update_price" not in names
    assert {
        "register_provider", "add_stake", "request_unstake", "withdraw_unstake",
        "add_feed", "submit_price", "aggregate_feed", "claim_fees", "set_stake_asset",
    } <= names
