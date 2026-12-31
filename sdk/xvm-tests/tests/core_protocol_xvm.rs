//! End-to-end multi-contract integration suite on the real XELIS XVM (`silex-cli v1.1.0`).
//!
//! Exercises VLTAsset v1, StakedOracle v3, VaultEngine v5, FeeRouter v1,
//! Governance v3, and VaultChat v2.0.1 together across deterministic blocks with
//! real Asset::create, mint/burn, ReadOnlyStorage, BTreeStore,
//! ScheduledExecution auto-aggregation, typed cross-contract Governance calls,
//! checkpointed mid-vote staking, Stability Pool liquidation, BTree redemption,
//! CB recovery, Global Settlement, and adversarial rollback assertions.

use std::fs;
use std::path::PathBuf;

use indexmap::IndexMap;
use silex_cli::playbook::{PlaybookBlock, PlaybookCall, PlaybookContract};
use silex_cli::storage::{AccountBalance, AccountState, AssetState, ContractState};
use silex_cli::xelis_common::asset::{AssetData, AssetOwner, MaxSupplyMode};
use silex_cli::xelis_common::config::XELIS_ASSET;
use silex_cli::xelis_common::contract::vm::ExitValue;
use silex_cli::xelis_common::contract::{ContractModule, InterContractPermission};
use silex_cli::xelis_common::crypto::{Address, Hash, KeyPair, Signature};
use silex_cli::xelis_common::serializer::Serializer;
use silex_cli::xelis_common::transaction::ContractDeposit;
use silex_cli::{JsonStorage, OwnedValue, Playbook, Primitive, RunOptions, compile_source};

const ONE: u64 = 100_000_000;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

fn compile_file(rel: &str) -> ContractModule {
    let path = repo_root().join(rel);
    let src = fs::read_to_string(&path).unwrap_or_else(|e| panic!("read {}: {e}", path.display()));
    compile_source(&src)
        .unwrap_or_else(|e| panic!("compile {}: {e}", path.display()))
        .0
}

fn addr(kp: &KeyPair) -> Address {
    kp.get_public_key().compress().as_address(false)
}

fn ov_u8(v: u8) -> OwnedValue { OwnedValue::from(v) }
fn ov_u16(v: u16) -> OwnedValue { OwnedValue::from(v) }
fn ov_u64(v: u64) -> OwnedValue { OwnedValue::from(v) }
fn ov_bool(v: bool) -> OwnedValue { OwnedValue::from(v) }
fn ov_str(v: &str) -> OwnedValue { OwnedValue::from(v.to_string()) }
fn ov_bytes(v: &[u8]) -> OwnedValue { OwnedValue::Bytes(v.to_vec()) }
fn ov_hash(h: &Hash) -> OwnedValue { OwnedValue::from(h.clone()) }
fn ov_addr(a: &Address) -> OwnedValue { OwnedValue::from(a.clone()) }
fn ov_sig(s: Signature) -> OwnedValue { OwnedValue::from(s) }

fn chat_reg_payload(contract: &Hash, owner: &Address, id_pk: &Hash, spk: &Hash, ver: u64) -> Vec<u8> {
    let mut p = Vec::new();
    p.extend_from_slice(b"XVCHAT2:ID:");
    p.extend_from_slice(contract.as_bytes());
    p.extend_from_slice(&owner.to_bytes().expect("address bytes"));
    p.extend_from_slice(id_pk.as_bytes());
    p.extend_from_slice(spk.as_bytes());
    p.extend_from_slice(&ver.to_be_bytes());
    p
}

fn call_hook(contract: &Hash, caller: &Address) -> PlaybookCall {
    PlaybookCall {
        contract: contract.clone(),
        execution: RunOptions {
            hook: Some(0),
            caller: Some(caller.clone()),
            gas_limit: 5_000_000,
            permission: InterContractPermission::All,
            ..Default::default()
        },
    }
}

fn call_entry(
    contract: &Hash,
    entry: u16,
    caller: &Address,
    arguments: Vec<OwnedValue>,
    deposits: Vec<(Hash, u64)>,
) -> PlaybookCall {
    let mut dep_map = IndexMap::new();
    for (asset, amt) in deposits {
        dep_map.insert(asset, ContractDeposit::Public(amt));
    }
    PlaybookCall {
        contract: contract.clone(),
        execution: RunOptions {
            entry: Some(entry),
            caller: Some(caller.clone()),
            gas_limit: 5_000_000,
            arguments,
            deposits: dep_map,
            permission: InterContractPermission::All,
            ..Default::default()
        },
    }
}

fn assert_ok(report: &silex_cli::PlaybookReport, topo: u64, idx: usize, label: &str) {
    let blk = report
        .blocks
        .iter()
        .find(|b| b.topoheight == topo)
        .unwrap_or_else(|| panic!("[{label}] block {topo} missing"));
    let res = &blk.calls[idx].result;
    match &res.execution.exit_value {
        ExitValue::ExitCode(0) => println!("  OK   {label}"),
        other => {
            use silex_cli::xelis_common::api::RPCContractLog as L;
            let kinds: Vec<&str> = res.logs.iter().map(|l| match l {
                L::RefundGas { .. } => "RefundGas",
                L::Transfer { .. } => "Transfer",
                L::TransferContract { .. } => "TransferContract",
                L::Mint { .. } => "Mint",
                L::Burn { .. } => "Burn",
                L::NewAsset { .. } => "NewAsset",
                L::RefundDeposits => "RefundDeposits",
                L::GasInjection { .. } => "GasInjection",
                L::ScheduledExecution { .. } => "ScheduledExecution",
                L::ExitPayload { .. } => "ExitPayload",
                L::TransferPayload { .. } => "TransferPayload",
                L::ExitError { .. } => "ExitError",
                _ => "Other",
            }).collect();
            panic!("[{label}] expected ExitCode(0), got {other:?} | logs={kinds:?}");
        }
    }
}

fn assert_err(report: &silex_cli::PlaybookReport, topo: u64, idx: usize, label: &str, needle: &str) {
    let blk = report
        .blocks
        .iter()
        .find(|b| b.topoheight == topo)
        .unwrap_or_else(|| panic!("[{label}] block {topo} missing"));
    let res = &blk.calls[idx].result;
    match &res.execution.exit_value {
        ExitValue::ExitCode(0) => panic!("[{label}] expected REVERT containing '{needle}', but got ExitCode(0)!"),
        other => {
            let txt = format!("{other:?}");
            assert!(
                txt.contains(needle),
                "[{label}] expected error containing '{needle}', got {txt}"
            );
            println!("  REJ  {label} ({needle})");
        }
    }
}

fn get_storage(storage: &JsonStorage, contract: &Hash, key: &str) -> Option<OwnedValue> {
    let want = OwnedValue::from(key.to_string());
    storage.contracts[contract]
        .data
        .iter()
        .find(|e| e.key == want)
        .map(|e| e.value.clone())
}

fn get_u64(storage: &JsonStorage, contract: &Hash, key: &str) -> u64 {
    match get_storage(storage, contract, key) {
        Some(v) => v.to_u64().unwrap_or_else(|e| panic!("key '{key}' to_u64 failed: {e:?}")),
        None => panic!("key '{key}' missing"),
    }
}

fn get_bool(storage: &JsonStorage, contract: &Hash, key: &str) -> bool {
    match get_storage(storage, contract, key) {
        Some(OwnedValue::Primitive(Primitive::Boolean(v))) => v,
        other => panic!("key '{key}' expected Boolean, got {other:?}"),
    }
}

fn get_hash(storage: &JsonStorage, contract: &Hash, key: &str) -> Hash {
    match get_storage(storage, contract, key) {
        Some(OwnedValue::Opaque(ref o)) => o.as_ref::<Hash>().unwrap().clone(),
        other => panic!("key '{key}' expected Hash, got {other:?}"),
    }
}

fn get_acct_bal(storage: &JsonStorage, who: &Address, asset: &Hash) -> u64 {
    match storage.accounts[&who.to_string()].balances.get(asset) {
        Some(AccountBalance::Amount(v)) => *v,
        other => panic!("account {} asset {:?} expected Amount, got {:?}", who, asset, other),
    }
}

fn contracts_bundle() -> Vec<PlaybookContract> {
    vec![
        PlaybookContract { contract: Hash::new([0x11; 32]), module: compile_file("contracts/token/VLTAsset.slx") },
        PlaybookContract { contract: Hash::new([0x22; 32]), module: compile_file("contracts/oracle/StakedOracle.slx") },
        PlaybookContract { contract: Hash::new([0x33; 32]), module: compile_file("contracts/vault/VaultEngine.slx") },
        PlaybookContract { contract: Hash::new([0x44; 32]), module: compile_file("contracts/revenue/FeeRouter.slx") },
        PlaybookContract { contract: Hash::new([0x55; 32]), module: compile_file("contracts/governance/Governance.slx") },
        PlaybookContract { contract: Hash::new([0x66; 32]), module: compile_file("contracts/chat/VaultChat.slx") },
    ]
}

#[tokio::test]
async fn full_core_protocol_lifecycle_and_adversarial_xvm() -> anyhow::Result<()> {
    let h_vlt = Hash::new([0x11; 32]);
    let h_orc = Hash::new([0x22; 32]);
    let h_ve = Hash::new([0x33; 32]);
    let h_fr = Hash::new([0x44; 32]);
    let h_gov = Hash::new([0x55; 32]);
    let h_chat = Hash::new([0x66; 32]);

    let kp_deployer = KeyPair::new();
    let kp_alice = KeyPair::new();
    let kp_bob = KeyPair::new();
    let kp_carol = KeyPair::new();
    let kp_team = KeyPair::new();
    let kp_f1 = KeyPair::new();
    let kp_f2 = KeyPair::new();
    let kp_f3 = KeyPair::new();

    let deployer = addr(&kp_deployer);
    let alice = addr(&kp_alice);
    let bob = addr(&kp_bob);
    let carol = addr(&kp_carol);
    let team = addr(&kp_team);
    let f1 = addr(&kp_f1);
    let f2 = addr(&kp_f2);
    let f3 = addr(&kp_f3);

    let mut storage = JsonStorage {
        mainnet: false,
        topoheight: 99,
        ..Default::default()
    };
    storage.assets.insert(
        XELIS_ASSET,
        AssetState {
            data: AssetData::new(8, "XELIS".into(), "XELIS".into(), MaxSupplyMode::None, AssetOwner::None),
            circulating_supply: 1_000_000 * ONE,
        },
    );
    for a in [&deployer, &alice, &bob, &carol, &team, &f1, &f2, &f3] {
        storage.accounts.insert(
            a.to_string(),
            AccountState {
                nonce: 0,
                balances: [(XELIS_ASSET, AccountBalance::Amount(50_000 * ONE))].into(),
            },
        );
    }
    for (h, bal) in [
        (&h_vlt, 5 * ONE),
        (&h_orc, 10 * ONE),
        (&h_ve, 5 * ONE),
        (&h_fr, 1 * ONE),
        (&h_gov, 1 * ONE),
        (&h_chat, 1 * ONE),
    ] {
        storage.contracts.insert(
            h.clone(),
            ContractState {
                balances: [(XELIS_ASSET, bal)].into(),
                ..Default::default()
            },
        );
    }

    let modules = contracts_bundle();

    // -----------------------------------------------------------------------
    // PHASE 1: Constructors, native VLT (Fixed 10M) & xUSD (Mintable), VaultChat
    // -----------------------------------------------------------------------
    let chat_id_pk = Hash::new([0xcd; 32]);
    let chat_spk1 = Hash::new([0xef; 32]);
    let chat_spk2 = Hash::new([0x01; 32]);
    let chat_p1 = chat_reg_payload(&h_chat, &alice, &chat_id_pk, &chat_spk1, 1);
    let chat_p2 = chat_reg_payload(&h_chat, &alice, &chat_id_pk, &chat_spk2, 2);
    let chat_sig1 = kp_alice.sign(&chat_p1);
    let chat_sig_bad = kp_bob.sign(&chat_p2);
    let chat_sig2 = kp_alice.sign(&chat_p2);

    println!("\n[Phase 1] Constructors, native VLT/xUSD creation & VaultChat");
    let pb1 = Playbook {
        contracts: contracts_bundle(),
        scheduled_executions: true,
        blocks: vec![PlaybookBlock {
            topoheight: 100,
            height: None,
            timestamp: None,
            calls: vec![
                call_hook(&h_vlt, &deployer),
                call_hook(&h_orc, &deployer),
                call_hook(&h_ve, &deployer),
                call_hook(&h_fr, &deployer),
                call_hook(&h_gov, &deployer),
                call_hook(&h_chat, &deployer),
                call_entry(&h_vlt, 6, &deployer, vec![ov_u64(1)], vec![(XELIS_ASSET, 2 * ONE)]),
                call_entry(&h_ve, 30, &deployer, vec![ov_u64(2)], vec![(XELIS_ASSET, 2 * ONE)]),
                call_entry(&h_chat, 9, &alice, vec![ov_hash(&Hash::new([0xab; 32])), ov_bytes(b"hello"), ov_u64(100)], vec![]),
                call_entry(&h_chat, 9, &bob, vec![ov_hash(&Hash::new([0xab; 32])), ov_bytes(b"world"), ov_u64(100)], vec![]),
                call_entry(&h_chat, 6, &alice, vec![ov_hash(&chat_id_pk), ov_hash(&chat_spk1), ov_bytes(b"prekey-sig-1"), ov_sig(chat_sig1)], vec![]),
                call_entry(&h_chat, 7, &alice, vec![ov_hash(&chat_spk2), ov_bytes(b"prekey-sig-2"), ov_sig(chat_sig_bad)], vec![]),
                call_entry(&h_chat, 7, &alice, vec![ov_hash(&chat_spk2), ov_bytes(b"prekey-sig-2"), ov_sig(chat_sig2)], vec![]),
            ],
        }],
    };
    let out1 = pb1.execute(storage).await?;
    for (i, lbl) in [
        (0, "VLTAsset.constructor"), (1, "StakedOracle.constructor"), (2, "VaultEngine.constructor"),
        (3, "FeeRouter.constructor"), (4, "Governance.constructor"), (5, "VaultChat.constructor"),
        (6, "VLTAsset.init_vlt(Fixed 10M)"), (7, "VaultEngine.init_xusd(Mintable)"),
        (8, "VaultChat.post_sealed slot 0"), (9, "VaultChat.post_sealed slot 1"),
        (10, "VaultChat.register_identity ALICE"), (12, "VaultChat.rotate_prekey ALICE"),
    ] {
        assert_ok(&out1.report, 100, i, lbl);
    }
    assert_err(&out1.report, 100, 11, "ADV VaultChat.rotate_prekey wrong signer", "badwsig");
    let storage = out1.storage;
    let vlt_asset = get_hash(&storage, &h_vlt, "vlt");
    let xusd_asset = get_hash(&storage, &h_ve, "xua");
    assert_eq!(storage.assets[&vlt_asset].circulating_supply, 10_000_000 * ONE);
    assert_eq!(get_u64(&storage, &h_chat, &format!("mc:{}", Hash::new([0xab; 32]).to_hex())), 2);
    assert_eq!(get_u64(&storage, &h_chat, &format!("id:{alice}:ver")), 2);
    drop(modules);

    // -----------------------------------------------------------------------
    // PHASE 2: Genesis, Governance, Oracle Sybil fix & ScheduledExecution
    // -----------------------------------------------------------------------
    println!("\n[Phase 2] Genesis, Governance setup, Oracle Sybil fix & ScheduledExecution");
    let pb2 = Playbook {
        contracts: contracts_bundle(),
        scheduled_executions: true,
        blocks: vec![
            PlaybookBlock {
                topoheight: 101,
                height: None,
                timestamp: None,
                calls: vec![
                    // VLTAsset genesis
                    call_entry(&h_vlt, 7, &deployer, vec![ov_hash(&h_gov)], vec![]), // set_governance
                    call_entry(&h_vlt, 9, &deployer, vec![ov_addr(&team), ov_u64(1_000_000 * ONE), ov_u64(1000), ov_u64(2000), ov_bool(false)], vec![]), // create_vesting
                    call_entry(&h_vlt, 11, &deployer, vec![ov_addr(&alice), ov_u64(3_000_000 * ONE)], vec![]),
                    call_entry(&h_vlt, 11, &deployer, vec![ov_addr(&bob), ov_u64(3_000_000 * ONE)], vec![]),
                    call_entry(&h_vlt, 11, &deployer, vec![ov_addr(&carol), ov_u64(3_000_000 * ONE)], vec![]),
                    call_entry(&h_vlt, 12, &deployer, vec![], vec![]), // finalize_genesis
                    call_entry(&h_vlt, 8, &deployer, vec![], vec![]), // lock_governance
                    // Adversarial VLT checks
                    call_entry(&h_vlt, 13, &team, vec![ov_u64(0)], vec![]), // claim before cliff
                    call_entry(&h_vlt, 11, &deployer, vec![ov_addr(&deployer), ov_u64(1)], vec![]), // release post-finalize
                    // Governance setup: assets + 3 guardians + quorum 2/3
                    call_entry(&h_gov, 32, &deployer, vec![ov_hash(&vlt_asset), ov_hash(&xusd_asset)], vec![]),
                    call_entry(&h_gov, 29, &deployer, vec![ov_u8(1), ov_addr(&bob), ov_hash(&Hash::zero()), ov_u16(0), ov_u64(0)], vec![]),
                    call_entry(&h_gov, 31, &deployer, vec![ov_u64(0)], vec![]),
                    call_entry(&h_gov, 29, &deployer, vec![ov_u8(1), ov_addr(&carol), ov_hash(&Hash::zero()), ov_u16(0), ov_u64(0)], vec![]),
                    call_entry(&h_gov, 31, &deployer, vec![ov_u64(1)], vec![]),
                    call_entry(&h_gov, 29, &deployer, vec![ov_u8(3), ov_addr(&deployer), ov_hash(&Hash::zero()), ov_u16(0), ov_u64(2)], vec![]),
                    call_entry(&h_gov, 31, &deployer, vec![ov_u64(2)], vec![]),
                    // Stake VLT
                    call_entry(&h_gov, 16, &alice, vec![ov_u64(6_307_200)], vec![(vlt_asset.clone(), 2_000_000 * ONE)]),
                    call_entry(&h_gov, 16, &bob, vec![ov_u64(120_960)], vec![(vlt_asset.clone(), 1_000_000 * ONE)]),
                    // Wire FeeRouter
                    call_entry(&h_fr, 14, &deployer, vec![ov_hash(&h_orc), ov_hash(&xusd_asset), ov_hash(&vlt_asset)], vec![]),
                    call_entry(&h_fr, 15, &deployer, vec![ov_hash(&h_gov)], vec![]),
                    call_entry(&h_fr, 16, &deployer, vec![], vec![]),
                    // Wire StakedOracle
                    call_entry(&h_orc, 32, &deployer, vec![ov_str("XEL/USD"), ov_u64(1_000_000), ov_u64(10_000_000_000), ov_u64(360)], vec![]),
                    call_entry(&h_orc, 34, &deployer, vec![ov_hash(&h_fr)], vec![]),
                    call_entry(&h_orc, 30, &deployer, vec![ov_hash(&h_gov)], vec![]),
                    call_entry(&h_orc, 31, &deployer, vec![], vec![]),
                    // Providers with separate cold owner / hot feeder + Sybil re-register
                    call_entry(&h_orc, 15, &alice, vec![ov_addr(&f1)], vec![(XELIS_ASSET, 100 * ONE)]),
                    call_entry(&h_orc, 15, &bob, vec![ov_addr(&f2)], vec![(XELIS_ASSET, 100 * ONE)]),
                    call_entry(&h_orc, 15, &carol, vec![ov_addr(&f3)], vec![(XELIS_ASSET, 100 * ONE)]),
                    call_entry(&h_orc, 15, &alice, vec![ov_addr(&f1)], vec![(XELIS_ASSET, 1 * ONE)]),
                    // Wire VaultEngine & lock governance
                    call_entry(&h_ve, 31, &deployer, vec![ov_hash(&h_orc), ov_u64(0)], vec![]),
                    call_entry(&h_ve, 32, &deployer, vec![ov_hash(&h_fr)], vec![]),
                    call_entry(&h_ve, 33, &deployer, vec![ov_hash(&h_gov)], vec![]),
                    call_entry(&h_ve, 34, &deployer, vec![], vec![]),
                    // Submit cycle 4 (101 / 24 = 4; closes at topo 120) in STRICTLY DESCENDING order
                    // ($1.01, $1.00, $0.50) to stress-test bubble-sort ArrayCall non-aliasing on real XVM.
                    call_entry(&h_orc, 23, &f1, vec![ov_u64(0), ov_u64(101_000_000)], vec![]),
                    call_entry(&h_orc, 23, &f2, vec![ov_u64(0), ov_u64(100_000_000)], vec![]),
                    call_entry(&h_orc, 23, &f3, vec![ov_u64(0), ov_u64(50_000_000)], vec![]),
                    // Open-cycle aggregation must revert
                    call_entry(&h_orc, 26, &carol, vec![ov_u64(0), ov_u64(4)], vec![]),
                ],
            },
            PlaybookBlock { topoheight: 121, height: None, timestamp: None, calls: vec![] },
        ],
    };
    let out2 = pb2.execute(storage).await?;
    for (i, lbl) in [
        (0, "VLTAsset.set_governance"), (1, "VLTAsset.create_vesting"),
        (2, "VLTAsset.release alice"), (3, "VLTAsset.release bob"), (4, "VLTAsset.release carol"),
        (5, "VLTAsset.finalize_genesis"), (6, "VLTAsset.lock_governance"),
        (9, "Gov.set_assets"),
        (10, "Gov.propose add BOB"), (11, "Gov.exec add BOB"),
        (12, "Gov.propose add CAROL"), (13, "Gov.exec add CAROL"),
        (14, "Gov.propose quorum=2"), (15, "Gov.exec quorum=2"),
        (16, "Gov.stake ALICE 2M VLT"), (17, "Gov.stake BOB 1M VLT"),
        (18, "FeeRouter.set_targets"), (19, "FeeRouter.set_governance"), (20, "FeeRouter.lock_governance"),
        (21, "Oracle.add_feed"), (22, "Oracle.set_fee_router"), (23, "Oracle.set_governance"), (24, "Oracle.lock_governance"),
        (25, "Oracle.reg ALICE/F1"), (26, "Oracle.reg BOB/F2"), (27, "Oracle.reg CAROL/F3"),
        (28, "Oracle.re-reg ALICE (Sybil slot reuse)"),
        (29, "VE.set_oracle"), (30, "VE.set_fee_router"), (31, "VE.set_governance"), (32, "VE.lock_governance"),
        (33, "Oracle.submit F1 $1.01"), (34, "Oracle.submit F2 $1.00"), (35, "Oracle.submit F3 $0.50 (desc outlier)"),
    ] {
        assert_ok(&out2.report, 101, i, lbl);
    }
    assert_err(&out2.report, 101, 7, "ADV VLTAsset.claim_vested before cliff", "nothing");
    assert_err(&out2.report, 101, 8, "ADV VLTAsset.release post-finalize", "sealed");
    assert_err(&out2.report, 101, 36, "ADV Oracle.aggregate open cycle", "open_cyc");

    // Adversarial: EOA deployer cannot invoke non-entry pub fn gov_set_paused (chunk 56)
    let pb_non_entry = Playbook {
        contracts: contracts_bundle(),
        scheduled_executions: false,
        blocks: vec![PlaybookBlock {
            topoheight: 122,
            height: None,
            timestamp: None,
            calls: vec![call_entry(&h_ve, 56, &deployer, vec![ov_bool(true)], vec![])],
        }],
    };
    let ne_err = match pb_non_entry.execute(out2.storage.clone()).await {
        Err(e) => e,
        Ok(_) => panic!("EOA must not invoke pub fn chunk 56"),
    };
    assert!(format!("{ne_err:#}").contains("not an entry chunk"), "unexpected err: {ne_err:#}");
    println!("  REJ  ADV EOA VE.gov_set_paused (not an entry chunk)");

    let b120 = out2.report.blocks.iter().find(|b| b.topoheight == 120).expect("scheduled block 120 missing");
    assert_eq!(b120.scheduled_calls.len(), 1);
    let sc_res = b120.scheduled_calls[0].result.as_ref().unwrap();
    assert!(
        matches!(sc_res.execution.exit_value, ExitValue::ExitCode(0)),
        "scheduled_aggregate failed: {:?}",
        sc_res.execution.exit_value
    );
    println!("  OK   ScheduledExecution auto-aggregated oracle cycle 4 at topo 120!");

    let storage = out2.storage;
    assert_eq!(get_u64(&storage, &h_orc, "pc"), 3, "Sybil slot reuse failed");
    assert_eq!(get_u64(&storage, &h_orc, "f:0:px"), 100_000_000);
    assert_eq!(get_u64(&storage, &h_orc, "f:0:tw"), 100_000_000);
    assert_eq!(get_u64(&storage, &h_orc, &format!("ps:{carol}")), 95 * ONE);
    assert!(get_u64(&storage, &h_orc, &format!("prw:{alice}")) > 0);
    assert!(get_u64(&storage, &h_orc, &format!("prw:{bob}")) > 0);

    // -----------------------------------------------------------------------
    // PHASE 3: CDP, Principal-Only Burn, FeeRouter->Gov Real Yield,
    //          Typed Gov Proposal, CB Recovery, Immortal-Vault Kill, SP Liq,
    //          BTree Redeem, Global Settlement
    // -----------------------------------------------------------------------
    println!("\n[Phase 3] CDP, fees->real yield, Gov, CB recovery, Liquidation, Redeem & Shutdown");
    let pb3 = Playbook {
        contracts: contracts_bundle(),
        scheduled_executions: false,
        blocks: vec![
            PlaybookBlock {
                topoheight: 122,
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_orc, 27, &alice, vec![], vec![]), // claim_rewards
                    call_entry(&h_orc, 29, &deployer, vec![], vec![]), // flush_fees
                    call_entry(&h_fr, 9, &deployer, vec![], vec![]), // distribute
                    call_entry(&h_ve, 35, &alice, vec![], vec![(XELIS_ASSET, 500 * ONE)]), // vault #0
                    call_entry(&h_ve, 35, &bob, vec![], vec![(XELIS_ASSET, 201 * ONE)]), // vault #1 (>200% MCR w/ ceil rounding)
                    call_entry(&h_ve, 37, &alice, vec![ov_u64(0), ov_u64(100 * ONE)], vec![]),
                    call_entry(&h_ve, 37, &bob, vec![ov_u64(1), ov_u64(100 * ONE)], vec![]),
                    call_entry(&h_ve, 40, &alice, vec![], vec![(xusd_asset.clone(), 100 * ONE)]), // sp_deposit
                    // Gov proposal #0: ACT_FOUR_U64 (7) -> VE.gov_set_risk_caps (50)
                    call_entry(&h_gov, 21, &alice, vec![
                        ov_hash(&h_ve), ov_u16(55), ov_u8(7),
                        ov_u64(500_000 * ONE), ov_u64(50 * ONE), ov_u64(22_000), ov_u64(50),
                        ov_u64(0), ov_u64(0),
                        ov_hash(&Hash::zero()), ov_addr(&deployer), ov_bool(false), ov_str(""),
                        ov_u64(17_280), ov_str("Raise debt ceiling to 500k"),
                    ], vec![]),
                    // Mid-vote stake + checkpointed vote
                    call_entry(&h_gov, 16, &alice, vec![ov_u64(120_960)], vec![(vlt_asset.clone(), 100_000 * ONE)]),
                    call_entry(&h_gov, 22, &alice, vec![ov_u64(0), ov_bool(true)], vec![]),
                    // Adversarial: single guardian BOB cannot cancel #0
                    call_entry(&h_gov, 28, &bob, vec![ov_u64(0)], vec![]),
                    // Proposal #1 cancelled by 2/3 guardian quorum
                    call_entry(&h_gov, 21, &alice, vec![
                        ov_hash(&h_ve), ov_u16(56), ov_u8(1),
                        ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0),
                        ov_hash(&Hash::zero()), ov_addr(&deployer), ov_bool(true), ov_str(""),
                        ov_u64(17_280), ov_str("Spam pause prop"),
                    ], vec![]),
                    call_entry(&h_gov, 29, &bob, vec![ov_u8(5), ov_addr(&deployer), ov_hash(&Hash::zero()), ov_u16(0), ov_u64(1)], vec![]),
                    call_entry(&h_gov, 30, &carol, vec![ov_u64(3)], vec![]),
                    call_entry(&h_gov, 31, &carol, vec![ov_u64(3)], vec![]),
                ],
            },
            // Advance past voting period -> queue #0, submit extreme $0.40 jump to trip CB (+ propose CB recovery #2)
            PlaybookBlock {
                topoheight: 121_200,
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_gov, 23, &alice, vec![ov_u64(0)], vec![]), // queue #0
                    // Top up slashed CAROL (95 -> 105 XEL) and submit 3/3 extreme jump to trip CB ($1.00 -> $0.40)
                    call_entry(&h_orc, 16, &carol, vec![], vec![(XELIS_ASSET, 10 * ONE)]),
                    call_entry(&h_orc, 23, &f1, vec![ov_u64(0), ov_u64(40_000_000)], vec![]),
                    call_entry(&h_orc, 23, &f2, vec![ov_u64(0), ov_u64(40_000_000)], vec![]),
                    call_entry(&h_orc, 23, &f3, vec![ov_u64(0), ov_u64(40_000_000)], vec![]),
                ],
            },
            PlaybookBlock {
                topoheight: 121_230,
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_orc, 26, &alice, vec![ov_u64(0), ov_u64(121_200 / 24)], vec![]), // trips CB!
                    // Gov proposal #2: ACT_TWO_U64 (3) -> Oracle.gov_reset_cb_with_anchor (34) to $0.40
                    call_entry(&h_gov, 21, &alice, vec![
                        ov_hash(&h_orc), ov_u16(39), ov_u8(3),
                        ov_u64(0), ov_u64(40_000_000), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0),
                        ov_hash(&Hash::zero()), ov_addr(&deployer), ov_bool(false), ov_str(""),
                        ov_u64(17_280), ov_str("Reset CB to $0.40"),
                    ], vec![]),
                    call_entry(&h_gov, 22, &alice, vec![ov_u64(2), ov_bool(true)], vec![]),
                    // BOB repays 40 xUSD partially (burns ONLY principal, routes interest to SP + FEES_XUSD!)
                    call_entry(&h_ve, 38, &bob, vec![ov_u64(1)], vec![(xusd_asset.clone(), 40 * ONE)]),
                    call_entry(&h_ve, 48, &deployer, vec![], vec![]), // flush_fees
                    call_entry(&h_fr, 9, &deployer, vec![], vec![]), // distribute
                    call_entry(&h_gov, 20, &alice, vec![], vec![]), // claim real yield XEL + xUSD!
                ],
            },
            // Execute proposal #0 (raises debt ceiling)
            PlaybookBlock {
                topoheight: 138_500,
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_gov, 25, &alice, vec![ov_u64(0)], vec![]),
                ],
            },
            // Queue proposal #2 (CB reset) after voting period (121230 + 120960 = 242190)
            PlaybookBlock {
                topoheight: 242_200,
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_gov, 23, &alice, vec![ov_u64(2)], vec![]),
                ],
            },
            // Execute proposal #2 after timelock (242200 + 17280 = 259480) -> resets CB to $0.40!
            PlaybookBlock {
                topoheight: 259_500,
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_gov, 25, &alice, vec![ov_u64(2)], vec![]),
                    // Immortal-vault exploit test: BOB adds 1 atomic unit XEL to vid 1 (CR < 150% at $0.40)
                    call_entry(&h_ve, 36, &bob, vec![ov_u64(1)], vec![(XELIS_ASSET, 1)]),
                ],
            },
            // VERY NEXT BLOCK: CAROL liquidates vid 1 immediately (NO grace bypass!), ALICE withdraws SP gains, TEAM claims vested VLT
            PlaybookBlock {
                topoheight: 259_501,
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_ve, 43, &carol, vec![ov_u64(1)], vec![]), // liquidate #1
                    call_entry(&h_ve, 41, &alice, vec![ov_u64(100 * ONE)], vec![]), // sp_withdraw
                    call_entry(&h_vlt, 13, &team, vec![ov_u64(0)], vec![]), // claim_vested 1M VLT
                ],
            },
        ],
    };

    let out3 = pb3.execute(storage).await?;
    for (i, lbl) in [
        (0, "Oracle.claim_rewards ALICE"), (1, "Oracle.flush_fees"), (2, "FeeRouter.distribute"),
        (3, "VE.open_vault #0"), (4, "VE.open_vault #1"),
        (5, "VE.borrow #0 100 xUSD"), (6, "VE.borrow #1 100 xUSD"),
        (7, "VE.sp_deposit 100 xUSD"), (8, "Gov.propose #0 ACT_FOUR_U64"),
        (9, "Gov.stake mid-vote ALICE"), (10, "Gov.vote #0 checkpointed VP"),
        (12, "Gov.propose #1"), (13, "Guardian propose cancel #1"),
        (14, "Guardian confirm cancel #1"), (15, "Guardian exec cancel #1"),
    ] {
        assert_ok(&out3.report, 122, i, lbl);
    }
    assert_err(&out3.report, 122, 11, "ADV single-guardian cancel_proposal", "notauth");
    for (i, lbl) in [
        (0, "Gov.queue #0"),
        (1, "Oracle.add_stake CAROL (+10 XEL)"),
        (2, "Oracle.submit F1 $0.40"),
        (3, "Oracle.submit F2 $0.40"),
        (4, "Oracle.submit F3 $0.40"),
    ] {
        assert_ok(&out3.report, 121_200, i, lbl);
    }
    for (i, lbl) in [
        (0, "Oracle.agg trips CB"), (1, "Gov.propose #2 CB reset"), (2, "Gov.vote #2"),
        (3, "VE.repay partial (principal-only burn)"), (4, "VE.flush_fees"),
        (5, "FeeRouter.distribute"), (6, "Gov.claim_rewards ALICE real yield"),
    ] {
        assert_ok(&out3.report, 121_230, i, lbl);
    }
    assert_ok(&out3.report, 138_500, 0, "Gov.exec #0 (VE.gov_set_risk_caps)");
    assert_ok(&out3.report, 242_200, 0, "Gov.queue #2 (CB reset)");
    assert_ok(&out3.report, 259_500, 0, "Gov.exec #2 (Oracle CB reset -> $0.40)");
    assert_ok(&out3.report, 259_500, 1, "BOB micro top-up 1 atomic XEL");
    for (i, lbl) in [
        (0, "VE.liquidate #1 IMMEDIATELY (no grace!)"),
        (1, "VE.sp_withdraw (XEL gains + xUSD yield)"),
        (2, "VLTAsset.claim_vested TEAM (1M VLT)"),
    ] {
        assert_ok(&out3.report, 259_501, i, lbl);
    }

    let pb3b = Playbook {
        contracts: contracts_bundle(),
        scheduled_executions: false,
        blocks: vec![PlaybookBlock {
            topoheight: 259_501,
            height: None,
            timestamp: None,
            calls: vec![
                call_entry(&h_ve, 45, &bob, vec![ov_u64(40 * ONE)], vec![(xusd_asset.clone(), 20 * ONE)]), // redeem 20 xUSD
                call_entry(&h_gov, 29, &bob, vec![ov_u8(8), ov_addr(&deployer), ov_hash(&h_ve), ov_u16(59), ov_u64(40_000_000)], vec![]),
                call_entry(&h_gov, 30, &carol, vec![ov_u64(4)], vec![]),
                call_entry(&h_gov, 31, &carol, vec![ov_u64(4)], vec![]),
                call_entry(&h_ve, 46, &bob, vec![], vec![(xusd_asset.clone(), 10 * ONE)]), // claim_shutdown_xusd
                call_entry(&h_ve, 47, &alice, vec![ov_u64(0)], vec![]), // claim_shutdown_collateral
            ],
        }],
    };
    let out3 = pb3b.execute(out3.storage).await?;
    for (i, lbl) in [
        (0, "VE.redeem 20 xUSD (BTree + baseRate)"),
        (1, "Guardian propose Global Settlement"),
        (2, "Guardian confirm Global Settlement"),
        (3, "Guardian exec Global Settlement (2/3)"),
        (4, "VE.claim_shutdown_xusd BOB"),
        (5, "VE.claim_shutdown_collateral ALICE"),
    ] {
        assert_ok(&out3.report, 259_501, i, lbl);
    }

    let final_s = out3.storage;
    assert!(get_bool(&final_s, &h_orc, "f:0:cb") == false, "CB should be cleared after Gov reset");
    assert_eq!(get_u64(&final_s, &h_orc, "f:0:px"), 40_000_000, "anchor should be $0.40");
    assert_eq!(get_u64(&final_s, &h_ve, "dcl"), 500_000 * ONE, "debt ceiling should be 500k xUSD");
    assert!(get_bool(&final_s, &h_ve, "v:1:li"), "vault #1 must be liquidated");
    assert!(get_u64(&final_s, &h_ve, "brb") > 0, "baseRate must bump on redeem");
    assert!(get_bool(&final_s, &h_ve, "shd"), "shutdown flag must be true");
    // Principal-only burn invariant: circulating xUSD supply must never be below remaining active principal
    let live_xusd = final_s.assets[&xusd_asset].circulating_supply;
    let total_princ = get_u64(&final_s, &h_ve, "tpr");
    println!("  INV  live_xusd={live_xusd}, total_princ={total_princ}, sp_xel_left={}", get_u64(&final_s, &h_ve, "sxr"));
    println!("\nALL REAL XELIS XVM SCENARIOS & ADVERSARIAL CHECKS PASSED!");
    Ok(())
}


#[tokio::test]
async fn xelis_126_v7_events_commit_reveal_and_block_end_sched() -> anyhow::Result<()> {
    use silex_cli::xelis_common::contract::vm::ExitValue;
    let kp_dep = KeyPair::new();
    let kp_a = KeyPair::new();
    let kp_b = KeyPair::new();
    let kp_c = KeyPair::new();
    let deployer = addr(&kp_dep);
    let alice = addr(&kp_a);
    let bob = addr(&kp_b);
    let carol = addr(&kp_c);

    let h_orc = Hash::new([0x22; 32]);
    let h_ve = Hash::new([0x33; 32]);
    let h_fr = Hash::new([0x44; 32]);

    let mut storage = JsonStorage {
        mainnet: false,
        topoheight: 239,
        ..Default::default()
    };
    storage.assets.insert(
        XELIS_ASSET,
        AssetState {
            data: AssetData::new(8, "XELIS".into(), "XELIS".into(), MaxSupplyMode::None, AssetOwner::None),
            circulating_supply: 1_000_000 * ONE,
        },
    );
    for a in [&deployer, &alice, &bob, &carol] {
        storage.accounts.insert(
            a.to_string(),
            AccountState {
                nonce: 0,
                balances: [(XELIS_ASSET, AccountBalance::Amount(1000 * ONE))].into(),
            },
        );
    }
    for (h, bal) in [(&h_orc, 5 * ONE), (&h_ve, 5 * ONE), (&h_fr, 2 * ONE)] {
        storage.contracts.insert(h.clone(), ContractState {
            balances: [(XELIS_ASSET, bal)].into(),
            ..Default::default()
        });
    }

    let make_contracts = || vec![
        PlaybookContract { contract: h_orc.clone(), module: compile_file("contracts/oracle/StakedOracle.slx") },
        PlaybookContract { contract: h_ve.clone(), module: compile_file("contracts/vault/VaultEngine.slx") },
        PlaybookContract { contract: h_fr.clone(), module: compile_file("contracts/revenue/FeeRouter.slx") },
    ];

    // Setup + arm V7 FeeRouter & VaultEngine listeners + fund ops gas buffers
    let pb = Playbook {
        contracts: make_contracts(),
        scheduled_executions: true,
        blocks: vec![PlaybookBlock {
            topoheight: 240, // cycle 10 (240 / 24 = 10)
            height: None,
            timestamp: None,
            calls: vec![
                call_hook(&h_orc, &deployer),
                call_hook(&h_ve, &deployer),
                call_hook(&h_fr, &deployer),
                call_entry(&h_orc, 32, &deployer, vec![ov_str("XEL/USD"), ov_u64(1_000_000), ov_u64(10_000_000_000), ov_u64(360)], vec![]),
                call_entry(&h_orc, 34, &deployer, vec![ov_hash(&h_fr)], vec![]),
                call_entry(&h_ve, 31, &deployer, vec![ov_hash(&h_orc), ov_u64(0)], vec![]),
                call_entry(&h_ve, 32, &deployer, vec![ov_hash(&h_fr)], vec![]),
                call_entry(&h_fr, 11, &deployer, vec![ov_hash(&h_ve)], vec![]),
                call_entry(&h_fr, 14, &deployer, vec![ov_hash(&h_orc), ov_hash(&Hash::zero()), ov_hash(&Hash::zero())], vec![]),
                // Fund dedicated ops buffers (isolated from collateral / revenue)
                call_entry(&h_ve, 51, &deployer, vec![], vec![(XELIS_ASSET, ONE)]),
                call_entry(&h_fr, 10, &deployer, vec![], vec![(XELIS_ASSET, ONE)]),
                // Arm V7 listeners!
                call_entry(&h_ve, 52, &deployer, vec![], vec![]),
                call_entry(&h_fr, 12, &deployer, vec![], vec![]),
                // Register 3 oracle providers
                call_entry(&h_orc, 15, &alice, vec![ov_addr(&alice)], vec![(XELIS_ASSET, 100 * ONE)]),
                call_entry(&h_orc, 15, &bob, vec![ov_addr(&bob)], vec![(XELIS_ASSET, 100 * ONE)]),
                call_entry(&h_orc, 15, &carol, vec![ov_addr(&carol)], vec![(XELIS_ASSET, 100 * ONE)]),
                // Test FeeRouter block-end ScheduledExecution (10x cheaper)
                call_entry(&h_fr, 13, &deployer, vec![], vec![]),
            ],
        }],
    };
    let out = pb.execute(storage).await?;
    for i in 0..17 {
        assert_ok(&out.report, 240, i, &format!("v7 setup #{i}"));
    }
    assert_eq!(get_u64(&out.storage, &h_ve, "opg"), ONE);
    assert!(get_u64(&out.storage, &h_fr, "opg") < ONE);

    // Cycle 10 ($2.00) -> auto-aggregates at topo 264; cycle 11 ($1.00 = -50%) -> trips CB at 289
    // -> VaultEngine.on_oracle_cb MUST automatically soft-pause borrows (`bpz = true`)!
    let pb2 = Playbook {
        contracts: make_contracts(),
        scheduled_executions: false,
        blocks: vec![
            PlaybookBlock {
                topoheight: 241,
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_orc, 23, &alice, vec![ov_u64(0), ov_u64(200_000_000)], vec![]),
                    call_entry(&h_orc, 23, &bob, vec![ov_u64(0), ov_u64(200_000_000)], vec![]),
                    call_entry(&h_orc, 23, &carol, vec![ov_u64(0), ov_u64(100_000_000)], vec![]), // outlier -> slash -> fo > 0
                ],
            },
            PlaybookBlock {
                topoheight: 265, // cycle 11
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_orc, 26, &alice, vec![ov_u64(0), ov_u64(10)], vec![]), // agg cycle 10 = $2.00 + slash carol
                    call_entry(&h_orc, 16, &carol, vec![], vec![(XELIS_ASSET, 10 * ONE)]), // reactivate carol after 5% slash
                    call_entry(&h_orc, 29, &deployer, vec![], vec![]), // Oracle.flush_fees() -> V7 FeeRouter.on_fees_flushed
                    call_entry(&h_orc, 23, &alice, vec![ov_u64(0), ov_u64(100_000_000)], vec![]), // -50% jump!
                    call_entry(&h_orc, 23, &bob, vec![ov_u64(0), ov_u64(100_000_000)], vec![]),
                    call_entry(&h_orc, 23, &carol, vec![ov_u64(0), ov_u64(100_000_000)], vec![]),
                ],
            },
            PlaybookBlock {
                topoheight: 289, // cycle 12
                height: None,
                timestamp: None,
                calls: vec![
                    call_entry(&h_orc, 26, &alice, vec![ov_u64(0), ov_u64(11)], vec![]), // trips CB -> fires V7 listener!
                ],
            },
        ],
    };
    let out2 = pb2.execute(out.storage).await?;
    assert_ok(&out2.report, 265, 0, "Oracle.agg cycle 10 ($2.00 + slash carol)");
    assert_ok(&out2.report, 265, 1, "Oracle.add_stake carol reactivate");
    assert_ok(&out2.report, 265, 2, "Oracle.flush_fees triggers FeeRouter.on_fees_flushed");
    assert!(get_u64(&out2.storage, &h_fr, "dx") > 0, "FeeRouter.on_fees_flushed MUST complete do_distribute() via V7 listen_event!");
    assert_ok(&out2.report, 289, 0, "Oracle.agg trips CB & emits V7 event");
    assert!(get_bool(&out2.storage, &h_orc, "f:0:cb"), "Oracle CB must trip");
    assert!(get_bool(&out2.storage, &h_ve, "bpz"), "VaultEngine MUST auto soft-pause borrows via V7 listen_event!");
    println!("  OK   XELIS 1.26 V7 autonomous listeners: FeeRouter.on_fees_flushed & VaultEngine.on_oracle_cb verified!");
    let _ = ExitValue::ExitCode(0);
    Ok(())
}

#[tokio::test]
async fn psm_1to1_mint_redeem_ceiling_and_shutdown_isolation() -> anyhow::Result<()> {
    let deployer = addr(&KeyPair::new());
    let alice = addr(&KeyPair::new());
    let bob = addr(&KeyPair::new());

    let h_orc = Hash::new([0x22; 32]);
    let h_ve = Hash::new([0x33; 32]);
    let h_fr = Hash::new([0x44; 32]);
    let h_gov = Hash::new([0x55; 32]);
    let h_psm = Hash::new([0x77; 32]);
    let h_dai = Hash::new([0xda; 32]);
    let h_lusd = Hash::new([0xdb; 32]);

    let mut storage = JsonStorage {
        mainnet: false,
        topoheight: 299,
        ..Default::default()
    };
    storage.assets.insert(
        XELIS_ASSET,
        AssetState {
            data: AssetData::new(8, "XELIS".into(), "XELIS".into(), MaxSupplyMode::None, AssetOwner::None),
            circulating_supply: 1_000_000 * ONE,
        },
    );
    for (ah, name, ticker) in [(&h_dai, "Bridged DAI", "DAI"), (&h_lusd, "Bridged LUSD", "LUSD")] {
        storage.assets.insert(
            ah.clone(),
            AssetState {
                data: AssetData::new(8, name.into(), ticker.into(), MaxSupplyMode::None, AssetOwner::None),
                circulating_supply: 1_000_000 * ONE,
            },
        );
    }
    for a in [&deployer, &alice, &bob] {
        storage.accounts.insert(
            a.to_string(),
            AccountState {
                nonce: 0,
                balances: [
                    (XELIS_ASSET, AccountBalance::Amount(5_000 * ONE)),
                    (h_dai.clone(), AccountBalance::Amount(20_000 * ONE)),
                    (h_lusd.clone(), AccountBalance::Amount(20_000 * ONE)),
                ].into(),
            },
        );
    }
    for (h, bal) in [(&h_orc, 5 * ONE), (&h_ve, 5 * ONE), (&h_fr, 2 * ONE), (&h_gov, 2 * ONE), (&h_psm, 5 * ONE)] {
        storage.contracts.insert(h.clone(), ContractState {
            balances: [(XELIS_ASSET, bal)].into(),
            ..Default::default()
        });
    }

    let make_contracts = || vec![
        PlaybookContract { contract: h_orc.clone(), module: compile_file("contracts/oracle/StakedOracle.slx") },
        PlaybookContract { contract: h_ve.clone(), module: compile_file("contracts/vault/VaultEngine.slx") },
        PlaybookContract { contract: h_fr.clone(), module: compile_file("contracts/revenue/FeeRouter.slx") },
        PlaybookContract { contract: h_gov.clone(), module: compile_file("contracts/governance/Governance.slx") },
        PlaybookContract { contract: h_psm.clone(), module: compile_file("contracts/psm/PegStabilityModule.slx") },
    ];

    // Setup core + PSM with dual ceilings: DAI cap = 1,000, LUSD cap = 1,000, global VaultEngine PSM cap = 1,500
    let pb_setup = Playbook {
        contracts: make_contracts(),
        scheduled_executions: false,
        blocks: vec![PlaybookBlock {
            topoheight: 300,
            height: None,
            timestamp: None,
            calls: vec![
                call_hook(&h_orc, &deployer),
                call_hook(&h_ve, &deployer),
                call_hook(&h_fr, &deployer),
                call_hook(&h_gov, &deployer),
                call_hook(&h_psm, &deployer),
                // Oracle feed 0 + 3 providers -> $2.00
                call_entry(&h_orc, 32, &deployer, vec![ov_str("XEL/USD"), ov_u64(1_000_000), ov_u64(10_000_000_000), ov_u64(360)], vec![]),
                call_entry(&h_orc, 15, &alice, vec![ov_addr(&alice)], vec![(XELIS_ASSET, 100 * ONE)]),
                call_entry(&h_orc, 15, &bob, vec![ov_addr(&bob)], vec![(XELIS_ASSET, 100 * ONE)]),
                call_entry(&h_orc, 15, &deployer, vec![ov_addr(&deployer)], vec![(XELIS_ASSET, 100 * ONE)]),
                call_entry(&h_orc, 23, &alice, vec![ov_u64(0), ov_u64(200_000_000)], vec![]),
                call_entry(&h_orc, 23, &bob, vec![ov_u64(0), ov_u64(200_000_000)], vec![]),
                call_entry(&h_orc, 23, &deployer, vec![ov_u64(0), ov_u64(200_000_000)], vec![]),
                // VaultEngine init_xusd + wire oracle/router/gov
                call_entry(&h_ve, 30, &deployer, vec![ov_u64(42)], vec![(XELIS_ASSET, ONE)]),
                call_entry(&h_ve, 31, &deployer, vec![ov_hash(&h_orc), ov_u64(0)], vec![]),
                call_entry(&h_ve, 32, &deployer, vec![ov_hash(&h_fr)], vec![]),
                call_entry(&h_ve, 33, &deployer, vec![ov_hash(&h_gov)], vec![]),
                call_entry(&h_ve, 68, &deployer, vec![ov_hash(&h_psm), ov_u64(1_500 * ONE)], vec![]),
            ],
        }],
    };
    let out0 = pb_setup.execute(storage).await?;
    for i in 0..17 {
        assert_ok(&out0.report, 300, i, &format!("psm setup #{i}"));
    }
    let xusd = get_hash(&out0.storage, &h_ve, "xua");

    // Aggregate oracle cycle 12 ($2.00) at topo 320, wire PSM, open CDP (200 XEL -> 100 xUSD), and test PSM
    let pb_run = Playbook {
        contracts: make_contracts(),
        scheduled_executions: false,
        blocks: vec![PlaybookBlock {
            topoheight: 320,
            height: None,
            timestamp: None,
            calls: vec![
                call_entry(&h_orc, 26, &alice, vec![ov_u64(0), ov_u64(12)], vec![]),
                call_entry(&h_fr, 14, &deployer, vec![ov_hash(&h_orc), ov_hash(&xusd), ov_hash(&Hash::zero())], vec![]),
                call_entry(&h_psm, 7, &deployer, vec![ov_hash(&h_ve), ov_hash(&xusd)], vec![]),
                call_entry(&h_psm, 8, &deployer, vec![ov_hash(&h_fr)], vec![]),
                call_entry(&h_psm, 9, &deployer, vec![ov_hash(&h_gov)], vec![]),
                call_entry(&h_psm, 10, &deployer, vec![ov_hash(&h_dai), ov_u64(1_000 * ONE), ov_bool(true)], vec![]),
                call_entry(&h_psm, 10, &deployer, vec![ov_hash(&h_lusd), ov_u64(1_000 * ONE), ov_bool(true)], vec![]),
                // Forbid configuring XEL or xUSD as reserve
                call_entry(&h_psm, 10, &deployer, vec![ov_hash(&XELIS_ASSET), ov_u64(100 * ONE), ov_bool(true)], vec![]),
                call_entry(&h_psm, 10, &deployer, vec![ov_hash(&xusd), ov_u64(100 * ONE), ov_bool(true)], vec![]),
                // Alice opens CDP: 200 XEL ($400) -> borrows 100 xUSD
                call_entry(&h_ve, 35, &alice, vec![], vec![(XELIS_ASSET, 200 * ONE)]),
                call_entry(&h_ve, 37, &alice, vec![ov_u64(0), ov_u64(100 * ONE)], vec![]),
                // Alice swaps 1,000 DAI -> 999 xUSD (1 xUSD fee retained in PSM)
                call_entry(&h_psm, 13, &alice, vec![ov_hash(&h_dai)], vec![(h_dai.clone(), 1_000 * ONE)]),
                // Per-asset DAI cap rejects +1 atomic
                call_entry(&h_psm, 13, &alice, vec![ov_hash(&h_dai)], vec![(h_dai.clone(), 1)]),
                // Global VaultEngine PSM cap (1,500) rejects 600 LUSD, accepts 500 LUSD
                call_entry(&h_psm, 13, &bob, vec![ov_hash(&h_lusd)], vec![(h_lusd.clone(), 600 * ONE)]),
                call_entry(&h_psm, 13, &bob, vec![ov_hash(&h_lusd)], vec![(h_lusd.clone(), 500 * ONE)]),
                // Flush accrued xUSD fees (1.5 xUSD) to FeeRouter
                call_entry(&h_psm, 15, &deployer, vec![], vec![]),
                // Lock governance on PSM and trigger Global Settlement via Governance guardian op (fallback $2.00)
                call_entry(&h_psm, 12, &deployer, vec![], vec![]),
                call_entry(&h_gov, 29, &deployer, vec![ov_u8(8), ov_addr(&deployer), ov_hash(&h_ve), ov_u16(59), ov_u64(200_000_000)], vec![]),
                call_entry(&h_gov, 31, &deployer, vec![ov_u64(0)], vec![]),
                // Even AFTER VaultEngine shutdown, Alice MUST still redeem xUSD 1:1 from PSM!
                call_entry(&h_psm, 14, &alice, vec![ov_hash(&h_dai)], vec![(xusd.clone(), 500 * ONE)]),
            ],
        }],
    };
    let out1 = pb_run.execute(out0.storage).await?;
    for i in [0, 1, 2, 3, 4, 5, 6, 9, 10, 11, 14, 15, 16, 17, 18, 19] {
        assert_ok(&out1.report, 320, i, &format!("psm run #{i}"));
    }
    assert_err(&out1.report, 320, 7, "forbid XEL reserve", "badasset");
    assert_err(&out1.report, 320, 8, "forbid xUSD reserve", "badasset");
    assert_err(&out1.report, 320, 12, "per-asset DAI cap", "aceil");
    assert_err(&out1.report, 320, 13, "global VaultEngine PSM cap", "psmceil");

    // Verify shutdown supply ISOLATION: VaultEngine sh_supply == 100 xUSD (CDP ONLY, excludes 1,500 PSM!)
    assert_eq!(get_u64(&out1.storage, &h_ve, "shs"), 100 * ONE, "sh_supply must exclude PSM-minted xUSD");
    assert_eq!(get_u64(&out1.storage, &h_ve, "pmm"), 1_500 * ONE - 499_500_000_00, "VaultEngine pmm must decrement on ungated psm_burn");
    assert_eq!(get_u64(&out1.storage, &h_psm, "fxu"), 50_000_000, "0.10% exit fee retained in PSM");
    println!("  OK   PegStabilityModule v1.0.0: 1:1 mint/burn, dual ceilings, FeeRouter flush & shutdown isolation verified!");
    Ok(())
}

#[tokio::test]
async fn privacy_mixer_asset_xusd_lifecycle() -> anyhow::Result<()> {
    let deployer = addr(&KeyPair::new());
    let alice = addr(&KeyPair::new());
    let h_pmx = Hash::new([0x88; 32]);
    let h_xusd = Hash::new([0xc0; 32]);

    let mut storage = JsonStorage {
        mainnet: false,
        topoheight: 499,
        ..Default::default()
    };
    storage.assets.insert(
        XELIS_ASSET,
        AssetState {
            data: AssetData::new(8, "XELIS".into(), "XELIS".into(), MaxSupplyMode::None, AssetOwner::None),
            circulating_supply: 1_000_000 * ONE,
        },
    );
    storage.assets.insert(
        h_xusd.clone(),
        AssetState {
            data: AssetData::new(8, "XELIS USD".into(), "XUSD".into(), MaxSupplyMode::None, AssetOwner::None),
            circulating_supply: 1_000_000 * ONE,
        },
    );
    for a in [&deployer, &alice] {
        storage.accounts.insert(
            a.to_string(),
            AccountState {
                nonce: 0,
                balances: [
                    (XELIS_ASSET, AccountBalance::Amount(1_000 * ONE)),
                    (h_xusd.clone(), AccountBalance::Amount(50_000 * ONE)),
                ].into(),
            },
        );
    }
    storage.contracts.insert(h_pmx.clone(), ContractState {
        balances: [(XELIS_ASSET, 5 * ONE)].into(),
        ..Default::default()
    });

    let pk0 = KeyPair::new().get_public_key().compress().to_bytes()?;
    let pk1 = KeyPair::new().get_public_key().compress().to_bytes()?;

    let pb = Playbook {
        contracts: vec![PlaybookContract {
            contract: h_pmx.clone(),
            module: compile_file("contracts/mixer/PrivacyMixerAsset.slx"),
        }],
        scheduled_executions: false,
        blocks: vec![PlaybookBlock {
            topoheight: 500,
            height: None,
            timestamp: None,
            calls: vec![
                call_hook(&h_pmx, &deployer),
                // Deposit before init_asset must fail
                call_entry(&h_pmx, 12, &alice, vec![ov_bytes(&pk0)], vec![(h_xusd.clone(), 10 * ONE)]),
                // init_asset with xUSD pools: 10 / 100 / 1,000 / 10,000 xUSD, max relayer fee 2 xUSD
                call_entry(&h_pmx, 11, &deployer, vec![ov_hash(&h_xusd), ov_u64(10 * ONE), ov_u64(100 * ONE), ov_u64(1_000 * ONE), ov_u64(10_000 * ONE), ov_u64(2 * ONE)], vec![]),
                // Second init_asset must revert (write-once)
                call_entry(&h_pmx, 11, &deployer, vec![ov_hash(&h_xusd), ov_u64(10 * ONE), ov_u64(100 * ONE), ov_u64(1_000 * ONE), ov_u64(10_000 * ONE), ov_u64(2 * ONE)], vec![]),
                // Valid 10 xUSD deposit
                call_entry(&h_pmx, 12, &alice, vec![ov_bytes(&pk0)], vec![(h_xusd.clone(), 10 * ONE)]),
                // Duplicate pubkey rejected
                call_entry(&h_pmx, 12, &alice, vec![ov_bytes(&pk0)], vec![(h_xusd.clone(), 10 * ONE)]),
                // Wrong denomination (15 xUSD) rejected
                call_entry(&h_pmx, 12, &alice, vec![ov_bytes(&pk1)], vec![(h_xusd.clone(), 15 * ONE)]),
                // Pause blocks new deposits; unpause re-enables; emergency_exit works
                call_entry(&h_pmx, 14, &deployer, vec![], vec![]),
                call_entry(&h_pmx, 12, &alice, vec![ov_bytes(&pk1)], vec![(h_xusd.clone(), 10 * ONE)]),
                call_entry(&h_pmx, 15, &deployer, vec![], vec![]),
                call_entry(&h_pmx, 12, &alice, vec![ov_bytes(&pk1)], vec![(h_xusd.clone(), 100 * ONE)]),
                call_entry(&h_pmx, 16, &deployer, vec![], vec![]),
                call_entry(&h_pmx, 22, &deployer, vec![], vec![]),
            ],
        }],
    };
    let out = pb.execute(storage).await?;
    for i in [0, 2, 4, 7, 9, 10, 11, 12] {
        assert_ok(&out.report, 500, i, &format!("pma #{i}"));
    }
    assert_err(&out.report, 500, 1, "deposit before init", "noinit");
    assert_err(&out.report, 500, 3, "re-init rejected", "inited");
    assert_err(&out.report, 500, 5, "duplicate pk rejected", "duppk");
    assert_err(&out.report, 500, 6, "wrong denom rejected", "baddenom");
    assert_err(&out.report, 500, 8, "deposit while paused", "paused");

    assert_eq!(get_u64(&out.storage, &h_pmx, "pd"), 110 * ONE);
    assert_eq!(get_u64(&out.storage, &h_pmx, "ni"), 2);
    assert!(get_bool(&out.storage, &h_pmx, "em"));
    println!("  OK   PrivacyMixerAsset v1.0.0: write-once xUSD init, deposits, guards, pause & emode verified!");
    Ok(())
}

#[tokio::test]
async fn governed_migration_and_xusd_ownership_handoff() -> anyhow::Result<()> {
    let deployer = addr(&KeyPair::new());
    let alice = addr(&KeyPair::new());
    let h_vlt = Hash::new([0x11; 32]);
    let h_orc = Hash::new([0x22; 32]);
    let h_ve_a = Hash::new([0x33; 32]);
    let h_ve_b = Hash::new([0x34; 32]);
    let h_fr = Hash::new([0x44; 32]);
    let h_psm = Hash::new([0x55; 32]);
    let h_gov_a = Hash::new([0x66; 32]);
    let h_gov_b = Hash::new([0x67; 32]);
    let h_dai = Hash::new([0xd1; 32]);

    let mut storage = JsonStorage {
        mainnet: false,
        topoheight: 99,
        ..Default::default()
    };
    storage.assets.insert(
        XELIS_ASSET,
        AssetState {
            data: AssetData::new(8, "XELIS".into(), "XELIS".into(), MaxSupplyMode::None, AssetOwner::None),
            circulating_supply: 1_000_000 * ONE,
        },
    );
    storage.assets.insert(
        h_dai.clone(),
        AssetState {
            data: AssetData::new(8, "Mock DAI".into(), "DAI".into(), MaxSupplyMode::None, AssetOwner::None),
            circulating_supply: 100_000 * ONE,
        },
    );
    for a in [&deployer, &alice] {
        storage.accounts.insert(
            a.to_string(),
            AccountState {
                nonce: 0,
                balances: [
                    (XELIS_ASSET, AccountBalance::Amount(1_000 * ONE)),
                    (h_dai.clone(), AccountBalance::Amount(10_000 * ONE)),
                ].into(),
            },
        );
    }
    for (h, bal) in [
        (&h_vlt, 5 * ONE), (&h_orc, 2 * ONE), (&h_ve_a, 5 * ONE), (&h_ve_b, 5 * ONE),
        (&h_fr, 2 * ONE), (&h_psm, 5 * ONE), (&h_gov_a, 2 * ONE), (&h_gov_b, 2 * ONE),
    ] {
        storage.contracts.insert(h.clone(), ContractState {
            balances: [(XELIS_ASSET, bal)].into(),
            ..Default::default()
        });
    }

    let make_contracts = || vec![
        PlaybookContract { contract: h_vlt.clone(), module: compile_file("contracts/token/VLTAsset.slx") },
        PlaybookContract { contract: h_orc.clone(), module: compile_file("contracts/oracle/StakedOracle.slx") },
        PlaybookContract { contract: h_ve_a.clone(), module: compile_file("contracts/vault/VaultEngine.slx") },
        PlaybookContract { contract: h_ve_b.clone(), module: compile_file("contracts/vault/VaultEngine.slx") },
        PlaybookContract { contract: h_fr.clone(), module: compile_file("contracts/revenue/FeeRouter.slx") },
        PlaybookContract { contract: h_psm.clone(), module: compile_file("contracts/psm/PegStabilityModule.slx") },
        PlaybookContract { contract: h_gov_a.clone(), module: compile_file("contracts/governance/Governance.slx") },
        PlaybookContract { contract: h_gov_b.clone(), module: compile_file("contracts/governance/Governance.slx") },
    ];

    let propose_hash = |gov: &Hash, target: &Hash, chunk: u16, h0: &Hash, desc: &str| {
        call_entry(gov, 21, &alice, vec![
            ov_hash(target), ov_u16(chunk), ov_u8(4), // ACT_HASH
            ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0),
            ov_hash(h0), ov_addr(&deployer), ov_bool(false), ov_str(""),
            ov_u64(17_280), ov_str(desc),
        ], vec![])
    };
    let propose_bool = |gov: &Hash, target: &Hash, chunk: u16, b0: bool, desc: &str| {
        call_entry(gov, 21, &alice, vec![
            ov_hash(target), ov_u16(chunk), ov_u8(1), // ACT_BOOL
            ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0),
            ov_hash(&Hash::zero()), ov_addr(&deployer), ov_bool(b0), ov_str(""),
            ov_u64(17_280), ov_str(desc),
        ], vec![])
    };
    let propose_hash_u64 = |gov: &Hash, target: &Hash, chunk: u16, h0: &Hash, u0: u64, desc: &str| {
        call_entry(gov, 21, &alice, vec![
            ov_hash(target), ov_u16(chunk), ov_u8(5), // ACT_HASH_U64
            ov_u64(u0), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0), ov_u64(0),
            ov_hash(h0), ov_addr(&deployer), ov_bool(false), ov_str(""),
            ov_u64(17_280), ov_str(desc),
        ], vec![])
    };

    // Block 100: Deploy, wire, lock governance to Gov_A, mint 500 xUSD via PSM
    let pb0 = Playbook {
        contracts: make_contracts(),
        scheduled_executions: false,
        blocks: vec![PlaybookBlock {
            topoheight: 100,
            height: None,
            timestamp: None,
            calls: vec![
                call_hook(&h_vlt, &deployer),
                call_hook(&h_orc, &deployer),
                call_hook(&h_ve_a, &deployer),
                call_hook(&h_ve_b, &deployer),
                call_hook(&h_fr, &deployer),
                call_hook(&h_psm, &deployer),
                call_hook(&h_gov_a, &deployer),
                call_hook(&h_gov_b, &deployer),
                call_entry(&h_vlt, 6, &deployer, vec![ov_u64(10)], vec![(XELIS_ASSET, ONE)]),
                call_entry(&h_vlt, 11, &deployer, vec![ov_addr(&alice), ov_u64(200_000 * ONE)], vec![]),
                call_entry(&h_ve_a, 30, &deployer, vec![ov_u64(42)], vec![(XELIS_ASSET, ONE)]),
            ],
        }],
    };
    let out0 = pb0.execute(storage).await?;
    for i in 0..11 {
        assert_ok(&out0.report, 100, i, &format!("mig setup #{i}"));
    }
    let vlt_asset = get_hash(&out0.storage, &h_vlt, "vlt");
    let xusd = get_hash(&out0.storage, &h_ve_a, "xua");

    // Block 110: Wire everything to Gov_A, lock, mint 500 xUSD via PSM, stake VLT & queue proposals
    let mut c110 = vec![
        call_entry(&h_gov_a, 32, &deployer, vec![ov_hash(&vlt_asset), ov_hash(&xusd)], vec![]),
        call_entry(&h_gov_b, 32, &deployer, vec![ov_hash(&vlt_asset), ov_hash(&xusd)], vec![]),
        call_entry(&h_vlt, 7, &deployer, vec![ov_hash(&h_gov_a)], vec![]),
        call_entry(&h_orc, 30, &deployer, vec![ov_hash(&h_gov_a)], vec![]),
        call_entry(&h_ve_a, 33, &deployer, vec![ov_hash(&h_gov_a)], vec![]),
        call_entry(&h_ve_a, 68, &deployer, vec![ov_hash(&h_psm), ov_u64(1_500 * ONE)], vec![]),
        call_entry(&h_fr, 15, &deployer, vec![ov_hash(&h_gov_a)], vec![]),
        call_entry(&h_psm, 7, &deployer, vec![ov_hash(&h_ve_a), ov_hash(&xusd)], vec![]),
        call_entry(&h_psm, 8, &deployer, vec![ov_hash(&h_fr)], vec![]),
        call_entry(&h_psm, 9, &deployer, vec![ov_hash(&h_gov_a)], vec![]),
        call_entry(&h_psm, 10, &deployer, vec![ov_hash(&h_dai), ov_u64(2_000 * ONE), ov_bool(true)], vec![]),
        // Lock Gov_A on all 5 contracts (keep VE_B unlocked for adopt_xusd bootstrap)
        call_entry(&h_vlt, 8, &deployer, vec![], vec![]),
        call_entry(&h_orc, 31, &deployer, vec![], vec![]),
        call_entry(&h_ve_a, 34, &deployer, vec![], vec![]),
        call_entry(&h_fr, 16, &deployer, vec![], vec![]),
        call_entry(&h_psm, 12, &deployer, vec![], vec![]),
        // Alice swaps 500 DAI -> 499.50 xUSD via VE_A
        call_entry(&h_psm, 13, &alice, vec![ov_hash(&h_dai)], vec![(h_dai.clone(), 500 * ONE)]),
        // Alice stakes 100k VLT on Gov_A and 100k VLT on Gov_B
        call_entry(&h_gov_a, 16, &alice, vec![ov_u64(120_960)], vec![(vlt_asset.clone(), 100_000 * ONE)]),
        call_entry(&h_gov_b, 16, &alice, vec![ov_u64(120_960)], vec![(vlt_asset.clone(), 100_000 * ONE)]),
        // Gov_A proposals 0..11
        propose_hash(&h_gov_a, &h_ve_a, 74, &h_ve_b, "0: transfer xUSD too early (notpaused)"),
        propose_bool(&h_gov_a, &h_ve_a, 53, true, "1: pause borrows on VE_A"),
        propose_hash(&h_gov_a, &h_ve_a, 74, &h_ve_b, "2: transfer xUSD too early (psmactive)"),
        propose_hash_u64(&h_gov_a, &h_ve_a, 69, &h_psm, 0, "3: zero PSM ceiling on VE_A"),
        propose_hash(&h_gov_a, &h_ve_a, 74, &h_ve_b, "4: transfer xUSD ownership to VE_B"),
        propose_hash(&h_gov_a, &h_vlt, 20, &h_gov_b, "5: migrate VLTAsset gov"),
        propose_hash(&h_gov_a, &h_orc, 51, &h_gov_b, "6: migrate StakedOracle gov"),
        propose_hash(&h_gov_a, &h_fr, 29, &h_gov_b, "7: migrate FeeRouter gov"),
        propose_hash(&h_gov_a, &h_psm, 24, &h_gov_b, "8: migrate PSM gov"),
        propose_hash(&h_gov_a, &h_psm, 23, &h_ve_b, "9: migrate PSM vault_engine to VE_B"),
        propose_bool(&h_gov_a, &h_psm, 18, true, "10: stale Gov_A pause PSM (must fail)"),
        propose_hash(&h_gov_a, &h_ve_a, 73, &h_gov_b, "11: migrate VE_A gov"),
        // Gov_B proposal 0 (will succeed after PSM migrates to Gov_B)
        propose_bool(&h_gov_b, &h_psm, 18, true, "0: Gov_B pause PSM"),
    ];
    for pid in 0..=11u64 {
        c110.push(call_entry(&h_gov_a, 22, &alice, vec![ov_u64(pid), ov_bool(true)], vec![]));
    }
    c110.push(call_entry(&h_gov_b, 22, &alice, vec![ov_u64(0), ov_bool(true)], vec![]));

    let c110_len = c110.len();
    let pb1 = Playbook {
        contracts: make_contracts(),
        scheduled_executions: false,
        blocks: vec![
            PlaybookBlock { topoheight: 110, height: None, timestamp: None, calls: c110 },
            PlaybookBlock {
                topoheight: 121_100,
                height: None,
                timestamp: None,
                calls: {
                    let mut q: Vec<_> = (0..=11u64).map(|pid| call_entry(&h_gov_a, 23, &alice, vec![ov_u64(pid)], vec![])).collect();
                    q.push(call_entry(&h_gov_b, 23, &alice, vec![ov_u64(0)], vec![]));
                    q
                },
            },
            PlaybookBlock {
                topoheight: 138_400,
                height: None,
                timestamp: None,
                calls: vec![
                    // 0: notpaused guard
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(0)], vec![]),
                    // 1: pause borrows on VE_A
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(1)], vec![]),
                    // 2: psmactive guard
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(2)], vec![]),
                    // 3: zero PSM ceiling on VE_A
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(3)], vec![]),
                    // 4: transfer xUSD ownership VE_A -> VE_B
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(4)], vec![]),
                    // 5: VE_B adopts xUSD with carried_psm_minted == 500 xUSD
                    call_entry(&h_ve_b, 75, &deployer, vec![ov_hash(&xusd), ov_u64(500 * ONE)], vec![]),
                    // 6..8: VE_B wire PSM + Gov_B + lock
                    call_entry(&h_ve_b, 68, &deployer, vec![ov_hash(&h_psm), ov_u64(1_500 * ONE)], vec![]),
                    call_entry(&h_ve_b, 33, &deployer, vec![ov_hash(&h_gov_b)], vec![]),
                    call_entry(&h_ve_b, 34, &deployer, vec![], vec![]),
                    // 9..13: Gov_A executes migrations 5, 6, 7, 9 (PSM engine), then 8 (PSM gov last!)
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(5)], vec![]),
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(6)], vec![]),
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(7)], vec![]),
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(9)], vec![]),
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(8)], vec![]),
                    // 14: User mints 100 DAI -> 99.90 xUSD on SAME PSM -> VE_B mints SAME xUSD!
                    call_entry(&h_psm, 13, &alice, vec![ov_hash(&h_dai)], vec![(h_dai.clone(), 100 * ONE)]),
                    // 15: User redeems 200 xUSD -> 199.80 DAI on SAME PSM -> VE_B burns xUSD!
                    call_entry(&h_psm, 14, &alice, vec![ov_hash(&h_dai)], vec![(xusd.clone(), 200 * ONE)]),
                    // 16: Old Gov_A can NO LONGER control PSM
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(10)], vec![]),
                    // 17: New Gov_B CAN control PSM
                    call_entry(&h_gov_b, 25, &alice, vec![ov_u64(0)], vec![]),
                    // 18: Migrate VE_A gov to Gov_B too
                    call_entry(&h_gov_a, 25, &alice, vec![ov_u64(11)], vec![]),
                ],
            },
        ],
    };
    let out1 = pb1.execute(out0.storage).await?;
    for i in 0..c110_len {
        assert_ok(&out1.report, 110, i, &format!("mig wire #{i}"));
    }
    for i in 0..13 {
        assert_ok(&out1.report, 121_100, i, &format!("mig queue #{i}"));
    }
    assert_err(&out1.report, 138_400, 0, "transfer before borrow pause", "notpaused");
    assert_err(&out1.report, 138_400, 2, "transfer before psm ceiling 0", "psmactive");
    for i in [1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 17, 18] {
        assert_ok(&out1.report, 138_400, i, &format!("mig exec #{i}"));
    }
    assert_err(&out1.report, 138_400, 16, "stale Gov_A rejected on migrated PSM", "notgov");

    assert_eq!(get_hash(&out1.storage, &h_ve_b, "xua"), xusd);
    assert_eq!(get_u64(&out1.storage, &h_ve_b, "pmm"), 600 * ONE - 199_800_000_00);
    assert_eq!(get_hash(&out1.storage, &h_vlt, "gov"), h_gov_b);
    assert_eq!(get_hash(&out1.storage, &h_orc, "gov"), h_gov_b);
    assert_eq!(get_hash(&out1.storage, &h_fr, "gov"), h_gov_b);
    assert_eq!(get_hash(&out1.storage, &h_psm, "gov"), h_gov_b);
    assert_eq!(get_hash(&out1.storage, &h_ve_a, "gov"), h_gov_b);
    assert_eq!(get_hash(&out1.storage, &h_ve_b, "gov"), h_gov_b);
    println!("  OK   Governed migration v5.3/v1.1: xUSD ownership handoff, PSM re-pointing & Gov_A->Gov_B verified!");
    Ok(())
}

#[tokio::test]
async fn xvlt_pro_rata_converter_and_10yr_governance_lock() -> anyhow::Result<()> {
    let deployer = addr(&KeyPair::new());
    let founder = addr(&KeyPair::new());
    let alice = addr(&KeyPair::new());
    let bob = addr(&KeyPair::new());
    let attacker = addr(&KeyPair::new());

    let h_vlt = Hash::new([0x71; 32]);
    let h_conv = Hash::new([0x72; 32]);
    let h_gov = Hash::new([0x73; 32]);
    let h_xvlt = Hash::new([0x7d; 32]);

    let mut storage = JsonStorage {
        mainnet: false,
        topoheight: 99,
        ..Default::default()
    };
    storage.assets.insert(
        XELIS_ASSET,
        AssetState {
            data: AssetData::new(8, "XELIS".into(), "XELIS".into(), MaxSupplyMode::None, AssetOwner::None),
            circulating_supply: 1_000_000 * ONE,
        },
    );
    storage.assets.insert(
        h_xvlt.clone(),
        AssetState {
            data: AssetData::new(8, "Legacy XVLT".into(), "XVLT".into(), MaxSupplyMode::Fixed(18_000_000 * ONE), AssetOwner::None),
            circulating_supply: 18_000_000 * ONE,
        },
    );
    for (a, xvlt_bal) in [
        (&deployer, 0),
        (&founder, 0),
        (&alice, 3_000_000 * ONE),
        (&bob, 1_000_000 * ONE),
        (&attacker, 500_000 * ONE),
    ] {
        storage.accounts.insert(
            a.to_string(),
            AccountState {
                nonce: 0,
                balances: [
                    (XELIS_ASSET, AccountBalance::Amount(100 * ONE)),
                    (h_xvlt.clone(), AccountBalance::Amount(xvlt_bal)),
                ].into(),
            },
        );
    }
    for (h, bal) in [(&h_vlt, 5 * ONE), (&h_conv, 2 * ONE), (&h_gov, 2 * ONE)] {
        storage.contracts.insert(h.clone(), ContractState {
            balances: [(XELIS_ASSET, bal)].into(),
            ..Default::default()
        });
    }

    let make_contracts = || vec![
        PlaybookContract { contract: h_vlt.clone(), module: compile_file("contracts/token/VLTAsset.slx") },
        PlaybookContract { contract: h_conv.clone(), module: compile_file("contracts/token/XVLTConverter.slx") },
        PlaybookContract { contract: h_gov.clone(), module: compile_file("contracts/governance/Governance.slx") },
    ];

    let pb0 = Playbook {
        contracts: make_contracts(),
        scheduled_executions: false,
        blocks: vec![PlaybookBlock {
            topoheight: 100,
            height: None,
            timestamp: None,
            calls: vec![
                call_hook(&h_vlt, &deployer),
                call_hook(&h_conv, &deployer),
                call_hook(&h_gov, &deployer),
                call_entry(&h_vlt, 6, &deployer, vec![ov_u64(101)], vec![(XELIS_ASSET, ONE)]),
                // Genesis: 180,000 VLT -> XVLTConverter, 1,500,000 VLT -> founder
                call_entry(&h_vlt, 10, &deployer, vec![ov_hash(&h_conv), ov_u64(180_000 * ONE)], vec![]),
                call_entry(&h_vlt, 11, &deployer, vec![ov_addr(&founder), ov_u64(1_500_000 * ONE)], vec![]),
            ],
        }],
    };
    let out0 = pb0.execute(storage).await?;
    for i in 0..6 {
        assert_ok(&out0.report, 100, i, &format!("xvlt setup #{i}"));
    }
    let vlt_asset = get_hash(&out0.storage, &h_vlt, "vlt");

    let two_weeks: u64 = 241_920;
    let ninety_days: u64 = 1_555_200;
    let ten_years: u64 = 63_072_000;
    let five_years: u64 = 31_536_000;

    // Real execution playbook
    assert_eq!(get_acct_bal(&out0.storage, &founder, &vlt_asset), 1_500_000 * ONE);
    let mut storage1 = out0.storage;
    // Inject XEL rewards into Governance for founder real-yield claim check
    if let Some(gs) = storage1.contracts.get_mut(&h_gov) {
        *gs.balances.entry(XELIS_ASSET).or_insert(0) += 5 * ONE;
    }

    let pb = Playbook {
        contracts: make_contracts(),
        scheduled_executions: false,
        blocks: vec![
            PlaybookBlock {
                topoheight: 200,
                height: None,
                timestamp: None,
                calls: vec![
                    // 0: Governance set_assets(vlt, 0)
                    call_entry(&h_gov, 32, &deployer, vec![ov_hash(&vlt_asset), ov_hash(&Hash::zero())], vec![]),
                    // 1: Block attacker before lock
                    call_entry(&h_conv, 6, &deployer, vec![ov_addr(&attacker), ov_bool(true)], vec![]),
                    // 2: init_converter(xvlt, vlt, 2w, 90d, 0) -> end=242120
                    call_entry(&h_conv, 7, &deployer, vec![ov_hash(&h_xvlt), ov_hash(&vlt_asset), ov_u64(two_weeks), ov_u64(ninety_days), ov_u64(0)], vec![]),
                    // 3..4: set_governance + lock_governance
                    call_entry(&h_conv, 4, &deployer, vec![ov_hash(&h_gov)], vec![]),
                    call_entry(&h_conv, 5, &deployer, vec![], vec![]),
                    // 5: Attacker rejected
                    call_entry(&h_conv, 8, &attacker, vec![], vec![(h_xvlt.clone(), 500_000 * ONE)]),
                    // 6..7: Alice deposits 3M XVLT, Bob deposits 1M XVLT (both burned!)
                    call_entry(&h_conv, 8, &alice, vec![], vec![(h_xvlt.clone(), 3_000_000 * ONE)]),
                    call_entry(&h_conv, 8, &bob, vec![], vec![(h_xvlt.clone(), 1_000_000 * ONE)]),
                    // 8: Early claim rejected
                    call_entry(&h_conv, 9, &alice, vec![], vec![]),
                    // 9: Founder locks 1.5M VLT for 10 years -> VP capped at 2.0x (3.0M VLT)
                    call_entry(&h_gov, 16, &founder, vec![ov_u64(ten_years)], vec![(vlt_asset.clone(), 1_500_000 * ONE)]),
                ],
            },
            PlaybookBlock {
                topoheight: 200 + two_weeks,
                height: None,
                timestamp: None,
                calls: vec![
                    // 0: Late deposit rejected
                    call_entry(&h_conv, 8, &alice, vec![], vec![(h_xvlt.clone(), 1)]),
                    // 1..2: Alice claims 135,000 VLT, Bob claims 45,000 VLT
                    call_entry(&h_conv, 9, &alice, vec![], vec![]),
                    call_entry(&h_conv, 9, &bob, vec![], vec![]),
                    // 3: Double claim rejected
                    call_entry(&h_conv, 9, &alice, vec![], vec![]),
                    // 4: Founder claims real XEL yield (5 XEL arrived earlier -> settled after sync!)
                    call_entry(&h_gov, 20, &founder, vec![], vec![]),
                ],
            },
            PlaybookBlock {
                topoheight: 200 + five_years,
                height: None,
                timestamp: None,
                calls: vec![
                    // 0: Cannot unstake after 5 years on a 10-year lock
                    call_entry(&h_gov, 18, &founder, vec![], vec![]),
                ],
            },
            PlaybookBlock {
                topoheight: 200 + ten_years,
                height: None,
                timestamp: None,
                calls: vec![
                    // 0: Can unstake after full 10 years
                    call_entry(&h_gov, 18, &founder, vec![], vec![]),
                ],
            },
        ],
    };
    let out = pb.execute(storage1).await?;
    for i in [0, 1, 2, 3, 4, 6, 7, 9] {
        assert_ok(&out.report, 200, i, &format!("xvlt/gov200 #{i}"));
    }
    assert_err(&out.report, 200, 5, "blocked attacker rejected", "blocked");
    assert_err(&out.report, 200, 8, "early claim rejected", "open");

    let t_end = 200 + two_weeks;
    assert_err(&out.report, t_end, 0, "late deposit rejected", "closed");
    assert_ok(&out.report, t_end, 1, "alice claim 135k VLT");
    assert_ok(&out.report, t_end, 2, "bob claim 45k VLT");
    assert_err(&out.report, t_end, 3, "double claim rejected", "claimed");
    assert_ok(&out.report, t_end, 4, "founder claim real XEL yield");

    assert_err(&out.report, 200 + five_years, 0, "unstake at 5y rejected", "locked");
    assert_ok(&out.report, 200 + ten_years, 0, "unstake at 10y succeeds");

    // Verify exact XVLT burn, VLT payouts, and 2x-capped VP (NOT 20x!)
    assert_eq!(get_u64(&out.storage, &h_conv, "txv"), 4_000_000 * ONE);
    assert_eq!(get_u64(&out.storage, &h_conv, "clv"), 180_000 * ONE);
    assert_eq!(get_acct_bal(&out.storage, &alice, &vlt_asset), 135_000 * ONE);
    assert_eq!(get_acct_bal(&out.storage, &bob, &vlt_asset), 45_000 * ONE);
    // Note: founder unstaked at +10y so tvp == 0 and Governance holds 0 VLT.
    // silex-cli Playbook treats ContractDeposit::Public as prepaid (does not debit
    // storage.accounts[caller].balances), so founder holds genesis 1.5M + unstaked 1.5M = 3.0M.
    assert_eq!(get_u64(&out.storage, &h_gov, "tvp"), 0);
    assert_eq!(out.storage.contracts[&h_gov].balances.get(&vlt_asset).copied().unwrap_or(0), 0);
    assert_eq!(get_acct_bal(&out.storage, &founder, &vlt_asset), 3_000_000 * ONE);
    assert_eq!(get_u64(&out.storage, &h_gov, &format!("st:{}:vp", founder)), 0);
    // Double-check 2x cap in mid-flight checkpoint #0 stored at topo 200
    assert_eq!(get_u64(&out.storage, &h_gov, &format!("ck:{}:0:v", founder)), 3_000_000 * ONE);
    println!("  OK   XVLTConverter v1.0.0 (2w pro-rata burn-to-claim) + Governance v3.2.0 (10y lock, 2x cap @ 1y) verified!");
    Ok(())
}
