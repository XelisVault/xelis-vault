//! Wallet-side arithmetic. Never send the plaintext input or change to a relay.
//! Consensus must separately prove conservation over the committed values.
use xelis_common::config::{COIN_VALUE, MAXIMUM_SUPPLY};

/// Exact decimal XEL to atomic units, independent of browser float rounding.
pub fn deposit_atomic(text: &str) -> Option<u64> {
    let (whole, fraction) = match text.split_once('.') {
        Some((_, "")) => return None,
        Some(pair) => pair,
        None => (text, ""),
    };
    if whole.is_empty()
        || fraction.len() > 8
        || !whole
            .bytes()
            .chain(fraction.bytes())
            .all(|b| b.is_ascii_digit())
    {
        return None;
    }
    let base = whole.parse::<u64>().ok()?.checked_mul(COIN_VALUE)?;
    let sub = fraction
        .bytes()
        .fold(0u64, |n, b| 10 * n + u64::from(b - b'0'));
    let amount = base.checked_add(sub * 10u64.pow(8 - fraction.len() as u32))?;
    (1..=MAXIMUM_SUPPLY).contains(&amount).then_some(amount)
}

#[derive(Debug, PartialEq)]
pub struct Withdrawal {
    pub public_out: u64,
    pub change: u64,
}

impl Withdrawal {
    /// All quantities are atomic. The recipient receives exactly payout.
    pub fn plan(input: u64, payout: u64, bounty: u64, protocol_fee: u64) -> Option<Self> {
        if input > MAXIMUM_SUPPLY || payout == 0 {
            return None;
        }
        let public_out = payout.checked_add(bounty)?.checked_add(protocol_fee)?;
        Some(Self {
            public_out,
            change: input.checked_sub(public_out)?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_deposits() {
        for (text, amount) in [
            ("0.00000001", 1),
            ("0.12345678", 12345678),
            ("9.01", 901000000),
            ("18400000", MAXIMUM_SUPPLY),
        ] {
            assert_eq!(deposit_atomic(text), Some(amount));
        }
        for text in [
            "",
            "0",
            "0.000000001",
            "1e4",
            "-1",
            "1.",
            "1.0.0",
            "18400001",
            "18446744073709551615",
        ] {
            assert_eq!(deposit_atomic(text), None);
        }
    }
    #[test]
    fn all_small_splits_conserve_units() {
        for input in 1..=128 {
            for payout in 1..=input {
                for bounty in 0..=4 {
                    let result = Withdrawal::plan(input, payout, bounty, 1);
                    assert_eq!(result.is_some(), payout + bounty + 1 <= input);
                    if let Some(plan) = result {
                        assert_eq!(plan.public_out, payout + bounty + 1);
                        assert_eq!(plan.public_out + plan.change, input);
                    }
                }
            }
        }
        assert!(Withdrawal::plan(1, u64::MAX, 1, 1).is_none());
        assert!(Withdrawal::plan(1, 0, 1, 0).is_none());
    }
}
