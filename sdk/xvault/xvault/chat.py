"""
xvault.chat — VaultChat v2 off-chain end-to-end encryption SDK.

Implements:
  * X3DH (Extended Triple Diffie-Hellman) initial key agreement with
    Ed25519-signed X25519 prekeys.
  * Double Ratchet (HKDF-SHA256 root ratchet + HMAC-SHA256 symmetric chain
    ratchet + ChaCha20-Poly1305 AEAD) with bounded out-of-order key cache,
    Forward Secrecy, and Post-Compromise Security.
  * Sealed Sender envelopes (ephemeral X25519 + HKDF-SHA256 +
    ChaCha20-Poly1305) — hides sender identity from relays and on-chain
    observers.
  * Opaque derived mailbox IDs: blake3("XVCHAT2:BOX:" || shared_secret || epoch).
  * AEAD group key rotation (`re_encrypt_group_key` / `decrypt_group_key`).

SECURITY POLICY:
  * NO XOR fallback. If `cryptography` is not installed, importing this
    module raises ImportError immediately.
  * NO static X25519 long-term encryption keys for message bodies.
  * NO wallet private key derivation — wallets authenticate their chat
    identity on-chain via XSWD `Signature::verify(payload, caller.to_point())`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import struct
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

try:
    from cryptography.exceptions import InvalidSignature, InvalidTag
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError as exc:  # pragma: no cover - hard fail by design
    raise ImportError(
        "xvault.chat requires the `cryptography` package; "
        "insecure fallback ciphers are intentionally forbidden."
    ) from exc

try:
    import blake3
except ImportError as exc:  # pragma: no cover
    raise ImportError("xvault.chat requires the `blake3` package.") from exc

X3DH_INFO = b"XVCHAT2:X3DH:V1"
RK_INFO = b"XVCHAT2:DR:RK:V1"
NONCE_INFO = b"XVCHAT2:NONCE:V1"
SEAL_INFO = b"XVCHAT2:SEAL:V1"
GROUP_INFO = b"XVCHAT2:GROUP:V1"
MAILBOX_PREFIX = b"XVCHAT2:BOX:"

MAX_SKIP = 100
_ZERO_SALT = b"\x00" * 32
_F_PAD = b"\xff" * 32


def _raw_x25519_pub(pk: X25519PublicKey) -> bytes:
    return pk.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def _raw_x25519_priv(sk: X25519PrivateKey) -> bytes:
    return sk.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=salt,
        info=info,
    ).derive(ikm)


def _kdf_rk(rk: bytes, dh_out: bytes) -> Tuple[bytes, bytes]:
    derived = _hkdf_sha256(dh_out, rk, RK_INFO, 64)
    return derived[:32], derived[32:]


def _kdf_ck(ck: bytes) -> Tuple[bytes, bytes]:
    next_ck = hmac.new(ck, b"\x02", hashlib.sha256).digest()
    mk = hmac.new(ck, b"\x01", hashlib.sha256).digest()
    return next_ck, mk


def _derive_nonce(mk: bytes) -> bytes:
    return _hkdf_sha256(mk, _ZERO_SALT, NONCE_INFO, 12)


# ---------------------------------------------------------------------------
# Identity & Prekey Bundle (X3DH)
# ---------------------------------------------------------------------------

@dataclass
class PrekeyBundle:
    identity_x25519_pub: bytes
    identity_ed25519_pub: bytes
    signed_prekey_pub: bytes
    signed_prekey_sig: bytes
    one_time_prekey_pub: Optional[bytes] = None


class IdentityKeys:
    """Client-side X3DH identity + signed prekey + optional one-time prekey."""

    def __init__(self) -> None:
        self.ik_dh = X25519PrivateKey.generate()
        self.ik_sign = Ed25519PrivateKey.generate()
        self.spk = X25519PrivateKey.generate()
        self.spk_sig = self.ik_sign.sign(_raw_x25519_pub(self.spk.public_key()))
        self.opk: Optional[X25519PrivateKey] = X25519PrivateKey.generate()

    def public_bundle(self, include_opk: bool = True) -> PrekeyBundle:
        return PrekeyBundle(
            identity_x25519_pub=_raw_x25519_pub(self.ik_dh.public_key()),
            identity_ed25519_pub=self.ik_sign.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            ),
            signed_prekey_pub=_raw_x25519_pub(self.spk.public_key()),
            signed_prekey_sig=self.spk_sig,
            one_time_prekey_pub=(
                _raw_x25519_pub(self.opk.public_key())
                if (include_opk and self.opk is not None)
                else None
            ),
        )

    def rotate_signed_prekey(self) -> Tuple[bytes, bytes]:
        self.spk = X25519PrivateKey.generate()
        self.spk_sig = self.ik_sign.sign(_raw_x25519_pub(self.spk.public_key()))
        return _raw_x25519_pub(self.spk.public_key()), self.spk_sig


def verify_prekey_bundle(bundle: PrekeyBundle) -> None:
    ed_pub = Ed25519PublicKey.from_public_bytes(bundle.identity_ed25519_pub)
    try:
        ed_pub.verify(bundle.signed_prekey_sig, bundle.signed_prekey_pub)
    except InvalidSignature as exc:
        raise ValueError("invalid signed prekey signature") from exc


def x3dh_initiate(
    sender: IdentityKeys,
    recipient_bundle: PrekeyBundle,
) -> Tuple[bytes, bytes, bool]:
    """Perform X3DH initiator handshake.

    Returns (shared_secret, ephemeral_pub_bytes, used_opk).
    """
    verify_prekey_bundle(recipient_bundle)
    ek = X25519PrivateKey.generate()
    ik_b = X25519PublicKey.from_public_bytes(recipient_bundle.identity_x25519_pub)
    spk_b = X25519PublicKey.from_public_bytes(recipient_bundle.signed_prekey_pub)

    dh1 = sender.ik_dh.exchange(spk_b)
    dh2 = ek.exchange(ik_b)
    dh3 = ek.exchange(spk_b)
    ikm = _F_PAD + dh1 + dh2 + dh3
    used_opk = False
    if recipient_bundle.one_time_prekey_pub is not None:
        opk_b = X25519PublicKey.from_public_bytes(recipient_bundle.one_time_prekey_pub)
        ikm += ek.exchange(opk_b)
        used_opk = True

    sk = _hkdf_sha256(ikm, _ZERO_SALT, X3DH_INFO, 32)
    return sk, _raw_x25519_pub(ek.public_key()), used_opk


def x3dh_respond(
    recipient: IdentityKeys,
    sender_identity_x25519_pub: bytes,
    sender_ephemeral_pub: bytes,
    used_opk: bool,
) -> bytes:
    """Perform X3DH responder handshake and consume OPK if used."""
    ik_a = X25519PublicKey.from_public_bytes(sender_identity_x25519_pub)
    ek_a = X25519PublicKey.from_public_bytes(sender_ephemeral_pub)

    dh1 = recipient.spk.exchange(ik_a)
    dh2 = recipient.ik_dh.exchange(ek_a)
    dh3 = recipient.spk.exchange(ek_a)
    ikm = _F_PAD + dh1 + dh2 + dh3
    if used_opk:
        if recipient.opk is None:
            raise ValueError("one-time prekey already consumed or missing")
        ikm += recipient.opk.exchange(ek_a)
        recipient.opk = None  # single-use

    return _hkdf_sha256(ikm, _ZERO_SALT, X3DH_INFO, 32)


# ---------------------------------------------------------------------------
# Double Ratchet Session
# ---------------------------------------------------------------------------

@dataclass
class RatchetMessage:
    dh_pub: bytes
    pn: int
    n: int
    ciphertext: bytes

    def aad(self) -> bytes:
        return self.dh_pub + struct.pack(">II", self.pn, self.n)


@dataclass
class DoubleRatchetSession:
    rk: bytes
    dhs: X25519PrivateKey
    dhr: Optional[X25519PublicKey] = None
    cks: Optional[bytes] = None
    ckr: Optional[bytes] = None
    ns: int = 0
    nr: int = 0
    pn: int = 0
    mk_skipped: Dict[Tuple[bytes, int], bytes] = field(default_factory=dict)

    @classmethod
    def init_initiator(cls, shared_secret: bytes, responder_dh_pub: bytes) -> "DoubleRatchetSession":
        dhs = X25519PrivateKey.generate()
        dhr = X25519PublicKey.from_public_bytes(responder_dh_pub)
        rk, cks = _kdf_rk(shared_secret, dhs.exchange(dhr))
        return cls(rk=rk, dhs=dhs, dhr=dhr, cks=cks)

    @classmethod
    def init_responder(cls, shared_secret: bytes, responder_dh_priv: X25519PrivateKey) -> "DoubleRatchetSession":
        return cls(rk=shared_secret, dhs=responder_dh_priv)

    def _skip_message_keys(self, until: int) -> None:
        if self.ckr is None or self.dhr is None:
            return
        if self.nr + MAX_SKIP < until:
            raise ValueError("too many skipped messages")
        dhr_raw = _raw_x25519_pub(self.dhr)
        while self.nr < until:
            self.ckr, mk = _kdf_ck(self.ckr)
            self.mk_skipped[(dhr_raw, self.nr)] = mk
            self.nr += 1

    def _dh_ratchet(self, new_dhr_pub: bytes) -> None:
        self.pn = self.ns
        self.ns = 0
        self.nr = 0
        self.dhr = X25519PublicKey.from_public_bytes(new_dhr_pub)
        self.rk, self.ckr = _kdf_rk(self.rk, self.dhs.exchange(self.dhr))
        self.dhs = X25519PrivateKey.generate()
        self.rk, self.cks = _kdf_rk(self.rk, self.dhs.exchange(self.dhr))

    def encrypt(self, plaintext: bytes, associated_data: bytes = b"") -> RatchetMessage:
        if self.cks is None:
            raise ValueError("sending chain not initialized")
        self.cks, mk = _kdf_ck(self.cks)
        dh_pub = _raw_x25519_pub(self.dhs.public_key())
        n = self.ns
        self.ns += 1
        aad = dh_pub + struct.pack(">II", self.pn, n) + associated_data
        nonce = _derive_nonce(mk)
        ct = ChaCha20Poly1305(mk).encrypt(nonce, plaintext, aad)
        return RatchetMessage(dh_pub=dh_pub, pn=self.pn, n=n, ciphertext=ct)

    def decrypt(self, msg: RatchetMessage, associated_data: bytes = b"") -> bytes:
        aad = msg.aad() + associated_data

        # 1. Check skipped message keys (out-of-order delivery)
        skip_key = (msg.dh_pub, msg.n)
        if skip_key in self.mk_skipped:
            mk = self.mk_skipped.pop(skip_key)  # deleted immediately (forward secrecy)
            return ChaCha20Poly1305(mk).decrypt(_derive_nonce(mk), msg.ciphertext, aad)

        # 2. DH ratchet step if sender rotated their ratchet key
        cur_dhr_raw = _raw_x25519_pub(self.dhr) if self.dhr is not None else None
        if cur_dhr_raw != msg.dh_pub:
            self._skip_message_keys(msg.pn)
            self._dh_ratchet(msg.dh_pub)

        # 3. Advance receiving chain to msg.n
        self._skip_message_keys(msg.n)
        if self.ckr is None:
            raise ValueError("receiving chain not initialized")
        self.ckr, mk = _kdf_ck(self.ckr)
        self.nr += 1
        try:
            return ChaCha20Poly1305(mk).decrypt(_derive_nonce(mk), msg.ciphertext, aad)
        except InvalidTag as exc:
            raise ValueError("AEAD authentication failed (tampered message)") from exc


# ---------------------------------------------------------------------------
# Opaque Mailbox ID & Sealed Sender Envelope
# ---------------------------------------------------------------------------

def derive_mailbox_id(shared_secret: bytes, epoch: int) -> bytes:
    """Derive a 32-byte unlinkable mailbox ID for on-chain `post_sealed`."""
    if len(shared_secret) != 32:
        raise ValueError("shared_secret must be 32 bytes")
    if epoch < 0:
        raise ValueError("epoch must be non-negative")
    return blake3.blake3(MAILBOX_PREFIX + shared_secret + struct.pack(">Q", epoch)).digest()


def seal_sender(
    recipient_identity_pub: bytes,
    sender_id: str,
    ratchet_msg: RatchetMessage,
) -> bytes:
    """Wrap a RatchetMessage inside a Sealed Sender AEAD envelope.

    An observer sees only (32-byte ephemeral pubkey || ChaCha20-Poly1305 CT).
    """
    ephemeral = X25519PrivateKey.generate()
    eph_pub = _raw_x25519_pub(ephemeral.public_key())
    rcpt_pk = X25519PublicKey.from_public_bytes(recipient_identity_pub)
    dh = ephemeral.exchange(rcpt_pk)
    key = _hkdf_sha256(dh, _ZERO_SALT, SEAL_INFO + eph_pub + recipient_identity_pub, 32)
    payload = json.dumps(
        {
            "sender": sender_id,
            "dh_pub": ratchet_msg.dh_pub.hex(),
            "pn": ratchet_msg.pn,
            "n": ratchet_msg.n,
            "ct": ratchet_msg.ciphertext.hex(),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    ct = ChaCha20Poly1305(key).encrypt(_derive_nonce(key), payload, eph_pub)
    return eph_pub + ct


def unseal_sender(
    recipient_identity_priv: X25519PrivateKey,
    envelope: bytes,
) -> Tuple[str, RatchetMessage]:
    """Open a Sealed Sender envelope and return (sender_id, RatchetMessage)."""
    if len(envelope) <= 32 + 16:
        raise ValueError("envelope too short")
    eph_pub_raw = envelope[:32]
    ct = envelope[32:]
    rcpt_pub_raw = _raw_x25519_pub(recipient_identity_priv.public_key())
    eph_pk = X25519PublicKey.from_public_bytes(eph_pub_raw)
    dh = recipient_identity_priv.exchange(eph_pk)
    key = _hkdf_sha256(dh, _ZERO_SALT, SEAL_INFO + eph_pub_raw + rcpt_pub_raw, 32)
    try:
        raw = ChaCha20Poly1305(key).decrypt(_derive_nonce(key), ct, eph_pub_raw)
    except InvalidTag as exc:
        raise ValueError("sealed envelope authentication failed") from exc
    data = json.loads(raw.decode("utf-8"))
    return (
        data["sender"],
        RatchetMessage(
            dh_pub=bytes.fromhex(data["dh_pub"]),
            pn=int(data["pn"]),
            n=int(data["n"]),
            ciphertext=bytes.fromhex(data["ct"]),
        ),
    )


# ---------------------------------------------------------------------------
# AEAD Group Key Rotation
# ---------------------------------------------------------------------------

def re_encrypt_group_key(group_key: bytes, member_x25519_pub: bytes) -> bytes:
    """Encrypt a fresh 32-byte group key for one member using ephemeral X25519."""
    if len(group_key) != 32:
        raise ValueError("group_key must be 32 bytes")
    eph = X25519PrivateKey.generate()
    eph_pub = _raw_x25519_pub(eph.public_key())
    dh = eph.exchange(X25519PublicKey.from_public_bytes(member_x25519_pub))
    kek = _hkdf_sha256(dh, _ZERO_SALT, GROUP_INFO + eph_pub + member_x25519_pub, 32)
    ct = ChaCha20Poly1305(kek).encrypt(_derive_nonce(kek), group_key, eph_pub)
    return eph_pub + ct


def decrypt_group_key(envelope: bytes, member_x25519_priv: X25519PrivateKey) -> bytes:
    """Decrypt a rotated group key envelope."""
    if len(envelope) != 32 + 32 + 16:
        raise ValueError("invalid group key envelope length")
    eph_pub_raw = envelope[:32]
    ct = envelope[32:]
    member_pub_raw = _raw_x25519_pub(member_x25519_priv.public_key())
    dh = member_x25519_priv.exchange(X25519PublicKey.from_public_bytes(eph_pub_raw))
    kek = _hkdf_sha256(dh, _ZERO_SALT, GROUP_INFO + eph_pub_raw + member_pub_raw, 32)
    try:
        return ChaCha20Poly1305(kek).decrypt(_derive_nonce(kek), ct, eph_pub_raw)
    except InvalidTag as exc:
        raise ValueError("group key authentication failed") from exc
