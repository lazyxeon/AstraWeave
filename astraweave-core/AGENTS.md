# astraweave-core agent rules

Nested under the root [`AGENTS.md`](../AGENTS.md). This file adds detail for the sim path. It does not relax a ⛔.

## Sim order

- `astraweave-ecs` is the schedule: one thread per tick. The legacy world is `astraweave-core::World`.
- `World::iter_entities` walks a `HashMap` and is not a simulation output. A hash, a save, or a plan uses `World::entities`, which sorts by id. Do not feed `HashMap` or `HashSet` iteration order into sim state.

## Replay hash

- The hashed crates are the `cargo test -p` lines in the Replay hash step of `.github/workflows/determinism-replay.yml`.
- `cargo test -p astraweave-core --test replay_hash` also hashes `astraweave-ai`, `astraweave-nav`, `astraweave-destruction`, `astraweave-math` (`fixed64_contract_bytes`), `astraweave-gameplay` (`gameplay_rng_bytes`), and `astraweave-weaving` (`weaving_case_bytes`). A change to any of those crates runs that test. It has no retry.
- The weaving `-p` line in the Replay hash step is `gameplay_qa::tests::replay_aravath_slice_scenario`. It does not run `weaving_case_bytes`.
- `planner_pure` in `astraweave-core/tests/replay_support` hashes the planner outputs described in [`astraweave-ai/AGENTS.md`](../astraweave-ai/AGENTS.md).
