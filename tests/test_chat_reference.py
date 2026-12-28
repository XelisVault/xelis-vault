"""Tests for VaultChat v2 contract invariants and xvault.chat E2EE SDK."""
from __future__ import annotations

import json
import os

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from xvault.chat import (
    DoubleRatchetSession,
    IdentityKeys,
    decrypt_group_key,
    derive_mailbox_id,
    re_encrypt_group_key,
    seal_sender,
    unseal_sender,
    x3dh_initiate,
    x3dh_respond,
)

ROOT = os.path.join(os.path.dirname(__file__), "..")
CONTRACT_PATH = os.path.join(ROOT, "contracts", "chat", "VaultChat.slx")
ABI_PATH = os.path.join(ROOT, "abi", "VaultChat.abi.json")


def _raw_pub(sk: X25519PrivateKey) -> bytes:
    return sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def test_x3dh_and_double_ratchet_roundtrip_and_out_of_order():
    alice_id = IdentityKeys()
    bob_id = IdentityKeys()
    bob_bundle = bob_id.public_bundle(include_opk=True)

    sk_a, ek_a, used_opk = x3dh_initiate(alice_id, bob_bundle)
    assert used_opk is True
    sk_b = x3dh_respond(bob_id, _raw_pub(alice_id.ik_dh), ek_a, used_opk)
    assert sk_a == sk_b
    # Single-use OPK is consumed
    assert bob_id.opk is None
    with pytest.raises(ValueError, match="consumed"):
        x3dh_respond(bob_id, _raw_pub(alice_id.ik_dh), ek_a, True)

    alice = DoubleRatchetSession.init_initiator(sk_a, bob_bundle.signed_prekey_pub)
    bob = DoubleRatchetSession.init_responder(sk_b, bob_id.spk)

    m0 = alice.encrypt(b"hello bob")
    m1 = alice.encrypt(b"second message")
    m2 = alice.encrypt(b"third message")

    # Out-of-order delivery: m2 arrives first, then m0, then m1
    assert bob.decrypt(m2) == b"third message"
    assert bob.decrypt(m0) == b"hello bob"
    assert bob.decrypt(m1) == b"second message"

    # Forward secrecy: skipped message key deleted after decryption (replay fails)
    with pytest.raises(Exception):
        bob.decrypt(m0)

    # Reply triggers DH ratchet step (post-compromise security)
    r0 = bob.encrypt(b"hi alice, ratchet turned")
    assert alice.decrypt(r0) == b"hi alice, ratchet turned"
    assert alice.dhr is not None


def test_tampered_ciphertext_and_sealed_sender_rejected():
    alice_id = IdentityKeys()
    bob_id = IdentityKeys()
    bob_bundle = bob_id.public_bundle(include_opk=False)
    sk_a, ek_a, used_opk = x3dh_initiate(alice_id, bob_bundle)
    sk_b = x3dh_respond(bob_id, _raw_pub(alice_id.ik_dh), ek_a, used_opk)

    alice = DoubleRatchetSession.init_initiator(sk_a, bob_bundle.signed_prekey_pub)
    bob = DoubleRatchetSession.init_responder(sk_b, bob_id.spk)

    msg = alice.encrypt(b"secret payload")
    # Seal sender hides alice's identity from observers
    env = seal_sender(bob_bundle.identity_x25519_pub, "xel:alice", msg)
    assert b"xel:alice" not in env

    sender, inner = unseal_sender(bob_id.ik_dh, env)
    assert sender == "xel:alice"
    assert bob.decrypt(inner) == b"secret payload"

    # Tampering envelope fails AEAD authentication
    bad_env = env[:-1] + bytes([env[-1] ^ 0xFF])
    with pytest.raises(ValueError, match="authentication"):
        unseal_sender(bob_id.ik_dh, bad_env)


def test_mailbox_id_and_group_key_rotation():
    ss = os.urandom(32)
    b0 = derive_mailbox_id(ss, 0)
    b1 = derive_mailbox_id(ss, 1)
    assert len(b0) == 32 and b0 != b1
    assert b0 == derive_mailbox_id(ss, 0)

    member = X25519PrivateKey.generate()
    intruder = X25519PrivateKey.generate()
    group_key = os.urandom(32)
    env = re_encrypt_group_key(group_key, _raw_pub(member))
    assert decrypt_group_key(env, member) == group_key
    with pytest.raises(ValueError, match="authentication"):
        decrypt_group_key(env, intruder)


def test_chat_contract_zero_custody_and_security_properties():
    raw = open(CONTRACT_PATH, encoding="utf-8").read()
    code = "\n".join(line.split("//")[0] for line in raw.splitlines())
    assert "fulfill_payment_request" not in code
    assert "stake_relayer_bond" not in code
    assert "execute_emergency_withdraw" not in code
    assert "wallet_sig.verify(payload, caller.to_point())" in code
    assert "get_contract_hash().to_bytes()" in code
    assert "transfer(" not in code  # zero custody!
    assert "get_deposit_for_asset" not in code  # zero custody!
    assert 'VERSION: string = "VaultChat v2.1.0"' in code
    assert "fire_rpc_event(" in code
    assert "emit_event(EV_SEALED_POSTED" in code
    assert "Hash::sha256(" in code
    assert "return next_ver" not in code
    assert "return slot" not in code
    abi = json.load(open(ABI_PATH, encoding="utf-8"))
    names = {e["name"] for e in abi["data"]}
    assert {
        "register_identity", "rotate_prekey", "revoke_identity", "post_sealed",
        "set_paused", "propose_admin", "accept_admin",
    } <= names
    for view in ("get_identity", "is_active", "get_mailbox_count", "get_sealed"):
        assert f"pub fn {view}(" in code
