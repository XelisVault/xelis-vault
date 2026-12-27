# PrivacyMixer V6.2.1 — mainnet

This release was deployed at mainnet topoheight 10,675,118. [Inspect the contract](https://explorer.xelis.io/?tab=contract#contract=1ad2e6be4e99cbfa5fceb116c3cc68b2902954a26d78c0ac47f6b15e5b4fd37d) or check [the deployment record](mainnet.json).
For the existing deployment, load `source releases/mixer-v6.2/mainnet.env` from the repository root. Skip the deployment commands below. The wallet and daemon endpoints must be configured separately. See the [manual and automatic relay guide](RELAIS.md). Independent review and public testnet validation remain outstanding.

This package contains Silex source, compiled binary, ABI, module JSON, the local
operator CLI, V6-compatible ring signer and HTTP relay. It targets XELIS 1.25.0.
No contract is activated by extracting this archive. There is no proxy upgrade
key. Each new deployment has a different ID and an independent reserve.

## Trust and operational limits

- The deployer controls fees already earned, permanent deposit retirement,
  and **emergency movement of up to the entire reserve**. Announce this
  custody risk before accepting funds. Use a new dedicated wallet. Never
  reuse a recovery phrase exposed in chat or put it in this directory.
- Fixed denominations are 1, 10, 100 and 1000 XEL. Protocol fee is 30 basis points.
  Relay rewards are signed and capped at the smaller of 25% and 1 XEL.
  Network fees are separate. Pool indices 0 through 3 follow the order above.
  Keep the V6.2.0 client for its notes. V6.2.1 rejects that format because
  the pool indices changed.
- Deposit unlock takes 120 topoheights. Normal rings contain 4–32 eligible
  keys. Pools with fewer than four deposits permit smaller rings after
  518400 additional topoheights. Emergency mode immediately permits small
  rings. A one-member ring identifies the deposit. Public amount, timing,
  caller and recipient may link transactions. Ring size is not a user count.
- An encrypted note is a bearer credential. A backup alone does not ensure
  redemption if reserves have been evacuated. Do not mix old V6.1 notes or
  their backing with V6.2. This package has no V6.1 import or V7 support.
- No independent audit or public testnet certification is included. Check the
  same release on public testnet with independent wallets before real deposits.

## Local setup

Run from the root of the extracted package with Python 3.12. Start a synced
local daemon and a dedicated local wallet on the same network with wallet RPC
authentication. Never expose the wallet RPC port. Export RELAYER_RPC_USER and
RELAYER_RPC_PASS from a local secret manager. These are RPC credentials,
never a wallet seed. Override the sample localhost ports as needed.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r releases/mixer-v6.2/requirements.txt
export DAEMON_URLS=http://127.0.0.1:8080/json_rpc
export RELAYER_RPC_URL=http://127.0.0.1:8081/json_rpc
export MIXER_NETWORK=testnet
python scripts/mixer62.py --network "$MIXER_NETWORK" deploy
```

Without --send the CLI checks configuration and previews the action. It does
not sign, simulate or reserve a nonce. With --send the connected wallet signs
and broadcasts immediately. A deployment consumes the chain's deployment
charge and network fees. Verify the printed contract on the explorer and wait
for finality. Repeat on mainnet only after changing both local services and
MIXER_NETWORK to mainnet. For mainnet deployment, set MIXER_DEPLOYER to the
dedicated public administrator address. Verify daemon freshness separately. The CLI rejects network mismatches.

```sh
python scripts/mixer62.py --network "$MIXER_NETWORK" --send deploy
# Set MIXER_CONTRACT to the verified deployment ID printed above.
python scripts/mixer62.py --network "$MIXER_NETWORK" status
python scripts/mixer62.py --network "$MIXER_NETWORK" --send deposit 1 my-note.xv62
python scripts/mixer62.py --network "$MIXER_NETWORK" --send withdraw my-note.xv62 "$RECIPIENT"
```

The note password is entered locally. Backup uses scrypt and AES-256-GCM,
exclusive file creation and a read-back check before sending. Save the file
and password separately. A failed deposit can leave an unfunded backup.
Check the transaction and note before retrying. Never publish a backup.
Withdraw always uses the deployment and network embedded in the authenticated
note. The CLI self-submits through the selected wallet, publicly identifying
that wallet. It never silently reduces a ring below four. A deliberate small
exit needs --small-exit after the recipient.

## Replacing the contract

1. Deploy the new build separately. Verify its module, entry IDs, fee rules,
   network and wallet ownership. Test deposit and withdrawal before directing
   users to it. Archive the old CLI and module with the old ID.
2. Update MIXER_CONTRACT for new deposits. Start a dedicated relay instance
   per deployment using MIXER_VERSION=6.2, MIXER_NETWORK, MIXER_CONTRACT,
   the RPC variables above and a distinct BIND_PORT. Run
   `python scripts/mixer_relayer.py`. Use a separate funded relay wallet.
   Keep the old relay available for old notes. The public website has its
   own disabled V6.1 bindings. Changing these variables does not activate it.
3. Run the operator action `retire_deposits` against the **old** contract
   after verifying its ID. Retirement is permanent. It leaves normal exit
   rules and fee collection in place. Never use emergency rescue as a
   routine upgrade. No balance or credentials move automatically.
4. For a different ABI retain this release for V6.2 notes and add a separate
   client for the new version. The CLI checks the full deployed module before
   any action. Do not bypass this check by editing a note.

## Emergency procedure

Use the same CLI with --contract ID and --network before the action. Amounts
below are atomic integers (100000000 per XEL). Preview first. Add --send
before the action only when ready.

- `schedule_rescue DESTINATION ATOMIC` permanently closes deposits and opens
  immediate exits. It records the exact amount, address and earliest execution
  topoheight under rescue_amount, rescue_to and rescue_at. Wait 17280
  topoheights, approximately 24 hours at 5 seconds each. It is not a wall clock.
- `cancel_rescue` cancels only the transfer. Deposits stay closed and emergency
  exit rules persist. `emergency_rescue DESTINATION ATOMIC` requires the same
  owner, destination and amount after the delay. If users have withdrawn and
  the balance no longer covers the amount, cancel and reschedule.
- A deficit blocks all withdrawals without consuming notes. The HTTP relay
  refuses emergency mode. `restore_reserve ATOMIC` accepts exactly the
  missing principal and creates no note. Self-release remains available
  when fully funded. Fees are limited to earned surplus via `claim_fees ATOMIC`.
- `renounce_ownership` irreversibly disables administration, including rescue
  and retirement. It rejects a pending rescue. The fixed fee recipient retains
  its right to accrued fees.

## Rebuild and verify

```sh
cd releases/mixer-v6.2
silex-cli compile PrivacyMixerV62.slx -o rebuilt.slxc
cmp PrivacyMixerV62.slxc rebuilt.slxc
shasum -a 256 -c bytecode.sha256
```

The devnet suite in scripts/mixer62_devnet.py is destructive on a disposable
local devnet. Set MIXER_SECOND_RPC_URL to the loopback RPC of another funded
disposable devnet wallet with the same local RPC credentials to test non-owner
permissions. Use fresh wallets with at least 1200 devnet XEL in the primary wallet. It rejects other
networks. The time-accelerated test variant is generated in temporary storage
and never included in the release binary.
