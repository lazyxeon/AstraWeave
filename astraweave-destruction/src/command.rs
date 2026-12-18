//! Ordered destruction commands. The log is the replay, save, and network payload.

use astraweave_math::Fixed64;
use serde::{Deserialize, Serialize};

use crate::budget::{MAX_BRUSH_CELLS, MAX_CHUNKS_PER_AXIS};
use crate::octree::CHUNK_EXTENT;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct DestructionCommand {
    pub tick: u64,
    pub seq: u32,
    pub entity_id: u64,
    pub kind: CommandKind,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum CommandKind {
    Impact(Impact),
    Explosion(Explosion),
    Brush(Brush),
    Detach(Detach),
    Anchor(Anchor),
    /// Authored chunk. Replayed from the log so a structure can be restored.
    SpawnNode(SpawnNode),
    SpawnBond(SpawnBond),
    /// Weaving modifier: density shift plus structural decay inside a radius.
    Weave(Weave),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Impact {
    pub point: [Fixed64; 3],
    pub impulse: Fixed64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Explosion {
    pub center: [Fixed64; 3],
    pub radius: Fixed64,
    pub impulse: Fixed64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum BrushShape {
    Sphere,
    Box,
    Capsule,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum BrushOp {
    Subtract,
    Add,
    Smooth,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Brush {
    pub shape: BrushShape,
    pub op: BrushOp,
    pub origin: [i32; 3],
    pub radius: u16,
    pub half_extents: [u16; 3],
    pub strength: i16,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Detach {
    pub bond_id: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Anchor {
    pub node_id: u64,
    pub anchored: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SpawnNode {
    pub structure: u64,
    pub mass: Fixed64,
    pub pos: [Fixed64; 3],
    pub half: [Fixed64; 3],
    pub flags: u32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SpawnBond {
    pub a: u64,
    pub b: u64,
    pub strength: Fixed64,
    pub area: Fixed64,
}

/// Programmable world modifier. Density is an integer step. Decay is bond damage.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Weave {
    pub origin: [i32; 3],
    pub radius: u16,
    pub density_delta: i8,
    pub decay: Fixed64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CommandError {
    ZeroExtent,
    BrushTooLarge,
    LogFull,
    /// A log with no state section asks for more replay ticks than
    /// [`crate::budget::MAX_REPLAY_TICKS`].
    TickTooLarge,
    /// The saved state does not fit the world, or it does not match the header.
    BadSnapshot,
    /// The next node, bond, or command seq does not fit.
    CounterExhausted,
    /// A chunk the brush writes has no slot.
    NoChunkSlot,
}

pub(crate) fn take_bytes(bytes: &[u8], len: usize) -> Result<(&[u8], &[u8]), CommandError> {
    if bytes.len() < len {
        return Err(CommandError::BadSnapshot);
    }
    Ok(bytes.split_at(len))
}

pub(crate) fn take_u64(bytes: &[u8]) -> Result<(u64, &[u8]), CommandError> {
    let (head, rest) = take_bytes(bytes, 8)?;
    let mut buf = [0u8; 8];
    buf.copy_from_slice(head);
    Ok((u64::from_le_bytes(buf), rest))
}

pub(crate) fn take_u32(bytes: &[u8]) -> Result<(u32, &[u8]), CommandError> {
    let (head, rest) = take_bytes(bytes, 4)?;
    let mut buf = [0u8; 4];
    buf.copy_from_slice(head);
    Ok((u32::from_le_bytes(buf), rest))
}

pub(crate) fn take_u16(bytes: &[u8]) -> Result<(u16, &[u8]), CommandError> {
    let (head, rest) = take_bytes(bytes, 2)?;
    let mut buf = [0u8; 2];
    buf.copy_from_slice(head);
    Ok((u16::from_le_bytes(buf), rest))
}

pub(crate) fn take_u8(bytes: &[u8]) -> Result<(u8, &[u8]), CommandError> {
    let (head, rest) = take_bytes(bytes, 1)?;
    Ok((head[0], rest))
}

pub(crate) fn take_i64(bytes: &[u8]) -> Result<(i64, &[u8]), CommandError> {
    let (head, rest) = take_bytes(bytes, 8)?;
    let mut buf = [0u8; 8];
    buf.copy_from_slice(head);
    Ok((i64::from_le_bytes(buf), rest))
}

pub(crate) fn take_i32(bytes: &[u8]) -> Result<(i32, &[u8]), CommandError> {
    let (head, rest) = take_bytes(bytes, 4)?;
    let mut buf = [0u8; 4];
    buf.copy_from_slice(head);
    Ok((i32::from_le_bytes(buf), rest))
}

pub(crate) fn take_i16(bytes: &[u8]) -> Result<(i16, &[u8]), CommandError> {
    let (head, rest) = take_bytes(bytes, 2)?;
    let mut buf = [0u8; 2];
    buf.copy_from_slice(head);
    Ok((i16::from_le_bytes(buf), rest))
}

pub(crate) fn take_i8(bytes: &[u8]) -> Result<(i8, &[u8]), CommandError> {
    let (head, rest) = take_bytes(bytes, 1)?;
    Ok((i8::from_le_bytes([head[0]]), rest))
}

pub fn validate(cmd: &DestructionCommand) -> Result<(), CommandError> {
    match cmd.kind {
        CommandKind::Brush(brush) => validate_brush(brush),
        CommandKind::Explosion(explosion) if explosion.radius.raw() <= 0 => {
            Err(CommandError::ZeroExtent)
        }
        CommandKind::Weave(weave) => validate_weave(weave),
        _ => Ok(()),
    }
}

pub(crate) fn radius_cells(radius: u16) -> u32 {
    let d = u32::from(radius).saturating_mul(2).saturating_add(1);
    d.saturating_mul(d).saturating_mul(d)
}

fn fits_extent(origin: i32, extent: i32) -> bool {
    origin.checked_add(extent).is_some() && origin.checked_sub(extent).is_some()
}

/// Extent walked on each axis: sphere radius, box half extents, capsule swept.
pub(crate) fn walk_extents(brush: Brush) -> Option<[i32; 3]> {
    match brush.shape {
        BrushShape::Sphere => {
            let radius = i32::from(brush.radius);
            Some([radius, radius, radius])
        }
        BrushShape::Box => Some([
            i32::from(brush.half_extents[0]),
            i32::from(brush.half_extents[1]),
            i32::from(brush.half_extents[2]),
        ]),
        BrushShape::Capsule => {
            let radius = i32::from(brush.radius);
            let axis = |half: u16| i32::from(half).checked_add(radius);
            Some([
                axis(brush.half_extents[0])?,
                axis(brush.half_extents[1])?,
                axis(brush.half_extents[2])?,
            ])
        }
    }
}

/// Inclusive XZ cell footprint. Sphere uses `radius`, box uses `half_extents`,
/// capsule uses half plus radius. `None` when an endpoint does not fit in `i32`.
pub fn xz_footprint(brush: Brush) -> Option<(i32, i32, i32, i32)> {
    let extents = walk_extents(brush)?;
    if !fits_extent(brush.origin[1], extents[1]) {
        return None;
    }
    Some((
        brush.origin[0].checked_sub(extents[0])?,
        brush.origin[0].checked_add(extents[0])?,
        brush.origin[2].checked_sub(extents[2])?,
        brush.origin[2].checked_add(extents[2])?,
    ))
}

/// Geometry-notice extent on each axis: `max(radius, half_extents[axis])`.
pub(crate) fn notice_extents(brush: Brush) -> [i32; 3] {
    let radius = i32::from(brush.radius);
    [
        radius.max(i32::from(brush.half_extents[0])),
        radius.max(i32::from(brush.half_extents[1])),
        radius.max(i32::from(brush.half_extents[2])),
    ]
}

/// Inclusive XZ cell footprint of a weave. The radius is the sphere footprint.
pub fn weave_xz_footprint(weave: Weave) -> Option<(i32, i32, i32, i32)> {
    xz_footprint(Brush {
        shape: BrushShape::Sphere,
        op: BrushOp::Subtract,
        origin: weave.origin,
        radius: weave.radius,
        half_extents: [0, 0, 0],
        strength: 1,
    })
}

/// How many chunks `[min, max]` covers. `None` when the chunk indices do not fit.
pub fn chunks_on_axis(min: i32, max: i32) -> Option<i32> {
    let lo = min.div_euclid(CHUNK_EXTENT);
    let hi = max.div_euclid(CHUNK_EXTENT);
    hi.checked_sub(lo)?.checked_add(1)
}

/// True when each axis covers at most [`MAX_CHUNKS_PER_AXIS`] chunks.
pub fn footprint_fits_slots(min_x: i32, max_x: i32, min_z: i32, max_z: i32) -> bool {
    matches!(
        (chunks_on_axis(min_x, max_x), chunks_on_axis(min_z, max_z)),
        (Some(x), Some(z)) if (1..=MAX_CHUNKS_PER_AXIS as i32).contains(&x)
            && (1..=MAX_CHUNKS_PER_AXIS as i32).contains(&z)
    )
}

fn validate_weave(weave: Weave) -> Result<(), CommandError> {
    if weave.radius == 0 {
        return Err(CommandError::ZeroExtent);
    }
    if radius_cells(weave.radius) > MAX_BRUSH_CELLS {
        return Err(CommandError::BrushTooLarge);
    }
    let Some((min_x, max_x, min_z, max_z)) = weave_xz_footprint(weave) else {
        return Err(CommandError::BrushTooLarge);
    };
    if !footprint_fits_slots(min_x, max_x, min_z, max_z) {
        return Err(CommandError::BrushTooLarge);
    }
    Ok(())
}

pub(crate) fn validate_brush(brush: Brush) -> Result<(), CommandError> {
    let cells = match brush.shape {
        BrushShape::Sphere => radius_cells(brush.radius),
        BrushShape::Capsule => {
            let radius = u32::from(brush.radius);
            let axis = |half: u16| {
                u32::from(half)
                    .saturating_add(radius)
                    .saturating_mul(2)
                    .saturating_add(1)
            };
            axis(brush.half_extents[0])
                .saturating_mul(axis(brush.half_extents[1]))
                .saturating_mul(axis(brush.half_extents[2]))
        }
        BrushShape::Box => {
            let x = u32::from(brush.half_extents[0])
                .saturating_mul(2)
                .saturating_add(1);
            let y = u32::from(brush.half_extents[1])
                .saturating_mul(2)
                .saturating_add(1);
            let z = u32::from(brush.half_extents[2])
                .saturating_mul(2)
                .saturating_add(1);
            x.saturating_mul(y).saturating_mul(z)
        }
    };
    if cells == 0
        || (brush.radius == 0 && matches!(brush.shape, BrushShape::Sphere | BrushShape::Capsule))
    {
        return Err(CommandError::ZeroExtent);
    }
    if cells > MAX_BRUSH_CELLS {
        return Err(CommandError::BrushTooLarge);
    }
    let Some((min_x, max_x, min_z, max_z)) = xz_footprint(brush) else {
        return Err(CommandError::BrushTooLarge);
    };
    if !footprint_fits_slots(min_x, max_x, min_z, max_z) {
        return Err(CommandError::BrushTooLarge);
    }
    for (origin, extent) in brush.origin.into_iter().zip(notice_extents(brush)) {
        if !fits_extent(origin, extent) {
            return Err(CommandError::BrushTooLarge);
        }
    }
    Ok(())
}

pub fn command_ord(cmd: &DestructionCommand) -> (u64, u32, u64) {
    (cmd.tick, cmd.seq, cmd.entity_id)
}

pub fn push_command(out: &mut Vec<u8>, cmd: &DestructionCommand) {
    out.extend_from_slice(&cmd.tick.to_le_bytes());
    out.extend_from_slice(&cmd.seq.to_le_bytes());
    out.extend_from_slice(&cmd.entity_id.to_le_bytes());
    match cmd.kind {
        CommandKind::Impact(impact) => {
            out.push(1);
            push_fixed3(out, impact.point);
            push_fixed(out, impact.impulse);
        }
        CommandKind::Explosion(explosion) => {
            out.push(2);
            push_fixed3(out, explosion.center);
            push_fixed(out, explosion.radius);
            push_fixed(out, explosion.impulse);
        }
        CommandKind::Brush(brush) => {
            out.push(3);
            out.push(match brush.shape {
                BrushShape::Sphere => 1,
                BrushShape::Box => 2,
                BrushShape::Capsule => 3,
            });
            out.push(match brush.op {
                BrushOp::Subtract => 1,
                BrushOp::Add => 2,
                BrushOp::Smooth => 3,
            });
            for value in brush.origin {
                out.extend_from_slice(&value.to_le_bytes());
            }
            out.extend_from_slice(&brush.radius.to_le_bytes());
            for value in brush.half_extents {
                out.extend_from_slice(&value.to_le_bytes());
            }
            out.extend_from_slice(&brush.strength.to_le_bytes());
        }
        CommandKind::Detach(detach) => {
            out.push(4);
            out.extend_from_slice(&detach.bond_id.to_le_bytes());
        }
        CommandKind::Anchor(anchor) => {
            out.push(5);
            out.extend_from_slice(&anchor.node_id.to_le_bytes());
            out.push(u8::from(anchor.anchored));
        }
        CommandKind::SpawnNode(node) => {
            out.push(6);
            out.extend_from_slice(&node.structure.to_le_bytes());
            push_fixed(out, node.mass);
            push_fixed3(out, node.pos);
            push_fixed3(out, node.half);
            out.extend_from_slice(&node.flags.to_le_bytes());
        }
        CommandKind::SpawnBond(bond) => {
            out.push(7);
            out.extend_from_slice(&bond.a.to_le_bytes());
            out.extend_from_slice(&bond.b.to_le_bytes());
            push_fixed(out, bond.strength);
            push_fixed(out, bond.area);
        }
        CommandKind::Weave(weave) => {
            out.push(8);
            for value in weave.origin {
                out.extend_from_slice(&value.to_le_bytes());
            }
            out.extend_from_slice(&weave.radius.to_le_bytes());
            out.extend_from_slice(&weave.density_delta.to_le_bytes());
            push_fixed(out, weave.decay);
        }
    }
}

fn push_fixed(out: &mut Vec<u8>, value: Fixed64) {
    out.extend_from_slice(&value.raw().to_le_bytes());
}

fn push_fixed3(out: &mut Vec<u8>, value: [Fixed64; 3]) {
    for axis in value {
        push_fixed(out, axis);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn impact(seq: u32, entity: u64) -> DestructionCommand {
        DestructionCommand {
            tick: 1,
            seq,
            entity_id: entity,
            kind: CommandKind::Impact(Impact {
                point: [Fixed64::ZERO; 3],
                impulse: Fixed64::from_int(1),
            }),
        }
    }

    #[test]
    fn sort_is_tick_then_seq_then_entity() {
        let mut cmds = vec![impact(2, 1), impact(1, 9), impact(1, 2)];
        cmds[0].tick = 2;
        cmds.sort_by_key(command_ord);
        assert_eq!(
            cmds.iter()
                .map(|c| (c.tick, c.seq, c.entity_id))
                .collect::<Vec<_>>(),
            vec![(1, 1, 2), (1, 1, 9), (2, 2, 1)]
        );
    }

    #[test]
    fn zero_radius_brush_is_rejected() {
        let cmd = DestructionCommand {
            tick: 0,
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
        };
        assert_eq!(validate(&cmd), Err(CommandError::ZeroExtent));
    }
}
