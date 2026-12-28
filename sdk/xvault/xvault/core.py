"""
xvault.core — Core v19 (xUSD / VLT / StakedOracle / FeeRouter / Governance / VaultChat)
deployment state, exact integer math parity, and live on-chain readers.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .protocol import DaemonClient, ZERO_HASH

ONE = 100_000_000
PRICE_DECIMALS = 100_000_000
BPS_SCALE = 10_000
FEE_SCALE = 10**12
TOPOS_PER_YEAR = 6_307_200
VLT_TOTAL_SUPPLY = 10_000_000 * ONE
MAX_VESTING_TOPOS = 31_536_000
U64_MAX = (1 << 64) - 1

CORE_CONTRACT_NAMES = (
    "VLTAsset",
    "StakedOracle",
    "VaultEngine",
    "FeeRouter",
    "Governance",
    "VaultChat",
)


# ---------------------------------------------------------------------------
# Exact integer math matching contracts/vault/VaultEngine.slx 1:1
# ---------------------------------------------------------------------------

def ceil_div(a: int, b: int) -> int:
    if b <= 0:
        raise ValueError("division by non-positive integer")
    if a <= 0:
        return 0
    return (a + b - 1) // b


def preview_fee_index(stored_idx: int, last_topo: int, cur_topo: int,
                      stability_bps: int) -> int:
    idx = stored_idx if stored_idx > 0 else FEE_SCALE
    if cur_topo > last_topo and stability_bps > 0:
        dt = cur_topo - last_topo
        inc = (idx * stability_bps * dt) // (BPS_SCALE * TOPOS_PER_YEAR)
        idx += inc
    return idx


def debt_of_shares(shares: int, now_idx: int) -> int:
    if shares <= 0:
        return 0
    d = ceil_div(shares * now_idx, FEE_SCALE)
    if d > U64_MAX:
        raise OverflowError("debt exceeds u64")
    return d


def cr_bps(coll: int, debt: int, price: int) -> int:
    if debt <= 0:
        return U64_MAX
    ratio = (coll * price * BPS_SCALE) // (debt * PRICE_DECIMALS)
    return U64_MAX if ratio > U64_MAX else ratio


def preview_vault_with_redistribution(
    coll: int,
    shares: int,
    principal: int,
    rc: int,
    rd: int,
    rp: int,
    l_coll: int,
    l_sh: int,
    l_pr: int,
) -> tuple[int, int, int]:
    if shares > 0 and (l_coll > rc or l_sh > rd or l_pr > rp):
        add_c = (shares * max(0, l_coll - rc)) // FEE_SCALE
        add_s = (shares * max(0, l_sh - rd)) // FEE_SCALE
        add_p = (shares * max(0, l_pr - rp)) // FEE_SCALE
        return (coll + add_c, shares + add_s, principal + add_p)
    return (coll, shares, principal)


def is_recovery_mode(total_coll: int, total_shares: int, now_idx: int,
                     price: int, recovery_cr_bps: int) -> bool:
    if total_shares <= 0 or price <= 0:
        return False
    total_debt = debt_of_shares(total_shares, now_idx)
    return cr_bps(total_coll, total_debt, price) < recovery_cr_bps


def fmt_atomic(atomic: Optional[int], decimals: int = 8, max_frac: int = 4) -> str:
    if atomic is None:
        return "—"
    scale = 10**decimals
    sign = "-" if atomic < 0 else ""
    val = abs(int(atomic))
    whole, frac = divmod(val, scale)
    frac_str = f"{frac:0{decimals}d}".rstrip("0")
    if max_frac >= 0 and len(frac_str) > max_frac:
        frac_str = frac_str[:max_frac].rstrip("0")
    return f"{sign}{whole:,}.{frac_str}" if frac_str else f"{sign}{whole:,}"


# ---------------------------------------------------------------------------
# Deployment state persistence (atomic write, resumable)
# ---------------------------------------------------------------------------

@dataclass
class CoreDeployment:
    network: str = "testnet"
    contracts: dict[str, str] = field(default_factory=dict)
    assets: dict[str, str] = field(default_factory=lambda: {"XEL": ZERO_HASH})
    oracle_feed_id: int = 0
    guardians: list[str] = field(default_factory=list)
    guardian_quorum: int = 0
    genesis_finalized: bool = False
    governance_locked: bool = False
    steps: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "CoreDeployment":
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            network=str(raw.get("network", "testnet")),
            contracts=dict(raw.get("contracts") or {}),
            assets=dict(raw.get("assets") or {"XEL": ZERO_HASH}),
            oracle_feed_id=int(raw.get("oracle_feed_id", 0)),
            guardians=list(raw.get("guardians") or []),
            guardian_quorum=int(raw.get("guardian_quorum", 0)),
            genesis_finalized=bool(raw.get("genesis_finalized", False)),
            governance_locked=bool(raw.get("governance_locked", False)),
            steps=dict(raw.get("steps") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "contracts": self.contracts,
            "assets": self.assets,
            "oracle_feed_id": self.oracle_feed_id,
            "guardians": self.guardians,
            "guardian_quorum": self.guardian_quorum,
            "genesis_finalized": self.genesis_finalized,
            "governance_locked": self.governance_locked,
            "steps": self.steps,
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".core-", suffix=".json", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp_name, path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise


# ---------------------------------------------------------------------------
# Live on-chain readers
# ---------------------------------------------------------------------------

def _as_int(v: Any, default: int = 0) -> int:
    if v is None:
        return default
    return int(v)


def _as_bool(v: Any, default: bool = False) -> bool:
    if v is None:
        return default
    return bool(v)


def read_vlt_status(daemon: DaemonClient, contract: str) -> dict[str, Any]:
    return {
        "contract": contract,
        "vlt_asset": daemon.read_key(contract, "vlt"),
        "allocated": _as_int(daemon.read_key(contract, "alc")),
        "vest_count": _as_int(daemon.read_key(contract, "vsc")),
        "vest_locked": _as_int(daemon.read_key(contract, "vlk")),
        "genesis_done": _as_bool(daemon.read_key(contract, "gdn")),
        "gov_locked": _as_bool(daemon.read_key(contract, "glk")),
        "gov": daemon.read_key(contract, "gov"),
    }


def read_oracle_status(daemon: DaemonClient, contract: str,
                       feed_id: int = 0) -> dict[str, Any]:
    p = f"f:{feed_id}:"
    return {
        "contract": contract,
        "feed_id": feed_id,
        "feed_count": _as_int(daemon.read_key(contract, "fc")),
        "provider_count": _as_int(daemon.read_key(contract, "pc")),
        "total_staked": _as_int(daemon.read_key(contract, "tst")),
        "cycle_topos": _as_int(daemon.read_key(contract, "cyc"), 24),
        "min_providers": _as_int(daemon.read_key(contract, "mpr"), 3),
        "min_stake": _as_int(daemon.read_key(contract, "mst")),
        "fees_owed": _as_int(daemon.read_key(contract, "fo")),
        "unclaimed_rewards": _as_int(daemon.read_key(contract, "urw")),
        "gov_locked": _as_bool(daemon.read_key(contract, "glk")),
        "gov": daemon.read_key(contract, "gov"),
        "fee_router": daemon.read_key(contract, "frt"),
        "stake_asset": daemon.read_key(contract, "ast"),
        "feed": {
            "name": daemon.read_key(contract, p + "nm"),
            "price": _as_int(daemon.read_key(contract, p + "px")),
            "twap": _as_int(daemon.read_key(contract, p + "tw")),
            "last_topo": _as_int(daemon.read_key(contract, p + "tp")),
            "cb_tripped": _as_bool(daemon.read_key(contract, p + "cb")),
            "paused": _as_bool(daemon.read_key(contract, p + "pz")),
            "max_stale_topos": _as_int(daemon.read_key(contract, p + "ms"), 360),
            "min_price": _as_int(daemon.read_key(contract, p + "mn")),
            "max_price": _as_int(daemon.read_key(contract, p + "mx")),
        },
    }


def read_vault(daemon: DaemonClient, contract: str, vid: int,
               l_coll: int = 0, l_sh: int = 0, l_pr: int = 0) -> Optional[dict[str, Any]]:
    prefix = f"v:{vid}:"
    owner = daemon.read_key(contract, prefix + "ow")
    if owner is None:
        return None
    raw_cl = _as_int(daemon.read_key(contract, prefix + "cl"))
    raw_sh = _as_int(daemon.read_key(contract, prefix + "sh"))
    raw_pr = _as_int(daemon.read_key(contract, prefix + "pr"))
    rc = _as_int(daemon.read_key(contract, prefix + "rc"))
    rd = _as_int(daemon.read_key(contract, prefix + "rd"))
    rp = _as_int(daemon.read_key(contract, prefix + "rp"))
    cl, sh, pr = preview_vault_with_redistribution(
        raw_cl, raw_sh, raw_pr, rc, rd, rp, l_coll, l_sh, l_pr
    )
    return {
        "vid": vid,
        "owner": owner,
        "coll": cl,
        "shares": sh,
        "principal": pr,
        "raw_coll": raw_cl,
        "raw_shares": raw_sh,
        "raw_principal": raw_pr,
        "rc": rc,
        "rd": rd,
        "rp": rp,
    }


def read_vault_status(daemon: DaemonClient, contract: str,
                      oracle_contract: Optional[str] = None,
                      cur_topo: Optional[int] = None) -> dict[str, Any]:
    if cur_topo is None:
        cur_topo = daemon.topoheight()
    stored_idx = _as_int(daemon.read_key(contract, "idx"), FEE_SCALE)
    last_topo = _as_int(daemon.read_key(contract, "flt"), cur_topo)
    stability_bps = _as_int(daemon.read_key(contract, "sfb"), 200)
    now_idx = preview_fee_index(stored_idx, last_topo, cur_topo, stability_bps)
    total_coll = _as_int(daemon.read_key(contract, "tcl"))
    total_shares = _as_int(daemon.read_key(contract, "tsh"))
    total_debt = debt_of_shares(total_shares, now_idx)
    recovery_cr_bps = _as_int(daemon.read_key(contract, "rcr"), 22_000)

    oracle_hash = oracle_contract or daemon.read_key(contract, "orc")
    feed_id = _as_int(daemon.read_key(contract, "ofd"))
    price = 0
    if oracle_hash:
        price = _as_int(daemon.read_key(oracle_hash, f"f:{feed_id}:px"))

    tcr_bps = cr_bps(total_coll, total_debt, price) if (price > 0 and total_debt > 0) else U64_MAX
    recovery = is_recovery_mode(total_coll, total_shares, now_idx, price, recovery_cr_bps) if price > 0 else False

    return {
        "contract": contract,
        "topoheight": cur_topo,
        "vault_count": _as_int(daemon.read_key(contract, "vc")),
        "total_coll": total_coll,
        "total_shares": total_shares,
        "total_principal": _as_int(daemon.read_key(contract, "tpr")),
        "total_debt": total_debt,
        "bad_debt": _as_int(daemon.read_key(contract, "bdd")),
        "fees_xel": _as_int(daemon.read_key(contract, "fxl")),
        "fees_xusd": _as_int(daemon.read_key(contract, "fxu")),
        "sp_total_dep": _as_int(daemon.read_key(contract, "spd")),
        "fee_index": now_idx,
        "stored_fee_index": stored_idx,
        "fee_last_topo": last_topo,
        "min_cr_bps": _as_int(daemon.read_key(contract, "mcr"), 20_000),
        "liq_cr_bps": _as_int(daemon.read_key(contract, "lcr"), 15_000),
        "recovery_cr_bps": recovery_cr_bps,
        "stability_bps": stability_bps,
        "keeper_tip_bps": _as_int(daemon.read_key(contract, "ktp"), 50),
        "debt_ceiling": _as_int(daemon.read_key(contract, "dcl")),
        "paused": _as_bool(daemon.read_key(contract, "pz")),
        "shutdown": _as_bool(daemon.read_key(contract, "shd")),
        "gov_locked": _as_bool(daemon.read_key(contract, "glk")),
        "gov": daemon.read_key(contract, "gov"),
        "oracle": oracle_hash,
        "oracle_feed_id": feed_id,
        "fee_router": daemon.read_key(contract, "frt"),
        "xusd_asset": daemon.read_key(contract, "xua"),
        "l_coll": _as_int(daemon.read_key(contract, "lcl")),
        "l_shares": _as_int(daemon.read_key(contract, "lsh")),
        "l_principal": _as_int(daemon.read_key(contract, "lpr")),
        "price": price,
        "tcr_bps": tcr_bps,
        "recovery_mode": recovery,
    }


def read_fee_router_status(daemon: DaemonClient, contract: str) -> dict[str, Any]:
    return {
        "contract": contract,
        "buffer_xel": _as_int(daemon.read_key(contract, "bx")),
        "buffer_xusd": _as_int(daemon.read_key(contract, "bu")),
        "treasury_xel": _as_int(daemon.read_key(contract, "tx")),
        "treasury_xusd": _as_int(daemon.read_key(contract, "tu")),
        "pending_stakers_xel": _as_int(daemon.read_key(contract, "psx")),
        "pending_stakers_xusd": _as_int(daemon.read_key(contract, "psu")),
        "pending_oracle_xel": _as_int(daemon.read_key(contract, "pox")),
        "total_dist_xel": _as_int(daemon.read_key(contract, "dx")),
        "total_dist_xusd": _as_int(daemon.read_key(contract, "du")),
        "split_stakers_bps": _as_int(daemon.read_key(contract, "sst"), 4500),
        "split_buffer_bps": _as_int(daemon.read_key(contract, "sbf"), 2500),
        "split_oracle_bps": _as_int(daemon.read_key(contract, "sor"), 1500),
        "split_treasury_bps": _as_int(daemon.read_key(contract, "str"), 1500),
        "gov_locked": _as_bool(daemon.read_key(contract, "glk")),
        "gov": daemon.read_key(contract, "gov"),
        "oracle": daemon.read_key(contract, "orc"),
        "xusd_asset": daemon.read_key(contract, "xua"),
        "vlt_asset": daemon.read_key(contract, "vlt"),
    }


def read_governance_status(daemon: DaemonClient, contract: str) -> dict[str, Any]:
    return {
        "contract": contract,
        "vlt_asset": daemon.read_key(contract, "vlt"),
        "xusd_asset": daemon.read_key(contract, "xua"),
        "total_staked": _as_int(daemon.read_key(contract, "tst")),
        "total_vp": _as_int(daemon.read_key(contract, "tvp")),
        "prop_count": _as_int(daemon.read_key(contract, "pc")),
        "gprop_count": _as_int(daemon.read_key(contract, "gpc")),
        "guardian_count": _as_int(daemon.read_key(contract, "gc")),
        "guardian_quorum": _as_int(daemon.read_key(contract, "gq")),
        "paused": _as_bool(daemon.read_key(contract, "pz")),
        "unclaimed_xel": _as_int(daemon.read_key(contract, "uxl")),
        "unclaimed_xusd": _as_int(daemon.read_key(contract, "uxu")),
    }


def read_core_snapshot(daemon: DaemonClient, dep: CoreDeployment) -> dict[str, Any]:
    cur_topo = daemon.topoheight()
    c = dep.contracts
    snap: dict[str, Any] = {
        "network": dep.network,
        "topoheight": cur_topo,
        "contracts": dict(c),
        "assets": dict(dep.assets),
    }
    if c.get("VLTAsset"):
        snap["vlt"] = read_vlt_status(daemon, c["VLTAsset"])
    if c.get("StakedOracle"):
        snap["oracle"] = read_oracle_status(daemon, c["StakedOracle"], dep.oracle_feed_id)
    if c.get("VaultEngine"):
        snap["vault"] = read_vault_status(daemon, c["VaultEngine"], c.get("StakedOracle"), cur_topo)
    if c.get("FeeRouter"):
        snap["fee_router"] = read_fee_router_status(daemon, c["FeeRouter"])
    if c.get("Governance"):
        snap["governance"] = read_governance_status(daemon, c["Governance"])
    return snap
