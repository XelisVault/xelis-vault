"""Reference, security & invariant tests for VaultEngine.slx (v5.0.0)."""
from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass, field
from typing import Dict

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CONTRACT_PATH = os.path.join(ROOT, "contracts", "vault", "VaultEngine.slx")
ABI_PATH = os.path.join(ROOT, "abi", "VaultEngine.abi.json")

PRICE_DECIMALS = 10**8
FEE_SCALE = 10**12
SP_SCALE = 10**9
SP_SCALE_THRESH = 10**3
SP_SCALE_FACTOR = 10**6
TOPOS_PER_YEAR = 6_307_200
BPS_SCALE = 10_000
BASE_RATE_DECAY_TOPOS = 8_640
MIN_DEBT = 50 * 10**8
DEBT_CEILING = 250_000 * 10**8


class VaultError(Exception):
    pass


def ceil_div(n: int, d: int) -> int:
    return 0 if n == 0 else ((n - 1) // d) + 1


def split_payment(pay: int, debt: int, principal: int) -> tuple[int, int]:
    interest_due = max(0, debt - principal)
    interest_paid = min(pay, interest_due)
    return interest_paid, pay - interest_paid


@dataclass
class VaultRecord:
    owner: str
    coll: int
    shares: int
    princ: int
    rc: int = 0
    rd: int = 0
    rp: int = 0
    liqd: bool = False


@dataclass
class VaultEngineV5Sim:
    price: int = 100_000_000  # $1.00 / XEL
    topo: int = 1000
    min_cr_bps: int = 20_000
    liq_cr_bps: int = 15_000
    recovery_cr_bps: int = 22_000
    keeper_tip_bps: int = 50
    stability_bps: int = 200
    sp_yield_split_bps: int = 5000
    min_redeem_fee_bps: int = 50
    base_rate_bps: int = 0
    base_rate_topo: int = 1000
    fee_index: int = FEE_SCALE
    fee_last_topo: int = 1000
    total_coll: int = 0
    total_shares: int = 0
    total_princ: int = 0
    bad_debt: int = 0
    fees_xel: int = 0
    fees_xusd: int = 0
    l_coll: int = 0
    l_shares: int = 0
    l_princ: int = 0
    sp_total_dep: int = 0
    sp_p: int = SP_SCALE
    sp_epoch: int = 0
    sp_scale: int = 0
    sp_err_loss: int = 0
    sp_xel_rewards: int = 0
    sp_xusd_rewards: int = 0
    sp_snaps: Dict[tuple[int, int, str], int] = field(default_factory=dict)
    sp_users: Dict[str, dict] = field(default_factory=dict)
    circulating_xusd: int = 0
    vaults: Dict[int, VaultRecord] = field(default_factory=dict)
    shutdown: bool = False

    def _update_idx(self) -> int:
        if self.topo > self.fee_last_topo:
            dt = self.topo - self.fee_last_topo
            self.fee_index += self.fee_index * self.stability_bps * dt // (BPS_SCALE * TOPOS_PER_YEAR)
            self.fee_last_topo = self.topo
        return self.fee_index

    def _debt(self, shares: int, idx: int) -> int:
        return ceil_div(shares * idx, FEE_SCALE)

    def _settle_redist_exact(self, vid: int) -> None:
        v = self.vaults[vid]
        sh0 = v.shares
        if sh0 > 0:
            v.coll += sh0 * (self.l_coll - v.rc) // FEE_SCALE
            v.shares += sh0 * (self.l_shares - v.rd) // FEE_SCALE
            v.princ += sh0 * (self.l_princ - v.rp) // FEE_SCALE
        v.rc, v.rd, v.rp = self.l_coll, self.l_shares, self.l_princ

    def _cr_bps(self, coll: int, debt: int) -> int:
        return 2**64 - 1 if debt == 0 else coll * self.price * BPS_SCALE // (debt * PRICE_DECIMALS)

    def _credit_xusd_yield(self, interest_paid: int) -> None:
        to_sp = interest_paid * self.sp_yield_split_bps // BPS_SCALE if self.sp_total_dep > 0 else 0
        to_router = interest_paid - to_sp
        if to_sp > 0:
            k = (self.sp_epoch, self.sp_scale, "u")
            self.sp_snaps[k] = self.sp_snaps.get(k, 0) + (to_sp * self.sp_p * SP_SCALE // self.sp_total_dep)
            self.sp_xusd_rewards += to_sp
        self.fees_xusd += to_router

    def open_vault(self, owner: str, coll: int) -> int:
        self._update_idx()
        vid = len(self.vaults)
        self.vaults[vid] = VaultRecord(owner, coll, 0, 0, self.l_coll, self.l_shares, self.l_princ)
        self.total_coll += coll
        return vid

    def borrow(self, vid: int, amount: int) -> None:
        idx = self._update_idx()
        self._settle_redist_exact(vid)
        v = self.vaults[vid]
        if self.total_princ + amount > DEBT_CEILING:
            raise VaultError("ceiling")
        add_sh = ceil_div(amount * FEE_SCALE, idx)
        new_sh = v.shares + add_sh
        new_debt = self._debt(new_sh, idx)
        if new_debt < MIN_DEBT:
            raise VaultError("mindebt")
        if self._cr_bps(v.coll, new_debt) < self.min_cr_bps:
            raise VaultError("undercol")
        v.shares = new_sh
        v.princ += amount
        self.total_shares += add_sh
        self.total_princ += amount
        self.circulating_xusd += amount

    def repay(self, vid: int, dep: int) -> tuple[int, int]:
        idx = self._update_idx()
        self._settle_redist_exact(vid)
        v = self.vaults[vid]
        debt = self._debt(v.shares, idx)
        pay = min(dep, debt)
        ip, pp = split_payment(pay, debt, v.princ)
        sh_paid = v.shares if pay == debt else pay * v.shares // debt
        if pay < debt and sh_paid == v.shares:
            sh_paid -= 1
        new_debt = self._debt(v.shares - sh_paid, idx)
        if 0 < new_debt < MIN_DEBT:
            raise VaultError("mindebt")
        v.shares -= sh_paid
        v.princ -= pp
        self.total_shares -= sh_paid
        self.total_princ -= pp
        self._credit_xusd_yield(ip)
        self.circulating_xusd -= pp  # ONLY principal burned!
        return ip, pp

    def sp_deposit(self, who: str, dep: int) -> None:
        comp, xg, ug = self.sp_pos(who)
        self.sp_xel_rewards -= min(xg, self.sp_xel_rewards)
        self.sp_xusd_rewards -= min(ug, self.sp_xusd_rewards)
        self.sp_users[who] = {
            "dp": comp + dep, "p": self.sp_p, "ep": self.sp_epoch, "sc": self.sp_scale,
            "x": self.sp_snaps.get((self.sp_epoch, self.sp_scale, "x"), 0),
            "u": self.sp_snaps.get((self.sp_epoch, self.sp_scale, "u"), 0),
        }
        self.sp_total_dep += dep

    def sp_pos(self, who: str) -> tuple[int, int, int]:
        u = self.sp_users.get(who)
        if not u or u["dp"] == 0:
            return 0, 0, 0
        if u["ep"] < self.sp_epoch:
            comp = 0
        elif self.sp_scale == u["sc"]:
            comp = u["dp"] * self.sp_p // u["p"]
        elif self.sp_scale == u["sc"] + 1:
            comp = u["dp"] * self.sp_p // (u["p"] * SP_SCALE_FACTOR)
        else:
            comp = 0
        def gain(kind: str) -> int:
            s0 = self.sp_snaps.get((u["ep"], u["sc"], kind), 0)
            s1 = self.sp_snaps.get((u["ep"], u["sc"] + 1, kind), 0)
            diff = max(0, s0 - u[kind]) + s1 // SP_SCALE_FACTOR
            return u["dp"] * diff // (u["p"] * SP_SCALE)
        return comp, gain("x"), gain("u")

    def liquidate(self, vid: int) -> None:
        idx = self._update_idx()
        self._settle_redist_exact(vid)
        v = self.vaults[vid]
        debt = self._debt(v.shares, idx)
        if self._cr_bps(v.coll, debt) >= self.liq_cr_bps:
            raise VaultError("healthy")
        tip = v.coll * self.keeper_tip_bps // BPS_SCALE
        net_coll = v.coll - tip
        sp_off = min(debt, self.sp_total_dep)
        coll_sp = net_coll * sp_off // debt if sp_off > 0 else 0
        rem_coll = net_coll - coll_sp
        rem_debt = debt - sp_off
        sp_sh = v.shares if sp_off == debt else v.shares * sp_off // debt
        sp_int, sp_princ = split_payment(sp_off, debt, v.princ)
        other_sh = self.total_shares - v.shares
        rem_sh = v.shares - sp_sh
        rem_pr = v.princ - sp_princ
        v.coll = v.shares = v.princ = 0
        v.liqd = True
        if sp_off > 0:
            if coll_sp > 0:
                k = (self.sp_epoch, self.sp_scale, "x")
                self.sp_snaps[k] = self.sp_snaps.get(k, 0) + (coll_sp * self.sp_p * SP_SCALE // self.sp_total_dep)
                self.sp_xel_rewards += coll_sp
            loss_num = sp_off * SP_SCALE + self.sp_err_loss
            loss_pu = loss_num // self.sp_total_dep
            self.sp_err_loss = loss_num % self.sp_total_dep
            if loss_pu >= SP_SCALE or sp_off >= self.sp_total_dep:
                self.sp_total_dep = 0
                self.sp_epoch += 1
                self.sp_scale = 0
                self.sp_p = SP_SCALE
                self.sp_err_loss = 0
            else:
                self.sp_total_dep -= sp_off
                new_p = self.sp_p * (SP_SCALE - loss_pu) // SP_SCALE
                if new_p < SP_SCALE_THRESH:
                    self.sp_scale += 1
                    self.sp_p = new_p * SP_SCALE_FACTOR
                else:
                    self.sp_p = new_p
            self.total_shares -= sp_sh
            self.total_princ -= sp_princ
            self.total_coll -= (coll_sp + tip)
            self._credit_xusd_yield(sp_int)
            self.circulating_xusd -= sp_princ
        else:
            self.total_coll -= tip
        if rem_debt > 0:
            if other_sh > 0:
                self.l_coll += rem_coll * FEE_SCALE // other_sh
                self.l_shares += rem_sh * FEE_SCALE // other_sh
                self.l_princ += rem_pr * FEE_SCALE // other_sh
            else:
                self.total_shares -= rem_sh
                self.total_princ -= rem_pr
                self.bad_debt += rem_debt


def test_principal_only_burn_keeps_xusd_supply_always_solvent():
    sim = VaultEngineV5Sim()
    v0 = sim.open_vault("alice", 500 * 10**8)
    sim.borrow(v0, 100 * 10**8)
    assert sim.circulating_xusd == sim.total_princ == 100 * 10**8
    sim.topo += TOPOS_PER_YEAR  # +2% stability fee (~2 xUSD)
    ip, pp = sim.repay(v0, 50 * 10**8)
    assert ip > 0 and ip + pp == 50 * 10**8
    assert sim.circulating_xusd == sim.total_princ  # exact supply conservation!
    assert sim.fees_xusd == ip


def test_stability_pool_liquidation_and_redistribution_exact():
    sim = VaultEngineV5Sim()
    v0 = sim.open_vault("alice", 500 * 10**8)
    v1 = sim.open_vault("bob", 200 * 10**8)
    sim.borrow(v0, 100 * 10**8)
    sim.borrow(v1, 100 * 10**8)
    sim.sp_deposit("lp", 100 * 10**8)
    sim.price = 60_000_000  # CR(v1) = 120% < 150%
    sim.liquidate(v1)
    comp, xg, ug = sim.sp_pos("lp")
    assert comp == 0 and xg > 190 * 10**8  # full SP wipeout still preserves XEL gain!
    assert sim.circulating_xusd == sim.total_princ

    # Stage 2 redistribution when SP is empty
    v2 = sim.open_vault("carol", 200 * 10**8)
    sim.price = 100_000_000
    sim.borrow(v2, 100 * 10**8)
    sim.price = 60_000_000
    sim.liquidate(v2)
    sim._settle_redist_exact(v0)
    assert sim.vaults[v0].coll > 690 * 10**8  # received v2 collateral
    assert sim.bad_debt == 0


def test_fuzz_supply_conservation_never_breaks():
    rng = random.Random(42)
    sim = VaultEngineV5Sim()
    vids = [sim.open_vault(f"u{i}", 1000 * 10**8) for i in range(4)]
    for v in vids:
        sim.borrow(v, 100 * 10**8)
    sim.sp_deposit("sp", 150 * 10**8)
    for _ in range(30):
        sim.topo += rng.randint(100, 50_000)
        sim.price = rng.randint(40_000_000, 150_000_000)
        v = rng.choice(vids)
        if not sim.vaults[v].liqd:
            try:
                sim.repay(v, rng.randint(5 * 10**8, 30 * 10**8))
            except VaultError:
                pass
        assert sim.circulating_xusd == sim.total_princ


def test_vault_v5_contract_security_markers_and_abi():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert 'VERSION: string = "VaultEngine v5.2.0"' in code
    assert "GRACE_TOPOS" not in code
    assert "fire_rpc_event(" in code
    assert "get_contract_caller()" in code
    assert "mul_div_u128(" in code
    assert '"liqfirst"' in code
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {
        "init_xusd", "open_vault", "add_collateral", "borrow", "repay",
        "withdraw_collateral", "sp_deposit", "sp_withdraw", "sp_claim",
        "liquidate", "liquidate_direct", "redeem", "claim_shutdown_xusd",
        "claim_shutdown_collateral", "flush_fees", "set_psm",
    } <= names
