# PrivacyMixerAsset v1.0.0 (`xUSD` & Confidential Asset Privacy Pools)

> `contracts/mixer/PrivacyMixerAsset.slx` · v1.0.0 · Self-contained (0 inter-contract calls) · No external audit yet.

`PrivacyMixerAsset` extends the audited `PrivacyMixer V6.2.1` Ristretto255 fixed-base DLEQ linkable ring signature design to any native XELIS confidential asset — configured primarily for **`xUSD`** fixed privacy pools while leaving the live mainnet `PrivacyMixerV6.slx` / `PrivacyMixerV62.slx` untouched.

## Recommended `xUSD` Pool Configuration (8 decimals)

| Pool Index | Denomination | Atomic Units (`u64`) |
|---:|---:|---:|
| `0` | `10 xUSD` | `1_000_000_000` |
| `1` | `100 xUSD` | `10_000_000_000` |
| `2` | `1,000 xUSD` | `100_000_000_000` |
| `3` | `10,000 xUSD` | `1_000_000_000_000` |

Recommended `max_relayer_fee = 200_000_000` (`2 xUSD`).

## Security Properties

1. **Zero Inter-Contract Calls** — Verified by `scripts/verify_chunk_ids.py` (mixer invariant holds: no `Contract::new`, `.call`, or `.delegate`).
2. **Write-Once Asset Binding** — `init_asset(asset, d0, d1, d2, d3, max_relayer_fee)` locks the asset hash, strictly increasing denominations, and max relayer fee permanently before the first deposit.
3. **Cross-Asset Domain Separation** — Merlin v3 transcripts (`b"XVMIX_ASSET:RING:V1"` and `b"XVMIX_ASSET:STEP:V1"`) bind `contract_hash`, **`asset_hash`**, `denom_idx`, `recipient`, `relayer_fee`, `not_before_topo`, `key_image`, and sorted ring `(idx, pk)`. A proof generated for one asset pool can never replay on another.
4. **Canonical Point & Scalar Validation** — Deposits force full Ristretto255 decompression and block duplicate public keys. Releases snapshot canonical `c0_canon` bytes prior to the verification loop to prevent VM scalar aliasing.
5. **No Admin Rug Switch** — No `emergency_rescue` withdrawal exists. `pause()` blocks new deposits only; `emergency_exit()` enables irreversible pro-rata redemption (depositors first); `claim_fees()` is double-capped by `min(FEES_OWED_KEY, balance - pending)`.
6. **Stale-Pool Escape Hatch** — Ring size bounds are `k in [4, 32]`; if a pool has fewer than `4` deposits, notes can exit after `unlock + STALE_POOL_ESCAPE_TOPOS` (`17,280` topos).
