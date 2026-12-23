//! TLC-compatible counterexample formatting and JSON trace export.

use std::fmt::Debug;
use std::fs;
use std::path::Path;

use serde::Serialize;
use serde_json::{json, Value};

use crate::liveness::LassoCounterexample;

/// Format a state's fields as TLC-style `/\ key = val` lines so tools such as
/// `scripts/tlc/parse_tlc_log.py` can diff consecutive states cleanly.
///
/// If JSON serialization fails (for example, a map with non-string keys), falls
/// back to `Debug` with an explicit diagnostic rather than emitting `null`.
pub fn format_state_fields<S: Serialize + Debug>(state: &S) -> String {
    match serde_json::to_value(state) {
        Ok(value) => format_json_state(&value),
        Err(err) => format!("/\\ state = {state:?}  (* JSON serialization error: {err} *)"),
    }
}

pub fn format_json_state(value: &Value) -> String {
    match value {
        Value::Object(map) if !map.is_empty() => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            keys.into_iter()
                .map(|k| format!("/\\ {k} = {}", map[k]))
                .collect::<Vec<_>>()
                .join("\n")
        }
        other => format!("/\\ state = {other}"),
    }
}

/// Format a safety or deadlock violation path in TLC-compatible log format.
pub fn format_violation<S, A>(
    property: &str,
    is_deadlock: bool,
    path: &[(S, Option<A>)],
) -> String
where
    S: Serialize + Debug,
    A: Debug,
{
    let mut out = String::new();
    if is_deadlock {
        out.push_str("Error: Deadlock reached.\n");
    } else {
        out.push_str(&format!("Error: Invariant {property} is violated.\n"));
    }
    out.push_str("Error: The behavior up to this point is:\n");

    let mut pending_action: Option<String> = None;
    for (idx, (state, action)) in path.iter().enumerate() {
        let state_num = idx + 1;
        if idx == 0 {
            out.push_str(&format!("State {state_num}: <Initial predicate>\n"));
        } else {
            let label = pending_action.as_deref().unwrap_or("Action");
            out.push_str(&format!("State {state_num}: <{label}>\n"));
        }
        out.push_str(&format_state_fields(state));
        out.push_str("\n\n");
        pending_action = action.as_ref().map(|a| format!("{a:?}"));
    }
    out
}

/// Format a liveness lasso counterexample in TLC-compatible log format.
pub fn format_lasso<S, A>(lasso: &LassoCounterexample<S, A>) -> String
where
    S: Serialize + Debug,
    A: Debug,
{
    let mut out = String::new();
    out.push_str(&format!(
        "Error: Temporal properties were violated ({}).\n",
        lasso.property
    ));
    out.push_str("Error: The following behavior constitutes a counter-example:\n");

    let mut pending_action: Option<String> = None;
    for (idx, (state, action)) in lasso.prefix.iter().enumerate() {
        let state_num = idx + 1;
        if idx == 0 {
            out.push_str(&format!("State {state_num}: <Initial predicate>\n"));
        } else {
            let label = pending_action.as_deref().unwrap_or("Action");
            out.push_str(&format!("State {state_num}: <{label}>\n"));
        }
        out.push_str(&format_state_fields(state));
        out.push_str("\n\n");
        pending_action = action.as_ref().map(|a| format!("{a:?}"));
    }

    let loop_start = lasso.prefix.len();
    if lasso.stuttering || lasso.cycle.is_empty() {
        out.push_str(&format!("State {}: Stuttering\n", loop_start + 1));
    } else {
        // `cycle` contains edges (s_0, a_0), (s_1, a_1), ..., (s_{k-1}, a_{k-1})
        // where `s_0` is identical to `prefix.last()` (State `loop_start`).
        let mut prev_act = format!("{:?}", lasso.cycle[0].1);
        for (offset, (state, action)) in lasso.cycle.iter().enumerate().skip(1) {
            let state_num = loop_start + offset;
            out.push_str(&format!("State {state_num}: <{prev_act}>\n"));
            out.push_str(&format_state_fields(state));
            out.push_str("\n\n");
            prev_act = format!("{action:?}");
        }
        out.push_str(&format!("Back to state {loop_start}: <{prev_act}>\n"));
    }
    out
}

/// Write a counterexample trace to a JSON file.
///
/// Returns an error if any state fails JSON serialization instead of writing `null`.
pub fn dump_trace_json<S, A>(
    path: &Path,
    property: &str,
    kind: &str,
    states: &[S],
    actions: &[A],
    loop_start: Option<usize>,
) -> Result<(), String>
where
    S: Serialize + Debug,
    A: Debug,
{
    let mut state_values = Vec::with_capacity(states.len());
    for (idx, s) in states.iter().enumerate() {
        let val = serde_json::to_value(s).map_err(|err| {
            format!(
                "cannot serialize state {} to JSON ({err}); debug representation: {s:?}",
                idx + 1
            )
        })?;
        state_values.push(val);
    }
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)
                .map_err(|err| format!("cannot create directory {}: {err}", parent.display()))?;
        }
    }
    let action_strings: Vec<String> = actions.iter().map(|a| format!("{a:?}")).collect();
    let doc = json!({
        "property": property,
        "kind": kind,
        "states": state_values,
        "actions": action_strings,
        "loop_start": loop_start,
    });
    let serialized = serde_json::to_string_pretty(&doc)
        .map_err(|err| format!("failed to format JSON trace: {err}"))?;
    fs::write(path, serialized + "\n")
        .map_err(|err| format!("failed to write {}: {err}", path.display()))
}
