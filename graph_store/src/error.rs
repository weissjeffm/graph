use thiserror::Error;

pub type Result<T> = std::result::Result<T, StoreError>;

#[derive(Debug, Error)]
pub enum StoreError {
    #[error("sqlite error: {0}")]
    Sqlite(#[from] rusqlite::Error),

    #[error("io error: {0}")]
    Io(#[from] std::io::Error),

    #[error("serialization error: {0}")]
    Json(#[from] serde_json::Error),

    #[error("hex decode error: {0}")]
    Hex(#[from] hex::FromHexError),

    #[error("stream not found: {0}")]
    StreamNotFound(String),

    #[error("chunk not found: stream={stream_id} index={chunk_index}")]
    ChunkNotFound { stream_id: String, chunk_index: u64 },

    #[error("invalid signature for stream {0}")]
    InvalidSignature(String),

    #[error("invalid cryptographic key: {0}")]
    InvalidKey(String),

    #[error("encryption/decryption failed: {0}")]
    Crypto(String),

    #[error("merkle inclusion proof failed for stream {stream_id} chunk {chunk_index}")]
    InvalidInclusionProof { stream_id: String, chunk_index: u64 },

    #[error("merkle consistency proof failed for stream {stream_id} (old_size={old_size}, new_size={new_size})")]
    InvalidConsistencyProof {
        stream_id: String,
        old_size: u64,
        new_size: u64,
    },

    #[error("fork detected for stream {stream_id}: {reason}")]
    ForkDetected { stream_id: String, reason: String },

    #[error("stream {stream_id} is frozen/revoked at tree_size {frozen_tree_size} (rejected tree_size {attempted_tree_size})")]
    StreamFrozen {
        stream_id: String,
        frozen_tree_size: u64,
        attempted_tree_size: u64,
    },

    #[error("key/lock {key_hex} is revoked by root identity for stream {stream_id}")]
    KeyRevoked { stream_id: String, key_hex: String },

    #[error("root identity {root_id_hex} is permanently dead/revoked: {reason}")]
    IdentityDead {
        root_id_hex: String,
        reason: String,
    },

    #[error("non-contiguous sequence in stream {stream_id}: expected {expected}, got {actual}")]
    SequenceMismatch {
        stream_id: String,
        expected: u64,
        actual: u64,
    },

    #[error("invalid stream data: {0}")]
    InvalidData(String),

    #[error("cypher parse error: {0}")]
    CypherParse(String),

    #[error("cypher compile error: {0}")]
    CypherCompile(String),
}
