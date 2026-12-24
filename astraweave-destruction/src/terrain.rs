//! Integer terrain edits on a fixed slab, plus a sparse voxel DAG.
//!
//! The base column is flat until PR #215 lands (issue #249). Brush replay
//! does not allocate: edits sit in fixed arrays. The DAG is rebuilt from
//! those arrays when the chunk deforms.

use crate::budget::{MAX_BRUSH_CELLS, MAX_TOUCHED_CHUNKS};
use crate::column_base::ColumnFns;
use crate::command::{
    footprint_fits_slots, radius_cells, take_i16, take_i32, take_i8, take_u16, take_u8,
    validate_brush, xz_footprint, Brush, BrushOp, BrushShape, CommandError,
};
use crate::octree::{VoxelDag, CHUNK_EXTENT};

pub const CHUNK: i32 = CHUNK_EXTENT;

const MAX_CHUNKS: usize = 4;
const MAX_BRUSHES: usize = 16;
const MAX_HEIGHT: usize = 256;
const MAX_DENSITY: usize = 1024;

pub trait TerrainBase {
    fn column_top(&self, x: i32, z: i32) -> i32;
    fn column_material(&self, x: i32, y: i32, z: i32) -> u16;
}

/// Stand-in for #215's integer columns. Every column has the same top.
#[derive(Clone, Copy, Debug)]
pub struct FlatColumnBase {
    pub top: i32,
}

impl TerrainBase for FlatColumnBase {
    fn column_top(&self, _x: i32, _z: i32) -> i32 {
        self.top
    }

    fn column_material(&self, y: i32, _x: i32, _z: i32) -> u16 {
        if y <= self.top {
            1
        } else {
            0
        }
    }
}

#[derive(Clone, Copy)]
struct HeightCell {
    x: i32,
    z: i32,
    delta: i32,
}

#[derive(Clone, Copy)]
struct DensityCell {
    x: i32,
    y: i32,
    z: i32,
    density: i8,
}

struct Occupancy {
    height: [HeightCell; MAX_HEIGHT],
    height_len: u16,
    density: [DensityCell; MAX_DENSITY],
    density_len: u16,
}

impl Occupancy {
    fn empty() -> Self {
        Self {
            height: [HeightCell {
                x: 0,
                z: 0,
                delta: 0,
            }; MAX_HEIGHT],
            height_len: 0,
            density: [DensityCell {
                x: 0,
                y: 0,
                z: 0,
                density: 0,
            }; MAX_DENSITY],
            density_len: 0,
        }
    }

    fn height_delta(&self, x: i32, z: i32) -> i32 {
        for index in 0..self.height_len as usize {
            let cell = self.height[index];
            if cell.x == x && cell.z == z {
                return cell.delta;
            }
        }
        0
    }

    fn add_height(&mut self, x: i32, z: i32, step: i32, subtract: bool) {
        let mut at = self.height_len as usize;
        for index in 0..self.height_len as usize {
            let cell = self.height[index];
            if cell.x == x && cell.z == z {
                if subtract {
                    self.height[index].delta = cell.delta.saturating_sub(step);
                } else {
                    self.height[index].delta = cell.delta.saturating_add(step);
                }
                return;
            }
            if (x, z) < (cell.x, cell.z) {
                at = index;
                break;
            }
        }
        if self.height_len as usize >= MAX_HEIGHT {
            return;
        }
        let len = self.height_len as usize;
        for index in (at..len).rev() {
            self.height[index + 1] = self.height[index];
        }
        let delta = if subtract {
            step.saturating_neg()
        } else {
            step
        };
        self.height[at] = HeightCell { x, z, delta };
        self.height_len += 1;
    }

    fn density_at(&self, x: i32, y: i32, z: i32) -> Option<i8> {
        for index in 0..self.density_len as usize {
            let cell = self.density[index];
            if cell.x == x && cell.y == y && cell.z == z {
                return Some(cell.density);
            }
        }
        None
    }

    fn set_density(&mut self, x: i32, y: i32, z: i32, value: i8) {
        let mut at = self.density_len as usize;
        for index in 0..self.density_len as usize {
            let cell = self.density[index];
            if cell.x == x && cell.y == y && cell.z == z {
                self.density[index].density = value;
                return;
            }
            if (x, y, z) < (cell.x, cell.y, cell.z) {
                at = index;
                break;
            }
        }
        if self.density_len as usize >= MAX_DENSITY {
            return;
        }
        let len = self.density_len as usize;
        for index in (at..len).rev() {
            self.density[index + 1] = self.density[index];
        }
        self.density[at] = DensityCell {
            x,
            y,
            z,
            density: value,
        };
        self.density_len += 1;
    }
}

struct ChunkSlot {
    coord: (i32, i32),
    used: bool,
    loaded: bool,
    brushes: [Brush; MAX_BRUSHES],
    brush_len: u8,
    occ: Occupancy,
    dag: VoxelDag,
}

impl ChunkSlot {
    fn empty() -> Self {
        Self {
            coord: (0, 0),
            used: false,
            loaded: false,
            brushes: [Brush {
                shape: BrushShape::Sphere,
                op: BrushOp::Subtract,
                origin: [0, 0, 0],
                radius: 1,
                half_extents: [1, 1, 1],
                strength: 1,
            }; MAX_BRUSHES],
            brush_len: 0,
            occ: Occupancy::empty(),
            dag: VoxelDag::new(),
        }
    }
}

pub struct Terrain {
    base: FlatColumnBase,
    /// When set, `surface_y` regenerates the seed column instead of the flat top.
    columns: Option<ColumnFns>,
    slots: Box<[ChunkSlot; MAX_CHUNKS]>,
    remesh: [(i32, i32); 8],
    remesh_len: usize,
    chunk_loads: u32,
}

impl Terrain {
    pub fn new(top: i32) -> Self {
        Self {
            base: FlatColumnBase { top },
            columns: None,
            slots: Box::new([
                ChunkSlot::empty(),
                ChunkSlot::empty(),
                ChunkSlot::empty(),
                ChunkSlot::empty(),
            ]),
            remesh: [(0, 0); 8],
            remesh_len: 0,
            chunk_loads: 0,
        }
    }

    pub fn base_top(&self) -> i32 {
        self.base.top
    }

    /// Use the caller's integer columns. `None` keeps [`FlatColumnBase`].
    pub fn set_column_fns(&mut self, fns: ColumnFns) {
        self.columns = Some(fns);
    }

    pub fn load(&mut self, chunk: (i32, i32)) {
        let Some(index) = self.slot_for(chunk, &[]) else {
            return;
        };
        self.chunk_loads = self.chunk_loads.saturating_add(1);
        let base = self.base;
        let slot = &mut self.slots[index];
        slot.loaded = true;
        rebuild_slot(&base, slot);
    }

    pub(crate) fn chunk_loads(&self) -> u32 {
        self.chunk_loads
    }

    pub fn unload(&mut self, chunk: (i32, i32)) {
        if let Some(slot) = self.find_mut(chunk) {
            slot.loaded = false;
            slot.occ = Occupancy::empty();
            slot.dag = VoxelDag::new();
        }
    }

    pub fn is_loaded(&self, chunk: (i32, i32)) -> bool {
        self.find(chunk).is_some_and(|slot| slot.loaded)
    }

    pub fn apply_brush(&mut self, brush: Brush) {
        let mut chunks = [(0i32, 0i32); MAX_TOUCHED_CHUNKS];
        let count = touched_chunks(brush, &mut chunks);
        self.prepare_chunks(&chunks[..count]);
        for index in 0..count {
            let chunk = chunks[index];
            {
                let base = self.base;
                let Some(slot) = self.find_mut(chunk) else {
                    continue;
                };
                if (slot.brush_len as usize) < MAX_BRUSHES {
                    slot.brushes[slot.brush_len as usize] = brush;
                    slot.brush_len += 1;
                }
                if slot.loaded {
                    rebuild_slot(&base, slot);
                }
            }
            self.push_remesh(chunk);
        }
    }

    pub fn apply_density_delta(&mut self, origin: [i32; 3], radius: i32, delta: i8) {
        if radius <= 0 || radius > i32::from(u16::MAX) {
            return;
        }
        let brush = Brush {
            shape: BrushShape::Sphere,
            op: BrushOp::Subtract,
            origin,
            radius: radius as u16,
            half_extents: [0, 0, 0],
            strength: 1,
        };
        let mut chunks = [(0i32, 0i32); MAX_TOUCHED_CHUNKS];
        let count = touched_chunks(brush, &mut chunks);
        self.prepare_chunks(&chunks[..count]);
        for index in 0..count {
            let chunk = chunks[index];
            let base = self.base;
            let Some(slot) = self.find_mut(chunk) else {
                continue;
            };
            if slot.loaded {
                let r2 = i64::from(radius) * i64::from(radius);
                for dz in -radius..=radius {
                    for dy in -radius..=radius {
                        for dx in -radius..=radius {
                            let d2 = i64::from(dx) * i64::from(dx)
                                + i64::from(dy) * i64::from(dy)
                                + i64::from(dz) * i64::from(dz);
                            if d2 > r2 {
                                continue;
                            }
                            let Some(x) = origin[0].checked_add(dx) else {
                                continue;
                            };
                            let Some(y) = origin[1].checked_add(dy) else {
                                continue;
                            };
                            let Some(z) = origin[2].checked_add(dz) else {
                                continue;
                            };
                            let current = slot.occ.density_at(x, y, z).unwrap_or(0);
                            let next =
                                (i32::from(current) + i32::from(delta)).clamp(-128, 127) as i8;
                            slot.occ.set_density(x, y, z, next);
                        }
                    }
                }
                rebuild_dag(&base, slot);
            }
            self.push_remesh(chunk);
        }
    }

    pub fn take_remesh(&mut self, limit: usize) -> usize {
        let count = limit.min(self.remesh_len);
        self.remesh_len -= count;
        count
    }

    pub fn surface_y(&self, x: i32, z: i32) -> i32 {
        let chunk = chunk_of(x, z);
        let delta = self
            .find(chunk)
            .filter(|slot| slot.loaded)
            .map(|slot| slot.occ.height_delta(x, z))
            .unwrap_or(0);
        let top = match self.columns {
            Some(fns) => fns.top(x, z),
            None => self.base.column_top(x, z),
        };
        top.saturating_add(delta)
    }

    pub fn dag(&self, chunk: (i32, i32)) -> Option<&VoxelDag> {
        self.find(chunk)
            .filter(|slot| slot.loaded)
            .map(|slot| &slot.dag)
    }

    pub fn occupancy_bytes(&self, chunk: (i32, i32)) -> Vec<u8> {
        let Some(slot) = self.find(chunk).filter(|slot| slot.loaded) else {
            return Vec::new();
        };
        let mut out = Vec::new();
        write_occupancy(slot, &mut out);
        out
    }

    pub fn write_loaded(&self, out: &mut Vec<u8>) {
        for slot in self.slots.iter() {
            if slot.used && slot.loaded {
                write_occupancy(slot, out);
            }
        }
    }

    pub(crate) fn slot_marks(&self) -> [SlotMark; MAX_CHUNKS] {
        let mut marks = [SlotMark {
            used: false,
            coord: (0, 0),
            edited: false,
        }; MAX_CHUNKS];
        for (index, slot) in self.slots.iter().enumerate() {
            marks[index] = SlotMark {
                used: slot.used,
                coord: slot.coord,
                edited: column_edited(slot),
            };
        }
        marks
    }

    pub(crate) fn brush_has_slots(&self, brush: Brush) -> bool {
        let mut chunks = [(0i32, 0i32); MAX_TOUCHED_CHUNKS];
        let count = touched_chunks(brush, &mut chunks);
        let chunks = &chunks[..count];
        let need = chunks
            .iter()
            .filter(|chunk| {
                !self
                    .slots
                    .iter()
                    .any(|slot| slot.used && slot.coord == **chunk)
            })
            .count();
        if need == 0 {
            return true;
        }
        let free = self
            .slots
            .iter()
            .filter(|slot| !slot.used || (!chunks.contains(&slot.coord) && !column_edited(slot)))
            .count();
        free >= need
    }

    pub(crate) fn prepare_brush(&mut self, brush: Brush) {
        let mut chunks = [(0i32, 0i32); MAX_TOUCHED_CHUNKS];
        let count = touched_chunks(brush, &mut chunks);
        self.prepare_chunks(&chunks[..count]);
    }

    fn prepare_chunks(&mut self, chunks: &[(i32, i32)]) {
        for &chunk in chunks {
            if self.is_loaded(chunk) {
                continue;
            }
            let Some(index) = self.slot_for(chunk, chunks) else {
                continue;
            };
            self.chunk_loads = self.chunk_loads.saturating_add(1);
            let base = self.base;
            let slot = &mut self.slots[index];
            slot.loaded = true;
            rebuild_slot(&base, slot);
        }
    }

    fn slot_for(&mut self, chunk: (i32, i32), keep: &[(i32, i32)]) -> Option<usize> {
        if let Some(index) = self
            .slots
            .iter()
            .position(|slot| slot.used && slot.coord == chunk)
        {
            return Some(index);
        }
        let index = self.slots.iter().position(|slot| !slot.used).or_else(|| {
            self.slots
                .iter()
                .position(|slot| slot.used && !keep.contains(&slot.coord) && !column_edited(slot))
        })?;
        self.slots[index] = ChunkSlot::empty();
        self.slots[index].used = true;
        self.slots[index].coord = chunk;
        Some(index)
    }

    fn find(&self, chunk: (i32, i32)) -> Option<&ChunkSlot> {
        self.slots
            .iter()
            .find(|slot| slot.used && slot.coord == chunk)
    }

    fn find_mut(&mut self, chunk: (i32, i32)) -> Option<&mut ChunkSlot> {
        self.slots
            .iter_mut()
            .find(|slot| slot.used && slot.coord == chunk)
    }

    fn push_remesh(&mut self, chunk: (i32, i32)) {
        if self.remesh[..self.remesh_len].contains(&chunk) {
            return;
        }
        if self.remesh_len < self.remesh.len() {
            self.remesh[self.remesh_len] = chunk;
            self.remesh_len += 1;
        }
    }

    pub(crate) fn write_saved(&self, out: &mut Vec<u8>) {
        let used = self.slots.iter().filter(|slot| slot.used).count() as u8;
        out.push(used);
        for slot in self.slots.iter() {
            if !slot.used {
                continue;
            }
            out.extend_from_slice(&slot.coord.0.to_le_bytes());
            out.extend_from_slice(&slot.coord.1.to_le_bytes());
            out.push(u8::from(slot.loaded));
            out.push(slot.brush_len);
            for brush in slot.brushes.iter().take(slot.brush_len as usize) {
                write_brush(out, *brush);
            }
            out.extend_from_slice(&slot.occ.height_len.to_le_bytes());
            for cell in slot.occ.height.iter().take(slot.occ.height_len as usize) {
                out.extend_from_slice(&cell.x.to_le_bytes());
                out.extend_from_slice(&cell.z.to_le_bytes());
                out.extend_from_slice(&cell.delta.to_le_bytes());
            }
            out.extend_from_slice(&slot.occ.density_len.to_le_bytes());
            for cell in slot.occ.density.iter().take(slot.occ.density_len as usize) {
                out.extend_from_slice(&cell.x.to_le_bytes());
                out.extend_from_slice(&cell.y.to_le_bytes());
                out.extend_from_slice(&cell.z.to_le_bytes());
                out.extend_from_slice(&cell.density.to_le_bytes());
            }
        }
        out.push(self.remesh_len as u8);
        for index in 0..self.remesh_len {
            out.extend_from_slice(&self.remesh[index].0.to_le_bytes());
            out.extend_from_slice(&self.remesh[index].1.to_le_bytes());
        }
    }

    pub(crate) fn read_saved<'a>(&mut self, bytes: &'a [u8]) -> Result<&'a [u8], CommandError> {
        for slot in self.slots.iter_mut() {
            *slot = ChunkSlot::empty();
        }
        self.remesh_len = 0;
        self.chunk_loads = 0;
        let (used, mut bytes) = take_u8(bytes)?;
        if used as usize > MAX_CHUNKS {
            return Err(CommandError::BadSnapshot);
        }
        let mut seen = [(0i32, 0i32); MAX_CHUNKS];
        for (seen_len, index) in (0..used as usize).enumerate() {
            let (x, rest) = take_i32(bytes)?;
            let (z, rest) = take_i32(rest)?;
            if x.checked_mul(CHUNK).is_none() || z.checked_mul(CHUNK).is_none() {
                return Err(CommandError::BadSnapshot);
            }
            if seen[..seen_len].contains(&(x, z)) {
                return Err(CommandError::BadSnapshot);
            }
            seen[seen_len] = (x, z);
            let (loaded, rest) = take_u8(rest)?;
            let (brush_len, rest) = take_u8(rest)?;
            if brush_len as usize > MAX_BRUSHES {
                return Err(CommandError::BadSnapshot);
            }
            let mut brushes = [Brush {
                shape: BrushShape::Sphere,
                op: BrushOp::Subtract,
                origin: [0, 0, 0],
                radius: 1,
                half_extents: [1, 1, 1],
                strength: 1,
            }; MAX_BRUSHES];
            let mut rest = rest;
            for brush in brushes.iter_mut().take(brush_len as usize) {
                let (decoded, next) = read_brush(rest)?;
                *brush = decoded;
                rest = next;
            }
            let (height_len, rest) = take_u16(rest)?;
            if height_len as usize > MAX_HEIGHT {
                return Err(CommandError::BadSnapshot);
            }
            let mut height = [HeightCell {
                x: 0,
                z: 0,
                delta: 0,
            }; MAX_HEIGHT];
            let mut rest = rest;
            for cell in height.iter_mut().take(height_len as usize) {
                let (cx, next) = take_i32(rest)?;
                let (cz, next) = take_i32(next)?;
                let (delta, next) = take_i32(next)?;
                *cell = HeightCell {
                    x: cx,
                    z: cz,
                    delta,
                };
                rest = next;
            }
            let (density_len, rest) = take_u16(rest)?;
            if density_len as usize > MAX_DENSITY {
                return Err(CommandError::BadSnapshot);
            }
            let mut density = [DensityCell {
                x: 0,
                y: 0,
                z: 0,
                density: 0,
            }; MAX_DENSITY];
            let mut rest = rest;
            for cell in density.iter_mut().take(density_len as usize) {
                let (cx, next) = take_i32(rest)?;
                let (cy, next) = take_i32(next)?;
                let (cz, next) = take_i32(next)?;
                let (value, next) = take_i8(next)?;
                *cell = DensityCell {
                    x: cx,
                    y: cy,
                    z: cz,
                    density: value,
                };
                rest = next;
            }
            let slot = &mut self.slots[index];
            slot.coord = (x, z);
            slot.used = true;
            slot.loaded = loaded != 0;
            slot.brushes = brushes;
            slot.brush_len = brush_len;
            slot.occ.height = height;
            slot.occ.height_len = height_len;
            slot.occ.density = density;
            slot.occ.density_len = density_len;
            bytes = rest;
        }
        for index in 0..used as usize {
            if self.slots[index].loaded {
                rebuild_dag(&self.base, &mut self.slots[index]);
            }
        }
        let (remesh_len, mut bytes) = take_u8(bytes)?;
        if remesh_len as usize > self.remesh.len() {
            return Err(CommandError::BadSnapshot);
        }
        self.remesh_len = remesh_len as usize;
        for index in 0..self.remesh_len {
            let (x, rest) = take_i32(bytes)?;
            let (z, rest) = take_i32(rest)?;
            self.remesh[index] = (x, z);
            bytes = rest;
        }
        Ok(bytes)
    }
}

fn write_brush(out: &mut Vec<u8>, brush: Brush) {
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

fn read_brush(bytes: &[u8]) -> Result<(Brush, &[u8]), CommandError> {
    let (shape, bytes) = take_u8(bytes)?;
    let (op, bytes) = take_u8(bytes)?;
    let (x, bytes) = take_i32(bytes)?;
    let (y, bytes) = take_i32(bytes)?;
    let (z, bytes) = take_i32(bytes)?;
    let (radius, bytes) = take_u16(bytes)?;
    let (hx, bytes) = take_u16(bytes)?;
    let (hy, bytes) = take_u16(bytes)?;
    let (hz, bytes) = take_u16(bytes)?;
    let (strength, bytes) = take_i16(bytes)?;
    let brush = Brush {
        shape: match shape {
            1 => BrushShape::Sphere,
            2 => BrushShape::Box,
            3 => BrushShape::Capsule,
            _ => return Err(CommandError::BadSnapshot),
        },
        op: match op {
            1 => BrushOp::Subtract,
            2 => BrushOp::Add,
            3 => BrushOp::Smooth,
            _ => return Err(CommandError::BadSnapshot),
        },
        origin: [x, y, z],
        radius,
        half_extents: [hx, hy, hz],
        strength,
    };
    validate_brush(brush).map_err(|_| CommandError::BadSnapshot)?;
    Ok((brush, bytes))
}

fn write_occupancy(slot: &ChunkSlot, out: &mut Vec<u8>) {
    out.extend_from_slice(&slot.coord.0.to_le_bytes());
    out.extend_from_slice(&slot.coord.1.to_le_bytes());
    for index in 0..slot.occ.height_len as usize {
        let cell = slot.occ.height[index];
        out.extend_from_slice(&cell.x.to_le_bytes());
        out.extend_from_slice(&cell.z.to_le_bytes());
        out.extend_from_slice(&cell.delta.to_le_bytes());
    }
    for index in 0..slot.occ.density_len as usize {
        let cell = slot.occ.density[index];
        out.extend_from_slice(&cell.x.to_le_bytes());
        out.extend_from_slice(&cell.y.to_le_bytes());
        out.extend_from_slice(&cell.z.to_le_bytes());
        out.extend_from_slice(&cell.density.to_le_bytes());
    }
}

fn rebuild_slot(base: &FlatColumnBase, slot: &mut ChunkSlot) {
    slot.occ = Occupancy::empty();
    let len = slot.brush_len as usize;
    for index in 0..len {
        let brush = slot.brushes[index];
        apply_one(base, &mut slot.occ, brush);
    }
    rebuild_dag(base, slot);
}

fn chunk_origin(coord: (i32, i32)) -> Option<[i32; 3]> {
    let x = coord.0.checked_mul(CHUNK)?;
    let z = coord.1.checked_mul(CHUNK)?;
    Some([x, 0, z])
}

fn rebuild_dag(base: &FlatColumnBase, slot: &mut ChunkSlot) {
    let Some(origin) = chunk_origin(slot.coord) else {
        return;
    };
    let occ_height = slot.occ.height_len;
    let occ_density = slot.occ.density_len;
    // Split borrows: sample through indices copied into the dag callback via raw reads.
    let height = slot.occ.height;
    let height_len = occ_height;
    let density = slot.occ.density;
    let density_len = occ_density;
    let _ = base;
    slot.dag.rebuild(origin, move |x, y, z| {
        for index in 0..density_len as usize {
            let cell = density[index];
            if cell.x == x && cell.y == y && cell.z == z {
                return Some(cell.density);
            }
        }
        let _ = (height, height_len);
        None
    });
}

fn apply_one(_base: &FlatColumnBase, occ: &mut Occupancy, brush: Brush) {
    match brush.op {
        BrushOp::Smooth => smooth(occ),
        BrushOp::Add | BrushOp::Subtract => match brush.shape {
            BrushShape::Sphere => sphere(occ, brush),
            BrushShape::Box => box_brush(occ, brush),
            BrushShape::Capsule => {
                sphere(occ, brush);
                box_brush(occ, brush);
            }
        },
    }
}

fn sphere(occ: &mut Occupancy, brush: Brush) {
    let radius = i32::from(brush.radius);
    if radius <= 0 {
        return;
    }
    let r2 = radius.saturating_mul(radius);
    let strength = i32::from(brush.strength).abs().max(1);
    let subtract = brush.op == BrushOp::Subtract;
    for dz in -radius..=radius {
        for dx in -radius..=radius {
            if dx.saturating_mul(dx).saturating_add(dz.saturating_mul(dz)) > r2 {
                continue;
            }
            let x = brush.origin[0].saturating_add(dx);
            let z = brush.origin[2].saturating_add(dz);
            let fall = radius - dx.abs().max(dz.abs());
            let step = strength.saturating_mul(fall.max(0)) / radius.max(1);
            occ.add_height(x, z, step, subtract);
        }
    }
    let value = if subtract { 0 } else { 127 };
    for dy in -radius..=radius {
        for dz in -radius..=radius {
            for dx in -radius..=radius {
                let d2 = dx.saturating_mul(dx) + dy.saturating_mul(dy) + dz.saturating_mul(dz);
                if d2 > r2 {
                    continue;
                }
                occ.set_density(
                    brush.origin[0].saturating_add(dx),
                    brush.origin[1].saturating_add(dy),
                    brush.origin[2].saturating_add(dz),
                    value,
                );
            }
        }
    }
}

fn box_brush(occ: &mut Occupancy, brush: Brush) {
    let hx = i32::from(brush.half_extents[0]);
    let hy = i32::from(brush.half_extents[1]);
    let hz = i32::from(brush.half_extents[2]);
    let step = i32::from(brush.strength).abs().max(1);
    let subtract = brush.op == BrushOp::Subtract;
    for dz in -hz..=hz {
        for dx in -hx..=hx {
            occ.add_height(
                brush.origin[0].saturating_add(dx),
                brush.origin[2].saturating_add(dz),
                step,
                subtract,
            );
        }
    }
    let value = if subtract { 0 } else { 127 };
    for dy in -hy..=hy {
        for dz in -hz..=hz {
            for dx in -hx..=hx {
                occ.set_density(
                    brush.origin[0].saturating_add(dx),
                    brush.origin[1].saturating_add(dy),
                    brush.origin[2].saturating_add(dz),
                    value,
                );
            }
        }
    }
}

fn smooth(occ: &mut Occupancy) {
    let mut next = [0i8; MAX_DENSITY];
    let len = occ.density_len as usize;
    for index in 0..len {
        let cell = occ.density[index];
        let here = i32::from(cell.density);
        let left = i32::from(
            occ.density_at(cell.x - 1, cell.y, cell.z)
                .unwrap_or(cell.density),
        );
        let right = i32::from(
            occ.density_at(cell.x + 1, cell.y, cell.z)
                .unwrap_or(cell.density),
        );
        next[index] = ((here + left + right) / 3).clamp(0, 127) as i8;
    }
    for index in 0..len {
        occ.density[index].density = next[index];
    }
}

fn chunk_of(x: i32, z: i32) -> (i32, i32) {
    (x.div_euclid(CHUNK), z.div_euclid(CHUNK))
}

#[derive(Clone, Copy)]
pub(crate) struct SlotMark {
    pub used: bool,
    pub coord: (i32, i32),
    pub edited: bool,
}

pub(crate) fn chunk_buf(brush: Brush) -> ([(i32, i32); MAX_TOUCHED_CHUNKS], usize) {
    let mut buf = [(0, 0); MAX_TOUCHED_CHUNKS];
    let count = touched_chunks(brush, &mut buf);
    (buf, count)
}

/// Assign every chunk when `all` is set. A partial claim keeps the chunks that fit.
/// A failed `all` claim leaves `marks` unchanged. Claimed chunks are marked edited.
pub(crate) fn claim_chunks(marks: &mut [SlotMark], chunks: &[(i32, i32)], all: bool) -> bool {
    let mut trial = [SlotMark {
        used: false,
        coord: (0, 0),
        edited: false,
    }; MAX_CHUNKS];
    if marks.len() != trial.len() {
        return false;
    }
    trial.copy_from_slice(marks);
    for &chunk in chunks {
        if trial.iter().any(|slot| slot.used && slot.coord == chunk) {
            continue;
        }
        let index = trial.iter().position(|slot| !slot.used).or_else(|| {
            trial
                .iter()
                .position(|slot| slot.used && !chunks.contains(&slot.coord) && !slot.edited)
        });
        let Some(index) = index else {
            if all {
                return false;
            }
            continue;
        };
        trial[index] = SlotMark {
            used: true,
            coord: chunk,
            edited: false,
        };
    }
    for slot in &mut trial {
        if slot.used && chunks.contains(&slot.coord) {
            slot.edited = true;
        }
    }
    marks.copy_from_slice(&trial);
    true
}

pub fn touched_chunks(brush: Brush, out: &mut [(i32, i32)]) -> usize {
    if out.is_empty() {
        return 0;
    }
    let Some((min_x, max_x, min_z, max_z)) = xz_footprint(brush) else {
        return 0;
    };
    if !footprint_fits_slots(min_x, max_x, min_z, max_z) {
        return 0;
    }
    match brush.shape {
        BrushShape::Sphere => sphere_chunks(brush, out),
        BrushShape::Box => rect_chunks(min_x, max_x, min_z, max_z, out),
        BrushShape::Capsule => capsule_chunks(brush, out),
    }
}

/// Chunks that contain a cell `apply_one` writes for a capsule: the sphere
/// disk of `radius`, plus the box of `half_extents`. The swept rim is not carved.
fn capsule_chunks(brush: Brush, out: &mut [(i32, i32)]) -> usize {
    let mut count = 0usize;
    let radius = i32::from(brush.radius);
    if radius > 0 {
        let limit = i64::from(radius) * i64::from(radius);
        for dz in -radius..=radius {
            for dx in -radius..=radius {
                let dist = i64::from(dx) * i64::from(dx) + i64::from(dz) * i64::from(dz);
                if dist > limit {
                    continue;
                }
                let Some(x) = brush.origin[0].checked_add(dx) else {
                    return 0;
                };
                let Some(z) = brush.origin[2].checked_add(dz) else {
                    return 0;
                };
                push_unique(out, &mut count, chunk_of(x, z));
                if count >= out.len() {
                    return count;
                }
            }
        }
    }
    let hx = i32::from(brush.half_extents[0]);
    let hz = i32::from(brush.half_extents[2]);
    for dz in -hz..=hz {
        for dx in -hx..=hx {
            let Some(x) = brush.origin[0].checked_add(dx) else {
                return 0;
            };
            let Some(z) = brush.origin[2].checked_add(dz) else {
                return 0;
            };
            push_unique(out, &mut count, chunk_of(x, z));
            if count >= out.len() {
                return count;
            }
        }
    }
    count
}

fn column_edited(slot: &ChunkSlot) -> bool {
    slot.brush_len > 0 || slot.occ.height_len > 0 || slot.occ.density_len > 0
}

fn sphere_chunks(brush: Brush, out: &mut [(i32, i32)]) -> usize {
    if radius_cells(brush.radius) > MAX_BRUSH_CELLS || xz_footprint(brush).is_none() {
        return 0;
    }
    let radius = i32::from(brush.radius);
    let limit = i64::from(radius) * i64::from(radius);
    let mut count = 0usize;
    for dz in -radius..=radius {
        for dx in -radius..=radius {
            let dist = i64::from(dx) * i64::from(dx) + i64::from(dz) * i64::from(dz);
            if dist > limit {
                continue;
            }
            let Some(x) = brush.origin[0].checked_add(dx) else {
                return 0;
            };
            let Some(z) = brush.origin[2].checked_add(dz) else {
                return 0;
            };
            push_unique(out, &mut count, chunk_of(x, z));
            if count >= out.len() {
                return count;
            }
        }
    }
    count
}

fn rect_chunks(min_x: i32, max_x: i32, min_z: i32, max_z: i32, out: &mut [(i32, i32)]) -> usize {
    let mut cx = min_x.div_euclid(CHUNK);
    let cx_end = max_x.div_euclid(CHUNK);
    let cz_start = min_z.div_euclid(CHUNK);
    let cz_end = max_z.div_euclid(CHUNK);
    if cx_end < cx || cz_end < cz_start {
        return 0;
    }
    let mut count = 0usize;
    loop {
        let mut cz = cz_start;
        loop {
            push_unique(out, &mut count, (cx, cz));
            if count >= out.len() {
                return count;
            }
            if cz == cz_end {
                break;
            }
            cz = match cz.checked_add(1) {
                Some(next) => next,
                None => return count,
            };
        }
        if cx == cx_end {
            break;
        }
        cx = match cx.checked_add(1) {
            Some(next) => next,
            None => return count,
        };
    }
    count
}

fn push_unique(out: &mut [(i32, i32)], count: &mut usize, chunk: (i32, i32)) {
    if out[..*count].contains(&chunk) || *count >= out.len() {
        return;
    }
    out[*count] = chunk;
    *count += 1;
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dig() -> Brush {
        Brush {
            shape: BrushShape::Sphere,
            op: BrushOp::Subtract,
            origin: [4, 2, 4],
            radius: 3,
            half_extents: [1, 1, 1],
            strength: 4,
        }
    }

    #[test]
    fn unload_then_load_matches_the_edited_occupancy() {
        let mut terrain = Terrain::new(4);
        terrain.load((0, 0));
        terrain.apply_brush(dig());
        let before = terrain.occupancy_bytes((0, 0));
        assert!(terrain.surface_y(4, 4) < 4);
        terrain.unload((0, 0));
        assert!(terrain.occupancy_bytes((0, 0)).is_empty());
        terrain.load((0, 0));
        assert_eq!(terrain.occupancy_bytes((0, 0)), before);
    }

    #[test]
    fn fill_raises_a_column() {
        let mut terrain = Terrain::new(4);
        terrain.load((0, 0));
        terrain.apply_brush(Brush {
            shape: BrushShape::Box,
            op: BrushOp::Add,
            origin: [2, 0, 2],
            radius: 1,
            half_extents: [1, 1, 1],
            strength: 3,
        });
        assert!(terrain.surface_y(2, 2) > 4);
    }

    #[test]
    fn dag_marks_a_dug_cell_empty() {
        let mut terrain = Terrain::new(4);
        terrain.load((0, 0));
        terrain.apply_brush(dig());
        let dag = terrain.dag((0, 0)).expect("dag");
        assert!(dag.ready());
        assert!(!dag.solid_at(4, 2, 4, |_, _, _| true));
    }

    #[test]
    fn seeded_columns_replay_the_same_occupancy() {
        fn top(x: i32, z: i32) -> i32 {
            6 + (x + z).rem_euclid(3)
        }
        fn material(_x: i32, y: i32, _z: i32) -> u16 {
            u16::from(y <= top(0, 0))
        }
        let mut terrain = Terrain::new(0);
        terrain.set_column_fns(ColumnFns { top, material });
        let seed = top(4, 4);
        terrain.load((0, 0));
        terrain.apply_brush(dig());
        assert!(terrain.surface_y(4, 4) < seed);
        let before = terrain.occupancy_bytes((0, 0));
        terrain.unload((0, 0));
        terrain.load((0, 0));
        assert_eq!(terrain.occupancy_bytes((0, 0)), before);
        assert_eq!(terrain.surface_y(0, 0), top(0, 0));
    }

    #[test]
    fn snapshot_rejects_a_duplicate_chunk_coord() {
        let mut bytes = Vec::new();
        bytes.push(2);
        for _ in 0..2 {
            bytes.extend_from_slice(&1i32.to_le_bytes());
            bytes.extend_from_slice(&2i32.to_le_bytes());
            bytes.push(0);
            bytes.push(0);
            bytes.extend_from_slice(&0u16.to_le_bytes());
            bytes.extend_from_slice(&0u16.to_le_bytes());
        }
        bytes.push(0);
        let mut terrain = Terrain::new(0);
        assert_eq!(
            terrain.read_saved(&bytes).unwrap_err(),
            CommandError::BadSnapshot
        );
        let mut one = Vec::new();
        one.push(1);
        one.extend_from_slice(&1i32.to_le_bytes());
        one.extend_from_slice(&2i32.to_le_bytes());
        one.push(0);
        one.push(0);
        one.extend_from_slice(&0u16.to_le_bytes());
        one.extend_from_slice(&0u16.to_le_bytes());
        one.push(0);
        terrain.read_saved(&one).expect("one slot");
    }

    fn one_slot(x: i32, z: i32, loaded: u8) -> Vec<u8> {
        let mut bytes = Vec::new();
        bytes.push(1);
        bytes.extend_from_slice(&x.to_le_bytes());
        bytes.extend_from_slice(&z.to_le_bytes());
        bytes.push(loaded);
        bytes.push(0);
        bytes.extend_from_slice(&0u16.to_le_bytes());
        bytes.extend_from_slice(&0u16.to_le_bytes());
        bytes.push(0);
        bytes
    }

    #[test]
    fn snapshot_rejects_a_chunk_coord_that_does_not_fit() {
        let mut terrain = Terrain::new(0);
        for loaded in [0u8, 1] {
            assert_eq!(
                terrain
                    .read_saved(&one_slot(67_108_864, 0, loaded))
                    .unwrap_err(),
                CommandError::BadSnapshot
            );
            assert_eq!(
                terrain
                    .read_saved(&one_slot(-67_108_865, 0, loaded))
                    .unwrap_err(),
                CommandError::BadSnapshot
            );
            terrain
                .read_saved(&one_slot(67_108_863, 0, loaded))
                .expect("coord fits");
            terrain
                .read_saved(&one_slot(-67_108_864, 0, loaded))
                .expect("coord fits");
            assert_eq!(
                terrain
                    .read_saved(&one_slot(0, 67_108_864, loaded))
                    .unwrap_err(),
                CommandError::BadSnapshot
            );
            assert_eq!(
                terrain
                    .read_saved(&one_slot(0, -67_108_865, loaded))
                    .unwrap_err(),
                CommandError::BadSnapshot
            );
            terrain
                .read_saved(&one_slot(0, 67_108_863, loaded))
                .expect("coord fits");
            terrain
                .read_saved(&one_slot(0, -67_108_864, loaded))
                .expect("coord fits");
        }
    }

    fn collect_chunks(brush: Brush) -> Vec<(i32, i32)> {
        let mut buf = [(0i32, 0i32); MAX_TOUCHED_CHUNKS];
        let count = touched_chunks(brush, &mut buf);
        buf[..count].to_vec()
    }

    fn brush_at(shape: BrushShape, origin: [i32; 3], radius: u16, half: [u16; 3]) -> Brush {
        Brush {
            shape,
            op: BrushOp::Subtract,
            origin,
            radius,
            half_extents: half,
            strength: 1,
        }
    }

    #[test]
    fn sphere_on_a_chunk_corner_covers_cell_chunk() {
        let brush = brush_at(BrushShape::Sphere, [31, 2, 31], 7, [1, 1, 1]);
        let chunks = collect_chunks(brush);
        let cell_x = 33i32;
        let cell_z = 25i32;
        let dx = cell_x - 31;
        let dz = cell_z - 31;
        assert!(dx * dx + dz * dz <= 49);
        assert_eq!((cell_x.div_euclid(CHUNK), cell_z.div_euclid(CHUNK)), (1, 0));
        assert!(chunks.contains(&(1, 0)));
        assert!(chunks.contains(&(0, 0)));
        assert!(chunks.contains(&(0, 1)));
        assert!(chunks.contains(&(1, 1)));
        assert_eq!(chunks.len(), 4);
        let corner = collect_chunks(brush_at(BrushShape::Sphere, [4, 2, 4], 7, [1, 1, 1]));
        assert!(!corner.contains(&(-1, -1)));
        assert!(corner.contains(&(0, 0)));
    }

    #[test]
    fn box_chunks_follow_half_extents() {
        let wide = brush_at(BrushShape::Box, [0, 0, 0], 1, [100, 1, 1]);
        assert!(validate_brush(wide).is_err());
        assert!(collect_chunks(wide).is_empty());
        let long = collect_chunks(brush_at(BrushShape::Box, [0, 0, 20], 1, [1, 1, 20]));
        assert!(long.contains(&(0, 1)));
        assert!(long.contains(&(0, 0)));
        assert!(long.contains(&(-1, 0)));
        assert!(long.contains(&(-1, 1)));
        assert_eq!(long.len(), 4);
    }

    #[test]
    fn capsule_chunks_follow_the_carved_cells() {
        let wide = brush_at(BrushShape::Capsule, [0, 0, 16], 1, [0, 0, 16]);
        assert!(validate_brush(wide).is_err());
        assert!(collect_chunks(wide).is_empty());
        let chunks = collect_chunks(brush_at(BrushShape::Capsule, [0, 0, 16], 1, [0, 0, 15]));
        assert!(chunks.contains(&(0, 0)));
        assert!(chunks.contains(&(-1, 0)));
        assert!(!chunks.contains(&(0, 1)));
        assert!(
            !collect_chunks(brush_at(BrushShape::Box, [0, 0, 16], 1, [0, 0, 15])).contains(&(0, 1))
        );
        let corner = brush_at(BrushShape::Capsule, [31, 2, 31], 7, [0, 0, 0]);
        assert_eq!(
            collect_chunks(corner),
            collect_chunks(brush_at(BrushShape::Sphere, [31, 2, 31], 7, [1, 1, 1]))
        );
    }

    #[test]
    fn validated_brush_covers_at_most_four_chunks() {
        assert_eq!(MAX_TOUCHED_CHUNKS, 4);
        let fitting = collect_chunks(brush_at(BrushShape::Box, [0, 0, 16], 1, [1, 1, 16]));
        assert!(fitting.len() <= MAX_TOUCHED_CHUNKS);
        assert!(fitting.contains(&(0, 1)));
        let wide = collect_chunks(brush_at(BrushShape::Box, [0, 0, 1], 1, [0, 0, 2047]));
        assert!(wide.is_empty());
    }

    #[test]
    fn extreme_origin_does_not_overflow_touched_chunks() {
        for origin in [
            [i32::MAX, 0, 0],
            [i32::MIN, 0, 0],
            [0, 0, i32::MAX],
            [0, 0, i32::MIN],
        ] {
            let chunks = collect_chunks(brush_at(BrushShape::Sphere, origin, 1, [1, 1, 1]));
            assert!(chunks.is_empty());
        }
        let fit = collect_chunks(brush_at(
            BrushShape::Sphere,
            [i32::MAX - 1, 0, i32::MIN + 1],
            1,
            [1, 1, 1],
        ));
        assert_eq!(fit.len(), 1);
    }
}
