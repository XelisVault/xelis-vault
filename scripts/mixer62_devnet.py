"""Destructive integration tests for a funded, disposable localhost devnet only."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import secrets
import time
from urllib.parse import urlparse

from mixer_relayer import (RelayerBackend, ZERO_ASSET, crypto, rpc_val_bytes,
                           val_addr, val_array, val_u8, val_u64)
from xvault.mixer_v6 import keygen, sign_ring

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "releases/mixer-v6.2"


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
    source = SDK / "PrivacyMixerV62.slx"
    owner = wallet("get_address")
    recipient = crypto.address_from_bytes(bytes([0])+keygen()[1]+bytes([0]), False)
    first, binary = deploy(source, True)
    check(binary.read_bytes() == source.with_suffix(".slxc").read_bytes(), "binary differs")
    second, _ = deploy(source, True)
    deployed = node("get_contract_module", {"contract": first})["data"]
    check(deployed == json.loads((SDK / "PrivacyMixerV62.module.json").read_text()), "module mismatch")
    def reader(c):
        return RelayerBackend(c, backend.wallet_url, auth, backend.daemon_urls, "devnet")
    r = reader(first)
    other = None
    if os.environ.get("MIXER_SECOND_RPC_URL"):
        other = RelayerBackend(first, local_rpc("MIXER_SECOND_RPC_URL"), auth,
                               backend.daemon_urls, "devnet")
        check(other.wallet_rpc("get_network") == "devnet", "second wallet network")
        recipient = other.wallet_rpc("get_address")
        check(recipient != owner, "distinct wallets required")
        for entry, params in [(13, []), (27, [val_addr(recipient), val_u64(1)]),
                              (29, []), (30, [val_addr(recipient), val_u64(1)]), (32, [])]:
            guard()
            action = dict(contract=first, entry_id=entry, parameters=params,
                          deposits={}, max_gas=10000000, permission="none")
            tx = other.wallet_rpc("build_transaction", dict(invoke_contract=action,
                                  broadcast=True, tx_as_hex=False), timeout=60)
            logs(tx["hash"], "notauth")
        check(r.read_key("pz") is False and r.read_key("em") is False, "admin state")
        print("Five non-owner administration requests rejected on devnet")
    def deposit(c, pk, amount, error=None):
        invoke(c, 11, [rpc_val_bytes(pk)], amount, error)
    def proof(c, pairs, denom, fee=0, pos=0):
        indices = list(range(len(pairs)))
        sig = sign_ring(bytes.fromhex(c), denom, crypto.address_to_bytes(recipient),
                        indices, [p for _,p in pairs], pos, pairs[pos][0], fee)
        return [val_u8(denom),val_array([val_u64(i) for i in indices]),
                rpc_val_bytes(sig.key_image),rpc_val_bytes(sig.c0),
                val_array([rpc_val_bytes(b) for b in sig.responses]),
                val_addr(recipient),val_u64(fee),val_u64(0)]
    keys = [keygen() for _ in range(4)]
    for _,pk in keys:
        deposit(first,pk,100000000)
    deposit(first,keys[0][1],100000000,"duppk")
    deposit(first,keygen()[1],100000001,"baddenom")
    signed = proof(first,keys,0,4000000)
    invoke(first,12,signed,expected="locked")
    invoke(first,12,proof(first,keys,0,25000001),expected="highfee")
    invoke(first,14,[val_u64(1)],expected="badamt")
    invoke(first,13,[])
    deposit(first,keygen()[1],100000000,"paused")
    for _,pk in keys:
        deposit(second,pk,100000000)
    wait_for(lambda: node("get_info")["topoheight"] >= reader(second).read_key("u:0:3"))
    invoke(second,12,signed,expected="badproof")
    paid = invoke(first,12,signed)
    check(sorted(paid)==sorted([(recipient,95700000,ZERO_ASSET,first),
                                (owner,4000000,ZERO_ASSET,first)]), "release split")
    invoke(first,12,signed,expected="spent")
    invoke(first,14,[val_u64(300001)],expected="badamt")
    invoke(first,14,[val_u64(300000)])
    check(r.read_key("pd")==300000000 and r.read_key("fo")==0,"liabilities")
    print("Two deployments, identical bytecode, cooldown, retirement, fee cap and replay checks passed")
    pay = [val_addr(owner),val_u64(100000000)]
    invoke(first,30,pay,expected="unscheduled")
    invoke(first,27,pay)
    invoke(first,30,pay,expected="early")
    invoke(first,27,pay,expected="scheduled")
    invoke(first,32,[],expected="scheduled")
    invoke(first,30,[val_addr(recipient),val_u64(100000000)],expected="mismatch")
    invoke(first,29,[])
    invoke(first,30,pay,expected="unscheduled")
    invoke(first,32,[])
    invoke(first,27,pay,expected="renounced")
    invoke(first,12,proof(first,keys,0,pos=1))
    import mixer62
    from unittest.mock import patch
    import sys
    password = secrets.token_urlsafe(24)
    backup = str(tmp / "change.xv62")
    def cli(*args):
        with patch.object(sys, "argv", ["mixer62", "--network", "devnet", *args]), patch(
                "getpass.getpass", return_value=password):
            mixer62.main()
    cli("deploy")
    cli("--send", "deploy")
    cli("--contract", second, "deposit", "1", backup)
    cli("--contract", second, "--send", "deposit", "1", backup)
    wait_for(lambda: reader(second).read_key("cnt:0") == 5)
    wait_for(lambda: node("get_info")["topoheight"] >= reader(second).read_key("u:0:4"))
    cli("--contract", first, "--send", "withdraw", backup, recipient)
    check(reader(second).read_key("ns") == 1, "wrong note routing")
    relay = reader(second)
    relay.is_v62 = True
    relay.denoms = mixer62.VALUES
    params = proof(second,keys,0,4000000,pos=2)
    payload = dict(denom_idx=0, ring_indices=[0,1,2,3], recipient=recipient,
                   key_image=params[2]["value"], c0=params[3]["value"],
                   responses=[v["value"] for v in params[4]["value"]],
                   relayer_fee=4000000, not_before_topo=0)
    paid = logs(relay.relay(payload)["tx_hash"])
    check(sorted(paid)==sorted([(recipient,95700000,ZERO_ASSET,second),
                                (owner,4000000,ZERO_ASSET,second)]), "relay split")
    print("CLI dry run, encrypted backup, original contract routing and relay passed")
    print("Production delay, cancel, destination binding, renunciation and continued exits passed")
    pools, _ = deploy(source, True)
    pool_reader = reader(pools)
    deposit(pools, keygen()[1], 10000000, "baddenom")
    notes = [keygen() for _ in range(4)]
    for idx, (_, pk) in enumerate(notes):
        deposit(pools, pk, 10**(8+idx))
        check(pool_reader.read_key(f"cnt:{idx}") == 1, "wrong pool")
    invoke(pools, 27, pay)
    wait_for(lambda: node("get_info")["topoheight"] >= pool_reader.read_key("u:3:0"))
    for idx, note in enumerate(notes):
        paid = invoke(pools, 12, proof(pools, [note], idx))
        check(paid == [(recipient, 997 * 10**(5+idx), ZERO_ASSET, pools)], "wrong payout")
    check(pool_reader.read_key("pd") == 0, "pending balance")
    print("All four deposits and emergency exits passed, 0.1 XEL rejected")
    # Exercise normal withdrawals at each relay gas tier on the release binary.
    large, _ = deploy(source, True)
    runner = reader(large)
    runner.is_v62 = True
    runner.denoms = mixer62.VALUES
    group = [keygen() for _ in range(32)]
    for _, pk in group:
        deposit(large, pk, 100000000)
    wait_for(lambda: node("get_info")["topoheight"] >= runner.read_key("u:0:31"))
    from mixer_relayer import fee_and_gas_for_ring
    for spent, size in enumerate((4, 8, 16, 32), 1):
        fee, _ = fee_and_gas_for_ring(size)
        args = proof(large, group[:size], 0, fee, pos=size-1)
        request = dict(denom_idx=0, ring_indices=list(range(size)), recipient=recipient,
                       key_image=args[2]["value"], c0=args[3]["value"],
                       responses=[v["value"] for v in args[4]["value"]],
                       relayer_fee=fee, not_before_topo=0)
        paid = logs(runner.relay(request)["tx_hash"])
        check(sorted(paid) == sorted([(recipient, 99700000-fee, ZERO_ASSET, large),
                                     (owner, fee, ZERO_ASSET, large)]), "relay payouts")
        check(runner.read_key("pd") == (32-spent)*100000000, "principal")
        check(runner.read_key("fo") == spent*300000, "fee accounting")
        print(f"Normal relay withdrawal with {size} members passed")
    # Change only time constants to exercise long waiting periods on an ephemeral chain.
    fast = tmp/"Fast.slx"
    fast.write_text(source.read_text().replace("= 17280\n","= 35\n")
                    .replace("= 518400\n","= 20\n").replace("= 120\n","= 15\n"))
    c,_ = deploy(fast, True)
    rs = reader(c)
    small,big = [keygen()],[keygen()]
    deposit(c,small[0][1],100000000)
    deposit(c,big[0][1],1000000000)
    wait_for(lambda: node("get_info")["topoheight"] >= rs.read_key("u:0:0")+20)
    invoke(c,12,proof(c,small,0))
    amount = 1000000000
    args = [val_addr(owner),val_u64(amount)]
    invoke(c,27,args)
    wait_for(lambda: node("get_info")["topoheight"] >= rs.read_key("rescue_at"))
    invoke(c,30,args)
    invoke(c,30,args,expected="unscheduled")
    signed = proof(c,big,1)
    invoke(c,12,signed,expected="insolvent")
    check(rs.read_key("ns")==1,"spent without funds")
    missing = amount-int(node("get_contract_balance",{"contract":c,"asset":ZERO_ASSET})["data"])
    invoke(c,31,[],missing-1,"deficit")
    invoke(c,31,[],missing+1,"deficit")
    invoke(c,31,[],missing)
    invoke(c,12,signed)
    check(rs.read_key("pd")==0,"restoration")
    print("Accelerated rescue, blocked unfunded withdrawal, exact reserve restoration and retry passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        devnet(Path(directory))
