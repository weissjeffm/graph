//! RFC 6962 / Certificate Transparency-style Append-Only Merkle Tree.
//!
//! Provides:
//! - Domain-separated leaf hashing (`0x00 || chunk_bytes`) and internal node hashing (`0x01 || L || R`)
//! - Root hash calculation for any tree size
//! - O(log N) Inclusion Proofs (verifying any BitTorrent-swarmed chunk against a signed root)
//! - O(log N) Consistency Proofs (proving a newer signed root is a strict append-only extension of an older root)

use sha2::{Digest, Sha256};

pub type Hash = [u8; 32];

/// Computes the RFC 6962 Merkle leaf hash: `SHA-256(0x00 || data)`.
pub fn hash_leaf(data: &[u8]) -> Hash {
    let mut hasher = Sha256::new();
    hasher.update([0x00]);
    hasher.update(data);
    hasher.finalize().into()
}

/// Computes the RFC 6962 internal node hash: `SHA-256(0x01 || left || right)`.
pub fn hash_children(left: &Hash, right: &Hash) -> Hash {
    let mut hasher = Sha256::new();
    hasher.update([0x01]);
    hasher.update(left);
    hasher.update(right);
    hasher.finalize().into()
}

/// Empty tree root: `SHA-256("")`.
pub fn empty_root() -> Hash {
    Sha256::digest([]).into()
}

/// Returns the largest power of two strictly less than `n` (requires `n >= 2`).
#[inline]
fn largest_power_of_two_less_than(n: usize) -> usize {
    debug_assert!(n >= 2);
    let mut k = 1usize << (usize::BITS - 1 - (n - 1).leading_zeros());
    if k >= n {
        k >>= 1;
    }
    k
}

/// Computes the Merkle Tree Hash (MTH) over a slice of pre-hashed leaves.
pub fn root_from_leaves(leaves: &[Hash]) -> Hash {
    match leaves.len() {
        0 => empty_root(),
        1 => leaves[0],
        n => {
            let k = largest_power_of_two_less_than(n);
            let left = root_from_leaves(&leaves[..k]);
            let right = root_from_leaves(&leaves[k..]);
            hash_children(&left, &right)
        }
    }
}

/// Generates an RFC 6962 inclusion proof (audit path) for `index` in `leaves[..tree_size]`.
pub fn inclusion_proof(leaves: &[Hash], index: usize, tree_size: usize) -> Option<Vec<Hash>> {
    if tree_size == 0 || tree_size > leaves.len() || index >= tree_size {
        return None;
    }
    let mut path = Vec::new();
    build_inclusion_path(&leaves[..tree_size], index, &mut path);
    Some(path)
}

fn build_inclusion_path(leaves: &[Hash], index: usize, out: &mut Vec<Hash>) {
    let n = leaves.len();
    if n <= 1 {
        return;
    }
    let k = largest_power_of_two_less_than(n);
    if index < k {
        build_inclusion_path(&leaves[..k], index, out);
        out.push(root_from_leaves(&leaves[k..]));
    } else {
        build_inclusion_path(&leaves[k..], index - k, out);
        out.push(root_from_leaves(&leaves[..k]));
    }
}

/// Verifies an RFC 6962 inclusion proof for `leaf_hash` at `index` in a tree of `tree_size`.
pub fn verify_inclusion_proof(
    leaf_hash: &Hash,
    index: u64,
    tree_size: u64,
    expected_root: &Hash,
    proof: &[Hash],
) -> bool {
    if tree_size == 0 || index >= tree_size {
        return false;
    }
    let mut fn_idx = index;
    let mut sn = tree_size - 1;
    let mut r = *leaf_hash;

    for p in proof {
        if sn == 0 {
            return false;
        }
        if (fn_idx & 1) == 1 || fn_idx == sn {
            r = hash_children(p, &r);
            while (fn_idx & 1) == 0 && fn_idx != 0 {
                fn_idx >>= 1;
                sn >>= 1;
            }
        } else {
            r = hash_children(&r, p);
        }
        fn_idx >>= 1;
        sn >>= 1;
    }

    sn == 0 && &r == expected_root
}

/// Generates an RFC 6962 consistency proof proving `leaves[..old_size]` is a prefix
/// of `leaves[..new_size]`.
pub fn consistency_proof(leaves: &[Hash], old_size: usize, new_size: usize) -> Option<Vec<Hash>> {
    if old_size == 0 || old_size > new_size || new_size > leaves.len() {
        return None;
    }
    if old_size == new_size {
        return Some(Vec::new());
    }
    let mut out = Vec::new();
    build_consistency_subproof(&leaves[..new_size], old_size, true, &mut out);
    Some(out)
}

fn build_consistency_subproof(
    leaves: &[Hash],
    m: usize,
    start_from_old_root: bool,
    out: &mut Vec<Hash>,
) {
    let n = leaves.len();
    if m == n {
        if !start_from_old_root {
            out.push(root_from_leaves(leaves));
        }
        return;
    }
    let k = largest_power_of_two_less_than(n);
    if m <= k {
        build_consistency_subproof(&leaves[..k], m, start_from_old_root, out);
        out.push(root_from_leaves(&leaves[k..]));
    } else {
        build_consistency_subproof(&leaves[k..], m - k, false, out);
        out.push(root_from_leaves(&leaves[..k]));
    }
}

/// Verifies an RFC 6962 consistency proof proving that `(old_size, old_root)` is
/// an append-only prefix of `(new_size, new_root)`.
pub fn verify_consistency_proof(
    old_size: u64,
    old_root: &Hash,
    new_size: u64,
    new_root: &Hash,
    proof: &[Hash],
) -> bool {
    if old_size == 0 || old_size > new_size {
        return false;
    }
    if old_size == new_size {
        return proof.is_empty() && old_root == new_root;
    }
    if proof.is_empty() {
        return false;
    }

    let mut fn_idx = old_size - 1;
    let mut sn = new_size - 1;

    // Shift out trailing 1-bits common to `old_size - 1` (power-of-two prefix).
    while (fn_idx & 1) == 1 {
        fn_idx >>= 1;
        sn >>= 1;
    }

    let (mut fr, mut sr, rest) = if old_size.is_power_of_two() {
        (*old_root, *old_root, proof)
    } else {
        (proof[0], proof[0], &proof[1..])
    };

    for c in rest {
        if sn == 0 {
            return false;
        }
        if (fn_idx & 1) == 1 || fn_idx == sn {
            fr = hash_children(c, &fr);
            sr = hash_children(c, &sr);
            while (fn_idx & 1) == 0 && fn_idx != 0 {
                fn_idx >>= 1;
                sn >>= 1;
            }
        } else {
            sr = hash_children(&sr, c);
        }
        fn_idx >>= 1;
        sn >>= 1;
    }

    sn == 0 && &fr == old_root && &sr == new_root
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn inclusion_proofs_all_sizes_and_indices() {
        let leaves: Vec<Hash> = (0u32..32)
            .map(|i| hash_leaf(format!("chunk-{i}").as_bytes()))
            .collect();

        for size in 1..=leaves.len() {
            let root = root_from_leaves(&leaves[..size]);
            for idx in 0..size {
                let proof = inclusion_proof(&leaves, idx, size).unwrap();
                assert!(
                    verify_inclusion_proof(&leaves[idx], idx as u64, size as u64, &root, &proof),
                    "inclusion failed for size={size} idx={idx}"
                );

                // Tampering with leaf must fail
                let bad_leaf = hash_leaf(b"tampered");
                assert!(!verify_inclusion_proof(
                    &bad_leaf,
                    idx as u64,
                    size as u64,
                    &root,
                    &proof
                ));
            }
        }
    }

    #[test]
    fn consistency_proofs_all_pairs() {
        let leaves: Vec<Hash> = (0u32..32)
            .map(|i| hash_leaf(format!("chunk-{i}").as_bytes()))
            .collect();

        for new_size in 1..=leaves.len() {
            let new_root = root_from_leaves(&leaves[..new_size]);
            for old_size in 1..=new_size {
                let old_root = root_from_leaves(&leaves[..old_size]);
                let proof = consistency_proof(&leaves, old_size, new_size).unwrap();
                assert!(
                    verify_consistency_proof(
                        old_size as u64,
                        &old_root,
                        new_size as u64,
                        &new_root,
                        &proof
                    ),
                    "consistency failed for old={old_size} new={new_size}"
                );

                // Forked history (altered leaf inside old prefix) must fail consistency
                if old_size < new_size {
                    let mut forked = leaves[..new_size].to_vec();
                    forked[0] = hash_leaf(b"forked-chunk-0");
                    let forked_root = root_from_leaves(&forked);
                    let forked_proof = consistency_proof(&forked, old_size, new_size).unwrap();
                    assert!(!verify_consistency_proof(
                        old_size as u64,
                        &old_root,
                        new_size as u64,
                        &forked_root,
                        &forked_proof
                    ));
                }
            }
        }
    }
}
