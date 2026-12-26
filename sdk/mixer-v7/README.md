# Experimental V7 output proofs

Run `cargo test --locked` in this directory. The pinned XELIS revision is
[db59b5c](https://github.com/xelis-project/xelis-blockchain/tree/db59b5c246ab0e40386d6c241dcd77f0aea84b10/xelis_common/src/contract/opaque/crypto/proofs).
No deployed contract consumes these proofs.

## Integration contract

1. Generate independent, disposable sender and destination viewing keys. Both
   holders can decrypt the amount. Publishing a persistent wallet public key
   would link outputs. Viewing keys are separate from spending authority.
2. Generate an independent Pedersen opening for each output. Use
   `dest.encrypt_with_opening(amount, &opening)` and
   `sender.decrypt_handle(&opening)` to prepare all public statements first.
   Never transmit the opening to a relayer.
3. Before proving, define a canonical spend encoding shared with Silex. Bind
   asset, ordered input references and nullifiers, public payout, recipient,
   relayer and fee, timing, output count and ordered output statements including
   ownership keys. Recompute the digest independently during verification.
   The SDK takes this digest as input. It cannot enforce its contents.
4. Rebuild the transcript exactly as in lib.rs. Verify ciphertext validity
   first and the 64-bit range proof second on the same transcript and
   commitment. The VM harness also checks XVM opaque JSON and verifier execution.
   Wallet RPC and stateful chain execution still require integration tests.

## Release blockers

A valid output can be generated without any funds. Require independent input
authorization, membership, value conservation including fees, and atomic
nullifier checks before any state change or payout. A 64-bit bound alone
does not enforce pool limits. Test duplicate inputs and concurrent spends.

Decryption tests compare group points. A wallet still needs an authenticated
encrypted note backup containing the amount and opening, with a restore test
before submission. Never persist plaintext secrets in browser logs.

Measure transaction size and gas on a local VM, test failed payout rollback,
and obtain independent protocol and implementation review before real funds.

## Reproduce the XVM checks

Use Silex CLI for XELIS v1.25.0 and set DEVNET_GENESIS to the 64 hex
characters returned by get_block_at_topoheight at topoheight 0.

```sh
silex-cli compile OutputVerifier.slx -o target/output.slxc
cargo run --locked --example check_output -- target/output.slxc "$DEVNET_GENESIS"
```

Run cargo test first to create target. This checks seven amounts against
one valid and six invalid statements each. The VM uses MockStorageProvider.
The verifier has no deposits, state transitions or withdrawals. Do not deploy
it as a pool. Wallet arithmetic accepts exact positive amounts through the
supply limit with eight decimals. A deployment still needs explicit minimums,
fee rules and a strategy for small change. Public funding and withdrawal
amounts can be correlated even if internal amounts are encrypted.

## Local chain regression suite

Run only with an isolated, disposable XELIS devnet and a funded devnet wallet.
The test broadcasts real local transactions, burns deployment fees, sends
test funds to an ephemeral recipient and rehearses four V6.1 claims.
Use fresh chain data and at least 20 devnet XEL. Keep P2P disabled.
Install the Python SDK dependencies, Cargo and silex-cli. Set MIXER_NETWORK
to devnet, DAEMON_URLS and RELAYER_RPC_URL to the respective single
http://127.0.0.1:PORT/json_rpc endpoints, and RELAYER_RPC_USER and
RELAYER_RPC_PASS to temporary wallet RPC credentials. SILEX_CLI can specify
the compiler path. Run from the repository root with:

```sh
python3 scripts/mixer_devnet.py
```

The script first deploys DevnetLedger.slx, an accounting fixture that
rejects mainnet callers. It checks a 0.12345678 XEL deposit against a native
BalanceProof, spends 0.03 XEL plus a 0.001 XEL caller reward, transfers
the encrypted remainder to another key without public payment and then
withdraws 0.09245678 XEL. It checks transfer destinations, asset, originating
contract and actual balances. Negative cases cover mismatched deposits,
key reuse, redirected recipients, modified fees, overstated change, swapped
proofs, premature or repeated withdrawals and incorrect final amounts.

The fixture uses CommitmentEqualityProof JSON to construct a BalanceProof
for deposit and closure. During a move the VM subtracts the authorized
payout and bounty from the stored ciphertext. It checks equality with
the new output commitment, validates both decryption handles and verifies
a 64-bit range proof. Successful moves consume the input and reserve a fresh
key permanently. The fixture accepts one output, including a zero-valued
one. Close the note directly for a full withdrawal. A zero-valued output
has no redeemable value.

The devnet example writes an authenticated XChaCha20-Poly1305 backup,
drops the original change key and uses the restored key for the next move.
The header contains a version and public note key. The encrypted body holds
the private note key and atomic amount. Restoration requires a separate
random 32-byte recovery key, the original genesis hash, contract ID and
output ciphertext. The test keeps the recovery key in memory and discards
it on exit. Never use this example as a persistent wallet. The SDK helper
does not check whether a restored note is still live.

**Privacy boundary.** Each transaction identifies both the consumed and
created keys. Observers can infer change from the public deposit, payout
and bounty. A fresh key and ciphertext do not provide an anonymity set.
The recipient address argument remains public even when payout is zero.
Keep this fixture separate from production contracts.

The script then compiles and deploys a fresh V7 verifier, generates seven public
test vectors, checks their successful execution, and changes the spend digest
to verify rejection. It then deploys **V6**, makes five deposits, waits for
unlock and checks a relayed release, fee and rejection of the same proof at
both the relay and contract. The V7 verifier never receives funds. Test
vectors use known amounts and ephemeral keys. Never use them for real notes.

## V6.1 migration rehearsal

The last stage of scripts/mixer_devnet.py reproduces the five 1 XEL
deposits, one withdrawal and 4.003 XEL rescue using disposable devnet
keys. It funds a separate DevnetClaims contract with exactly 4 XEL.
The 0.003 XEL surplus is excluded. No new V7 deposits finance old claims.

The initializer supplies all five public keys in original order and the
historical spent key image. The fixture trusts the initializer for this
step. It seals that state once, with no administrator withdrawal. Each
claim uses a fresh V6.1 signature for the claims contract over all five
keys. A historical spend, old-contract signature, changed destination,
changed fee, repeated funding or repeated claim must fail. A successful
claim pays exactly 1 XEL total, including any signed relay fee. The test
checks the reserve after every payment. The fixture rejects mainnet callers.

Run `python3 scripts/check_mixer_migration.py` from the repository root to
cross-check the public historical proof, spent marker and remaining liability
with two mainnet RPC endpoints. The script emits a SHA-256 digest over the
raw contract ID, five ordered public keys and historical image. It uses no
wallet and signs nothing. A match is a point-in-time consistency check only.
It cannot attest to custody of the rescued funds or identify note owners.

A production claim process must bind the independently verified snapshot
before funding, confirm custody and reserve availability, and prevent dual
payment across deployments. Never request old note secrets from users.
