# Running a V6.1 relay

The original mainnet V6.1 deployment is retired following the rescue at
topoheight 10666922. The relay rejects that contract before wallet access.
Other deployments must report emergency mode as explicitly false.

Run one instance of scripts/mixer_relayer.py per dedicated wallet. Install
the Python SDK dependencies first. Set MIXER_NETWORK to devnet, testnet or
mainnet (legacy default), MIXER_CONTRACT to the matching V6.1 deployment
hash, DAEMON_URLS to a comma-separated list on that network and
RELAYER_RPC_URL to the private wallet JSON RPC. Supply RELAYER_RPC_USER
and RELAYER_RPC_PASS locally. Expose only the relay through HTTPS, never
the wallet. The HTTP health endpoint exposes the relay address and balance.
Keep the bind address on loopback behind a rate-limiting reverse proxy.

A signed proof can be submitted by any operator. The contract pays the
authorized fee once to the first successful eligible caller. Another caller
may have already spent the note by the time a competing transaction executes.
Budget for lost gas. A relay suppresses repeat submissions locally for 120
seconds, including uncertain wallet timeouts. This cache is process-local
and does not replace on-chain spent checks. Check the note before retrying.

For local tests run python3 tests/test_relay_submission.py. These tests use
real signatures and mock RPC responses. No network or wallet is needed.
V7 output proofs are experimental and cannot be submitted through this API.
