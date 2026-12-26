"""Destructive integration tests for a funded, disposable localhost devnet only."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.parse import urlparse

from mixer_relayer import (RelayerBackend, ZERO_ASSET, crypto, rpc_val_bytes,
                           val_addr, val_array, val_u8, val_u64)
from xvault.mixer_v6 import keygen, sign_ring

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk/mixer-v7"


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def wait_for(probe, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.35)
    raise TimeoutError("devnet did not reach expected state")


def local_rpc(name):
    url = os.environ[name]
    parsed = urlparse(url)
    check(parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
          and not parsed.username and parsed.path == "/json_rpc", "localhost RPC required")
    return url


def devnet(tmp):
    check(os.environ.get("MIXER_NETWORK") == "devnet", "set MIXER_NETWORK=devnet")
    auth = (os.environ["RELAYER_RPC_USER"], os.environ["RELAYER_RPC_PASS"])
    backend = RelayerBackend("00"*32, local_rpc("RELAYER_RPC_URL"), auth,
                             [local_rpc("DAEMON_URLS")], "devnet")
    node, wallet = backend.daemon_rpc, backend.wallet_rpc

    def guard():
        check(node("get_info")["network"] == wallet("get_network") == "devnet",
              "devnet required")

    def send(**action):
        guard()
        return wallet("build_transaction", dict(**action, broadcast=True, tx_as_hex=False),
                      timeout=60)["hash"]

    def logs(tx, expected=None):
        def read():
            try:
                return node("get_contract_logs", {"caller": tx})
            except RuntimeError:
                return None
        events = wait_for(read)
        errors = [e["value"]["err"]["message"] for e in events if e["type"] == "exit_error"]
        transfers = [(e["value"]["destination"], e["value"]["amount"],
                      e["value"]["asset"], e["value"]["contract"])
                     for e in events if e["type"] == "transfer"]
        if expected:
            check(errors == [expected] and not transfers, f"expected {expected}, got {errors}")
        else:
            check(not errors and {"type": "exit_code", "value": 0} in events,
                  f"contract execution failed: {errors}")
        return transfers

    def deploy(path, constructor):
        module = tmp / (path.stem + ".slxc")
        subprocess.run([os.environ.get("SILEX_CLI", "silex-cli"), "compile",
                        path, "-o", module], check=True)
        tx = send(deploy_contract=dict(contract=module.read_bytes().hex(),
                  invoke=dict(max_gas=10000000, deposits={}) if constructor else None))
        if constructor:
            logs(tx)
        else:
            def deployed():
                try:
                    return node("get_contract_module", {"contract": tx})["data"]["module"]
                except RuntimeError:
                    return None
            wait_for(deployed)
        return tx, module

    def invoke(contract, entry, params, amount=0, expected=None):
        deposits = {ZERO_ASSET: {"amount": amount}} if amount else {}
        tx = send(invoke_contract=dict(contract=contract, entry_id=entry,
                  parameters=params, deposits=deposits, max_gas=10000000, permission="none"))
        return logs(tx, expected)

    guard()
    genesis = node("get_block_at_topoheight", {"topoheight": 0})["hash"]
    ledger, _ = deploy(SDK / "DevnetLedger.slx", False)
    def balance(expected):
        value = node("get_contract_balance", {"contract": ledger, "asset": ZERO_ASSET})
        check(int(value["data"]) == expected, "incorrect contract balance")

    payer = wallet("get_address")
    vectors = json.loads(subprocess.check_output(
        ["cargo", "run", "--quiet", "--locked", "--example", "ledger_vectors", "--",
         ledger, payer, genesis, tmp], cwd=SDK))
    deposit, partial, full = (vectors[k] for k in ("deposit", "partial", "full"))
    recipient = partial[2]["value"]["value"]["value"]
    check(recipient != payer, "distinct recipient required")
    invoke(ledger, 2, deposit, 12345677, "depositproof")
    invoke(ledger, 2, deposit, 12345678)
    invoke(ledger, 2, deposit, 12345678, "duplicate")
    balance(12345678)
    redirected = partial.copy()
    redirected[2] = val_addr(payer)
    invoke(ledger, 3, redirected, expected="spendproof")
    invoke(ledger, 4, full, expected="spent")
    invoke(ledger, 3, vectors["wrong"], expected="spendproof")
    reused = partial.copy()
    reused[1] = deposit[0]
    invoke(ledger, 3, reused, expected="duplicate")
    for pos, reason in [(5, "spendproof"), (6, "spendproof"), (8, "validity"), (9, "range")]:
        changed = partial.copy()
        changed[pos] = vectors["internal"][pos]
        invoke(ledger, 3, changed, expected=reason)
    for pos, value, reason in [(3, 3000001, "spendproof"), (4, 100001, "spendproof"),
                               (3, 12345679, "payout"), (4, 12345678, "fee")]:
        changed = partial.copy()
        changed[pos] = val_u64(value)
        invoke(ledger, 3, changed, expected=reason)
    balance(12345678)
    paid = invoke(ledger, 3, partial)
    check(sorted(paid) == sorted([(recipient, 3000000, ZERO_ASSET, ledger),
                                  (payer, 100000, ZERO_ASSET, ledger)]), "partial split")
    balance(9245678)
    invoke(ledger, 3, partial, expected="spent")
    internal = vectors["internal"]
    check(internal[0] == partial[1] and full[0] == internal[1], "key rotation")
    check(not invoke(ledger, 3, internal), "unexpected public transfer")
    invoke(ledger, 3, internal, expected="spent")
    short = full.copy()
    short[2] = val_u64(9245677)
    invoke(ledger, 4, short, expected="spendproof")
    balance(9245678)
    check(invoke(ledger, 4, full) == [(recipient, 9245678, ZERO_ASSET, ledger)], "wrong change")
    invoke(ledger, 4, full, expected="spent")
    balance(0)
    print("Devnet ledger passed deposit binding, partial withdrawal, reward, encrypted handoff and final spend")

    v7, module = deploy(SDK / "OutputVerifier.slx", False)
    subprocess.run(["cargo", "run", "--locked", "--example", "check_output",
                    "--", module, genesis, v7, tmp], cwd=SDK, check=True)
    fixtures = sorted(tmp.glob("*.json"))
    check(len(fixtures) == 7, "missing proof fixtures")
    for fixture in fixtures:
        params = json.loads(fixture.read_text())
        check(params[0]["value"] == genesis and params[1]["value"] == v7, "wrong context")
        invoke(v7, 1, params)
    params[2]["value"] = "77"*32
    invoke(v7, 1, params, expected="ciphertext")
    print("V7 verifier accepted seven outputs and rejected a changed context")

    v6, _ = deploy(ROOT / "contracts/mixer/PrivacyMixerV6.slx", True)
    backend = RelayerBackend(v6, backend.wallet_url, auth, backend.daemon_urls, "devnet")
    keys = [keygen() for _ in range(5)]
    for _, pk in keys:
        invoke(v6, 11, [rpc_val_bytes(pk)], 100000000)
    check(backend.read_key("cnt:0") == 5, "wrong deposit count")
    unlock = backend.read_key("u:0:4")
    wait_for(lambda: node("get_info")["topoheight"] >= unlock, timeout=900)
    recipient = crypto.address_from_bytes(bytes([0]) + keygen()[1] + bytes([0]), False)
    indices = list(range(4))
    sig = sign_ring(bytes.fromhex(v6), 0, crypto.address_to_bytes(recipient),
                    indices, [p for _, p in keys[:4]], 0, keys[0][0], 4000000)
    proof = dict(denom_idx=0, ring_indices=indices, recipient=recipient,
                 responses=[r.hex() for r in sig.responses], c0=sig.c0.hex(),
                 key_image=sig.key_image.hex(), relayer_fee=4000000, not_before_topo=0)
    guard()
    paid = logs(backend.relay(proof)["tx_hash"])
    check(sorted(paid) == sorted([(recipient, 95700000, ZERO_ASSET, v6),
                                  (payer, 4000000, ZERO_ASSET, v6)]), "incorrect split")
    try:
        backend.relay(proof)
    except ValueError as exc:
        check("already spent" in str(exc), "unexpected relay error")
    else:
        raise RuntimeError("relay accepted duplicate")
    params = [val_u8(0), val_array([val_u64(i) for i in indices]),
              rpc_val_bytes(sig.key_image), rpc_val_bytes(sig.c0),
              val_array([rpc_val_bytes(r) for r in sig.responses]),
              val_addr(recipient), val_u64(4000000), val_u64(0)]
    invoke(v6, 12, params, expected="spent")
    check(backend.read_key("ns") == 1 and backend.read_key("bp") == 4000000,
          "incorrect spend or bounty count")
    print("V6 deposits, release, bounty and duplicate rejection passed")

    # Rehearse the observed V6.1 migration only with freshly created devnet notes.
    check(backend.read_key("pd") == 400000000, "wrong liabilities")
    check(invoke(v6, 24, [val_addr(payer), val_u64(400300000)]) ==
          [(payer, 400300000, ZERO_ASSET, v6)], "unexpected rescue flow")
    check(backend.read_key("em") and backend.read_key("pz"), "source still active")
    snapshot = [backend.read_key(f"pk:0:{i}") for i in range(5)]
    check(snapshot == [pk for _, pk in keys], "unexpected source keys")
    from blake3 import blake3
    check(backend.read_key("ki:" + blake3(sig.key_image).hexdigest()), "missing historical spend")
    claims, _ = deploy(SDK / "DevnetClaims.slx", True)
    def fund_args(public_keys):
        return [val_array([rpc_val_bytes(pk) for pk in public_keys]), rpc_val_bytes(sig.key_image)]
    funding = fund_args(snapshot)
    invoke(claims, 2, funding, 399999999, "reserve")
    invoke(claims, 2, fund_args(snapshot[:4] + [snapshot[0]]), 400000000, "duplicate")
    invoke(claims, 2, funding, 400000000)
    invoke(claims, 2, funding, expected="sealed")

    def claim_args(index, target=claims, fee=0):
        signed = sign_ring(bytes.fromhex(target), 0, crypto.address_to_bytes(recipient),
                           list(range(5)), snapshot, index, keys[index][0], fee)
        return [rpc_val_bytes(signed.key_image), rpc_val_bytes(signed.c0),
                val_array([rpc_val_bytes(r) for r in signed.responses]),
                val_addr(recipient), val_u64(fee)]

    invoke(claims, 3, claim_args(0), expected="spent")
    invoke(claims, 3, claim_args(1, v6), expected="badproof")
    changed = claim_args(1)
    changed[3] = val_addr(payer)
    invoke(claims, 3, changed, expected="badproof")
    changed = claim_args(1)
    changed[4] = val_u64(1)
    invoke(claims, 3, changed, expected="badproof")
    for index in range(1,5):
        fee = 4000000 if index == 1 else 0
        args = claim_args(index, fee=fee)
        expected = [(recipient, 100000000-fee, ZERO_ASSET, claims)]
        if fee:
            expected.append((payer, fee, ZERO_ASSET, claims))
        check(sorted(invoke(claims, 3, args)) == sorted(expected), "incorrect claim payout")
        invoke(claims, 3, args, expected="closed" if index == 4 else "spent")
        reserve = node("get_contract_balance", {"contract": claims, "asset": ZERO_ASSET})
        check(int(reserve["data"]) == (4-index)*100000000, "wrong remaining reserve")
    print("V6.1 devnet migration passed four claims, historical spend exclusion and reserve checks")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        devnet(Path(directory))
