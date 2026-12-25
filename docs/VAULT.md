# VaultEngine v4

> `contracts/vault/VaultEngine.slx` · v4.0.0 · Internally audited, machine-checked in CI, no external audit yet.

Single-contract CDP lending engine (`XEL -> xUSD`) using XELIS v1.25.0 native
primitives:

- **Native mintable `xUSD`** (`Asset::create(..., MaxSupplyMode::Mintable)` + `mint()` / `burn()`).
- **`ReadOnlyStorage` oracle** — reads `StakedOracle` v2 directly (checks circuit breaker and staleness).
- **`MemoryStorage` reentrancy guard** — transient execution lock with zero persistent storage gas.
- **Price-independent `BTreeStore` redemptions** — ordered ascending by `(coll_per_debt, vid)` so oracle price updates never invalidate tree ordering.

## Fixes Over Legacy VaultEngineV3 / PSM

1. Removed volatile 1:1 `PSM` (bank-run insolvent on XEL price drops).
2. Removed broken `*_confidential` stubs and `update_channel_meta`.
3. Fixed all 3 liquidation bugs: requires real attached `xUSD` deposit and burns natively, uses exact `u128` seizure formula (`repay * (10000 + penalty) * 1e8 / (10000 * price)`), and preserves unpaid accrued interest on partial liquidations.
4. Added double-capped `claim_fees` (`min(fees_xel, balance_xel - total_coll)`).
