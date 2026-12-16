//! Caps enforced inside the fixed tick. A machine cannot do extra work and diverge.

/// Load-push iterations. Never "until converged".
pub const STRESS_ITERS: u32 = 8;

/// Nodes whose load is pushed in one tick. The rest stay dirty.
pub const MAX_NODES_PER_TICK: usize = 1024;

/// Gameplay debris slots. Allocated with the world.
pub const MAX_SIM_DEBRIS: usize = 256;

/// Chunks whose display mesh may be rebuilt in one tick.
pub const MAX_REMESHES_PER_TICK: usize = 4;

/// Cells a single brush may touch. Larger brushes are rejected.
pub const MAX_BRUSH_CELLS: u32 = 4096;

/// Chunk extent used by the cell-to-chunk count. Matches `terrain::CHUNK`.
const CHUNK_EXTENT: u32 = 32;

/// Chunks one axis of `extent` cells on each side of the origin can cover.
const fn chunks_along(extent: u32) -> usize {
    let span = extent * 2;
    if span % CHUNK_EXTENT == 0 {
        (span / CHUNK_EXTENT) as usize + 1
    } else {
        (span / CHUNK_EXTENT) as usize + 2
    }
}

/// Chunks one validated brush can occupy.
/// The longest odd cell run inside [`MAX_BRUSH_CELLS`] is 4095 (extent 2047).
/// That run covers 129 chunks, and the other axis is then one cell.
pub const MAX_TOUCHED_CHUNKS: usize = chunks_along(2047);

/// Ticks under the sleep threshold before a slot merges to static.
pub const SLEEP_TICKS: u16 = 30;

/// Commands kept for late join. Past this, late join is refused.
pub const MAX_LOG_COMMANDS: usize = 65_536;

/// Scripted demolition length. The replay case runs this many ticks.
pub const DEMOLITION_TICKS: u64 = 300;

/// Replay steps for a command log that has no saved state section.
/// [`crate::DestructionWorld::persist_bytes`] writes the post-tick state, and
/// that restore copies the state instead of calling `tick`. This cap applies
/// only to a log that ends at the command list.
pub const MAX_REPLAY_TICKS: u64 = DEMOLITION_TICKS;

/// Nodes a saved world can hold.
/// Each kept command can add one node. Fracture adds children until the
/// fractured list (16 entries) is full, so the extra nodes fit in that list.
pub const MAX_SNAPSHOT_NODES: usize = MAX_LOG_COMMANDS + 16;

/// Bonds a saved world can hold. Each kept command can add one bond.
pub const MAX_SNAPSHOT_BONDS: usize = MAX_LOG_COMMANDS;

/// Fixed tick, matching the engine's 60 Hz step.
pub const TICK_HZ: i64 = 60;
