# VaultEngine v5

> `contracts/vault/VaultEngine.slx` · v5.0.0 · Internally audited, machine-checked in CI, no external audit yet.

Self-contained CDP lending engine (`XEL -> xUSD`) compatible with XELIS
`ContractVersion::V1` (mainnet `v1.25.0` and testnet `v1.26.0`), combining:

- **Native mintable `xUSD`** (`Asset::create(..., MaxSupplyMode::Mintable)` + `mint()` / `burn()`).
- **`ReadOnlyStorage` oracle** — reads `StakedOracle` v3 directly (`f:<id>:px|tw|tp|cb|ms`) with zero cross-contract calls.
- **Unified `debt_shares` + `fee_index` (`u128`)** — single debt model eliminating stale unpaid interest; BTree redemption key `(coll_per_share, vid)` is invariant to both oracle price updates and time-accrued interest.
- **Liquity-style O(1) Stability Pool (`P/S/epoch/scale`)** — absorbs liquidations instantly without needing external `xUSD`, earning XEL liquidation discounts plus a share of accrued `xUSD` stability-fee interest.
- **O(1) redistribution fallback (`L_COLL`/`L_SHARES`/`L_PRINC`)** — when the Stability Pool is empty, remaining debt and collateral redistribute across active vaults (zero orphaned bad debt; `other_shares == 0` decrements `TOTAL_SHARES_KEY`/`TOTAL_PRINC_KEY` while recording `BAD_DEBT_KEY`).
- **Recovery Mode (`220%` TCR)** & **Global Settlement** — fair pro-rata emergency shutdown claims for both `xUSD` holders and vault owners.
- **`MemoryStorage` reentrancy guard** & **`fire_rpc_event` payloads** (500 gas vs 2,000 for `emit_event`).

## Key Fixes Over v4.0.0

1. **Non-zero `entry` return rollback rule (`R12`)**: every `entry` strictly returns `0` so XELIS XVM never triggers `RefundDeposits` + full state rollback.
2. **Immortal-vault exploit removed**: eliminated resettable `grace_topos` on `lt`; vaults follow MCR (`200%` borrow), LCR (`150%` immediate liquidation), and Recovery Mode (`220%` TCR).
3. **Deflationary `xUSD` insolvency fixed**: ONLY `principal_paid` is burned on repay/liquidate/redeem. Accrued stability-fee interest stays in circulation and splits between Stability Pool depositors (`xUSD` yield) and `FeeRouter`.
4. **Dust DoS & underwater redemption protection**: enforces `MIN_DEBT = 50 xUSD`, `DEBT_CEILING = 250k xUSD`, refuses redeeming across unliquidated underwater vaults (`"liqfirst"`), and scales `take` proportionally if collateral < `take / price`.
5. **Dynamic `baseRate` redemption fee**: decays over time and rises with redeemed share of supply.
6. **Governance auth lock**: once `lock_governance()` runs, all `pub fn gov_*` strictly require `get_contract_caller() == GOV_KEY` (zero single-EOA admin).

## Chunk Table (`0..60`, CI-checked)

| ID | Name | Kind |
|---:|---|---|
| 0 | `constructor` | hook |
| 1–29 | internal guards, `u128` math, keys, oracle reader, fee index, redistribution, BTree & SP helpers | private fn |
| 30 | `init_xusd(asset_id)` | entry |
| 31 | `set_oracle(oracle, feed_id)` | entry |
| 32 | `set_fee_router(router)` | entry |
| 33 | `set_governance(gov)` | entry |
| 34 | `lock_governance()` | entry |
| 35 | `open_vault()` | entry |
| 36 | `add_collateral(vid)` | entry |
| 37 | `borrow(vid, amount)` | entry |
| 38 | `repay(vid)` | entry |
| 39 | `withdraw_collateral(vid, amount)` | entry |
| 40 | `sp_deposit()` | entry |
| 41 | `sp_withdraw(amount)` | entry |
| 42 | `sp_claim()` | entry |
| 43 | `liquidate(vid)` | entry |
| 44 | `liquidate_direct(vid)` | entry |
| 45 | `redeem(min_xel_out)` | entry |
| 46 | `claim_shutdown_xusd()` | entry |
| 47 | `claim_shutdown_collateral(vid)` | entry |
| 48 | `flush_fees()` | entry |
| 49 | `gov_set_params(...)` | pub fn (gov-locked) |
| 50 | `gov_set_risk_caps(...)` | pub fn (gov-locked) |
| 51 | `gov_set_paused(...)` | pub fn (gov-locked) |
| 52 | `gov_set_oracle(...)` | pub fn (gov-locked) |
| 53 | `gov_set_fee_router(...)` | pub fn (gov-locked) |
| 54 | `gov_trigger_shutdown(fallback_price)` | pub fn (gov-locked) |
| 55–60 | `get_vault`, `get_sp_position`, `get_health_bps`, `get_stats`, `get_config`, `get_version` | read-only views |

> Note: `get_health_bps` and `get_stats` project `fee_index` forward to the current topoheight so off-chain quotes match live debt exactly.
