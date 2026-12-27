"""XelisVault V6.2 operator and local note CLI. Broadcast requires --send."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlparse

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from mixer_relayer import (ZERO_ASSET, RelayerBackend, crypto, rpc_val_bytes, val_addr,
                           val_array, val_u8, val_u64)
from xvault.mixer_v6 import (keygen, scalar_encode, scalar_decode, point_encode, point_mul,
                             G, sign_ring, verify_ring, select_decoys)

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "releases/mixer-v6.2"
BASE = DIR / "PrivacyMixerV62"
LABELS = ("1", "10", "100", "1000")
VALUES = tuple(int(label) * 100000000 for label in LABELS)
MAGIC = b"XV621NOTE1"


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def note_cipher(password, salt):
    check(len(password) >= 16, "Use a unique passphrase of at least 16 characters")
    return AESGCM(Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password.encode()))


def save(path, password, network, contract, denom):
    check(denom in range(len(VALUES)), "Invalid pool")
    secret, pub = keygen()
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    header = MAGIC + salt + nonce
    data = json.dumps([network, contract, denom, scalar_encode(secret).hex()]).encode()
    encrypted = header + note_cipher(password, salt).encrypt(nonce, data, header)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
        file.write(encrypted)
        file.flush()
        os.fsync(file.fileno())
    check(load(path, password, network)[3] == pub, "Backup verification failed")
    return pub


def load(path, password, network):
    data = Path(path).read_bytes()
    check(data.startswith(MAGIC) and 80 < len(data) < 1024, "Invalid note")
    n = len(MAGIC)
    cipher = note_cipher(password, data[n:n+16])
    raw = cipher.decrypt(data[n+16:n+28], data[n+28:], data[:n+28])
    net, contract, denom, secret = json.loads(raw)
    check(network == net and denom in range(len(VALUES)), "Note network or pool mismatch")
    sk = scalar_decode(bytes.fromhex(secret))
    return contract, denom, sk, point_encode(point_mul(sk, G))


def backend(network, contract):
    check(re.fullmatch("[0-9a-f]{64}", contract), "Invalid contract ID")
    urls = [os.environ["DAEMON_URLS"].split(",")[0]]
    wallet = os.environ["RELAYER_RPC_URL"]
    for url in (wallet, *urls):
        parsed = urlparse(url)
        check(parsed.hostname in ("127.0.0.1", "::1", "localhost") and
              parsed.scheme == "http" and parsed.path == "/json_rpc" and not parsed.username,
              "Use local authenticated wallet and local daemon RPC")
    auth = (os.environ["RELAYER_RPC_USER"], os.environ["RELAYER_RPC_PASS"])
    check(all(auth), "Missing local wallet RPC credentials")
    b = RelayerBackend(contract, wallet, auth, urls, network)
    check(b.daemon_rpc("get_info")["network"] == b.wallet_rpc("get_network") == network,
          "Network mismatch")
    return b


def check_module(b):
    deployed = b.daemon_rpc("get_contract_module", {"contract": b.contract})
    check(deployed["data"] == json.loads(BASE.with_suffix(".module.json").read_text()),
          "Contract is not this V6.2 build")
    check(b.read_key("version") == "PrivacyMixer v6.2.1", "Constructor not verified")


def check_mainnet_deployer(b):
    expected = os.environ.get("MIXER_DEPLOYER", "").strip()
    check(expected and crypto.address_to_bytes(expected)[0] == 1,
          "Set MIXER_DEPLOYER to the dedicated public mainnet address")
    check(b.wallet_rpc("get_address") == expected, "Unexpected deployment wallet")
    info = b.daemon_rpc("get_info")
    check(info["network"] == b.wallet_rpc("get_network") == "mainnet", "Network mismatch")
    check(b.wallet_rpc("is_online") is True and
          abs(int(b.wallet_rpc("get_topoheight")) - int(info["topoheight"])) <= 1,
          "Deployment wallet is offline or out of sync")


def transact(b, send, **action):
    if not send:
        # XELIS 1.25 applies local wallet state even with broadcast=False.
        # Never construct a signed transaction in preview mode.
        plan = action.get("invoke_contract", {})
        print("Preview only. No signing or simulation.", b.network, next(iter(action)),
              plan.get("contract", ""), plan.get("entry_id", ""), plan.get("deposits", {}))
        return
    if "deploy_contract" in action and b.network == "mainnet":
        check_mainnet_deployer(b)
    result = b.wallet_rpc("build_transaction", dict(**action, broadcast=True, tx_as_hex=False), timeout=90)
    tx = result["hash"]
    print("Submitted", tx, flush=True)
    for _ in range(60):
        time.sleep(1)
        try:
            logs = b.daemon_rpc("get_contract_logs", {"caller": tx})
        except RuntimeError:
            continue
        if logs:
            check({"type":"exit_code","value":0} in logs and not any(
                l["type"]=="exit_error" for l in logs), "Execution failed. Check transaction logs.")
            print("Executed with exit code 0. Check finality before switching deployments.")
            return tx
    raise RuntimeError("Unknown transaction status. Check the printed hash before retrying.")


def withdrawal(b, note, recipient, small_exit):
    contract, denom, sk, pk = note
    check(contract == b.contract, "Wrong contract")
    check(crypto.address_network(recipient) == ("mainnet" if b.network == "mainnet" else "testnet"),
          "Wrong recipient network")
    emergency = b.read_key("em")
    count = b.read_key(f"cnt:{denom}")
    check(type(emergency) is bool and type(count) is int and count > 0, "Pool unavailable")
    balance = int(b.daemon_rpc("get_contract_balance", {"contract":contract,"asset":ZERO_ASSET})["data"])
    check(balance >= b.read_key("pd"), "Reserve deficit. Keep your note.")
    topo = b.daemon_rpc("get_info")["topoheight"]
    notes = b.pool(denom)["notes"]
    check(len(notes)==count, "Incomplete RPC pool")
    own = next((x["index"] for x in notes if x["pk_hex"]==pk.hex()), None)
    check(own is not None, "Note not deposited here")
    extra = 518400 if count < 4 else 0
    mask = [emergency or topo >= x["unlock_topo"]+extra for x in notes]
    check(mask[own], "Note still locked")
    k = min(32, sum(mask))
    check(k >= 4 or (small_exit and (emergency or count < 4)),
          "Small ring can identify your note. Use --small-exit only if you accept this.")
    indices = select_decoys(count, own, k, mask)
    pubs = [bytes.fromhex(notes[i]["pk_hex"]) for i in indices]
    prefix = (bytes.fromhex(contract), denom, crypto.address_to_bytes(recipient), indices, pubs)
    sig = sign_ring(*prefix, indices.index(own), sk)
    check(verify_ring(*prefix, sig), "Local proof verification failed")
    print("Contract", contract, "ring size", k, "recipient atomic", VALUES[denom]*997//1000)
    return [val_u8(denom),val_array([val_u64(i) for i in indices]),rpc_val_bytes(sig.key_image),
            rpc_val_bytes(sig.c0),val_array([rpc_val_bytes(r) for r in sig.responses]),
            val_addr(recipient),val_u64(0),val_u64(0)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", required=True, choices=["devnet","testnet","mainnet"])
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--contract", default=os.environ.get("MIXER_CONTRACT"))
    commands = parser.add_subparsers(dest="action",required=True)
    for name in ("deploy","status","retire_deposits","renounce_ownership","cancel_rescue"):
        commands.add_parser(name)
    dep = commands.add_parser("deposit")
    dep.add_argument("amount",choices=LABELS)
    dep.add_argument("file")
    out = commands.add_parser("withdraw")
    out.add_argument("file")
    out.add_argument("recipient")
    out.add_argument("--small-exit",action="store_true")
    for name in ("schedule_rescue","emergency_rescue","restore_reserve","claim_fees"):
        sub = commands.add_parser(name)
        if name.endswith("_rescue"):
            sub.add_argument("destination")
        sub.add_argument("atomic",type=int)
    a = parser.parse_args()
    action = a.action
    if action=="deploy":
        b = backend(a.network, "0"*64)
        code = BASE.with_suffix(".slxc").read_bytes()
        check(hashlib.sha256(code).hexdigest()==(DIR/"bytecode.sha256").read_text().split()[0],
              "Bytecode checksum mismatch")
        tx = transact(b,a.send,deploy_contract=dict(contract=code.hex(),invoke=dict(max_gas=10000000,deposits={})))
        if tx:
            check_module(backend(a.network,tx))
            print("Verified new deployment. MIXER_CONTRACT="+tx)
        return
    if action=="withdraw":
        note = load(a.file,getpass.getpass("Note passphrase: "),a.network)
        a.contract = note[0]  # Never redirect existing notes to a newer deployment.
    check(a.contract,"Specify --contract or MIXER_CONTRACT")
    b = backend(a.network,a.contract)
    check_module(b)
    params, amount = [], 0
    if action=="status":
        print(json.dumps({k:b.read_key(k) for k in ("version","pz","em","pd","fo","ni","ns","rescue_at","rescue_amount","rescue_to")}))
        return
    if action=="deposit":
        check(b.read_key("pz") is False and b.read_key("em") is False, "Deposits closed")
        denom = LABELS.index(a.amount)
        amount = VALUES[denom]
        if a.send:
            pw = getpass.getpass("New note passphrase: ")
            check(pw==getpass.getpass("Repeat: "), "Passphrases differ")
            pub = save(a.file,pw,a.network,b.contract,denom)
            print("Encrypted backup verified. Keep it even if the RPC times out.")
        else:
            pub = keygen()[1]
        params = [rpc_val_bytes(pub)]
    elif action=="withdraw":
        params = withdrawal(b,note,a.recipient,a.small_exit)
        action = "release"
    elif action in ("schedule_rescue","emergency_rescue"):
        params = [val_addr(a.destination),val_u64(a.atomic)]
    elif action=="restore_reserve":
        amount = a.atomic
    elif action=="claim_fees":
        params = [val_u64(a.atomic)]
    if hasattr(a,"atomic"):
        check(0<a.atomic<2**64,"Invalid atomic amount")
    entries = json.loads(BASE.with_suffix(".abi.json").read_text())["data"]
    entry = next(e["entry_id"] for e in entries if e.get("name")==action)
    deposits = {ZERO_ASSET:{"amount":amount}} if amount else {}
    transact(b,a.send,invoke_contract=dict(contract=b.contract,entry_id=entry,parameters=params,
             deposits=deposits,permission="none",max_gas=30000000 if action=="release" else 10000000))


if __name__=="__main__":
    main()
