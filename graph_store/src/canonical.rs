use crate::error::{Result, StoreError};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum EventOp {
    Upsert,
    Tombstone,
}

impl EventOp {
    pub fn as_str(&self) -> &'static str {
        match self {
            EventOp::Upsert => "upsert",
            EventOp::Tombstone => "tombstone",
        }
    }

    pub fn parse(s: &str) -> Result<Self> {
        match s {
            "upsert" => Ok(EventOp::Upsert),
            "tombstone" => Ok(EventOp::Tombstone),
            other => Err(StoreError::InvalidData(format!("unknown op: {other}"))),
        }
    }
}

/// Canonical event representation emitted into and parsed from stream chunks.
///
/// Field ordering is fixed and `props` is always recursively key-sorted so that
/// serializing an event produces byte-for-byte identical output on every node.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StreamEvent {
    Node {
        seq: u64,
        op: EventOp,
        id: String,
        node_type: String,
        name: String,
        properties: String, // Already canonical compact JSON string
        timestamp: i64,
    },
    Edge {
        seq: u64,
        op: EventOp,
        edge_id: String,
        source_id: String,
        relation: String,
        target_id: String,
        properties: String, // Already canonical compact JSON string
        timestamp: i64,
    },
}

impl StreamEvent {
    pub fn seq(&self) -> u64 {
        match self {
            StreamEvent::Node { seq, .. } => *seq,
            StreamEvent::Edge { seq, .. } => *seq,
        }
    }
}

/// Recursively sorts all JSON object keys and renders compact JSON with no whitespace.
pub fn canonicalize_json_value(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            entries.sort_by(|(a, _), (b, _)| a.cmp(b));
            let mut out = Map::with_capacity(entries.len());
            for (k, v) in entries {
                out.insert(k.clone(), canonicalize_json_value(v));
            }
            Value::Object(out)
        }
        Value::Array(arr) => Value::Array(arr.iter().map(canonicalize_json_value).collect()),
        other => other.clone(),
    }
}

/// Normalizes a `serde_json::Value` into a deterministic compact JSON string.
pub fn canonical_json_string(value: &Value) -> Result<String> {
    let normalized = canonicalize_json_value(value);
    Ok(serde_json::to_string(&normalized)?)
}

/// Parses a JSON string and re-serializes it in canonical sorted compact form.
pub fn normalize_json_str(raw: &str) -> Result<String> {
    let val: Value = serde_json::from_str(raw)?;
    canonical_json_string(&val)
}

/// Computes a deterministic default `edge_id` for an edge when the caller does not
/// supply an explicit one.
pub fn default_edge_id(source_id: &str, relation: &str, target_id: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(b"subverse-edge-id-v1:");
    hasher.update(source_id.as_bytes());
    hasher.update(b"\0");
    hasher.update(relation.as_bytes());
    hasher.update(b"\0");
    hasher.update(target_id.as_bytes());
    let digest = hasher.finalize();
    format!("e_{}", hex::encode(&digest[..12]))
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "k")]
enum WireEvent {
    #[serde(rename = "n")]
    Node {
        seq: u64,
        op: EventOp,
        id: String,
        #[serde(rename = "type")]
        node_type: String,
        name: String,
        props: Value,
        ts: i64,
    },
    #[serde(rename = "e")]
    Edge {
        seq: u64,
        op: EventOp,
        edge_id: String,
        src: String,
        rel: String,
        dst: String,
        props: Value,
        ts: i64,
    },
}

/// Encodes a slice of `StreamEvent`s (which must be in ascending `seq` order)
/// into deterministic NDJSON (newline-delimited canonical JSON) bytes.
pub fn encode_chunk_events(events: &[StreamEvent]) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    for (idx, ev) in events.iter().enumerate() {
        if idx > 0 {
            out.push(b'\n');
        }
        let wire = match ev {
            StreamEvent::Node {
                seq,
                op,
                id,
                node_type,
                name,
                properties,
                timestamp,
            } => {
                let props_val: Value = serde_json::from_str(properties)?;
                WireEvent::Node {
                    seq: *seq,
                    op: *op,
                    id: id.clone(),
                    node_type: node_type.clone(),
                    name: name.clone(),
                    props: canonicalize_json_value(&props_val),
                    ts: *timestamp,
                }
            }
            StreamEvent::Edge {
                seq,
                op,
                edge_id,
                source_id,
                relation,
                target_id,
                properties,
                timestamp,
            } => {
                let props_val: Value = serde_json::from_str(properties)?;
                WireEvent::Edge {
                    seq: *seq,
                    op: *op,
                    edge_id: edge_id.clone(),
                    src: source_id.clone(),
                    rel: relation.clone(),
                    dst: target_id.clone(),
                    props: canonicalize_json_value(&props_val),
                    ts: *timestamp,
                }
            }
        };
        serde_json::to_writer(&mut out, &wire)?;
    }
    Ok(out)
}

/// Decodes deterministic NDJSON chunk bytes back into `StreamEvent`s.
pub fn decode_chunk_events(bytes: &[u8]) -> Result<Vec<StreamEvent>> {
    if bytes.is_empty() {
        return Ok(Vec::new());
    }
    let text = std::str::from_utf8(bytes)
        .map_err(|e| StoreError::InvalidData(format!("chunk is not valid UTF-8: {e}")))?;

    let mut events = Vec::new();
    for line in text.split('\n') {
        if line.is_empty() {
            return Err(StoreError::InvalidData(
                "unexpected empty line in canonical chunk".into(),
            ));
        }
        let wire: WireEvent = serde_json::from_str(line)?;
        let ev = match wire {
            WireEvent::Node {
                seq,
                op,
                id,
                node_type,
                name,
                props,
                ts,
            } => StreamEvent::Node {
                seq,
                op,
                id,
                node_type,
                name,
                properties: canonical_json_string(&props)?,
                timestamp: ts,
            },
            WireEvent::Edge {
                seq,
                op,
                edge_id,
                src,
                rel,
                dst,
                props,
                ts,
            } => StreamEvent::Edge {
                seq,
                op,
                edge_id,
                source_id: src,
                relation: rel,
                target_id: dst,
                properties: canonical_json_string(&props)?,
                timestamp: ts,
            },
        };
        events.push(ev);
    }
    Ok(events)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn canonical_json_sorts_nested_keys() {
        let a = json!({"b": 1, "a": {"z": true, "m": [3, 2, 1]}});
        let b = json!({"a": {"m": [3, 2, 1], "z": true}, "b": 1});
        assert_eq!(
            canonical_json_string(&a).unwrap(),
            canonical_json_string(&b).unwrap()
        );
        assert_eq!(
            canonical_json_string(&a).unwrap(),
            r#"{"a":{"m":[3,2,1],"z":true},"b":1}"#
        );
    }

    #[test]
    fn event_chunk_round_trip() {
        let events = vec![
            StreamEvent::Node {
                seq: 0,
                op: EventOp::Upsert,
                id: "person_alice".into(),
                node_type: "Person".into(),
                name: "Alice".into(),
                properties: canonical_json_string(&json!({"role": "admin", "age": 34})).unwrap(),
                timestamp: 1_700_000_000,
            },
            StreamEvent::Edge {
                seq: 1,
                op: EventOp::Upsert,
                edge_id: default_edge_id("person_alice", "member_of", "org_club"),
                source_id: "person_alice".into(),
                relation: "member_of".into(),
                target_id: "org_club".into(),
                properties: "{}".into(),
                timestamp: 1_700_000_001,
            },
        ];

        let encoded = encode_chunk_events(&events).unwrap();
        let decoded = decode_chunk_events(&encoded).unwrap();
        assert_eq!(events, decoded);
        assert_eq!(encode_chunk_events(&decoded).unwrap(), encoded);
    }
}
