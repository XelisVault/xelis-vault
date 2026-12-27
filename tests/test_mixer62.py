"""Release package checks without a daemon or wallet."""
import hashlib
import json
from pathlib import Path
import secrets
import sys
import unittest
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory
from cryptography.exceptions import InvalidTag

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mixer62 as m


class ReleaseTests(unittest.TestCase):
    def test_mainnet_deployment_guard(self):
        address = m.crypto.address_from_bytes(b"\x01"+m.keygen()[1]+b"\x00", True)
        b = Mock(network="mainnet")
        b.daemon_rpc.return_value = dict(network="mainnet", topoheight=500)
        wallet = dict(get_address=address, get_network="mainnet",
                      is_online=True, get_topoheight=500)
        b.wallet_rpc.side_effect = lambda method: wallet[method]
        with patch.dict(m.os.environ, {"MIXER_DEPLOYER": ""}):
            self.assertIsNone(m.transact(b, False, deploy_contract={}))
            b.wallet_rpc.assert_not_called()
            with self.assertRaisesRegex(ValueError, "MIXER_DEPLOYER"):
                m.transact(b, True, deploy_contract={})
        with patch.dict(m.os.environ, {"MIXER_DEPLOYER": address}):
            m.check_mainnet_deployer(b)
            for key, value in (("get_address", "other"), ("get_network", "devnet"),
                               ("is_online", False), ("get_topoheight", 498)):
                with patch.dict(wallet, {key: value}), self.assertRaises(ValueError):
                    m.transact(b, True, deploy_contract={})
        self.assertNotIn("build_transaction", [c.args[0] for c in b.wallet_rpc.call_args_list])

    def test_artifacts(self):
        digest = hashlib.sha256(m.BASE.with_suffix(".slxc").read_bytes()).hexdigest()
        self.assertEqual(digest, (m.DIR / "bytecode.sha256").read_text().split()[0])
        entries = json.loads(m.BASE.with_suffix(".abi.json").read_text())["data"]
        self.assertEqual({e["name"]: e["entry_id"] for e in entries}, {
            "deposit": 11, "release": 12, "retire_deposits": 13, "claim_fees": 14,
            "schedule_rescue": 27, "cancel_rescue": 29, "emergency_rescue": 30,
            "restore_reserve": 31, "renounce_ownership": 32,
        })

    def test_pools(self):
        self.assertEqual(m.LABELS, ("1", "10", "100", "1000"))
        self.assertEqual(m.VALUES, tuple(10**n for n in range(8, 12)))
        with TemporaryDirectory() as folder:
            pw = secrets.token_urlsafe(24)
            contract = "ab" * 32
            for idx in range(4):
                f = Path(folder) / str(idx)
                pk = m.save(f, pw, "devnet", contract, idx)
                origin, pool, _, recovered = m.load(f, pw, "devnet")
                self.assertEqual((origin, pool, recovered), (contract, idx, pk))
            with self.assertRaises(ValueError):
                m.save(Path(folder) / "bad", pw, "devnet", contract, 4)
            f.write_bytes(b"XV62NOTE1" + f.read_bytes()[len(m.MAGIC):])
            with self.assertRaisesRegex(ValueError, "Invalid note"):
                m.load(f, pw, "devnet")

    def test_roundtrip(self):
        with TemporaryDirectory() as folder:
            f = Path(folder) / "backup"
            pw = secrets.token_urlsafe(24)
            contract = "ab" * 32
            pk = m.save(f, pw, "devnet", contract, 1)
            self.assertEqual(f.stat().st_mode & 0o077, 0)
            self.assertEqual(m.load(f, pw, "devnet")[3], pk)
            with self.assertRaises(FileExistsError):
                m.save(f, pw, "devnet", contract, 1)
            with self.assertRaises(ValueError):
                m.load(f, pw, "mainnet")
            with self.assertRaises(InvalidTag):
                m.load(f, pw + "wrong", "devnet")
            modified = bytearray(f.read_bytes())
            modified[-1] ^= 1
            f.write_bytes(modified)
            with self.assertRaises(InvalidTag):
                m.load(f, pw, "devnet")
