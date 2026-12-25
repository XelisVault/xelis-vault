# StakedOracle v2

> `contracts/oracle/StakedOracle.slx` · v2.0.0 · Internally audited, machine-checked in CI, no external audit yet.

Bounded-committee (`MAX_PROVIDERS = 32`), stake-weighted median price oracle
built for XELIS v1.25.0. Consumers read feeds via `ReadOnlyStorage` with zero
inter-contract calls:

| Storage key | Type | Meaning |
|---|---|---|
| `f:<id>:px` | `u64` | Latest median price (`1e8` decimals) |
| `f:<id>:tp` | `u64` | Topoheight of last valid aggregation |
| `f:<id>:cb` | `bool` | Circuit breaker / paused flag |
| `f:<id>:ms` | `u64` | Max staleness window (topoheights) |

## Security Properties

- **No `force_update_price` backdoor** — admin can only pause/reset a circuit breaker.
- **Sybil-resistant median** — pure stake-weighted median (splitting stake gives identical weight).
- **Slashing across unbonding** — outlier slashing hits both active stake and pending unbonding stake.
- **Mandatory unbonding delay** — prevents front-running slashing via instant exit.
- **Double-capped `claim_fees`** — bounded by both `fees_owed` and `balance - total_staked`.
- **Pre-registration asset config** — `set_stake_asset` locks permanently once the first provider registers.
