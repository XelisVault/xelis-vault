# Privacy requirements for a production pool

## What the prototypes establish

V6.1 groups notes by denomination. Its normal release checks a sorted ring
of 4–32 eligible keys and records a spent key image. A ring of four gives
four candidate deposits at the protocol level. It gives no evidence that
four independent people participated. Emergency and delayed small-pool
exits can have just one candidate. Self-submission discloses the submitting
wallet. A relay sees the proof and public recipient.

DevnetLedger verifies conservation with native XELIS proofs. A move names
both keys and exposes the public outflow. Anyone who knows the initial
deposit can follow each move and subtract payouts and fees. Encrypting the
change, rotating keys and restoring a local backup do not remove this link.
Do not promote this fixture to a production mixer.

## Required behavior

Use one pool only once a reviewed membership and conservation proof can
authorize a spend without naming the consumed note. Include both requirements
in the same statement. An independent ring signature alongside a public
source ciphertext would still identify the input. Require a single-use
nullifier and bind the chain, contract, public amounts, destination, fee,
ordered outputs and eligibility rules to the authorization.

Keep variable public deposits and payouts clearly labelled. Exact amounts,
timing, wallet reuse and operator logs can correlate transactions even with
a valid membership proof. Show candidate count separately from unique user
count, which the protocol cannot measure. Never silently reduce the ring
size to one or present an emergency exit as private.

## Before accepting funds

- Verify the full transaction, events, storage changes and relay request on
  devnet with independent test wallets. They must not disclose a signer index,
  the selected input ciphertext or a persistent wallet key as a note ID.
- Test concurrent redemption, wrong contract and network, mismatched proofs,
  malformed outputs, fee changes, rollback after a failed transfer and
  restoration from a backup before submission.
- Have the complete spending protocol and its implementation independently
  reviewed. Exercise the reviewed build on public testnet before deployment.
- Keep V6.1 liabilities separate. The emergency rescue moved the pool balance
  without cancelling outstanding notes. A new deployment must not silently
  treat those funds as unencumbered liquidity or require posting old secrets.
