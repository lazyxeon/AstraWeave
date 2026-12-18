//! Deterministic destruction.
//!
//! Sim state is `Fixed64` and integers. Display meshes and cosmetic particles
//! are outside this crate and are not hashed. Rapier poses are not read back.

#![forbid(unsafe_code)]
#![allow(clippy::too_many_arguments, clippy::needless_range_loop)]

pub mod budget;
pub mod column_base;
pub mod command;
pub mod debris;
pub mod fracture;
pub mod graph;
pub mod jobs;
pub mod octree;
pub mod rng;
pub mod terrain;

use sha2::{Digest, Sha256};

use astraweave_math::Fixed64;

use budget::{
    DEMOLITION_TICKS, MAX_LOG_COMMANDS, MAX_REMESHES_PER_TICK, MAX_REPLAY_TICKS, MAX_SNAPSHOT_NODES,
};
use command::{
    command_ord, notice_extents, push_command, take_bytes, take_i32, take_u32, take_u64, take_u8,
    validate, Anchor, Brush, BrushOp, BrushShape, CommandError, CommandKind, DestructionCommand,
    Detach, Explosion, Impact, SpawnBond, SpawnNode, Weave,
};
use debris::DebrisPool;
use graph::{dist2, mul_div, Graph, PieceFlags, SupportNode};
use jobs::QueryPool;
use terrain::Terrain;

pub use budget::{
    DEMOLITION_TICKS as SHOWCASE_TICKS, MAX_BRUSH_CELLS, MAX_LOG_COMMANDS as LATE_JOIN_CAP,
    MAX_NODES_PER_TICK, MAX_SIM_DEBRIS, SLEEP_TICKS, STRESS_ITERS,
};
pub use column_base::ColumnFns;
pub use command::{CommandError as DestructionCommandError, DestructionCommand as Command};
pub use fracture::{bake_bytes, bake_gate, planar_children, BreakRule};
pub use graph::{allows_climb, PieceFlags as FractureFlags};
pub use terrain::FlatColumnBase;

/// A geometry change navigation can consume. Integer bounds, no floats.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct GeometryNotice {
    pub tick: u64,
    pub x0: i32,
    pub y0: i32,
    pub z0: i32,
    pub x1: i32,
    pub y1: i32,
    pub z1: i32,
    /// 1 brush, 2 collapse, 3 weave.
    pub reason: u8,
}

const MAX_DUE: usize = 16;
const NOTICE_CAP: usize = 32;
const LOG_HEADER: usize = 33;
const STATE_MAGIC: &[u8] = b"AWDESTSTATE";
/// `node_count` measured from the first byte of [`STATE_MAGIC`].
const NODE_COUNT_FROM_MAGIC: usize = 67;

pub struct DestructionWorld {
    seed: u64,
    ground_top: i32,
    tick: u64,
    next_seq: u32,
    log: Vec<DestructionCommand>,
    pending: Vec<DestructionCommand>,
    applied: [DestructionCommand; MAX_DUE],
    applied_len: usize,
    graph: Graph,
    terrain: Terrain,
    debris: DebrisPool,
    queries: QueryPool,
    reload_chunk_on_tick: Option<u64>,
    late_join_closed: bool,
    notices: [GeometryNotice; NOTICE_CAP],
    notice_len: usize,
    query_marks: [u8; 4],
    fractured: [u64; 16],
    fractured_len: usize,
    command_error: Option<CommandError>,
    hash_buf: Vec<u8>,
    dag_children: Box<[[u16; 8]; 2048]>,
    dag_density: Box<[i8; 2048]>,
    dag_leaf: Box<[u8; 2048]>,
}

fn collect_due(
    pending: &mut Vec<DestructionCommand>,
    now: u64,
) -> ([DestructionCommand; MAX_DUE], usize) {
    let blank = DestructionCommand {
        tick: 0,
        seq: 0,
        entity_id: 0,
        kind: CommandKind::Anchor(Anchor {
            node_id: 0,
            anchored: false,
        }),
    };
    let mut due = [blank; MAX_DUE];
    let mut due_len = 0usize;
    let mut index = 0usize;
    while index < pending.len() {
        if pending[index].tick == now {
            if due_len < MAX_DUE {
                due[due_len] = pending[index];
                due_len += 1;
            }
            pending.swap_remove(index);
        } else {
            index += 1;
        }
    }
    due[..due_len].sort_by_key(command_ord);
    (due, due_len)
}

impl DestructionWorld {
    pub fn new(seed: u64, ground_top: i32) -> Self {
        let mut terrain = Terrain::new(ground_top);
        terrain.load((0, 0));
        Self {
            seed,
            ground_top,
            tick: 0,
            next_seq: 1,
            log: Vec::with_capacity(64),
            pending: Vec::with_capacity(64),
            applied: [DestructionCommand {
                tick: 0,
                seq: 0,
                entity_id: 0,
                kind: CommandKind::Anchor(Anchor {
                    node_id: 0,
                    anchored: false,
                }),
            }; MAX_DUE],
            applied_len: 0,
            graph: Graph::new(),
            terrain,
            debris: DebrisPool::new(),
            queries: QueryPool::new(),
            reload_chunk_on_tick: None,
            late_join_closed: false,
            notices: [GeometryNotice {
                tick: 0,
                x0: 0,
                y0: 0,
                z0: 0,
                x1: 0,
                y1: 0,
                z1: 0,
                reason: 0,
            }; NOTICE_CAP],
            notice_len: 0,
            query_marks: [0; 4],
            fractured: [0; 16],
            fractured_len: 0,
            command_error: None,
            hash_buf: Vec::with_capacity(65_536),
            dag_children: Box::new([[0; 8]; 2048]),
            dag_density: Box::new([0; 2048]),
            dag_leaf: Box::new([0; 2048]),
        }
    }

    pub fn aravath_gate(seed: u64) -> Self {
        let mut world = Self::new(seed, 0);
        world.reload_chunk_on_tick = Some(60);
        let half = [Fixed64::from_int(1); 3];
        let post = PieceFlags::ANCHOR.bits() | PieceFlags::CLIMBABLE.bits();
        world.script(spawn_node(
            0,
            1,
            Fixed64::from_int(20),
            [Fixed64::from_int(-2), Fixed64::from_int(1), Fixed64::ZERO],
            half,
            post,
        ));
        world.script(spawn_node(
            0,
            1,
            Fixed64::from_int(20),
            [Fixed64::from_int(2), Fixed64::from_int(1), Fixed64::ZERO],
            half,
            post,
        ));
        world.script(spawn_node(
            0,
            1,
            Fixed64::from_int(80),
            [Fixed64::ZERO, Fixed64::from_int(6), Fixed64::ZERO],
            half,
            PieceFlags::ANTI_CLIMB.bits(),
        ));
        world.script(spawn_bond(
            0,
            1,
            3,
            Fixed64::from_int(100),
            Fixed64::from_int(1),
        ));
        world.script(spawn_bond(
            0,
            2,
            3,
            Fixed64::from_int(100),
            Fixed64::from_int(1),
        ));
        world.script(impact(10, 1, Fixed64::from_int(-2), Fixed64::from_int(10)));
        world.script(explosion(20, 1));
        world.script(dig(40));
        world.script(fill(50));
        world
    }

    fn script(&mut self, cmd: DestructionCommand) {
        self.push_script(cmd).expect("script seq fits");
    }

    fn push_script(&mut self, mut cmd: DestructionCommand) -> Result<(), CommandError> {
        let next = self
            .next_seq
            .checked_add(1)
            .ok_or(CommandError::CounterExhausted)?;
        cmd.seq = self.next_seq;
        self.next_seq = next;
        self.pending.push(cmd);
        Ok(())
    }

    pub fn tick_index(&self) -> u64 {
        self.tick
    }

    pub fn graph(&self) -> &Graph {
        &self.graph
    }

    pub fn terrain(&self) -> &Terrain {
        &self.terrain
    }

    /// Seed columns for brush replay. The flat test double stays in place until this is called.
    pub fn bind_column_fns(&mut self, fns: ColumnFns) {
        self.terrain.set_column_fns(fns);
    }

    /// Apply this brush on this tick the same way as `enqueue` then `tick` when every brush in the due list has a slot.
    /// The due list is the same selection and order as `take_due`, which keeps at most 16 commands and counts this brush. A command past that cap is dropped in `swap_remove` visit order before sorting, the same way `take_due` drops it, so a dropped command is neither checked for `NoChunkSlot` nor applied.
    /// `command_error` is cleared first, including when `validate` rejects the brush.
    /// [`CommandError::NoChunkSlot`] returns before `tick` when a brush in that list has no slot.
    /// That return, a `validate` error, [`CommandError::LogFull`], and [`CommandError::CounterExhausted`] do not advance the tick, and they leave the log, the terrain, and pending commands unchanged.
    /// A full log is [`CommandError::LogFull`] before [`CommandError::CounterExhausted`]. That `LogFull` does not set `late_join_closed`. `enqueue` checks the log cap first and does set the flag.
    /// A due command that fails inside `tick` with another error, such as [`CommandError::BadSnapshot`] from a pending `SpawnBond` whose endpoints are missing, runs the same way as `enqueue` then `tick`: the tick advances, and this call returns that error.
    /// The call returns `Ok` only when [`Self::command_error`] is `None`.
    pub fn apply_brush_now(&mut self, brush: crate::command::Brush) -> Result<(), CommandError> {
        self.command_error = None;
        let cmd = DestructionCommand {
            tick: self.tick,
            seq: 0,
            entity_id: 0,
            kind: CommandKind::Brush(brush),
        };
        validate(&cmd)?;
        if self.log.len() + self.pending.len() >= MAX_LOG_COMMANDS {
            return Err(CommandError::LogFull);
        }
        if self.next_seq.checked_add(1).is_none() {
            return Err(CommandError::CounterExhausted);
        }
        if !self.brush_tick_fits(brush) {
            self.command_error = Some(CommandError::NoChunkSlot);
            return Err(CommandError::NoChunkSlot);
        }
        self.enqueue(cmd)?;
        self.tick();
        match self.command_error {
            Some(err) => Err(err),
            None => Ok(()),
        }
    }

    /// True when every brush in this tick's due list, including `brush`, has a slot.
    /// The list is the one `take_due` would apply after `enqueue`. A weave claims the slots it can and does not fail the check.
    fn brush_tick_fits(&self, brush: crate::command::Brush) -> bool {
        let mut pending = self.pending.clone();
        pending.push(DestructionCommand {
            tick: self.tick,
            seq: self.next_seq,
            entity_id: 0,
            kind: CommandKind::Brush(brush),
        });
        let (due, due_len) = collect_due(&mut pending, self.tick);
        let mut marks = self.terrain.slot_marks();
        for cmd in due.iter().take(due_len) {
            match cmd.kind {
                CommandKind::Brush(brush) => {
                    let (chunks, count) = terrain::chunk_buf(brush);
                    if !terrain::claim_chunks(&mut marks, &chunks[..count], true) {
                        return false;
                    }
                }
                CommandKind::Weave(weave) => {
                    let brush = Brush {
                        shape: BrushShape::Sphere,
                        op: BrushOp::Subtract,
                        origin: weave.origin,
                        radius: weave.radius,
                        half_extents: [0, 0, 0],
                        strength: 1,
                    };
                    let (chunks, count) = terrain::chunk_buf(brush);
                    let _ = terrain::claim_chunks(&mut marks, &chunks[..count], false);
                }
                _ => {}
            }
        }
        true
    }

    /// Load a logged brush's chunks when the saved state did not already load them.
    pub fn reload_logged_brushes(&mut self) {
        let count = self.log.len();
        for index in 0..count {
            if let CommandKind::Brush(brush) = self.log[index].kind {
                self.load_brush_chunks(brush);
            }
        }
    }

    fn load_brush_chunks(&mut self, brush: crate::command::Brush) {
        self.terrain.prepare_brush(brush);
    }

    pub fn chunk_loads(&self) -> u32 {
        self.terrain.chunk_loads()
    }

    pub fn debris(&self) -> &DebrisPool {
        &self.debris
    }

    pub fn log_len(&self) -> usize {
        self.log.len()
    }

    /// The first command error from the last `tick` or [`Self::apply_brush_now`].
    /// Both clear it at the start. `apply_brush_now` clears it before `validate`.
    /// `None` when `apply_brush_now` returns `Ok`, and when `validate`, a full log, or `CounterExhausted` rejects that call.
    /// `Some(NoChunkSlot)` when a brush in the due list has no slot. That return is before `tick`, so the tick does not advance.
    /// `validate`, `LogFull`, and `CounterExhausted` also return before `tick` and leave `command_error` as `None`.
    /// Another error from a due command, such as `BadSnapshot` from a pending `SpawnBond` whose endpoints are missing, is recorded during `tick`. That tick advances, and `apply_brush_now` returns the same error.
    /// `tick` still advances after it records `NoChunkSlot` for a brush that was already pending.
    pub fn command_error(&self) -> Option<CommandError> {
        self.command_error
    }

    pub fn late_join_closed(&self) -> bool {
        self.late_join_closed
    }

    pub fn enqueue_preserving_seq(&mut self, cmd: DestructionCommand) -> Result<(), CommandError> {
        validate(&cmd)?;
        self.pending.push(cmd);
        Ok(())
    }

    pub fn enqueue(&mut self, mut cmd: DestructionCommand) -> Result<(), CommandError> {
        validate(&cmd)?;
        if self.log.len() + self.pending.len() >= MAX_LOG_COMMANDS {
            self.late_join_closed = true;
            return Err(CommandError::LogFull);
        }
        let next = self
            .next_seq
            .checked_add(1)
            .ok_or(CommandError::CounterExhausted)?;
        cmd.seq = self.next_seq;
        self.next_seq = next;
        self.pending.push(cmd);
        Ok(())
    }

    /// Weaving hook. Density and decay are recorded in the command log.
    pub fn enqueue_weave(
        &mut self,
        tick: u64,
        entity_id: u64,
        effect: Weave,
    ) -> Result<(), CommandError> {
        self.enqueue(DestructionCommand {
            tick,
            seq: 0,
            entity_id,
            kind: CommandKind::Weave(effect),
        })
    }

    /// Navigation hook. Drains geometry notices in the order they were recorded.
    pub fn drain_geometry_notices(&mut self, out: &mut [GeometryNotice]) -> usize {
        let count = self.notice_len.min(out.len());
        out[..count].copy_from_slice(&self.notices[..count]);
        self.notice_len = 0;
        count
    }

    /// Command log followed by the post-tick state. `restore` copies that state.
    pub fn persist_bytes(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(64 + (self.log.len() + self.pending.len()) * 64 + 48_000);
        out.extend_from_slice(b"AWDESTLOG");
        out.extend_from_slice(&self.seed.to_le_bytes());
        out.extend_from_slice(&self.ground_top.to_le_bytes());
        out.extend_from_slice(&self.tick.to_le_bytes());
        let count = (self.log.len() + self.pending.len()) as u32;
        out.extend_from_slice(&count.to_le_bytes());
        for cmd in self.log.iter().chain(self.pending.iter()) {
            push_command(&mut out, cmd);
        }
        self.write_state(&mut out);
        out
    }

    pub fn restore(bytes: &[u8]) -> Result<Self, CommandError> {
        let (seed, ground, saved_tick, commands, cursor) = read_log(bytes)?;
        let state = &bytes[cursor..];
        if state.is_empty() {
            return replay_log(seed, ground, saved_tick, commands);
        }
        if !state.starts_with(STATE_MAGIC) {
            return Err(CommandError::BadSnapshot);
        }
        check_state_prefix(state, saved_tick, commands.len())?;
        let mut world = Self::new(seed, ground);
        world.install_state(state, commands)?;
        Ok(world)
    }

    fn write_state(&self, out: &mut Vec<u8>) {
        out.extend_from_slice(STATE_MAGIC);
        out.extend_from_slice(&self.tick.to_le_bytes());
        out.extend_from_slice(&self.next_seq.to_le_bytes());
        match self.reload_chunk_on_tick {
            Some(tick) => {
                out.push(1);
                out.extend_from_slice(&tick.to_le_bytes());
            }
            None => {
                out.push(0);
                out.extend_from_slice(&0u64.to_le_bytes());
            }
        }
        out.push(u8::from(self.late_join_closed));
        out.extend_from_slice(&(self.log.len() as u32).to_le_bytes());
        out.extend_from_slice(&(self.applied_len as u32).to_le_bytes());
        out.extend_from_slice(&(self.notice_len as u32).to_le_bytes());
        out.push(self.fractured_len as u8);
        out.extend_from_slice(&self.query_marks);
        self.graph.write_saved(out);
        for cmd in &self.applied[..self.applied_len] {
            push_command(out, cmd);
        }
        for notice in &self.notices[..self.notice_len] {
            out.extend_from_slice(&notice.tick.to_le_bytes());
            out.extend_from_slice(&notice.x0.to_le_bytes());
            out.extend_from_slice(&notice.y0.to_le_bytes());
            out.extend_from_slice(&notice.z0.to_le_bytes());
            out.extend_from_slice(&notice.x1.to_le_bytes());
            out.extend_from_slice(&notice.y1.to_le_bytes());
            out.extend_from_slice(&notice.z1.to_le_bytes());
            out.push(notice.reason);
        }
        for id in &self.fractured[..self.fractured_len] {
            out.extend_from_slice(&id.to_le_bytes());
        }
        self.debris.write_saved(out);
        self.terrain.write_saved(out);
    }

    fn install_state(
        &mut self,
        state: &[u8],
        commands: Vec<DestructionCommand>,
    ) -> Result<(), CommandError> {
        let bytes = &state[STATE_MAGIC.len()..];
        let (tick, bytes) = take_u64(bytes)?;
        let (next_seq, bytes) = take_u32(bytes)?;
        let (reload, bytes) = take_u8(bytes)?;
        let (reload_tick, bytes) = take_u64(bytes)?;
        let (late, bytes) = take_u8(bytes)?;
        let (log_len, bytes) = take_u32(bytes)?;
        let (applied_len, bytes) = take_u32(bytes)?;
        let (notice_len, bytes) = take_u32(bytes)?;
        let (fractured_len, bytes) = take_u8(bytes)?;
        let (mark_bytes, bytes) = take_bytes(bytes, 4)?;
        let mut query_marks = [0u8; 4];
        query_marks.copy_from_slice(mark_bytes);
        let mut bytes = self.graph.read_saved(bytes)?;
        let applied_len = applied_len as usize;
        for index in 0..applied_len {
            let (cmd, next) = read_command(bytes, index as u32)?;
            validate(&cmd)?;
            self.applied[index] = cmd;
            bytes = &bytes[next..];
        }
        let notice_len = notice_len as usize;
        for index in 0..notice_len {
            let (notice_tick, rest) = take_u64(bytes)?;
            let (x0, rest) = take_i32(rest)?;
            let (y0, rest) = take_i32(rest)?;
            let (z0, rest) = take_i32(rest)?;
            let (x1, rest) = take_i32(rest)?;
            let (y1, rest) = take_i32(rest)?;
            let (z1, rest) = take_i32(rest)?;
            let (reason, rest) = take_u8(rest)?;
            self.notices[index] = GeometryNotice {
                tick: notice_tick,
                x0,
                y0,
                z0,
                x1,
                y1,
                z1,
                reason,
            };
            bytes = rest;
        }
        let fractured_len = fractured_len as usize;
        for index in 0..fractured_len {
            let (id, rest) = take_u64(bytes)?;
            self.fractured[index] = id;
            bytes = rest;
        }
        bytes = self.debris.read_saved(bytes)?;
        bytes = self.terrain.read_saved(bytes)?;
        if !bytes.is_empty() {
            return Err(CommandError::BadSnapshot);
        }
        if !next_seq_fits(
            next_seq,
            commands
                .iter()
                .chain(self.applied[..applied_len].iter())
                .map(|cmd| cmd.seq),
        ) {
            return Err(CommandError::BadSnapshot);
        }
        let log_len = log_len as usize;
        self.log = commands[..log_len].to_vec();
        self.pending = commands[log_len..].to_vec();
        self.tick = tick;
        self.next_seq = next_seq;
        self.reload_chunk_on_tick = if reload == 1 { Some(reload_tick) } else { None };
        self.late_join_closed = late == 1;
        self.applied_len = applied_len;
        self.notice_len = notice_len;
        self.fractured_len = fractured_len;
        self.query_marks = query_marks;
        Ok(())
    }

    pub fn tick(&mut self) {
        self.command_error = None;
        let due = self.take_due();
        self.apply_listed(&due.0, due.1, true);
        self.finish_tick();
    }

    fn take_due(&mut self) -> ([DestructionCommand; MAX_DUE], usize) {
        collect_due(&mut self.pending, self.tick)
    }

    fn apply_listed(
        &mut self,
        due: &[DestructionCommand; MAX_DUE],
        due_len: usize,
        reset_applied: bool,
    ) {
        if reset_applied {
            self.applied_len = 0;
        }
        for cmd in due.iter().take(due_len).copied() {
            if let Err(err) = self.apply(cmd) {
                if self.command_error.is_none() {
                    self.command_error = Some(err);
                }
                continue;
            }
            self.log.push(cmd);
            if self.applied_len < MAX_DUE {
                self.applied[self.applied_len] = cmd;
                self.applied_len += 1;
            }
        }
    }

    fn finish_tick(&mut self) {
        let now = self.tick;
        if self.graph.dirty {
            self.graph.snapshot_dynamic();
            self.graph.solve();
            self.notice_collapsed();
            self.fracture_dynamic();
            self.spawn_dynamic();
        }
        self.debris.step(&self.terrain);
        if self.reload_chunk_on_tick == Some(now) {
            self.terrain.unload((0, 0));
            self.terrain.load((0, 0));
        }
        let _ = self.terrain.take_remesh(MAX_REMESHES_PER_TICK);
        self.refresh_queries();
        self.tick = self.tick.saturating_add(1);
    }

    pub fn state_hash(&mut self) -> [u8; 32] {
        self.hash_buf.clear();
        let bytes = &mut self.hash_buf;
        bytes.extend_from_slice(b"AWDEST1");
        bytes.extend_from_slice(&self.seed.to_le_bytes());
        bytes.extend_from_slice(&self.tick.to_le_bytes());
        bytes.extend_from_slice(&(self.applied_len as u32).to_le_bytes());
        for cmd in &self.applied[..self.applied_len] {
            push_command(bytes, cmd);
        }
        for node in &self.graph.nodes {
            bytes.extend_from_slice(&node.id.to_le_bytes());
            bytes.extend_from_slice(&node.island.to_le_bytes());
            bytes.extend_from_slice(&node.flags.bits().to_le_bytes());
            bytes.extend_from_slice(&node.mass.raw().to_le_bytes());
            for axis in node.pos {
                bytes.extend_from_slice(&axis.raw().to_le_bytes());
            }
        }
        for bond in &self.graph.bonds {
            bytes.extend_from_slice(&bond.id.to_le_bytes());
            bytes.extend_from_slice(&bond.damage.raw().to_le_bytes());
            bytes.push(u8::from(bond.intact));
        }
        for slot in self.debris.slots() {
            bytes.push(u8::from(slot.occupied));
            bytes.extend_from_slice(&slot.id.to_le_bytes());
            bytes.extend_from_slice(&slot.born_tick.to_le_bytes());
            bytes.extend_from_slice(&slot.sleep_held.to_le_bytes());
            bytes.push(slot.lod as u8);
            for axis in slot.pos {
                bytes.extend_from_slice(&axis.raw().to_le_bytes());
            }
            for axis in slot.vel {
                bytes.extend_from_slice(&axis.raw().to_le_bytes());
            }
        }
        self.terrain.write_loaded(bytes);
        bytes.extend_from_slice(&self.query_marks);
        bytes.extend_from_slice(&(self.notice_len as u32).to_le_bytes());
        for notice in &self.notices[..self.notice_len] {
            bytes.extend_from_slice(&notice.tick.to_le_bytes());
            bytes.extend_from_slice(&notice.x0.to_le_bytes());
            bytes.extend_from_slice(&notice.y0.to_le_bytes());
            bytes.extend_from_slice(&notice.z0.to_le_bytes());
            bytes.extend_from_slice(&notice.x1.to_le_bytes());
            bytes.extend_from_slice(&notice.y1.to_le_bytes());
            bytes.extend_from_slice(&notice.z1.to_le_bytes());
            bytes.push(notice.reason);
        }
        let digest = Sha256::digest(&self.hash_buf);
        let mut out = [0u8; 32];
        out.copy_from_slice(&digest);
        out
    }

    fn apply(&mut self, cmd: DestructionCommand) -> Result<(), CommandError> {
        match cmd.kind {
            CommandKind::Impact(impact) => self.apply_impact(cmd.entity_id, impact),
            CommandKind::Explosion(explosion) => self.apply_explosion(cmd.entity_id, explosion),
            CommandKind::Brush(brush) => {
                if !self.terrain.brush_has_slots(brush) {
                    return Err(CommandError::NoChunkSlot);
                }
                let origin = brush.origin;
                let extent = notice_extents(brush);
                self.terrain.apply_brush(brush);
                if let (Some(x0), Some(y0), Some(z0), Some(x1), Some(y1), Some(z1)) = (
                    origin[0].checked_sub(extent[0]),
                    origin[1].checked_sub(extent[1]),
                    origin[2].checked_sub(extent[2]),
                    origin[0].checked_add(extent[0]),
                    origin[1].checked_add(extent[1]),
                    origin[2].checked_add(extent[2]),
                ) {
                    self.push_notice(x0, y0, z0, x1, y1, z1, 1);
                }
            }
            CommandKind::Detach(Detach { bond_id }) => {
                self.graph.detach(bond_id);
            }
            CommandKind::Anchor(Anchor { node_id, anchored }) => {
                self.graph.set_anchor(node_id, anchored);
            }
            CommandKind::SpawnNode(node) => {
                self.graph.add_node(
                    node.structure,
                    node.mass,
                    node.pos,
                    node.half,
                    PieceFlags::from_bits_truncate(node.flags),
                )?;
            }
            CommandKind::SpawnBond(bond) => {
                if self.graph.node(bond.a).is_none() || self.graph.node(bond.b).is_none() {
                    return Err(CommandError::BadSnapshot);
                }
                self.graph
                    .add_bond(bond.a, bond.b, bond.strength, bond.area)?;
            }
            CommandKind::Weave(weave) => self.apply_weave(weave),
        }
        Ok(())
    }

    fn apply_weave(&mut self, weave: Weave) {
        let radius = i32::from(weave.radius);
        let (Some(x0), Some(y0), Some(z0), Some(x1), Some(y1), Some(z1)) = (
            weave.origin[0].checked_sub(radius),
            weave.origin[1].checked_sub(radius),
            weave.origin[2].checked_sub(radius),
            weave.origin[0].checked_add(radius),
            weave.origin[1].checked_add(radius),
            weave.origin[2].checked_add(radius),
        ) else {
            return;
        };
        self.terrain
            .apply_density_delta(weave.origin, radius, weave.density_delta);
        let center = [
            Fixed64::from_int(i64::from(weave.origin[0])),
            Fixed64::from_int(i64::from(weave.origin[1])),
            Fixed64::from_int(i64::from(weave.origin[2])),
        ];
        let radius2 =
            Fixed64::from_int(i64::from(radius)).mul(Fixed64::from_int(i64::from(radius)));
        let mut ids = [0u64; 16];
        let mut count = 0usize;
        for node in &self.graph.nodes {
            if dist2(node.pos, center) > radius2 {
                continue;
            }
            for bond_id in self.graph.bonds_of(node.id) {
                if count < ids.len() {
                    ids[count] = bond_id;
                    count += 1;
                }
            }
        }
        ids[..count].sort_unstable();
        let mut previous = 0u64;
        let mut seen = false;
        for bond_id in &ids[..count] {
            if seen && *bond_id == previous {
                continue;
            }
            previous = *bond_id;
            seen = true;
            self.graph.add_damage(*bond_id, weave.decay);
        }
        self.push_notice(x0, y0, z0, x1, y1, z1, 3);
    }

    fn notice_collapsed(&mut self) {
        let mut any = false;
        let mut x0 = i32::MAX;
        let mut y0 = i32::MAX;
        let mut z0 = i32::MAX;
        let mut x1 = i32::MIN;
        let mut y1 = i32::MIN;
        let mut z1 = i32::MIN;
        let count = self.graph.nodes.len();
        for index in 0..count {
            if !self.graph.became_dynamic(index) {
                continue;
            }
            let node = &self.graph.nodes[index];
            any = true;
            let min_x = floor_whole(node.pos[0].saturating_sub(node.half[0]));
            let min_y = floor_whole(node.pos[1].saturating_sub(node.half[1]));
            let min_z = floor_whole(node.pos[2].saturating_sub(node.half[2]));
            let max_x = ceil_whole(node.pos[0].saturating_add(node.half[0]));
            let max_y = ceil_whole(node.pos[1].saturating_add(node.half[1]));
            let max_z = ceil_whole(node.pos[2].saturating_add(node.half[2]));
            x0 = x0.min(min_x);
            y0 = y0.min(min_y);
            z0 = z0.min(min_z);
            x1 = x1.max(max_x);
            y1 = y1.max(max_y);
            z1 = z1.max(max_z);
        }
        if any {
            self.push_notice(x0, y0, z0, x1, y1, z1, 2);
        }
    }

    fn push_notice(&mut self, x0: i32, y0: i32, z0: i32, x1: i32, y1: i32, z1: i32, reason: u8) {
        if self.notice_len == NOTICE_CAP {
            self.notices.copy_within(1.., 0);
            self.notice_len -= 1;
        }
        self.notices[self.notice_len] = GeometryNotice {
            tick: self.tick,
            x0,
            y0,
            z0,
            x1,
            y1,
            z1,
            reason,
        };
        self.notice_len += 1;
    }

    fn refresh_queries(&mut self) {
        let origin = [0, 0, 0];
        let points = [[16, 2, 16], [0, 0, 0], [20, 1, 16], [4, 2, 4]];
        let Some(dag) = self.terrain.dag((0, 0)) else {
            self.query_marks = [0; 4];
            return;
        };
        let len = dag.copy_nodes(
            self.dag_children.as_mut(),
            self.dag_density.as_mut(),
            self.dag_leaf.as_mut(),
        );
        let root = dag.root();
        let mut marks = [0u8; 4];
        self.queries.query_solid(
            self.dag_children.as_ref(),
            self.dag_density.as_ref(),
            self.dag_leaf.as_ref(),
            len,
            root,
            origin,
            &points,
            &mut marks,
        );
        self.query_marks = marks;
    }

    fn apply_impact(&mut self, structure: u64, impact: Impact) {
        let Some(node_id) = self.graph.closest_node(impact.point, structure) else {
            return;
        };
        if self
            .graph
            .node(node_id)
            .is_some_and(|node| node.flags.contains(PieceFlags::ANTI_DESTROY))
        {
            return;
        }
        for bond_id in self.graph.bonds_of(node_id) {
            self.graph.add_damage(bond_id, impact.impulse);
        }
    }

    fn apply_explosion(&mut self, structure: u64, explosion: Explosion) {
        let radius2 = explosion.radius.mul(explosion.radius);
        let mut bond_ids = Vec::new();
        for node in &self.graph.nodes {
            if structure != 0 && node.structure != structure {
                continue;
            }
            if node.flags.contains(PieceFlags::ANTI_DESTROY) {
                continue;
            }
            let d2 = dist2(node.pos, explosion.center);
            if d2 > radius2 {
                continue;
            }
            let falloff = mul_div(explosion.impulse, radius2.saturating_sub(d2), radius2);
            for bond_id in self.graph.bonds_of(node.id) {
                if bond_ids.len() < 32 {
                    bond_ids.push((bond_id, falloff));
                }
            }
        }
        bond_ids.sort_by_key(|(bond_id, falloff)| (*bond_id, std::cmp::Reverse(falloff.raw())));
        let mut seen = 0u64;
        let mut have_seen = false;
        for (bond_id, falloff) in bond_ids {
            if have_seen && bond_id == seen {
                continue;
            }
            seen = bond_id;
            have_seen = true;
            self.graph.add_damage(bond_id, falloff);
        }
    }

    fn already_fractured(&self, id: u64) -> bool {
        self.fractured[..self.fractured_len].contains(&id)
    }

    fn mark_fractured(&mut self, id: u64) {
        if self.already_fractured(id) || self.fractured_len >= self.fractured.len() {
            return;
        }
        self.fractured[self.fractured_len] = id;
        self.fractured_len += 1;
    }

    /// One seeded planar cut the first time a node loses support.
    fn fracture_dynamic(&mut self) {
        let mut parents = [0u64; 8];
        let mut count = 0usize;
        for node in &self.graph.nodes {
            if node.flags.contains(PieceFlags::DYNAMIC)
                && !node.flags.contains(PieceFlags::ANTI_DESTROY)
                && !self.already_fractured(node.id)
                && count < parents.len()
            {
                parents[count] = node.id;
                count += 1;
            }
        }
        for index in 0..count {
            let id = parents[index];
            self.mark_fractured(id);
            let Some(parent) = self.graph.node(id).cloned() else {
                continue;
            };
            for child in planar_children(&parent) {
                let Ok(child_id) = self.graph.add_node(
                    child.structure,
                    child.mass,
                    child.pos,
                    child.half,
                    child.flags,
                ) else {
                    continue;
                };
                self.mark_fractured(child_id);
            }
        }
    }

    fn spawn_dynamic(&mut self) {
        let tick = self.tick;
        let mut spawned: [SupportNode; 8] = core::array::from_fn(|_| SupportNode {
            id: 0,
            structure: 0,
            mass: Fixed64::ZERO,
            pos: [Fixed64::ZERO; 3],
            half: [Fixed64::ZERO; 3],
            flags: PieceFlags::empty(),
            island: 0,
        });
        let mut count = 0usize;
        for node in &self.graph.nodes {
            if node.flags.contains(PieceFlags::DYNAMIC) && count < spawned.len() {
                spawned[count] = node.clone();
                count += 1;
            }
        }
        for node in &spawned[..count] {
            self.debris.spawn(node, tick);
        }
    }
}

pub fn demolition_bytes(world_seed: u64) -> Vec<u8> {
    let mut world = DestructionWorld::aravath_gate(world_seed);
    let mut out = Vec::with_capacity(DEMOLITION_TICKS as usize * 32);
    for _ in 0..DEMOLITION_TICKS {
        world.tick();
        out.extend_from_slice(&world.state_hash());
    }
    out
}

pub fn demolition_digest(world_seed: u64) -> String {
    hex(Sha256::digest(demolition_bytes(world_seed)))
}

pub fn aravath_lines() -> [&'static str; 4] {
    [
        "The Aravath gate stands on packed ground.",
        "The Aravath gate loses its support.",
        "A crater opens in the Aravath yard.",
        "Debris on the Aravath ground has settled.",
    ]
}

fn spawn_node(
    tick: u64,
    structure: u64,
    mass: Fixed64,
    pos: [Fixed64; 3],
    half: [Fixed64; 3],
    flags: u32,
) -> DestructionCommand {
    DestructionCommand {
        tick,
        seq: 0,
        entity_id: structure,
        kind: CommandKind::SpawnNode(SpawnNode {
            structure,
            mass,
            pos,
            half,
            flags,
        }),
    }
}

fn spawn_bond(tick: u64, a: u64, b: u64, strength: Fixed64, area: Fixed64) -> DestructionCommand {
    DestructionCommand {
        tick,
        seq: 0,
        entity_id: 1,
        kind: CommandKind::SpawnBond(SpawnBond {
            a,
            b,
            strength,
            area,
        }),
    }
}

fn read_log(bytes: &[u8]) -> Result<(u64, i32, u64, Vec<DestructionCommand>, usize), CommandError> {
    if bytes.len() < LOG_HEADER || &bytes[..9] != b"AWDESTLOG" {
        return Err(CommandError::ZeroExtent);
    }
    let seed = u64::from_le_bytes(bytes[9..17].try_into().unwrap_or([0; 8]));
    let ground = i32::from_le_bytes(bytes[17..21].try_into().unwrap_or([0; 4]));
    let saved_tick = u64::from_le_bytes(bytes[21..29].try_into().unwrap_or([0; 8]));
    let count = u32::from_le_bytes(bytes[29..33].try_into().unwrap_or([0; 4])) as usize;
    if count > MAX_LOG_COMMANDS {
        return Err(CommandError::LogFull);
    }
    let mut cursor = LOG_HEADER;
    let mut commands = Vec::with_capacity(count);
    for index in 0..count {
        let (cmd, next) = read_command(&bytes[cursor..], index as u32)?;
        validate(&cmd)?;
        commands.push(cmd);
        cursor += next;
    }
    Ok((seed, ground, saved_tick, commands, cursor))
}

/// A log with no state section replays at most [`MAX_REPLAY_TICKS`].
/// `next_seq` is one past the highest command `seq` when that sum fits in `u32`.
/// A log whose highest `seq` is `u32::MAX` does not load.
/// `u32::MAX` is the exhausted counter: it loads when it is strictly above every stored `seq`.
fn replay_log(
    seed: u64,
    ground: i32,
    saved_tick: u64,
    commands: Vec<DestructionCommand>,
) -> Result<DestructionWorld, CommandError> {
    if saved_tick > MAX_REPLAY_TICKS {
        return Err(CommandError::TickTooLarge);
    }
    let max_seq = commands.iter().map(|cmd| cmd.seq).max();
    let next_seq = match max_seq {
        Some(max_seq) => Some(max_seq.checked_add(1).ok_or(CommandError::BadSnapshot)?),
        None => None,
    };
    let mut world = DestructionWorld::new(seed, ground);
    for cmd in commands {
        world.enqueue_preserving_seq(cmd)?;
    }
    if let Some(next_seq) = next_seq {
        world.next_seq = next_seq;
    }
    for _ in 0..saved_tick {
        world.tick();
    }
    Ok(world)
}

/// `DestructionWorld::new` starts `next_seq` at 1.
/// A restored counter is at least 1 and strictly above every command `seq`.
/// `u32::MAX` loads when that still holds. The next `enqueue` then returns [`CommandError::CounterExhausted`].
fn next_seq_fits(next_seq: u32, seqs: impl Iterator<Item = u32>) -> bool {
    if next_seq < 1 {
        return false;
    }
    match seqs.max() {
        Some(max_seq) => next_seq > max_seq,
        None => true,
    }
}

/// Counts and the saved tick, checked before the world is built.
fn check_state_prefix(
    state: &[u8],
    header_tick: u64,
    command_count: usize,
) -> Result<(), CommandError> {
    if !state.starts_with(STATE_MAGIC) {
        return Err(CommandError::BadSnapshot);
    }
    let bytes = &state[STATE_MAGIC.len()..];
    let (tick, bytes) = take_u64(bytes)?;
    if tick != header_tick {
        return Err(CommandError::BadSnapshot);
    }
    let (_next_seq, bytes) = take_u32(bytes)?;
    let (reload, bytes) = take_u8(bytes)?;
    if reload > 1 {
        return Err(CommandError::BadSnapshot);
    }
    let (_reload_tick, bytes) = take_u64(bytes)?;
    let (late, bytes) = take_u8(bytes)?;
    if late > 1 {
        return Err(CommandError::BadSnapshot);
    }
    let (log_len, bytes) = take_u32(bytes)?;
    if log_len as usize > command_count {
        return Err(CommandError::BadSnapshot);
    }
    let (applied_len, bytes) = take_u32(bytes)?;
    if applied_len as usize > MAX_DUE {
        return Err(CommandError::BadSnapshot);
    }
    let (notice_len, bytes) = take_u32(bytes)?;
    if notice_len as usize > NOTICE_CAP {
        return Err(CommandError::BadSnapshot);
    }
    let (fractured_len, bytes) = take_u8(bytes)?;
    if fractured_len as usize > 16 {
        return Err(CommandError::BadSnapshot);
    }
    let (_marks, bytes) = take_bytes(bytes, 4)?;
    let (_next_node, bytes) = take_u64(bytes)?;
    let (_next_bond, bytes) = take_u64(bytes)?;
    let (_dirty, bytes) = take_u8(bytes)?;
    debug_assert_eq!(state.len() - bytes.len(), NODE_COUNT_FROM_MAGIC);
    let (node_count, _) = take_u32(bytes)?;
    if node_count as usize > MAX_SNAPSHOT_NODES {
        return Err(CommandError::BadSnapshot);
    }
    Ok(())
}

fn read_command(bytes: &[u8], seq: u32) -> Result<(DestructionCommand, usize), CommandError> {
    if bytes.len() < 8 + 4 + 8 + 1 {
        return Err(CommandError::ZeroExtent);
    }
    let tick = u64::from_le_bytes(bytes[0..8].try_into().unwrap_or([0; 8]));
    let stored_seq = u32::from_le_bytes(bytes[8..12].try_into().unwrap_or([0; 4]));
    let entity_id = u64::from_le_bytes(bytes[12..20].try_into().unwrap_or([0; 8]));
    let _ = (stored_seq, seq);
    let tag = bytes[20];
    let mut cursor = 21;
    let kind = match tag {
        1 => {
            let (point, used) = read_fixed3(&bytes[cursor..])?;
            cursor += used;
            let (impulse, used) = read_fixed(&bytes[cursor..])?;
            cursor += used;
            CommandKind::Impact(Impact { point, impulse })
        }
        2 => {
            let (center, used) = read_fixed3(&bytes[cursor..])?;
            cursor += used;
            let (radius, used) = read_fixed(&bytes[cursor..])?;
            cursor += used;
            let (impulse, used) = read_fixed(&bytes[cursor..])?;
            cursor += used;
            CommandKind::Explosion(Explosion {
                center,
                radius,
                impulse,
            })
        }
        3 => {
            if bytes.len() < cursor + 2 + 12 + 2 + 6 + 2 {
                return Err(CommandError::ZeroExtent);
            }
            let shape = match bytes[cursor] {
                1 => BrushShape::Sphere,
                2 => BrushShape::Box,
                3 => BrushShape::Capsule,
                _ => return Err(CommandError::BadSnapshot),
            };
            let op = match bytes[cursor + 1] {
                1 => BrushOp::Subtract,
                2 => BrushOp::Add,
                3 => BrushOp::Smooth,
                _ => return Err(CommandError::BadSnapshot),
            };
            cursor += 2;
            let origin = [
                i32::from_le_bytes(bytes[cursor..cursor + 4].try_into().unwrap_or([0; 4])),
                i32::from_le_bytes(bytes[cursor + 4..cursor + 8].try_into().unwrap_or([0; 4])),
                i32::from_le_bytes(bytes[cursor + 8..cursor + 12].try_into().unwrap_or([0; 4])),
            ];
            cursor += 12;
            let radius = u16::from_le_bytes(bytes[cursor..cursor + 2].try_into().unwrap_or([0; 2]));
            cursor += 2;
            let half_extents = [
                u16::from_le_bytes(bytes[cursor..cursor + 2].try_into().unwrap_or([0; 2])),
                u16::from_le_bytes(bytes[cursor + 2..cursor + 4].try_into().unwrap_or([0; 2])),
                u16::from_le_bytes(bytes[cursor + 4..cursor + 6].try_into().unwrap_or([0; 2])),
            ];
            cursor += 6;
            let strength =
                i16::from_le_bytes(bytes[cursor..cursor + 2].try_into().unwrap_or([0; 2]));
            cursor += 2;
            CommandKind::Brush(Brush {
                shape,
                op,
                origin,
                radius,
                half_extents,
                strength,
            })
        }
        4 => {
            if bytes.len() < cursor + 8 {
                return Err(CommandError::ZeroExtent);
            }
            let bond_id =
                u64::from_le_bytes(bytes[cursor..cursor + 8].try_into().unwrap_or([0; 8]));
            cursor += 8;
            CommandKind::Detach(Detach { bond_id })
        }
        5 => {
            if bytes.len() < cursor + 9 {
                return Err(CommandError::ZeroExtent);
            }
            let node_id =
                u64::from_le_bytes(bytes[cursor..cursor + 8].try_into().unwrap_or([0; 8]));
            cursor += 8;
            let anchored = bytes[cursor] != 0;
            cursor += 1;
            CommandKind::Anchor(Anchor { node_id, anchored })
        }
        6 => {
            if bytes.len() < cursor + 8 + 8 + 24 + 24 + 4 {
                return Err(CommandError::ZeroExtent);
            }
            let structure =
                u64::from_le_bytes(bytes[cursor..cursor + 8].try_into().unwrap_or([0; 8]));
            cursor += 8;
            let (mass, used) = read_fixed(&bytes[cursor..])?;
            cursor += used;
            let (pos, used) = read_fixed3(&bytes[cursor..])?;
            cursor += used;
            let (half, used) = read_fixed3(&bytes[cursor..])?;
            cursor += used;
            let flags = u32::from_le_bytes(bytes[cursor..cursor + 4].try_into().unwrap_or([0; 4]));
            cursor += 4;
            CommandKind::SpawnNode(SpawnNode {
                structure,
                mass,
                pos,
                half,
                flags,
            })
        }
        7 => {
            if bytes.len() < cursor + 8 + 8 + 16 {
                return Err(CommandError::ZeroExtent);
            }
            let a = u64::from_le_bytes(bytes[cursor..cursor + 8].try_into().unwrap_or([0; 8]));
            let b = u64::from_le_bytes(bytes[cursor + 8..cursor + 16].try_into().unwrap_or([0; 8]));
            cursor += 16;
            let (strength, used) = read_fixed(&bytes[cursor..])?;
            cursor += used;
            let (area, used) = read_fixed(&bytes[cursor..])?;
            cursor += used;
            CommandKind::SpawnBond(SpawnBond {
                a,
                b,
                strength,
                area,
            })
        }
        8 => {
            if bytes.len() < cursor + 12 + 2 + 1 + 8 {
                return Err(CommandError::ZeroExtent);
            }
            let origin = [
                i32::from_le_bytes(bytes[cursor..cursor + 4].try_into().unwrap_or([0; 4])),
                i32::from_le_bytes(bytes[cursor + 4..cursor + 8].try_into().unwrap_or([0; 4])),
                i32::from_le_bytes(bytes[cursor + 8..cursor + 12].try_into().unwrap_or([0; 4])),
            ];
            cursor += 12;
            let radius = u16::from_le_bytes(bytes[cursor..cursor + 2].try_into().unwrap_or([0; 2]));
            cursor += 2;
            let density_delta = i8::from_le_bytes([bytes[cursor]]);
            cursor += 1;
            let (decay, used) = read_fixed(&bytes[cursor..])?;
            cursor += used;
            CommandKind::Weave(Weave {
                origin,
                radius,
                density_delta,
                decay,
            })
        }
        _ => return Err(CommandError::ZeroExtent),
    };
    Ok((
        DestructionCommand {
            tick,
            seq: stored_seq,
            entity_id,
            kind,
        },
        cursor,
    ))
}

fn read_fixed(bytes: &[u8]) -> Result<(Fixed64, usize), CommandError> {
    if bytes.len() < 8 {
        return Err(CommandError::ZeroExtent);
    }
    let raw = i64::from_le_bytes(bytes[..8].try_into().unwrap_or([0; 8]));
    Ok((Fixed64::from_raw(raw), 8))
}

fn read_fixed3(bytes: &[u8]) -> Result<([Fixed64; 3], usize), CommandError> {
    let (x, _) = read_fixed(bytes)?;
    let (y, _) = read_fixed(&bytes[8..])?;
    let (z, _) = read_fixed(&bytes[16..])?;
    Ok(([x, y, z], 24))
}

fn impact(tick: u64, entity: u64, x: Fixed64, impulse: Fixed64) -> DestructionCommand {
    DestructionCommand {
        tick,
        seq: 0,
        entity_id: entity,
        kind: CommandKind::Impact(Impact {
            point: [x, Fixed64::from_int(1), Fixed64::ZERO],
            impulse,
        }),
    }
}

fn explosion(tick: u64, entity: u64) -> DestructionCommand {
    DestructionCommand {
        tick,
        seq: 0,
        entity_id: entity,
        kind: CommandKind::Explosion(Explosion {
            center: [Fixed64::ZERO, Fixed64::from_int(6), Fixed64::ZERO],
            radius: Fixed64::from_int(8),
            impulse: Fixed64::from_int(80),
        }),
    }
}

fn dig(tick: u64) -> DestructionCommand {
    DestructionCommand {
        tick,
        seq: 0,
        entity_id: 0,
        kind: CommandKind::Brush(Brush {
            shape: BrushShape::Sphere,
            op: BrushOp::Subtract,
            origin: [16, 2, 16],
            radius: 3,
            half_extents: [1, 1, 1],
            strength: 4,
        }),
    }
}

fn fill(tick: u64) -> DestructionCommand {
    DestructionCommand {
        tick,
        seq: 0,
        entity_id: 0,
        kind: CommandKind::Brush(Brush {
            shape: BrushShape::Box,
            op: BrushOp::Add,
            origin: [20, 1, 16],
            radius: 1,
            half_extents: [1, 1, 1],
            strength: 2,
        }),
    }
}

fn floor_whole(value: Fixed64) -> i32 {
    value
        .raw()
        .div_euclid(Fixed64::SCALE)
        .clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32
}

fn ceil_whole(value: Fixed64) -> i32 {
    let raw = value.raw();
    let mut whole = raw.div_euclid(Fixed64::SCALE);
    if raw.rem_euclid(Fixed64::SCALE) != 0 {
        whole = whole.saturating_add(1);
    }
    whole.clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32
}

fn hex(bytes: impl AsRef<[u8]>) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let bytes = bytes.as_ref();
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use debris::DebrisLod;

    #[test]
    fn brush_across_a_chunk_border_lowers_both_columns() {
        let mut world = DestructionWorld::new(1, 6);
        let brush = Brush {
            shape: BrushShape::Sphere,
            op: BrushOp::Subtract,
            origin: [31, 2, 4],
            radius: 3,
            half_extents: [1, 1, 1],
            strength: 4,
        };
        world.apply_brush_now(brush).expect("brush");
        assert!(world.terrain().surface_y(31, 4) < 6);
        assert!(
            world.terrain().surface_y(32, 4) < 6,
            "the dig must cross into the next chunk"
        );
        assert_eq!(world.terrain().surface_y(0, 0), 6);
    }

    #[test]
    fn collapse_notice_covers_the_dropped_bridge_span() {
        let mut world = DestructionWorld::new(9, 0);
        let post = [Fixed64::from_int(1); 3];
        let anchor = PieceFlags::ANCHOR.bits();
        world.script(spawn_node(
            0,
            1,
            Fixed64::from_int(20),
            [Fixed64::from_int(-6), Fixed64::from_int(1), Fixed64::ZERO],
            post,
            anchor,
        ));
        world.script(spawn_node(
            0,
            1,
            Fixed64::from_int(20),
            [Fixed64::from_int(6), Fixed64::from_int(1), Fixed64::ZERO],
            post,
            anchor,
        ));
        world.script(spawn_node(
            0,
            1,
            Fixed64::from_int(80),
            [Fixed64::ZERO, Fixed64::from_int(4), Fixed64::ZERO],
            [
                Fixed64::from_int(5),
                Fixed64::from_int(1),
                Fixed64::from_int(1),
            ],
            PieceFlags::empty().bits(),
        ));
        world.script(spawn_bond(
            0,
            1,
            3,
            Fixed64::from_int(1),
            Fixed64::from_int(1),
        ));
        world.script(spawn_bond(
            0,
            2,
            3,
            Fixed64::from_int(1),
            Fixed64::from_int(1),
        ));
        world.tick();
        let blank = GeometryNotice {
            tick: 0,
            x0: 0,
            y0: 0,
            z0: 0,
            x1: 0,
            y1: 0,
            z1: 0,
            reason: 0,
        };
        let mut notices = [blank; 8];
        let count = world.drain_geometry_notices(&mut notices);
        let collapse = notices[..count]
            .iter()
            .find(|notice| notice.reason == 2)
            .expect("collapse notice");
        assert!(collapse.x0 <= -5 && collapse.x1 >= 5, "{collapse:?}");
        assert!(collapse.y0 <= 3 && collapse.y1 >= 5, "{collapse:?}");
        assert!(collapse.z0 <= -1 && collapse.z1 >= 1, "{collapse:?}");
    }

    #[test]
    fn rejected_brush_does_not_enter_the_log() {
        let mut world = DestructionWorld::new(1, 0);
        let err = world.enqueue(DestructionCommand {
            tick: 1,
            seq: 0,
            entity_id: 0,
            kind: CommandKind::Brush(Brush {
                shape: BrushShape::Sphere,
                op: BrushOp::Subtract,
                origin: [0, 0, 0],
                radius: 0,
                half_extents: [0, 0, 0],
                strength: 1,
            }),
        });
        assert!(err.is_err());
        world.tick();
        assert_eq!(world.log_len(), 0);
    }

    fn sphere_at(origin: [i32; 3]) -> Brush {
        Brush {
            shape: BrushShape::Sphere,
            op: BrushOp::Subtract,
            origin,
            radius: 1,
            half_extents: [1, 1, 1],
            strength: 1,
        }
    }

    #[test]
    fn brush_origin_must_fit_the_walk() {
        let legal = [40_001, 2, 40_003];
        let mut world = DestructionWorld::new(1, 0);
        world
            .enqueue(DestructionCommand {
                tick: 0,
                seq: 0,
                entity_id: 0,
                kind: CommandKind::Brush(sphere_at(legal)),
            })
            .unwrap();
        world.tick();
        let saved = world.persist_bytes();
        let origin_at = LOG_HEADER + 23;
        assert_eq!(
            i32::from_le_bytes(saved[origin_at..origin_at + 4].try_into().unwrap()),
            legal[0]
        );
        assert_eq!(
            i32::from_le_bytes(saved[origin_at + 8..origin_at + 12].try_into().unwrap()),
            legal[2]
        );
        for (axis, value) in [
            (0usize, i32::MAX),
            (0, i32::MIN),
            (2, i32::MAX),
            (2, i32::MIN),
        ] {
            let mut bytes = saved.clone();
            let at = origin_at + axis * 4;
            bytes[at..at + 4].copy_from_slice(&value.to_le_bytes());
            assert_eq!(restore_err(&bytes), CommandError::BrushTooLarge);
            let mut live = [legal[0], legal[1], legal[2]];
            live[axis] = value;
            let mut fresh = DestructionWorld::new(1, 0);
            assert_eq!(
                fresh
                    .enqueue(DestructionCommand {
                        tick: 0,
                        seq: 0,
                        entity_id: 0,
                        kind: CommandKind::Brush(sphere_at(live)),
                    })
                    .unwrap_err(),
                CommandError::BrushTooLarge
            );
            assert_eq!(
                fresh.apply_brush_now(sphere_at(live)).unwrap_err(),
                CommandError::BrushTooLarge
            );
        }
        let long = Brush {
            shape: BrushShape::Box,
            op: BrushOp::Subtract,
            origin: [0, 0, i32::MAX - 1],
            radius: 1,
            half_extents: [1, 1, 2],
            strength: 1,
        };
        let mut fresh = DestructionWorld::new(1, 0);
        assert_eq!(
            fresh
                .enqueue(DestructionCommand {
                    tick: 0,
                    seq: 0,
                    entity_id: 0,
                    kind: CommandKind::Brush(long),
                })
                .unwrap_err(),
            CommandError::BrushTooLarge
        );
        let wide_notice = Brush {
            shape: BrushShape::Box,
            op: BrushOp::Subtract,
            origin: [i32::MAX - 1, 0, 0],
            radius: 5,
            half_extents: [1, 1, 1],
            strength: 1,
        };
        assert_eq!(
            fresh
                .enqueue(DestructionCommand {
                    tick: 0,
                    seq: 0,
                    entity_id: 0,
                    kind: CommandKind::Brush(wide_notice),
                })
                .unwrap_err(),
            CommandError::BrushTooLarge
        );
        for origin in [
            [i32::MAX - 1, 2, 0],
            [i32::MIN + 1, 2, 0],
            [0, 2, i32::MAX - 1],
            [0, 2, i32::MIN + 1],
        ] {
            let mut fresh = DestructionWorld::new(1, 0);
            fresh.apply_brush_now(sphere_at(origin)).unwrap();
            let bytes = fresh.persist_bytes();
            let mut restored = DestructionWorld::restore(&bytes).unwrap();
            assert_eq!(restored.state_hash(), fresh.state_hash());
        }
    }

    fn shape_at(shape: BrushShape, origin: [i32; 3], radius: u16, half: [u16; 3]) -> Brush {
        Brush {
            shape,
            op: BrushOp::Subtract,
            origin,
            radius,
            half_extents: half,
            strength: 4,
        }
    }

    fn assert_rejected(brush: Brush) {
        let mut world = DestructionWorld::new(8, 0);
        assert_eq!(
            world
                .enqueue(DestructionCommand {
                    tick: 0,
                    seq: 0,
                    entity_id: 0,
                    kind: CommandKind::Brush(brush),
                })
                .unwrap_err(),
            CommandError::BrushTooLarge
        );
        assert_eq!(
            world.apply_brush_now(brush).unwrap_err(),
            CommandError::BrushTooLarge
        );
    }

    #[test]
    fn box_and_capsule_origins_match_the_sphere_bounds() {
        for shape in [BrushShape::Box, BrushShape::Capsule] {
            let half = match shape {
                BrushShape::Capsule => [0, 0, 0],
                _ => [1, 1, 1],
            };
            for origin in [
                [i32::MAX, 0, 0],
                [i32::MIN, 0, 0],
                [0, 0, i32::MAX],
                [0, 0, i32::MIN],
            ] {
                assert_rejected(shape_at(shape, origin, 1, half));
            }
            for origin in [
                [i32::MAX - 1, 0, 0],
                [i32::MIN + 1, 0, 0],
                [0, 0, i32::MAX - 1],
                [0, 0, i32::MIN + 1],
            ] {
                let mut world = DestructionWorld::new(8, 0);
                world
                    .apply_brush_now(shape_at(shape, origin, 1, half))
                    .unwrap();
                let bytes = world.persist_bytes();
                DestructionWorld::restore(&bytes).unwrap();
            }
        }
        assert_rejected(shape_at(
            BrushShape::Box,
            [i32::MAX - 10, 0, 0],
            1,
            [1, 1, 100],
        ));
        assert_rejected(shape_at(BrushShape::Box, [0, 0, 0], 1, [100, 1, 1]));
        assert_rejected(shape_at(BrushShape::Capsule, [0, 0, 16], 1, [0, 0, 16]));
    }

    #[test]
    fn box_notice_covers_the_long_axis() {
        let mut world = DestructionWorld::new(8, 0);
        world
            .apply_brush_now(shape_at(BrushShape::Box, [0, 0, 0], 1, [1, 1, 16]))
            .unwrap();
        let blank = GeometryNotice {
            tick: 0,
            x0: 0,
            y0: 0,
            z0: 0,
            x1: 0,
            y1: 0,
            z1: 0,
            reason: 0,
        };
        let mut notices = [blank; 8];
        let count = world.drain_geometry_notices(&mut notices);
        let notice = notices[..count]
            .iter()
            .find(|notice| notice.reason == 1)
            .expect("brush notice");
        assert_eq!((notice.x0, notice.x1), (-1, 1));
        assert_eq!((notice.y0, notice.y1), (-1, 1));
        assert_eq!((notice.z0, notice.z1), (-16, 16));
    }

    #[test]
    fn capsule_cell_count_includes_the_y_half() {
        assert_rejected(shape_at(BrushShape::Capsule, [0, 0, 0], 1, [0, 2047, 0]));
    }

    fn capsule_brush() -> Brush {
        shape_at(BrushShape::Capsule, [16, 0, 0], 1, [15, 0, 0])
    }

    #[test]
    fn capsule_carve_keeps_edited_columns() {
        let mut world = DestructionWorld::new(1, 0);
        assert!(world.terrain().is_loaded((0, 0)));
        // Radius 1 stays inside one chunk: x 64..=95 is chunk 2, 96..=127 is chunk 3.
        for origin in [[80, 0, 16], [112, 0, 16]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 1, [0, 0, 0]))
                .unwrap();
        }
        let seeded = [(80, 16), (112, 16)];
        for (x, z) in seeded {
            assert!(world.terrain().surface_y(x, z) < 0);
        }
        world.apply_brush_now(capsule_brush()).unwrap();
        assert!(world.terrain().is_loaded((0, -1)));
        assert!(!world
            .terrain()
            .dag((0, -1))
            .expect("chunk")
            .solid_at(16, 0, -1, |_, _, _| true));
        assert!(world.terrain().surface_y(31, 0) < 0);
        assert_eq!(world.terrain().surface_y(32, 0), 0);
        assert!(!world.terrain().is_loaded((1, 0)));
        assert!(!world.terrain().is_loaded((1, -1)));
        for (x, z) in seeded {
            assert!(world
                .terrain()
                .is_loaded((x.div_euclid(32), z.div_euclid(32))));
            assert!(world.terrain().surface_y(x, z) < 0);
        }

        let mut full = DestructionWorld::new(1, 0);
        for origin in [[80, 0, 16], [112, 0, 16], [80, 0, 48]] {
            full.apply_brush_now(shape_at(BrushShape::Sphere, origin, 1, [0, 0, 0]))
                .unwrap();
        }
        let full_seeds: [(i32, i32); 3] = [(80, 16), (112, 16), (80, 48)];
        let height = full.terrain().surface_y(31, 0);
        let saved = full.persist_bytes();
        assert_eq!(
            full.apply_brush_now(capsule_brush()).unwrap_err(),
            CommandError::NoChunkSlot
        );
        assert!(!full.terrain().is_loaded((0, -1)));
        assert!(!full.terrain().is_loaded((1, 0)));
        assert!(!full.terrain().is_loaded((1, -1)));
        assert_eq!(full.terrain().surface_y(31, 0), height);
        assert_eq!(full.persist_bytes(), saved);
        for (x, z) in full_seeds {
            assert!(full
                .terrain()
                .is_loaded((x.div_euclid(32), z.div_euclid(32))));
            assert!(full.terrain().surface_y(x, z) < 0);
        }
    }

    #[test]
    fn full_slot_table_refuses_the_brush() {
        let mut world = DestructionWorld::new(1, 0);
        for origin in [[16, 0, 16], [48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 2, [0, 0, 0]))
                .unwrap();
            assert!(world.terrain().surface_y(origin[0], origin[2]) < 0);
        }
        let mut notices = [GeometryNotice {
            tick: 0,
            x0: 0,
            y0: 0,
            z0: 0,
            x1: 0,
            y1: 0,
            z1: 0,
            reason: 0,
        }; 8];
        world.drain_geometry_notices(&mut notices);
        let saved = world.persist_bytes();
        let log_len = world.log_len();
        let tick = world.tick_index();
        let base = world.terrain().surface_y(80, 80);
        assert_eq!(
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, [80, 0, 80], 2, [0, 0, 0]))
                .unwrap_err(),
            CommandError::NoChunkSlot
        );
        assert_eq!(world.terrain().surface_y(80, 80), base);
        assert_eq!(world.log_len(), log_len);
        assert_eq!(world.tick_index(), tick);
        assert_eq!(world.drain_geometry_notices(&mut notices), 0);
        assert_eq!(world.persist_bytes(), saved);
        let restored = DestructionWorld::restore(&saved).unwrap();
        assert_eq!(restored.persist_bytes(), saved);
        assert_eq!(restored.terrain().surface_y(80, 80), base);
        assert_eq!(restored.log_len(), log_len);
    }

    #[test]
    fn brush_with_slots_still_applies() {
        let mut world = DestructionWorld::new(1, 0);
        for origin in [[16, 0, 16], [48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 2, [0, 0, 0]))
                .unwrap();
        }
        let before = world.terrain().surface_y(16, 16);
        assert!(before < 0);
        world
            .apply_brush_now(shape_at(BrushShape::Sphere, [16, 0, 16], 2, [0, 0, 0]))
            .unwrap();
        assert!(world.terrain().surface_y(16, 16) < before);
        assert!(world.terrain().is_loaded((0, 0)));
    }

    fn enqueue_at(world: &mut DestructionWorld, brush: Brush) {
        world
            .enqueue(DestructionCommand {
                tick: world.tick_index(),
                seq: 0,
                entity_id: 0,
                kind: CommandKind::Brush(brush),
            })
            .unwrap();
    }

    fn assert_same_tick_refusal(world: &mut DestructionWorld) {
        let tick = world.tick_index();
        let saved = world.persist_bytes();
        let err = world
            .apply_brush_now(shape_at(BrushShape::Sphere, [80, 0, 48], 1, [0, 0, 0]))
            .unwrap_err();
        assert_eq!(err, CommandError::NoChunkSlot);
        assert_eq!(world.command_error(), Some(CommandError::NoChunkSlot));
        assert_eq!(world.tick_index(), tick);
        assert_eq!(world.log_len(), 3);
        assert_eq!(world.persist_bytes(), saved);
        assert_eq!(world.terrain().surface_y(80, 16), 0);
        assert_eq!(world.terrain().surface_y(80, 48), 0);
        assert!(!world.terrain().is_loaded((2, 0)));
        assert!(!world.terrain().is_loaded((2, 1)));
        for (x, z) in [(48, 16), (16, 48), (48, 48)] {
            assert!(world.terrain().surface_y(x, z) < 0);
        }
    }

    #[test]
    fn pending_brush_cannot_steal_the_slot_from_apply_brush_now() {
        let mut world = DestructionWorld::new(1, 0);
        for origin in [[48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 1, [0, 0, 0]))
                .unwrap();
        }
        enqueue_at(
            &mut world,
            shape_at(BrushShape::Sphere, [80, 0, 16], 1, [0, 0, 0]),
        );
        assert_same_tick_refusal(&mut world);

        let mut saved_world = DestructionWorld::new(1, 0);
        for origin in [[48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            saved_world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 1, [0, 0, 0]))
                .unwrap();
        }
        enqueue_at(
            &mut saved_world,
            shape_at(BrushShape::Sphere, [80, 0, 16], 1, [0, 0, 0]),
        );
        let bytes = saved_world.persist_bytes();
        let mut restored = DestructionWorld::restore(&bytes).unwrap();
        assert_same_tick_refusal(&mut restored);

        let mut woven = DestructionWorld::new(1, 0);
        for origin in [[48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            woven
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 1, [0, 0, 0]))
                .unwrap();
        }
        woven
            .enqueue_weave(
                woven.tick_index(),
                0,
                Weave {
                    origin: [80, 0, 16],
                    radius: 1,
                    density_delta: -40,
                    decay: Fixed64::from_int(1),
                },
            )
            .unwrap();
        let tick = woven.tick_index();
        let saved = woven.persist_bytes();
        assert_eq!(
            woven
                .apply_brush_now(shape_at(BrushShape::Sphere, [80, 0, 48], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::NoChunkSlot
        );
        assert_eq!(woven.command_error(), Some(CommandError::NoChunkSlot));
        assert_eq!(woven.tick_index(), tick);
        assert_eq!(woven.log_len(), 3);
        assert_eq!(woven.persist_bytes(), saved);
        assert!(!woven.terrain().is_loaded((2, 0)));
        assert!(!woven.terrain().is_loaded((2, 1)));
        assert_eq!(woven.terrain().surface_y(80, 48), 0);
        for (x, z) in [(48, 16), (16, 48), (48, 48)] {
            assert!(woven.terrain().surface_y(x, z) < 0);
        }
    }

    #[test]
    fn tick_refuses_a_brush_when_the_table_is_full() {
        let mut world = DestructionWorld::new(1, 0);
        for origin in [[16, 0, 16], [48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 2, [0, 0, 0]))
                .unwrap();
        }
        let log_len = world.log_len();
        let base = world.terrain().surface_y(80, 80);
        let seeds = [(16i32, 16i32), (48, 16), (16, 48), (48, 48)];
        let heights = seeds.map(|(x, z)| world.terrain().surface_y(x, z));
        enqueue_at(
            &mut world,
            shape_at(BrushShape::Sphere, [80, 0, 80], 1, [0, 0, 0]),
        );
        let mut notices = [GeometryNotice {
            tick: 0,
            x0: 0,
            y0: 0,
            z0: 0,
            x1: 0,
            y1: 0,
            z1: 0,
            reason: 0,
        }; 8];
        world.drain_geometry_notices(&mut notices);
        world.tick();
        assert_eq!(world.command_error(), Some(CommandError::NoChunkSlot));
        assert_eq!(world.log_len(), log_len);
        assert_eq!(world.terrain().surface_y(80, 80), base);
        assert_eq!(world.drain_geometry_notices(&mut notices), 0);
        assert!(!world.terrain().is_loaded((2, 2)));
        for ((x, z), height) in seeds.into_iter().zip(heights) {
            assert!(height < 0);
            assert_eq!(world.terrain().surface_y(x, z), height);
        }
    }

    #[test]
    fn weave_on_a_full_table_keeps_edited_columns() {
        let mut world = DestructionWorld::new(1, 0);
        for origin in [[16, 0, 16], [48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 2, [0, 0, 0]))
                .unwrap();
        }
        let seeds = [(16i32, 16i32), (48, 16), (16, 48), (48, 48)];
        let heights = seeds.map(|(x, z)| world.terrain().surface_y(x, z));
        world
            .enqueue_weave(
                world.tick_index(),
                0,
                Weave {
                    origin: [80, 0, 80],
                    radius: 1,
                    density_delta: -40,
                    decay: Fixed64::from_int(1),
                },
            )
            .unwrap();
        world.tick();
        assert!(!world.terrain().is_loaded((2, 2)));
        for ((x, z), height) in seeds.into_iter().zip(heights) {
            assert!(height < 0);
            assert_eq!(world.terrain().surface_y(x, z), height);
            assert!(world
                .terrain()
                .is_loaded((x.div_euclid(32), z.div_euclid(32))));
        }
    }

    #[test]
    fn apply_brush_now_matches_enqueue_then_tick() {
        let mut now = DestructionWorld::new(1, 0);
        let mut queued = DestructionWorld::new(1, 0);
        for origin in [[16, 0, 16], [20, 0, 16]] {
            let brush = shape_at(BrushShape::Sphere, origin, 1, [0, 0, 0]);
            now.apply_brush_now(brush).unwrap();
            enqueue_at(&mut queued, brush);
            queued.tick();
        }
        assert_eq!(now.state_hash(), queued.state_hash());
        assert_eq!(now.persist_bytes(), queued.persist_bytes());
        assert_eq!(now.applied_len, 1);
        assert_eq!(queued.applied_len, 1);
    }

    #[test]
    fn tick_resets_the_applied_window() {
        let mut world = DestructionWorld::new(1, 0);
        let first = shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]);
        let second = shape_at(BrushShape::Sphere, [20, 0, 16], 1, [0, 0, 0]);
        world.apply_brush_now(first).unwrap();
        enqueue_at(&mut world, second);
        world.tick();
        assert_eq!(world.applied_len, 1);
        assert_eq!(world.applied[0].kind, CommandKind::Brush(second));
    }

    #[test]
    fn tick_clears_command_error() {
        let mut world = DestructionWorld::new(1, 0);
        for origin in [[16, 0, 16], [48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 2, [0, 0, 0]))
                .unwrap();
        }
        assert_eq!(
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, [80, 0, 80], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::NoChunkSlot
        );
        assert_eq!(world.command_error(), Some(CommandError::NoChunkSlot));
        world.tick();
        assert_eq!(world.command_error(), None);
    }

    #[test]
    fn validate_failure_clears_a_stale_command_error() {
        let mut world = DestructionWorld::new(1, 0);
        for origin in [[16, 0, 16], [48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 2, [0, 0, 0]))
                .unwrap();
        }
        assert_eq!(
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, [80, 0, 80], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::NoChunkSlot
        );
        assert_eq!(world.command_error(), Some(CommandError::NoChunkSlot));
        assert_eq!(
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, [16, 0, 16], 0, [0, 0, 0]))
                .unwrap_err(),
            CommandError::ZeroExtent
        );
        assert_eq!(world.command_error(), None);
    }

    #[test]
    fn apply_brush_now_does_not_return_ok_while_command_error_is_set() {
        let mut world = DestructionWorld::new(1, 0);
        for origin in [[16, 0, 16], [48, 0, 16], [16, 0, 48], [48, 0, 48]] {
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, origin, 1, [0, 0, 0]))
                .unwrap();
        }
        enqueue_at(
            &mut world,
            shape_at(BrushShape::Sphere, [80, 0, 16], 1, [0, 0, 0]),
        );
        let tick = world.tick_index();
        let log_len = world.log_len();
        let saved = world.persist_bytes();
        assert_eq!(
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::NoChunkSlot
        );
        assert_eq!(world.command_error(), Some(CommandError::NoChunkSlot));
        assert_eq!(world.tick_index(), tick);
        assert_eq!(world.log_len(), log_len);
        assert_eq!(world.persist_bytes(), saved);
        assert_eq!(world.terrain().surface_y(80, 16), 0);
    }

    fn push_due(world: &mut DestructionWorld, cmd: DestructionCommand) {
        world.enqueue_preserving_seq(cmd).unwrap();
    }

    #[test]
    fn tied_seq_refuses_before_the_tick_advances() {
        let mut world = DestructionWorld::new(1, 0);
        for chunk in [(2, 0), (3, 0), (4, 0)] {
            world.terrain.load(chunk);
        }
        push_due(
            &mut world,
            DestructionCommand {
                tick: 0,
                seq: 1,
                entity_id: 0,
                kind: CommandKind::Anchor(Anchor {
                    node_id: 0,
                    anchored: false,
                }),
            },
        );
        push_due(
            &mut world,
            DestructionCommand {
                tick: 0,
                seq: 5,
                entity_id: 0,
                kind: CommandKind::Brush(shape_at(BrushShape::Sphere, [80, 0, 16], 1, [0, 0, 0])),
            },
        );
        push_due(
            &mut world,
            DestructionCommand {
                tick: 0,
                seq: 5,
                entity_id: 0,
                kind: CommandKind::Weave(Weave {
                    origin: [31, 0, 31],
                    radius: 7,
                    density_delta: -40,
                    decay: Fixed64::from_int(1),
                }),
            },
        );
        world.next_seq = 6;
        let saved = world.persist_bytes();
        let loaded = [(0, 0), (2, 0), (3, 0), (4, 0)];
        assert_eq!(
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, [80, 0, 16], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::NoChunkSlot
        );
        assert_eq!(world.command_error(), Some(CommandError::NoChunkSlot));
        assert_eq!(world.tick_index(), 0);
        assert_eq!(world.log_len(), 0);
        assert_eq!(world.persist_bytes(), saved);
        for chunk in loaded {
            assert!(world.terrain().is_loaded(chunk));
        }
    }

    #[test]
    fn sixteen_due_anchors_still_dig() {
        for count in [16u32, 17, 20] {
            let mut now = DestructionWorld::new(1, 0);
            let mut queued = DestructionWorld::new(1, 0);
            for seq in 1..=count {
                let cmd = DestructionCommand {
                    tick: 0,
                    seq,
                    entity_id: 0,
                    kind: CommandKind::Anchor(Anchor {
                        node_id: 0,
                        anchored: false,
                    }),
                };
                push_due(&mut now, cmd);
                push_due(&mut queued, cmd);
            }
            let brush = shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]);
            now.apply_brush_now(brush).unwrap();
            enqueue_at(&mut queued, brush);
            queued.tick();
            assert_eq!(now.tick_index(), 1);
            assert_eq!(now.log_len(), 16);
            assert_eq!(queued.log_len(), 16);
            assert_eq!(now.terrain().surface_y(16, 16), -4);
            assert_eq!(now.state_hash(), queued.state_hash());
            assert_eq!(now.persist_bytes(), queued.persist_bytes());
            assert_eq!(now.command_error(), None);
        }
    }

    #[test]
    fn full_log_leaves_late_join_closed() {
        let mut world = DestructionWorld::new(1, 0);
        let anchor = DestructionCommand {
            tick: 1,
            seq: 0,
            entity_id: 0,
            kind: CommandKind::Anchor(Anchor {
                node_id: 0,
                anchored: false,
            }),
        };
        for seq in 0..crate::budget::MAX_LOG_COMMANDS {
            let mut cmd = anchor;
            cmd.seq = seq as u32;
            world.pending.push(cmd);
        }
        let saved = world.persist_bytes();
        assert_eq!(
            world
                .apply_brush_now(shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::LogFull
        );
        assert!(!world.late_join_closed());
        assert_eq!(world.command_error(), None);
        assert_eq!(world.tick_index(), 0);
        assert_eq!(world.log_len(), 0);
        assert_eq!(world.persist_bytes(), saved);
    }

    #[test]
    fn pending_spawn_bond_error_matches_enqueue_then_tick() {
        let mut now = DestructionWorld::new(1, 0);
        let mut queued = DestructionWorld::new(1, 0);
        let bond = DestructionCommand {
            tick: 0,
            seq: 1,
            entity_id: 0,
            kind: CommandKind::SpawnBond(SpawnBond {
                a: 1,
                b: 2,
                strength: Fixed64::from_int(1),
                area: Fixed64::from_int(1),
            }),
        };
        push_due(&mut now, bond);
        push_due(&mut queued, bond);
        let brush = shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]);
        assert_eq!(
            now.apply_brush_now(brush).unwrap_err(),
            CommandError::BadSnapshot
        );
        enqueue_at(&mut queued, brush);
        queued.tick();
        assert_eq!(now.command_error(), Some(CommandError::BadSnapshot));
        assert_eq!(queued.command_error(), Some(CommandError::BadSnapshot));
        assert_eq!(now.tick_index(), 1);
        assert_eq!(now.log_len(), queued.log_len());
        assert!(now.log_len() >= 1);
        assert_eq!(now.terrain().surface_y(16, 16), -4);
        assert_eq!(now.persist_bytes(), queued.persist_bytes());
    }

    #[test]
    fn log_shape_byte_zero_is_rejected() {
        let mut world = DestructionWorld::new(1, 0);
        world
            .apply_brush_now(shape_at(BrushShape::Sphere, [4, 0, 4], 1, [0, 0, 0]))
            .unwrap();
        let mut bytes = world.persist_bytes();
        let state = bytes
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state");
        let shape_at = LOG_HEADER + 21;
        assert!(shape_at < state);
        assert_eq!(bytes[shape_at], 1);
        bytes[shape_at] = 0;
        assert_eq!(restore_err(&bytes), CommandError::BadSnapshot);
        bytes[shape_at] = 1;
        let op_at = shape_at + 1;
        assert_eq!(bytes[op_at], 1);
        bytes[op_at] = 0;
        assert_eq!(restore_err(&bytes), CommandError::BadSnapshot);
    }

    #[test]
    fn weave_origin_must_fit_the_radius() {
        let mut world = DestructionWorld::new(8, 0);
        for origin in [
            [i32::MAX, 0, 0],
            [i32::MIN, 0, 0],
            [0, 0, i32::MAX],
            [0, 0, i32::MIN],
        ] {
            assert_eq!(
                world
                    .enqueue_weave(
                        0,
                        0,
                        Weave {
                            origin,
                            radius: 1,
                            density_delta: -1,
                            decay: Fixed64::from_int(1),
                        },
                    )
                    .unwrap_err(),
                CommandError::BrushTooLarge
            );
        }
        for origin in [
            [i32::MAX - 1, 0, 0],
            [i32::MIN + 1, 0, 0],
            [0, 0, i32::MAX - 1],
            [0, 0, i32::MIN + 1],
        ] {
            world
                .enqueue_weave(
                    0,
                    0,
                    Weave {
                        origin,
                        radius: 1,
                        density_delta: -1,
                        decay: Fixed64::from_int(1),
                    },
                )
                .unwrap();
        }
    }

    #[test]
    fn sphere_corner_lowers_the_cell_and_keeps_every_chunk() {
        let mut world = DestructionWorld::new(8, 0);
        let before = world.terrain().surface_y(33, 25);
        let mut sphere = shape_at(BrushShape::Sphere, [31, 2, 31], 7, [1, 1, 1]);
        sphere.strength = 7;
        world.apply_brush_now(sphere).unwrap();
        assert!(world.terrain().surface_y(33, 25) < before);
        for chunk in [(0, 0), (1, 0), (0, 1), (1, 1)] {
            assert!(world.terrain().is_loaded(chunk), "{chunk:?}");
        }
        let mut world = DestructionWorld::new(8, 0);
        world
            .apply_brush_now(shape_at(BrushShape::Box, [0, 0, 0], 1, [1, 1, 1]))
            .unwrap();
        assert!(world.terrain().surface_y(-1, -1) < 8);
        assert!(world.terrain().surface_y(0, 0) < 8);
        for chunk in [(-1, -1), (-1, 0), (0, -1), (0, 0)] {
            assert!(world.terrain().is_loaded(chunk), "{chunk:?}");
        }
    }

    #[test]
    fn insertion_order_does_not_change_the_hash() {
        let mut a = DestructionWorld::new(1, 0);
        let mut b = DestructionWorld::new(1, 0);
        let mut first = dig(3);
        let mut second = fill(3);
        first.seq = 1;
        second.seq = 2;
        a.enqueue_preserving_seq(first).unwrap();
        a.enqueue_preserving_seq(second).unwrap();
        b.enqueue_preserving_seq(second).unwrap();
        b.enqueue_preserving_seq(first).unwrap();
        for _ in 0..4 {
            a.tick();
            b.tick();
        }
        assert_eq!(a.state_hash(), b.state_hash());
    }

    #[test]
    fn showcase_collapses_digs_and_sleeps() {
        let mut world = DestructionWorld::aravath_gate(0xA2A0_0001);
        for _ in 0..30 {
            world.tick();
        }
        let lintel = world.graph().node(3).expect("lintel");
        assert!(lintel.flags.contains(PieceFlags::DYNAMIC));
        assert!(!allows_climb(lintel.flags));
        assert!(allows_climb(world.graph().node(1).expect("post").flags));
        for _ in 0..270 {
            world.tick();
        }
        assert!(world.terrain().surface_y(16, 16) < 0);
        assert!(world.terrain().surface_y(20, 16) > 0);
        assert!(world
            .debris()
            .slots()
            .iter()
            .any(|slot| slot.occupied && slot.lod == DebrisLod::Merged));
        assert_eq!(demolition_bytes(1), demolition_bytes(1));
        assert!(world.notice_len > 0);
    }

    #[test]
    fn command_log_restores_the_gate_and_the_crater() {
        let mut world = DestructionWorld::aravath_gate(0xA2A0_0001);
        for _ in 0..80 {
            world.tick();
        }
        let bytes = world.persist_bytes();
        let mut restored = DestructionWorld::restore(&bytes).expect("restore");
        assert_eq!(restored.state_hash(), world.state_hash());
        assert!(restored.terrain().surface_y(16, 16) < 0);
        assert!(restored
            .graph()
            .node(3)
            .expect("lintel")
            .flags
            .contains(PieceFlags::DYNAMIC));
    }

    #[test]
    fn weave_changes_density_and_decays_a_bond() {
        let mut world = DestructionWorld::aravath_gate(2);
        world.tick();
        world
            .enqueue_weave(
                1,
                1,
                Weave {
                    origin: [0, 6, 0],
                    radius: 2,
                    density_delta: -40,
                    decay: Fixed64::from_int(90),
                },
            )
            .unwrap();
        world.tick();
        let damage = world
            .graph()
            .bonds
            .iter()
            .map(|bond| bond.damage.raw())
            .max()
            .unwrap_or(0);
        assert!(damage > 0);
        let mut notices = [GeometryNotice {
            tick: 0,
            x0: 0,
            y0: 0,
            z0: 0,
            x1: 0,
            y1: 0,
            z1: 0,
            reason: 0,
        }; 8];
        let count = world.drain_geometry_notices(&mut notices);
        assert!(count > 0);
        assert!(notices[..count].iter().any(|notice| notice.reason == 3));
    }

    #[test]
    fn parallel_queries_match_the_dag_walk() {
        let mut world = DestructionWorld::new(1, 4);
        world.tick();
        world.enqueue(dig(1)).unwrap();
        world.tick();
        let solid = world
            .terrain()
            .dag((0, 0))
            .expect("dag")
            .solid_at(16, 2, 16, |_, _, _| true);
        assert!(!solid);
        assert_eq!(world.query_marks[0], 1);
    }

    fn with_saved_tick(bytes: &[u8], tick: u64) -> Vec<u8> {
        let mut out = bytes.to_vec();
        out[21..29].copy_from_slice(&tick.to_le_bytes());
        out
    }

    fn restore_err(bytes: &[u8]) -> CommandError {
        match DestructionWorld::restore(bytes) {
            Err(err) => err,
            Ok(_) => panic!("restore returned a world"),
        }
    }

    fn legacy_log(tick: u64) -> Vec<u8> {
        let mut out = Vec::with_capacity(LOG_HEADER);
        out.extend_from_slice(b"AWDESTLOG");
        out.extend_from_slice(&1u64.to_le_bytes());
        out.extend_from_slice(&0i32.to_le_bytes());
        out.extend_from_slice(&tick.to_le_bytes());
        out.extend_from_slice(&0u32.to_le_bytes());
        out
    }

    fn assert_same_world(live: &mut DestructionWorld, saved: &mut DestructionWorld) {
        assert_eq!(saved.state_hash(), live.state_hash());
        assert_eq!(saved.persist_bytes(), live.persist_bytes());
    }

    #[test]
    fn legacy_log_replay_stops_at_the_tick_cap() {
        let cap = budget::MAX_REPLAY_TICKS;
        let mut live = DestructionWorld::new(1, 0);
        for _ in 0..cap - 1 {
            live.tick();
        }
        let mut under = DestructionWorld::restore(&legacy_log(cap - 1)).unwrap();
        assert_eq!(under.tick_index(), cap - 1);
        assert_same_world(&mut live, &mut under);

        live.tick();
        let mut at_cap = DestructionWorld::restore(&legacy_log(cap)).unwrap();
        assert_eq!(at_cap.tick_index(), cap);
        assert_same_world(&mut live, &mut at_cap);

        assert_eq!(
            restore_err(&legacy_log(cap + 1)),
            CommandError::TickTooLarge
        );
        assert_eq!(
            restore_err(&legacy_log(u64::MAX)),
            CommandError::TickTooLarge
        );

        let snapped = live.persist_bytes();
        assert_eq!(
            restore_err(&with_saved_tick(&snapped, u64::MAX)),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_saved_tick(&snapped, 0)),
            CommandError::BadSnapshot
        );
    }

    #[test]
    fn idle_worlds_reload_their_own_log() {
        let mut fresh = DestructionWorld::new(1, 0);
        for _ in 0..301 {
            fresh.tick();
        }
        let mut fresh_back = DestructionWorld::restore(&fresh.persist_bytes()).unwrap();
        assert_same_world(&mut fresh, &mut fresh_back);
        fresh.tick();
        fresh_back.tick();
        assert_same_world(&mut fresh, &mut fresh_back);

        let mut gate = DestructionWorld::aravath_gate(0xA2A0_0001);
        for _ in 0..50 {
            gate.tick();
        }
        let mut gate_back = DestructionWorld::restore(&gate.persist_bytes()).unwrap();
        assert_same_world(&mut gate, &mut gate_back);
        for _ in 0..11 {
            gate.tick();
            gate_back.tick();
        }
        assert_same_world(&mut gate, &mut gate_back);

        let mut late = DestructionWorld::aravath_gate(0xA2A0_0001);
        for _ in 0..351 {
            late.tick();
        }
        let mut late_back = DestructionWorld::restore(&late.persist_bytes()).unwrap();
        assert_eq!(late_back.state_hash(), late.state_hash());
        assert_eq!(late_back.persist_bytes(), late.persist_bytes());
        late.tick();
        late_back.tick();
        assert_same_world(&mut late, &mut late_back);

        let mut high = DestructionWorld::new(9, 0);
        high.enqueue_preserving_seq(impact(u64::MAX, 1, Fixed64::ZERO, Fixed64::from_int(1)))
            .unwrap();
        let mut high_back = DestructionWorld::restore(&high.persist_bytes()).unwrap();
        assert_eq!(high_back.tick_index(), 0);
        assert_same_world(&mut high, &mut high_back);
    }

    fn anchor_seq(seq: u32) -> DestructionCommand {
        DestructionCommand {
            tick: 0,
            seq,
            entity_id: 0,
            kind: CommandKind::Anchor(Anchor {
                node_id: 0,
                anchored: false,
            }),
        }
    }

    fn with_next_seq(bytes: &[u8], next_seq: u32) -> Vec<u8> {
        let magic = bytes
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state section");
        let mut out = bytes.to_vec();
        out[magic + 19..magic + 23].copy_from_slice(&next_seq.to_le_bytes());
        out
    }

    #[test]
    fn next_seq_must_sit_above_every_command_seq() {
        let mut pending = DestructionWorld::new(1, 0);
        pending.enqueue_preserving_seq(anchor_seq(10)).unwrap();
        let pending_saved = pending.persist_bytes();
        assert_eq!(restore_err(&pending_saved), CommandError::BadSnapshot);
        assert_eq!(
            restore_err(&with_next_seq(&pending_saved, 10)),
            CommandError::BadSnapshot
        );
        assert_eq!(pending.persist_bytes(), pending_saved);
        let above = DestructionWorld::restore(&with_next_seq(&pending_saved, 11)).unwrap();
        assert_eq!(above.pending[0].seq, 10);
        assert_eq!(above.next_seq, 11);

        let mut logged = DestructionWorld::new(1, 0);
        logged.enqueue_preserving_seq(anchor_seq(10)).unwrap();
        logged.tick();
        assert_eq!(logged.log_len(), 1);
        assert!(logged.pending.is_empty());
        let logged_saved = logged.persist_bytes();
        assert_eq!(restore_err(&logged_saved), CommandError::BadSnapshot);
        assert_eq!(logged.persist_bytes(), logged_saved);

        let magic = logged_saved
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state section");
        assert_eq!(
            u32::from_le_bytes(logged_saved[magic + 83..magic + 87].try_into().unwrap()),
            10
        );
        let mut applied = logged_saved.clone();
        applied[magic + 83..magic + 87].copy_from_slice(&20u32.to_le_bytes());
        assert_eq!(
            restore_err(&with_next_seq(&applied, 11)),
            CommandError::BadSnapshot
        );
        let applied_ok = DestructionWorld::restore(&with_next_seq(&applied, 21)).unwrap();
        assert_eq!(applied_ok.applied[0].seq, 20);
        assert_eq!(applied_ok.log[0].seq, 10);
        assert_eq!(applied_ok.next_seq, 21);

        let fresh = DestructionWorld::new(1, 0);
        let fresh_saved = fresh.persist_bytes();
        assert_eq!(
            restore_err(&with_next_seq(&fresh_saved, 0)),
            CommandError::BadSnapshot
        );
        assert_eq!(fresh.persist_bytes(), fresh_saved);
    }

    #[test]
    fn replay_log_advances_next_seq_above_the_replayed_commands() {
        let mut world = DestructionWorld::new(1, 0);
        world.enqueue_preserving_seq(anchor_seq(10)).unwrap();
        let mut bytes = world.persist_bytes();
        let magic = bytes
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state section");
        bytes.truncate(magic);
        let mut restored = DestructionWorld::restore(&bytes).unwrap();
        assert_eq!(restored.pending.len(), 1);
        assert_eq!(restored.pending[0].seq, 10);
        assert_eq!(restored.next_seq, 11);
        restored.enqueue(anchor_seq(0)).unwrap();
        assert_eq!(restored.pending[1].seq, 11);
        assert!(restored.pending[1].seq > restored.pending[0].seq);
        restored.tick();
        assert_eq!(restored.log.len(), 2);
        assert_eq!(restored.log[0].seq, 10);
        assert_eq!(restored.log[1].seq, 11);
    }

    fn without_state(bytes: &[u8]) -> Vec<u8> {
        let magic = bytes
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state section");
        bytes[..magic].to_vec()
    }

    fn anchor_entity(entity: u64) -> DestructionCommand {
        DestructionCommand {
            tick: 0,
            seq: 0,
            entity_id: entity,
            kind: CommandKind::Anchor(Anchor {
                node_id: 0,
                anchored: false,
            }),
        }
    }

    fn assert_seq_round_trip(world: &DestructionWorld) {
        let saved = world.persist_bytes();
        let back = DestructionWorld::restore(&saved).unwrap();
        assert_eq!(back.persist_bytes(), saved);
        assert_eq!(back.next_seq, world.next_seq);
    }

    fn drive_until_seq_stops(world: &mut DestructionWorld, push: bool) {
        let mut seen = Vec::new();
        loop {
            let saved = world.persist_bytes();
            let result = if push {
                world.push_script(anchor_entity(seen.len() as u64 + 1))
            } else {
                world.enqueue(anchor_entity(seen.len() as u64 + 1))
            };
            match result {
                Ok(()) => {
                    let seq = world.pending.last().unwrap().seq;
                    assert!(!seen.contains(&seq));
                    seen.push(seq);
                    assert_seq_round_trip(world);
                }
                Err(CommandError::CounterExhausted) => {
                    assert_eq!(world.persist_bytes(), saved);
                    assert_eq!(world.next_seq, u32::MAX);
                    break;
                }
                Err(err) => panic!("unexpected {err:?}"),
            }
        }
        assert!(!seen.is_empty());
        let saved = world.persist_bytes();
        assert_eq!(
            world.enqueue(anchor_entity(90)).unwrap_err(),
            CommandError::CounterExhausted
        );
        assert_eq!(
            world.push_script(anchor_entity(91)).unwrap_err(),
            CommandError::CounterExhausted
        );
        assert_eq!(world.persist_bytes(), saved);
    }

    #[test]
    fn next_seq_stops_before_a_repeated_seq_and_every_ok_restores() {
        let mut base = DestructionWorld::new(1, 0);
        base.enqueue_preserving_seq(anchor_seq(1)).unwrap();
        let base_saved = base.persist_bytes();
        for start in [u32::MAX - 2, u32::MAX - 1] {
            for push in [false, true] {
                let mut world =
                    DestructionWorld::restore(&with_next_seq(&base_saved, start)).unwrap();
                assert_eq!(world.next_seq, start);
                assert_eq!(base.persist_bytes(), base_saved);
                drive_until_seq_stops(&mut world, push);
            }
        }

        let mut sentinel =
            DestructionWorld::restore(&with_next_seq(&base_saved, u32::MAX)).unwrap();
        assert_eq!(sentinel.next_seq, u32::MAX);
        let saved = sentinel.persist_bytes();
        assert_eq!(
            sentinel.enqueue(anchor_entity(9)).unwrap_err(),
            CommandError::CounterExhausted
        );
        assert_eq!(
            sentinel.push_script(anchor_entity(8)).unwrap_err(),
            CommandError::CounterExhausted
        );
        assert_eq!(sentinel.persist_bytes(), saved);
        assert_seq_round_trip(&mut sentinel);
        let before = sentinel.tick_index();
        assert_eq!(
            sentinel
                .apply_brush_now(shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::CounterExhausted
        );
        assert_eq!(sentinel.tick_index(), before);
        assert_eq!(sentinel.persist_bytes(), saved);

        let mut dug = DestructionWorld::restore(&with_next_seq(&base_saved, u32::MAX - 1)).unwrap();
        dug.apply_brush_now(shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]))
            .unwrap();
        assert_eq!(dug.next_seq, u32::MAX);
        assert_eq!(dug.terrain().surface_y(16, 16), -4);
        assert_seq_round_trip(&mut dug);
        let dug_saved = dug.persist_bytes();
        assert_eq!(
            dug.apply_brush_now(shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::CounterExhausted
        );
        assert_eq!(dug.persist_bytes(), dug_saved);

        for seq in [u32::MAX - 2, u32::MAX - 1] {
            let mut world = DestructionWorld::new(1, 0);
            world.enqueue_preserving_seq(anchor_seq(seq)).unwrap();
            let saved = world.persist_bytes();
            let mut restored = DestructionWorld::restore(&without_state(&saved)).unwrap();
            assert_eq!(restored.next_seq, seq + 1);
            assert_eq!(world.persist_bytes(), saved);
            assert_seq_round_trip(&mut restored);
            if seq == u32::MAX - 1 {
                let again = restored.persist_bytes();
                assert_eq!(
                    restored.enqueue(anchor_entity(9)).unwrap_err(),
                    CommandError::CounterExhausted
                );
                assert_eq!(
                    restored.push_script(anchor_entity(8)).unwrap_err(),
                    CommandError::CounterExhausted
                );
                assert_eq!(restored.persist_bytes(), again);
            } else {
                drive_until_seq_stops(&mut restored, false);
            }
        }

        let mut top = DestructionWorld::new(1, 0);
        top.enqueue_preserving_seq(anchor_seq(u32::MAX)).unwrap();
        let saved = top.persist_bytes();
        assert_eq!(
            restore_err(&without_state(&saved)),
            CommandError::BadSnapshot
        );
        assert_eq!(top.persist_bytes(), saved);
    }

    fn state_at(bytes: &[u8]) -> (usize, usize) {
        let magic = bytes
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state section");
        let node_at = magic + super::NODE_COUNT_FROM_MAGIC;
        assert_eq!(bytes[magic + 50], 1);
        assert_eq!(&bytes[node_at..node_at + 8], &[0; 8]);
        (magic, node_at)
    }

    fn push_node(out: &mut Vec<u8>, id: u64) {
        out.extend_from_slice(&id.to_le_bytes());
        out.extend_from_slice(&1u64.to_le_bytes());
        out.extend_from_slice(&0i64.to_le_bytes());
        for _ in 0..6 {
            out.extend_from_slice(&0i64.to_le_bytes());
        }
        out.extend_from_slice(&0u32.to_le_bytes());
        out.extend_from_slice(&0u64.to_le_bytes());
    }

    fn push_bond(out: &mut Vec<u8>, id: u64, a: u64, b: u64) {
        out.extend_from_slice(&id.to_le_bytes());
        out.extend_from_slice(&a.to_le_bytes());
        out.extend_from_slice(&b.to_le_bytes());
        for _ in 0..3 {
            out.extend_from_slice(&0i64.to_le_bytes());
        }
        out.push(1);
    }

    fn with_graph(
        bytes: &[u8],
        next_node: u64,
        next_bond: u64,
        nodes: &[u64],
        bonds: &[(u64, u64, u64)],
    ) -> Vec<u8> {
        let (magic, node_at) = state_at(bytes);
        let mut out = bytes[..node_at].to_vec();
        out[magic + 50..magic + 58].copy_from_slice(&next_node.to_le_bytes());
        out[magic + 58..magic + 66].copy_from_slice(&next_bond.to_le_bytes());
        out.extend_from_slice(&(nodes.len() as u32).to_le_bytes());
        for id in nodes {
            push_node(&mut out, *id);
        }
        out.extend_from_slice(&(bonds.len() as u32).to_le_bytes());
        for (id, a, b) in bonds {
            push_bond(&mut out, *id, *a, *b);
        }
        out.extend_from_slice(&bytes[node_at + 8..]);
        out
    }

    #[test]
    fn snapshot_rejects_a_node_count_past_the_cap() {
        let bytes = DestructionWorld::new(1, 0).persist_bytes();
        let count = budget::MAX_SNAPSHOT_NODES as u64 + 1;
        let mut nodes = Vec::with_capacity(count as usize);
        for id in 1..=count {
            nodes.push(id);
        }
        let saved = with_graph(&bytes, count + 1, 1, &nodes, &[]);
        assert_eq!(restore_err(&saved), CommandError::BadSnapshot);

        let mut kept = Vec::with_capacity(budget::MAX_SNAPSHOT_NODES);
        for id in 1..=budget::MAX_SNAPSHOT_NODES as u64 {
            kept.push(id);
        }
        let under = with_graph(&bytes, budget::MAX_SNAPSHOT_NODES as u64 + 1, 1, &kept, &[]);
        let mut restored = DestructionWorld::restore(&under).unwrap();
        assert_eq!(restored.graph().nodes.len(), budget::MAX_SNAPSHOT_NODES);
        assert_eq!(restored.state_hash().len(), 32);
    }

    #[test]
    fn snapshot_rejects_a_bond_count_past_the_cap() {
        let bytes = DestructionWorld::new(1, 0).persist_bytes();
        let count = budget::MAX_SNAPSHOT_BONDS as u64 + 1;
        let mut bonds = Vec::with_capacity(count as usize);
        for id in 1..=count {
            bonds.push((id, 1, 1));
        }
        let saved = with_graph(&bytes, 2, count + 1, &[1], &bonds);
        assert_eq!(restore_err(&saved), CommandError::BadSnapshot);

        let mut kept = Vec::with_capacity(budget::MAX_SNAPSHOT_BONDS);
        for id in 1..=budget::MAX_SNAPSHOT_BONDS as u64 {
            kept.push((id, 1, 1));
        }
        let under = with_graph(
            &bytes,
            2,
            budget::MAX_SNAPSHOT_BONDS as u64 + 1,
            &[1],
            &kept,
        );
        let restored = DestructionWorld::restore(&under).unwrap();
        assert_eq!(restored.graph().bonds.len(), budget::MAX_SNAPSHOT_BONDS);
    }

    #[test]
    fn snapshot_rejects_bad_ids() {
        let bytes = DestructionWorld::new(1, 0).persist_bytes();
        assert_eq!(
            restore_err(&with_graph(&bytes, 3, 1, &[1, 1], &[])),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_graph(&bytes, 3, 1, &[2, 1], &[])),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_graph(&bytes, 2, 2, &[1], &[(1, 1, 2)])),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_graph(&bytes, 2, 3, &[1], &[(2, 1, 1), (1, 1, 1)])),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_graph(&bytes, 1, 1, &[1], &[])),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_graph(&bytes, u64::MAX, 1, &[u64::MAX], &[])),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_graph(&bytes, 2, 1, &[1], &[(1, 1, 1)])),
            CommandError::BadSnapshot
        );
        let mut restored =
            DestructionWorld::restore(&with_graph(&bytes, 3, 2, &[1, 2], &[(1, 1, 2)])).unwrap();
        assert_eq!(restored.graph().nodes.len(), 2);
        assert_eq!(restored.graph().bonds.len(), 1);
        let _ = restored.state_hash();

        let (magic, node_at) = state_at(&bytes);
        let debris = node_at + 8;
        assert_eq!(
            u64::from_le_bytes(bytes[debris..debris + 8].try_into().unwrap()),
            1
        );
        let _ = magic;
        let mut low = bytes.clone();
        low[debris..debris + 8].copy_from_slice(&5u64.to_le_bytes());
        low[debris + 8] = 1;
        low[debris + 9..debris + 17].copy_from_slice(&5u64.to_le_bytes());
        assert_eq!(restore_err(&low), CommandError::BadSnapshot);
        let mut high = low;
        high[debris..debris + 8].copy_from_slice(&6u64.to_le_bytes());
        let _ = DestructionWorld::restore(&high).unwrap();
    }

    #[test]
    fn reload_keeps_weave_density_on_a_loaded_chunk() {
        let mut world = DestructionWorld::new(1, 0);
        world
            .apply_brush_now(Brush {
                shape: BrushShape::Sphere,
                op: BrushOp::Subtract,
                origin: [16, 2, 16],
                radius: 3,
                half_extents: [1, 1, 1],
                strength: 1,
            })
            .unwrap();
        world
            .enqueue_weave(
                world.tick_index(),
                1,
                Weave {
                    origin: [16, 2, 16],
                    radius: 2,
                    density_delta: -40,
                    decay: Fixed64::from_int(1),
                },
            )
            .unwrap();
        world.tick();
        let bytes = world.persist_bytes();
        let live = world.state_hash();
        let mut restored = DestructionWorld::restore(&bytes).unwrap();
        assert_eq!(restored.state_hash(), live);
        restored.reload_logged_brushes();
        assert_eq!(restored.state_hash(), live);
        assert_eq!(restored.persist_bytes(), bytes);
    }

    fn with_slot_brush(shape: u8, radius: u16, half: [u16; 3]) -> Vec<u8> {
        let mut world = DestructionWorld::new(1, 0);
        world
            .apply_brush_now(Brush {
                shape: BrushShape::Sphere,
                op: BrushOp::Subtract,
                origin: [40_001, 40_002, 40_003],
                radius: 1,
                half_extents: [1, 1, 1],
                strength: 1,
            })
            .unwrap();
        let mut bytes = world.persist_bytes();
        let magic = bytes
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state");
        let mut needle = Vec::with_capacity(12);
        for value in [40_001i32, 40_002, 40_003] {
            needle.extend_from_slice(&value.to_le_bytes());
        }
        let mut at = None;
        let mut search = magic;
        while let Some(found) = bytes[search..]
            .windows(needle.len())
            .position(|window| window == needle)
        {
            let abs = search + found;
            if abs >= 2 && bytes[abs - 2] == 1 && bytes[abs - 1] == 1 {
                at = Some(abs);
            }
            search = abs + 1;
        }
        let brush = at.expect("slot brush") - 2;
        bytes[brush] = shape;
        bytes[brush + 1] = 1;
        bytes[brush + 14..brush + 16].copy_from_slice(&radius.to_le_bytes());
        for (index, value) in half.iter().enumerate() {
            let start = brush + 16 + index * 2;
            bytes[start..start + 2].copy_from_slice(&value.to_le_bytes());
        }
        bytes
    }

    #[test]
    fn snapshot_rejects_a_capsule_past_its_swept_extent() {
        let swept = |radius: u16, half: [u16; 3]| {
            let radius = u32::from(radius);
            let axis = |half: u16| {
                u32::from(half)
                    .saturating_add(radius)
                    .saturating_mul(2)
                    .saturating_add(1)
            };
            axis(half[0])
                .saturating_mul(axis(half[1]))
                .saturating_mul(axis(half[2]))
        };
        let accepted_half = [15u16, 0, 0];
        let rejected_half = [227u16, 0, 0];
        assert_eq!(swept(1, [226, 0, 0]), 4095);
        assert_eq!(swept(1, rejected_half), 4113);
        assert!(swept(1, [30, 30, 30]) > budget::MAX_BRUSH_CELLS);
        let accepted = with_slot_brush(3, 1, accepted_half);
        let mut restored = DestructionWorld::restore(&accepted).unwrap();
        assert_eq!(restored.state_hash().len(), 32);
        assert_eq!(
            restore_err(&with_slot_brush(3, 1, [226, 0, 0])),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_slot_brush(3, 1, rejected_half)),
            CommandError::BadSnapshot
        );
        assert_eq!(
            restore_err(&with_slot_brush(3, 1, [30, 30, 30])),
            CommandError::BadSnapshot
        );
    }

    #[test]
    fn snapshot_rejects_duplicate_debris_and_occupied_max_id() {
        let bytes = DestructionWorld::new(1, 0).persist_bytes();
        let (_, node_at) = state_at(&bytes);
        let debris = node_at + 8;
        let slot = 126usize;
        let mut duplicate = bytes.clone();
        duplicate[debris..debris + 8].copy_from_slice(&5u64.to_le_bytes());
        for index in 0..2 {
            let at = debris + 8 + index * slot;
            duplicate[at] = 1;
            duplicate[at + 1..at + 9].copy_from_slice(&4u64.to_le_bytes());
        }
        assert_eq!(restore_err(&duplicate), CommandError::BadSnapshot);
        let mut tied = bytes.clone();
        tied[debris..debris + 8].copy_from_slice(&u64::MAX.to_le_bytes());
        tied[debris + 8] = 1;
        tied[debris + 9..debris + 17].copy_from_slice(&u64::MAX.to_le_bytes());
        assert_eq!(restore_err(&tied), CommandError::BadSnapshot);
        let mut maxed = bytes;
        maxed[debris..debris + 8].copy_from_slice(&u64::MAX.to_le_bytes());
        let restored = DestructionWorld::restore(&maxed).unwrap();
        assert_eq!(restored.persist_bytes(), maxed);
    }

    #[test]
    fn exhausted_counters_round_trip_the_last_assignment() {
        let bytes = DestructionWorld::new(1, 0).persist_bytes();
        let (_, node_at) = state_at(&bytes);
        let debris_at = node_at + 8;
        let mut low = bytes.clone();
        low[debris_at..debris_at + 8].copy_from_slice(&(u64::MAX - 1).to_le_bytes());
        let mut world = DestructionWorld::restore(&low).unwrap();
        let node = SupportNode {
            id: 7,
            structure: 0,
            mass: Fixed64::ZERO,
            pos: [Fixed64::ZERO; 3],
            half: [Fixed64::from_int(1); 3],
            flags: PieceFlags::empty(),
            island: 0,
        };
        world.debris.spawn(&node, 0);
        assert_eq!(world.debris.occupied_count(), 1);
        assert_eq!(world.debris.slots()[0].id, u64::MAX - 1);
        let saved = world.persist_bytes();
        assert_eq!(
            u64::from_le_bytes(saved[debris_at..debris_at + 8].try_into().unwrap()),
            u64::MAX
        );
        let mut back = DestructionWorld::restore(&saved).unwrap();
        assert_eq!(back.persist_bytes(), saved);
        let again = back.persist_bytes();
        back.debris.spawn(&SupportNode { id: 8, ..node }, 1);
        assert_eq!(back.debris.occupied_count(), 1);
        assert_eq!(back.persist_bytes(), again);

        let graph = with_graph(&bytes, u64::MAX - 1, u64::MAX - 1, &[1], &[]);
        let mut world = DestructionWorld::restore(&graph).unwrap();
        assert_eq!(
            world.graph.add_node(
                1,
                Fixed64::ZERO,
                [Fixed64::ZERO; 3],
                [Fixed64::from_int(1); 3],
                PieceFlags::empty(),
            ),
            Ok(u64::MAX - 1)
        );
        assert_eq!(
            world
                .graph
                .add_bond(1, u64::MAX - 1, Fixed64::from_int(1), Fixed64::from_int(1),),
            Ok(u64::MAX - 1)
        );
        let saved = world.persist_bytes();
        let mut back = DestructionWorld::restore(&saved).unwrap();
        assert_eq!(back.persist_bytes(), saved);
        let again = back.persist_bytes();
        assert_eq!(
            back.graph.add_node(
                1,
                Fixed64::ZERO,
                [Fixed64::ZERO; 3],
                [Fixed64::from_int(1); 3],
                PieceFlags::empty(),
            ),
            Err(CommandError::CounterExhausted)
        );
        assert_eq!(
            back.graph
                .add_bond(1, 1, Fixed64::from_int(1), Fixed64::from_int(1)),
            Err(CommandError::CounterExhausted)
        );
        assert_eq!(back.persist_bytes(), again);
    }

    #[test]
    fn full_log_closes_late_join_before_an_exhausted_seq() {
        let mut queued = DestructionWorld::new(1, 0);
        let mut brushed = DestructionWorld::new(1, 0);
        for seq in 0..crate::budget::MAX_LOG_COMMANDS {
            let cmd = anchor_seq(seq as u32);
            queued.pending.push(DestructionCommand { tick: 1, ..cmd });
            brushed.pending.push(DestructionCommand { tick: 1, ..cmd });
        }
        queued.next_seq = u32::MAX;
        brushed.next_seq = u32::MAX;
        let queued_saved = queued.persist_bytes();
        let brushed_saved = brushed.persist_bytes();
        assert_eq!(
            queued.enqueue(anchor_seq(0)).unwrap_err(),
            CommandError::LogFull
        );
        assert!(queued.late_join_closed());
        assert_eq!(queued.next_seq, u32::MAX);
        assert_eq!(queued.pending.len(), crate::budget::MAX_LOG_COMMANDS);
        assert_eq!(
            brushed
                .apply_brush_now(shape_at(BrushShape::Sphere, [16, 0, 16], 1, [0, 0, 0]))
                .unwrap_err(),
            CommandError::LogFull
        );
        assert!(!brushed.late_join_closed());
        assert_eq!(brushed.command_error(), None);
        assert_eq!(brushed.tick_index(), 0);
        assert_eq!(brushed.next_seq, u32::MAX);
        assert_eq!(brushed.persist_bytes(), brushed_saved);
        assert_ne!(queued.persist_bytes(), queued_saved);
    }

    #[test]
    fn a_bond_on_an_empty_world_reloads() {
        let mut world = DestructionWorld::new(1, 0);
        world
            .enqueue(spawn_bond(0, 1, 2, Fixed64::ZERO, Fixed64::ZERO))
            .unwrap();
        world.tick();
        assert!(world.graph().bonds.is_empty());
        assert!(world
            .log
            .iter()
            .all(|cmd| !matches!(cmd.kind, CommandKind::SpawnBond(_))));
        let bytes = world.persist_bytes();
        let mut back = DestructionWorld::restore(&bytes).unwrap();
        assert_eq!(back.state_hash(), world.state_hash());
        assert_eq!(back.persist_bytes(), bytes);
    }

    #[test]
    fn an_exhausted_spawn_is_not_logged() {
        let bytes = DestructionWorld::new(1, 0).persist_bytes();
        let saved = with_graph(&bytes, u64::MAX, u64::MAX, &[], &[]);
        let mut world = DestructionWorld::restore(&saved).unwrap();
        world
            .enqueue(spawn_node(
                0,
                1,
                Fixed64::ZERO,
                [Fixed64::ZERO; 3],
                [Fixed64::ZERO; 3],
                0,
            ))
            .unwrap();
        world
            .enqueue(spawn_bond(0, 1, 1, Fixed64::ZERO, Fixed64::ZERO))
            .unwrap();
        world.tick();
        assert!(world.graph().nodes.is_empty());
        assert!(world.graph().bonds.is_empty());
        assert!(world.log.is_empty());
        let stored = world.persist_bytes();
        let mut back = DestructionWorld::restore(&stored).unwrap();
        assert_eq!(back.state_hash(), world.state_hash());
        assert!(back.graph().nodes.is_empty());
    }

    #[test]
    fn weave_radius_follows_the_brush_cell_cap() {
        let cells = |radius: u16| {
            let d = u32::from(radius).saturating_mul(2).saturating_add(1);
            d.saturating_mul(d).saturating_mul(d)
        };
        assert_eq!(cells(7), 3375);
        assert!(cells(7) <= MAX_BRUSH_CELLS);
        assert_eq!(cells(8), 4913);
        assert!(cells(8) > MAX_BRUSH_CELLS);

        let origin = [4i32, 2, 4];
        let mut live = DestructionWorld::new(1, 0);
        live.enqueue_weave(
            0,
            1,
            Weave {
                origin,
                radius: 7,
                density_delta: 1,
                decay: Fixed64::ZERO,
            },
        )
        .unwrap();
        live.tick();
        let bytes = live.persist_bytes();
        live.tick();

        let mut from_state = DestructionWorld::restore(&bytes).unwrap();
        from_state.tick();
        assert_eq!(from_state.state_hash(), live.state_hash());

        let magic = bytes
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state");
        let mut from_log = DestructionWorld::restore(&bytes[..magic]).unwrap();
        from_log.tick();
        assert_eq!(from_log.state_hash(), live.state_hash());

        let mut needle = Vec::with_capacity(12);
        for value in origin {
            needle.extend_from_slice(&value.to_le_bytes());
        }
        let mut over = bytes;
        let at = over[..magic]
            .windows(needle.len())
            .position(|window| window == needle.as_slice())
            .expect("weave origin");
        assert_eq!(
            u16::from_le_bytes(over[at + 12..at + 14].try_into().unwrap()),
            7
        );
        over[at + 12..at + 14].copy_from_slice(&8u16.to_le_bytes());
        assert_eq!(restore_err(&over), CommandError::BrushTooLarge);
        let legacy_end = over
            .windows(STATE_MAGIC.len())
            .position(|window| window == STATE_MAGIC)
            .expect("state");
        assert_eq!(
            restore_err(&over[..legacy_end]),
            CommandError::BrushTooLarge
        );
    }
}
