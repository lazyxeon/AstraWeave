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

/// Ticks under the sleep threshold before a slot merges to static.
pub const SLEEP_TICKS: u16 = 30;

/// Commands kept for late join. Past this, late join is refused.
pub const MAX_LOG_COMMANDS: usize = 65_536;

/// Scripted demolition length. The replay case runs this many ticks.
pub const DEMOLITION_TICKS: u64 = 300;

/// Ticks `restore` may replay after the latest command tick in the log.
/// The scripted showcase continues for `DEMOLITION_TICKS` after the last
/// authored command, so the slack is that length.
pub const RESTORE_TICK_SLACK: u64 = DEMOLITION_TICKS;

/// Replay limit when the log records no command ticks.
/// There is no command tick to add [`RESTORE_TICK_SLACK`] to, so the cap is
/// the showcase length.
pub const MAX_RESTORE_TICKS: u64 = DEMOLITION_TICKS;

/// Highest saved tick `restore` will replay.
/// The log keeps at most [`MAX_LOG_COMMANDS`] commands, and
/// [`RESTORE_TICK_SLACK`] covers the showcase after the last one.
/// A saved tick above this sum is an error. The stored tick is not reduced.
pub const MAX_RESTORE_TICK_LIMIT: u64 = (MAX_LOG_COMMANDS as u64) + RESTORE_TICK_SLACK;

/// Upper bound for a saved tick.
/// A command log uses the latest command tick plus [`RESTORE_TICK_SLACK`],
/// and never a value above [`MAX_RESTORE_TICK_LIMIT`].
/// A log with no commands uses [`MAX_RESTORE_TICKS`].
/// Callers reject a saved tick above the bound. They do not store a smaller tick.
#[must_use]
pub const fn restore_tick_limit(max_command_tick: Option<u64>) -> u64 {
    match max_command_tick {
        Some(tick) => {
            let summed = tick.saturating_add(RESTORE_TICK_SLACK);
            if summed > MAX_RESTORE_TICK_LIMIT {
                MAX_RESTORE_TICK_LIMIT
            } else {
                summed
            }
        }
        None => MAX_RESTORE_TICKS,
    }
}

/// Fixed tick, matching the engine's 60 Hz step.
pub const TICK_HZ: i64 = 60;
