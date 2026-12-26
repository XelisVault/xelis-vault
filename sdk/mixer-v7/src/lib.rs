//! Experimental output proofs only. Never authorize a spend with this verifier alone.
pub mod amount;
pub mod backup;
use bulletproofs::RangeProof;
use curve25519_dalek::traits::IsIdentity;
use merlin::Transcript;
use xelis_common::{
    crypto::{
        elgamal::{Ciphertext, DecryptHandle, PedersenOpening, PublicKey},
        proofs::{CiphertextValidityProof, BP_GENS, PC_GENS},
    },
    transaction::TxVersion,
};

/// Reconstruct from trusted chain state and the complete ordered transaction.
/// spend_digest must commit to all public terms, excluding proof bytes.
#[derive(Clone, Copy)]
pub struct Context {
    pub genesis: [u8; 32],
    pub contract: [u8; 32],
    pub spend_digest: [u8; 32],
    pub index: u8,
}

pub struct Output {
    pub encrypted: Ciphertext,
    pub sender_handle: DecryptHandle,
    pub validity: CiphertextValidityProof,
    pub range: RangeProof,
}

#[derive(Debug, PartialEq)]
pub enum Error {
    InvalidStatement,
    InvalidCiphertext,
    InvalidRange,
}

fn transcript(
    ctx: Context,
    dest: &PublicKey,
    sender: &PublicKey,
    ct: &Ciphertext,
    handle: &DecryptHandle,
) -> Result<Transcript, Error> {
    if ctx.index > 1 {
        return Err(Error::InvalidStatement);
    }
    let mut t = Transcript::new(b"XVMIX7:OUTPUT:V1");
    t.append_message(b"network", &ctx.genesis);
    t.append_message(b"contract", &ctx.contract);
    t.append_message(b"spend", &ctx.spend_digest);
    t.append_message(b"index", &[ctx.index]);
    for (label, p) in [
        (b"dest".as_slice(), dest.as_point()),
        (b"sender", sender.as_point()),
        (b"C", ct.commitment().as_point()),
        (b"D", ct.handle().as_point()),
        (b"S", handle.as_point()),
    ] {
        if p.is_identity() {
            return Err(Error::InvalidStatement);
        }
        t.append_message(label, p.compress().as_bytes());
    }
    Ok(t)
}

impl Output {
    /// Use fresh one-time viewing keys and a fresh opening per output.
    /// Keep the opening private for future spends.
    pub fn prove(
        ctx: Context,
        dest: &PublicKey,
        sender: &PublicKey,
        amount: u64,
        opening: &PedersenOpening,
    ) -> Result<Self, Error> {
        let encrypted = dest.encrypt_with_opening(amount, opening);
        let sender_handle = sender.decrypt_handle(opening);
        let mut t = transcript(ctx, dest, sender, &encrypted, &sender_handle)?;
        let validity =
            CiphertextValidityProof::new(dest, sender, amount, opening, TxVersion::V2, &mut t);
        let (range, cm) =
            RangeProof::prove_single(&BP_GENS, &PC_GENS, &mut t, amount, &opening.as_scalar(), 64)
                .map_err(|_| Error::InvalidRange)?;
        if cm != encrypted.commitment().as_point().compress() {
            return Err(Error::InvalidStatement);
        }
        Ok(Self {
            encrypted,
            sender_handle,
            validity,
            range,
        })
    }

    pub fn verify(&self, ctx: Context, dest: &PublicKey, sender: &PublicKey) -> Result<(), Error> {
        let ct = &self.encrypted;
        let mut t = transcript(ctx, dest, sender, ct, &self.sender_handle)?;
        self.validity
            .verify(
                ct.commitment(),
                dest,
                sender,
                ct.handle(),
                &self.sender_handle,
                &mut t,
            )
            .map_err(|_| Error::InvalidCiphertext)?;
        let p = ct.commitment().as_point();
        self.range
            .verify_single(&BP_GENS, &PC_GENS, &mut t, &(p.clone(), p.compress()), 64)
            .map_err(|_| Error::InvalidRange)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use xelis_common::crypto::{elgamal::KeyPair, proofs::G};
    const CTX: Context = Context {
        genesis: [1; 32],
        contract: [2; 32],
        spend_digest: [3; 32],
        index: 0,
    };
    #[test]
    fn encrypted_roundtrip() {
        let a = KeyPair::new();
        let b = KeyPair::new();
        for amount in [0u64, 100_000, u64::MAX] {
            let out = Output::prove(
                CTX,
                a.get_public_key(),
                b.get_public_key(),
                amount,
                &PedersenOpening::generate_new(),
            )
            .unwrap();
            out.verify(CTX, a.get_public_key(), b.get_public_key())
                .unwrap();
            assert_eq!(
                a.decrypt_to_point(&out.encrypted),
                *G * curve25519_dalek::Scalar::from(amount)
            );
        }
    }
    #[test]
    fn reject_substitutions() {
        let a = KeyPair::new();
        let b = KeyPair::new();
        let (d, s) = (a.get_public_key(), b.get_public_key());
        let make = || Output::prove(CTX, d, s, 42, &PedersenOpening::generate_new()).unwrap();
        let mut out = make();
        for ctx in [
            Context {
                genesis: [0; 32],
                ..CTX
            },
            Context {
                contract: [0; 32],
                ..CTX
            },
            Context {
                spend_digest: [0; 32],
                ..CTX
            },
            Context { index: 1, ..CTX },
            Context { index: 2, ..CTX },
        ] {
            assert!(out.verify(ctx, d, s).is_err());
        }
        assert!(out.verify(CTX, s, d).is_err());
        let mut other = make();
        std::mem::swap(&mut out.range, &mut other.range);
        assert_eq!(out.verify(CTX, d, s), Err(Error::InvalidRange));
        std::mem::swap(&mut out.range, &mut other.range);
        out.sender_handle = other.sender_handle;
        assert_eq!(out.verify(CTX, d, s), Err(Error::InvalidCiphertext));
    }

    #[test]
    fn xelis_proof_encoding() {
        use xelis_common::serializer::Serializer;
        let a = KeyPair::new();
        let b = KeyPair::new();
        let (d, s) = (a.get_public_key(), b.get_public_key());
        let mut out = Output::prove(CTX, d, s, 1, &PedersenOpening::generate_new()).unwrap();
        let mut v = Serializer::to_bytes(&out.validity);
        let mut r = Serializer::to_bytes(&out.range);
        out.validity = CiphertextValidityProof::from_bytes(&v).unwrap();
        out.range = <RangeProof as Serializer>::from_bytes(&r).unwrap();
        out.verify(CTX, d, s).unwrap();
        v.pop();
        r.pop();
        assert!(CiphertextValidityProof::from_bytes(&v).is_err());
        assert!(<RangeProof as Serializer>::from_bytes(&r).is_err());
    }
}
