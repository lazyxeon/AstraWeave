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

/// Chunks one axis of a validated brush may span. The terrain holds four slots.
pub const MAX_CHUNKS_PER_AXIS: usize = 2;

/// Chunks one validated brush can occupy: two by two.
pub const MAX_TOUCHED_CHUNKS: usize = MAX_CHUNKS_PER_AXIS * MAX_CHUNKS_PER_AXIS;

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
