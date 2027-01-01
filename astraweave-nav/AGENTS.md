# astraweave-nav agent rules

Nested under the root [`AGENTS.md`](../AGENTS.md). This file adds detail for paths on the replayed tick. It does not relax a ⛔.

- `NavMesh::find_path` (`astar_tri`) breaks equal `f` with `partial_cmp` and no node id. Do not call `find_path` from a replayed tick.
- The hashed route is `NavTiles::query_path`, which breaks equal `f` by the lower node id.
- `astraweave-nav` is hashed by `cargo test -p astraweave-core --test replay_hash`; see [`astraweave-core/AGENTS.md`](../astraweave-core/AGENTS.md).
