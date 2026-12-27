# StakedOracle v3

> `contracts/oracle/StakedOracle.slx` · v3.0.0 · Internally audited, machine-checked in CI, no external audit yet.

Bounded-committee (`MAX_PROVIDERS = 32`), stake-weighted median + rolling
3-cycle TWAP price oracle built for XELIS `ContractVersion::V1` (mainnet
`v1.25.0` and testnet `v1.26.0`). Consumers read feeds via `ReadOnlyStorage`
with zero inter-contract calls and zero wallet `txperm` prompts:

| Storage key | Type | Meaning |
|---|---|---|
| `f:<id>:px` | `u64` | Latest spot stake-weighted median (`1e8` decimals) |
| `f:<id>:tw` | `u64` | Rolling 3-cycle TWAP (`1e8` decimals) |
| `f:<id>:tp` | `u64` | Topoheight of last valid aggregation |
| `f:<id>:cb` | `bool` | Circuit breaker / paused flag |
| `f:<id>:ms` | `u64` | Max staleness window (topoheights) |

## Key Fixes & Security Properties Over v2.0.0

- **Non-zero `entry` return rollback rule (`R12`)**: all `entry` functions return `0` and emit `fire_rpc_event`.
- **Sybil ×32 slot duplication fixed**: permanent slot tracking (`pr:`, `psl:`) enforces at most one committee slot per provider address; re-registering reuses the existing slot and tops up stake.
- **Inactive eviction**: permissionless `remove_inactive_provider` clears stale committee slots safely.
- **Cold / hot key separation**: cold/multisig owner holds stake & claims rewards; a rotatable hot `feeder` key signs frequent `submit_price` transactions.
- **Closed-cycle enforcement & auto-aggregation**: aggregation requires `cycle < current_cycle` (preventing open-cycle front-running) and schedules `ScheduledExecution::new_at_topoheight(scheduled_aggregate, [feed_id, cycle], ...)` at `(cycle + 1) * cyc_len`.
- **Slashing across unbonding**: outlier slashing scans all submitters for the cycle across both active and pending-unbonding stake.
- **Honest provider rewards**: `FeeRouter` XEL inflows fund `reward_per_cycle`, split equally among in-band providers (`<= max_dev_bps`).
- **Circuit breaker recovery**: `gov_reset_cb_with_anchor` lets Governance reset a tripped CB with a new bounded anchor, eliminating permanent >50% deadlock.
- **Bounded parameters**: `unbond_topos` strictly in `[720, 518400]`, `cycle_topos` in `[5, 120]`.
- **Governance auth lock**: once `lock_governance()` runs, all `pub fn gov_*` strictly require `get_contract_caller() == GOV_KEY`.

## Chunk Table (`0..42`, CI-checked)

| ID | Name | Kind |
|---:|---|---|
| 0 | `constructor` | hook |
| 1–12 | guards, math, keys, `free_xel_balance`, `update_twap`, `do_add_feed`, `do_aggregate` | private fn |
| 13 | `register_provider(...)` | entry |
| 14 | `add_stake()` | entry |
| 15 | `set_feeder(feeder)` | entry |
| 16 | `request_unstake(amount)` | entry |
| 17 | `withdraw_unstake()` | entry |
| 18 | `remove_inactive_provider(provider)` | entry |
| 19 | `scheduled_aggregate(feed_id, cycle)` | pub fn (scheduled callback) |
| 20 | `submit_price(feed_id, price)` | entry |
| 21 | `aggregate_feed(feed_id, cycle)` | entry |
| 22 | `claim_rewards()` | entry |
| 23 | `fund_rewards()` | entry |
| 24 | `flush_fees()` | entry |
| 25 | `set_governance(gov)` | entry |
| 26 | `lock_governance()` | entry |
| 27 | `add_feed(name, min_price, max_price, max_stale_topos)` | entry |
| 28 | `set_stake_asset(asset)` | entry |
| 29 | `set_fee_router(router)` | entry |
| 30–36 | `gov_set_params`, `gov_set_cycle_and_reward`, `gov_add_feed`, `gov_set_feed_paused`, `gov_reset_cb_with_anchor`, `gov_set_fee_router`, `gov_set_stake_asset` | pub fn (gov-locked) |
| 37–42 | `get_price`, `get_twap`, `get_feed_info`, `get_provider_info`, `get_config`, `get_version` | read-only views |
