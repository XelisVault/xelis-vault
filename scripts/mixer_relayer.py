#!/usr/bin/env python3
"""mixer_relayer.py — Permissionless 24/7 HTTP relayer for PrivacyMixerV6 v6.1.0.

Zero-custody, zero-trust design:
  * Accepts already-signed fixed-base DLEQ linkable ring proofs on POST /relay.
  * Verifies EVERY proof locally with RFC 9496 Ristretto255 + Merlin v3
    (STROBE-128) against live mainnet pool state BEFORE spending any gas.
  * Cannot redirect payouts or raise relayer_fee (both are bound inside the
    Merlin Transcript).
  * Reads all credentials strictly from environment variables (never hardcoded).

Environment variables:
  MIXER_CONTRACT     64-hex deployed PrivacyMixerV6 contract hash (required)
  RELAYER_RPC_URL    Local xelis_wallet RPC URL (default http://127.0.0.1:18083/json_rpc)
  RELAYER_RPC_USER   RPC basic-auth username
  RELAYER_RPC_PASS   RPC basic-auth password
  DAEMON_URLS        Comma-separated daemon JSON-RPC URLs
  BIND_HOST          HTTP bind host (default 127.0.0.1)
  BIND_PORT          HTTP bind port (default 8765)
  ALLOWED_ORIGIN     CORS Access-Control-Allow-Origin (default *)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

# Allow running directly from repo root without pre-installing editable SDK
REPO_ROOT = Path(__file__).resolve().parent.parent
SDK_DIR = REPO_ROOT / "sdk" / "xvault"
if SDK_DIR.is_dir() and str(SDK_DIR) not in sys.path:
    sys.path.insert(0, str(SDK_DIR))

from xvault import crypto  # noqa: E402
from xvault.mixer_v6 import (  # noqa: E402
    DENOMS,
    MAX_RELAYER_FEE,
    MAX_RING_SIZE,
    MIN_RING_SIZE,
    RingSignature,
    STALE_POOL_ESCAPE_TOPOS,
    val_addr,
    val_array,
    val_u8,
    val_u64,
    verify_ring,
)


def rpc_val_bytes(b: bytes) -> Dict[str, Any]:
    """xelis_wallet v1.25.0 JSON-RPC expects hex-encoded strings for ValueCell::Bytes."""
    return {"type": "bytes", "value": b.hex()}
from xvault.protocol import MIXER_V6_ENTRY_IDS  # noqa: E402

try:
    import blake3
except ImportError as exc:  # pragma: no cover
    raise SystemExit("blake3 package is required for mixer_relayer.py") from exc

# Mainnet emergency rescue at topoheight 10666922. Do not rely on cached RPC
# responses for this deployment. A zero-share release can consume the note.
RETIRED_V6 = "6a1f7c7e99d63db0d4839b569426107d576382f4cda39ee7dc1c69fc8c6231e8"
ZERO_ASSET = "0" * 64
RATE_LIMIT_BURST = 10
RATE_LIMIT_WINDOW_S = 60.0

# Relayer fee floors (atomic units; covers measured VM gas + margin)
FEE_TABLE = [
    (4, 4_000_000, 5_000_000),      # k <= 4:  min 0.04 XEL, max_gas 5M
    (8, 7_000_000, 10_000_000),     # k <= 8:  min 0.07 XEL, max_gas 10M
    (16, 13_000_000, 16_000_000),   # k <= 16: min 0.13 XEL, max_gas 16M
    (32, 25_000_000, 28_000_000),   # k <= 32: min 0.25 XEL, max_gas 28M
]


def fee_and_gas_for_ring(k: int) -> Tuple[int, int]:
    for max_k, min_fee, max_gas in FEE_TABLE:
        if k <= max_k:
            return min_fee, max_gas
    raise ValueError("ring size exceeds MAX_RING_SIZE")


class RateLimiter:
    def __init__(self, burst: int, window_s: float) -> None:
        self.burst = burst
        self.window_s = window_s
        self._hits: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def allow(self, ip: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            arr = [t for t in self._hits.get(ip, []) if t > cutoff]
            if len(arr) >= self.burst:
                self._hits[ip] = arr
                return False
            arr.append(now)
            self._hits[ip] = arr
            return True


class RelayerBackend:
    def __init__(
        self,
        contract: str,
        wallet_url: str,
        wallet_auth: Optional[Tuple[str, str]],
        daemon_urls: List[str],
        network: str = "mainnet",
    ) -> None:
        if network not in ("devnet", "testnet", "mainnet"):
            raise ValueError("invalid MIXER_NETWORK")
        self.network = network
        self.pending = {}
        self.is_v62 = False
        self.denoms = DENOMS
        self.contract = contract.lower()
        self.contract_bytes = bytes.fromhex(self.contract)
        self.wallet_url = wallet_url
        self.wallet_auth = wallet_auth
        self.daemon_urls = daemon_urls
        self.submit_lock = threading.Lock()
        self._last_restart_ts = 0.0
        self._restart_lock = threading.Lock()

    def _wallet_sync_status(self) -> Tuple[bool, Optional[int]]:
        try:
            online = bool(self.wallet_rpc("is_online", timeout=5))
            topo = int(self.wallet_rpc("get_topoheight", timeout=5) or 0)
            return online, topo
        except Exception as exc:
            sys.stdout.write(f"[WATCHDOG] wallet RPC probe failed: {exc}\n")
            sys.stdout.flush()
            return False, None

    def ensure_wallet_synced(self, daemon_topo: Optional[int] = None, max_lag: int = 40) -> Tuple[bool, Optional[int]]:
        if daemon_topo is None:
            try:
                info = self.daemon_rpc("get_info", timeout=10)
                daemon_topo = int(info.get("topoheight") or 0)
            except Exception:
                return False, None

        online, wallet_topo = self._wallet_sync_status()
        lag = (daemon_topo - wallet_topo) if (wallet_topo is not None and daemon_topo > 0) else 999999
        if online and abs(lag) <= max_lag:
            return True, wallet_topo

        if self.network != "mainnet":
            return False, wallet_topo
        with self._restart_lock:
            now = time.monotonic()
            if now - self._last_restart_ts < 30.0:
                return online, wallet_topo
            self._last_restart_ts = now
            sys.stdout.write(
                f"[WATCHDOG] wallet stale/offline (online={online}, wallet_topo={wallet_topo}, "
                f"daemon_topo={daemon_topo}, lag={lag}) -> restarting com.xelisvault.relayer-wallet\n"
            )
            sys.stdout.flush()
            try:
                subprocess.run(
                    ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.xelisvault.relayer-wallet"],
                    timeout=10,
                    check=False,
                )
            except Exception as exc:
                sys.stdout.write(f"[WATCHDOG] kickstart failed: {exc}\n")
                sys.stdout.flush()
                return False, wallet_topo

        # Wait briefly for the restarted wallet to reconnect & catch up
        for _ in range(12):
            time.sleep(1.0)
            online, wallet_topo = self._wallet_sync_status()
            if online and wallet_topo is not None and (daemon_topo - wallet_topo) <= max_lag:
                sys.stdout.write(
                    f"[WATCHDOG] wallet recovered (topo={wallet_topo}, daemon={daemon_topo})\n"
                )
                sys.stdout.flush()
                return True, wallet_topo
        return online, wallet_topo

    @staticmethod
    def _rpc(url: str, method: str, params: Any = None, auth: Optional[Tuple[str, str]] = None, timeout: int = 20) -> Any:
        body: Dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            body["params"] = params
        r = requests.post(url, json=body, auth=auth, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        if "error" in data and data["error"] is not None:
            raise RuntimeError(f"{method}: {data['error']}")
        return data.get("result")

    def daemon_rpc(self, method: str, params: Any = None, timeout: int = 15) -> Any:
        last_err = None
        for url in self.daemon_urls:
            try:
                return self._rpc(url, method, params, timeout=timeout)
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"all daemon RPCs failed for {method}: {last_err}")

    def wallet_rpc(self, method: str, params: Any = None, timeout: int = 30) -> Any:
        return self._rpc(self.wallet_url, method, params, auth=self.wallet_auth, timeout=timeout)

    def _parse_cell(self, cell: Any) -> Any:
        if cell is None:
            return None
        t = cell.get("type")
        if t == "bytes":
            raw = cell.get("value", b"")
            if isinstance(raw, str):
                return bytes.fromhex(raw)
            return bytes(raw)
        if t == "primitive":
            v = cell.get("value", {})
            vt = v.get("type")
            val = v.get("value")
            if vt in ("u8", "u16", "u32", "u64", "u128"):
                return int(val)
            if vt == "boolean":
                return bool(val)
            if vt == "string":
                return str(val)
            if vt == "opaque":
                return val.get("value") if isinstance(val, dict) else val
        if t in ("u8", "u16", "u32", "u64", "u128"):
            return int(cell.get("value", 0))
        if t == "boolean":
            return bool(cell.get("value", False))
        if t == "string":
            return str(cell.get("value", ""))
        return cell

    def read_key(self, key: str) -> Any:
        try:
            res = self.daemon_rpc("get_contract_data", {
                "contract": self.contract,
                "key": {"type": "primitive", "value": {"type": "string", "value": key}},
            })
            return self._parse_cell(res.get("data"))
        except Exception:
            return None

    def health(self) -> Dict[str, Any]:
        if self.contract == RETIRED_V6:
            return {"status": "retired", "contract": self.contract, "emode": True}
        info = self.daemon_rpc("get_info")
        daemon_topo = int(info.get("topoheight") or 0)
        rel_addr = self.wallet_rpc("get_address")
        rel_bal = int(self.wallet_rpc("get_balance", {"asset": ZERO_ASSET}) or 0)
        wallet_online, wallet_topo = self._wallet_sync_status()
        wallet_lag = (daemon_topo - wallet_topo) if (wallet_topo is not None and daemon_topo > 0) else None
        counts = {str(d): int(self.read_key(f"cnt:{d}") or 0) for d in range(len(self.denoms))}
        return {
            "status": "ok",
            "network": info.get("network"),
            "topoheight": daemon_topo,
            "wallet_online": wallet_online,
            "wallet_topoheight": wallet_topo,
            "wallet_lag": wallet_lag,
            "contract": self.contract,
            "relayer_address": rel_addr,
            "relayer_balance_atomic": rel_bal,
            "relayer_balance_xel": f"{rel_bal / 1e8:.8f}",
            "pool_counts": counts,
            "fee_bps": int(self.read_key("fb") or 30),
            "cooldown_topos": int(self.read_key("cd") or 120),
            "paused": bool(self.read_key("pz") or False),
            "emode": bool(self.read_key("em") or False),
            "min_relayer_fee_table": [
                {"max_ring": mk, "min_fee_atomic": mf, "min_fee_xel": f"{mf / 1e8:.2f}", "max_gas": mg}
                for mk, mf, mg in FEE_TABLE
            ],
        }

    def unlock_height(self, denom_idx: int, idx: int) -> int:
        height = self.read_key(f"u:{denom_idx}:{idx}")
        if type(height) is not int or height <= 0:
            raise ValueError(f"missing unlock height for note {idx}")
        return height

    def pool(self, denom_idx: int) -> Dict[str, Any]:
        if denom_idx not in range(len(self.denoms)):
            raise ValueError("invalid pool index")
        count = int(self.read_key(f"cnt:{denom_idx}") or 0)
        notes = []
        for idx in range(count):
            pk = self.read_key(f"pk:{denom_idx}:{idx}")
            unlock = self.unlock_height(denom_idx, idx)
            if isinstance(pk, (bytes, bytearray)) and len(pk) == 32:
                notes.append({"index": idx, "pk_hex": bytes(pk).hex(), "unlock_topo": unlock})
        return {
            "denom_idx": denom_idx,
            "amount_atomic": self.denoms[denom_idx],
            "count": count,
            "notes": notes,
        }

    def relay(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.contract == RETIRED_V6:
            raise ValueError("V6.1 retired after emergency rescue")
        denom_idx = int(payload["denom_idx"])
        ring_indices = [int(i) for i in payload["ring_indices"]]
        ki_bytes = bytes.fromhex(str(payload["key_image"]))
        c0_bytes = bytes.fromhex(str(payload["c0"]))
        responses = [bytes.fromhex(str(r)) for r in payload["responses"]]
        recipient = str(payload["recipient"])
        relayer_fee = int(payload["relayer_fee"])
        not_before_topo = int(payload["not_before_topo"])

        if denom_idx not in range(len(self.denoms)):
            raise ValueError("invalid denom_idx")
        k = len(ring_indices)
        if k < 1 or k > MAX_RING_SIZE or len(responses) != k:
            raise ValueError("invalid ring length")
        if ring_indices != sorted(set(ring_indices)):
            raise ValueError("ring_indices must be strictly ascending")
        if len(ki_bytes) != 32 or len(c0_bytes) != 32:
            raise ValueError("key_image and c0 must be 32 bytes")
        if any(len(r) != 32 for r in responses):
            raise ValueError("each response must be 32 bytes")

        min_fee, max_gas = fee_and_gas_for_ring(k)
        if self.is_v62 and relayer_fee > self.denoms[denom_idx] // 4:
            raise ValueError("fee exceeds 25% of note, use self-release")
        if relayer_fee < min_fee or relayer_fee > MAX_RELAYER_FEE:
            raise ValueError(f"relayer_fee must be in [{min_fee}, {MAX_RELAYER_FEE}] for k={k}")

        info = self.daemon_rpc("get_info")
        if info.get("network") != self.network or self.wallet_rpc("get_network") != self.network:
            raise ValueError("wallet or daemon network mismatch")
        if crypto.address_network(recipient) != ("mainnet" if self.network == "mainnet" else "testnet"):
            raise ValueError("recipient network mismatch")
        now_topo = int(info["topoheight"])
        if now_topo < not_before_topo:
            raise ValueError("not_before_topo not reached yet")

        if self.read_key("em") is not False:
            raise ValueError("emergency mode active or unknown")
        count = int(self.read_key(f"cnt:{denom_idx}") or 0)
        stale_escape = False
        if k < MIN_RING_SIZE:
            if count < MIN_RING_SIZE:
                stale_escape = True
            else:
                raise ValueError(f"ring size must be >= {MIN_RING_SIZE}")

        ki_hash = blake3.blake3(ki_bytes).hexdigest()
        if bool(self.read_key(f"ki:{ki_hash}") or False):
            raise ValueError("key_image already spent")

        ring_pks: List[bytes] = []
        for idx in ring_indices:
            if idx < 0 or idx >= count:
                raise ValueError(f"ring index out of range: {idx}")
            unlock = self.unlock_height(denom_idx, idx)
            req_topo = unlock + STALE_POOL_ESCAPE_TOPOS if stale_escape else unlock
            if now_topo < req_topo:
                raise ValueError(f"note {idx} still locked until topo {req_topo}")
            pk = self.read_key(f"pk:{denom_idx}:{idx}")
            if not isinstance(pk, (bytes, bytearray)) or len(pk) != 32:
                raise ValueError(f"missing pubkey for index {idx}")
            ring_pks.append(bytes(pk))

        recipient_bytes = crypto.address_to_bytes(recipient)
        sig = RingSignature(key_image=ki_bytes, c0=c0_bytes, responses=responses)
        if not verify_ring(
            self.contract_bytes, denom_idx, recipient_bytes,
            ring_indices, ring_pks, sig,
            relayer_fee=relayer_fee, not_before_topo=not_before_topo,
        ):
            raise ValueError("invalid ring signature (rejected before spending gas)")

        params = [
            val_u8(denom_idx),
            val_array([val_u64(i) for i in ring_indices]),
            rpc_val_bytes(ki_bytes),
            rpc_val_bytes(c0_bytes),
            val_array([rpc_val_bytes(rb) for rb in responses]),
            val_addr(recipient),
            val_u64(relayer_fee),
            val_u64(not_before_topo),
        ]
        with self.submit_lock:
            online, topo = self.ensure_wallet_synced(now_topo)
            if not online or topo is None or abs(now_topo - topo) > 40:
                raise ValueError("wallet not synchronized")
            now = time.monotonic()
            self.pending = {key: expiry for key, expiry in self.pending.items() if expiry > now}
            if ki_hash in self.pending or self.read_key(f"ki:{ki_hash}"):
                raise ValueError("key_image pending or spent")
            if self.read_key("em") is not False:
                raise ValueError("emergency mode active or unknown")
            if self.wallet_rpc("get_address") == recipient:
                raise ValueError("self-release earns no bounty")
            # A timeout may happen after broadcast. Suppress immediate duplicates.
            self.pending[ki_hash] = now + 120
            tx_res = self.wallet_rpc("build_transaction", {
                "invoke_contract": {
                    "contract": self.contract,
                    "max_gas": max_gas,
                    "entry_id": MIXER_V6_ENTRY_IDS["release"],
                    "parameters": params,
                    "deposits": {},
                    "permission": "none",
                },
                "broadcast": True,
                "tx_as_hex": False,
            }, timeout=60)
        return {
            "status": "submitted",
            "tx_hash": tx_res["hash"],
            "relayer_fee_atomic": relayer_fee,
            "max_gas": max_gas,
        }


def make_handler(backend: RelayerBackend, limiter: RateLimiter, allowed_origin: str):
    class RelayerHandler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Access-Control-Allow-Origin", allowed_origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stdout.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {self.client_address[0]} {fmt % args}\n")
            sys.stdout.flush()

        def do_OPTIONS(self) -> None:
            self._send(204, {})

        def do_GET(self) -> None:
            if self.path == "/health":
                try:
                    self._send(200, backend.health())
                except Exception as exc:
                    self._send(503, {"status": "error", "error": str(exc)})
                return
            if self.path.startswith("/pool/"):
                try:
                    denom_idx = int(self.path.split("/pool/", 1)[1].split("?", 1)[0])
                    self._send(200, backend.pool(denom_idx))
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                except Exception as exc:
                    self._send(503, {"error": str(exc)})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/relay":
                self._send(404, {"error": "not found"})
                return
            if not limiter.allow(self.client_address[0]):
                self._send(429, {"error": "rate limit exceeded"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 65_536:
                    self._send(400, {"error": "invalid body size"})
                    return
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                result = backend.relay(payload)
                self._send(200, result)
            except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
                sys.stdout.write(f"[RELAY ERROR 400] {exc}\n")
                sys.stdout.flush()
                self._send(400, {"error": str(exc)})
            except Exception as exc:
                sys.stdout.write(f"[RELAY ERROR 502] {exc}\n")
                sys.stdout.flush()
                self._send(502, {"error": str(exc)})

    return RelayerHandler


def main() -> None:
    contract = os.environ.get("MIXER_CONTRACT", "").strip().lower()
    if len(contract) != 64:
        raise SystemExit("MIXER_CONTRACT must be a 64-hex contract hash")
    wallet_url = os.environ.get("RELAYER_RPC_URL", "http://127.0.0.1:18083/json_rpc").strip()
    rpc_user = os.environ.get("RELAYER_RPC_USER", "").strip()
    rpc_pass = os.environ.get("RELAYER_RPC_PASS", "").strip()
    wallet_auth = (rpc_user, rpc_pass) if (rpc_user or rpc_pass) else None
    daemon_urls = [
        u.strip() for u in os.environ.get(
            "DAEMON_URLS", "https://node.xelis.io/json_rpc,https://fr-node.xelis.io/json_rpc"
        ).split(",") if u.strip()
    ]
    bind_host = os.environ.get("BIND_HOST", "127.0.0.1").strip()
    bind_port = int(os.environ.get("BIND_PORT", "8765"))
    allowed_origin = os.environ.get("ALLOWED_ORIGIN", "*").strip()

    network = os.environ.get("MIXER_NETWORK", "mainnet")
    if network != "mainnet" and not os.environ.get("DAEMON_URLS", "").strip():
        raise SystemExit("Set DAEMON_URLS explicitly for non-mainnet operation")
    backend = RelayerBackend(contract, wallet_url, wallet_auth, daemon_urls, network)
    version = os.environ.get("MIXER_VERSION", "6.1")
    if version == "6.2":
        from mixer62 import VALUES, check_module
        check_module(backend)
        backend.is_v62 = True
        backend.denoms = VALUES
    elif version != "6.1":
        raise SystemExit("Unsupported MIXER_VERSION")
    limiter = RateLimiter(RATE_LIMIT_BURST, RATE_LIMIT_WINDOW_S)

    def _watchdog_loop() -> None:
        while True:
            try:
                backend.ensure_wallet_synced()
            except Exception as exc:
                sys.stdout.write(f"[WATCHDOG] loop error: {exc}\n")
                sys.stdout.flush()
            time.sleep(60.0)

    threading.Thread(target=_watchdog_loop, daemon=True, name="wallet-sync-watchdog").start()

    server = ThreadingHTTPServer((bind_host, bind_port), make_handler(backend, limiter, allowed_origin))
    print(f"PrivacyMixerV6 relayer listening on http://{bind_host}:{bind_port} (contract={contract[:16]}...)")
    sys.stdout.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
