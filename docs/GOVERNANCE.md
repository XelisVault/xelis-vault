# Governance v3.2

> `contracts/governance/Governance.slx` · v3.2.0 · Internally audited, machine-checked in CI, no external audit yet.

Consolidated `veVLT` Staking (with real-yield XEL + xUSD fee distribution) +
Checkpointed Voting + Typed Cross-Contract Timelock + Quorum-Gated Guardian
Multisig for XELIS `ContractVersion::V1` (mainnet `v1.25.0` and testnet
`v1.26.0`).

## Key Fixes & Security Properties Over v2.0.0

- **Non-zero `entry` return rollback rule (`R12`)**: all `entry` functions return `0` and emit `fire_rpc_event`.
- **Custom long-term locks (`v3.2.0`)**: users and founders can lock `VLT` from `MIN_LOCK_TOPOS` (`120_960`, ~7 days) up to `MAX_LOCK_TOPOS` (`630_720_000`, ~100 years, e.g., 10 years = `63_072_000`). Voting/reward boost (`1x..2x`) is strictly capped at `BOOST_CAP_TOPOS` (`6_307_200`, ~1 year) so ultra-long locks signal commitment without inflating voting power or real-yield share beyond `2x`.
- **Typed cross-contract execution**: proposals carry `action_type` (`ACT_EMPTY` through `ACT_STR_THREE_U64`) plus typed arguments (`u64`/`Hash`/`Address`/`bool`/`string`) and precheck `is_contract_callable(target, chunk_id)` before invoking `pub fn gov_*` (v2 called with empty `[]` args and could govern nothing).
- **Checkpointed voting power**: binary-searched `(topo, vp)` checkpoints allow voters to stake additional VLT mid-vote without losing their snapshot voting right; expired locks automatically drop boost back to 1x (`min(snap, am)`).
- **Anti-spam & anti-self-call**: `1%` proposal threshold when `total_vp >= 100`, strict rejection of `target == get_contract_hash()`.
- **No single-guardian veto DoS**: `cancel_proposal` is proposer-only; guardian cancellations require multisig quorum (`GOP_CANCEL_PROP`).
- **Guardian emergency ops**: quorum-gated `GOP_ADD`, `GOP_REMOVE`, `GOP_QUORUM`, `GOP_SET_PAUSE`, `GOP_CANCEL_PROP`, `GOP_PAUSE_FEED`, and super-quorum (`2/3`) `GOP_GLOBAL_SHUTDOWN`.
- **Real-yield staking rewards**: `FeeRouter` XEL and xUSD inflows distribute O(1) across staked voting power via `(acc_xel_per_vp, acc_xusd_per_vp)` (`sync_rewards`, `claim_rewards`, `extend_lock`).
- **Bounded timelock & no rug switch**: delays strictly in `[MIN_DELAY_TOPOS, MAX_DELAY_TOPOS]` (`[17280, 120960]`); zero `execute_emergency_withdraw`.

## Chunk Table (`0..38`, CI-checked)

| ID | Name | Kind |
|---:|---|---|
| 0 | `constructor` | hook |
| 1–15 | guards, key helpers, checkpoint search, reward accrual helpers | private fn |
| 16 | `stake(lock_topos)` | entry |
| 17 | `extend_lock(lock_topos)` | entry |
| 18 | `unstake()` | entry |
| 19 | `sync_rewards()` | entry |
| 20 | `claim_rewards()` | entry |
| 21 | `propose(...)` | entry |
| 22 | `vote(pid, support)` | entry |
| 23 | `queue_proposal(pid)` | entry |
| 24 | `execute_proposal(pid)` | entry |
| 25 | `cancel_proposal(pid)` | entry |
| 26 | `propose_guardian_op(...)` | entry |
| 27 | `confirm_guardian_op(gid)` | entry |
| 28 | `execute_guardian_op(gid)` | entry |
| 29 | `set_assets(vlt, xusd)` | entry |
| 30–35 | `get_stake`, `get_pending_rewards`, `get_proposal`, `get_guardian_info`, `get_stats`, `get_version` | read-only views |
