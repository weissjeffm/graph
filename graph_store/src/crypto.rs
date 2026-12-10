//! Cryptographic primitives for Subverse streams:
//! - Ed25519 signing and verification for `StreamHead`s
//! - Deterministic ChaCha20-Poly1305 AEAD chunk encryption using HKDF-SHA256,
//!   so chunks reconstructed from SQLite re-encrypt to byte-for-byte identical ciphertext.

use crate::error::{Result, StoreError};
use crate::merkle::Hash;
use base64ct::{Base64UrlUnpadded, Encoding};
use chacha20poly1305::aead::{Aead, KeyInit, Payload};
use chacha20poly1305::{ChaCha20Poly1305, Key, Nonce};
use ed25519_dalek::{Signature, Signer, SigningKey, Verifier, VerifyingKey};
use hkdf::Hkdf;
use rand_core::{OsRng, RngCore};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::sync::{Arc, OnceLock};
use x25519_dalek::{PublicKey as X25519PublicKey, StaticSecret as X25519Secret};

pub type StreamKey = [u8; 32];

/// Encodes bytes as unpadded URL-safe Base64 (matching `kcats` `#b64 "..."`, 43 chars for 32 bytes).
pub fn encode_b64(bytes: &[u8]) -> String {
    let mut buf = vec![0u8; Base64UrlUnpadded::encoded_len(bytes)];
    Base64UrlUnpadded::encode(bytes, &mut buf)
        .expect("exact base64 buffer length")
        .to_string()
}

/// Decodes a 32-byte digest from unpadded URL-safe Base64 (43 chars) or hex (64 chars).
pub fn decode_digest_32(s: &str) -> Result<[u8; 32]> {
    let mut buf = [0u8; 48];
    if let Ok(decoded) = Base64UrlUnpadded::decode(s, &mut buf) {
        if let Ok(arr) = decoded.try_into() {
            return Ok(arr);
        }
    }
    if s.len() == 64 {
        if let Ok(vec) = hex::decode(s) {
            if let Ok(arr) = vec.try_into() {
                return Ok(arr);
            }
        }
    }
    Err(StoreError::InvalidData(format!(
        "expected 32-byte URL-safe base64 (43 chars) digest, got '{s}'"
    )))
}

/// Metadata returned when a script-authenticated `StreamHead` passes verification.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerifiedScriptHead {
    /// Entry-ordered runtime trace of 32-byte `script_hash`es whose `authenticate` calls succeeded
    /// (from top-level script at index `0` down to leaf scripts at higher indices).
    pub trace: Vec<[u8; 32]>,
    /// Effective leaf signer `script_hash` (first script in `trace` after the last delegation hop).
    pub signer_hash: Option<[u8; 32]>,
}

/// Pluggable verifier for `auth_mode == "script"` stream heads (e.g. `kcats` `authenticate`).
pub trait HeadVerifier: Send + Sync {
    fn verify_script_head(
        &self,
        script_hash: &[u8; 32],
        signing_bytes: &[u8],
        signature_payload: &[u8],
    ) -> Result<VerifiedScriptHead>;

    /// Verifies a script-authenticated `StreamHead` with access to locally cached `LockScript`
    /// preimages (`script_hash -> script_edn`). Implementations MUST still verify
    /// `hash(script_edn) == expected_hash` before executing any looked-up script.
    fn verify_script_head_with_preimages(
        &self,
        script_hash: &[u8; 32],
        signing_bytes: &[u8],
        signature_payload: &[u8],
        _lookup_preimage: &dyn Fn(&[u8; 32]) -> Option<String>,
    ) -> Result<VerifiedScriptHead> {
        self.verify_script_head(script_hash, signing_bytes, signature_payload)
    }
}

static DEFAULT_HEAD_VERIFIER: OnceLock<Arc<dyn HeadVerifier>> = OnceLock::new();

/// Registers the process-wide default [`HeadVerifier`] used by [`crate::GraphStore`] instances.
pub fn set_default_head_verifier(verifier: Arc<dyn HeadVerifier>) {
    let _ = DEFAULT_HEAD_VERIFIER.set(verifier);
}

/// Returns the registered process-wide default [`HeadVerifier`], if any.
pub fn default_head_verifier() -> Option<Arc<dyn HeadVerifier>> {
    DEFAULT_HEAD_VERIFIER.get().cloned()
}

/// Signed commitment to an append-only stream's Merkle tree state.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StreamHead {
    pub stream_id: String,
    pub tree_size: u64,
    pub seq_end: u64,
    pub root_hash: Hash,
    pub timestamp: i64,
    pub signature: Vec<u8>,
}

impl StreamHead {
    /// Canonical domain-separated bytes signed by the stream's Ed25519 key.
    pub fn signing_bytes(
        stream_id: &str,
        tree_size: u64,
        seq_end: u64,
        root_hash: &Hash,
        timestamp: i64,
    ) -> Vec<u8> {
        let mut buf = Vec::with_capacity(64 + stream_id.len());
        buf.extend_from_slice(b"subverse-stream-head-v1\0");
        buf.extend_from_slice(&(stream_id.len() as u32).to_be_bytes());
        buf.extend_from_slice(stream_id.as_bytes());
        buf.extend_from_slice(&tree_size.to_be_bytes());
        buf.extend_from_slice(&seq_end.to_be_bytes());
        buf.extend_from_slice(root_hash);
        buf.extend_from_slice(&timestamp.to_be_bytes());
        buf
    }

    pub fn sign(
        signing_key: &SigningKey,
        stream_id: impl Into<String>,
        tree_size: u64,
        seq_end: u64,
        root_hash: Hash,
        timestamp: i64,
    ) -> Self {
        let stream_id = stream_id.into();
        let msg = Self::signing_bytes(&stream_id, tree_size, seq_end, &root_hash, timestamp);
        let sig = signing_key.sign(&msg);
        Self {
            stream_id,
            tree_size,
            seq_end,
            root_hash,
            timestamp,
            signature: sig.to_bytes().to_vec(),
        }
    }

    pub fn verify(&self, pubkey_bytes: &[u8]) -> Result<()> {
        let vk_bytes: [u8; 32] = pubkey_bytes
            .try_into()
            .map_err(|_| StoreError::InvalidKey("expected 32-byte Ed25519 pubkey".into()))?;
        let vk = VerifyingKey::from_bytes(&vk_bytes)
            .map_err(|e| StoreError::InvalidKey(e.to_string()))?;

        let sig_bytes: [u8; 64] = self
            .signature
            .as_slice()
            .try_into()
            .map_err(|_| StoreError::InvalidSignature(self.stream_id.clone()))?;
        let sig = Signature::from_bytes(&sig_bytes);

        let msg = Self::signing_bytes(
            &self.stream_id,
            self.tree_size,
            self.seq_end,
            &self.root_hash,
            self.timestamp,
        );
        vk.verify(&msg, &sig)
            .map_err(|_| StoreError::InvalidSignature(self.stream_id.clone()))
    }
}

/// Generates a fresh Ed25519 signing keypair.
pub fn generate_signing_key() -> SigningKey {
    SigningKey::generate(&mut OsRng)
}

/// Generates a fresh random 32-byte symmetric stream key.
pub fn generate_stream_key() -> StreamKey {
    let mut key = [0u8; 32];
    OsRng.fill_bytes(&mut key);
    key
}

/// Generates a fresh random 32-byte master secret for deriving `(stream_id, stream_key)`.
pub fn generate_stream_secret() -> [u8; 32] {
    generate_stream_key()
}

/// Deterministically derives an Ed25519 signing keypair `(secret_bytes, public_bytes)` from arbitrary seed bytes.
pub fn signing_keypair_from_seed(seed: &[u8]) -> ([u8; 32], [u8; 32]) {
    let secret_bytes: [u8; 32] = if seed.len() == 32 {
        let mut arr = [0u8; 32];
        arr.copy_from_slice(seed);
        arr
    } else {
        Sha256::digest(seed).into()
    };
    let sk = SigningKey::from_bytes(&secret_bytes);
    let pk = sk.verifying_key().to_bytes();
    (secret_bytes, pk)
}

/// Deterministically derives an X25519 Diffie-Hellman keypair `(secret_bytes, public_bytes)` from arbitrary seed bytes.
pub fn dh_keypair_from_seed(seed: &[u8]) -> ([u8; 32], [u8; 32]) {
    let raw: [u8; 32] = hkdf_derive_32(seed, b"subverse-x25519-seed-v1", b"keypair");
    let secret = X25519Secret::from(raw);
    let public = X25519PublicKey::from(&secret);
    (secret.to_bytes(), public.to_bytes())
}

/// Generates a fresh random X25519 Diffie-Hellman keypair `(secret_bytes, public_bytes)`.
pub fn generate_dh_keypair() -> ([u8; 32], [u8; 32]) {
    let secret = X25519Secret::random_from_rng(OsRng);
    let public = X25519PublicKey::from(&secret);
    (secret.to_bytes(), public.to_bytes())
}

/// Computes a 32-byte X25519 Diffie-Hellman shared secret.
pub fn dh_shared_secret(secret_bytes: &[u8; 32], their_public_bytes: &[u8; 32]) -> [u8; 32] {
    let secret = X25519Secret::from(*secret_bytes);
    let public = X25519PublicKey::from(*their_public_bytes);
    secret.diffie_hellman(&public).to_bytes()
}

/// Domain-separated HKDF-SHA256 derivation returning 32 bytes.
pub fn hkdf_derive_32(ikm: &[u8], salt: &[u8], info: &[u8]) -> [u8; 32] {
    let salt_opt = if salt.is_empty() { None } else { Some(salt) };
    let hk = Hkdf::<Sha256>::new(salt_opt, ikm);
    let mut out = [0u8; 32];
    hk.expand(info, &mut out)
        .expect("HKDF output length 32 is always valid");
    out
}

/// Derives a pseudorandom 256-bit `stream_id` (64-char hex) and 32-byte `StreamKey`
/// from a single 32-byte `stream_secret` capability.
///
/// Blind durability peers and DHT nodes only ever learn `stream_id` (which is cryptographically
/// indistinguishable from 256 random bits), while readers share `stream_secret` (or `stream_key`).
pub fn derive_stream_capability(stream_secret: &[u8; 32]) -> (String, StreamKey) {
    let id_bytes = hkdf_derive_32(stream_secret, b"subverse-cap-v1", b"stream-id");
    let stream_key = hkdf_derive_32(stream_secret, b"subverse-cap-v1", b"stream-key");
    (encode_b64(&id_bytes), stream_key)
}

/// Derives a directed rendezvous `(stream_id, stream_key)` from an X25519 shared secret
/// and `(sender_id, recipient_id)` (matching `roadmap.org`'s `H(b|a|s)` introduction flow).
pub fn derive_rendezvous_capability(
    dh_shared: &[u8; 32],
    sender_id: &[u8],
    recipient_id: &[u8],
) -> (String, StreamKey) {
    let mut salt = Vec::with_capacity(sender_id.len() + recipient_id.len() + 24);
    salt.extend_from_slice(b"subverse-rendezvous-v1:");
    salt.extend_from_slice(&(sender_id.len() as u32).to_be_bytes());
    salt.extend_from_slice(sender_id);
    salt.extend_from_slice(&(recipient_id.len() as u32).to_be_bytes());
    salt.extend_from_slice(recipient_id);

    let id_bytes = hkdf_derive_32(dh_shared, &salt, b"stream-id");
    let stream_key = hkdf_derive_32(dh_shared, &salt, b"stream-key");
    (encode_b64(&id_bytes), stream_key)
}

/// Domain-separated 256-bit Kademlia DHT provider key for `stream_id`.
pub fn derive_dht_key(stream_id: &str) -> [u8; 32] {
    let mut hasher = Sha256::new();
    hasher.update(b"subverse-dht-provider-v1:");
    hasher.update(stream_id.as_bytes());
    hasher.finalize().into()
}

/// General-purpose ChaCha20-Poly1305 AEAD seal:
/// - If `context` is empty, generates a random 12-byte nonce and prepends it (`[nonce12 || ciphertext]`).
/// - If `context` is non-empty, derives a deterministic 12-byte nonce via HKDF from `(key, context)`
///   and returns raw `ciphertext`.
pub fn aead_seal(
    key: &[u8; 32],
    context: &[u8],
    aad: &[u8],
    plaintext: &[u8],
) -> Result<Vec<u8>> {
    let cipher = ChaCha20Poly1305::new(Key::from_slice(key));
    if context.is_empty() {
        let mut nonce_bytes = [0u8; 12];
        OsRng.fill_bytes(&mut nonce_bytes);
        let ct = cipher
            .encrypt(
                Nonce::from_slice(&nonce_bytes),
                Payload {
                    msg: plaintext,
                    aad,
                },
            )
            .map_err(|e| StoreError::Crypto(format!("aead_seal failed: {e}")))?;
        let mut out = Vec::with_capacity(12 + ct.len());
        out.extend_from_slice(&nonce_bytes);
        out.extend_from_slice(&ct);
        Ok(out)
    } else {
        let hk = Hkdf::<Sha256>::new(Some(b"subverse-aead-nonce-v1"), key);
        let mut okm = [0u8; 44];
        hk.expand(context, &mut okm)
            .expect("HKDF output length 44 is valid");
        let sub_cipher = ChaCha20Poly1305::new(Key::from_slice(&okm[..32]));
        sub_cipher
            .encrypt(
                Nonce::from_slice(&okm[32..44]),
                Payload {
                    msg: plaintext,
                    aad,
                },
            )
            .map_err(|e| StoreError::Crypto(format!("aead_seal failed: {e}")))
    }
}

/// General-purpose ChaCha20-Poly1305 AEAD open (inverse of [`aead_seal`]).
pub fn aead_open(
    key: &[u8; 32],
    context: &[u8],
    aad: &[u8],
    ciphertext: &[u8],
) -> Result<Vec<u8>> {
    if context.is_empty() {
        if ciphertext.len() < 12 + 16 {
            return Err(StoreError::Crypto("ciphertext too short".into()));
        }
        let cipher = ChaCha20Poly1305::new(Key::from_slice(key));
        let (nonce_bytes, ct) = ciphertext.split_at(12);
        cipher
            .decrypt(
                Nonce::from_slice(nonce_bytes),
                Payload { msg: ct, aad },
            )
            .map_err(|e| StoreError::Crypto(format!("aead_open failed: {e}")))
    } else {
        let hk = Hkdf::<Sha256>::new(Some(b"subverse-aead-nonce-v1"), key);
        let mut okm = [0u8; 44];
        hk.expand(context, &mut okm)
            .expect("HKDF output length 44 is valid");
        let sub_cipher = ChaCha20Poly1305::new(Key::from_slice(&okm[..32]));
        sub_cipher
            .decrypt(
                Nonce::from_slice(&okm[32..44]),
                Payload {
                    msg: ciphertext,
                    aad,
                },
            )
            .map_err(|e| StoreError::Crypto(format!("aead_open failed: {e}")))
    }
}

fn derive_chunk_key_and_nonce(
    stream_key: &StreamKey,
    stream_id: &str,
    chunk_index: u64,
) -> ([u8; 32], [u8; 12]) {
    let hk = Hkdf::<Sha256>::new(Some(stream_id.as_bytes()), stream_key);
    let mut info = Vec::with_capacity(26);
    info.extend_from_slice(b"subverse-chunk-v1:");
    info.extend_from_slice(&chunk_index.to_be_bytes());

    let mut okm = [0u8; 44]; // 32-byte key + 12-byte nonce
    hk.expand(&info, &mut okm)
        .expect("HKDF output length 44 is always valid");

    let mut key = [0u8; 32];
    let mut nonce = [0u8; 12];
    key.copy_from_slice(&okm[..32]);
    nonce.copy_from_slice(&okm[32..44]);
    (key, nonce)
}

fn chunk_aad(stream_id: &str, chunk_index: u64, seq_start: u64, seq_end: u64) -> Vec<u8> {
    let mut aad = Vec::with_capacity(stream_id.len() + 32);
    aad.extend_from_slice(b"subverse-aad-v1\0");
    aad.extend_from_slice(stream_id.as_bytes());
    aad.extend_from_slice(&chunk_index.to_be_bytes());
    aad.extend_from_slice(&seq_start.to_be_bytes());
    aad.extend_from_slice(&seq_end.to_be_bytes());
    aad
}

/// Deterministically encrypts a chunk payload with ChaCha20-Poly1305.
/// Because `(key, nonce, AAD)` are derived deterministically from `(stream_key, stream_id, chunk_index, seq_start, seq_end)`,
/// reconstructing the plaintext from SQLite and re-encrypting always yields identical wire bytes.
pub fn encrypt_chunk(
    stream_key: &StreamKey,
    stream_id: &str,
    chunk_index: u64,
    seq_start: u64,
    seq_end: u64,
    plaintext: &[u8],
) -> Result<Vec<u8>> {
    let (key_bytes, nonce_bytes) = derive_chunk_key_and_nonce(stream_key, stream_id, chunk_index);
    let cipher = ChaCha20Poly1305::new(Key::from_slice(&key_bytes));
    let aad = chunk_aad(stream_id, chunk_index, seq_start, seq_end);
    cipher
        .encrypt(
            Nonce::from_slice(&nonce_bytes),
            Payload {
                msg: plaintext,
                aad: &aad,
            },
        )
        .map_err(|e| StoreError::Crypto(format!("encrypt failed: {e}")))
}

/// Decrypts a chunk payload encrypted with [`encrypt_chunk`].
pub fn decrypt_chunk(
    stream_key: &StreamKey,
    stream_id: &str,
    chunk_index: u64,
    seq_start: u64,
    seq_end: u64,
    ciphertext: &[u8],
) -> Result<Vec<u8>> {
    let (key_bytes, nonce_bytes) = derive_chunk_key_and_nonce(stream_key, stream_id, chunk_index);
    let cipher = ChaCha20Poly1305::new(Key::from_slice(&key_bytes));
    let aad = chunk_aad(stream_id, chunk_index, seq_start, seq_end);
    cipher
        .decrypt(
            Nonce::from_slice(&nonce_bytes),
            Payload {
                msg: ciphertext,
                aad: &aad,
            },
        )
        .map_err(|e| StoreError::Crypto(format!("decrypt failed: {e}")))
}

/// Derives the 32-byte Kademlia DHT provider lookup key for a content-addressed blob.
pub fn derive_blob_dht_key(merkle_root: &Hash) -> [u8; 32] {
    let mut hasher = Sha256::new();
    hasher.update(b"subverse-blob-dht-v1\0");
    hasher.update(merkle_root);
    hasher.finalize().into()
}

fn derive_blob_chunk_key_and_nonce(blob_key: &StreamKey, chunk_index: u64) -> ([u8; 32], [u8; 12]) {
    let hk = Hkdf::<Sha256>::new(Some(b"subverse-blob-v1"), blob_key);
    let mut info = Vec::with_capacity(32);
    info.extend_from_slice(b"subverse-blob-chunk-v1:");
    info.extend_from_slice(&chunk_index.to_be_bytes());

    let mut okm = [0u8; 44];
    hk.expand(&info, &mut okm)
        .expect("HKDF output length 44 is always valid");

    let mut key = [0u8; 32];
    let mut nonce = [0u8; 12];
    key.copy_from_slice(&okm[..32]);
    nonce.copy_from_slice(&okm[32..44]);
    (key, nonce)
}

/// Deterministically encrypts a fixed-offset binary blob chunk with ChaCha20-Poly1305.
/// Output length is always `plaintext.len() + 16`.
pub fn encrypt_blob_chunk(
    blob_key: &StreamKey,
    chunk_index: u64,
    plaintext: &[u8],
) -> Result<Vec<u8>> {
    let (key_bytes, nonce_bytes) = derive_blob_chunk_key_and_nonce(blob_key, chunk_index);
    let cipher = ChaCha20Poly1305::new(Key::from_slice(&key_bytes));
    let aad = chunk_index.to_be_bytes();
    cipher
        .encrypt(
            Nonce::from_slice(&nonce_bytes),
            Payload {
                msg: plaintext,
                aad: &aad,
            },
        )
        .map_err(|e| StoreError::Crypto(format!("encrypt_blob_chunk failed: {e}")))
}

/// Decrypts a binary blob chunk encrypted with [`encrypt_blob_chunk`].
pub fn decrypt_blob_chunk(
    blob_key: &StreamKey,
    chunk_index: u64,
    ciphertext: &[u8],
) -> Result<Vec<u8>> {
    let (key_bytes, nonce_bytes) = derive_blob_chunk_key_and_nonce(blob_key, chunk_index);
    let cipher = ChaCha20Poly1305::new(Key::from_slice(&key_bytes));
    let aad = chunk_index.to_be_bytes();
    cipher
        .decrypt(
            Nonce::from_slice(&nonce_bytes),
            Payload {
                msg: ciphertext,
                aad: &aad,
            },
        )
        .map_err(|e| StoreError::Crypto(format!("decrypt_blob_chunk failed: {e}")))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deterministic_chunk_encryption_is_reproducible() {
        let key = generate_stream_key();
        let pt = b"hello subverse stream";
        let c1 = encrypt_chunk(&key, "stream_a", 0, 0, 5, pt).unwrap();
        let c2 = encrypt_chunk(&key, "stream_a", 0, 0, 5, pt).unwrap();
        assert_eq!(c1, c2);

        let dec = decrypt_chunk(&key, "stream_a", 0, 0, 5, &c1).unwrap();
        assert_eq!(dec, pt);

        // Wrong chunk_index or seq bounds must fail authentication
        assert!(decrypt_chunk(&key, "stream_a", 1, 0, 5, &c1).is_err());
        assert!(decrypt_chunk(&key, "stream_a", 0, 0, 6, &c1).is_err());
    }

    #[test]
    fn stream_head_sign_and_verify() {
        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let head = StreamHead::sign(&sk, "stream_a", 3, 42, [7u8; 32], 1_700_000_000);
        head.verify(&pk).unwrap();

        let mut tampered = head.clone();
        tampered.seq_end = 43;
        assert!(tampered.verify(&pk).is_err());
    }

    #[test]
    fn x25519_dh_and_rendezvous_capability_match() {
        let (alice_sk, alice_pk) = dh_keypair_from_seed(b"alice-dh-seed");
        let (bob_sk, bob_pk) = dh_keypair_from_seed(b"bob-dh-seed");

        let shared_ab = dh_shared_secret(&alice_sk, &bob_pk);
        let shared_ba = dh_shared_secret(&bob_sk, &alice_pk);
        assert_eq!(shared_ab, shared_ba);

        let (id1, key1) = derive_rendezvous_capability(&shared_ab, b"bob_hash", b"alice_hash");
        let (id2, key2) = derive_rendezvous_capability(&shared_ba, b"bob_hash", b"alice_hash");
        assert_eq!(id1, id2);
        assert_eq!(id1.len(), 43);
        assert_eq!(key1, key2);
        assert_ne!(decode_digest_32(&id1).unwrap().as_slice(), key1.as_slice());
    }

    #[test]
    fn standalone_aead_random_and_deterministic_modes() {
        let key = generate_stream_key();
        let msg = b"secret introduction payload";
        let aad = b"header-v1";

        // Randomized nonce mode (empty context)
        let r1 = aead_seal(&key, &[], aad, msg).unwrap();
        let r2 = aead_seal(&key, &[], aad, msg).unwrap();
        assert_ne!(r1, r2);
        assert_eq!(aead_open(&key, &[], aad, &r1).unwrap(), msg);
        assert!(aead_open(&key, &[], b"wrong-aad", &r1).is_err());

        // Context-deterministic mode
        let d1 = aead_seal(&key, b"ctx-42", aad, msg).unwrap();
        let d2 = aead_seal(&key, b"ctx-42", aad, msg).unwrap();
        assert_eq!(d1, d2);
        assert_eq!(aead_open(&key, b"ctx-42", aad, &d1).unwrap(), msg);
        assert!(aead_open(&key, b"ctx-43", aad, &d1).is_err());
    }
}
