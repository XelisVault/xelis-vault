"""Read-only cross-check of public V6.1 state. No wallet access or transaction builder."""
import hashlib
from concurrent.futures import ThreadPoolExecutor

from blake3 import blake3
from mixer_relayer import RETIRED_V6, ZERO_ASSET, RelayerBackend, crypto
from xvault.mixer_v6 import RingSignature, verify_ring

NODES = ("https://node.xelis.io/json_rpc", "https://fr-node.xelis.io/json_rpc")
RELEASE = "1f9e33512aa7c91d5fd2918cdda4a903a2bac13bbc3e70aeeb44c7afaed28160"
RESCUE = "1b56d0b3c873892220c436bdd117073559ad377b0cd6e829b1418fe40fc0ee56"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def snapshot(url):
    reader = RelayerBackend(RETIRED_V6, "", None, [url])
    rpc = reader.daemon_rpc
    parse = reader._parse_cell
    info = rpc("get_info")
    require(info["network"] == "mainnet" and info["stable_topoheight"] >= 10666922,
            "wrong network or unconfirmed rescue")

    def executed(tx_hash, height, entry):
        block = rpc("get_block_at_topoheight", {"topoheight": height})
        tx = rpc("get_transaction", {"hash": tx_hash})
        require(tx_hash in block["txs_hashes"] and tx["executed_in_block"] == block["hash"],
                "unexpected execution block")
        call = tx["data"]["invoke_contract"]
        require(call["contract"] == RETIRED_V6 and call["entry_id"] == entry,
                "unexpected contract or entry")
        logs = rpc("get_contract_logs", {"caller": tx_hash})
        require({"type": "exit_code", "value": 0} in logs, "execution failed")
        return call["parameters"], logs

    _, events = executed(RESCUE, 10666922, 24)
    require([e["value"]["amount"] for e in events if e["type"] == "transfer"] == [400300000],
            "unexpected rescue amount")
    params, _ = executed(RELEASE, 10659033, 12)
    denom, indices, image, c0, responses, recipient, fee, start = map(parse, params)
    ring = list(map(parse, indices["value"]))
    sig = RingSignature(image, c0, list(map(parse, responses["value"])))
    require(denom == 0 and len(ring) == 4 and all(0 <= i < 5 for i in ring), "wrong ring")
    keys = [reader.read_key(f"pk:0:{i}") for i in range(5)]
    require(all(isinstance(k, bytes) and len(k) == 32 for k in keys) and len(set(keys)) == 5,
            "invalid public note set")
    require(verify_ring(bytes.fromhex(RETIRED_V6), denom, crypto.address_to_bytes(recipient),
                        ring, [keys[i] for i in ring], sig, fee, start), "invalid historical proof")
    require(reader.read_key("ki:" + blake3(image).hexdigest()) is True, "missing spent marker")
    expected = {"cnt:0": 5, "cnt:1": 0, "cnt:2": 0, "cnt:3": 0, "ni": 5, "ns": 1,
                "pd": 400000000, "fo": 0, "em": True, "pz": True}
    for key, value in expected.items():
        actual = reader.read_key(key)
        require(type(actual) is type(value) and actual == value, f"state changed at {key}")
    balance = rpc("get_contract_balance", {"contract": RETIRED_V6, "asset": ZERO_ASSET})
    require(balance["data"] == 0 and balance["topoheight"] == 10666922, "balance changed")
    return tuple(keys), image


if __name__ == "__main__":
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(snapshot, NODES)
    require(first == second, "nodes disagree")
    keys, image = first
    digest = hashlib.sha256(bytes.fromhex(RETIRED_V6) + b"".join(keys) + image).hexdigest()
    print("Both endpoints agree on five notes, one spent image and 4 XEL outstanding.")
    print("Public input digest (SHA-256)", digest)
