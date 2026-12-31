"""Reference & security tests for contracts/token/XVLTConverter.slx (v1.0.0)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Set

import pytest

REPO = Path(__file__).resolve().parent.parent
SRC = (REPO / "contracts" / "token" / "XVLTConverter.slx").read_text(encoding="utf-8")
ABI_PATH = REPO / "abi" / "XVLTConverter.abi.json"
ONE = 10**8


@dataclass
class _ConverterModel:
    pool_vlt: int
    end_topo: int
    claim_deadline: int
    min_denom: int = 0
    topo: int = 0
    paused: bool = False
    total_xvlt: int = 0
    claimed_vlt: int = 0
    deposits: Dict[str, int] = field(default_factory=dict)
    claimed: Set[str] = field(default_factory=set)
    blocked: Set[str] = field(default_factory=set)

    @property
    def balance(self) -> int:
        return self.pool_vlt - self.claimed_vlt

    def deposit(self, who: str, amount: int) -> None:
        if self.paused:
            raise ValueError("paused")
        if self.topo >= self.end_topo:
            raise ValueError("closed")
        if who in self.blocked:
            raise ValueError("blocked")
        if amount <= 0:
            raise ValueError("nodep")
        self.deposits[who] = self.deposits.get(who, 0) + amount
        self.total_xvlt += amount

    def claim(self, who: str) -> int:
        if self.topo < self.end_topo:
            raise ValueError("open")
        if who in self.claimed:
            raise ValueError("claimed")
        dep = self.deposits.get(who, 0)
        if dep <= 0:
            raise ValueError("nodep")
        if self.total_xvlt <= 0:
            raise ValueError("nototal")
        denom = max(self.total_xvlt, self.min_denom)
        raw = dep * self.pool_vlt // denom
        payout = min(raw, self.balance)
        if payout <= 0:
            raise ValueError("dust")
        self.claimed.add(who)
        self.claimed_vlt += payout
        return payout

    def sweep(self) -> int:
        if self.topo < self.claim_deadline:
            raise ValueError("claimopen")
        rem = self.balance
        if rem <= 0:
            raise ValueError("empty")
        self.claimed_vlt += rem
        return rem


def test_pure_prorata_2week_distribution_and_guards() -> None:
    m = _ConverterModel(pool_vlt=180_000 * ONE, end_topo=241_920, claim_deadline=241_920 + 1_555_200)
    m.blocked.add("attacker")

    with pytest.raises(ValueError, match="blocked"):
        m.deposit("attacker", 500_000 * ONE)

    m.deposit("alice", 3_000_000 * ONE)
    m.deposit("bob", 1_000_000 * ONE)
    with pytest.raises(ValueError, match="open"):
        m.claim("alice")

    m.topo = 241_920
    with pytest.raises(ValueError, match="closed"):
        m.deposit("alice", 1)

    # Claims stay ungated even when deposits are paused
    m.paused = True
    assert m.claim("alice") == 135_000 * ONE
    assert m.claim("bob") == 45_000 * ONE
    assert m.balance == 0
    with pytest.raises(ValueError, match="claimed"):
        m.claim("alice")


def test_min_denom_caps_ratio_and_sweeps_remainder() -> None:
    m = _ConverterModel(
        pool_vlt=180_000 * ONE,
        end_topo=241_920,
        claim_deadline=1_797_120,
        min_denom=18_000_000 * ONE,  # hard max 100 XVLT = 1 VLT
    )
    m.deposit("alice", 3_000_000 * ONE)
    m.topo = 241_920
    assert m.claim("alice") == 30_000 * ONE  # NOT 180,000 VLT
    with pytest.raises(ValueError, match="claimopen"):
        m.sweep()
    m.topo = 1_797_120
    assert m.sweep() == 150_000 * ONE


def test_floor_division_solvency_on_odd_deposits() -> None:
    m = _ConverterModel(pool_vlt=180_000 * ONE, end_topo=100, claim_deadline=200)
    for i in range(3):
        m.deposit(f"u{i}", 333_333_333)
    m.topo = 100
    paid = sum(m.claim(f"u{i}") for i in range(3))
    assert paid <= m.pool_vlt
    assert m.pool_vlt - paid <= 3


def test_xvlt_converter_contract_guards_and_abi() -> None:
    assert 'const VERSION: string = "XVLTConverter v1.0.0"' in SRC
    for token in (
        "burn(dep, xvlt_asset)",
        "only_gov()",
        '"claimopen"',
        '"blocked"',
        '"claimed"',
        '"closed"',
        '"open"',
        '"inited"',
        "gov_set_governance",
        "gov_sweep_unclaimed",
        "gov_set_paused",
    ):
        assert token in SRC, f"missing {token}"
    assert "emergency_withdraw" not in SRC
    assert "withdraw_vlt" not in SRC
    abi = json.loads(ABI_PATH.read_text(encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {"set_governance", "lock_governance", "set_blocked", "init_converter", "deposit", "claim"} == names
