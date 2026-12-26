// Dev fixtures only. No signing keys or private openings leave the process.
use serde_json::json;
use silex_types::ValueCell;
use xelis_common::{
    contract::{build_environment, ContractMetadata, ContractModule, ModuleMetadata},
    crypto::{
        elgamal::{KeyPair, PedersenOpening},
        Hash,
    },
    serializer::Serializer,
    transaction::mock::MockStorageProvider,
};
use xelis_vm::{ModuleValidator, VM};
use xvault_mixer_v7::{Context, Output};
fn main() {
    xelis_common::config::init();
    let args: Vec<_> = std::env::args().collect();
    let module = ContractModule::from_bytes(&std::fs::read(&args[1]).unwrap()).unwrap();
    let env = build_environment::<MockStorageProvider>(module.version).build();
    let validator = ModuleValidator::new(&module.module, &env);
    validator.verify().unwrap();
    let meta = ContractMetadata {
        contract_executor: Hash::zero(),
        contract_caller: None,
        contract_version: module.version,
        deposits: Default::default(),
    };
    let genesis = hex::decode(&args[2]).unwrap().try_into().unwrap();
    let ctx = Context {
        genesis,
        contract: args
            .get(3)
            .map(|id| hex::decode(id).unwrap().try_into().unwrap())
            .unwrap_or([2; 32]),
        spend_digest: [3; 32],
        index: 0,
    };
    let a = KeyPair::new();
    let b = KeyPair::new();
    let (d, s) = (a.get_public_key(), b.get_public_key());
    let bytes = |x: [u8; 32]| json!({"type":"bytes","value":hex::encode(x)});
    let opaque = |name: &str, value: serde_json::Value| json!({"type":"primitive","value":{"type":"opaque","value":{"type":name,"value":value}}});
    for amount in [
        0u64,
        1,
        10_000_000,
        12_345_678,
        100_000_001,
        1_000_000_000_000,
        u64::MAX,
    ] {
        let out = Output::prove(ctx, d, s, amount, &PedersenOpening::generate_new()).unwrap();
        let mut params = vec![
            bytes(genesis),
            bytes(ctx.contract),
            bytes(ctx.spend_digest),
            json!({"type":"primitive","value":{"type":"u8","value":0}}),
        ];
        for p in [
            d.as_point(),
            s.as_point(),
            out.encrypted.commitment().as_point(),
            out.encrypted.handle().as_point(),
            out.sender_handle.as_point(),
        ] {
            params.push(bytes(p.compress().to_bytes()));
        }
        params.push(opaque("CiphertextValidityProof", json!(out.validity)));
        params.push(opaque("RangeProof", json!(out.range)));
        for change in [None, Some(0), Some(1), Some(2), Some(4), Some(6), Some(8)] {
            let mut copy = params.clone();
            if let Some(i) = change {
                copy[i] = bytes(if i < 3 { [7; 32] } else { [0; 32] });
            }
            let cells: Vec<ValueCell> = serde_json::from_value(json!(copy)).unwrap();
            validator.verify_invoke_chunk(1, cells.iter()).unwrap();
            let mut vm = VM::<ContractMetadata>::default();
            vm.append_module(ModuleMetadata {
                module: module.module.as_ref().into(),
                metadata: (&meta).into(),
                environment: (&env).into(),
            })
            .unwrap();
            vm.context_mut().set_gas_limit(5_000_000);
            vm.invoke_chunk_with_args(1, cells.into_iter()).unwrap();
            let result = vm.run_blocking();
            if change.is_none() {
                assert_eq!(result.unwrap().to_string(), "0")
            } else {
                assert!(result.is_err())
            }
        }
        if let Some(dir) = args.get(4) {
            let path = std::path::Path::new(dir).join(format!("{amount}.json"));
            std::fs::write(path, serde_json::to_vec(&params).unwrap()).unwrap();
        }
        println!("atomic {amount}: 7 XVM checks passed");
    }
}
