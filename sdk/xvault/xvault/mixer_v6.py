"""
xvault.mixer_v6 — Mainnet-grade RFC 9496 Ristretto255 + Merlin prover & SDK
for PrivacyMixer V6.1 ("Ring Dead-Drop").

Implements:
  * Exact pure-Python RFC 9496 Ristretto255 group arithmetic (Curve25519
    twisted Edwards extended coordinates, canonical encode/decode, G & H
    matching XELIS v1.25.0 `PedersenGens::default()` byte-for-byte).
  * Exact pure-Python Merlin v3 Transcript (STROBE-128 over Keccak-f[1600])
    matching the XELIS VM `Transcript` opcode byte-for-byte.
  * Fixed-base DLEQ linkable ring signature prover & verifier matching
    `contracts/mixer/PrivacyMixerV6.slx` v6.1.0 (contract hash, denom_idx,
    recipient bytes, relayer_fee, not_before_topo, key_image, canonically
    sorted (idx, pk) pairs, step index j).
  * Gamma-weighted decoy selector returning strictly-ascending ring indices.
  * `NoteV6` dataclass + `prepare_deposit_v6` / `deposit_v6_params` /
    `release_v6_params` ValueCell builders ready for `silex-cli`, XSWD, and
    `xelis_wallet`.
  * `PrivacyMixerV6Sim` faithful v6.1.0 state-machine simulator.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import secrets
import struct
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import crypto
from .protocol import (
    MIXER_V6_ENTRY_IDS,
    NETWORKS,
    val_addr,
    val_array,
    val_bytes,
    val_u8,
    val_u64,
)

# ===========================================================================
# 1. Curve25519 / RFC 9496 Ristretto255 (exact pure-Python implementation)
# ===========================================================================

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, -1, _P)) % _P
_D2 = (2 * _D) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)  # sqrt(-1) mod p
_INVSQRT_A_MINUS_D = pow((-1 - _D) % _P, (_P - 3) // 4, _P)  # helper check below

# Extended twisted Edwards point: (X, Y, Z, T) with x=X/Z, y=Y/Z, x*y=T/Z
Point = Tuple[int, int, int, int]

_IDENTITY: Point = (0, 1, 1, 0)

# Exact canonical encodings from XELIS v1.25.0 PedersenGens::default()
G_BYTES = bytes.fromhex(
    "e2f2ae0a6abc4e71a884a961c500515f58e30b6aa582dd8db6a65945e08d2d76"
)
H_BYTES = bytes.fromhex(
    "8c9240b456a9e6dc65c377a1048d745f94a08cdb7f44cbcd7b46f34048871134"
)


def _fe_inv(x: int) -> int:
    return pow(x % _P, _P - 2, _P)


def _fe_is_neg(x: int) -> bool:
    return (x % _P) & 1 == 1


def _fe_abs(x: int) -> int:
    x %= _P
    return (-x) % _P if _fe_is_neg(x) else x


def _sqrt_ratio_m1(u: int, v: int) -> Tuple[bool, int]:
    """RFC 9496 Section 4.2 SQRT_RATIO_M1(u, v)."""
    u %= _P
    v %= _P
    v3 = (v * v % _P) * v % _P
    v7 = (v3 * v3 % _P) * v % _P
    r = (u * v3 % _P) * pow(u * v7 % _P, (_P - 5) // 8, _P) % _P
    check = v * (r * r % _P) % _P
    correct_sign_sqrt = check == u
    flipped_sign_sqrt = check == ((-u) % _P)
    flipped_sign_sqrt_i = check == (((-u) * _SQRT_M1) % _P)
    if flipped_sign_sqrt or flipped_sign_sqrt_i:
        r = (r * _SQRT_M1) % _P
    r = _fe_abs(r)
    was_square = correct_sign_sqrt or flipped_sign_sqrt
    return was_square, r


# Precompute exact INVSQRT_A_MINUS_D = 1 / sqrt(a - d) with a = -1
_ok_inv, _INVSQRT_A_MINUS_D = _sqrt_ratio_m1(1, (-1 - _D) % _P)
if not _ok_inv:  # pragma: no cover
    raise RuntimeError("failed to compute INVSQRT_A_MINUS_D")
_SQRT_AD_MINUS_ONE = (_INVSQRT_A_MINUS_D * ((-1 - _D) % _P)) % _P  # sqrt(a - d)
_ONE_MINUS_D_SQ = ((1 - _D) * (1 - _D)) % _P


def _ed_add(p1: Point, p2: Point) -> Point:
    """Extended twisted Edwards addition (a = -1, complete formula)."""
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (t1 * _D2 % _P) * t2 % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _ed_double(p: Point) -> Point:
    x1, y1, z1, _ = p
    a = (x1 * x1) % _P
    b = (y1 * y1) % _P
    c = (2 * z1 * z1) % _P
    h = (a + b) % _P
    e = (h - ((x1 + y1) * (x1 + y1) % _P)) % _P
    g = (a - b) % _P
    f = (c + g) % _P
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def point_mul(k: int, p: Point) -> Point:
    """Scalar multiplication mod L (double-and-add on extended coords)."""
    k %= _L
    if k == 0:
        return _IDENTITY
    res = _IDENTITY
    addend = p
    while k:
        if k & 1:
            res = _ed_add(res, addend)
        addend = _ed_double(addend)
        k >>= 1
    return res


def point_add(p1: Point, p2: Point) -> Point:
    return _ed_add(p1, p2)


def point_encode(pt: Point) -> bytes:
    """RFC 9496 Section 4.3.2 Ristretto255 canonical 32-byte encoding."""
    x0, y0, z0, t0 = pt
    u1 = ((z0 + y0) * (z0 - y0)) % _P
    u2 = (x0 * y0) % _P
    _, invsqrt = _sqrt_ratio_m1(1, (u1 * (u2 * u2 % _P)) % _P)
    den1 = (invsqrt * u1) % _P
    den2 = (invsqrt * u2) % _P
    z_inv = ((den1 * den2 % _P) * t0) % _P
    ix0 = (x0 * _SQRT_M1) % _P
    iy0 = (y0 * _SQRT_M1) % _P
    enchanted_denominator = (den1 * _INVSQRT_A_MINUS_D) % _P
    rotate = _fe_is_neg(t0 * z_inv)
    if rotate:
        x = iy0
        y = ix0
        den_inv = enchanted_denominator
    else:
        x = x0
        y = y0
        den_inv = den2
    if _fe_is_neg(x * z_inv):
        y = (-y) % _P
    s = _fe_abs(den_inv * (z0 - y))
    return s.to_bytes(32, "little")


def point_decode(b: bytes) -> Point:
    """RFC 9496 Section 4.3.1 Ristretto255 canonical decoding."""
    if len(b) != 32:
        raise ValueError("Ristretto255 encoding must be 32 bytes")
    s = int.from_bytes(b, "little")
    if s >= _P or _fe_is_neg(s):
        raise ValueError("non-canonical Ristretto255 encoding")
    ss = (s * s) % _P
    u1 = (1 - ss) % _P
    u2 = (1 + ss) % _P
    u2_sqr = (u2 * u2) % _P
    v = ((-_D) * (u1 * u1 % _P) - u2_sqr) % _P
    was_square, invsqrt = _sqrt_ratio_m1(1, (v * u2_sqr) % _P)
    den_x = (invsqrt * u2) % _P
    den_y = ((invsqrt * den_x) % _P) * v % _P
    x = _fe_abs(2 * s * den_x)
    y = (u1 * den_y) % _P
    t = (x * y) % _P
    if (not was_square) or _fe_is_neg(t) or y == 0:
        raise ValueError("invalid Ristretto255 point")
    return (x, y, 1, t)


def point_is_identity(pt: Point) -> bool:
    return point_encode(pt) == (b"\x00" * 32)


def scalar_encode(s: int) -> bytes:
    return (s % _L).to_bytes(32, "little")


def scalar_decode(b: bytes) -> int:
    if len(b) != 32:
        raise ValueError("scalar must be 32 bytes")
    v = int.from_bytes(b, "little")
    if v >= _L:
        raise ValueError("non-canonical scalar (>= L)")
    return v


def scalar_from_wide_bytes(b: bytes) -> int:
    if len(b) != 64:
        raise ValueError("wide scalar must be 64 bytes")
    return int.from_bytes(b, "little") % _L


G: Point = point_decode(G_BYTES)
H: Point = point_decode(H_BYTES)


# ===========================================================================
# 2. Merlin v3 Transcript (STROBE-128 over Keccak-f[1600])
# ===========================================================================

_KECCAK_RC = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)
_KECCAK_RHO = (
    0, 1, 62, 28, 27, 36, 44, 6, 55, 20, 3, 10, 43,
    25, 39, 41, 45, 15, 21, 8, 18, 2, 61, 56, 14,
)
_KECCAK_PI = (
    0, 10, 20, 5, 15, 16, 1, 11, 21, 6, 7, 17, 2,
    12, 22, 23, 8, 18, 3, 13, 14, 24, 9, 19, 4,
)
_MASK64 = (1 << 64) - 1


def _keccak_f1600(state: bytearray) -> None:
    lanes = list(struct.unpack("<25Q", state))
    for rc in _KECCAK_RC:
        c = [lanes[x] ^ lanes[x + 5] ^ lanes[x + 10] ^ lanes[x + 15] ^ lanes[x + 20] for x in range(5)]
        for x in range(5):
            d = c[(x - 1) % 5] ^ (((c[(x + 1) % 5] << 1) | (c[(x + 1) % 5] >> 63)) & _MASK64)
            for y in range(0, 25, 5):
                lanes[x + y] ^= d
        b = [0] * 25
        for i in range(25):
            r = _KECCAK_RHO[i]
            v = lanes[i]
            b[_KECCAK_PI[i]] = ((v << r) | (v >> (64 - r))) & _MASK64 if r else v
        for y in range(0, 25, 5):
            t0, t1, t2, t3, t4 = b[y : y + 5]
            lanes[y] = t0 ^ ((~t1) & t2)
            lanes[y + 1] = t1 ^ ((~t2) & t3)
            lanes[y + 2] = t2 ^ ((~t3) & t4)
            lanes[y + 3] = t3 ^ ((~t4) & t0)
            lanes[y + 4] = t4 ^ ((~t0) & t1)
        lanes[0] ^= rc
    state[:] = struct.pack("<25Q", *lanes)


_STROBE_R = 166
_FLAG_I = 1
_FLAG_A = 2
_FLAG_C = 4
_FLAG_T = 8
_FLAG_M = 16
_FLAG_K = 32


class _Strobe128:
    """Minimal STROBE-128 implementation matching Rust `merlin::strobe`."""

    def __init__(self, protocol_label: bytes) -> None:
        self.state = bytearray(200)
        init = bytes([1, _STROBE_R + 2, 1, 0, 1, 96]) + b"STROBEv1.0.2"
        self.state[: len(init)] = init
        _keccak_f1600(self.state)
        self.pos = 0
        self.pos_begin = 0
        self.cur_flags = 0
        self.meta_ad(protocol_label, False)

    def _run_f(self) -> None:
        self.state[self.pos] ^= self.pos_begin
        self.state[self.pos + 1] ^= 0x04
        self.state[_STROBE_R + 1] ^= 0x80
        _keccak_f1600(self.state)
        self.pos = 0
        self.pos_begin = 0

    def _absorb(self, data: bytes) -> None:
        for byte in data:
            self.state[self.pos] ^= byte
            self.pos += 1
            if self.pos == _STROBE_R:
                self._run_f()

    def _squeeze(self, n: int) -> bytes:
        out = bytearray(n)
        for i in range(n):
            out[i] = self.state[self.pos]
            self.state[self.pos] = 0
            self.pos += 1
            if self.pos == _STROBE_R:
                self._run_f()
        return bytes(out)

    def _begin_op(self, flags: int, more: bool) -> None:
        if more:
            assert self.cur_flags == flags, "STROBE more flag mismatch"
            return
        assert (flags & _FLAG_T) == 0, "STROBE T flag unused in Merlin"
        old_begin = self.pos_begin
        self.pos_begin = self.pos + 1
        self.cur_flags = flags
        self._absorb(bytes([old_begin, flags]))
        force_f = (flags & (_FLAG_C | _FLAG_K)) != 0
        if force_f and self.pos != 0:
            self._run_f()

    def meta_ad(self, data: bytes, more: bool) -> None:
        self._begin_op(_FLAG_M | _FLAG_A, more)
        self._absorb(data)

    def ad(self, data: bytes, more: bool) -> None:
        self._begin_op(_FLAG_A, more)
        self._absorb(data)

    def prf(self, n: int, more: bool) -> bytes:
        self._begin_op(_FLAG_I | _FLAG_A | _FLAG_C, more)
        return self._squeeze(n)


class MerlinTranscript:
    """Exact port of Rust `merlin::Transcript` (used by XELIS v1.25.0 VM)."""

    def __init__(self, label: bytes) -> None:
        self._strobe = _Strobe128(b"Merlin v1.0")
        self.append_message(b"dom-sep", label)

    def append_message(self, label: bytes, message: bytes) -> None:
        self._strobe.meta_ad(label, False)
        self._strobe.meta_ad(struct.pack("<I", len(message)), True)
        self._strobe.ad(message, False)

    def append_point(self, label: bytes, point_bytes: bytes) -> None:
        if len(point_bytes) != 32:
            raise ValueError("Ristretto255 point bytes must be 32 bytes")
        self.append_message(label, point_bytes)

    def challenge_bytes(self, label: bytes, n: int) -> bytes:
        self._strobe.meta_ad(label, False)
        self._strobe.meta_ad(struct.pack("<I", n), True)
        return self._strobe.prf(n, False)

    def challenge_scalar(self, label: bytes) -> int:
        return scalar_from_wide_bytes(self.challenge_bytes(label, 64))


# ===========================================================================
# 3. PrivacyMixer V6.1 Constants & Fixed-Base DLEQ Ring Signature
# ===========================================================================

DENOM_0 = 100_000_000         # 1 XEL
DENOM_1 = 1_000_000_000       # 10 XEL
DENOM_2 = 10_000_000_000      # 100 XEL
DENOM_3 = 100_000_000_000     # 1000 XEL
DENOMS = (DENOM_0, DENOM_1, DENOM_2, DENOM_3)

MIN_RING_SIZE = 4
MAX_RING_SIZE = 32
DEFAULT_COOLDOWN_TOPOS = 120
MIN_COOLDOWN_TOPOS = 20
MAX_COOLDOWN_TOPOS = 720
STALE_POOL_ESCAPE_TOPOS = 518_400

DEFAULT_FEE_BPS = 30
MAX_FEE_BPS = 100
MAX_RELAYER_FEE = 100_000_000  # 1 XEL
EMODE_SCALE = 10**9


@dataclass
class RingSignature:
    key_image: bytes           # 32 canonical bytes (I = x * H)
    c0: bytes                  # 32 canonical scalar bytes
    responses: List[bytes]     # k * 32 canonical scalar bytes


def keygen() -> Tuple[int, bytes]:
    """Generate a fresh CSPRNG scalar x and canonical 32-byte P = x * G."""
    sk = secrets.randbelow(_L - 1) + 1
    pk_bytes = point_encode(point_mul(sk, G))
    return sk, pk_bytes


def key_image_of(sk: int) -> bytes:
    """Compute canonical 32-byte key image I = x * H."""
    return point_encode(point_mul(sk, H))


def _ring_prefix(
    contract_hash: bytes,
    denom_idx: int,
    recipient_bytes: bytes,
    relayer_fee: int,
    not_before_topo: int,
    key_image_bytes: bytes,
    ring_indices: Sequence[int],
    ring_pks: Sequence[bytes],
) -> bytes:
    t = MerlinTranscript(b"XVMIX6:RING:V1")
    t.append_message(b"contract", contract_hash)
    t.append_message(b"denom", denom_idx.to_bytes(8, "big"))
    t.append_message(b"rcpt", recipient_bytes)
    t.append_message(b"rfee", relayer_fee.to_bytes(8, "big"))
    t.append_message(b"nbf", not_before_topo.to_bytes(8, "big"))
    t.append_message(b"ki", key_image_bytes)
    for idx, pk_bytes in zip(ring_indices, ring_pks):
        t.append_message(b"idx", idx.to_bytes(8, "big"))
        t.append_message(b"pk", pk_bytes)
    return t.challenge_bytes(b"prefix", 32)


def _step_challenge(prefix: bytes, j: int, lj_bytes: bytes, rj_bytes: bytes) -> int:
    step = MerlinTranscript(b"XVMIX6:STEP:V1")
    step.append_message(b"pfx", prefix)
    step.append_message(b"j", j.to_bytes(8, "big"))
    step.append_point(b"L", lj_bytes)
    step.append_point(b"R", rj_bytes)
    return step.challenge_scalar(b"c")


def sign_ring(
    contract_hash: bytes,
    denom_idx: int,
    recipient_bytes: bytes,
    ring_indices: Sequence[int],
    ring_pks: Sequence[bytes],
    signer_pos: int,
    sk: int,
    relayer_fee: int = 0,
    not_before_topo: int = 0,
) -> RingSignature:
    """Create a PrivacyMixer V6.1 fixed-base DLEQ linkable ring signature."""
    k = len(ring_pks)
    if k == 0 or len(ring_indices) != k:
        raise ValueError("ring_indices and ring_pks must be non-empty and same length")
    if list(ring_indices) != sorted(set(ring_indices)):
        raise ValueError("ring_indices must be strictly ascending")
    if not (0 <= signer_pos < k):
        raise ValueError("signer_pos out of bounds")

    ki_bytes = key_image_of(sk)
    ki_pt = point_decode(ki_bytes)
    prefix = _ring_prefix(
        contract_hash, denom_idx, recipient_bytes,
        relayer_fee, not_before_topo, ki_bytes, ring_indices, ring_pks,
    )

    alpha = secrets.randbelow(_L - 1) + 1
    s = [0] * k
    c = [0] * k

    l_start = point_encode(point_mul(alpha, G))
    r_start = point_encode(point_mul(alpha, H))
    c[(signer_pos + 1) % k] = _step_challenge(prefix, signer_pos, l_start, r_start)

    for offset in range(1, k):
        j = (signer_pos + offset) % k
        s[j] = secrets.randbelow(_L - 1) + 1
        pj = point_decode(ring_pks[j])
        lj = point_encode(point_add(point_mul(c[j], pj), point_mul(s[j], G)))
        rj = point_encode(point_add(point_mul(s[j], H), point_mul(c[j], ki_pt)))
        c[(j + 1) % k] = _step_challenge(prefix, j, lj, rj)

    s[signer_pos] = (alpha - c[signer_pos] * sk) % _L
    if c[0] == 0:  # astronomically unlikely (2^-252)
        return sign_ring(
            contract_hash, denom_idx, recipient_bytes, ring_indices,
            ring_pks, signer_pos, sk, relayer_fee, not_before_topo,
        )
    return RingSignature(
        key_image=ki_bytes,
        c0=scalar_encode(c[0]),
        responses=[scalar_encode(sj) for sj in s],
    )


def verify_ring(
    contract_hash: bytes,
    denom_idx: int,
    recipient_bytes: bytes,
    ring_indices: Sequence[int],
    ring_pks: Sequence[bytes],
    sig: RingSignature,
    relayer_fee: int = 0,
    not_before_topo: int = 0,
) -> bool:
    """Verify a PrivacyMixer V6.1 fixed-base DLEQ linkable ring signature."""
    k = len(ring_pks)
    if k == 0 or len(ring_indices) != k or len(sig.responses) != k:
        return False
    if list(ring_indices) != sorted(set(ring_indices)):
        return False
    try:
        ki_pt = point_decode(sig.key_image)
        if point_is_identity(ki_pt):
            return False
        c0 = scalar_decode(sig.c0)
        if c0 == 0:
            return False
        s_vals = [scalar_decode(rb) for rb in sig.responses]
        pk_pts = [point_decode(pb) for pb in ring_pks]
    except ValueError:
        return False

    prefix = _ring_prefix(
        contract_hash, denom_idx, recipient_bytes,
        relayer_fee, not_before_topo, sig.key_image, ring_indices, ring_pks,
    )
    c = c0
    for j in range(k):
        lj = point_encode(point_add(point_mul(c, pk_pts[j]), point_mul(s_vals[j], G)))
        rj = point_encode(point_add(point_mul(s_vals[j], H), point_mul(c, ki_pt)))
        c = _step_challenge(prefix, j, lj, rj)
    return scalar_encode(c) == sig.c0


# ===========================================================================
# 4. Gamma-weighted decoy selection (avoids naive uniform / newest-only bias)
# ===========================================================================

def select_decoys(
    pool_count: int,
    own_index: int,
    ring_size: int,
    unlocked_mask: Optional[Sequence[bool]] = None,
) -> List[int]:
    """Select `ring_size` distinct indices including `own_index`, sorted ascending.

    Uses a gamma distribution skewed toward recent deposits (matching real-world
    spend-age curves) with uniform fallback so rings remain unbiased and fast.
    """
    if not (0 <= own_index < pool_count):
        raise ValueError("own_index out of range")
    candidates = [
        i for i in range(pool_count)
        if i != own_index and (unlocked_mask is None or unlocked_mask[i])
    ]
    need = ring_size - 1
    if need < 0 or len(candidates) < need:
        raise ValueError("not enough unlocked decoys for requested ring_size")

    chosen: Set[int] = {own_index}
    # Gamma spend-age weighting (shape=2.0, scale=pool_count/4) favoring recent notes
    rng = random.SystemRandom()
    attempts = 0
    max_idx = len(candidates) - 1
    while len(chosen) < ring_size and attempts < ring_size * 20:
        attempts += 1
        age_frac = min(1.0, rng.gammavariate(2.0, 0.25))
        pos = max(0, min(max_idx, int(round(max_idx * (1.0 - age_frac)))))
        chosen.add(candidates[pos])

    if len(chosen) < ring_size:
        remaining = [i for i in candidates if i not in chosen]
        rng.shuffle(remaining)
        for i in remaining:
            if len(chosen) == ring_size:
                break
            chosen.add(i)

    return sorted(chosen)


# ===========================================================================
# 5. NoteV6 & ValueCell transaction builders (ready for silex-cli / XSWD)
# ===========================================================================

@dataclass
class NoteV6:
    version: int
    network: str
    contract: str
    secret_hex: str          # 32-byte scalar LE hex
    pubkey_hex: str          # 32-byte canonical Ristretto255 point hex
    denom_idx: int           # 0..3
    amount: int              # atomic units
    leaf_index: Optional[int] = None
    unlock_topoheight: Optional[int] = None

    def save(self, path: str) -> None:
        p = Path(path)
        p.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        try:
            p.chmod(0o600)
        except OSError:
            pass

    @staticmethod
    def load(path: str) -> "NoteV6":
        return NoteV6(**json.loads(Path(path).read_text(encoding="utf-8")))


def prepare_deposit_v6(network: str, contract: str, amount: int) -> NoteV6:
    if amount not in DENOMS:
        raise ValueError(f"amount must be one of {DENOMS}, got {amount}")
    if network not in NETWORKS:
        raise ValueError(f"unknown network: {network}")
    sk, pk = keygen()
    return NoteV6(
        version=61,
        network=network,
        contract=contract.lower(),
        secret_hex=scalar_encode(sk).hex(),
        pubkey_hex=pk.hex(),
        denom_idx=DENOMS.index(amount),
        amount=amount,
    )


def deposit_v6_params(note: NoteV6) -> List[dict]:
    """ValueCell parameters for `deposit(pubkey: bytes)` (chunk 11)."""
    return [val_bytes(bytes.fromhex(note.pubkey_hex))]


def release_v6_params(
    note: NoteV6,
    recipient: str,
    ring_indices: Sequence[int],
    ring_pks: Sequence[bytes],
    relayer_fee: int = 0,
    not_before_topo: int = 0,
    recipient_bytes: Optional[bytes] = None,
) -> Tuple[List[dict], RingSignature]:
    """ValueCell parameters for `release(...)` (chunk 12)."""
    if note.leaf_index is None:
        raise ValueError("note has no leaf_index")
    signer_pos = list(ring_indices).index(note.leaf_index)
    sk = scalar_decode(bytes.fromhex(note.secret_hex))
    if recipient_bytes is None:
        recipient_bytes = crypto.address_to_bytes(recipient)
    sig = sign_ring(
        contract_hash=bytes.fromhex(note.contract),
        denom_idx=note.denom_idx,
        recipient_bytes=recipient_bytes,
        ring_indices=ring_indices,
        ring_pks=ring_pks,
        signer_pos=signer_pos,
        sk=sk,
        relayer_fee=relayer_fee,
        not_before_topo=not_before_topo,
    )
    params = [
        val_u8(note.denom_idx),
        val_array([val_u64(i) for i in ring_indices]),
        val_bytes(sig.key_image),
        val_bytes(sig.c0),
        val_array([val_bytes(rb) for rb in sig.responses]),
        val_addr(recipient),
        val_u64(relayer_fee),
        val_u64(not_before_topo),
    ]
    return params, sig


# ===========================================================================
# 6. Faithful Python state-machine simulator mirroring PrivacyMixerV6.slx v6.1.0
# ===========================================================================

class MixerError(Exception):
    pass


def _recipient_bytes_for_sim(recipient: str) -> bytes:
    """Resolve XELIS Bech32 address bytes if valid, else deterministic UTF-8."""
    try:
        return crypto.address_to_bytes(recipient)
    except Exception:
        return hashlib.sha256(recipient.encode("utf-8")).digest()


@dataclass
class PrivacyMixerV6Sim:
    owner: str
    contract_hash: bytes = field(default_factory=lambda: b"\x11" * 32)
    topo: int = 100
    paused: bool = False
    emode: bool = False
    fee_bps: int = DEFAULT_FEE_BPS
    cooldown: int = DEFAULT_COOLDOWN_TOPOS
    fees_owed: int = 0
    pending: int = 0
    balance: int = 0
    fee_recipient: str = ""
    pools: Dict[int, List[Tuple[bytes, int]]] = field(
        default_factory=lambda: {0: [], 1: [], 2: [], 3: []}
    )
    seen_pubkeys: Set[bytes] = field(default_factory=set)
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

    def deposit(self, pubkey: bytes, amount: int) -> int:
        if self.paused:
            raise MixerError("paused")
        if self.emode:
            raise MixerError("emode")
        try:
            pt = point_decode(pubkey)
        except ValueError as exc:
            raise MixerError("badpk") from exc
        if point_is_identity(pt):
            raise MixerError("badpk")
        canon_pk = point_encode(pt)
        if canon_pk in self.seen_pubkeys:
            raise MixerError("duppk")
        if amount not in DENOMS:
            raise MixerError("baddenom")
        self._solvency_guard()
        denom_idx = DENOMS.index(amount)
        idx = len(self.pools[denom_idx])
        self.seen_pubkeys.add(canon_pk)
        self.pools[denom_idx].append((canon_pk, self.topo + self.cooldown))
        self.pending += amount
        self.balance += amount
        return idx

    def release(
        self,
        caller: str,
        denom_idx: int,
        ring_indices: Sequence[int],
        sig: RingSignature,
        recipient: str,
        relayer_fee: int = 0,
        not_before_topo: int = 0,
        recipient_bytes: Optional[bytes] = None,
    ) -> int:
        if denom_idx not in (0, 1, 2, 3):
            raise MixerError("baddenom")
        amount = DENOMS[denom_idx]
        if relayer_fee > MAX_RELAYER_FEE:
            raise MixerError("highfee")
        if self.topo < not_before_topo:
            raise MixerError("early")
        try:
            ki_pt = point_decode(sig.key_image)
        except ValueError as exc:
            raise MixerError("badki") from exc
        if point_is_identity(ki_pt):
            raise MixerError("badki")
        ki_bytes = point_encode(ki_pt)

        try:
            c0 = scalar_decode(sig.c0)
        except ValueError as exc:
            raise MixerError("badc0") from exc
        if c0 == 0:
            raise MixerError("badc0")

        pool = self.pools[denom_idx]
        count = len(pool)
        k = len(ring_indices)
        if k < 1:
            raise MixerError("ringlow")
        if k > MAX_RING_SIZE:
            raise MixerError("ringhigh")
        if len(sig.responses) != k:
            raise MixerError("badresp")

        stale_escape = False
        if k < MIN_RING_SIZE and not self.emode:
            if count < MIN_RING_SIZE:
                stale_escape = True
            else:
                raise MixerError("ringlow")

        if ki_bytes in self.spent_key_images:
            raise MixerError("spent")

        ring_pks: List[bytes] = []
        prev_idx = 0
        for i, idx in enumerate(ring_indices):
            if idx < 0 or idx >= count:
                raise MixerError("badindex")
            if i > 0 and idx <= prev_idx:
                raise MixerError("ringorder")
            prev_idx = idx
            pk, unlock = pool[idx]
            if not self.emode:
                if stale_escape:
                    if self.topo < unlock + STALE_POOL_ESCAPE_TOPOS:
                        raise MixerError("locked")
                else:
                    if self.topo < unlock:
                        raise MixerError("locked")
            ring_pks.append(pk)

        rbytes = recipient_bytes if recipient_bytes is not None else _recipient_bytes_for_sim(recipient)
        if not verify_ring(
            self.contract_hash, denom_idx, rbytes, ring_indices,
            ring_pks, sig, relayer_fee, not_before_topo,
        ):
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

        if relayer_fee > share:
            raise MixerError("highfee")

        pay_relayer = relayer_fee > 0 and caller != recipient
        bounty = relayer_fee if pay_relayer else 0
        payout = share - bounty

        self.pending -= amount
        self.balance -= payout + bounty
        self.payouts[recipient] = self.payouts.get(recipient, 0) + payout
        if bounty > 0:
            self.payouts[caller] = self.payouts.get(caller, 0) + bounty
        return payout

    def set_cooldown(self, caller: str, topos: int) -> None:
        self._only_owner(caller)
        if topos < MIN_COOLDOWN_TOPOS:
            raise MixerError("toolow")
        if topos > MAX_COOLDOWN_TOPOS:
            raise MixerError("toohigh")
        self.cooldown = topos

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

    def renounce_ownership(self, caller: str) -> None:
        self._only_owner(caller)
        self.owner = ""

    def emergency_rescue(self, caller: str, destination: str, amount: int) -> int:
        self._only_owner(caller)
        if amount <= 0:
            raise MixerError("badamt")
        if amount > self.balance:
            raise MixerError("insbal")
        remaining = self.balance - amount
        surplus = max(0, remaining - self.pending)
        self.fees_owed = min(self.fees_owed, surplus)
        self.paused = True
        self.emode = True
        self.balance = remaining
        self.payouts[destination] = self.payouts.get(destination, 0) + amount
        return remaining
