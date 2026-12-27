# FeeRouter v1

> `contracts/revenue/FeeRouter.slx` · v1.0.0 · Internally audited, machine-checked in CI, no external audit yet.

Unified protocol revenue collector and 4-way splitter for `XEL` and `xUSD`
inflows from `VaultEngine v5`, `StakedOracle v3`, `LaunchDEX`, `VaultLaunch`,
and future modules, built for XELIS `ContractVersion::V1` (mainnet `v1.25.0`
and testnet `v1.26.0`).

## Default Split (`10,000 bps` exact)

| Destination | Default BPS | Share | Mechanism |
|---|---:|---:|---|
| **VLT Stakers** (`Governance`) | `4500` | `45%` | Forwarded to `Governance` for O(1) real-yield distribution |
| **Surplus Buffer** | `2500` | `25%` | Retained in `FeeRouter` for DAO bad-debt defense / buyback-burn |
| **Oracle Rewards** (`StakedOracle`) | `1500` | `15%` | Forwarded to `StakedOracle` in `XEL` only |
| **Treasury / Ops** | `1500` | `15%` | Spendable ONLY via Governance timelock (`gov_spend_treasury`) |

For `xUSD` inflows (oracle rewards are `XEL`-only), amounts split
proportionally across Stakers / Buffer / Treasury with exact remainder
accounting (zero dust loss).

## Security Invariants

- **Zero single-EOA claim switch**: once `lock_governance()` executes, all `pub fn gov_*` actions strictly require `get_contract_caller() == GOV_KEY`.
- **Permissionless routing**: `distribute()` forwards accrued `XEL` and `xUSD` only to pinned targets (`Governance`, `StakedOracle`) with exact bps math.
- **Checked transfers**: every transfer asserts `require(ok, "txfail")`.
- **XVM rules**: all `entry` functions return `0` (`R12`) and emit `fire_rpc_event`.

## Chunk Table (`0..18`, CI-checked)

| ID | Name | Kind |
|---:|---|---|
| 0 | `constructor` | hook |
| 1–4 | `only_gov`, `only_bootstrap`, `checked_add`, `do_distribute` | private fn |
| 5 | `deposit_fees()` | entry |
| 6 | `distribute()` | entry |
| 7 | `set_targets(oracle, xusd, vlt)` | entry |
| 8 | `set_governance(gov)` | entry |
| 9 | `lock_governance()` | entry |
| 10 | `gov_set_splits(stakers_bps, buffer_bps, oracle_bps, treasury_bps)` | pub fn (gov-locked) |
| 11 | `gov_spend_treasury(dest, amount, is_xusd)` | pub fn (gov-locked) |
| 12 | `gov_deploy_buffer(dest_contract, amount, is_xusd)` | pub fn (gov-locked) |
| 13 | `gov_burn_vlt(amount)` | pub fn (gov-locked) |
| 14 | `gov_set_targets(oracle, xusd, vlt)` | pub fn (gov-locked) |
| 15–18 | `get_pots`, `get_splits`, `get_targets`, `get_version` | read-only views |
