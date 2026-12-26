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
    let spend = |seq: u64, value: u64, c: &Ciphertext, payout: u64, bounty: u64| {
        let mut t = Transcript::new(b"XVTEST:WITHDRAW:1");
        t.append_message(b"contract", &contract);
        t.append_message(b"seq", &seq.to_be_bytes());
        t.append_message(b"recipient", &recipient.to_bytes());
        t.append_message(b"payout", &payout.to_be_bytes());
        t.append_message(b"bounty", &bounty.to_be_bytes());
        json!([
            pk,
            number(seq),
            opaque("Address", json!(recipient)),
            number(payout),
            number(bounty),
            proof(value, c, t)
        ])
    };
    let partial = spend(0, amount, &ct, 3_000_000, 100_000);
    let change = amount - 3_100_000;
    let full = spend(1, change, &(ct - 3_100_000u64), change, 0);
    println!("{}", json!({"deposit":dep,"partial":partial,"full":full}));
}
