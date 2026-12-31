# PegStabilityModule (PSM) v1.1.0

> `contracts/psm/PegStabilityModule.slx` · v1.1.0 · Internally verified in CI + Rust XVM integration suite; no external audit yet.

The **PegStabilityModule (PSM)** provides a tightly bounded, censorship-resistant 1:1 peg corridor for `xUSD` backed by governance-whitelisted decentralized 8-decimal stablecoin reserves (e.g., bridged `DAI` or `LUSD`).

## Architecture & Invariants

1. **Strict 1:1 Reserve Backing** — Every `xUSD` unit minted through `PegStabilityModule` corresponds to an exact 1:1 reserve deposit held inside the contract (`a:<hex>:bk`). Fees (`fee_in_bps` / `fee_out_bps`, default `0.10%`, hard cap `5.00%`) remain in `xUSD` and leave solely via permissionless `flush_fees()` to `FeeRouter`.
2. **Dual Hard Debt Ceilings** — Minting enforces BOTH:
   - Per-asset reserve ceiling `a:<hex>:cl` inside `PegStabilityModule`.
   - Global PSM ceiling `PSM_CEILING_KEY` (`pmc`) inside `VaultEngine v5.3.0`.
   External reserve risk can never compromise the solvency of XEL-backed CDPs.
3. **Ungated 1:1 Exit** — `swap_xusd_for_reserve(asset)` has NO pause gate and works even if the asset is disabled for new mints or `VaultEngine` is paused or in Global Settlement (`VaultEngine.psm_burn` chunk `71` is ungated).
4. **Global Settlement Isolation** — `VaultEngine.gov_trigger_shutdown` subtracts `PSM_MINTED_KEY` (`pmm`) from live `xUSD` supply when computing `sh_supply`. `claim_shutdown_xusd` caps burns at `sh_supply` and refunds excess `xUSD`, preserving 1:1 PSM redemption rights during emergency shutdown.
5. **Zero Admin Rug Switch** — No owner/governance withdrawal function exists for reserve assets. Only `XEL` and `xUSD` themselves are forbidden from being whitelisted as reserve assets.
6. **Governance `ACT_*` Compatibility** — All `gov_*` methods match existing `Governance v3.1.0` action shapes without modifying `Governance.slx`:
   - `VaultEngine.gov_set_psm(psm: Hash, ceiling: u64)` → `ACT_HASH_U64`
   - `VaultEngine.gov_transfer_xusd_ownership(new_engine: Hash)` → `ACT_HASH`
   - `VaultEngine.gov_set_governance(new_gov: Hash)` → `ACT_HASH`
   - `PegStabilityModule.gov_configure_asset(asset: Hash, ceiling: u64, enabled: bool)` → `ACT_HASH_U64_BOOL`
   - `PegStabilityModule.gov_set_fees(fee_in_bps: u64, fee_out_bps: u64)` → `ACT_TWO_U64`
   - `PegStabilityModule.gov_set_paused(paused: bool)` → `ACT_BOOL`
   - `PegStabilityModule.gov_set_fee_router(router: Hash)` → `ACT_HASH`
   - `PegStabilityModule.gov_set_vault_engine(vault: Hash)` → `ACT_HASH` (chunk `23`, migrates PSM to a successor `VaultEngine` while keeping `xUSD` immutable)
   - `PegStabilityModule.gov_set_governance(new_gov: Hash)` → `ACT_HASH` (chunk `24`)

## Cross-Contract Chunk Pins

| Caller | Target | Chunk | Purpose |
|---|---|---|---|
| `PegStabilityModule` | `VaultEngine.psm_mint(amount)` | `70u16` | Mint 1:1 `xUSD` to PSM under global ceiling |
| `PegStabilityModule` | `VaultEngine.psm_burn(amount)` | `71u16` | Burn returned `xUSD` (ungated exit) |

Both pins are CI-verified by `scripts/verify_core_parity.py`.

## Dual-Track User Access

- **Everyday Stablecoin Users:** acquire or exit `xUSD` in one click via `LaunchDEX v2` (`create_pool_open` for `XEL / xUSD`) or `PegStabilityModule v1.1.0` (1:1 reserve swap, zero LTV or liquidation management).
- **XEL Holders / Borrowers:** open overcollateralized CDPs in `VaultEngine v5.3.0` (`200% MCR`, `150% LCR`, `220% Recovery Mode`).
