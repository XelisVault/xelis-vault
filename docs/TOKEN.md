# VLTAsset v1

> `contracts/token/VLTAsset.slx` · v1.2.0 · Internally audited, machine-checked in CI, no external audit yet.

Native fixed-supply `VLT` token issuer, immutable genesis distributor, and
cliff/linear vesting vault for XELIS `ContractVersion::V1` (mainnet `v1.25.0`
and testnet `v1.26.0`).

## Security Invariants

- **Fixed 10,000,000 VLT cap** (`8` decimals = `1_000_000_000_000_000` atomic units) enforced at the XELIS protocol level via `MaxSupplyMode::Fixed`. Zero `mint` entry exists anywhere.
- **Sealed genesis distribution**: `create_vesting`, `release_genesis_contract`, and `release_genesis_address` are strictly bootstrap-only and permanently disabled once `finalize_genesis()` executes (`allocated == TOTAL_SUPPLY`).
- **Cliff & linear vesting**: beneficiaries pull vested tokens via `claim_vested(vid)` (`MAX_VESTING_TOPOS = 31_536_000`).
- **Fair revocation**: `gov_revoke_vesting(treasury_contract, vid)` halts future accrual only; already-vested tokens remain claimable by the beneficiary, while unvested tokens route to the treasury contract or burn.
- **Governance auth lock & migration**: once `lock_governance()` executes, `gov_revoke_vesting` and `gov_set_governance` strictly require `get_contract_caller() == GOV_KEY`. Governance can migrate `GOV_KEY` to a successor `Governance` contract via timelocked proposal (`ACT_HASH`).
- **XVM rules**: all `entry` functions return `0` (`R12`) and emit `fire_rpc_event`.

## Chunk Table (`0..20`, CI-checked)

| ID | Name | Kind |
|---:|---|---|
| 0 | `constructor` | hook |
| 1–5 | `only_bootstrap`, `only_gov`, `checked_add`, `vest_key`, `compute_vested` | private fn |
| 6 | `init_vlt(asset_id)` | entry |
| 7 | `set_governance(gov)` | entry |
| 8 | `lock_governance()` | entry |
| 9 | `create_vesting(beneficiary, amount, cliff_topos, duration_topos, revocable)` | entry |
| 10 | `release_genesis_contract(dest_contract, amount)` | entry |
| 11 | `release_genesis_address(dest, amount)` | entry |
| 12 | `finalize_genesis()` | entry |
| 13 | `claim_vested(vid)` | entry |
| 14 | `gov_revoke_vesting(treasury_contract, vid)` | pub fn (gov-locked) |
| 15–19 | `get_vlt_asset`, `get_vesting`, `get_claimable`, `get_stats`, `get_version` | read-only views |
| 20 | `gov_set_governance(new_gov)` | pub fn (gov-locked, `ACT_HASH`) |

## XVLTConverter v1.0.0 (`contracts/token/XVLTConverter.slx`)

Time-bounded, pro-rata `XVLT -> VLT` burn-to-claim converter funded from `VLTAsset` genesis (Option A: `180,000 VLT` = `1.8%` of fixed supply, 2-week deposit window = `241,920` topos, 90-day claim window = `1,555,200` topos):

- Deposited `XVLT` is burned permanently via `burn(dep, xvlt_asset)`.
- Payout after `end_topo`: `user_xvlt * pool_vlt / max(total_xvlt_burned, min_denom_xvlt)` (capped by contract `VLT` balance).
- `claim()` is ungated by `PAUSED_KEY`; `set_blocked(addr, bool)` excludes known exploit wallets prior to `lock_governance()`.
- Unclaimed `VLT` can only be swept to a contract or burned via `gov_sweep_unclaimed` strictly after `claim_deadline`.

