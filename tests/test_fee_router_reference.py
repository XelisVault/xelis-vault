"""Reference & security tests for contracts/revenue/FeeRouter.slx (v1.0.0)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CONTRACT_PATH = os.path.join(ROOT, "contracts", "revenue", "FeeRouter.slx")
ABI_PATH = os.path.join(ROOT, "abi", "FeeRouter.abi.json")


class FeeError(Exception):
    pass


@dataclass
class FeeRouterSim:
    gov: str = "gov"
    gov_locked: bool = True
    s_bps: int = 4500
    b_bps: int = 2500
    o_bps: int = 1500
    t_bps: int = 1500
    bal_x: int = 0
    bal_u: int = 0
    buf_x: int = 0
    buf_u: int = 0
    trs_x: int = 0
    trs_u: int = 0
    sent_gov_x: int = 0
    sent_gov_u: int = 0
    sent_orc_x: int = 0

    def distribute(self) -> None:
        new_x = self.bal_x - (self.buf_x + self.trs_x)
        if new_x > 0:
            sx = new_x * self.s_bps // 10_000
            bx = new_x * self.b_bps // 10_000
            ox = new_x * self.o_bps // 10_000
            tx = new_x - sx - bx - ox
            self.buf_x += bx
            self.trs_x += tx
            self.sent_gov_x += sx
            self.sent_orc_x += ox
            self.bal_x -= (sx + ox)

        new_u = self.bal_u - (self.buf_u + self.trs_u)
        if new_u > 0:
            denom = self.s_bps + self.b_bps + self.t_bps
            su = new_u * self.s_bps // denom
            bu = new_u * self.b_bps // denom
            tu = new_u - su - bu
            self.buf_u += bu
            self.trs_u += tu
            self.sent_gov_u += su
            self.bal_u -= su

    def gov_set_splits(self, caller: str, s: int, b: int, o: int, t: int) -> None:
        if self.gov_locked and caller != self.gov:
            raise FeeError("notgov")
        if not (2000 <= s <= 7000 and 1000 <= b <= 5000 and 500 <= o <= 3500 and t <= 3000):
            raise FeeError("bounds")
        if s + b + o + t != 10_000:
            raise FeeError("badsum")
        self.s_bps, self.b_bps, self.o_bps, self.t_bps = s, b, o, t


def test_four_way_xel_and_three_way_xusd_exact_conservation():
    sim = FeeRouterSim()
    sim.bal_x = 10_001
    sim.bal_u = 8_503
    sim.distribute()
    assert sim.sent_gov_x + sim.sent_orc_x + sim.buf_x + sim.trs_x == 10_001
    assert sim.sent_gov_u + sim.buf_u + sim.trs_u == 8_503
    assert sim.bal_x == sim.buf_x + sim.trs_x
    assert sim.bal_u == sim.buf_u + sim.trs_u

    # Repeated distribute is idempotent
    sim.distribute()
    assert sim.sent_gov_x + sim.sent_orc_x + sim.buf_x + sim.trs_x == 10_001


def test_split_bounds_and_gov_auth():
    sim = FeeRouterSim()
    with pytest.raises(FeeError, match="notgov"):
        sim.gov_set_splits("eoa", 5000, 2000, 1500, 1500)
    with pytest.raises(FeeError, match="badsum"):
        sim.gov_set_splits("gov", 5000, 2000, 1500, 1000)
    with pytest.raises(FeeError, match="bounds"):
        sim.gov_set_splits("gov", 1000, 5000, 2000, 2000)
    sim.gov_set_splits("gov", 5000, 2000, 1500, 1500)


def test_contract_properties_and_abi():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert "fire_rpc_event(" in code
    assert "get_contract_caller()" in code
    for fn in ("gov_set_splits", "gov_spend_treasury", "gov_deploy_buffer", "gov_burn_vlt", "gov_set_targets"):
        assert f"pub fn {fn}(" in code
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {"deposit_fees", "distribute", "set_targets", "set_governance", "lock_governance"} <= names
