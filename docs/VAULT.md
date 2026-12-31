# VaultEngine v5.3

> `contracts/vault/VaultEngine.slx` · v5.3.0 · Internally audited, machine-checked in CI, no external audit yet.

Self-contained CDP lending engine (`XEL -> xUSD`) compatible with XELIS
`ContractVersion::V1` (mainnet `v1.25.0` and testnet `v1.26.0`), combining:

- **Native mintable `xUSD`** (`Asset::create(..., MaxSupplyMode::Mintable)` + `mint()` / `burn()`).
- **`ReadOnlyStorage` oracle** — reads `StakedOracle` v3 directly (`f:<id>:px|tw|tp|cb|ms`) with zero cross-contract calls.
- **Unified `debt_shares` + `fee_index` (`u128`)** — single debt model eliminating stale unpaid interest; BTree redemption key `(coll_per_share, vid)` is invariant to both oracle price updates and time-accrued interest.
- **Liquity-style O(1) Stability Pool (`P/S/epoch/scale`)** — absorbs liquidations instantly without needing external `xUSD`, earning XEL liquidation discounts plus a share of accrued `xUSD` stability-fee interest.
- **O(1) redistribution fallback (`L_COLL`/`L_SHARES`/`L_PRINC`)** — when the Stability Pool is empty, remaining debt and collateral redistribute across active vaults (zero orphaned bad debt; `other_shares == 0` decrements `TOTAL_SHARES_KEY`/`TOTAL_PRINC_KEY` while recording `BAD_DEBT_KEY`).
- **Recovery Mode (`220%` TCR)** & **Global Settlement** — fair pro-rata emergency shutdown claims for both `xUSD` holders and vault owners, isolated from PSM-minted supply.
- **Peg Stability Module (PSM) hooks (`v5.2.0`)** — strictly authorized `psm_mint` / `psm_burn` entrypoints allowing `PegStabilityModule v1.1.0` to mint/burn `xUSD` 1:1 against capped decentralized reserves without diluting CDP collateral claims.
- **Governed migration hooks (`v5.3.0`)** — `gov_set_governance`, `gov_transfer_xusd_ownership`, and bootstrap `adopt_xusd` transfer native `xUSD` mint authority cleanly to a successor `VaultEngine` (even on a future `ContractVersion::V2`) without changing the `xUSD` asset hash.
- **`MemoryStorage` reentrancy guard** & **`fire_rpc_event` payloads** (500 gas vs 2,000 for `emit_event`).

## Key Fixes Over v4.0.0

1. **Non-zero `entry` return rollback rule (`R12`)**: every `entry` strictly returns `0` so XELIS XVM never triggers `RefundDeposits` + full state rollback.
2. **Immortal-vault exploit removed**: eliminated resettable `grace_topos` on `lt`; vaults follow MCR (`200%` borrow), LCR (`150%` immediate liquidation), and Recovery Mode (`220%` TCR).
3. **Deflationary `xUSD` insolvency fixed**: ONLY `principal_paid` is burned on repay/liquidate/redeem. Accrued stability-fee interest stays in circulation and splits between Stability Pool depositors (`xUSD` yield) and `FeeRouter`.
4. **Dust DoS & underwater redemption protection**: enforces `MIN_DEBT = 50 xUSD`, `DEBT_CEILING = 250k xUSD`, refuses redeeming across unliquidated underwater vaults (`"liqfirst"`), and scales `take` proportionally if collateral < `take / price`.
5. **Dynamic `baseRate` redemption fee**: decays over time and rises with redeemed share of supply.
6. **Governance auth lock**: once `lock_governance()` runs, all `pub fn gov_*` strictly require `get_contract_caller() == GOV_KEY` (zero single-EOA admin).
7. **Global Settlement PSM isolation (`v5.2.0`)**: `gov_trigger_shutdown` subtracts `PSM_MINTED_KEY` from live `xUSD` supply so `sh_supply` backs CDP debt only, and `claim_shutdown_xusd` caps burns at `sh_supply` while refunding excess `xUSD` so PSM holders always exit 1:1 directly from `PegStabilityModule`.

## Chunk Table (`0..75`, CI-checked)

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
| 49–50 | `free_ops_xel`, `on_oracle_cb` | fn / pub fn (V7 CB listener) |
| 51–52 | `fund_ops`, `arm_oracle_listener` | entry |
| 53–59 | `gov_set_borrow_paused`, `gov_set_params`, `gov_set_risk_caps`, `gov_set_paused`, `gov_set_oracle`, `gov_set_fee_router`, `gov_trigger_shutdown` | pub fn (gov-locked) |
| 60–66 | `get_vault`, `get_sp_position`, `get_health_bps`, `get_stats`, `get_config`, `get_version`, `get_ops_status` | read-only views |
| 67 | `only_psm()` | private fn |
| 68 | `set_psm(psm, ceiling)` | entry (bootstrap) |
| 69 | `gov_set_psm(psm, ceiling)` | pub fn (gov-locked, `ACT_HASH_U64`) |
| 70 | `psm_mint(amount)` | pub fn (PSM-only) |
| 71 | `psm_burn(amount)` | pub fn (PSM-only, ungated exit) |
| 72 | `get_psm_status()` | read-only view |
| 73 | `gov_set_governance(new_gov)` | pub fn (gov-locked, `ACT_HASH`) |
| 74 | `gov_transfer_xusd_ownership(new_engine)` | pub fn (gov-locked, `ACT_HASH`) |
| 75 | `adopt_xusd(xusd, carried_psm_minted)` | entry (bootstrap) |

## Governed Upgrade Path (Without Proxy `delegate()`)

XELIS `Contract::delegate()` explicitly rejects calls across different `ContractVersion` targets (e.g., `V1` → `V2`). Instead, upgrades use native `Asset::transfer_ownership(new_engine)` through timelocked `Governance` proposals:

1. Pause borrowing (or trigger shutdown) and zero the PSM ceiling on the old engine (`gov_set_borrow_paused(true)`, `gov_set_psm(psm, 0)`).
2. Hand off `xUSD` mint ownership via `gov_transfer_xusd_ownership(new_engine)` (keeps `XUSD_ASSET_KEY` intact on the old engine so existing CDPs can repay or settle cleanly).
3. On the successor engine, run bootstrap `adopt_xusd(xusd, carried_psm_minted)` to verify ownership/mintability and carry forward `PSM_MINTED_KEY`.
4. Point `PegStabilityModule` at the successor via `PSM.gov_set_vault_engine(new_engine)` and migrate `GOV_KEY` across contracts via `gov_set_governance(new_gov)`.

User collateral and mixer deposits remain strictly non-custodial and can never be swept by governance.

> Everyday users who simply want `$1` confidential `xUSD` without managing LTV or liquidations can acquire it in one click via an open `XEL / xUSD` pool on `LaunchDEX v2` (`create_pool_open`) or 1:1 via `PegStabilityModule v1.1.0` (see `docs/PSM.md`).
> Note: `get_health_bps` and `get_stats` project `fee_index` forward to the current topoheight so off-chain quotes match live debt exactly.
