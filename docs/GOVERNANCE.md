# Governance v2

> `contracts/governance/Governance.slx` · v2.0.0 · Internally audited, machine-checked in CI, no external audit yet.

Consolidated Governance + Timelock + Guardian Multisig in one self-contained
contract for XELIS v1.25.0.

## Security Properties

- **Vote snapshot protection** — `vote()` enforces `last_stake_t <= proposal.start_t`, blocking post-proposal flash-staking and vote-buying transfers.
- **Lock-boosted voting power** — `1x` to `2x` boost linearly across `[MIN_LOCK_TOPOS, MAX_LOCK_TOPOS]`; unstaking stays allowed even while paused once unlocked.
- **Bounded timelock** — proposal delays strictly within `[MIN_DELAY_TOPOS, MAX_DELAY_TOPOS]`; execution gated by quorum, approval threshold, and elapsed ETA.
- **Quorum-gated guardian multisig** — roster changes (`add`/`remove`/`quorum`) and pauses require multisig quorum (`MIN_GUARDIANS = 3`, `MAX_GUARDIANS = 7`).
- **Pre-stake asset configuration** — `set_vlt_asset` is guardian-only and locks permanently once `total_vp > 0`.
- **No rug switch** — zero `execute_emergency_withdraw` entry; all transfers checked.
