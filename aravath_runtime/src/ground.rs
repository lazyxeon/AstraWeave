//! Voxel grid is the only ground. Meshes and trimeshes are derived.

use std::collections::{HashMap, HashSet};

use astraweave_destruction::command::{Brush, BrushOp, BrushShape};
use astraweave_destruction::{ColumnFns, DestructionWorld};
use astraweave_physics::{Layers, PhysicsWorld};
use astraweave_render::mesh::{CpuMesh, MeshVertex as RenderVertex};
use astraweave_terrain::column_gen::{
    self, biome_at as seed_biome, column_material as seed_material,
};
use astraweave_terrain::{
    ChunkCoord, ChunkMesh, ColumnStream, DualContouring, MeshVertex, Voxel, VoxelGrid,
};
use glam::{Vec2, Vec3, Vec4};

use crate::island::{self, biome_at, column_material, Biome, MAT_WOOD};

fn column_demolition() -> DestructionWorld {
    let mut world = DestructionWorld::new(column_gen::FOREST_WORLD_SEED, 0);
    world.bind_column_fns(ColumnFns {
        top: column_gen::surface_height,
        material: seed_column_material,
    });
    world
}

fn seed_column_material(x: i32, y: i32, z: i32) -> u16 {
    seed_material(
        y,
        column_gen::surface_height(x, z),
        seed_biome(x, z),
        column_gen::on_yaqar_road(x, z),
    )
}

pub struct ChunkPart {
    pub material: u16,
    pub mesh: CpuMesh,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PropKind {
    Oak,
    Pine,
    Palm,
    Rock,
    Grass,
    Bush,
    /// KayKit forest tree on the western hills.
    ForestTree,
    ForestBush,
    ForestTuft,
    ForestRock,
    Crate,
    Gem,
    Nugget,
    Gear,
}

#[derive(Clone, Copy, Debug)]
pub struct PropSpot {
    pub kind: PropKind,
    /// Which mesh of that kind. Kenney props use 0.
    pub variant: u8,
    pub position: Vec3,
    pub yaw: f32,
    pub scale: f32,
}

pub struct ChunkUpload {
    pub coord: ChunkCoord,
    pub parts: Vec<ChunkPart>,
    pub props: Vec<PropSpot>,
    pub removed: bool,
}

impl ChunkUpload {
    pub fn vertex_count(&self) -> usize {
        self.parts.iter().map(|part| part.mesh.vertices.len()).sum()
    }
}

pub struct Ground {
    pub grid: VoxelGrid,
    pub edits: Vec<VoxelEdit>,
    mesher: DualContouring,
    bodies: HashMap<ChunkCoord, u64>,
    generated: HashSet<ChunkCoord>,
    stream: ColumnStream,
    demolition: Box<DestructionWorld>,
    scatter: HashMap<ChunkCoord, Vec<PropSpot>>,
    /// Chunk the ring was built around, plus the radius. A settled player
    /// whose grid is clean skips the set rebuild.
    stream_key: Option<(i32, i32, i32, i32)>,
}

#[derive(Clone, Debug)]
pub struct VoxelEdit {
    pub x: i32,
    pub y: i32,
    pub z: i32,
    pub density: f32,
    pub material: u16,
}

impl Ground {
    pub fn from_grid(grid: VoxelGrid) -> Self {
        Self {
            grid,
            edits: Vec::new(),
            mesher: DualContouring::new(),
            bodies: HashMap::new(),
            generated: HashSet::new(),
            stream: ColumnStream::new(),
            demolition: Box::new(column_demolition()),
            scatter: HashMap::new(),
            stream_key: None,
        }
    }

    pub fn small_island() -> Self {
        Self::from_grid(island::small())
    }

    /// Generate or drop y=0 chunks so the player stands in a finite loaded ring
    /// of an otherwise unbounded heightfield.
    pub fn stream_around(
        &mut self,
        physics: &mut PhysicsWorld,
        focus: Vec3,
        radius: i32,
    ) -> Vec<ChunkUpload> {
        let center = ChunkCoord::from_world_pos(Vec3::new(focus.x, 0.0, focus.z));
        let key = (center.x, center.y, center.z, radius);
        if self.stream_key == Some(key) && self.grid.dirty_chunks().is_empty() {
            return Vec::new();
        }
        // ColumnStream is the loaded set. Island columns still fill the
        // voxels, so the #205 heightfield stays the one the replay hashes.
        // Props are the integer forest record. Their Y is the island surface
        // until those voxels switch.
        let delta = self.stream.around(center.x, center.z, radius);
        for &(x, z) in delta.added() {
            let coord = ChunkCoord::new(x, 0, z);
            self.generated.insert(coord);
            fill_height_chunk(&mut self.grid, coord);
            self.reapply_edits(coord);
            self.scatter.insert(coord, scatter_chunk(coord));
        }
        let mut removed = Vec::new();
        for &(x, z) in delta.removed() {
            let coord = ChunkCoord::new(x, 0, z);
            self.generated.remove(&coord);
            self.scatter.remove(&coord);
            self.grid.remove_chunk(coord);
            if let Some(id) = self.bodies.remove(&coord) {
                physics.remove_body(id);
            }
            removed.push(ChunkUpload {
                coord,
                parts: Vec::new(),
                props: Vec::new(),
                removed: true,
            });
        }
        let mut uploads = self.sync_dirty(physics);
        uploads.extend(removed);
        self.stream_key = Some(key);
        uploads
    }

    fn reapply_edits(&mut self, coord: ChunkCoord) {
        let edits: Vec<VoxelEdit> = self
            .edits
            .iter()
            .filter(|edit| {
                ChunkCoord::from_world_pos(Vec3::new(edit.x as f32, edit.y as f32, edit.z as f32))
                    == coord
            })
            .cloned()
            .collect();
        for edit in edits {
            self.grid.set_voxel(
                Vec3::new(edit.x as f32, edit.y as f32, edit.z as f32),
                Voxel::new(edit.density, edit.material),
            );
        }
    }

    pub fn body_ids(&self) -> HashMap<ChunkCoord, u64> {
        self.bodies.clone()
    }

    /// Body ids in chunk-coordinate order. The map itself does not iterate stably.
    pub fn sorted_body_ids(&self) -> Vec<(i32, i32, i32, u64)> {
        let mut rows: Vec<(i32, i32, i32, u64)> = self
            .bodies
            .iter()
            .map(|(coord, id)| (coord.x, coord.y, coord.z, *id))
            .collect();
        rows.sort_unstable();
        rows
    }

    /// Remesh dirty chunks, replace their trimesh bodies, and return CPU meshes
    /// for the renderer. A clean grid returns an empty list and does not
    /// allocate new bodies.
    pub fn sync_dirty(&mut self, physics: &mut PhysicsWorld) -> Vec<ChunkUpload> {
        let dirty: Vec<ChunkCoord> = self.grid.dirty_chunks().to_vec();
        let mut uploads = Vec::with_capacity(dirty.len());
        for coord in dirty {
            let chunk = self.grid.get_chunk(coord).cloned();
            let Some(chunk) = chunk else {
                self.grid.mark_chunk_clean(coord);
                continue;
            };
            let mesh = self.mesher.generate_mesh(&chunk);
            self.grid.mark_chunk_clean(coord);
            self.replace_body(physics, coord, &mesh);
            let removed = mesh.is_empty();
            uploads.push(ChunkUpload {
                coord,
                parts: chunk_parts(&mesh),
                props: self.visible_props(coord),
                removed,
            });
        }
        uploads
    }

    /// Dig with a destruction brush. Occupancy is the integer column plus the
    /// command log. The voxel grid is the mesh of that occupancy.
    pub fn dig_sphere(&mut self, center: Vec3, radius: f32) {
        let origin = IVecFloor::from_vec(center);
        let reach = radius.ceil().max(1.0) as i32;
        let brush = Brush {
            shape: BrushShape::Sphere,
            op: BrushOp::Subtract,
            origin: [origin.x, origin.y, origin.z],
            radius: reach as u16,
            half_extents: [1, 1, 1],
            strength: 4,
        };
        if self.demolition.apply_brush_now(brush).is_err() {
            return;
        }
        let limit = reach * reach;
        for dz in -reach..=reach {
            for dy in -reach..=reach {
                for dx in -reach..=reach {
                    if dx * dx + dy * dy + dz * dz > limit {
                        continue;
                    }
                    let x = origin.x + dx;
                    let y = origin.y + dy;
                    let z = origin.z + dz;
                    let seed = column_gen::surface_height(x, z);
                    let dug = self.demolition.terrain().surface_y(x, z);
                    let drop = seed.saturating_sub(dug);
                    let mesh_top = island::surface_height(x, z);
                    if drop <= 0 || y <= mesh_top.saturating_sub(drop) {
                        continue;
                    }
                    let p = Vec3::new(x as f32, y as f32, z as f32);
                    self.grid.set_voxel(p, Voxel::new(0.0, 0));
                    self.remember(p, 0.0, 0);
                }
            }
        }
    }

    /// Write solid voxels that touch an existing solid neighbor, or sit on the floor.
    /// Returns false when every sample was rejected.
    pub fn place_sphere(&mut self, center: Vec3, radius: f32, material: u16) -> bool {
        let r = radius.ceil() as i32;
        let origin = IVecFloor::from_vec(center);
        let mut spots = Vec::new();
        for x in -r..=r {
            for y in -r..=r {
                for z in -r..=r {
                    let p = Vec3::new(
                        (origin.x + x) as f32,
                        (origin.y + y) as f32,
                        (origin.z + z) as f32,
                    );
                    if p.distance(center) <= radius {
                        spots.push((origin.y + y, p));
                    }
                }
            }
        }
        spots.sort_by_key(|(y, _)| *y);
        let mut placed = false;
        for (_, p) in spots {
            if self.supported(p) {
                self.grid.set_voxel(p, Voxel::new(1.0, material));
                self.remember(p, 1.0, material);
                placed = true;
            }
        }
        placed
    }

    pub fn replay(&mut self, edits: &[VoxelEdit]) {
        for edit in edits {
            let p = Vec3::new(edit.x as f32, edit.y as f32, edit.z as f32);
            self.grid
                .set_voxel(p, Voxel::new(edit.density, edit.material));
        }
        self.edits.extend(edits.iter().cloned());
    }

    fn supported(&self, p: Vec3) -> bool {
        let y = p.y.round() as i32;
        if y <= 0 {
            return true;
        }
        let neighbors = [Vec3::X, -Vec3::X, Vec3::Y, -Vec3::Y, Vec3::Z, -Vec3::Z];
        neighbors.into_iter().any(|offset| {
            self.grid
                .get_voxel(p + offset)
                .is_some_and(|voxel| voxel.is_solid())
        })
    }

    fn remember(&mut self, p: Vec3, density: f32, material: u16) {
        self.edits.push(VoxelEdit {
            x: p.x.round() as i32,
            y: p.y.round() as i32,
            z: p.z.round() as i32,
            density,
            material,
        });
    }

    /// Command log that `dig_sphere` has applied. A checkpoint stores this beside the voxel edits.
    pub fn demolition_log(&self) -> Vec<u8> {
        self.demolition.persist_bytes()
    }

    /// Replace the edit log and rebuild every loaded chunk from the heightfield
    /// plus that log. The demolition world is a fresh column seed.
    pub fn restore_edits(&mut self, edits: Vec<VoxelEdit>) {
        self.restore_dug(edits, &[])
            .expect("an empty demolition log is a fresh world");
    }

    /// Rebuild voxels from `edits` and the demolition command log.
    /// An empty log starts a new column world. A log that does not restore is an error.
    /// The live grid changes only after that restore returns.
    pub fn restore_dug(&mut self, edits: Vec<VoxelEdit>, log: &[u8]) -> anyhow::Result<()> {
        let demolition = Self::stage_demolition(log)?;
        self.commit_dug(edits, demolition);
        Ok(())
    }

    /// Restore `log` into a new demolition world. A save with a state section is copied.
    /// A log with no state section is replayed. Does not change `self`.
    pub(crate) fn stage_demolition(log: &[u8]) -> anyhow::Result<Box<DestructionWorld>> {
        if log.is_empty() {
            return Ok(Box::new(column_demolition()));
        }
        let mut world = DestructionWorld::restore(log)
            .map_err(|err| anyhow::anyhow!("demolition log did not restore: {err:?}"))?;
        world.bind_column_fns(ColumnFns {
            top: column_gen::surface_height,
            material: seed_column_material,
        });
        world.reload_logged_brushes();
        Ok(Box::new(world))
    }

    pub(crate) fn commit_dug(&mut self, edits: Vec<VoxelEdit>, demolition: Box<DestructionWorld>) {
        self.edits = edits;
        self.demolition = demolition;
        let mut coords: Vec<ChunkCoord> = self.generated.iter().copied().collect();
        sort_coords(&mut coords);
        for coord in coords {
            self.grid.remove_chunk(coord);
            fill_height_chunk(&mut self.grid, coord);
            self.reapply_edits(coord);
        }
    }

    fn visible_props(&self, coord: ChunkCoord) -> Vec<PropSpot> {
        self.scatter
            .get(&coord)
            .map(|spots| {
                spots
                    .iter()
                    .copied()
                    .filter(|spot| {
                        let below = spot.position - Vec3::Y * 0.6;
                        self.grid
                            .get_voxel(below)
                            .is_some_and(|voxel| voxel.is_solid())
                    })
                    .collect()
            })
            .unwrap_or_default()
    }

    fn replace_body(&mut self, physics: &mut PhysicsWorld, coord: ChunkCoord, mesh: &ChunkMesh) {
        if let Some(old) = self.bodies.remove(&coord) {
            physics.remove_body(old);
        }
        if mesh.is_empty() || mesh.indices.len() < 3 {
            return;
        }
        let vertices: Vec<Vec3> = mesh.vertices.iter().map(|v| v.position).collect();
        let tris = triangle_list(&mesh.indices);
        if tris.is_empty() {
            return;
        }
        let id = physics.add_static_trimesh(&vertices, &tris, Layers::DEFAULT);
        self.bodies.insert(coord, id);
    }
}

struct IVecFloor {
    x: i32,
    y: i32,
    z: i32,
}

impl IVecFloor {
    fn from_vec(v: Vec3) -> Self {
        Self {
            x: v.x.floor() as i32,
            y: v.y.floor() as i32,
            z: v.z.floor() as i32,
        }
    }
}

fn fill_height_chunk(grid: &mut VoxelGrid, coord: ChunkCoord) {
    let origin = coord.to_world_pos();
    for x in 0..astraweave_terrain::CHUNK_SIZE {
        for z in 0..astraweave_terrain::CHUNK_SIZE {
            let wx = origin.x as i32 + x;
            let wz = origin.z as i32 + z;
            let h = island::surface_height(wx, wz).clamp(1, 24);
            let biome = biome_at(wx, wz);
            let road = island::on_yaqar_road(wx, wz);
            for y in 0..=h {
                let mut material = column_material(y, h, biome);
                if road && y >= h.saturating_sub(1) {
                    material = crate::island::MAT_DIRT;
                }
                grid.set_voxel(
                    Vec3::new(wx as f32, y as f32, wz as f32),
                    Voxel::new(1.0, material),
                );
            }
            if biome == Biome::Grass
                && !road
                && mix(wx, wz) % 53 == 0
                && x + 3 < astraweave_terrain::CHUNK_SIZE
            {
                for step in 0..3 {
                    grid.set_voxel(
                        Vec3::new((wx + step) as f32, (h + 1) as f32, wz as f32),
                        Voxel::new(1.0, MAT_WOOD),
                    );
                }
            }
        }
    }
}

/// Chunk keys sorted, then spots in the order `scatter_chunk` wrote them.
pub fn gather_spots(chunks: &HashMap<(i32, i32, i32), Vec<PropSpot>>) -> Vec<PropSpot> {
    let mut keys: Vec<(i32, i32, i32)> = chunks.keys().copied().collect();
    keys.sort();
    let mut spots = Vec::new();
    for key in keys {
        if let Some(chunk) = chunks.get(&key) {
            spots.extend_from_slice(chunk);
        }
    }
    spots
}

fn scatter_chunk(coord: ChunkCoord) -> Vec<PropSpot> {
    let origin = coord.to_world_pos();
    column_gen::scatter_chunk(origin.x as i32, origin.z as i32)
        .into_iter()
        .map(|prop| {
            let ground = island::surface_height(prop.x, prop.z);
            PropSpot {
                kind: prop_kind(prop.kind),
                variant: 0,
                position: Vec3::new(
                    prop.x as f32 + 0.5,
                    ground as f32 + 0.55,
                    prop.z as f32 + 0.5,
                ),
                yaw: prop.yaw_quanta as f32 / 255.0 * std::f32::consts::TAU,
                scale: f32::from(prop.scale_milli) / 1000.0,
            }
        })
        .collect()
}

fn prop_kind(kind: column_gen::ForestProp) -> PropKind {
    match kind {
        column_gen::ForestProp::Oak => PropKind::Oak,
        column_gen::ForestProp::Pine => PropKind::Pine,
        column_gen::ForestProp::Palm => PropKind::Palm,
        column_gen::ForestProp::Rock => PropKind::Rock,
        column_gen::ForestProp::Grass => PropKind::Grass,
        column_gen::ForestProp::Bush => PropKind::Bush,
    }
}

fn sort_coords(coords: &mut [ChunkCoord]) {
    coords.sort_by_key(|coord| (coord.x, coord.y, coord.z));
}

fn mix(x: i32, z: i32) -> u32 {
    let mut n = (x as u32)
        .wrapping_mul(374761393)
        .wrapping_add((z as u32).wrapping_mul(668265263));
    n = (n ^ (n >> 13)).wrapping_mul(1274126177);
    n
}

fn triangle_list(indices: &[u32]) -> Vec<[u32; 3]> {
    indices
        .chunks_exact(3)
        .map(|t| [t[0], t[1], t[2]])
        .collect()
}

fn chunk_parts(mesh: &ChunkMesh) -> Vec<ChunkPart> {
    let mut faces: HashMap<u16, Vec<[u32; 3]>> = HashMap::new();
    for tri in mesh.indices.chunks_exact(3) {
        let Some(vertex) = mesh.vertices.get(tri[0] as usize) else {
            continue;
        };
        faces
            .entry(vertex.material)
            .or_default()
            .push([tri[0], tri[1], tri[2]]);
    }
    let mut materials: Vec<u16> = faces.keys().copied().collect();
    materials.sort_unstable();
    let mut parts = Vec::new();
    for material in materials {
        let tris = &faces[&material];
        let mut remap: HashMap<u32, u32> = HashMap::new();
        let mut vertices = Vec::new();
        let mut indices = Vec::new();
        for face in tris {
            for &index in face {
                let mapped = if let Some(existing) = remap.get(&index) {
                    *existing
                } else {
                    let id = vertices.len() as u32;
                    if let Some(vertex) = mesh.vertices.get(index as usize) {
                        vertices.push(render_vertex(vertex));
                    }
                    remap.insert(index, id);
                    id
                };
                indices.push(mapped);
            }
        }
        if vertices.is_empty() {
            continue;
        }
        parts.push(ChunkPart {
            material,
            mesh: CpuMesh {
                vertices,
                indices,
                albedo_image: None,
                texture_source_hint: None,
                ..CpuMesh::default()
            },
        });
    }
    parts
}

fn render_vertex(v: &MeshVertex) -> RenderVertex {
    let n = if v.normal.length_squared() > 1e-8 {
        v.normal.normalize()
    } else {
        Vec3::Y
    };
    let helper = if n.y.abs() < 0.99 { Vec3::Y } else { Vec3::X };
    let tangent = n.cross(helper).normalize_or_zero();
    let (u, t) = if n.y.abs() >= n.x.abs() && n.y.abs() >= n.z.abs() {
        (v.position.x, v.position.z)
    } else if n.x.abs() >= n.z.abs() {
        (v.position.z, v.position.y)
    } else {
        (v.position.x, v.position.y)
    };
    RenderVertex::new(
        v.position,
        n,
        Vec4::new(tangent.x, tangent.y, tangent.z, 1.0),
        Vec2::new(u * 0.12, t * 0.12),
    )
}

pub fn material_tint(material: u16) -> [f32; 4] {
    match material {
        5 => [0.55, 0.36, 0.18, 1.0],
        4 => [0.76, 0.70, 0.45, 1.0],
        3 => [0.28, 0.46, 0.22, 1.0],
        2 => [0.42, 0.30, 0.16, 1.0],
        1 => [0.55, 0.55, 0.58, 1.0],
        _ => [0.7, 0.7, 0.72, 1.0],
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use astraweave_physics::PhysicsWorld;
    use astraweave_terrain::VoxelGrid;

    #[test]
    fn one_streamed_chunk_splits_materials_and_scatters_props() {
        let mut physics = PhysicsWorld::new(Vec3::new(0.0, -9.81, 0.0));
        let mut ground = Ground::from_grid(VoxelGrid::new());
        let uploads = ground.stream_around(&mut physics, Vec3::new(16.0, 10.0, 16.0), 0);
        let materials: std::collections::HashSet<u16> = uploads
            .iter()
            .flat_map(|chunk| chunk.parts.iter().map(|part| part.material))
            .collect();
        assert!(
            materials.len() >= 2,
            "expected layered materials, got {materials:?}"
        );
        assert!(
            uploads.iter().any(|chunk| !chunk.props.is_empty()),
            "expected trees or rocks"
        );
        assert!(uploads.iter().any(|chunk| chunk.vertex_count() > 100));
    }

    #[test]
    fn the_road_toward_yaqar_is_dirt_without_changing_height() {
        let mut physics = PhysicsWorld::new(Vec3::new(0.0, -9.81, 0.0));
        let mut ground = Ground::from_grid(VoxelGrid::new());
        let _ = ground.stream_around(&mut physics, Vec3::new(16.0, 10.0, 16.0), 0);
        let height = island::surface_height(20, 16);
        let road = ground.grid.get_voxel(Vec3::new(20.0, height as f32, 16.0));
        assert!(
            road.is_some_and(|voxel| voxel.is_solid() && voxel.material == crate::island::MAT_DIRT),
            "road surface should be dirt"
        );
        assert!(!island::on_yaqar_road(20, 24));
    }

    #[test]
    fn restore_edits_refills_a_dug_hole() {
        let mut physics = PhysicsWorld::new(Vec3::new(0.0, -9.81, 0.0));
        let mut ground = Ground::from_grid(VoxelGrid::new());
        let _ = ground.stream_around(&mut physics, Vec3::new(16.0, 10.0, 16.0), 0);
        let spot = Vec3::new(16.0, island::surface_height(16, 16) as f32, 16.0);
        assert!(ground
            .grid
            .get_voxel(spot)
            .is_some_and(|voxel| voxel.is_solid()));
        ground.dig_sphere(spot, 1.5);
        let _ = ground.sync_dirty(&mut physics);
        assert!(ground
            .grid
            .get_voxel(spot)
            .is_some_and(|voxel| !voxel.is_solid()));
        ground.restore_edits(Vec::new());
        let _ = ground.sync_dirty(&mut physics);
        assert!(
            ground
                .grid
                .get_voxel(spot)
                .is_some_and(|voxel| voxel.is_solid()),
            "load with an empty edit log should rebuild the column"
        );
        assert!(ground.edits.is_empty());
    }

    #[test]
    fn window_props_follow_the_column_record() {
        let coord = astraweave_terrain::ChunkCoord::new(0, 0, 0);
        let origin = coord.to_world_pos();
        let record = column_gen::scatter_chunk(origin.x as i32, origin.z as i32);
        let spots = scatter_chunk(coord);
        assert_eq!(spots.len(), record.len());
        assert!(!record.is_empty());
        for (spot, prop) in spots.iter().zip(record.iter()) {
            assert_eq!(spot.kind, prop_kind(prop.kind));
            assert_eq!(spot.position.x, prop.x as f32 + 0.5);
            assert_eq!(spot.position.z, prop.z as f32 + 0.5);
            let ground = island::surface_height(prop.x, prop.z);
            assert_eq!(spot.position.y, ground as f32 + 0.55);
            assert_eq!(
                spot.yaw,
                prop.yaw_quanta as f32 / 255.0 * std::f32::consts::TAU
            );
            assert_eq!(spot.scale, f32::from(prop.scale_milli) / 1000.0);
            assert!(!island::on_yaqar_road(prop.x, prop.z));
        }
    }

    #[test]
    fn gather_spots_follows_chunk_key_order() {
        let mut chunks = std::collections::HashMap::new();
        let spot = |x: f32| PropSpot {
            kind: PropKind::Crate,
            variant: 0,
            position: Vec3::new(x, 0.0, 0.0),
            yaw: 0.0,
            scale: 1.0,
        };
        chunks.insert((1, 0, 0), vec![spot(1.0)]);
        chunks.insert((0, 0, 1), vec![spot(2.0), spot(3.0)]);
        chunks.insert((-1, 0, 0), vec![spot(0.0)]);
        let ordered = gather_spots(&chunks);
        let xs: Vec<f32> = ordered.iter().map(|spot| spot.position.x).collect();
        assert_eq!(xs, vec![0.0, 2.0, 3.0, 1.0]);
    }

    use astraweave_destruction::command::{Brush, BrushOp, BrushShape};
    use astraweave_destruction::DestructionWorld;
    use astraweave_math::Fixed64;

    fn brush_cells(shape: BrushShape, radius: u16, half: [u16; 3]) -> u32 {
        match shape {
            BrushShape::Sphere => {
                let d = u32::from(radius).saturating_mul(2).saturating_add(1);
                d.saturating_mul(d).saturating_mul(d)
            }
            BrushShape::Capsule => {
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
            }
            BrushShape::Box => {
                let axis = |half: u16| u32::from(half).saturating_mul(2).saturating_add(1);
                axis(half[0])
                    .saturating_mul(axis(half[1]))
                    .saturating_mul(axis(half[2]))
            }
        }
    }

    fn saved_with_slot_brush(shape: BrushShape, radius: u16, half: [u16; 3]) -> Vec<u8> {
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
            .windows(11)
            .position(|window| window == b"AWDESTSTATE")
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
        let at = at.expect("slot brush");
        let brush = at - 2;
        assert_eq!(bytes[brush], 1);
        bytes[brush] = match shape {
            BrushShape::Sphere => 1,
            BrushShape::Box => 2,
            BrushShape::Capsule => 3,
        };
        bytes[brush + 1] = 1;
        bytes[brush + 14..brush + 16].copy_from_slice(&radius.to_le_bytes());
        for (index, value) in half.iter().enumerate() {
            let start = brush + 16 + index * 2;
            bytes[start..start + 2].copy_from_slice(&value.to_le_bytes());
        }
        bytes
    }

    fn stage_message(bytes: &[u8]) -> String {
        match Ground::stage_demolition(bytes) {
            Err(err) => err.to_string(),
            Ok(_) => panic!("stage returned a world"),
        }
    }

    #[test]
    fn slot_brushes_follow_the_live_cell_cap() {
        use astraweave_destruction::budget::MAX_BRUSH_CELLS;
        let cell_cap = [
            (BrushShape::Sphere, 7u16, [1u16, 1, 1], 8u16, [1u16, 1, 1]),
            (BrushShape::Capsule, 1, [15, 0, 0], 1, [227, 0, 0]),
            (BrushShape::Box, 1, [16, 0, 0], 1, [2048, 0, 0]),
        ];
        for (shape, ok_radius, ok_half, bad_radius, bad_half) in cell_cap {
            let accepted_cells = brush_cells(shape, ok_radius, ok_half);
            let rejected_cells = brush_cells(shape, bad_radius, bad_half);
            assert!(accepted_cells <= MAX_BRUSH_CELLS);
            assert!(rejected_cells > MAX_BRUSH_CELLS);
            let accepted = saved_with_slot_brush(shape, ok_radius, ok_half);
            let mut staged = Ground::stage_demolition(&accepted).unwrap();
            let mut direct = DestructionWorld::restore(&accepted).unwrap();
            direct.reload_logged_brushes();
            assert_eq!(staged.state_hash(), direct.state_hash());
            let rejected = saved_with_slot_brush(shape, bad_radius, bad_half);
            assert!(
                stage_message(&rejected).contains("BadSnapshot"),
                "{shape:?} {rejected_cells}"
            );
        }
        for (shape, radius, half) in [
            (BrushShape::Capsule, 1u16, [226u16, 0, 0]),
            (BrushShape::Box, 1, [2047, 0, 0]),
        ] {
            assert!(brush_cells(shape, radius, half) <= MAX_BRUSH_CELLS);
            assert!(
                stage_message(&saved_with_slot_brush(shape, radius, half)).contains("BadSnapshot")
            );
        }
        // 4096 is not a product of odd extents. A 4095-cell run spans more than two chunks.
        assert_eq!(brush_cells(BrushShape::Box, 1, [2047, 0, 0]), 4095);
        assert_eq!(brush_cells(BrushShape::Box, 1, [2048, 0, 0]), 4097);
        assert!(
            stage_message(&saved_with_slot_brush(BrushShape::Box, 1, [2048, 0, 0]))
                .contains("BadSnapshot")
        );
        assert_eq!(brush_cells(BrushShape::Sphere, 7, [1, 1, 1]), 3375);
        assert_eq!(brush_cells(BrushShape::Sphere, 8, [1, 1, 1]), 4913);
        assert_eq!(brush_cells(BrushShape::Capsule, 1, [226, 0, 0]), 4095);
        assert_eq!(brush_cells(BrushShape::Capsule, 1, [227, 0, 0]), 4113);
    }

    #[test]
    fn stage_demolition_keeps_weave_density() {
        let mut world = DestructionWorld::new(3, 0);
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
                astraweave_destruction::command::Weave {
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
        let mut staged = Ground::stage_demolition(&bytes).unwrap();
        assert_eq!(staged.state_hash(), live);
    }

    fn logged_brush_at(
        shape: BrushShape,
        radius: u16,
        half: [u16; 3],
        origin: [i32; 3],
    ) -> Vec<u8> {
        use astraweave_destruction::command::{CommandKind, DestructionCommand};
        let mut world = DestructionWorld::new(1, 0);
        world
            .enqueue(DestructionCommand {
                tick: 0,
                seq: 0,
                entity_id: 0,
                kind: CommandKind::Brush(Brush {
                    shape,
                    op: BrushOp::Subtract,
                    origin,
                    radius,
                    half_extents: half,
                    strength: 1,
                }),
            })
            .unwrap();
        world.tick();
        world.persist_bytes()
    }

    #[test]
    fn stage_demolition_loads_at_most_four_brush_chunks() {
        let origin = [16, 0, 16];
        let box_bytes = logged_brush_at(BrushShape::Box, u16::MAX, [1, 1, 1], origin);
        let staged = Ground::stage_demolition(&box_bytes).unwrap();
        assert!(staged.terrain().is_loaded((0, 0)));
        assert!(!staged.terrain().is_loaded((-2048, -2048)));
        assert!(!staged.terrain().is_loaded((-2048, -2047)));
        assert!(!staged.terrain().is_loaded((0, 1)));
        assert_eq!(staged.chunk_loads(), 0);
        let sphere_bytes = logged_brush_at(BrushShape::Sphere, 1, [u16::MAX, 1, 1], origin);
        let staged = Ground::stage_demolition(&sphere_bytes).unwrap();
        assert!(staged.terrain().is_loaded((0, 0)));
        assert!(!staged.terrain().is_loaded((-2048, -2048)));
        assert!(!staged.terrain().is_loaded((0, 1)));
        assert_eq!(staged.chunk_loads(), 0);
    }

    #[test]
    fn stage_demolition_loads_the_sphere_corner_chunk() {
        let bytes = logged_brush_at(BrushShape::Sphere, 7, [1, 1, 1], [31, 2, 31]);
        let staged = Ground::stage_demolition(&bytes).unwrap();
        assert!(staged.terrain().is_loaded((1, 0)));
        assert!(staged.terrain().is_loaded((0, 0)));
        assert!(staged.terrain().is_loaded((0, 1)));
        assert!(staged.terrain().is_loaded((1, 1)));
        assert_eq!(staged.chunk_loads(), 0);
    }

    #[test]
    fn stage_demolition_loads_the_box_cell_chunks() {
        let bytes = logged_brush_at(BrushShape::Box, 1, [1, 1, 20], [0, 0, 20]);
        let staged = Ground::stage_demolition(&bytes).unwrap();
        assert!(staged.terrain().is_loaded((0, 1)));
        assert!(staged.terrain().is_loaded((0, 0)));
        assert!(staged.terrain().is_loaded((-1, 0)));
        assert!(staged.terrain().is_loaded((-1, 1)));
        assert!(!staged.terrain().is_loaded((0, 2)));
        assert_eq!(staged.chunk_loads(), 0);
    }
}
