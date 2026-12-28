# XelisVault Core v19 — Testnet & Mainnet Launch Runbook

End-to-end operational checklist to take **xUSD + VLT Core v19** (`VLTAsset`, `StakedOracle v3`, `VaultEngine v5`, `FeeRouter`, `Governance v3`, `VaultChat v2.0.1`) from green CI to production mainnet.

---

## 1. Pre-flight verification (local / CI)

Every gate must be green before deploying anywhere:

```bash
python3 scripts/check_structure.py
python3 scripts/lint_silex.py
python3 scripts/verify_chunk_ids.py
SILEX_CLI=/path/to/silex-cli python3 scripts/silex_compile_check.py
python3 scripts/verify_core_parity.py
pytest tests -q
cargo test --locked --manifest-path sdk/xvm-tests/Cargo.toml
```

---

## 2. Dry-run & Testnet full rehearsal

1. Copy `deployments/genesis-plan.example.json` to `deployments/genesis-testnet.json` and fill real `xet:...` addresses (sum of all allocations `<= 10,000,000 VLT`).
2. Validate the plan with zero RPC writes:
   ```bash
   python3 scripts/deploy_core.py --network testnet \
     --genesis-plan deployments/genesis-testnet.json \
     --guardians xet:G1,xet:G2,xet:G3 --guardian-quorum 2 \
     --dry-run --compile-check
   ```
3. Run the resumable deployer against your local `xelis_wallet --rpc-server` on testnet:
   ```bash
   python3 scripts/deploy_core.py --network testnet \
     --genesis-plan deployments/genesis-testnet.json
   ```
   Every confirmed step is saved atomically to `deployments/testnet-core.json`. Re-running safely resumes from the last incomplete step.
4. Inspect live on-chain health:
   ```bash
   PYTHONPATH=sdk/xvault python3 -m xvault.cli core status --state deployments/testnet-core.json
   ```

---

## 3. Multi-operator `StakedOracle v3` feeders

Run **at least 3–5 independent operators** (distinct machines, hot feeder keys separated from cold stake keys via `set_feeder()`):

```bash
# On each operator server (hot feeder wallet only, never cold stake key):
python3 scripts/oracle_feeder.py \
  --network testnet \
  --state deployments/testnet-core.json \
  --feed-id 0 \
  --max-spread-bps 500 \
  --min-sources 2 \
  --auto-aggregate \
  --poll-seconds 15
```

Recommended systemd unit highlights:
- `Restart=always`, `RestartSec=10`
- Pass `XELIS_WALLET_URL`, `XELIS_WALLET_USER`, `XELIS_WALLET_PASS` via a `0600` `EnvironmentFile` (never on the command line or in git).
- Fund each oracle contract with spare XEL via `fund_rewards()` so native `ScheduledExecution` auto-aggregation pays its own gas.

---

## 4. Liquidation keeper & revenue hygiene monitor

Run a keeper (`vault_keeper.py`) plus a read-only alerting monitor:

```bash
# Read-only health monitor (NO wallet needed):
python3 scripts/vault_keeper.py \
  --network testnet \
  --state deployments/testnet-core.json \
  --status-only \
  --webhook-url "$XVAULT_ALERT_WEBHOOK"

# Active liquidation + fee-distribution keeper:
python3 scripts/vault_keeper.py \
  --network testnet \
  --state deployments/testnet-core.json \
  --poll-seconds 20
```

Triggers `liquidate(vid)` (earning `keeper_tip_bps`), `VaultEngine.flush_fees()`, `StakedOracle.flush_fees()`, `FeeRouter.distribute()`, and `Governance.sync_rewards()`.

---

## 5. Seed secondary DEX liquidity (`xUSD/XEL` & `VLT/XEL`)

`xUSD` holds its $1 peg through arbitrage between the DEX and `VaultEngine.redeem()`:
- **xUSD < $1**: arbitrageur buys `xUSD` on `LaunchDEX`, calls `VaultEngine.redeem()` against lowest-CR vaults (`BTreeStore`).
- **xUSD > $1**: arbitrageur opens/borrows from a vault and sells `xUSD` into the pool.

Before opening to public users:
- Seed an **`xUSD/XEL`** pool and a **`VLT/XEL`** pool via `LaunchDEX.create_pool_open` (permanent anti-rug seed floor).
- Verify spot price, swap slippage, and `min_xel_out` redemption profitability end-to-end.

---

## 6. Testnet stress drills (required before audit/mainnet)

1. Simulate a sharp XEL price drop → verify `StakedOracle` circuit breaker & `VaultEngine` Recovery Mode.
2. Empty the Stability Pool → verify O(1) redistribution keeps total debt balanced.
3. Run multi-vault `redeem()` through `BTreeStore` → calibrate real `max_gas` on `testnet-node.xelis.io`.
4. Kill 1 feeder → verify remaining operators still aggregate cleanly via median + `ScheduledExecution`.
5. Run a full Governance proposal lifecycle (`stake → propose → vote → queue_proposal → execute_proposal`).
6. Exercise Guardian emergency multisig (`GOP_EMERGENCY_PAUSE`, `GOP_PAUSE_FEED`, `GOP_GLOBAL_SHUTDOWN`).

---

## 7. Independent audit & irreversible mainnet cutover

1. Complete an independent external security audit of the 6 Core v19 contracts and publish the report + bug bounty.
2. Add **3–7 independent hardware/cold Guardian wallets** to `Governance` and raise the quorum to `>= 2` (or `ceil(2/3)` for critical ops) **before** locking.
3. Deploy mainnet with `--network mainnet --confirm-mainnet`, verify every contract & wiring invariant via `core status`.
4. Execute **irreversible** finalization only after double-checking all addresses and balances:
   ```bash
   python3 scripts/deploy_core.py --network mainnet \
     --confirm-mainnet \
     --genesis-plan deployments/genesis-mainnet.json \
     --finalize-genesis \
     --lock-governance
   ```
5. Publish `deployments/mainnet-core.json`, bytecode SHA-256 hashes, and switch `XelisVault-website` contract pins away from legacy `v12R`.
