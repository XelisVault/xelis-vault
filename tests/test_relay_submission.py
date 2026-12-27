"""Real V6 signatures, simulated wallet and daemon. Never submits to a node."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from mixer_relayer import RETIRED_V6, RelayerBackend, crypto
from xvault.mixer_v6 import keygen, sign_ring


class RelayTests(unittest.TestCase):
    def setUp(self):
        backend = self.backend = RelayerBackend("ab"*32, "", None, [], "devnet")
        keys = [keygen() for _ in range(4)]
        recipient = crypto.address_from_bytes(bytes([0]) + keygen()[1] + bytes([0]), False)
        sig = sign_ring(backend.contract_bytes, 0, crypto.address_to_bytes(recipient),
                        list(range(4)), [p for _, p in keys], 0, keys[0][0], 4000000)
        self.proof = dict(denom_idx=0, ring_indices=list(range(4)), recipient=recipient,
                          responses=[r.hex() for r in sig.responses], c0=sig.c0.hex(),
                          key_image=sig.key_image.hex(), relayer_fee=4000000, not_before_topo=0)
        backend.daemon_rpc = Mock(return_value=dict(network="devnet", topoheight=500))
        state = {"em":False, "cnt:0":4, **{f"pk:0:{i}":p for i, (_, p) in enumerate(keys)}}
        state.update({f"u:0:{i}": 300 for i in range(4)})
        self.state = state
        backend.read_key = state.get
        self.wallet = dict(get_network="devnet", get_address="other", is_online=True,
                           get_topoheight=500, build_transaction={"hash":"ef"*32})
        backend.wallet_rpc = Mock(side_effect=lambda method, *a, **kw: self.wallet[method])

    def broadcasts(self):
        return sum(c.args[0]=="build_transaction" for c in self.backend.wallet_rpc.call_args_list)

    def test_retired_contract(self):
        backend = RelayerBackend(RETIRED_V6, "", None, [])
        self.assertEqual(backend.health()["status"], "retired")
        with self.assertRaisesRegex(ValueError, "retired"):
            backend.relay({})

    def test_emergency_or_unknown(self):
        for state in (True, None):
            self.backend.read_key = Mock(return_value=state)
            with self.assertRaisesRegex(ValueError, "emergency"):
                self.backend.relay(self.proof)
        self.assertEqual(self.broadcasts(), 0)

    def test_race(self):
        def attempt(_):
            try:
                return self.backend.relay(self.proof)["status"]
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(attempt, range(4)))
        self.assertEqual(results.count("submitted"), 1)
        self.assertEqual(self.broadcasts(), 1)

    def test_wrong_wallet(self):
        self.wallet["get_network"]="mainnet"
        with self.assertRaisesRegex(ValueError, "network mismatch"):
            self.backend.relay(self.proof)
        self.assertEqual(self.broadcasts(), 0)

    def test_unsynced(self):
        self.wallet["get_topoheight"]=1
        with self.assertRaisesRegex(ValueError, "not synchronized"):
            self.backend.relay(self.proof)
        self.assertEqual(self.broadcasts(), 0)

    def test_unavailable_unlock(self):
        for value in (None, 0, False, -1, "300"):
            self.state["u:0:1"] = value
            with self.assertRaisesRegex(ValueError, "missing unlock"):
                self.backend.relay(self.proof)
            with self.assertRaisesRegex(ValueError, "missing unlock"):
                self.backend.pool(0)
        self.assertEqual(self.broadcasts(), 0)

    def test_wait_for_unlock(self):
        self.state["u:0:1"] = 501
        with self.assertRaisesRegex(ValueError, "locked"):
            self.backend.relay(self.proof)
        self.assertEqual(self.broadcasts(), 0)

    def test_fee_cap_v62(self):
        self.backend.is_v62 = True
        with self.assertRaisesRegex(ValueError, "25%"):
            self.backend.relay(dict(self.proof, relayer_fee=25000001))
        self.assertEqual(self.broadcasts(), 0)

    def test_changed_fee(self):
        self.proof["relayer_fee"]+=1
        with self.assertRaisesRegex(ValueError, "signature"):
            self.backend.relay(self.proof)
        self.assertEqual(self.broadcasts(), 0)


if __name__ == "__main__":
    unittest.main()
