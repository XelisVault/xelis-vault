# Security Policy — XelisVault Protocol v18.4

## Reporting

Report vulnerabilities privately to the repository owner (GitHub security
advisory: *Security → Report a vulnerability*). Please include a minimal
reproduction, affected entry points and impact. Coordinated disclosure with
credit; no bounties yet (community project).

## What is audited — and what is NOT (read this first)

Honest words, because "audited" gets people hurt:

- **v12 (51 legacy contracts) was formally audited and retired** — 1316
  blocker/error findings; the corpus now powers the CI linter.
- **VaultLaunch v4+ and LaunchDEX v1+ have NO external, independent
  audit.** What they have is an INTERNAL, CI-enforced battery, run on
  every push: the strict Silex linter (audit-derived rules), the full
  reference test suite (Python mirrors replaying the contracts' exact
  math), five formal audit scripts (spec traceability founder-requirement
  by founder-requirement, security heuristics, SDK parity, doc parity,
  randomized fuzz with invariants asserted after every action) and the
  chunk-id/structure/secret gates.
- Internal audits find classes of bugs (accounting, bounds, rounding,
  access control) with high reliability — the v1.2 LP accrual design
  shipped with a snapshot bug the fuzz caught on seed 0 and a regression
  test now pins. They do NOT substitute for an independent review of
  novel mechanism design.
- **Do not describe VaultLaunch v4, LaunchDEX v1 or anything later as
  "audited"** in communications, listings or conversations. The honest
  phrasing: "internally audited, machine-checked in CI, no external
  audit yet". Budget an external review before any mainnet deployment
  that carries real value.

## State of the codebase

### Current Protocol Suite (internally audited, machine-checked in CI, no external audit yet)

All 10 active contracts under `contracts/` compile cleanly with `silex-cli v1.1.0`
(`ContractVersion::V1` — compatible with mainnet `v1.25.0` and testnet `v1.26.0`),
match their committed `abi/*.abi.json` byte-for-byte, match their header
`CHUNK TABLE` exactly, pass `scripts/verify_core_parity.py` (3-way source/ABI/SDK
parity + 18 `gov_*` signatures), and pass `scripts/lint_silex.py` (`R1`–`R12`)
with **0 BLOCKER / 0 ERROR / 0 WARNING**:

- **`LaunchDEX.slx` v2.0.0** — unchanged (mainnet/v4 audit pin preserved); fixes the
  critical v1.4.1 1:1 LP minting bug in `add_liquidity`.
- **`PrivacyMixerV6.slx` v6.1.1 (LIVE on XELIS Mainnet:
  `6a1f7c7e99d63db0d4839b569426107d576382f4cda39ee7dc1c69fc8c6231e8`)** —
  unchanged; fixed-base DLEQ linkable ring signatures on native Ristretto255 +
  Merlin v3 Transcript.
- **`VLTAsset.slx` v1.0.0** — fixed 10,000,000 `VLT` cap (`MaxSupplyMode::Fixed`,
  zero `mint`), sealed genesis allocations, cliff/linear vesting, revocable
  future-accrual-only `gov_revoke_vesting` (`get_contract_caller() == GOV_KEY`),
  strict `return 0` (`R12`), `fire_rpc_event`.
- **`StakedOracle.slx` v3.0.0** — fixes v2 Sybil ×32 slot duplication (`pr:`,
  `psl:`), adds `remove_inactive_provider`, cold/hot key separation (`set_feeder`),
  closed-cycle enforcement + `ScheduledExecution::new_at_topoheight` auto-aggregation,
  slashing across active & unbonding submitters, rolling 3-cycle TWAP, honest
  provider XEL rewards (`claim_rewards`), `gov_reset_cb_with_anchor` CB recovery,
  bounded `unbond_topos` `[720, 518400]` & `cycle_topos` `[5, 120]`,
  `get_contract_caller() == GOV_KEY` lock, strict `return 0` (`R12`),
  `fire_rpc_event`.
- **`VaultEngine.slx` v5.0.0** — fixes v4 non-zero entry rollbacks (`R12`),
  removes immortal-vault `grace_topos`, switches to principal-only burn (stability
  fee interest stays in circulation split SP/`FeeRouter`), unified `debt_shares` +
  `fee_index` (`u128`) for price/time-invariant BTree keys, `MIN_DEBT = 50 xUSD`,
  `DEBT_CEILING = 250k xUSD`, `"liqfirst"` underwater redemption guard, dynamic
  `baseRate`, Liquity-style O(1) Stability Pool (`P/S/epoch/scale`), O(1)
  redistribution (`L_COLL`/`L_SHARES`/`L_PRINC`, including `TOTAL_SHARES_KEY` /
  `TOTAL_PRINC_KEY` decrements when `other_shares == 0`), Recovery Mode (`220%`
  TCR), `liquidate_direct`, Global Settlement (`gov_trigger_shutdown`),
  `get_contract_caller() == GOV_KEY` lock, `fire_rpc_event`.
- **`FeeRouter.slx` v1.0.0** — 4-way XEL splitter (`45%` stakers → `Governance`,
  `25%` surplus buffer, `15%` oracle rewards → `StakedOracle`, `15%` treasury;
  proportional xUSD split across stakers/buffer/treasury), permissionless
  `distribute`, DAO-locked `gov_*` actions, zero single-EOA claim switch, strict
  `return 0` (`R12`), `fire_rpc_event`.
- **`Governance.slx` v3.0.0** — typed cross-contract proposal dispatch
  (`ACT_EMPTY..ACT_STR_THREE_U64`) with `is_contract_callable` precheck,
  binary-searched `(topo, vp)` checkpoints (expired locks drop boost to 1x),
  `1%` proposal threshold, anti-self-call (`target != get_contract_hash()`),
  proposer-only `cancel_proposal`, quorum-gated guardian ops + 2/3 super-quorum
  `GOP_GLOBAL_SHUTDOWN`, O(1) real-yield XEL+xUSD staking rewards, strict
  `return 0` (`R12`), `fire_rpc_event`.
- **`VaultChat.slx` v2.0.1** — fixes constructor (`get_caller()`), strict
  `return 0` on all entries (`R12`), `fire_rpc_event`, zero custody, wallet
  signature binding + opaque sealed dead-drop mailbox.

### End-to-End Real XVM Verification (`sdk/xvm-tests/`)

Because `silex-cli v1.1.0`'s CLI fixture deserializer rejects `Hash`/`Address`
arguments before registering `JSON_REGISTRY`, the core suite is verified
end-to-end in Rust directly against `silex-cli v1.1.0` / `xelis_common`
(`sdk/xvm-tests/tests/core_protocol_xvm.rs`, CI job `xvm-integration`),
exercising native `VLT`/`XUSD` creation, Sybil slot protection,
`ScheduledExecution` auto-aggregation, outlier slashing, CDP borrowing/repaying,
Stability Pool liquidation, `FeeRouter -> Governance` real-yield rewards, typed
proposal execution, CB reset, BTree redemption, team vesting, and 2/3 Global
Settlement. This suite caught and fixed **7 real XVM pitfalls** invisible to
compilation alone: uppercase-only asset ticker enforcement (`"xUSD"` -> `"XUSD"`),
`SCHEDULED_AGG_MAX_GAS` raised to `5_000_000` to avoid `NotEnoughGas`,
`bytes::extend()` replacing `bytes + bytes` (which throws `IllegalState` at
runtime) in both `VaultEngine.cr_key` and `VaultChat.reg_payload`,
`BTreeStore::seek` rejecting empty `b""` (`cr_key(0, 0)` used for
`BTreeSeekBias::First`), `xelis-vm` ternary heap aliasing in
`VaultEngine.redeem` (detached via `+ 0`, updating `rem_xusd` last), and
`StakedOracle.do_aggregate` bubble-sort `ArrayCall` pointer aliasing (detached
via `+ 0`, unused `addrs` array removed, verified with strictly descending
adversarial submissions on the real XVM).


### v17 (historical context)

- `contracts/launchpad/VaultLaunch.slx` — the launchpad (v2: two-path
  graduation, graduated fee, migration fee, team vesting; v3: declared
  vesting plans, mutable social links, on-chain volume/market-cap
  scoreboard), built to the same bar as the mixer and machine-checked on
  every push:
  - zero `let _ = transfer` (swallowed transfer failures) — linter rule R1
  - zero unchecked transfers — R2
  - zero owner-drain entries; the admin's only XEL exit is
    `withdraw_fees`, double-capped (accrued fees AND uncommitted balance) —
    R3 + the I2 solvency invariant
  - every `.expect()`/`.unwrap()` guarded by a preceding `require` — R4
  - every admin parameter range-checked against hard caps (trading and
    graduated fees can never exceed 10%, the migration fee 5%) and the
    fee/liquidity pairs CROSS-CHECKED (`graduated_fee ≤ trading_fee`,
    `min_liquidity ≤ direct_listing_threshold`) — documented in
    docs/LAUNCHPAD.md §4
  - public-by-design entries (`sell`, `finalize_validation`) carry written
    exemptions in the linter; `support`/`report` are caller-bound by the
    vote-marker key itself — R7
  - listing views use const-bounded loops (R8) and rank accessors instead
    of array returns (no compiled ABI ever returned an array — verified
    against the v12 compiler ground truth)
  - the team allocation is paid EXACTLY once across all claim paths
    (immediate, vesting stream, late claim) via the `team_paid` debit
    counter — invariant I4, asserted by the reference mini-VM after
    every operation
  - the v3 scoreboard is overflow-guarded end to end: every volume
    accumulator grows only through `record_trade` with `checked_add`
    (u128-wide, explicit overflow refusal), the stored market cap is
    recomputed from storage by `update_market_cap` after EVERY change of
    its inputs (it can never drift from the pure `get_market_cap`
    formula — invariant I9, asserted per-step by the fuzz), `mh` is
    monotone and `mg` is written exactly once, at graduation
  - the declared vesting plan (D10) is validated against the bounds
    snapshotted at propose time and bound automatically at graduation;
    `start_team_vesting` refuses planned projects ("planned") — the
    votable commitment can never be swapped, retuned or duplicated
  - the SDK's entry-id table is CI-pinned to the contract's real chunk
    numbering (tests/test_launchpad_reference.py) — a drift would invoke
    the wrong entry, so it cannot happen silently
- `contracts/mixer/PrivacyMixerV5.slx` — the privacy pool. Same lint bar,
  fully implemented and tested, **on hold for mainnet** pending VM zk
  primitives (see the status note in docs/MIXER.md).
- `sdk/xvault` — client tooling; never handles keys (writes are prepared
  here, signed by your local wallet). The deposit commitment is computed
  client-side with a byte-exact port of Silex `Address::to_bytes()` (XELIS
  Bech32, separator `:` — verified against xelis-blockchain source).

### PrivacyMixer V4 disclosure (superseded before deployment)

V4 was never deployed on any network. During the V5 design review two
flaws were found and are documented so they can never be reintroduced:

1. **Recipient leak at deposit time** — `deposit(secret, recipient)` carried
   the payout address in plaintext invoke parameters, linking depositor and
   recipient in the deposit transaction itself. Lint rule R11 now blocks
   this pattern repository-wide; the archived file is the regression
   corpus.
2. **Recipient-gas problem** — `withdraw` required the recipient wallet to
   pay gas, forcing an on-chain funding transaction that defeats the mixer.
   V5's dead-drop model removes the need for the recipient to transact at
   all.

The archived contract lives in `contracts/mixer/superseded/` with a
banner; it is excluded from CI lint but scanned explicitly by the test
suite to prove R11 still detects the flaw.

### legacy/ (read-only archive)

The 51 v12 contracts are archived **as-is**. The v13 audit found them not
deployable: trivial drains (transfers paid from contract balance without
collecting deposits), a global DoS via miner deregistration, reward pools
with accounting-only distributions, ~100 privileged entries all initialized
to the deployer, and single-key emergency-withdraw switches on every
module. **Do not deploy anything from `legacy/`.** The linter report
(`python3 scripts/lint_silex.py --scan-legacy`) documents 1316 blocker/error
findings across those files — kept on purpose as a regression corpus for
the CI rules.

## How the CI protects this repository

Every push and PR runs `.github/workflows/ci.yml`:

1. **silex-lint** — the 12 audit-derived rules (`R1`–`R12`, including
   `R12-entry-nonzero-return` forbidding non-zero `entry` returns); any
   BLOCKER/ERROR fails the build. Reports are uploaded as artifacts.
2. **chunk-ids** — the documented chunk table of each contract must match
   the declaration order exactly, and the mixer must contain **zero**
   inter-contract calls (single-contract invariant).
3. **tests** — the reference test-suite proves the Python reference
   (`sdk/xvault/xvault/crypto.py`) reproduces the contract's hashing (incl.
   the XELIS Bech32 address encoding and `Address::to_bytes()` format),
   tree, fee/bounty and emergency-exit math byte-for-byte, and models the
   front-run resistance of the release flow.
4. **structure** — layout rules and a secret scan (PATs, private keys,
   tokens) over all active files.

Local equivalents: `python3 scripts/lint_silex.py`,
`python3 scripts/verify_chunk_ids.py`, `python3 -m pytest tests/`.

## Notable findings from the v12 audit (selected)

1. **Unbalanced entry books** — v12's `entry_chunk_ids.json` numbered only
   `entry` functions (0-based among entries), while the compiler's chunk
   maps (and the cross-contract call sites that were validated against
   them) number constructor + every function. Any wallet invoke built from
   that JSON table targets the wrong chunk on contracts that declare
   private helpers before their first entry. The v13 SDK ships the
   compiler numbering plus a `xvault mixer probe` command that settles the
   mapping on a live network in one command before any mainnet use.
2. **Swallowed transfer failures** — 91 `let _ = transfer(...)` across 22
   contracts silently ate failed payouts (linter rule R1 exists because of
   this).
3. **Owner-drain switches** — 15 contracts let a single key sweep user
   funds after a 1-day delay (rule R3).
4. **Unguarded panics** — 1114 reachable `.expect()`/`.unwrap()` paths,
   several triggerable by any user (rule R4; the miner deregistration DoS
   was the worst case).

## Trust assumptions during launch (mixer only)

| Privilege | Holder | After `renounce_ownership()` |
|---|---|---|
| pause/unpause (deposits only) | owner | gone |
| emergency_exit | owner | gone (if never used before) |
| fee up to 1% | owner, hard-capped | fee rate frozen at last value |
| release bounty up to 0.5 XEL | owner, hard-capped | frozen at last value |
| fee collection | fee_recipient | unchanged (revenue continues) |
| releases (exits) | **nobody can block them** — not even the owner, not even paused | unchanged |
| user funds | **nobody** — not even the owner | unchanged |

Recommended community timeline: renounce 30–90 days after a stable mainnet
launch, after exercising the escape hatch once on testnet.


---

## v18 — the real-asset attack surface (VaultLaunch v4 + LaunchDEX)

**New surface: the cross-contract calls (bounded, pinned, prechecked).**
Exactly two outbound calls exist in VaultLaunch: LaunchDEX `create_pool`
(chunk 6, from `migrate`) and `set_pool_buys_paused` (chunk 7, from
`sync_trust_to_dex` and the untrusted-at-migration path). Both are
inbound-guarded on the DEX (pinned launchpad address, frozen at the
first pool — X4) and outbound-guarded on the launchpad (DEX pin frozen
at the first migration — D19, plus the `is_contract_callable` precheck
with the clear `"txperm"` refusal). The pinned chunk ids are asserted
against the real chunk tables by CI (`tests/test_dex_reference.py`):
renumbering either contract without the other fails the build. A
malicious migrator gains nothing — `migrate()` has no destination, no
amount and no caller choice: it can only perform the migration the
community is waiting for, into a pool nobody can drain.

**Asset creation (D13).** Fixed-mode creation is balance-verified: if
the whole supply does not land in the contract, finalize reverts
(`"assetbal"`). The chain's creation fee is measured by balance-delta
and paid from the project's earmarked budget (+ optional finalize
top-up, unused part refunded) — the solvency invariant I2 now includes
the earmarked budgets (D20), so a fee hike can never be paid out of
other projects' reserves.

**Whole-deposit semantics (D14).** `sell(pid)` sells the ENTIRE attached
token deposit and `buy(pid)` the entire attached XEL deposit: nothing
can be stranded in the contract by a partial amount, and the per-asset
identity `balance == curve inventory + team escrow` (I1) holds at every
block. Post-migration the identity degenerates to the team escrow (I10)
— the migration sends exactly the inventory, never the escrow.

**The DEX's own threat model (v1.1, founder risk review; updated v1.3).**
The DEX admin can set the swap fee (cap 10%), the trade bounds, the
launchpad pin (before the first pool only), the fee split (bounded
[25%, 75%]) and trigger the global emergency pause. It can NEVER move
pool reserves: `withdraw_fees` is capped by the pending pots AND the
uncommitted balance (IX1/IX2). Since v1.3 the liquidity is two-tier:
**the migrated seed is protocol-locked FOREVER** (its LP parts are
minted to the protocol's position with NO withdrawable balance — even
a fully compromised admin cannot withdraw it), while providers' added
liquidity is withdrawable pro-rata by its owners only
(`remove_liquidity` burns the caller's OWN withdrawable parts,
"locked"; the seed floor is re-asserted belt-and-braces, "seederr").
**Every exit is ungated, absolutely (IX6 + X12)**: the per-pool flag
pauses buys only, and the emergency pause gates buys, pool creation
and liquidity adds ONLY — sells, provider fee claims AND provider
liquidity removes carry NO gate at all. A compromised admin can tax
sellers (fee hard-capped at 10%) but can NEVER trap ANYONE — holders
or providers. `add_liquidity` stays price-neutral (X7/IX7) and so is
`remove_liquidity` (v1.3, IX7 both sides): neither can steer a price —
only swaps move a pool's price. The honest trade-off, documented: the
depth ABOVE the seed floor depends on providers' goodwill and can
shrink back to the floor at any time (a market risk, not a rug — the
floor itself is immutable).

**The founder risk review, closed (v4.1, updated v4.2).** The six
pre-launch risks and their resolutions: (1) one-sided liquidity → X7
ratio fit with same-transaction refund of the excess; (2) emergency
pause trapping holders → sells carry no gate on either venue; (3)
frozen upgrade pins → assumed and documented as the side-by-side
runbook (**docs/UPGRADES.md** — the full procedure, not a note;
LAUNCHPAD.md §5b keeps the summary, `get_launchpad()` exposes the pin);
(4) hardcoded cross-call chunk ids → pinned constants asserted against
BOTH real tables by CI on every push (append-only rule for the DEX);
(5) sybil voting → the D21 refundable-deposit dial (**default 0.5 XEL
since v4.2** — ON from day one, not an opt-in; cap 10 XEL,
`claim_vote_deposit` refunds, pots committed in I2), honest that it
mitigates and does not cure; (6) public deposits → the privacy model
is documented in plain words (LAUNCHPAD.md §5a) — balances are
confidential, attached amounts are public, never promise total
privacy.

## v18.2/v18.3 — providers earn, the seed is locked (LaunchDEX v1.2/v1.3, X10-X12)

**New surface: the provider accounting.** Every swap fee now splits
between the admin pot and the pool's providers (pro-rata of the LP
depth, XEL side). Since v1.3 the anti-rug core is TWO-TIER: the seed
mints LP parts to the protocol (X11 — fees-only, forever) and
providers mint WITHDRAWABLE parts they may burn pro-rata at any time
(X12). Threat notes, plainly:

- The **split dial is hard-bounded [2500, 7500]**: a compromised
  admin can neither zero the providers' revenue nor dump the whole
  fee stream out of the treasury — and it can never touch the
  provider pots themselves (`withdraw_fees` reads the ADMIN pots
  only; `claim_lp_fees` pays the CALLER's own accrued fees, keys
  embed the caller's address, payouts bounded by the pots with
  belt-and-braces `"lperr"` reverts).
- **IX8 (LP solvency) holds by construction, removes included**: each
  accrual increment is `lp_part * ACC_SCALE / tl` with `tl ≥ pl ≥
  ACC_SCALE` (the seed floor guarantees it through removes since
  v1.3 — IX9; before that, the 1 XEL LP-entry floor alone carried
  the bound), so the accrual counter can never outgrow the pool's
  lifetime fees, and payouts are floor-rounded shares — the sum of
  all dues never exceeds the pot. The fuzz asserts this after every
  action, removes included.
- **Fuzz-found, fixed, pinned**: the first deposit of a wallet must
  snapshot the current accrual counters, or it would retroactively
  earn fees from before it existed (more than the pot ever held).
  The 30-seed fuzz caught exactly this (seed 0); the contract, the
  Sim and a dedicated regression test now pin the boundary.
- A deposit **crystallises before its parts join** — new money never
  earns from before it existed, old parts never lose a unit earned.
  Since v1.3 a REMOVE crystallises before its parts leave — an exit
  never forfeits a unit of what the burned parts already earned (the
  claimables survive and `claim_lp_fees` pays them later).
- Since v1.3 the pool always has a provider from birth (the seed), so
  no fee is ever stranded in a beneficiary-less pot; the pre-v1.3
  no-provider redirect to the admin pot remains as defense-in-depth.

## v18.4 — the community track's honest threat model (CommunityLaunch v1.0 → v1.0.1)

CommunityLaunch is a casino and says so: **there is no quality filter**.
Anyone can launch a coin for ~2 XEL, and scams WILL. The design bounds
what a scam can DO, not what a coin can BE — read this section before
touching the track:

**What a malicious creator CANNOT do (structural):**
- **Mint past the supply** — XELIS enforces the `Fixed` max-supply cap
  at the base layer; the whole supply exists at launch, nothing more
  can ever be created.
- **Pull the launch liquidity** — there is none of THEIRS. The pool is
  seeded with the BUYERS' own money and protocol-locked forever (X11);
  the founder provided nothing, so the founder can rug nothing but the
  price.
- **Trap holders** — sells carry NO gate on either venue (not the
  factory pause, not the DEX emergency pause, not anything); the curve
  pays out of real reserves that are provably sufficient (IC3/IC4: the
  virtual pair can never be asked to pay a seller), and the DEX sell
  path is ungated absolutely (IX6).
- **Honeypot** — the bonding curve IS the counterparty: the
  constant-product formula executes identically for every wallet, and
  buys/sells are the same two entries for everyone.
- **Reclaim their allocation early** — the creator's <= 5% is reserved
  OFF the curve from birth (the formula can never sell it) and
  claimable ONLY after migration (IC5, paid exactly once). A
  never-graduating coin pays the creator NOTHING, forever.

**What a malicious actor CAN do (accepted, documented):**
- **Dump 5% post-migration** — the creator's declared cut, public from
  launch, cap enforced. The market prices it.
- **Rug the price with a monster sell** — their choice; the pool floor
  survives (the seed never leaves), sells stay open for everyone.
- **Launch a hundred scam coins** — each costs the submission fee plus
  the chain's asset cost; the site must label community coins loudly
  ("community coin — no validation") and keep the two tracks visually
  separate; the moderation key (the DEX's launchpad pin,
  `set_pool_buys_paused`, chunk 7) can pause any pool's BUYS on either
  track — sells never. The 1M-token minimum supply (v1.0.1, enforced
  at launch) and the gdx ≤ vx/2 cross-invariant keep the spam and
  dead-coin settings out of the parameter space.
- **Front-run** — same assumed ceiling as everywhere on this chain
  (see below); `min_tokens_out` / `min_xel_out` are on both trades.

**The degenerate edge, documented**: a single monster buy CAN drain a
coin's whole curve inventory (`out == yr` exactly). Such a coin
graduates and simply cannot migrate until a sell re-fills the
inventory (`"empty"`) — no funds are at risk, the curve stays open,
the state is honest.

**Generation-1 limitations, explicitly accepted (the audit's honest
bottom line)** — none of these are fixed by v1.0.1/v1.4.1; they are the
trade-off of the current VM's caller model and the permissionless
open-seeding design, and they BLOCK a mainnet cut until formally
accepted or addressed by a DEX v2:

- **Signer, not caller.** `get_caller()` returns the original
  transaction signer even inside a cross-contract call. The moderation
  hook therefore authenticates the pinned LAUNCHPAD WALLET, not the
  launchpad CONTRACT: anyone who can sign for that wallet can pause a
  pool's buys, and a factory-only gate is unexpressible. Practically,
  the moderation key is a dedicated wallet in the deployment runbook;
  the authorization gap is documented, not fixed.
- **Permissionless pool squatting.** `create_pool_open` lets ANYONE
  seed the one pool an asset will ever get (IX4). An attacker can
  observe a graduated coin and front-run its migration, planting their
  OWN pool for the asset — the factory's migrate then hits `"exists"`
  and the coin is stuck GRADUATED (its curve stays open; no funds
  are lost, but the intended migration is DoS'd per-asset, cheaply).
  v1.4.1's `nolpx`/`sameass` guards narrow the setup, not this risk.
  A DEX v2 with a launcher registry + `get_contract_caller()` is the
  real fix (the multi-year `out/` roadmap).
- **Hostile DEX pinning.** `set_dex_address` (factory admin, one-way)
  chooses the migration target. v1.0.1's `"baddex"` check proves the
  address is *callable at the pinned chunk* — a contract, not an EOA —
  but a malicious contract passing that check would still be accepted.
  Provenance is the deployment process (COMMUNITY_LAUNCH.md §10 + the
  runbook), not the contract.
- **Stale post-migration views (fixed).** v1.0.1 closes them:
  price/mcap/quotes return 0 once the curve is migrated.

**Admin powers on this track** (same philosophy as the launchpad's):
every fee/parameter is settable and hard-capped; the pause gates NEW
launches and NEW buys only; `withdraw_fees` is double-capped (accrued
AND uncommitted balance — the factory can never be made insolvent,
IC1). No admin entry writes a coin's status, reserves or inventory.

## Front-running — an assumed ceiling, documented (not a bug)

The XELIS mempool is public, like every blockchain mempool: a pending
swap can be observed and front-run (sandwich). This is NOT a VaultLaunch
or LaunchDEX defect — it is the platform's transparency model, and these
contracts accept it as a ceiling rather than pretend to solve it. What
the design does about it, honestly:

- **`min_out` slippage protection on EVERY swap** (both venues): a
  sandwiched trade reverts (`"slip"`) instead of silently filling at
  the manipulated price. The CLI quotes (`quote`, `get_amount_out_*`)
  exist to compute a sane `min_out` before you sign.
- **No commit-reveal, no private mempool, no MEV protection of any
  kind** is implemented or claimed.
- Mitigations users can take: set a tight `min_out`, split large
  orders, avoid trading right after visible migrations.
- If XELIS ever ships mempool privacy or batch ordering, the swap
  entries need no change to benefit from it.

## Permissions note for integrators

Transactions that cross-call
(`migrate` on either track, `sync_trust_to_dex`, and the DEX's
launchpad-only entries)
must carry the wallet's contract-call permission (XSWD "all" or an
allowlist). The contracts refuse early with `"txperm"` instead of
failing opaquely. Voters and traders NEVER need the permission:
report/support/swap entries make no cross-calls (D17).
