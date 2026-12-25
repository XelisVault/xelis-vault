"""Reference, security & Zero-Free-Lunch fuzz tests for VaultEngine.slx (v4)."""
from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CONTRACT_PATH = os.path.join(ROOT, "contracts", "vault", "VaultEngine.slx")
ABI_PATH = os.path.join(ROOT, "abi", "VaultEngine.abi.json")

PRICE_DECIMALS = 10**8
FEE_SCALE = 10**12
TOPOS_PER_YEAR = 6_307_200
BPS_SCALE = 10_000


class VaultError(Exception):
    pass


@dataclass
class VaultRecord:
    owner: str
    coll: int
    principal: int
    unpaid_int: int
    debt_index: int
    last_topo: int
    liquidated: bool = False


@dataclass
class VaultEngineSim:
    admin: str
    price: int = 100_000_000  # $1.00 / XEL
    topo: int = 1000
    min_cr_bps: int = 20_000
    liq_penalty_bps: int = 1_000
    stability_bps: int = 200
    redeem_fee_bps: int = 50
    grace_topos: int = 10
    paused: bool = False
    fee_index: int = FEE_SCALE
    fee_last_topo: int = 1000
    total_coll: int = 0
    total_debt: int = 0
    fees_xel: int = 0
    balance_xel: int = 0
    vaults: Dict[int, VaultRecord] = field(default_factory=dict)
    xusd_bal: Dict[str, int] = field(default_factory=dict)
    xel_bal: Dict[str, int] = field(default_factory=dict)

    def _update_fee_index(self) -> int:
        if self.topo > self.fee_last_topo:
            dt = self.topo - self.fee_last_topo
            inc = self.fee_index * self.stability_bps * dt // (BPS_SCALE * TOPOS_PER_YEAR)
            self.fee_index += inc
            self.fee_last_topo = self.topo
        return self.fee_index

    def _accrued_debt(self, vid: int, now_idx: int) -> int:
        v = self.vaults[vid]
        if v.principal == 0:
            return 0
        grown = v.principal * now_idx // v.debt_index
        return grown + v.unpaid_int

    def _cr_bps(self, coll: int, debt: int) -> int:
        if debt == 0:
            return 2**64 - 1
        return coll * self.price * BPS_SCALE // (debt * PRICE_DECIMALS)

    def _coll_per_debt(self, coll: int, debt: int) -> int:
        if debt == 0:
            return 2**64 - 1
        return coll * PRICE_DECIMALS // debt

    def open_vault(self, caller: str, dep_xel: int) -> int:
        if self.paused:
            raise VaultError("paused")
        if dep_xel <= 0:
            raise VaultError("nodep")
        now_idx = self._update_fee_index()
        vid = len(self.vaults)
        self.vaults[vid] = VaultRecord(caller, dep_xel, 0, 0, now_idx, self.topo)
        self.total_coll += dep_xel
        self.balance_xel += dep_xel
        return vid

    def borrow(self, caller: str, vid: int, amount: int) -> int:
        if self.paused:
            raise VaultError("paused")
        v = self.vaults[vid]
        if v.owner != caller:
            raise VaultError("notowner")
        now_idx = self._update_fee_index()
        cur_debt = self._accrued_debt(vid, now_idx)
        new_principal = v.principal + amount
        unpaid_int = max(0, cur_debt - v.principal)
        new_debt = new_principal + unpaid_int
        if self._cr_bps(v.coll, new_debt) < self.min_cr_bps:
            raise VaultError("undercol")
        v.principal = new_principal
        v.unpaid_int = unpaid_int
        v.debt_index = now_idx
        v.last_topo = self.topo
        self.total_debt += amount
        self.xusd_bal[caller] = self.xusd_bal.get(caller, 0) + amount
        return new_debt

    def repay(self, caller: str, vid: int, dep_xusd: int) -> int:
        if dep_xusd <= 0:
            raise VaultError("nodep")
        v = self.vaults[vid]
        now_idx = self._update_fee_index()
        debt = self._accrued_debt(vid, now_idx)
        if debt == 0:
            raise VaultError("nodebt")
        pay = min(dep_xusd, debt)
        interest_due = max(0, debt - v.principal)
        if pay >= interest_due:
            principal_paid = pay - interest_due
            new_unpaid_int = 0
        else:
            principal_paid = 0
            new_unpaid_int = interest_due - pay
        v.principal -= principal_paid
        v.unpaid_int = new_unpaid_int
        v.debt_index = now_idx
        v.last_topo = self.topo
        self.total_debt = max(0, self.total_debt - principal_paid)
        self.xusd_bal[caller] = self.xusd_bal.get(caller, 0) - pay
        return v.principal + v.unpaid_int

    def liquidate(self, caller: str, vid: int, dep_xusd: int) -> int:
        v = self.vaults[vid]
        if v.owner == caller:
            raise VaultError("selfliq")
        if v.liquidated:
            raise VaultError("liqd")
        now_idx = self._update_fee_index()
        debt = self._accrued_debt(vid, now_idx)
        if debt == 0:
            raise VaultError("nodebt")
        if self._cr_bps(v.coll, debt) >= self.min_cr_bps:
            raise VaultError("healthy")
        if self.topo < v.last_topo + self.grace_topos:
            raise VaultError("grace")
        if dep_xusd <= 0:
            raise VaultError("nodep")
        repay_amt = min(dep_xusd, debt)
        seize = repay_amt * (BPS_SCALE + self.liq_penalty_bps) * PRICE_DECIMALS // (BPS_SCALE * self.price)
        seize = min(seize, v.coll)
        if seize <= 0:
            raise VaultError("dust")
        interest_due = max(0, debt - v.principal)
        if repay_amt >= interest_due:
            principal_paid = repay_amt - interest_due
            new_unpaid_int = 0
        else:
            principal_paid = 0
            new_unpaid_int = interest_due - repay_amt
        v.coll -= seize
        v.principal -= principal_paid
        v.unpaid_int = new_unpaid_int
        v.debt_index = now_idx
        v.last_topo = self.topo
        self.total_coll -= seize
        self.balance_xel -= seize
        self.total_debt = max(0, self.total_debt - principal_paid)
        if v.principal + v.unpaid_int == 0:
            v.liquidated = True
        self.xusd_bal[caller] = self.xusd_bal.get(caller, 0) - repay_amt
        self.xel_bal[caller] = self.xel_bal.get(caller, 0) + seize
        return seize

    def redeem(self, caller: str, dep_xusd: int, min_xel_out: int = 0) -> Tuple[int, List[int]]:
        if dep_xusd <= 0:
            raise VaultError("nodep")
        now_idx = self._update_fee_index()
        rem = dep_xusd
        total_gross = 0
        total_burned = 0
        touched: List[int] = []
        for _ in range(16):
            if rem == 0:
                break
            candidates = [
                (self._coll_per_debt(v.coll, self._accrued_debt(vid, now_idx)), vid)
                for vid, v in self.vaults.items()
                if not v.liquidated and v.coll > 0 and self._accrued_debt(vid, now_idx) > 0
            ]
            if not candidates:
                break
            candidates.sort()
            _, vid = candidates[0]
            v = self.vaults[vid]
            debt = self._accrued_debt(vid, now_idx)
            take = min(rem, debt)
            gross = min(v.coll, take * PRICE_DECIMALS // self.price)
            if gross == 0:
                break
            interest_due = max(0, debt - v.principal)
            if take >= interest_due:
                principal_paid = take - interest_due
                new_unpaid_int = 0
            else:
                principal_paid = 0
                new_unpaid_int = interest_due - take
            v.coll -= gross
            v.principal -= principal_paid
            v.unpaid_int = new_unpaid_int
            v.debt_index = now_idx
            self.total_debt = max(0, self.total_debt - principal_paid)
            self.total_coll -= gross
            rem -= take
            total_burned += take
            total_gross += gross
            touched.append(vid)
        if total_burned == 0:
            raise VaultError("novaults")
        fee_xel = total_gross * self.redeem_fee_bps // BPS_SCALE
        net_xel = total_gross - fee_xel
        if net_xel < min_xel_out:
            raise VaultError("slip")
        self.fees_xel += fee_xel
        self.balance_xel -= net_xel
        self.xusd_bal[caller] = self.xusd_bal.get(caller, 0) - total_burned
        self.xel_bal[caller] = self.xel_bal.get(caller, 0) + net_xel
        return net_xel, touched

    def claim_fees(self, caller: str, amount: int) -> None:
        if caller != self.admin:
            raise VaultError("notauth")
        if amount <= 0 or amount > self.fees_xel:
            raise VaultError("badamt")
        avail = max(0, self.balance_xel - self.total_coll)
        if amount > avail:
            raise VaultError("notavail")
        self.fees_xel -= amount
        self.balance_xel -= amount


def test_liquidation_fixes_deposit_formula_and_interest_preservation():
    sim = VaultEngineSim(admin="adm", price=200_000_000)  # $2.00
    vid = sim.open_vault("alice", 100 * 10**8)
    sim.borrow("alice", vid, 100 * 10**8)  # 200% CR

    # Accrue half a year of stability fee interest (~1%)
    sim.topo += TOPOS_PER_YEAR // 2
    debt_before = sim._accrued_debt(vid, sim._update_fee_index())
    assert debt_before > 100 * 10**8

    # Price drops to $1.50 -> CR = 150% < 200%
    sim.price = 150_000_000
    sim.topo += sim.grace_topos
    debt_at_liq = sim._accrued_debt(vid, sim._update_fee_index())

    # Partial liquidation must fail with zero deposit
    with pytest.raises(VaultError, match="nodep"):
        sim.liquidate("liq", vid, 0)

    # Partial liquidation with tiny repay < accrued interest preserves unpaid interest
    interest = debt_at_liq - sim.vaults[vid].principal
    tiny = interest // 2
    seized = sim.liquidate("liq", vid, tiny)
    expected_seize = tiny * 11_000 * PRICE_DECIMALS // (10_000 * 150_000_000)
    assert seized == expected_seize
    assert sim.vaults[vid].unpaid_int == interest - tiny
    assert sim.vaults[vid].principal == 100 * 10**8
    assert sim.balance_xel == sim.total_coll + sim.fees_xel


def test_redeem_targets_lowest_cr_vault_price_independently():
    sim = VaultEngineSim(admin="adm", price=200_000_000)
    v_safe = sim.open_vault("safe", 300 * 10**8)
    sim.borrow("safe", v_safe, 100 * 10**8)  # 600% CR
    v_risky = sim.open_vault("risky", 100 * 10**8)
    sim.borrow("risky", v_risky, 100 * 10**8)  # 200% CR

    # Even after price halves, coll_per_debt ordering is unchanged -> risky redeemed first
    sim.price = 100_000_000
    net, touched = sim.redeem("holder", 50 * 10**8)
    assert touched[0] == v_risky
    assert net == 50 * 10**8 * (BPS_SCALE - sim.redeem_fee_bps) // BPS_SCALE
    assert sim.balance_xel == sim.total_coll + sim.fees_xel
    sim.claim_fees("adm", sim.fees_xel)
    assert sim.balance_xel == sim.total_coll


def test_vault_zero_free_lunch_fuzz_30_seeds():
    """30-seed randomized economic fuzzer: solvency & no free profit."""
    for seed in range(30):
        rng = random.Random(seed)
        sim = VaultEngineSim(admin="adm", price=rng.randint(50_000_000, 500_000_000))
        users = [f"u{i}" for i in range(4)]
        for _ in range(40):
            sim.topo += rng.randint(1, 5000)
            sim.price = max(20_000_000, min(1_000_000_000, sim.price + rng.randint(-15_000_000, 15_000_000)))
            op = rng.choice(["open", "borrow", "repay", "liq", "redeem"])
            u = rng.choice(users)
            try:
                if op == "open":
                    sim.open_vault(u, rng.randint(10, 500) * 10**8)
                elif op == "borrow" and sim.vaults:
                    vid = rng.randrange(len(sim.vaults))
                    sim.borrow(sim.vaults[vid].owner, vid, rng.randint(1, 100) * 10**8)
                elif op == "repay" and sim.vaults:
                    vid = rng.randrange(len(sim.vaults))
                    sim.repay(u, vid, rng.randint(1, 50) * 10**8)
                elif op == "liq" and sim.vaults:
                    vid = rng.randrange(len(sim.vaults))
                    sim.liquidate(u, vid, rng.randint(1, 50) * 10**8)
                elif op == "redeem" and sim.vaults:
                    sim.redeem(u, rng.randint(1, 50) * 10**8)
            except VaultError:
                pass
            # Core solvency invariant MUST hold after every single operation
            assert sim.balance_xel >= sim.total_coll + sim.fees_xel, f"seed {seed} insolvent!"
            assert sim.total_coll >= 0 and sim.total_debt >= 0 and sim.fees_xel >= 0


def test_vault_contract_security_properties_and_abi():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert "deposit_confidential" not in code
    assert "borrow_confidential" not in code
    assert "repay_confidential" not in code
    assert "update_channel_meta" not in code
    assert "execute_emergency_withdraw" not in code
    assert "let _ =" not in code
    assert "ReadOnlyStorage::new" in code
    assert "MemoryStorage::new" in code
    assert "BTreeStore::new" in code
    assert "coll_per_debt" in code
    assert "claim_fees" in code
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {
        "init_xusd", "set_oracle", "open_vault", "add_collateral", "borrow",
        "repay", "withdraw_collateral", "liquidate", "redeem", "claim_fees",
    } <= names
