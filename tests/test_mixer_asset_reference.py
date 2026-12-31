"""Reference & static-contract tests for PrivacyMixerAsset v1.0.0 (xUSD privacy pools)."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PMA_SRC = (REPO / "contracts" / "mixer" / "PrivacyMixerAsset.slx").read_text(encoding="utf-8")
PMV6_SRC = (REPO / "contracts" / "mixer" / "PrivacyMixerV6.slx").read_text(encoding="utf-8")


class _AssetMixerModel:
    def __init__(self) -> None:
        self.inited = False
        self.asset = ""
        self.denoms: tuple[int, int, int, int] = (0, 0, 0, 0)
        self.max_rfee = 0
        self.paused = False
        self.emode = False
        self.fee_bps = 30
        self.cooldown = 120
        self.stale_escape = 17_280
        self.balance = 0
        self.pending = 0
        self.fees_owed = 0
        self.pks: dict[int, list[tuple[bytes, int]]] = {0: [], 1: [], 2: [], 3: []}
        self.seen_pks: set[bytes] = set()
        self.spent_kis: set[bytes] = set()

    def init_asset(self, asset: str, denoms: tuple[int, int, int, int], max_rfee: int) -> None:
        if self.inited:
            raise ValueError("inited")
        d0, d1, d2, d3 = denoms
        if not asset or not (0 < d0 < d1 < d2 < d3):
            raise ValueError("baddenom")
        if max_rfee > d0 // 2:
            raise ValueError("highfee")
        self.asset = asset
        self.denoms = denoms
        self.max_rfee = max_rfee
        self.inited = True

    def deposit(self, pk: bytes, amount: int, topo: int) -> tuple[int, int]:
        if not self.inited:
            raise ValueError("noinit")
        if self.paused or self.emode:
            raise ValueError("paused")
        if len(pk) != 32 or pk in self.seen_pks:
            raise ValueError("duppk")
        if amount not in self.denoms:
            raise ValueError("baddenom")
        if self.balance < self.pending:
            raise ValueError("insolvent")
        didx = self.denoms.index(amount)
        idx = len(self.pks[didx])
        self.seen_pks.add(pk)
        self.pks[didx].append((pk, topo + self.cooldown))
        self.balance += amount
        self.pending += amount
        return didx, idx

    def release(self, didx: int, indices: list[int], ki: bytes, topo: int, rfee: int = 0) -> int:
        if rfee > self.max_rfee:
            raise ValueError("highfee")
        if ki in self.spent_kis:
            raise ValueError("spent")
        if sorted(set(indices)) != indices or not indices or len(indices) > 32:
            raise ValueError("ringorder")
        pool = self.pks[didx]
        stale = len(indices) < 4 and not self.emode
        if stale and len(pool) >= 4:
            raise ValueError("ringlow")
        for idx in indices:
            _, unlock = pool[idx]
            if not self.emode:
                need = unlock + self.stale_escape if stale else unlock
                if topo < need:
                    raise ValueError("locked")
        self.spent_kis.add(ki)
        amount = self.denoms[didx]
        if self.emode:
            ratio = min(10**12, (self.balance * 10**12) // self.pending) if self.pending else 0
            share = (amount * ratio) // 10**12
        else:
            fee = (amount * self.fee_bps) // 10_000
            share = amount - fee
            self.fees_owed += fee
        payout = share - rfee
        self.pending -= amount
        self.balance -= share
        return payout


def test_mixer_asset_init_xusd_and_write_once() -> None:
    m = _AssetMixerModel()
    with pytest.raises(ValueError, match="noinit"):
        m.deposit(b"\x01" * 32, 10 * 10**8, 100)
    with pytest.raises(ValueError, match="highfee"):
        m.init_asset("xUSD", (10 * 10**8, 100 * 10**8, 1000 * 10**8, 10_000 * 10**8), 6 * 10**8)
    m.init_asset("xUSD", (10 * 10**8, 100 * 10**8, 1000 * 10**8, 10_000 * 10**8), 2 * 10**8)
    with pytest.raises(ValueError, match="inited"):
        m.init_asset("OTHER", (1, 2, 3, 4), 0)


def test_mixer_asset_ring_cooldown_escape_and_nullifier() -> None:
    m = _AssetMixerModel()
    m.init_asset("xUSD", (10 * 10**8, 100 * 10**8, 1000 * 10**8, 10_000 * 10**8), 2 * 10**8)
    pk0 = hashlib.sha256(b"n0").digest()
    m.deposit(pk0, 10 * 10**8, 100)
    # Duplicate pubkey blocked
    with pytest.raises(ValueError, match="duppk"):
        m.deposit(pk0, 10 * 10**8, 101)
    # Stale pool (< 4 notes) blocked until unlock + escape
    with pytest.raises(ValueError, match="locked"):
        m.release(0, [0], b"\xaa" * 32, 500)
    # Add 3 more notes so ring size 4 unlocks after standard cooldown
    for i in range(1, 4):
        m.deposit(hashlib.sha256(f"n{i}".encode()).digest(), 10 * 10**8, 100 + i)
    with pytest.raises(ValueError, match="locked"):
        m.release(0, [0, 1, 2, 3], b"\xaa" * 32, 220)
    payout = m.release(0, [0, 1, 2, 3], b"\xaa" * 32, 223)
    assert payout == 10 * 10**8 - (10 * 10**8 * 30 // 10_000)
    # Double-spend blocked by key image nullifier
    with pytest.raises(ValueError, match="spent"):
        m.release(0, [0, 1, 2, 3], b"\xaa" * 32, 250)
    assert m.balance >= m.pending


def test_mixer_asset_domain_separation_and_zero_cross_calls() -> None:
    assert 'const VERSION: string = "PrivacyMixerAsset v1.0.0"' in PMA_SRC
    assert 'b"XVMIX_ASSET:RING:V1"' in PMA_SRC
    assert 'b"XVMIX_ASSET:STEP:V1"' in PMA_SRC
    assert 't.append_message(b"asset", asset.to_bytes())' in PMA_SRC
    assert 't.append_message(b"contract", get_contract_hash().to_bytes())' in PMA_SRC
    assert "c0_canon" in PMA_SRC
    assert "emergency_rescue" not in PMA_SRC
    # Zero inter-contract calls invariant
    for forbidden in ("Contract::new(", ".call(", ".delegate("):
        assert forbidden not in PMA_SRC
    # Frozen mainnet V6.1 / V6.2.1 contracts remain untouched
    assert 'const VERSION: string = "PrivacyMixer v6.1.1"' in PMV6_SRC
    pmv62_src = (REPO / "releases" / "mixer-v6.2" / "PrivacyMixerV62.slx").read_text(encoding="utf-8")
    assert 'const VERSION: string = "PrivacyMixer v6.2.1"' in pmv62_src
    abi = json.loads((REPO / "abi" / "PrivacyMixerAsset.abi.json").read_text())
    order = re.findall(r"^(?:entry|pub fn|fn|hook) (\w+)", PMA_SRC, re.M)
    for e in abi["data"]:
        assert order.index(e["name"]) == e["entry_id"]
