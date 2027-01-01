# aravath_runtime agent rules

Nested under the root [`AGENTS.md`](../AGENTS.md). This file adds detail for the greybox tick. It does not relax a ⛔.

- `Greybox::step` calls `BridgeAgent::step`. `BridgeAgent::refresh` calls `NavTiles::query_path` and sets `route_x_milli` to the maximum of `(point.x * 1000.0) as i32` over `scratch.waypoints.iter().take(waypoint_len)`.
- That maximum starts at `i32::MIN`, so an empty path stores `i32::MIN`. `Greybox::state_hash` hashes the field.
- Do not rewire that tick onto `RuleOrchestrator`.
- The replay line for this crate is `cargo test -p aravath_runtime --test checkpoint_replay` in the Replay hash step.
