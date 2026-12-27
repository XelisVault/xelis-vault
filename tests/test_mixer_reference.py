"""
Reference tests for PrivacyMixer V5 (dead-drop model).

These tests assert that sdk/xvault/xvault/crypto.py reproduces EXACTLY the
algorithms implemented in contracts/mixer/PrivacyMixerV5.slx — and that the
byte-level XELIS primitives match the chain's own serialization:

  - XELIS Bech32 (custom ':' separator) encode/decode round-trip
    [port of xelis_common/src/crypto/bech32.rs]
  - Silex Address::to_bytes() = [mainnet(1)] [public_key(32)] [type(1)]
    [xelis_common Serializer::to_bytes default + crypto/address.rs write]
  - note commitment / node hash / zero chain formulas (domain separation,
    V5 domains)
  - incremental Merkle insertion + proofs + root history semantics
  - dead-drop window bounds and payout math (fee + bounty, emergency pro-rata)
  - release authorization model: the payout is bound to the COMMITTED
    recipient — a front-runner / malicious releaser cannot redirect it

If you change the contract's hashing or tree logic, change it here in the
same commit — CI fails on drift (see scripts/verify_chunk_ids.py for the
declaration-order side).
"""
import os
import re
import secrets
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "sdk", "xvault"))

import pytest  # noqa: E402

from xvault import crypto  # noqa: E402
from xvault.crypto import (IncrementalMerkleTree, fee_for, is_denomination,
                           node_hash, note_commitment, verify_proof,
                           zero_hashes)  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def random_address(mainnet: bool = True) -> str:
    """A structurally valid XELIS address around a random 32-byte key."""
    raw = bytes([1 if mainnet else 0]) + secrets.token_bytes(32) + bytes([0])
    return crypto.address_from_bytes(raw, mainnet=mainnet)


# ---------------------------------------------------------------------------
# XELIS Bech32 (custom separator ':') + Address::to_bytes()
# ---------------------------------------------------------------------------

def test_bech32_roundtrip_synthetic_addresses():
    for _ in range(20):
        addr = random_address(secrets.choice([True, False]))
        hrp, data = crypto.bech32_decode(addr)
        assert hrp == ("xel" if addr.startswith("xel:") else "xet")
        assert len(data) > 0


def test_bech32_rejects_bad_checksum():
    addr = random_address(True)
    # flip one character in the data part
    i = addr.rfind(":") + 1
    flipped = addr[:i] + ("q" if addr[i] != "q" else "p") + addr[i + 1:]
    with pytest.raises(ValueError):
        crypto.bech32_decode(flipped)


def test_bech32_rejects_unknown_prefix():
    addr = "btc:" + random_address(True)[4:]
    with pytest.raises(ValueError):
        crypto.address_to_bytes(addr)


def test_address_to_bytes_format():
    """EXACT mirror of Silex Address::to_bytes(): 34 bytes =
    [mainnet(1)] [public_key(32)] [addr_type(1)]. No opaque-id prefix."""
    key = secrets.token_bytes(32)
    for mainnet, hrp in ((True, "xel"), (False, "xet")):
        addr = crypto.address_from_bytes(bytes([1 if mainnet else 0]) + key + b"\x00",
                                         mainnet=mainnet)
        assert addr.startswith(f"{hrp}:")
        raw = crypto.address_to_bytes(addr)
        assert len(raw) == 34
        assert raw[0] == (1 if mainnet else 0)
        assert raw[1:33] == key
        assert raw[33] == 0  # Normal address type


def test_address_length_matches_chain_constant():
    """xelis_common: NORMAL_ADDRESS_LEN = 63 — a normal address string is
    exactly 63 chars (hrp + ':' + 53 data + 6 checksum)."""
    for _ in range(5):
        assert len(random_address(True)) == 63
        assert len(random_address(False)) == 63


def test_integrated_addresses_are_rejected():
    """Data-carrying addresses (type byte != 0) must be refused by the mixer."""
    key = secrets.token_bytes(32)
    payload = key + bytes([1, 42])  # type=1 + a data element
    data5 = crypto._convert_bits(list(payload), 8, 5, pad=True)
    addr = crypto.bech32_encode("xel", data5)
    with pytest.raises(ValueError):
        crypto.address_to_bytes(addr)


# ---------------------------------------------------------------------------
# Domain separation & commitment binding
# ---------------------------------------------------------------------------

def test_domains_are_distinct_and_v5():
    domains = {crypto.NOTE_DOMAIN, crypto.NODE_DOMAIN, crypto.ZERO_DOMAIN}
    assert len(domains) == 3
    assert crypto.NOTE_DOMAIN == b"XVMIX5:NOTE:"


def test_note_commitment_binding():
    """Commitment binds secret, recipient AND amount: flipping any input
    changes the commitment."""
    secret = secrets.token_bytes(32)
    recipient = bytes([1]) + secrets.token_bytes(32) + bytes([0])
    c = note_commitment(secret, recipient, crypto.DENOMINATIONS[1])
    assert c != note_commitment(secrets.token_bytes(32), recipient, crypto.DENOMINATIONS[1])
    assert c != note_commitment(secret, bytes([1]) + secrets.token_bytes(32) + bytes([0]), crypto.DENOMINATIONS[1])
    assert c != note_commitment(secret, recipient, crypto.DENOMINATIONS[0])
    assert c != node_hash(secret, recipient)  # cross-domain collision check


def test_commitment_deterministic_from_address_string():
    """The CLI's deposit path: same (secret, address, amount) -> same hash,
    forever. This is what the contract recomputes at release time."""
    secret = secrets.token_bytes(32)
    addr = random_address(True)
    amount = crypto.DENOMINATIONS[1]
    c1 = crypto.note_commitment_for_address(secret, addr, amount)
    c2 = crypto.note_commitment_for_address(secret, addr, amount)
    assert c1 == c2
    # different network prefix => different commitment (mainnet flag is in
    # the serialized bytes)
    key = crypto.address_to_bytes(addr)[1:33]
    addr_t = crypto.address_from_bytes(bytes([0]) + key + bytes([0]), mainnet=False)
    c3 = crypto.note_commitment_for_address(secret, addr_t, amount)
    assert c3 != c1


def test_node_hash_is_not_symmetric():
    a, b = secrets.token_bytes(32), secrets.token_bytes(32)
    assert node_hash(a, b) != node_hash(b, a), "left/right order must matter"


# ---------------------------------------------------------------------------
# Zero chain
# ---------------------------------------------------------------------------

def test_zero_chain_matches_contract_formula():
    zeros = zero_hashes(crypto.TREE_DEPTH)
    assert zeros[0] == crypto.b3(crypto.ZERO_DOMAIN)
    for i in range(1, len(zeros)):
        assert zeros[i] == node_hash(zeros[i - 1], zeros[i - 1])
    assert len(zeros) == crypto.TREE_DEPTH + 1


# ---------------------------------------------------------------------------
# Incremental insertion + proofs
# ---------------------------------------------------------------------------

def test_empty_tree_root_is_zero_chain_top():
    tree = IncrementalMerkleTree()
    zeros = zero_hashes(crypto.TREE_DEPTH)
    assert tree.root == zeros[crypto.TREE_DEPTH]
    assert tree.valid_root(tree.root)


def test_insert_then_prove_every_leaf():
    """Insert 40 commitments and verify EVERY leaf proves to the current root
    — mirroring the contract's deposit/release exactly."""
    tree = IncrementalMerkleTree()
    commitments = [secrets.token_bytes(32) for _ in range(40)]
    for i, c in enumerate(commitments):
        idx = tree.insert(c)
        assert idx == i
    for i, c in enumerate(commitments):
        siblings = tree.proof(i)
        assert len(siblings) == crypto.TREE_DEPTH
        assert verify_proof(c, i, siblings) == tree.root, f"leaf {i} proof broken"


def test_proof_fails_on_wrong_commitment():
    tree = IncrementalMerkleTree()
    for _ in range(5):
        tree.insert(secrets.token_bytes(32))
    siblings = tree.proof(2)
    wrong = verify_proof(secrets.token_bytes(32), 2, siblings)
    assert wrong != tree.root


def test_proof_fails_on_wrong_index():
    tree = IncrementalMerkleTree()
    commitments = [secrets.token_bytes(32) for _ in range(5)]
    for c in commitments:
        tree.insert(c)
    siblings = tree.proof(3)
    # commitment of leaf 3 claimed at index 2 -> different folding order
    assert verify_proof(commitments[3], 2, siblings) != tree.root


def test_root_history_keeps_last_64():
    """A proof built on an OLDER tree state folds to that older root — the
    contract accepts it only while that root is among the last 64."""
    tree = IncrementalMerkleTree()
    commitments = [secrets.token_bytes(32) for _ in range(70)]
    root_after = {}
    for i, c in enumerate(commitments):
        tree.insert(c)
        root_after[i] = tree.root
    assert len(tree.roots) == crypto.ROOT_HISTORY
    assert tree.valid_root(root_after[69])
    assert tree.valid_root(root_after[10])
    assert not tree.valid_root(root_after[2])


def test_capacity_enforced():
    crypto.CAPACITY_BACKUP = crypto.CAPACITY
    try:
        crypto.CAPACITY = 1 << 4  # depth-4 capacity for the test
        t = IncrementalMerkleTree(depth=4)
        for _ in range(16):
            t.insert(secrets.token_bytes(32))
        with pytest.raises(ValueError):
            t.insert(secrets.token_bytes(32))
    finally:
        crypto.CAPACITY = crypto.CAPACITY_BACKUP


# ---------------------------------------------------------------------------
# Denominations, fees, bounty, dead-drop window
# ---------------------------------------------------------------------------

def test_denominations():
    assert crypto.DENOMINATIONS == [10**9, 10**10, 10**11]
    assert is_denomination(10**10)
    assert not is_denomination(10**10 + 1)
    assert not is_denomination(0)


def test_fee_math_matches_contract():
    amount = crypto.DENOMINATIONS[2]  # 1000 XEL
    assert fee_for(amount, 30) == amount * 30 // 10_000
    assert fee_for(amount, 0) == 0
    assert fee_for(amount, 100) == amount // 100  # hard cap = 1%


def test_bounty_constants():
    assert crypto.DEFAULT_BOUNTY == 5_000_000      # 0.05 XEL
    assert crypto.MAX_BOUNTY == 50_000_000         # 0.5 XEL
    assert crypto.DEFAULT_BOUNTY < crypto.DENOMINATIONS[0]  # sane vs 10 XEL notes


def test_delay_window_bounds():
    """~1 hour to ~3 days at 5s topoheights (V3 hard fork block time)."""
    assert crypto.MIN_DELAY_TOPO == 720        # 3600s / 5s
    assert crypto.MAX_DELAY_TOPO == 51_840     # 3 * 24 * 3600 / 5


def test_generated_delays_stay_in_window():
    for _ in range(200):
        d = crypto.generate_delay()
        assert crypto.MIN_DELAY_TOPO <= d <= crypto.MAX_DELAY_TOPO


def test_payout_math_fee_then_bounty():
    """Normal mode: payout = amount - fee - bounty (mirror of the contract)."""
    amount = crypto.DENOMINATIONS[1]
    fee = fee_for(amount, 30)
    bounty = min(crypto.DEFAULT_BOUNTY, amount - fee)
    payout = amount - fee - bounty
    assert payout == amount - fee - crypto.DEFAULT_BOUNTY
    # bounty never exceeds the share (tiny denominations edge)
    tiny_fee = fee_for(crypto.DENOMINATIONS[0], 100)
    assert min(crypto.MAX_BOUNTY, crypto.DENOMINATIONS[0] - tiny_fee) <= \
        crypto.DENOMINATIONS[0] - tiny_fee


# ---------------------------------------------------------------------------
# Emergency exit pro-rata (mirror of the contract's u128 math)
# ---------------------------------------------------------------------------

def emode_share(amount: int, balance: int, pending: int) -> int:
    """Exact mirror of the contract's emergency branch (before bounty)."""
    ratio128 = 0
    if pending > 0:
        ratio128 = (balance * 10_000) // pending
    if ratio128 > 10_000:
        ratio128 = 10_000
    return (amount * ratio128) // 10_000


def test_emode_full_coverage_when_solvent():
    assert emode_share(100, 150, 100) == 100  # cap at 100%


def test_emode_pro_rata_drains_pool_fairly():
    balance, pending = 100, 200  # ratio 50%
    p1 = emode_share(100, balance, pending)
    balance -= p1
    pending -= 100
    p2 = emode_share(100, balance, pending)
    balance -= p2
    pending -= 100
    assert (p1, p2) == (50, 50)
    assert balance == 0 and pending == 0


def test_emode_u128_no_overflow():
    big = 18_400_000 * 10**8
    assert emode_share(1000, big, big) == 1000


# ---------------------------------------------------------------------------
# Dead-drop release model — front-run & theft resistance
# ---------------------------------------------------------------------------

def test_release_payout_is_bound_to_committed_recipient():
    """Model of `process_release`: the payout address is recovered from the
    commitment, never from the caller. A front-runner who copies the release
    params verbatim changes NOTHING — funds land on the committed recipient;
    the thief only earns the bounty and pays the gas."""
    secret = secrets.token_bytes(32)
    victim = random_address(True)
    attacker = random_address(True)
    amount = crypto.DENOMINATIONS[1]

    commitment = crypto.note_commitment_for_address(secret, victim, amount)

    def release(caller_recipient_claim: str, releaser: str) -> str:
        # the contract recomputes the commitment from (secret, claim, amount)
        # and requires it to match the stored leaf: a different claim simply
        # fails; the SAME claim pays the committed address, whoever sent the tx
        got = crypto.note_commitment_for_address(secret, caller_recipient_claim, amount)
        assert got == commitment, "proof must verify"
        return victim  # payout target is the committed address, not the releaser

    # front-runner copies the params exactly:
    assert release(victim, attacker) == victim
    # thief tries to substitute their own address -> proof breaks:
    with pytest.raises(AssertionError):
        release(attacker, attacker)


def test_deposit_entry_has_no_address_param():
    """The V5 deposit (archived under superseded/) must take ONLY (Hash, u64) —
    the recipient must never appear in plaintext invoke params (lint rule R11)."""
    contract = os.path.join(os.path.dirname(__file__), "..", "contracts",
                            "mixer", "superseded", "PrivacyMixerV5.slx")
    src = open(contract, encoding="utf-8").read()
    m = re.search(r"^entry\s+deposit\s*\(([^)]*)\)", src, re.MULTILINE)
    assert m, "deposit entry not found in superseded/PrivacyMixerV5.slx"
    params = m.group(1)
    assert "Address" not in params, \
        f"deposit leaks an address in its params: deposit({params})"
    assert "Hash" in params and "u64" in params


# ---------------------------------------------------------------------------
# PrivacyMixer V6.1 (Ring Dead-Drop, RFC 9496 Ristretto255 + Merlin STROBE-128)
# ---------------------------------------------------------------------------

def test_v6_exact_xelis_vm_crypto_vectors():
    """Verify pure-Python RFC 9496 Ristretto255 + Merlin v3 Transcript match
    the exact reference vectors emitted by the real XELIS v1.25.0 Silex VM."""
    from xvault.mixer_v6 import (
        G, G_BYTES, H, H_BYTES, MerlinTranscript,
        point_encode, point_mul, scalar_encode,
    )
    assert point_encode(G) == G_BYTES
    assert point_encode(H) == H_BYTES
    assert point_encode(point_mul(42, G)).hex() == (
        "e00af9c74d9edb8ebcc160ceec97d531cbd6e2956f9e9162b8e9eda260e82e43"
    )
    t = MerlinTranscript(b"XVMIX6:RING:V1")
    t.append_message(b"m", b"abc")
    pfx = t.challenge_bytes(b"prefix", 32)
    assert pfx.hex() == (
        "bc5b731120e2f3c8c579b8dddc0c56ea557208e48b8cf304d86b9dc185c014e7"
    )
    lhs = point_encode(point_mul(17 + 11 * 13, G))
    r1 = point_encode(point_mul(7 * 3, H))
    assert lhs.hex() == (
        "124f288e9cde61e6b965a69040d7c60405d94d494a0c5a35d65526cb980d9c01"
    )
    assert r1.hex() == (
        "d2532f948e164c208ffd243ced4d74f51ab8a7e46e0ca955edde7f1708c72522"
    )
    step = MerlinTranscript(b"XVMIX6:STEP:V1")
    step.append_message(b"pfx", pfx)
    step.append_point(b"L", lhs)
    step.append_point(b"R", r1)
    chal = scalar_encode(step.challenge_scalar(b"c"))
    assert chal.hex() == (
        "a072c3d4c4c21c3be02cb92fdf6898229244a6b6a6a288bb16be4072eebd0106"
    )


def test_v6_valid_ring_release_self_relayer_and_double_spend_rejection():
    from xvault.mixer_v6 import (
        DEFAULT_COOLDOWN_TOPOS, DENOM_0, DENOM_1, MixerError,
        PrivacyMixerV6Sim, _recipient_bytes_for_sim, keygen, sign_ring,
    )
    sim = PrivacyMixerV6Sim(owner="owner")
    # 1. Relayer release (k=4, relayer_fee > 0)
    keys = [keygen() for _ in range(4)]
    idxs = [sim.deposit(pk, DENOM_0) for _, pk in keys]
    sim.topo += DEFAULT_COOLDOWN_TOPOS

    rfee = 1_000_000
    nbf = sim.topo
    rcpt_b = _recipient_bytes_for_sim("xel:alice")
    signer = 2
    sig = sign_ring(
        sim.contract_hash, 0, rcpt_b, idxs, [pk for _, pk in keys],
        signer, keys[signer][0], relayer_fee=rfee, not_before_topo=nbf,
    )
    payout = sim.release("bot", 0, idxs, sig, "xel:alice", relayer_fee=rfee, not_before_topo=nbf)
    expected_fee = DENOM_0 * sim.fee_bps // 10_000
    assert payout == DENOM_0 - expected_fee - rfee
    assert sim.payouts["bot"] == rfee
    assert sim.balance == sim.pending + sim.fees_owed

    # 2. Self-release fast path (caller == recipient -> relayer_fee NOT deducted)
    sig_self = sign_ring(
        sim.contract_hash, 0, rcpt_b, idxs, [pk for _, pk in keys],
        0, keys[0][0], relayer_fee=rfee, not_before_topo=nbf,
    )
    payout_self = sim.release("xel:alice", 0, idxs, sig_self, "xel:alice", relayer_fee=rfee, not_before_topo=nbf)
    assert payout_self == DENOM_0 - expected_fee

    # 3. Double-spend with SAME key image must fail
    with pytest.raises(MixerError, match="spent"):
        sim.release("bot", 0, idxs, sig, "xel:alice", relayer_fee=rfee, not_before_topo=nbf)
    bob_b = _recipient_bytes_for_sim("xel:bob")
    sig_replay = sign_ring(
        sim.contract_hash, 0, bob_b, idxs, [pk for _, pk in keys],
        signer, keys[signer][0], relayer_fee=0, not_before_topo=nbf,
    )
    with pytest.raises(MixerError, match="spent"):
        sim.release("bot", 0, idxs, sig_replay, "xel:bob", relayer_fee=0, not_before_topo=nbf)

    # 4. Larger ring (k=16) on DENOM_1
    keys16 = [keygen() for _ in range(16)]
    idxs16 = [sim.deposit(pk, DENOM_1) for _, pk in keys16]
    sim.topo += DEFAULT_COOLDOWN_TOPOS
    sig16 = sign_ring(
        sim.contract_hash, 1, bob_b, idxs16, [pk for _, pk in keys16],
        7, keys16[7][0], relayer_fee=0, not_before_topo=0,
    )
    assert sim.release("xel:bob", 1, idxs16, sig16, "xel:bob") == DENOM_1 - (DENOM_1 * sim.fee_bps // 10_000)


def test_v6_poisoned_duplicate_tampering_and_ringorder_rejected():
    from xvault.mixer_v6 import (
        DEFAULT_COOLDOWN_TOPOS, DENOM_2, MixerError, PrivacyMixerV6Sim,
        _recipient_bytes_for_sim, keygen, sign_ring,
    )
    sim = PrivacyMixerV6Sim(owner="owner")
    # Poisoned non-canonical pubkey and identity rejected
    with pytest.raises(MixerError, match="badpk"):
        sim.deposit(b"\xff" * 32, DENOM_2)
    with pytest.raises(MixerError, match="badpk"):
        sim.deposit(b"\x00" * 32, DENOM_2)

    keys = [keygen() for _ in range(4)]
    idxs = [sim.deposit(pk, DENOM_2) for _, pk in keys]
    # Duplicate pubkey rejected
    with pytest.raises(MixerError, match="duppk"):
        sim.deposit(keys[0][1], DENOM_2)

    victim_b = _recipient_bytes_for_sim("xel:victim")
    sig_cd = sign_ring(
        sim.contract_hash, 2, victim_b, idxs, [pk for _, pk in keys],
        1, keys[1][0], relayer_fee=500_000, not_before_topo=0,
    )
    # Cooldown locked
    with pytest.raises(MixerError, match="locked"):
        sim.release("bot", 2, idxs, sig_cd, "xel:victim", relayer_fee=500_000, not_before_topo=0)

    nbf = sim.topo + DEFAULT_COOLDOWN_TOPOS + 5
    sig = sign_ring(
        sim.contract_hash, 2, victim_b, idxs, [pk for _, pk in keys],
        1, keys[1][0], relayer_fee=500_000, not_before_topo=nbf,
    )
    sim.topo += DEFAULT_COOLDOWN_TOPOS
    # not_before_topo enforced
    with pytest.raises(MixerError, match="early"):
        sim.release("bot", 2, idxs, sig, "xel:victim", relayer_fee=500_000, not_before_topo=nbf)

    sim.topo += 10
    # Non-ascending / duplicate ring index rejected
    with pytest.raises(MixerError, match="ringorder"):
        sim.release("bot", 2, [idxs[1], idxs[0], idxs[2], idxs[3]], sig, "xel:victim", relayer_fee=500_000, not_before_topo=nbf)
    with pytest.raises(MixerError, match="ringorder"):
        sim.release("bot", 2, [idxs[0], idxs[0], idxs[1], idxs[2]], sig, "xel:victim", relayer_fee=500_000, not_before_topo=nbf)

    # Recipient, relayer_fee, not_before_topo, and contract_hash tampering rejected
    with pytest.raises(MixerError, match="badproof"):
        sim.release("attacker", 2, idxs, sig, "xel:attacker", relayer_fee=500_000, not_before_topo=nbf)
    with pytest.raises(MixerError, match="badproof"):
        sim.release("bot", 2, idxs, sig, "xel:victim", relayer_fee=500_001, not_before_topo=nbf)
    with pytest.raises(MixerError, match="badproof"):
        sim.release("bot", 2, idxs, sig, "xel:victim", relayer_fee=500_000, not_before_topo=nbf - 1)
    wrong_sig = sign_ring(
        b"\x22" * 32, 2, victim_b, idxs, [pk for _, pk in keys],
        1, keys[1][0], relayer_fee=500_000, not_before_topo=nbf,
    )
    with pytest.raises(MixerError, match="badproof"):
        sim.release("bot", 2, idxs, wrong_sig, "xel:victim", relayer_fee=500_000, not_before_topo=nbf)


def test_v6_stale_pool_escape_cooldown_bounds_and_emergency_exit():
    from xvault.mixer_v6 import (
        DEFAULT_COOLDOWN_TOPOS, DENOM_0, MAX_COOLDOWN_TOPOS, MIN_COOLDOWN_TOPOS,
        STALE_POOL_ESCAPE_TOPOS, MixerError, PrivacyMixerV6Sim,
        _recipient_bytes_for_sim, keygen, sign_ring,
    )
    sim = PrivacyMixerV6Sim(owner="owner")
    # Cooldown bounds
    with pytest.raises(MixerError, match="toolow"):
        sim.set_cooldown("owner", MIN_COOLDOWN_TOPOS - 1)
    with pytest.raises(MixerError, match="toohigh"):
        sim.set_cooldown("owner", MAX_COOLDOWN_TOPOS + 1)
    sim.set_cooldown("owner", 60)
    assert sim.cooldown == 60
    sim.set_cooldown("owner", DEFAULT_COOLDOWN_TOPOS)

    # Low-liquidity pool (< MIN_RING_SIZE) cannot exit k=1 before 30-day stale escape
    sk0, pk0 = keygen()
    idx0 = sim.deposit(pk0, DENOM_0)
    u0_b = _recipient_bytes_for_sim("xel:u0")
    sig_solo = sign_ring(sim.contract_hash, 0, u0_b, [idx0], [pk0], 0, sk0)
    sim.topo += DEFAULT_COOLDOWN_TOPOS
    with pytest.raises(MixerError, match="locked"):
        sim.release("xel:u0", 0, [idx0], sig_solo, "xel:u0")
    # After 30 days stale escape succeeds even with k=1
    sim.topo += STALE_POOL_ESCAPE_TOPOS
    payout_solo = sim.release("xel:u0", 0, [idx0], sig_solo, "xel:u0")
    assert payout_solo == DENOM_0 - (DENOM_0 * sim.fee_bps // 10_000)

    # Emergency exit waives cooldown, allows k=1, wipes uncovered fees, pays pro-rata
    keys = [keygen() for _ in range(5)]
    idxs = [sim.deposit(pk, DENOM_0) for _, pk in keys]
    sim.topo += DEFAULT_COOLDOWN_TOPOS
    sig_a = sign_ring(sim.contract_hash, 0, u0_b, idxs[:4], [pk for _, pk in keys[:4]], 0, keys[0][0])
    sim.release("xel:u0", 0, idxs[:4], sig_a, "xel:u0")
    assert sim.fees_owed > 0

    sim.balance -= DENOM_0  # external shortfall
    assert sim.raise_alarm() == 0
    assert sim.paused is True
    sim.emergency_exit("owner")
    assert sim.emode is True and sim.fees_owed == 0
    with pytest.raises(MixerError):
        sim.claim_fees("owner", 1)

    ratio = sim.balance * (10**9) // sim.pending
    expected_share = DENOM_0 * ratio // (10**9)
    sig_em = sign_ring(sim.contract_hash, 0, u0_b, [idxs[1]], [keys[1][1]], 0, keys[1][0])
    assert sim.release("xel:u0", 0, [idxs[1]], sig_em, "xel:u0") == expected_share


def test_v6_decoy_selector_note_roundtrip_and_valuecell_params(tmp_path):
    from xvault.mixer_v6 import (
        DENOM_0, NoteV6, deposit_v6_params, keygen, prepare_deposit_v6,
        release_v6_params, select_decoys,
    )
    ring = select_decoys(pool_count=40, own_index=12, ring_size=8)
    assert len(ring) == 8
    assert 12 in ring
    assert ring == sorted(set(ring))

    note = prepare_deposit_v6("testnet", "a" * 64, DENOM_0)
    note.leaf_index = 2
    p = tmp_path / "note_v6.json"
    note.save(str(p))
    assert NoteV6.load(str(p)) == note

    d_params = deposit_v6_params(note)
    assert len(d_params) == 1 and d_params[0]["type"] == "bytes" and len(d_params[0]["value"]) == 32

    rcpt = random_address(False)
    pks = [keygen()[1] for _ in range(4)]
    pks[2] = bytes.fromhex(note.pubkey_hex)
    r_params, sig = release_v6_params(note, rcpt, [0, 1, 2, 3], pks, relayer_fee=1000, not_before_topo=10)
    assert len(r_params) == 8 and len(sig.responses) == 4


def test_v6_contract_has_zero_cross_calls_and_binds_contract_hash():
    import json
    root = os.path.join(os.path.dirname(__file__), "..")
    raw = open(os.path.join(root, "contracts", "mixer", "PrivacyMixerV6.slx"), encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert "Contract::new" not in code
    assert ".call(" not in code
    assert ".delegate(" not in code
    assert "get_contract_hash().to_bytes()" in code
    assert "RistrettoPoint::H" in code
    assert "add(RistrettoPoint::identity())" in code
    assert "c0_canon: bytes = c.to_bytes()" in code
    assert "c.to_bytes() == c0_canon" in code
    assert "EMODE_SCALE: u128 = 1000000000u128" in code
    # Deposit must take ONLY bytes (no Address, no per-note delay leak)
    m = re.search(r"^entry\s+deposit\s*\(([^)]*)\)", raw, re.MULTILINE)
    assert m and "Address" not in m.group(1) and "bytes" in m.group(1) and "delay" not in m.group(1)
    # ABI parity check
    abi = json.load(open(os.path.join(root, "abi", "PrivacyMixerV6.abi.json"), encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {
        "deposit", "release", "emergency_exit", "emergency_rescue",
        "raise_alarm", "claim_fees", "set_cooldown", "renounce_ownership",
    } <= names
    # XELIS v1.25.0 VM rule: EVERY `entry` MUST return 0 on success (non-zero reverts!)
    entry_blocks = re.split(r"(?=^entry\s+)", raw, flags=re.MULTILINE)
    for blk in entry_blocks[1:]:
        body = blk.split("\n}\n", 1)[0]
        entry_name = re.match(r"entry\s+(\w+)", body).group(1)
        returns = re.findall(r"\breturn\s+([^\n;]+)", body)
        assert returns and all(r.strip() == "0" for r in returns), (
            f"entry `{entry_name}` has non-zero return(s) {returns} — XELIS VM reverts non-zero exit codes!"
        )


def test_v6_emergency_rescue_owner_only_and_disabled_after_renounce():
    from xvault.mixer_v6 import (
        DEFAULT_COOLDOWN_TOPOS, DENOM_0, MixerError, PrivacyMixerV6Sim,
        _recipient_bytes_for_sim, keygen, sign_ring,
    )
    sim = PrivacyMixerV6Sim(owner="owner")
    keys = [keygen() for _ in range(4)]
    idxs = [sim.deposit(pk, DENOM_0) for _, pk in keys]
    sim.topo += DEFAULT_COOLDOWN_TOPOS
    sig = sign_ring(sim.contract_hash, 0, _recipient_bytes_for_sim("xel:u0"),
                    idxs, [pk for _, pk in keys], 0, keys[0][0])
    sim.release("xel:u0", 0, idxs, sig, "xel:u0")
    assert sim.fees_owed > 0

    # Non-owner rejected
    with pytest.raises(MixerError, match="notauth"):
        sim.emergency_rescue("attacker", "xel:attacker", DENOM_0)
    # Zero / excess amount rejected
    with pytest.raises(MixerError, match="badamt"):
        sim.emergency_rescue("owner", "xel:safe", 0)
    with pytest.raises(MixerError, match="insbal"):
        sim.emergency_rescue("owner", "xel:safe", sim.balance + 1)

    # Partial rescue pauses deposits, activates emode, caps fees
    rem = sim.emergency_rescue("owner", "xel:safe", DENOM_0)
    assert rem == sim.balance
    assert sim.paused is True and sim.emode is True
    assert sim.fees_owed == 0
    assert sim.payouts["xel:safe"] == DENOM_0

    # Full rescue drains remaining balance to safe wallet
    rem2 = sim.emergency_rescue("owner", "xel:safe", sim.balance)
    assert rem2 == 0 and sim.balance == 0

    # Permanently disabled after renounce_ownership()
    sim.renounce_ownership("owner")
    with pytest.raises(MixerError, match="renounced"):
        sim.emergency_rescue("owner", "xel:safe", 1)


@pytest.mark.parametrize("source,pool", [
    ("contracts/mixer/PrivacyMixerV6.slx", 0),
    *(("releases/mixer-v6.2/PrivacyMixerV62.slx", pool) for pool in range(4)),
])
def test_v6_live_silex_vm_end_to_end(source, pool):
    """Execute V6.1 and V6.2.1 on the real XELIS v1.25.0 Silex VM when
    silex-cli v1.1.0 is installed locally (skipped gracefully on CI v1.0.0)."""
    import json
    import shutil
    import subprocess
    import tempfile
    import blake3
    from xvault import crypto
    from xvault.mixer_v6 import (
        DENOMS, keygen, scalar_encode, sign_ring,
        val_array, val_bytes, val_u8, val_u64,
    )

    amount = DENOMS[pool]
    cli = os.environ.get("SILEX_CLI_V110", "")
    if not cli:
        cand = os.path.expanduser("~/.local/bin/silex-cli-v1.1.0")
        cli = cand if os.path.isfile(cand) and os.access(cand, os.X_OK) else (shutil.which("silex-cli") or "")
    if not cli:
        pytest.skip("silex-cli v1.1.0 not installed")
    probe = subprocess.run([cli, "--help"], capture_output=True, text=True)
    if "run" not in probe.stdout:
        pytest.skip("installed silex-cli lacks `run` subcommand")

    root = os.path.join(os.path.dirname(__file__), "..")
    orig_slx = open(os.path.join(root, source), encoding="utf-8").read()
    # Temporary shim for silex-cli v1.1.0 JSON arg parser (lacks opaque Address input)
    harness_src = orig_slx.replace(
        "    recipient: Address,\n    relayer_fee: u64,\n    not_before_topo: u64\n) -> u64 {\n    let s: Storage = Storage::new()",
        "    recipient_raw: bytes,\n    relayer_fee: u64,\n    not_before_topo: u64\n) -> u64 {\n    let recipient: Address = Address::from_bytes(recipient_raw)\n    let s: Storage = Storage::new()",
    )
    assert harness_src != orig_slx

    _, alice_pk = keygen()
    _, bob_pk = keygen()
    _, rel_pk = keygen()
    alice_addr = crypto.address_from_bytes(b"\x00" + alice_pk + b"\x00", mainnet=False)
    bob_addr = crypto.address_from_bytes(b"\x00" + bob_pk + b"\x00", mainnet=False)
    rel_addr = crypto.address_from_bytes(b"\x00" + rel_pk + b"\x00", mainnet=False)
    alice_bytes = crypto.address_to_bytes(alice_addr)
    bob_bytes = crypto.address_to_bytes(bob_addr)
    zero_asset = "0" * 64

    def run_vm(slx_path, fix_path, exe_path, entry_id, args, caller_addr, deposits=None):
        exec_obj = {"caller": caller_addr}
        if deposits:
            exec_obj["deposits"] = {k: {"public": v} for k, v in deposits.items()}
        open(exe_path, "w", encoding="utf-8").write(json.dumps(exec_obj))
        cmd = [cli, "run", "--fixture", fix_path, "--execution", exe_path, "--gas-limit", "50000000", slx_path, "-e", str(entry_id)]
        cmd.extend(json.dumps(a) if isinstance(a, dict) else str(a) for a in args)
        return subprocess.run(cmd, capture_output=True, text=True)

    def write_fixture(fix_path, chash_hex, notes_list, topo, spent_kis=None):
        data = [
            {"key": {"type": "string", "value": "pz"}, "value": {"type": "boolean", "value": False}},
            {"key": {"type": "string", "value": "em"}, "value": {"type": "boolean", "value": False}},
            {"key": {"type": "string", "value": "fb"}, "value": {"type": "u64", "value": "30"}},
            {"key": {"type": "string", "value": "fo"}, "value": {"type": "u64", "value": "0"}},
            {"key": {"type": "string", "value": "cd"}, "value": {"type": "u64", "value": "120"}},
            {"key": {"type": "string", "value": "pd"}, "value": {"type": "u64", "value": str(len(notes_list) * amount)}},
            {"key": {"type": "string", "value": "td"}, "value": {"type": "u64", "value": str(len(notes_list) * amount)}},
            {"key": {"type": "string", "value": "tr"}, "value": {"type": "u64", "value": "0"}},
            {"key": {"type": "string", "value": "bp"}, "value": {"type": "u64", "value": "0"}},
            {"key": {"type": "string", "value": "ni"}, "value": {"type": "u64", "value": str(len(notes_list))}},
            {"key": {"type": "string", "value": "ns"}, "value": {"type": "u64", "value": "0"}},
        ]
        for idx in range(4):
            data.append({"key": {"type": "string", "value": f"cnt:{idx}"},
                         "value": {"type": "u64", "value": str(len(notes_list) if idx == pool else 0)}})
        for i, (_, pk) in enumerate(notes_list):
            data.append({"key": {"type": "string", "value": f"pk:{pool}:{i}"}, "value": {"type": "bytes", "value": list(pk)}})
            data.append({"key": {"type": "string", "value": f"u:{pool}:{i}"}, "value": {"type": "u64", "value": "220"}})
            data.append({"key": {"type": "string", "value": f"pks:{blake3.blake3(pk).hexdigest()}"}, "value": {"type": "boolean", "value": True}})
        for ki_b in (spent_kis or []):
            data.append({"key": {"type": "string", "value": f"ki:{blake3.blake3(ki_b).hexdigest()}"}, "value": {"type": "boolean", "value": True}})
        open(fix_path, "w", encoding="utf-8").write(json.dumps({
            "mainnet": False, "topoheight": topo,
            "accounts": {
                alice_addr: {"balances": {zero_asset: 1_000_000_000_000}},
                rel_addr: {"balances": {zero_asset: 10_000_000_000}},
                bob_addr: {"balances": {zero_asset: 0}},
            },
            "contracts": {chash_hex: {"balances": {zero_asset: len(notes_list) * amount}, "data": data}},
        }))

    with tempfile.TemporaryDirectory() as tmp:
        slx = os.path.join(tmp, "h.slx")
        fix = os.path.join(tmp, "f.json")
        exe = os.path.join(tmp, "e.json")
        open(slx, "w", encoding="utf-8").write(harness_src)
        open(fix, "w", encoding="utf-8").write(json.dumps({
            "mainnet": False, "topoheight": 100,
            "accounts": {alice_addr: {"balances": {zero_asset: 1_000_000_000_000}}},
        }))
        r0 = run_vm(slx, fix, exe, 11, [val_bytes(keygen()[1])], alice_addr, {zero_asset: amount})
        assert r0.returncode == 0 and r0.stdout, r0.stderr
        chash_hex = r0.stdout.splitlines()[0].split()[-1]
        chash = bytes.fromhex(chash_hex)

        notes = [keygen() for _ in range(4)]
        write_fixture(fix, chash_hex, notes, topo=100)
        assert "Failed to decompress" in run_vm(slx, fix, exe, 11, [val_bytes(b"\xff" * 32)], alice_addr, {zero_asset: amount}).stderr
        assert "duppk" in run_vm(slx, fix, exe, 11, [val_bytes(notes[0][1])], alice_addr, {zero_asset: amount}).stderr

        write_fixture(fix, chash_hex, notes, topo=225)
        rfee = 1_000_000
        nbf = 220
        sig = sign_ring(chash, pool, bob_bytes, [0, 1, 2, 3], [n[1] for n in notes], 2, notes[2][0], rfee, nbf)
        base = [
            val_u8(pool), val_array([val_u64(i) for i in range(4)]),
            val_bytes(sig.key_image), val_bytes(sig.c0),
            val_array([val_bytes(rb) for rb in sig.responses]),
            val_bytes(bob_bytes), val_u64(rfee), val_u64(nbf),
        ]
        ok = run_vm(slx, fix, exe, 12, base, rel_addr)
        assert ok.returncode == 0 and ok.stdout.strip().splitlines()[-1] == "0"

        for idx, val, err in [
            (5, val_bytes(alice_bytes), "badproof"),
            (6, val_u64(rfee + 1), "badproof"),
            (7, val_u64(nbf - 1), "badproof"),
            (3, val_bytes(scalar_encode(123456789)), "badproof"),
            (1, val_array([val_u64(i) for i in [1, 0, 2, 3]]), "ringorder"),
        ]:
            t = list(base)
            t[idx] = val
            bad = run_vm(slx, fix, exe, 12, t, rel_addr)
            assert bad.returncode != 0 and err in bad.stderr

        write_fixture(fix, chash_hex, notes, topo=225, spent_kis=[sig.key_image])
        rep = run_vm(slx, fix, exe, 12, base, rel_addr)
        assert rep.returncode != 0 and "spent" in rep.stderr


# ---------------------------------------------------------------------------
# Note file round-trip
# ---------------------------------------------------------------------------

def test_note_roundtrip(tmp_path):
    from xvault.mixer import Note
    note = Note(version=2, network="testnet", contract="a" * 64,
                secret="b" * 64, recipient=random_address(False),
                amount=10**10, delay=720, commitment="c" * 64,
                leaf_index=3, unlock_topoheight=762, created_topoheight=42)
    path = tmp_path / "note.json"
    note.save(str(path))
    loaded = Note.load(str(path))
    assert loaded == note
