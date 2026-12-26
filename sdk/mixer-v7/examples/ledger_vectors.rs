// Disposable devnet vectors only. No private material is serialized.
use merlin::Transcript;
use serde_json::{json, Value};
use xelis_common::{
    crypto::{
        elgamal::{Ciphertext, KeyPair},
        proofs::BalanceProof,
        Address,
    },
    serializer::Serializer,
};
fn opaque(name: &str, value: Value) -> Value {
    json!({"type":"primitive","value":{"type":"opaque","value":{"type":name,"value":value}}})
}
fn number(x: u64) -> Value {
    json!({"type":"primitive","value":{"type":"u64","value":x.to_string()}})
}
fn main() {
    let args: Vec<_> = std::env::args().collect();
    let contract: [u8; 32] = hex::decode(&args[1]).unwrap().try_into().unwrap();
    let caller = Address::from_string(&args[2]).unwrap();
    assert!(!caller.is_mainnet());
    let key = KeyPair::new();
    let pk = json!({"type":"bytes","value":hex::encode(key.get_public_key().as_point().compress().as_bytes())});
    let recipient = KeyPair::new().get_public_key().to_address(false);
    let amount = 12_345_678u64;
    let ct = key.get_public_key().encrypt(amount);
    let proof = |value: u64, c: &Ciphertext, mut t: Transcript| {
        let b = BalanceProof::prove(&key, value, c.clone(), &mut t);
        opaque("CommitmentEqualityProof", json!(b.commitment_eq_proof()))
    };
    let mut t = Transcript::new(b"XVTEST:DEPOSIT:1");
    t.append_message(b"contract", &contract);
    t.append_message(b"payer", &caller.to_bytes());
    let dep = json!([
        pk,
        opaque("Ciphertext", json!(ct.compress())),
        proof(amount, &ct, t)
    ]);
    let change_key = KeyPair::new();
    let final_key = KeyPair::new();
    let change = amount - 3_100_000;
    let (partial, next) = move_note(
        &contract,
        &key,
        &change_key,
        &ct,
        &recipient,
        3_000_000,
        100_000,
        change,
    );
    let (wrong, _) = move_note(
        &contract,
        &key,
        &change_key,
        &ct,
        &recipient,
        3_000_000,
        100_000,
        change + 1,
    );
    // Make the internal transfer using only the key recovered from the backup.
    use std::io::Write;
    use xvault_mixer_v7::backup::{recovery_key, NoteContext};
    let recovery = recovery_key().unwrap();
    let context = NoteContext {
        genesis: hex::decode(&args[3]).unwrap().try_into().unwrap(),
        contract,
        ciphertext: &next,
    };
    let backup = context.seal(&recovery, &change_key, change).unwrap();
    drop(change_key);
    let path = std::path::Path::new(&args[4]).join("test.change");
    let mut file = std::fs::File::create_new(&path).unwrap();
    file.write_all(&backup).unwrap();
    file.sync_all().unwrap();
    drop(file);
    let (change_key, restored) = context
        .restore(&recovery, &std::fs::read(path).unwrap())
        .unwrap();
    assert_eq!(restored, change);
    let (internal, last) = move_note(
        &contract,
        &change_key,
        &final_key,
        &next,
        &recipient,
        0,
        0,
        change,
    );
    let mut t = Transcript::new(b"XVTEST:CLOSE:1");
    bind(&mut t, &contract, &recipient, change, 0);
    let close = BalanceProof::prove(&final_key, change, last, &mut t);
    let full = json!([
        public(&final_key),
        opaque("Address", json!(recipient)),
        number(change),
        number(0),
        opaque(
            "CommitmentEqualityProof",
            json!(close.commitment_eq_proof())
        )
    ]);
    println!(
        "{}",
        json!({"deposit":dep,"partial":partial,"wrong":wrong,"internal":internal,"full":full})
    );
}
fn public(k: &KeyPair) -> Value {
    json!({"type":"bytes","value":hex::encode(k.get_public_key().as_point().compress().as_bytes())})
}
fn bind(t: &mut Transcript, contract: &[u8; 32], recipient: &Address, payout: u64, bounty: u64) {
    t.append_message(b"contract", contract);
    t.append_message(b"recipient", &recipient.to_bytes());
    t.append_message(b"payout", &payout.to_be_bytes());
    t.append_message(b"bounty", &bounty.to_be_bytes());
}
// The explicit change amount also lets the negative fixture claim one extra unit.
fn move_note(
    contract: &[u8; 32],
    source: &KeyPair,
    dest: &KeyPair,
    ct: &Ciphertext,
    recipient: &Address,
    payout: u64,
    bounty: u64,
    change: u64,
) -> (Value, Ciphertext) {
    use xelis_common::{
        crypto::{
            elgamal::PedersenOpening,
            proofs::{CiphertextValidityProof, CommitmentEqProof, BP_GENS, PC_GENS},
        },
        transaction::TxVersion,
    };
    let p = source.get_public_key();
    let d = dest.get_public_key();
    let opening = PedersenOpening::generate_new();
    let output = d.encrypt_with_opening(change, &opening);
    let h = p.decrypt_handle(&opening);
    let remaining = ct.clone() - payout.checked_add(bounty).unwrap();
    let mut t = Transcript::new(b"XVTEST:MOVE:1");
    bind(&mut t, contract, recipient, payout, bounty);
    for (label, point) in [
        (b"source".as_slice(), p.as_point()),
        (b"remaining", remaining.commitment().as_point()),
        (b"handle", remaining.handle().as_point()),
        (b"dest", d.as_point()),
        (b"C", output.commitment().as_point()),
        (b"D", output.handle().as_point()),
        (b"S", h.as_point()),
    ] {
        t.append_message(label, point.compress().as_bytes());
    }
    let eq = CommitmentEqProof::new(source, &remaining, &opening, change, TxVersion::V2, &mut t);
    let valid = CiphertextValidityProof::new(d, p, change, &opening, TxVersion::V2, &mut t);
    let (range, cm) = bulletproofs::RangeProof::prove_single(
        &BP_GENS,
        &PC_GENS,
        &mut t,
        change,
        &opening.as_scalar(),
        64,
    )
    .unwrap();
    assert_eq!(cm, output.commitment().as_point().compress());
    (
        json!([public(source),public(dest),opaque("Address",json!(recipient)),number(payout),number(bounty),opaque("Ciphertext",json!(output.compress())),{"type":"bytes","value":hex::encode(h.as_point().compress().as_bytes())},opaque("CommitmentEqualityProof",json!(eq)),opaque("CiphertextValidityProof",json!(valid)),opaque("RangeProof",json!(range))]),
        output,
    )
}
