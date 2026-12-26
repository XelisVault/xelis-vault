//! Local change-note backups for the devnet fixture. Use a separate random
//! 32-byte recovery key. Never send that key to the relay or contract.
use chacha20poly1305::{
    aead::{Aead, Payload},
    KeyInit, XChaCha20Poly1305, XNonce,
};
use curve25519_dalek::Scalar;
use xelis_common::{
    crypto::{
        elgamal::{Ciphertext, KeyPair, PrivateKey},
        proofs::G,
    },
    serializer::Serializer,
};
use zeroize::Zeroizing;

const MAGIC: &[u8; 5] = b"XVCH1";
const HEADER: usize = MAGIC.len() + 32;
const BODY: usize = HEADER + 24;

#[derive(Debug, PartialEq)]
pub enum BackupError {
    Randomness,
    Invalid,
}

pub fn recovery_key() -> Result<Zeroizing<[u8; 32]>, BackupError> {
    let mut key = Zeroizing::new([0u8; 32]);
    getrandom::fill(key.as_mut()).map_err(|_| BackupError::Randomness)?;
    Ok(key)
}

pub struct NoteContext<'a> {
    pub genesis: [u8; 32],
    pub contract: [u8; 32],
    pub ciphertext: &'a Ciphertext,
}

impl NoteContext<'_> {
    fn aad(&self, header: &[u8]) -> Vec<u8> {
        let mut data = header.to_vec();
        data.extend(self.genesis);
        data.extend(self.contract);
        data.extend(
            self.ciphertext
                .commitment()
                .as_point()
                .compress()
                .to_bytes(),
        );
        data.extend(self.ciphertext.handle().as_point().compress().to_bytes());
        data
    }
    fn check(&self, key: &KeyPair, amount: u64) -> Result<(), BackupError> {
        if key.decrypt_to_point(self.ciphertext) != *G * Scalar::from(amount) {
            return Err(BackupError::Invalid);
        }
        Ok(())
    }
    pub fn seal(
        &self,
        recovery: &[u8; 32],
        key: &KeyPair,
        amount: u64,
    ) -> Result<Vec<u8>, BackupError> {
        self.check(key, amount)?;
        let mut record = MAGIC.to_vec();
        record.extend(key.get_public_key().as_point().compress().to_bytes());
        let mut nonce = XNonce::default();
        getrandom::fill(&mut nonce).map_err(|_| BackupError::Randomness)?;
        let mut plain = Zeroizing::new([0u8; 40]);
        plain[..32].copy_from_slice(key.get_private_key().as_scalar().as_bytes());
        plain[32..].copy_from_slice(&amount.to_be_bytes());
        let sealed = XChaCha20Poly1305::new(recovery.into())
            .encrypt(
                &nonce,
                Payload {
                    msg: plain.as_ref(),
                    aad: &self.aad(&record),
                },
            )
            .map_err(|_| BackupError::Invalid)?;
        record.extend_from_slice(&nonce);
        record.extend(sealed);
        Ok(record)
    }
    pub fn restore(
        &self,
        recovery: &[u8; 32],
        record: &[u8],
    ) -> Result<(KeyPair, u64), BackupError> {
        if record.len() != BODY + 40 + 16 || !record.starts_with(MAGIC) {
            return Err(BackupError::Invalid);
        }
        let nonce = XNonce::try_from(&record[HEADER..BODY]).map_err(|_| BackupError::Invalid)?;
        let plain = Zeroizing::new(
            XChaCha20Poly1305::new(recovery.into())
                .decrypt(
                    &nonce,
                    Payload {
                        msg: &record[BODY..],
                        aad: &self.aad(&record[..HEADER]),
                    },
                )
                .map_err(|_| BackupError::Invalid)?,
        );
        let key = KeyPair::from_private_key(
            PrivateKey::from_bytes(&plain[..32]).map_err(|_| BackupError::Invalid)?,
        );
        if key.get_public_key().as_point().compress().as_bytes() != &record[MAGIC.len()..HEADER] {
            return Err(BackupError::Invalid);
        }
        let amount = u64::from_be_bytes(plain[32..].try_into().map_err(|_| BackupError::Invalid)?);
        self.check(&key, amount)?;
        Ok((key, amount))
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn backup_roundtrip_and_rejection() {
        let note = KeyPair::new();
        let ct = note.get_public_key().encrypt(123u64);
        let mut ctx = NoteContext {
            genesis: [1; 32],
            contract: [2; 32],
            ciphertext: &ct,
        };
        let key = recovery_key().unwrap();
        let b = ctx.seal(&key, &note, 123).unwrap();
        assert_ne!(b, ctx.seal(&key, &note, 123).unwrap());
        assert_eq!(ctx.restore(&key, &b).unwrap().1, 123);
        assert!(ctx.seal(&key, &note, 124).is_err());
        assert!(ctx.restore(&recovery_key().unwrap(), &b).is_err());
        for i in 0..b.len() {
            let mut broken = b.clone();
            broken[i] ^= 1;
            assert!(ctx.restore(&key, &broken).is_err());
            assert!(ctx.restore(&key, &b[..i]).is_err());
        }
        ctx.genesis = [3; 32];
        assert!(ctx.restore(&key, &b).is_err());
        ctx.genesis = [1; 32];
        ctx.contract = [4; 32];
        assert!(ctx.restore(&key, &b).is_err());
        ctx.contract = [2; 32];
        let other = note.get_public_key().encrypt(123u64);
        ctx.ciphertext = &other;
        assert!(ctx.restore(&key, &b).is_err());
    }
}
