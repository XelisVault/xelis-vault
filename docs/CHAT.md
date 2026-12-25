# VaultChat v2

> `contracts/chat/VaultChat.slx` · v2.0.0 · `sdk/xvault/xvault/chat.py` · Internally audited, machine-checked in CI, no external audit yet.

Minimal, zero-custody identity registry and sealed dead-drop mailbox for E2EE
messaging on XELIS v1.25.0.

## On-Chain Contract (`VaultChat.slx`)

- **Zero custody** — holds no user funds, no `transfer()`, no `fulfill_payment_request` drain, no farmable emission pool.
- **Native wallet authentication** — `register_identity` and `rotate_prekey` verify `wallet_sig.verify(payload, caller.to_point())` over a domain-separated payload binding `get_contract_hash()`, `caller`, `identity_pk`, `signed_prekey`, and `version`.
- **Opaque sealed mailbox** — `post_sealed(mailbox_id, ciphertext, ttl_topos)` stores only bounded ciphertext (4 KB max, 64-slot ring buffer, bounded TTL) with zero sender or recipient addresses on-chain.

## Off-Chain SDK (`sdk/xvault/xvault/chat.py`)

- **X3DH** handshake with Ed25519-signed X25519 prekeys and single-use one-time prekeys.
- **Double Ratchet** using HKDF-SHA256 root ratchet, HMAC-SHA256 chain ratchet, and ChaCha20-Poly1305 AEAD (Forward Secrecy + Post-Compromise Security + bounded out-of-order skip cache).
- **Sealed Sender** envelopes hiding sender identity from relays and chain observers.
- **Derived mailbox IDs:** `blake3("XVCHAT2:BOX:" || shared_secret || epoch)`.
- **AEAD group key rotation** via ephemeral X25519 + HKDF-SHA256 + ChaCha20-Poly1305.
- **Hard failure policy:** raises `ImportError` if `cryptography` is missing — zero XOR fallback.
