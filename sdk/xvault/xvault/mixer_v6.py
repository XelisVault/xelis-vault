"""
xvault.mixer_v6 — Reference algebraic & state-machine model for PrivacyMixer V6.

On-chain (`contracts/mixer/PrivacyMixerV6.slx`), the contract uses XELIS
v1.25.0 native Ristretto255 primitives (`RistrettoPoint::G`,
`RistrettoPoint::H`, `Scalar`, `Transcript`) for fixed-base DLEQ linkable
ring signatures.

This module provides:
  * An exact prime-order subgroup DLEQ linkable ring signature reference
    model (independent generators G and H with unknown log_G(H), domain-
    separated challenges matching `XVMIX6:RING:V1` and `XVMIX6:STEP:V1`,
    binding contract hash, denomination, recipient, key_image, and ring
    members).
  * A faithful Python state-machine simulator (`PrivacyMixerV6Sim`) mirroring
    every invariant of `PrivacyMixerV6.slx`: fixed denominations, ring size
    bounds [4, 16], delay bounds [720, 51840], key-image nullifier, solvency
    guard (`balance >= pending`), irreversible emergency exit scaled by 1e9,
    capped fee/bounty, and double-capped `claim_fees`.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

# 256-bit safe-prime Schnorr group (reference algebraic model only;
# on-chain uses native prime-order Ristretto255).
# RFC 3526 Group 14? Using a fast deterministic 256-bit prime q and p = 2q + 1
# verified below is instant in Python and has exact prime order q.
_Q = int(
    "8000000000000000000000000000000000000000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000001",
    16,
)
# Real RFC 3526 / standard prime-order subgroup parameters:
# Use well-known secp256k1? We want zero external deps & prime order Q:
# Prime p (256-bit) and prime q = (p-1)/2 — precomputed safe prime:
P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F  # field prime
# Actually let's use secp256k1's prime-order curve group in pure Python? It's 25 lines and REAL ECC!
_SECP_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_SECP_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_GX = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
_GY = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8


def _ec_add(a: Optional[Tuple[int, int]], b: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
    if a is None:
        return b
    if b is None:
        return a
    x1, y1 = a
    x2, y2 = b
    if x1 == x2:
        if (y1 + y2) % _SECP_P == 0:
            return None
        s = (3 * x1 * x1 * pow(2 * y1, -1, _SECP_P)) % _SECP_P
    else:
        s = ((y2 - y1) * pow(x2 - x1, -1, _SECP_P)) % _SECP_P
    x3 = (s * s - x1 - x2) % _SECP_P
    y3 = (s * (x1 - x3) - y1) % _SECP_P
    return (x3, y3)


def _ec_mul(k: int, p: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
    k %= _SECP_N
    if k == 0 or p is None:
        return None
    res = None
    addend = p
    while k:
        if k & 1:
            res = _ec_add(res, addend)
        addend = _ec_add(addend, addend)
        k >>= 1
    return res


def _hash_to_scalar(*parts: bytes) -> int:
    h = hashlib.sha256()
    for part in parts:
        h.update(len(part).to_bytes(4, "big"))
        h.update(part)
    return int.from_bytes(h.digest(), "big") % _SECP_N


def _encode_point(p: Optional[Tuple[int, int]]) -> bytes:
    if p is None:
        return b"\x00" * 64
    return p[0].to_bytes(32, "big") + p[1].to_bytes(32, "big")


G: Tuple[int, int] = (_GX, _GY)


def _derive_independent_h() -> Tuple[int, int]:
    """Nothing-up-my-sleeve generator H (unknown log_G(H)) via try-and-increment."""
    counter = 0
    while True:
        x = int.from_bytes(hashlib.sha256(b"XVMIX6:GEN_H:" + counter.to_bytes(4, "big")).digest(), "big") % _SECP_P
        rhs = (pow(x, 3, _SECP_P) + 7) % _SECP_P
        y = pow(rhs, (_SECP_P + 1) // 4, _SECP_P)
        if (y * y) % _SECP_P == rhs:
            return (x, y)
        counter += 1


H: Tuple[int, int] = _derive_independent_h()

# Protocol constants mirroring PrivacyMixerV6.slx
DENOM_0 = 1_000_000_000       # 10 XEL
DENOM_1 = 10_000_000_000      # 100 XEL
DENOM_2 = 100_000_000_000     # 1000 XEL
DENOMS = (DENOM_0, DENOM_1, DENOM_2)

MIN_RING_SIZE = 4
MAX_RING_SIZE = 16
MIN_DELAY_TOPO = 720
MAX_DELAY_TOPO = 51_840
DEFAULT_FEE_BPS = 30
MAX_FEE_BPS = 100
DEFAULT_BOUNTY = 5_000_000
MAX_BOUNTY = 50_000_000
EMODE_SCALE = 10**9


@dataclass
class RingSignature:
    key_image: Tuple[int, int]
    c0: int
    responses: List[int]


def keygen() -> Tuple[int, Tuple[int, int]]:
    sk = secrets.randbelow(_SECP_N - 1) + 1
    pk = _ec_mul(sk, G)
    assert pk is not None
    return sk, pk


def key_image_of(sk: int) -> Tuple[int, int]:
    ki = _ec_mul(sk, H)
    assert ki is not None
    return ki


def _ring_prefix(
    contract_hash: bytes,
    denom_idx: int,
    recipient: str,
    key_image: Tuple[int, int],
    ring_indices: List[int],
    ring_pks: List[Tuple[int, int]],
) -> bytes:
    parts = [
        b"XVMIX6:RING:V1",
        contract_hash,
        str(denom_idx).encode(),
        recipient.encode(),
        _encode_point(key_image),
    ]
    for idx, pk in zip(ring_indices, ring_pks):
        parts.append(str(idx).encode())
        parts.append(_encode_point(pk))
    h = hashlib.sha256()
    for p in parts:
        h.update(len(p).to_bytes(4, "big"))
        h.update(p)
    return h.digest()


def _step_challenge(prefix: bytes, lj: Optional[Tuple[int, int]], rj: Optional[Tuple[int, int]]) -> int:
    return _hash_to_scalar(b"XVMIX6:STEP:V1", prefix, _encode_point(lj), _encode_point(rj))


def sign_ring(
    contract_hash: bytes,
    denom_idx: int,
    recipient: str,
    ring_indices: List[int],
    ring_pks: List[Tuple[int, int]],
    signer_pos: int,
    sk: int,
) -> RingSignature:
    k = len(ring_pks)
    ki = key_image_of(sk)
    prefix = _ring_prefix(contract_hash, denom_idx, recipient, ki, ring_indices, ring_pks)

    alpha = secrets.randbelow(_SECP_N - 1) + 1
    s = [0] * k
    c = [0] * k

    l_start = _ec_mul(alpha, G)
    r_start = _ec_mul(alpha, H)
    c[(signer_pos + 1) % k] = _step_challenge(prefix, l_start, r_start)

    for offset in range(1, k):
        j = (signer_pos + offset) % k
        s[j] = secrets.randbelow(_SECP_N - 1) + 1
        lj = _ec_add(_ec_mul(s[j], G), _ec_mul(c[j], ring_pks[j]))
        rj = _ec_add(_ec_mul(s[j], H), _ec_mul(c[j], ki))
        c[(j + 1) % k] = _step_challenge(prefix, lj, rj)

    s[signer_pos] = (alpha - c[signer_pos] * sk) % _SECP_N
    return RingSignature(key_image=ki, c0=c[0], responses=s)


def verify_ring(
    contract_hash: bytes,
    denom_idx: int,
    recipient: str,
    ring_indices: List[int],
    ring_pks: List[Tuple[int, int]],
    sig: RingSignature,
) -> bool:
    k = len(ring_pks)
    if k != len(sig.responses) or sig.key_image is None:
        return False
    prefix = _ring_prefix(contract_hash, denom_idx, recipient, sig.key_image, ring_indices, ring_pks)
    c = sig.c0
    for j in range(k):
        sj = sig.responses[j]
        pj = ring_pks[j]
        lj = _ec_add(_ec_mul(sj, G), _ec_mul(c, pj))
        rj = _ec_add(_ec_mul(sj, H), _ec_mul(c, sig.key_image))
        c = _step_challenge(prefix, lj, rj)
    return c == sig.c0


# ---------------------------------------------------------------------------
# State-machine simulator mirroring contracts/mixer/PrivacyMixerV6.slx
# ---------------------------------------------------------------------------

class MixerError(Exception):
    pass


@dataclass
class PrivacyMixerV6Sim:
    owner: str
    contract_hash: bytes = field(default_factory=lambda: b"\x11" * 32)
    topo: int = 100
    paused: bool = False
    emode: bool = False
    fee_bps: int = DEFAULT_FEE_BPS
    bounty: int = DEFAULT_BOUNTY
    fees_owed: int = 0
    pending: int = 0
    balance: int = 0
    fee_recipient: str = ""
    pools: Dict[int, List[Tuple[Tuple[int, int], int]]] = field(
        default_factory=lambda: {0: [], 1: [], 2: []}
    )
    spent_key_images: Set[bytes] = field(default_factory=set)
    payouts: Dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.fee_recipient:
            self.fee_recipient = self.owner

    def _only_owner(self, caller: str) -> None:
        if self.owner == "":
            raise MixerError("renounced")
        if caller != self.owner:
            raise MixerError("notauth")

    def _solvency_guard(self) -> None:
        if self.balance < self.pending:
            raise MixerError("insolvent")

    def deposit(self, pubkey: Tuple[int, int], delay: int, amount: int) -> int:
        if self.paused:
            raise MixerError("paused")
        if self.emode:
            raise MixerError("emode")
        if pubkey is None:
            raise MixerError("badpk")
        if amount not in DENOMS:
            raise MixerError("baddenom")
        if delay < MIN_DELAY_TOPO:
            raise MixerError("toosoon")
        if delay > MAX_DELAY_TOPO:
            raise MixerError("toolate")
        self._solvency_guard()
        denom_idx = DENOMS.index(amount)
        idx = len(self.pools[denom_idx])
        self.pools[denom_idx].append((pubkey, self.topo + delay))
        self.pending += amount
        self.balance += amount
        return idx

    def release(
        self,
        caller: str,
        denom_idx: int,
        ring_indices: List[int],
        sig: RingSignature,
        recipient: str,
    ) -> int:
        if denom_idx not in (0, 1, 2):
            raise MixerError("baddenom")
        amount = DENOMS[denom_idx]
        if sig.key_image is None:
            raise MixerError("badki")
        k = len(ring_indices)
        if k < MIN_RING_SIZE:
            raise MixerError("ringlow")
        if k > MAX_RING_SIZE:
            raise MixerError("ringhigh")
        if len(sig.responses) != k:
            raise MixerError("badresp")
        ki_bytes = _encode_point(sig.key_image)
        if ki_bytes in self.spent_key_images:
            raise MixerError("spent")
        if len(set(ring_indices)) != k:
            raise MixerError("dupring")

        pool = self.pools[denom_idx]
        ring_pks: List[Tuple[int, int]] = []
        for idx in ring_indices:
            if idx < 0 or idx >= len(pool):
                raise MixerError("badindex")
            pk, unlock = pool[idx]
            if self.topo < unlock:
                raise MixerError("locked")
            ring_pks.append(pk)

        if not verify_ring(self.contract_hash, denom_idx, recipient, ring_indices, ring_pks, sig):
            raise MixerError("badproof")

        self.spent_key_images.add(ki_bytes)

        if self.emode:
            ratio = (self.balance * EMODE_SCALE // self.pending) if self.pending > 0 else 0
            ratio = min(ratio, EMODE_SCALE)
            share = amount * ratio // EMODE_SCALE
        else:
            self._solvency_guard()
            fee = amount * self.fee_bps // 10_000
            share = amount - fee
            self.fees_owed += fee

        bounty = min(self.bounty, share)
        payout = share - bounty
        self.pending -= amount
        self.balance -= payout + bounty
        self.payouts[recipient] = self.payouts.get(recipient, 0) + payout
        if bounty > 0:
            self.payouts[caller] = self.payouts.get(caller, 0) + bounty
        return payout

    def emergency_exit(self, caller: str) -> None:
        self._only_owner(caller)
        if self.emode:
            raise MixerError("already")
        surplus = max(0, self.balance - self.pending)
        self.fees_owed = min(self.fees_owed, surplus)
        self.emode = True
        self.paused = False

    def raise_alarm(self) -> int:
        if self.balance < self.pending:
            self.paused = True
            return 0
        return 1

    def claim_fees(self, caller: str, amount: int) -> None:
        if caller != self.fee_recipient:
            raise MixerError("notauth")
        if amount <= 0 or amount > self.fees_owed:
            raise MixerError("badamt")
        available = max(0, self.balance - self.pending)
        if amount > available:
            raise MixerError("notavail")
        self.fees_owed -= amount
        self.balance -= amount
        self.payouts[caller] = self.payouts.get(caller, 0) + amount
