---
schema_version: 1
trace_id: physics
title: "Physics"
description: "Physics (Rapier3D wrapping + subsystems)"
primary_crate: astraweave-physics
domain: physics-world
lifecycle_status: active
integration_status: wired
runtime_edges:
  - to: astraweave-water
    note: "buoyancy (apply_buoyancy_forces, lib.rs:1472) consumes WaterQuery/AnalyticWater"
owns: [astraweave-physics]
doc_version: "1.20"
last_verified_commit: b202db02
---

# Architecture Trace: Physics

## Metadata

| Field | Value |
|---|---|
| **System name** | Physics (Rigid Body Simulation + Subsystems) |
| **Primary crates** | `astraweave-physics` (12 source files / 26,915 LoC, counted in revision 1.19, excluding `mutation_tests.rs`), wraps `rapier3d 0.22` |
| **Document version** | 1.20 |
| **Last verified against commit** | `b202db02` |
| **Last verified date** | 2026-12-25 |
| **Status** | **Active core** (`PhysicsWorld` + `CharacterController` + Rapier broadphase) **with feature-gated and dormant subsystems** (async-physics, ECS plugin, in-house SpatialHash). The core rigid-body / character / raycast surface is production-wired through `astraweave-gameplay` and `astraweave-npc`. 1.14: `destruction.rs`, `DestructionManager`, and `benches/destruction.rs` are removed. `process_destructible_hits` was an empty `PhysicsWorld` method in `lib.rs` and is deleted. `PhysicsWorld` does not write `DestructionCommand`. `break_destructible` only removes the Rapier body. Fracture lives in `astraweave-destruction` and is not called from `PhysicsWorld`. 1.3: `PhysicsWorld::remove_body` is the shared removal path; `break_destructible` delegates to it. `aravath_runtime` uses it to replace chunk trimeshes. Several subsystems (projectile, ragdoll, vehicle, environment, cloth) are independent managers with rich APIs but limited production wiring. The `SpatialHash` module is **dormant** despite being advertised in the crate doc-comment. |
| **Owner notes** | 1.12 (2026-10-18): `raycast_with_and_without_normal` calls `step()` before casting. The query pipeline is empty until then, so the ground ray missed and the bench exited 101. 1.11 (2026-10-17): `deformed_step` takes `ClimbTick` (flags + tick) so the function stays within Clippy's argument limit. The step body is unchanged. 1.10 (2026-10-17): `[patch.crates-io]` points `rapier3d` at `third_party/rapier3d` (crates.io 0.22). A settled step allocates nothing. Vendoring is the current choice. An in-house physics engine is not planned work. #262 stays open. 1.9 (2026-10-17): `PhysicsWorld::step` no longer follows Rapier's step with a full `QueryPipeline::update`. The workspace patches `rapier3d` 0.22 so the drained modified-collider buffer is returned to the set. `one_physics_step_allocates_nothing` stays at 0 allocs. 1.8 (2026-10-16): `gravity.rs` deleted in #330. #336 is closed. `PhysicsWorld::step` still reads the Rapier vector. Cell acceleration is `gravity_mm_s2`. 1.7 (2026-10-16): delete `gravity.rs` with the local sim (#336). 1.6 (2026-10-16): `GravityManager` stays off `PhysicsWorld::step`. This trace is forensic, not aspirational — it documents what is wired today, not what the doc-comments imply. Scale: 12 source files, 26,915 LoC (revision 1.19, excluding mutation_tests.rs), 22 test files, 8 benchmarks, 16 consumer Cargo deps (5 production + 11 examples). **Verification pass 2026-05-12 (version 1.1):** resolved 3 markers — (a) `astraweave-scripting` is a real production consumer that uses `PhysicsWorld` as an ECS resource AND wraps it in a `*const PhysicsWorld` raw pointer via `PhysicsProxy` for Rhai bindings (§4 Downstream row corrected); (b) `PhysicsWorld` IS `Send + Sync` (auto-derived, proven by compile-time obligations of `World::get_resource<T>` — §8 Invariant 18 corrected, previous "Send but NOT Sync" claim was wrong); (c) `process_destructible_hits` has zero callers workspace-wide (closed in §11). Decision Log "[Reasoning not recovered]" markers (8 entries) remain — git log searches returned no physics-specific decision commits. **Deep investigation pass 2026-05-12 (version 1.2):** corrected 4 factual errors and enriched 2 Open Questions. Corrections: (a) the crate has **5 features**, not 3 — `alloc-counter` and `fast-alloc` were missing from §1, §5, Appendix A; (b) `alloc-counter` feature location in §9 was wrong (was "Cargo.toml:67-69 — wait that's astraweave-ai", actually `Cargo.toml:17` + bench gating at `:78-81`); (c) `SpatialHash` test surface in §11 was significantly under-counted (claimed "3 dedicated tests" — actually 20+ tests across 4 files: `behavioral_correctness_tests.rs`, `coverage_boost_tests.rs`, `cross_subsystem_validation.rs`, `spatial_hash_character_tests.rs` with 33 `#[test]` attributes); (d) the claim that "`benches/raycast.rs` mentions spatial-hash patterns" was wrong — zero `SpatialHash` references in any bench file. Enrichments: (a) §11 `ecs` feature question now documents three de facto consumer patterns (direct passthrough / `World::insert_resource` without feature / designed `PhysicsPlugin` with feature) — `astraweave-scripting` uses pattern (b) which sits between the existing two; (b) `SpatialHash` Open Question enriched with comprehensive test surface inventory + "no bench" correction. |

---

## 1. Executive Summary

**What this system does:**
Provides 3D rigid-body simulation, kinematic character control, and optional physics subsystems (projectiles, ragdolls, vehicles, environmental effects, cloth) by wrapping Rapier3D 0.22 inside a higher-level `PhysicsWorld` facade with engine-native IDs (`BodyId: u64`) and glam vector types. Gravity zones and the float destruction manager are removed.

**Why it exists:**
Game-side code needs to manage rigid bodies, ground-aware character movement, raycasts, and joint constraints without exposing Rapier's lifetime-heavy raw handles or doing direct nalgebra↔glam conversions at every call site. `PhysicsWorld` is the single mutable state owner and `BodyId` is the stable identifier consumers store.

**Where it primarily lives:**
- `astraweave-physics/src/lib.rs` (5,999 LoC) — `PhysicsWorld` (struct + Rapier wrappers), `CharacterController`, `PhysicsConfig`, `ActorKind`, `Layers`, `JointType`, `BodyId`, `DebugLine`, `raycast`, `step`, `apply_force`/`impulse`, `control_character`, `add_dynamic_box`/`add_character`/`add_static_trimesh`, `add_joint`, `add_buoyancy`. `apply_buoyancy_forces` is line 1472. `remove_body` is line 1680.
- `astraweave-physics/src/spatial_hash.rs` (1,038 LoC) — independent `SpatialHash<T>` + `AABB` (dormant — see §5/§6)
- `astraweave-physics/src/async_scheduler.rs` (979 LoC) — `AsyncPhysicsScheduler` + `PhysicsStepProfile` (feature `async-physics`, dormant outside benches)
- `astraweave-physics/src/ecs.rs` (84 LoC) — `PhysicsPlugin` + `PhysicsBodyComponent` (feature `ecs`, dormant)
- `astraweave-physics/src/projectile.rs` (2,659 LoC) — `ProjectileManager`, `ProjectileConfig`, `ProjectileKind` (`Hitscan`/`Kinematic`)
- `astraweave-physics/src/gravity.rs` is removed (#330). `GravityManager` is historical. `PhysicsWorld::step` reads the Rapier gravity vector.
- `astraweave-physics/src/ragdoll.rs` (3,062 LoC) — `Ragdoll`, `RagdollBuilder`, `BoneShape` (`Capsule`/`Sphere`/`Box`)
- `astraweave-physics/src/vehicle.rs` (4,869 LoC) — `Vehicle`, `VehicleManager`, `WheelConfig`, drivetrain + friction curves
- `astraweave-physics/src/environment.rs` (2,263 LoC) — `EnvironmentManager`, `WindZone` (`Global`/`Box`/`Sphere`/`Cylinder` shapes, `Directional`/`Vortex`/`Turbulent` types), `WaterVolume` (buoyancy)
- `astraweave-physics/src/detmath.rs` (24 LoC), `deformed.rs` (460 LoC), and `traversal.rs` (1,119 LoC) are the other sources in the 12-file count.
- `astraweave-physics/src/destruction.rs` is removed, along with `DestructionManager` and `benches/destruction.rs`. `process_destructible_hits` was an empty method on `PhysicsWorld` in `lib.rs`, not a symbol of that file, and it is deleted. `PhysicsWorld` does not write `DestructionCommand`. `add_destructible_box` ignores health and break impulse and creates a dynamic box. `break_destructible` only removes that Rapier body. Fracture is `astraweave-destruction` (`planar_children` is two pieces; `BreakRule::stone` strength is 100) and is not invoked from this crate.
- `astraweave-physics/src/cloth.rs` (4,359 LoC) — `ClothManager`, `Cloth`, `ClothParticle` (Verlet integration), `DistanceConstraint`

**Status note (read first):**
1. **`PhysicsWorld` is the single mutable owner.** All add/remove/step/query operations require `&mut PhysicsWorld`. There is no parallel mutation API in the canonical path.
2. **`BodyId: u64` is the stable engine handle**, NOT Rapier's `RigidBodyHandle`. Consumers store `BodyId`; `handle_of(id)` (`lib.rs:911-912` mapping fields; `handle_of` at `lib.rs:1434`) translates to Rapier's internal handle.
3. **The crate uses `#![forbid(unsafe_code)]`** (`lib.rs:1`) — all unsafe code is upstream in Rapier3D.
4. **Rapier 0.22's `DefaultBroadPhase` is the broadphase**, NOT the in-crate `SpatialHash`. See §6 Conflict Map.
5. **Fixed time step of 1/60s is the default** (`PhysicsConfig::default()` at `lib.rs:609-620`); callers override via `PhysicsConfig::with_time_step` (`:564-567`).
6. **The crate has 5 Cargo features:** `async-physics` (Rayon parallel scheduler, `Cargo.toml:9`), `profiling` (Tracy spans, `:10`), `ecs` (`PhysicsPlugin` for `astraweave-ecs`, `:11`), `alloc-counter` (bench-only — `[[bench]] name = "alloc_measure"` at `:78-81` requires it, `:17`), `fast-alloc` (bench-only — mimalloc allocator swap, "Does nothing to the library itself" per inline comment, `:20`). None of the five are enabled by any non-bench / non-example workspace consumer today (verified 2026-05-12).

---

## 2. Authoritative Pipeline

### 2.1 Canonical step cycle (sync, no features enabled)

```text
[Game tick — caller invokes physics_world.step()]
    │
    │ PhysicsWorld::step(&mut self)
    │ file: astraweave-physics/src/lib.rs:1065-1092
    ▼
[Stage 1: Choose path]
    role: If `async-physics` feature is enabled AND `async_scheduler.is_some()`,
          route through async path with telemetry; otherwise fall through to step_internal
    file: lib.rs:1065-1092
    │
    ▼
[Stage 2: step_internal]
    file: lib.rs:1096-1131
    role: Apply buoyancy forces, then run Rapier's PhysicsPipeline::step, which
          refreshes the query pipeline incrementally so raycasts in the SAME tick
          see post-step geometry
    │
    ├─[2a] apply_buoyancy_forces()
    │     role: Iterate self.buoyancy_bodies HashMap; compute Archimedes force per body
    │           below self.water_level; add_force on each Rapier rigid body
    │
    ├─[2b] self.pipeline.step(gravity, integration_params, island_mgr, broad_phase,
    │                          narrow_phase, bodies, colliders, joints, multibody_joints,
    │                          ccd, Some(query_pipeline), &(), event_handler)
    │     role: Rapier-native step: integration → broadphase (DefaultBroadPhase)
    │           → narrowphase → constraint solver → CCD → emit collision/contact-force events
    │
    └─[2c] pipeline.step(..., Some(&mut self.query_pipeline), ...)
          role: Rapier refreshes the query pipeline incrementally inside the step
          rationale (per `lib.rs:1128-1130`): `pipeline.step` already calls
          `QueryPipeline::update_incremental`. A second full `update` would rebuild
          the QBVH and allocate every step.
    │
    ▼
[Stage 3: Drain events (caller responsibility)]
    role: Caller iterates self.collision_recv + self.contact_force_recv crossbeam channels
          to consume collision/contact events emitted during step
    files: collision_recv: rapier3d::crossbeam::channel::Receiver<CollisionEvent>
           contact_force_recv: rapier3d::crossbeam::channel::Receiver<ContactForceEvent>
    │
    ▼
[Stage 4: Read positions (caller responsibility)]
    role: For each tracked BodyId, caller may call get_velocity / read body.position()
          via self.bodies.get(handle_of(id))
```

### 2.2 Character control cycle (called once per tick per character, before/after step)

```text
[Game tick — caller updates desired_move + invokes physics_world.control_character(id, dm, dt, climb)]
    │
    │ PhysicsWorld::control_character(&mut self, id, desired_move, dt, _climb)
    │ file: lib.rs:1292-1432 (excerpt verified through :1345)
    ▼
[C1: Lookup]
    role: Copy CharacterController from self.char_map[id]; return early if missing
    file: lib.rs:1296-1306
    │
    ▼
[C2: Timer updates]
    role: ctrl.jump_buffer_timer -= dt
    file: lib.rs:1308
    │
    ▼
[C3: Apply gravity (or zero if climbing)]
    role: ctrl.vertical_velocity -= 9.81 * ctrl.gravity_scale * dt (or = 0.0 if _climb)
    file: lib.rs:1310-1315
    │
    ▼
[C4: Jump consumption]
    role: If (time_since_grounded < coyote_time_limit) AND (jump_buffer_timer > 0):
          set vertical_velocity = pending_jump_velocity; invalidate coyote; clear buffer
    file: lib.rs:1317-1325
    │
    ▼
[C5: Compute delta movement + raycast obstacle slide]
    role: Build delta d = desired_move * dt; raycast forward from torso height;
          slide along hit normal if blocked
    file: lib.rs:1327-…
    │
    ▼
[C6: Set translation back on Rapier body]
    role: rb.set_next_kinematic_position(...) with computed new position; rewrites self.char_map[id]
    file: lib.rs:…
```

### 2.3 Combat sweep (production caller pattern)

```text
[Game-side combat tick]
    │
    │ astraweave_gameplay::combat_physics::perform_attack_sweep(
    │     &mut phys, attacker_id, &attacker_pos, &targets,
    │     attack_range, &mut stats_map, &mut parry_map, &mut iframe_map
    │ )
    │ file: astraweave-gameplay/src/combat_physics.rs:36-…
    ▼
[CS1: Use PhysicsWorld::raycast or shape sweep]
    role: Iterate targets in range; use physics raycast to confirm line-of-sight
    file: combat_physics.rs:…
    output: Vec<HitInfo> — game-side struct, not Rapier
```

### 2.4 ECS-integrated step (feature `ecs`, currently dormant)

```text
[App tick via astraweave-ecs Schedule]
    │
    │ SystemStage::PHYSICS executes registered systems in order
    ▼
[E1: physics_step_system(world: &mut World)]
    file: astraweave-physics/src/ecs.rs:26-30
    role: Resolve world.get_resource_mut::<PhysicsWorld>(); call .step()
    │
    ▼
[E2: sync_physics_to_transform_system(world: &mut World)]
    file: astraweave-physics/src/ecs.rs:33-83
    role: For every entity with PhysicsBodyComponent, read pos/rotation from
          PhysicsWorld via handle_of(body_id), construct Transform { translation,
          rotation, scale (preserved) }, write back via world.insert
    │
    ▼
[Render systems read Transform components]
```

Note: This path requires `astraweave-physics/features = ["ecs"]` to be enabled by the consumer; no production crate enables it today (verified workspace grep 2026-05-12 — see §6).

---

## 3. Semantic Vocabulary

| Term | Definition | Used in |
|---|---|---|
| **`BodyId: u64`** | Engine-stable opaque handle for any rigid body. Stored by game code. Mapped to Rapier's `RigidBodyHandle` via `PhysicsWorld::handle_of(id)`. `BodyId(0)` is invalid (allocator starts at 1). | `lib.rs:181`, all consumer crates |
| **`ActorKind`** | `#[non_exhaustive]` 4-variant enum: `Static / Dynamic / Character / Other`. Tracked per body in `body_kinds: HashMap<RigidBodyHandle, ActorKind>`. Used for filtering and game-side dispatch. | `lib.rs:185-238` |
| **`CharacterController`** | Per-character kinematic state: state (`Grounded`), dimensions (`radius`, `height`, `max_step`), velocity (`vertical_velocity`, `pending_jump_velocity`), gravity (`gravity_scale`), and timers (`time_since_grounded`, `jump_buffer_timer`, `coyote_time_limit`, `jump_buffer_limit`). Stored in `PhysicsWorld.char_map: HashMap<BodyId, CharacterController>`. | `lib.rs:422-532` |
| **`CharState`** | `#[non_exhaustive]` enum with one variant: `Grounded`. Currently only "grounded" is tracked; `is_rising()` and `vertical_velocity > 0` are queried directly instead of having additional states. | `lib.rs:390-419` |
| **`Layers` (bitflags)** | Collision layer bit set: `DEFAULT = 0b01`, `CHARACTER = 0b10`. Used by `InteractionGroups::new(filter, mask)` for Rapier collision groups. | `lib.rs:380-386` |
| **`PhysicsConfig`** | Construction-time config: `gravity: Vec3` (default `(0, -9.81, 0)`), `ccd_enabled: bool`, `max_ccd_substeps: usize`, `time_step: f32` (default `1.0/60.0`), `water_level: f32`, `fluid_density: f32` (default `1000.0`). Used by `PhysicsWorld::from_config`. | `lib.rs:535-620` |
| **`JointType`** | `#[non_exhaustive]` 4-variant enum: `Fixed`, `Revolute { axis, limits }`, `Prismatic { axis, limits }`, `Spherical`. Construction helpers: `revolute_x/y/z()`, `prismatic_y()`. Reports `degrees_of_freedom()` (0/1/3). | `lib.rs:634-802` |
| **`JointId(u64)`** | Stable joint handle. `JointId(0)` is invalid. | `lib.rs:805-837` |
| **`DebugLine`** | `{ start: [f32; 3], end: [f32; 3], color: [f32; 3] }` — output of `DebugRenderPipeline`. Convenience constructors: `red`/`green`/`blue`/`white`. Color helpers + length/midpoint/direction queries. | `lib.rs:247-352` |
| **`BuoyancyData`** | Per-body buoyancy attachment: `{ volume, drag }`. Stored in `buoyancy_bodies: HashMap<BodyId, BuoyancyData>`; consumed inside `apply_buoyancy_forces` at step start. | `lib.rs:1467-1470` (`add_buoyancy`) |
| **`SpatialHash<T>` + `AABB`** | Independent grid broadphase data structure. `AABB { min: Vec3, max: Vec3 }` with `from_center_extents`/`from_sphere`/`intersects`. `SpatialHash<T>::new(cell_size)` + `insert(id, aabb)` + `query(aabb)` + `query_unique` + `clear`. **NOT used by `PhysicsWorld`** (which uses Rapier's `DefaultBroadPhase`). | `spatial_hash.rs` |
| **`ProjectileKind`** | `#[non_exhaustive]` 2-variant enum: `Hitscan` (instant raycast) / `Kinematic` (gravity + drag + bounce + penetrate). | `projectile.rs:44-52` |
| **`ProjectileConfig`** | Spawn parameters: position, velocity, gravity_scale, drag, radius, max_lifetime, max_bounces, restitution, penetration, owner (`Option<u64>`), user_data. | `projectile.rs:55-84` |
| **`GravityZoneShape`** | Historical. The enum left with `gravity.rs` (#330). It is not a type in this crate. | removed `gravity.rs` |
| **`GravityZone`** | Historical. Zonal gravity left with `gravity.rs`. `PhysicsWorld.gravity` is the Rapier vector. | removed `gravity.rs` |
| **`BoneShape`** | `#[non_exhaustive]` 3-variant enum for ragdoll bones: `Capsule { radius, half_height }`, `Sphere { radius }`, `Box { half_extents }`. Each has `volume()` for mass distribution. | `ragdoll.rs:39-67` |
| **`WindZoneShape`** | `#[non_exhaustive]` 4-variant enum: `Global` (infinite), `Box { half_extents }`, `Sphere { radius }`, `Cylinder { radius, height }`. | `environment.rs:15-26` |
| **`WindType`** | `#[non_exhaustive]` 3-variant enum: `Directional`, `Vortex { tangential_speed, inward_pull, updraft }`, `Turbulent { intensity, frequency }`. | `environment.rs:35-56` |
| **`DebrisShape`** | Historical. The enum left with `destruction.rs`. It is not a type in this crate. | removed `destruction.rs` |
| **`ClothParticle`** | Verlet integration state per particle: `position`, `prev_position`, `acceleration`, `inv_mass` (0 = pinned), `pinned: bool`. | `cloth.rs:17-29` |
| **`PhysicsStepProfile`** | Per-step telemetry struct (`async-physics` feature only): `total_duration`, `broad_phase_duration`, `narrow_phase_duration`, `integration_duration`, `active_body_count`, `collision_pair_count`, `solver_iterations`. Percentage helpers: `broad_phase_percent` / `narrow_phase_percent` / `integration_percent`. | `async_scheduler.rs:17-74` |
| **`AsyncPhysicsScheduler`** | `{ thread_count, last_profile, enable_profiling }`. `with_threads(n)` constructor. Records step durations. Active only behind feature `async-physics`. | `async_scheduler.rs:77-98` |

### Terms to NOT confuse

- **Rapier `RigidBodyHandle` vs engine `BodyId`**: `RigidBodyHandle` is Rapier's internal generational index. `BodyId` is the engine-stable `u64` handle. Game code uses `BodyId`; only `PhysicsWorld` internals translate via `body_ids: HashMap<RigidBodyHandle, BodyId>` and `handle_of` accessor.
- **`SpatialHash` (in-crate) vs `DefaultBroadPhase` (Rapier)**: The in-crate `SpatialHash` is a standalone data structure with its own tests + doc-comments claiming "99.96% pair reduction." It is NOT used by `PhysicsWorld` — Rapier's `DefaultBroadPhase` is the actual broadphase. See §6 Conflict Map.
- **`PhysicsWorld::gravity` vs `PhysicsConfig::gravity`**: `PhysicsConfig::gravity` is the constructor parameter. `PhysicsWorld::gravity` is the Rapier vector consumed each step. `GravityManager` left with `gravity.rs` (#330).
- **`buoyancy_bodies` (per-body) vs `add_water_aabb` (volume)**: `add_buoyancy` (`lib.rs:1467`) stores volume and drag for one body. `add_water_aabb` (`lib.rs:1527`) calls `self.water.add_aabb` and is not a stub. `apply_buoyancy_forces` samples that volume only for bodies already in `buoyancy_bodies`, and the impulse multiplies `BuoyancyData.drag`. The AABB `linear_drag` is stored authoring data.
- **`break_destructible(id)` vs the removed `DestructionManager`**: `DestructionManager` is historical. `break_destructible` only calls `remove_body`. `PhysicsWorld` does not write `DestructionCommand`.

---

## 4. Cross-System Touchpoints

### Upstream (what feeds this system)

| Source system | Interface | Data | Notes |
|---|---|---|---|
| Game loop tick | `physics_world.step()` (`lib.rs:1065`) | None (uses internal state) | Caller-driven; one tick per `step()` call |
| Game logic | `physics_world.apply_force(id, force)`, `apply_impulse(id, impulse)`, `set_velocity(id, vel)`, `set_body_position(id, pos)` (`lib.rs:1133, :1141, :1156, :1702`) | `BodyId`, `Vec3` | Mutate body state before next step |
| Game logic | `physics_world.control_character(id, desired_move, dt, climb)` (`lib.rs:1292`) | `BodyId`, `Vec3`, `f32`, `bool` | Kinematic character path, called once per tick per character |
| Game logic | `physics_world.jump(id, height)` (`lib.rs:1284`) | `BodyId`, `f32` | Queues a jump via `jump_buffer_timer` + `pending_jump_velocity`; consumed on next `control_character` |
| Construction | `PhysicsWorld::new(Vec3)` or `PhysicsWorld::from_config(PhysicsConfig)` (`lib.rs:944, :984`) | `Vec3` gravity or full `PhysicsConfig` | Single owner; one `PhysicsWorld` per simulation domain |
| Construction | `add_dynamic_box(pos, half, mass, groups)`, `add_static_trimesh(verts, indices, groups)`, `add_character(pos, half)`, `create_ground_plane(half, friction)`, `add_destructible_box(pos, half, mass, health, break_impulse)` (`lib.rs:1220, :1199, :1244, :1184, :1666`) | Vec3 transforms, geometry, `Layers` | Returns `BodyId`; tags body kind |
| Construction | `add_joint(body1, body2, joint_type)` (`lib.rs:1807`) | `BodyId × BodyId × JointType` | Returns `JointId(0)` on failure |
| Construction | `add_buoyancy(body, volume, drag)` (`lib.rs:1467`) | `BodyId`, `f32`, `f32` | Caller must ensure body has positive mass |

### Downstream (what consumes this system's output)

| Consumer system | Interface | Data | Notes |
|---|---|---|---|
| `astraweave-gameplay` | `combat_physics::perform_attack_sweep` (`astraweave-gameplay/src/combat_physics.rs:36`) takes `&mut PhysicsWorld`; uses `raycast` + body queries | `&mut PhysicsWorld`, attacker/target IDs | The canonical production combat path. 12 tests in the same file exercise it. |
| `astraweave-gameplay` (mutation tests) | `astraweave-gameplay/src/mutation_tests.rs:2152-…` | `&mut PhysicsWorld` | 9 mutation-killing tests construct `PhysicsWorld::new(Vec3::new(0.0, -9.81, 0.0))` directly |
| `astraweave-npc` | `astraweave-npc/src/runtime.rs:6,21,81` — `pub phys: &'a mut PhysicsWorld` in `NpcManager` ctx, `spawn_from_profile(&mut PhysicsWorld, NpcProfile)` constructor | `&mut PhysicsWorld`, NPC config | Calls `control_character` with fixed `dt = 1.0/60.0` per `runtime.rs:33-34` (see `docs/architecture/ai_pipeline.md` §13.3 invariant N6) |
| `astraweave-scripting` | `world.get_resource::<PhysicsWorld>()` and `get_resource_mut::<PhysicsWorld>()` for collision events and spawned bodies. `PhysicsProxy` remains a type in `api.rs` and is not injected into `CScript` (#317). | ECS resource, not a script pointer | The integration does not enable `astraweave-physics/features = ["ecs"]`. `World::insert_resource` only requires `T: 'static + Send + Sync`. |
| `examples/combat_physics_demo`, `examples/fluids_demo`, `examples/nav_physics_bridge`, `examples/npc_town_demo`, `examples/physics_demo3d`, `examples/profiling_demo`, `examples/scripting_advanced_demo`, `examples/scripting_playground`, `examples/ui_controls_demo`, `examples/veilweaver_demo`, `examples/weaving_playground` | Direct `astraweave-physics = { path = "../../astraweave-physics" }` deps | Whole API | Example-level usage |
| Rendering / Transform | `astraweave-physics::ecs::sync_physics_to_transform_system` writes `astraweave-scene::Transform` from physics positions (`ecs.rs:33-83`) | `astraweave-scene::Transform` | **Feature-gated behind `ecs` feature; not enabled by any production consumer** (verified workspace grep 2026-05-12) |

### Bidirectional / Coupled

- **`PhysicsWorld` ↔ collision/contact event channels:** Step emits events via `ChannelEventCollector` into `collision_recv: rapier3d::crossbeam::channel::Receiver<CollisionEvent>` and `contact_force_recv: …<ContactForceEvent>` (`lib.rs:909-910, :963-964`). Caller is responsible for draining them — receivers are `unbounded` so unconsumed events accumulate in memory.
- **`PhysicsWorld` ↔ `QueryPipeline`:** `step_internal` passes `Some(&mut self.query_pipeline)` into `pipeline.step` (`lib.rs:1123`). Rapier refreshes that pipeline incrementally inside the step (`lib.rs:1128-1130`). `step_internal` does not call `query_pipeline.update`.
- **`astraweave-physics::ecs::PhysicsBodyComponent` ↔ entity `Transform`:** When the `ecs` feature is enabled, every entity bearing `PhysicsBodyComponent(body_id)` has its `Transform` overwritten each `SystemStage::PHYSICS` tick by `sync_physics_to_transform_system` (`ecs.rs:33-83`). Scale is preserved; translation + rotation come from physics.

---

## 5. Active File Map

### `astraweave-physics` — core simulation crate

| File | Role | Status | Notes |
|---|---|---|---|
| `astraweave-physics/src/lib.rs` | `PhysicsWorld`, `CharacterController`, `PhysicsConfig`, `BodyId`, `ActorKind`, `Layers`, `JointType`, `JointId`, `DebugLine`, `BuoyancyData`, `LineCollector`, step + raycast + character + joint + buoyancy + body-add APIs | Active | `#![forbid(unsafe_code)]` at line 1. The crate's central state-owning module. Workspace `rapier3d` enables `enhanced-determinism`. |
| `astraweave-physics/src/detmath.rs` | `sqrt`, `acos`, `sin`, `cos`, `atan2` via pure-Rust `libm` | Active | The traversal sim and the character controller call these instead of `f32` methods. |
| `astraweave-physics/src/traversal.rs` | Tick sim: ground, jump, roll, step, vault, mantle, hybrid climb, swim, slide, prone, wall-run, glide, ledge, shimmy. `replay_bytes` is the `traversal` case. | Active | Displacement is code-driven. `Climbability` flags and the collision-deviation lint live here. |
| `astraweave-physics/src/deformed.rs` | Seam-tolerant voxel probes, smoothed normals, and climb detach on `GeometryNotice`. | Active | Consumes main's `astraweave-destruction` `allows_climb` / `FractureFlags`. `deformed_step` takes `ClimbTick` (flags + tick) and does not allocate. |
| `astraweave-physics/build.rs` | Refuses `target-cpu=native` and the `fma` target feature | Active | Same guard as `aravath_runtime`. |
| `astraweave-physics/src/spatial_hash.rs` (1,038 LoC) | Standalone `SpatialHash<T>` + `AABB` grid-broadphase data structure | **Dormant** | Verified 2026-05-12: workspace grep for `use astraweave_physics::SpatialHash` or `use astraweave_physics::spatial_hash` outside the crate's own `src` + `tests` returned zero matches. The crate doc-comment at `lib.rs:25-26` advertises it as "Grid-based broadphase for O(n log n) collision culling (99.96% pair reduction vs brute-force)" but `PhysicsWorld` uses Rapier's `DefaultBroadPhase` (`lib.rs:904`), not `SpatialHash`. The module has dedicated tests (`tests/behavioral_correctness_tests.rs:542`, `tests/coverage_boost_tests.rs:552`, plus its own inline test module). |
| `astraweave-physics/src/async_scheduler.rs` (979 LoC) | `AsyncPhysicsScheduler`, `PhysicsStepProfile` (per-step telemetry) | Active (feature `async-physics`); dormant in production | Cargo.toml gates the entire module on `#[cfg(feature = "async-physics")]`. Verified 2026-05-12: only `astraweave-physics/Cargo.toml:62-64` (`physics_async` bench `required-features = ["async-physics"]`) enables the feature; no production consumer enables it. |
| `astraweave-physics/src/ecs.rs` (84 LoC) | `PhysicsPlugin` (`Plugin`), `PhysicsBodyComponent`, `physics_step_system`, `sync_physics_to_transform_system` | Active (feature `ecs`); dormant in production | Gated on `#[cfg(feature = "ecs")]`. Verified 2026-05-12: workspace grep for `astraweave-physics.*features.*ecs` or `astraweave-physics/features = ["ecs"]` returned zero matches in `.toml` files. No consumer enables the `ecs` feature. |
| `astraweave-physics/src/projectile.rs` (2,659 LoC) | `ProjectileManager`, `ProjectileConfig`, `Projectile`, `ProjectileKind`, `ExplosionConfig`, `ExplosionResult`, `FalloffCurve`, `ProjectileHit`, `ProjectileId`, `predict_trajectory`, `hitscan`, `update` with caller-provided `raycast_fn` | Active (module-level) | Independent of `PhysicsWorld` — caller provides a `raycast_fn: F` closure to `ProjectileManager::update`. Consumer integration left to game code. |
| `astraweave-physics/src/gravity.rs` | `GravityManager`, `GravityZone`, `GravityZoneShape` | **Removed** (historical) | Deleted in #330. Not a `pub mod`. `PhysicsWorld::step` still reads the Rapier gravity vector. |
| `astraweave-physics/src/ragdoll.rs` (3,062 LoC) | `Ragdoll`, `RagdollBuilder`, `BoneDef`, `BoneJointType`, `BoneShape`, `RagdollConfig`, `RagdollId`, `RagdollPresets`, `RagdollState` | Active (module-level) | `RagdollBuilder::build(&mut PhysicsWorld, spawn_pos)` is the Bridge into `PhysicsWorld`. Per `ragdoll.rs:25-28` doc-comment. |
| `astraweave-physics/src/vehicle.rs` (4,869 LoC) | `Vehicle`, `VehicleManager`, `VehicleConfig`, `WheelConfig`, `WheelPosition`, `WheelState`, `DrivetrainType`, `EngineConfig`, `FrictionCurve`, `TransmissionConfig`, `VehicleInput`, `VehicleId` | Active (module-level) | Raycast-suspension model (industry standard). Per `vehicle.rs:1-7` doc-comment. |
| `astraweave-physics/src/environment.rs` (2,263 LoC) | `EnvironmentManager`, `WindZone`, `WindZoneConfig`, `WindType`, `WindZoneShape`, `WindZoneId`, `WaterVolume`, `WaterVolumeId`, `GustEvent` | Active (module-level) | Separate from `PhysicsWorld::wind: Vec3` (a bare global wind vector on `PhysicsWorld` itself). |
| `astraweave-physics/src/destruction.rs` | `DestructionManager`, `Destructible`, `FracturePattern`, `Debris`, `DebrisShape` | **Removed** (historical) | Deleted. Not a `pub mod`. `process_destructible_hits` was an empty method on `PhysicsWorld` in `lib.rs`, not a symbol of this file. It is deleted. See the §6 row. `PhysicsWorld` does not write `DestructionCommand`. `break_destructible` only removes the Rapier body. Fracture is `astraweave-destruction`. |
| `astraweave-physics/src/cloth.rs` (4,359 LoC) | `Cloth`, `ClothManager`, `ClothCollider`, `ClothConfig`, `ClothId`, `ClothParticle`, `DistanceConstraint` | Active (module-level) | Verlet integration + distance constraints. Per `cloth.rs:1-7` doc-comment. |
| `astraweave-physics/src/mutation_tests.rs` (651 LoC) | Mutation-killing inline tests inside `#[cfg(test)] mod mutation_tests` | Active (test-only) | |
| `astraweave-physics/tests/*` (22 files) | `behavioral_correctness_tests`, `buoyancy_test`, `coverage_boost_tests`, `cross_subsystem_validation`, `debug_render_test`, `deformed_tick_alloc`, `determinism`, `ecs_integration_test`, `environment_tests`, `mutation_resistant_comprehensive_tests`, `mutation_resistant_tests`, `nan_infinity_tests`, `panic_safety_tests`, `phase1_verification`, `physics_core_tests`, `physics_laws_tests`, `projectile_tests`, `ragdoll_tests`, `spatial_hash_character_tests`, `traversal_replay`, `vehicle_tests`, `zero_alloc_step` | Active | `gravity_tests` is removed with `gravity.rs` |
| `astraweave-physics/benches/*` (8 files) | `alloc_measure` (`required-features = ["alloc-counter"]`), `character_controller`, `cloth`, `physics_async` (`required-features = ["async-physics"]`), `ragdoll`, `raycast`, `rigid_body`, `vehicle` | Active | `benches/destruction.rs` and `benches/gravity.rs` are **removed**. `physics_async` is the only consumer of `async-physics`. `alloc_measure` is the only consumer of `alloc-counter`. |

Public modules, in `lib.rs` declaration order: `deformed`, `traversal`, `async_scheduler` (feature `async-physics`), `ecs` (feature `ecs`), `spatial_hash`, `projectile`, `ragdoll`, `vehicle`, `environment`, `cloth`. Private modules: `detmath`, and `mutation_tests` under `cfg(test)`. `destruction` and `gravity` are not modules.

**Status definitions:**
- **Active**: Canonical, load-bearing, edit with care
- **Active (feature `X`)**: Compiles only when the named Cargo feature is enabled
- **Dormant**: Compiles but has no production consumers (verified workspace grep)
- **Removed (historical)**: The file is gone. The row records what used to live there.

---

## 6. Conflict Map / Residue

### Coexisting abstractions

| Abstraction | Files | Status | Disposition |
|---|---|---|---|
| `astraweave-physics::SpatialHash<T>` — in-crate grid broadphase | `spatial_hash.rs` (1,038 LoC) | Dormant | The lib.rs doc-comment at `:25-26` advertises this as the broadphase, but `PhysicsWorld` uses Rapier's `DefaultBroadPhase` (`lib.rs:904`) and `NarrowPhase` (`:905`). Verified 2026-05-12: zero external `use astraweave_physics::SpatialHash` imports. Whether to wire `SpatialHash` in or remove it is a decisional question — see §11. |
| Rapier's `DefaultBroadPhase` + `NarrowPhase` | `lib.rs:904-905` (struct fields) | Active | Canonical broadphase. Pulled in via `pub use rapier3d::prelude::{DefaultBroadPhase, NarrowPhase, ...}` at `lib.rs:55-105`. |
| `PhysicsWorld::wind: Vec3` (bare global) | `lib.rs:936` (struct field) | Active | Single global wind vector on `PhysicsWorld` itself. |
| `EnvironmentManager::WindZone` family | `environment.rs` (2,263 LoC) | Active (module-level) | Richer zonal wind system with `WindZoneShape` + `WindType` enums. Independent of `PhysicsWorld.wind`. |
| `PhysicsWorld::gravity: Vector<Real>` (single global) | `lib.rs:901` (struct field) | Active | Rapier consumes this each step (`:1112-1126`). |
| `GravityManager` + `GravityZone` (zonal/point attractors) | `gravity.rs` (removed) | **Removed** (historical) | Deleted in #330. `PhysicsWorld.gravity` is the Rapier vector. |
| `PhysicsWorld::add_destructible_box` (passthrough) | `lib.rs` | Active | Wraps `add_dynamic_box`; `_health`/`_break_impulse` parameters are underscored and ignored. |
| `DestructionManager` + `Destructible` + `FracturePattern` | `destruction.rs` (removed) | **Removed** (historical) | Deleted. `PhysicsWorld` does not write `DestructionCommand`. `break_destructible` only removes the Rapier body. Fracture is `astraweave-destruction`. |
| `process_destructible_hits` | was `lib.rs` | **Removed** | The stub is deleted. No symbol remains in `astraweave-physics`. |
| `benches/destruction.rs` | removed bench | **Removed** (historical) | The `[[bench]] name = "destruction"` entry is gone. The integer fracture bench is `astraweave-destruction/benches/destruction.rs`. |
| `PhysicsWorld::add_water_aabb` | `lib.rs:1527` | Active | Calls `self.water.add_aabb`. The box and density are live on `AnalyticWater`. Buoyancy impulses still require a `buoyancy_bodies` entry and use `BuoyancyData.drag`. The AABB `linear_drag` is stored and is not that drag. |
| `EnvironmentManager::WaterVolume` + `WaterVolumeId` | `environment.rs` | Active (module-level) | Separate volume manager. It is not `PhysicsWorld.water`. |
| `astraweave-physics::ecs::PhysicsPlugin` (`ecs` feature) | `ecs.rs` (84 LoC) | Dormant | Feature-gated; no production consumer enables `ecs` feature. The plugin is the designed ECS integration path. |
| `astraweave-gameplay::combat_physics::perform_attack_sweep` (direct `&mut PhysicsWorld`) | `astraweave-gameplay/src/combat_physics.rs` | Active | Bypasses ECS integration; takes raw `&mut PhysicsWorld` argument. The canonical production combat path. |
| `astraweave-physics::AsyncPhysicsScheduler` (`async-physics` feature) | `async_scheduler.rs` (979 LoC) | Dormant | Feature-gated; only the bench `physics_async` enables it (`Cargo.toml:62-64`). |
| Sync `PhysicsWorld::step` via Rapier's serial pipeline | `lib.rs:1065-1092, :1096-1131` | Active | Default path. Rapier may internally parallelize island solving if Rayon's global thread pool is available, but `enable_async_physics` is required to configure thread count and record `PhysicsStepProfile`. |

### Naming collisions

- **`broad_phase`**: In `PhysicsWorld.broad_phase: DefaultBroadPhase` (`lib.rs:904`), means Rapier's broadphase. In `spatial_hash.rs` doc-comment, refers to the dormant in-crate `SpatialHash` advertised as "broad-phase collision optimization." Two different things in the same crate.
- **`step` / `step_internal`**: `step` is the public entry point (`lib.rs:1065`); `step_internal` is the private body (`:1096`). `step` chooses between async and sync paths.
- **Wind**: `PhysicsWorld.wind: Vec3` is a bare global. `EnvironmentManager::WindZone` is zonal. Both exist in the same crate.
- **`add_water_aabb` vs `add_buoyancy`**: `add_water_aabb` (`lib.rs:1527`) registers the volume. `add_buoyancy` (`lib.rs:1467`) attaches volume and drag to one body. The impulse uses the body's drag.
- **`break_destructible` (`PhysicsWorld`) vs the removed `DestructionManager`**: `DestructionManager` is historical. `break_destructible` only calls `remove_body`. It does not fracture, spawn debris, or read health. `PhysicsWorld` does not write `DestructionCommand`.
- **`Layers` (bitflags, in-crate) vs Rapier's `Group`**: `Layers::DEFAULT | Layers::CHARACTER` is the engine-side bitset (`lib.rs:380-386`). Rapier's `InteractionGroups::new(Group::from_bits_truncate(layers.bits()), Group::ALL)` is the per-collider filter. Conversion happens at collider construction time inside `add_*` methods.
- **Two `RigidBodyHandle ↔ BodyId` maps**: `body_ids: HashMap<RigidBodyHandle, BodyId>` and `body_kinds: HashMap<RigidBodyHandle, ActorKind>` are parallel. The first translates handles to engine IDs; the second tracks actor kind per handle. Both have the same key set after `tag_body`.

### Known cognitive traps

- **Trap**: Reading the crate doc-comment at `lib.rs:25-26` ("`SpatialHash` — Grid-based broadphase for O(n log n) collision culling (99.96% pair reduction vs brute-force)") and assuming `PhysicsWorld` uses it.
  **What's actually true**: `PhysicsWorld` uses Rapier's `DefaultBroadPhase` (`lib.rs:904`). `SpatialHash` is a standalone data structure with its own tests but no production consumers. Verified 2026-05-12.

- **Trap**: Calling `add_water_aabb(min, max, density, linear_damp)` and expecting every body inside the box to float, or expecting `linear_damp` to be the impulse drag.
  **What's actually true**: `lib.rs:1527` stores the box on `AnalyticWater`. `apply_buoyancy_forces` samples it only for bodies already in `buoyancy_bodies`. The impulse multiplies `BuoyancyData.drag`. The AABB damp is authoring data.

- **Trap**: Reading `add_destructible_box(pos, half, mass, health, break_impulse)` and assuming `health` / `break_impulse` are tracked.
  **What's actually true**: `_health` and `_break_impulse` are ignored. The function calls `add_dynamic_box` and returns that `BodyId`. `destruction.rs` and `DestructionManager` are removed. Fracture is `astraweave-destruction`.

- **Trap**: Calling `physics_world.raycast(...)` BEFORE `physics_world.step()` and expecting it to reflect post-step geometry.
  **What's actually true**: `pipeline.step` refreshes the query pipeline incrementally (`lib.rs:1123`, comment at `:1128-1130`). `step_internal` does not call `query_pipeline.update`. Raycasts before `step()` see geometry from the previous frame's post-step state.

- **Trap**: Treating `PhysicsWorld::break_destructible(id)` as just a "mark for destruction" hook.
  **What's actually true**: It calls `remove_body` (`lib.rs:1680`), which removes the Rapier body and clears `body_ids`, `body_kinds`, `char_map`, `buoyancy_bodies`, and `climb_flags`. A later `handle_of(id)` returns `None`.

- **Trap**: Enabling the `ecs` feature on `astraweave-physics` and expecting it to wire automatically with `astraweave-ecs`.
  **What's actually true**: The `ecs` feature exists in `Cargo.toml:11` (`ecs = ["astraweave-ecs", "astraweave-scene"]`) and provides `PhysicsPlugin` (`ecs.rs:11-23`), but no production crate enables it. Production consumers (`astraweave-gameplay`, `astraweave-npc`) take `&mut PhysicsWorld` directly and call `step()` themselves.

- **Trap**: Calling `control_character(id, ..., dt, ...)` with a variable `dt`.
  **What's actually true**: The dt parameter IS used internally — `ctrl.jump_buffer_timer -= dt` (`lib.rs:1308`) and `ctrl.vertical_velocity -= 9.81 * ctrl.gravity_scale * dt` (`:1312`) — but `astraweave-npc/src/runtime.rs:33-34` hardcodes `dt = 1.0/60.0` regardless of variable game-loop dt. The function does not enforce or assume a fixed timestep at the call site.

- **Trap**: Reading `PhysicsWorld.wind: Vec3` (`lib.rs:936`) and assuming it integrates with `EnvironmentManager`.
  **What's actually true**: `PhysicsWorld.wind` is a bare global wind vector with no automatic integration into the step. `EnvironmentManager::WindZone` is a separate richer system. Neither feeds into the other automatically.

---

## 7. Decision Log

### Decision: Enable Rapier `enhanced-determinism` and route character transcendentals through `libm`
- **Date:** 2026-10-14
- **Status:** Accepted
- **Context:** Aravath's replay must match bit-for-bit on Linux and Windows. Rapier without `enhanced-determinism` uses the platform math library. The character controller also computed jump speed with `f32::sqrt` and slope with `f32::acos`.
- **Decision:** The workspace `rapier3d` dependency enables `enhanced-determinism`. `detmath` wraps `libm` for the jump impulse and the slope test. `build.rs` refuses `target-cpu=native` and the `fma` target feature.
- **Alternatives considered:** Leave Rapier on the platform libm and only wrap Aravath's own calls. That still lets the solver diverge across CRT implementations.
- **Consequences:** Every consumer of workspace `rapier3d` gets the deterministic solver. A build that opts into FMA or `target-cpu=native` fails in this crate.

### Decision: Wrap Rapier3D 0.22 behind `PhysicsWorld` rather than expose it directly
- **Date:** [Reasoning not recovered from available sources]
- **Status:** Accepted
- **Context:** Rapier exposes lifetime-heavy handles (`RigidBodyHandle`) and nalgebra vector types directly. Game code prefers stable opaque IDs and glam vectors.
- **Decision:** Define `BodyId: u64` as the engine-stable handle (`lib.rs:181`); maintain `body_ids: HashMap<RigidBodyHandle, BodyId>` and `body_kinds: HashMap<RigidBodyHandle, ActorKind>` (`lib.rs:911-912`); convert nalgebra ↔ glam at API boundaries via the `vector!`/`point!` macros (`:108`).
- **Alternatives considered:** [Reasoning not recovered]
- **Consequences:** Every `add_*` method translates parameters from glam to nalgebra; every accessor (`get_velocity`, `raycast`) translates back. Stable u64 handles survive across hot-reload + serialization paths.

### Decision: Use `#![forbid(unsafe_code)]` at crate level
- **Date:** [Reasoning not recovered]
- **Status:** Accepted
- **Context:** Engine-wide policy per CLAUDE.md is that all crates except the foundation (`ecs`, `math`, `core`, `sdk`) should forbid unsafe code; unsafe lives only in vetted, Miri-validated layers.
- **Decision:** Declare `#![forbid(unsafe_code)]` at `lib.rs:1`. All unsafe code is upstream in `rapier3d` and its dependencies.
- **Alternatives considered:** [Reasoning not recovered]
- **Consequences:** No SIMD intrinsics or raw FFI in `astraweave-physics`. Performance optimization must use safe Rust patterns + glam auto-vectorization + Rayon parallelism.

### Decision: Refresh the query pipeline incrementally inside `pipeline.step`
- **Date:** Revision 1.9 (2026-10-17)
- **Status:** Accepted
- **Context:** A second full `QueryPipeline::update` after Rapier's step rebuilt the QBVH and allocated every step.
- **Decision:** Pass `Some(&mut self.query_pipeline)` into `pipeline.step` (`lib.rs:1123`). Rapier calls `QueryPipeline::update_incremental`. `step_internal` does not call `query_pipeline.update` (`lib.rs:1128-1130`).
- **Alternatives considered:** A full `query_pipeline.update` after `pipeline.step` (rejected in revision 1.9 — allocates every step).
- **Consequences:** Raycasts within the same tick see post-step geometry without a second full query-pipeline rebuild.

### Decision: `step_internal` applies buoyancy forces BEFORE Rapier's step
- **Date:** [Reasoning not recovered]
- **Status:** Accepted
- **Context:** Buoyancy is a per-body force computed from `buoyancy_bodies: HashMap<BodyId, BuoyancyData>` and the water level. Rapier's integration step needs these forces as inputs.
- **Decision:** Call `self.apply_buoyancy_forces()` at `lib.rs:1110` before `self.pipeline.step(...)` at `:1112`.
- **Alternatives considered:** Apply after step (rejected — forces would be effectively delayed by one tick).
- **Consequences:** Buoyancy is integrated together with all other forces in the same Rapier solve.

### Decision: Provide `add_dynamic_box`, `add_static_trimesh`, `add_character`, `create_ground_plane`, `add_destructible_box` as primary body-add methods
- **Date:** [Reasoning not recovered]
- **Status:** Accepted
- **Context:** Game code rarely needs arbitrary shape combinations; common shapes are box, trimesh, character capsule, ground plane.
- **Decision:** Offer typed convenience constructors (`add_dynamic_box(pos, half, mass, groups) -> BodyId`, etc.) that wrap Rapier's `RigidBodyBuilder` + `ColliderBuilder` chains and call `self.tag_body(handle, ActorKind::X)`.
- **Alternatives considered:** [Reasoning not recovered — could have exposed Rapier's builders directly]
- **Consequences:** Common cases are one-line; uncommon shapes require dropping to Rapier's builders or extending the API. `add_destructible_box` reflects this evolved-over-time pattern by being a passthrough (`:1666-1675`).

### Decision: Three feature gates (`async-physics`, `profiling`, `ecs`) for optional capabilities
- **Date:** [Reasoning not recovered]
- **Status:** Accepted
- **Context:** Rayon (for async physics), Tracy (for profiling), and `astraweave-ecs` + `astraweave-scene` (for ECS integration) are heavy dependencies that not all consumers need.
- **Decision:** Gate behind Cargo features: `async-physics = ["rayon"]` (`Cargo.toml:9`), `profiling = [...]` (`:10`), `ecs = ["astraweave-ecs", "astraweave-scene"]` (`:11`).
- **Alternatives considered:** [Reasoning not recovered]
- **Consequences:** Default build is lean (Rapier + glam + bitflags + rustc-hash). None of the three features are enabled by any production consumer today (verified 2026-05-12).

### Decision: Use `rustc-hash::FxHashMap` (via `rustc-hash = "2.0"` dep at `Cargo.toml:39`) inside `SpatialHash`
- **Date:** "Phase B optimization" per `Cargo.toml:39` comment
- **Status:** Accepted (in `SpatialHash`, which is currently dormant)
- **Context:** Per inline `Cargo.toml:39` comment: "Phase B optimization: FxHashMap provides better performance (3.77ms vs 5.61ms with Tracy)"
- **Decision:** Depend on `rustc-hash` for the in-crate `SpatialHash` data structure.
- **Alternatives considered:** Default `std::collections::HashMap` (slower per the comment).
- **Consequences:** ~30% broadphase performance improvement in benchmarks. Note: because `SpatialHash` is dormant in production (see §6), this optimization is realized only in tests + benches.

---

## 8. Known Invariants

| # | Invariant | Checkable? | Enforced by |
|---|---|---|---|
| 1 | `BodyId(0)` is never returned from `add_*` methods (allocator starts at 1) | Yes (code) | `lib.rs:967, 1012`: `next_body_id: 1` initial; `:1059-1063` allocator increments after issue |
| 2 | `JointId(0)` is returned on `add_joint` failure (missing body) | Yes (code) | `lib.rs:1808-1813`: `Some(handle) else { return JointId(0); }` for both bodies |
| 3 | `step_internal` refreshes the query pipeline incrementally inside `pipeline.step` and does not call `query_pipeline.update` | Yes (code) | `lib.rs:1112-1130`: `pipeline.step` receives `Some(&mut self.query_pipeline)`; the following comment records `update_incremental` |
| 4 | `apply_buoyancy_forces` runs BEFORE `pipeline.step` | Yes (code) | `lib.rs:1110` precedes `:1112` |
| 5 | `add_character` always creates a `RigidBodyType::KinematicPositionBased` body, NOT dynamic | Yes (code) | `lib.rs:1251`: `RigidBodyBuilder::kinematic_position_based()` |
| 6 | `add_character` always inserts a `CharacterController` entry into `char_map` keyed by the new `BodyId` | Yes (code) | `lib.rs:1264-1280`: `self.char_map.insert(id, CharacterController { ... })` |
| 7 | `break_destructible(id)` calls `remove_body`, which removes the Rapier body and clears five maps: `body_ids`, `body_kinds`, `char_map`, `buoyancy_bodies`, and `climb_flags` | Yes (code) | `lib.rs:1698` calls `remove_body` at `lib.rs:1680` |
| 8 | `PhysicsConfig::default()` time_step = `1.0/60.0` (60 Hz target) | Yes (code) | `lib.rs:615` |
| 8b | `traversal::step` advances exactly one `TICK_DT` and does not read `Instant` | Yes (code) | `traversal.rs` `TICK_DT`; replay test `traversal_replay` |
| 9 | `PhysicsConfig::default()` gravity = `(0.0, -9.81, 0.0)` (Earth-like) | Yes (code) | `lib.rs:612` |
| 10 | `PhysicsConfig::default()` water_level = `f32::NEG_INFINITY` (water disabled by default) | Yes (code) | `lib.rs:616` |
| 11 | `PhysicsConfig::default()` ccd_enabled = `false`, max_ccd_substeps = `1` | Yes (code) | `lib.rs:613-614` |
| 12 | `Layers::DEFAULT = 0b01`, `Layers::CHARACTER = 0b10` (bitflags, distinct bits) | Yes (code) | `lib.rs:383-384`: `bitflags!` macro defines disjoint bits |
| 13 | `ActorKind` is `#[non_exhaustive]` with exactly 4 variants: Static / Dynamic / Character / Other | Yes (code) | `lib.rs:184-190`: `#[non_exhaustive] pub enum ActorKind { ... }` |
| 14 | `CharState` is `#[non_exhaustive]` with exactly 1 variant: Grounded | Yes (code) | `lib.rs:389-392` |
| 15 | `JointType` is `#[non_exhaustive]` with exactly 4 variants: Fixed / Revolute / Prismatic / Spherical | Yes (code) | `lib.rs:633-645` |
| 16 | `ProjectileKind` is `#[non_exhaustive]` with exactly 2 variants: Hitscan / Kinematic; default = Kinematic | Yes (code) | `projectile.rs:44-52` |
| 17 | `add_water_aabb` registers an AABB on `PhysicsWorld.water`. It is not a stub | Yes (code) | `lib.rs:1527` calls `self.water.add_aabb`. `AnalyticWater::sample` can return that box's top face and density. `apply_buoyancy_forces` uses the sample only for bodies in `buoyancy_bodies`, and the impulse multiplies `BuoyancyData.drag` |
| 18 | `PhysicsWorld` is `Send + Sync` (auto-derived) — must hold for use as `astraweave-ecs::World` resource | Yes (compile-time, transitively proven) | Verified 2026-05-12: `astraweave-ecs::World::get_resource<T>` / `insert_resource<T>` require `T: 'static + Send + Sync` (per `astraweave-ecs/src/lib.rs:466, 482, 486`). Multiple call sites compile: `astraweave-scripting/src/lib.rs:148, 336, 453, 506` (`world.get_resource::<PhysicsWorld>()`) and `astraweave-physics/tests/ecs_integration_test.rs:20` (`app.world.get_resource_mut::<PhysicsWorld>().unwrap()`). Therefore `PhysicsWorld` MUST be `Send + Sync`. The previous trace claim "Send but NOT Sync" was incorrect. |
| 19 | `PhysicsWorld` does not write `DestructionCommand`. `break_destructible` only removes the Rapier body | Yes | `break_destructible` calls `remove_body` and stops. It does not fracture, spawn debris, or read health. `process_destructible_hits` is deleted. |
| 20 | Crate uses `#![forbid(unsafe_code)]`; no unsafe blocks in any of the source files | Yes (compile-time + grep) | `lib.rs:1` |
| 21 | Rapier is built with `enhanced-determinism`, and the character jump impulse and slope angle use `libm` | Yes (Cargo.toml + `detmath.rs`) | Root `Cargo.toml` `rapier3d` features include `enhanced-determinism` (`simba/libm_force`, `parry3d/enhanced-determinism`). `jump` calls `detmath::sqrt`. The ground snap calls `detmath::acos`. `build.rs` rejects `target-cpu=native` and `fma`. |
| 22 | `PhysicsWorld::step` and `step_internal` do not read `GravityManager` | Yes | `gravity.rs` is removed (#330). `step` reads the Rapier vector on `PhysicsWorld`. There is no zone `HashMap` in this crate. |
| 23 | `apply_radial_impulse` writes only a finite linear impulse and returns the number of bodies that received one. A zero biased direction falls back to `Vec3::Y` via `normalize_or`. `distance > 0.001` is strict, so a body at exactly `0.001` uses the `+Y` fallback. Non-finite `center`, `radius`, `force`, or `upward_bias`, and any non-finite impulse, are skipped | Yes (code + tests) | `lib.rs` `apply_radial_impulse`. Regression tests lock the below-center `upward_bias == 0.5` `+Y` fallback, coincident center, the `distance == 0.001` threshold, the `distance == radius` exclusion, linear falloff scaling, skipped non-finite inputs with unchanged velocity, and repeatable velocity/transform. |

---

## 9. Performance & Resource Profile

### Hot paths

| Path | Frequency | Budget | Sensitivity |
|---|---|---|---|
| `PhysicsWorld::step` | 60 Hz (default) or game-loop tick rate | ~6.52 µs per tick on baseline workload (per `lib.rs:47-50` doc-comment) | Body count (Rapier scales O(n log n) via broadphase); contact pair count drives narrowphase; CCD substeps multiply cost when enabled |
| `PhysicsWorld::control_character` | 60 Hz × number of characters | ~114 ns per call (per `lib.rs:47` doc-comment) | Raycast cost for obstacle slide; ground detection |
| `PhysicsWorld::raycast` | On-demand (combat sweeps, NPC perception) | Single query: sub-µs typical, bounded by collider count | Long rays + dense scenes increase cost linearly |
| `apply_buoyancy_forces` | Every `step` (60 Hz) | Linear in `buoyancy_bodies.len()` | Each body adds a `Vec3` force; HashMap iteration cost |
| `QueryPipeline::update_incremental` | Every `step`, inside `pipeline.step` | Linear in moved colliders | `step_internal` does not run a second full `query_pipeline.update` |
| `RigidBodyBuilder::*` in `add_*` methods | At spawn time | Per-call, not in hot loop | Allocator-bound; per-body HashMap inserts |

Per the crate-level doc-comment at `lib.rs:45-50`:
- Character move: **114 ns**
- Full physics tick: **6.52 µs**
- Rigid body step: **2.97 µs**
- Spatial hash: **3.77 ms** (FxHashMap, vs 5.61 ms SipHash) — note this benchmark is on the dormant `SpatialHash` module, not the production broadphase

### Cold paths

| Path | Frequency | Budget |
|---|---|---|
| `add_dynamic_box` / `add_static_trimesh` / `add_character` | At spawn time | Looser budget; can afford HashMap inserts and Rapier builder chains |
| `break_destructible` | On destruction events | Looser budget; one body removal plus five map clears: `body_ids`, `body_kinds`, `char_map`, `buoyancy_bodies`, `climb_flags` |
| `add_joint` | At spawn time | Single `ImpulseJointSet::insert` after a `match joint_type` chain |
| `enable_ccd(id)` | On-demand toggle | Single `rb.enable_ccd(true)` |
| `set_body_position(id, pos)` | Editor-driven or scripted | Single `rb.set_translation` |
| `add_buoyancy` | At spawn time | Single `buoyancy_bodies.insert` |

### Resource ownership

| Resource | Owner | Lifetime | Access pattern |
|---|---|---|---|
| `RigidBodySet`, `ColliderSet`, `ImpulseJointSet`, `MultibodyJointSet` | `PhysicsWorld` (public fields) | `PhysicsWorld` lifetime | Mutated only during `step`, `add_*`, `break_destructible`, `set_*` |
| `PhysicsPipeline`, `IslandManager`, `DefaultBroadPhase`, `NarrowPhase`, `QueryPipeline`, `CCDSolver` | `PhysicsWorld` (public fields) | `PhysicsWorld` lifetime | Mutated during `step` |
| `ChannelEventCollector` + crossbeam channels (`collision_recv`, `contact_force_recv`) | `PhysicsWorld` | `PhysicsWorld` lifetime | Events emitted during `step`; caller drains via `try_recv` / `recv` |
| `body_ids`, `body_kinds`, `char_map`, `buoyancy_bodies`, `climb_flags` | `PhysicsWorld` | `PhysicsWorld` lifetime | Inserted on `add_*` or climb setup; `remove_body` clears all five |
| `DebugRenderPipeline` | `PhysicsWorld` (private field) | `PhysicsWorld` lifetime | Used by debug-render API; otherwise idle |

### Allocation profile

Per inline `lib.rs:1097-1099`: "Allocation-measurement instrumentation (audit 2026-04-17, open question #7). `physics.step.allocs` exposes whether Rapier3D's per-step allocation count grows with simulation time — the audit could not answer this statically." Verified 2026-05-12: the `alloc-counter` feature is declared at `Cargo.toml:17` (`alloc-counter = ["dep:astraweave-profiling", "astraweave-profiling/alloc-counter"]`) and the `alloc_measure` bench is gated on it at `Cargo.toml:78-81` (`[[bench]] name = "alloc_measure" / required-features = ["alloc-counter"]`). The crate also declares a `fast-alloc` feature at `Cargo.toml:20` (`fast-alloc = ["dep:astraweave-alloc", "astraweave-alloc/fast-alloc"]`) for bench-only mimalloc allocator swap (per inline `Cargo.toml:18-19` comment "Does nothing to the library itself").

---

## 10. Testing & Validation

- **Unit tests:** Inline `#[cfg(test)]` modules in every source file (e.g. `lib.rs:3207-…` `control_character_applies_gravity_when_not_climbing`, etc.). 651 LoC of dedicated `mutation_tests.rs` inside `src/`.
- **Integration tests:** 22 files in `astraweave-physics/tests/`. `gravity_tests` is removed with `gravity.rs`:
  - `behavioral_correctness_tests`, `buoyancy_test`, `coverage_boost_tests`, `cross_subsystem_validation`, `debug_render_test`, `deformed_tick_alloc`, `determinism`, `ecs_integration_test`, `environment_tests`, `mutation_resistant_comprehensive_tests`, `mutation_resistant_tests`, `nan_infinity_tests`, `panic_safety_tests`, `phase1_verification`, `physics_core_tests`, `physics_laws_tests`, `projectile_tests`, `ragdoll_tests`, `spatial_hash_character_tests`, `traversal_replay`, `vehicle_tests`, `zero_alloc_step`
- **Mutation testing:** Two mutation-resistant test files (`mutation_resistant_tests.rs`, `mutation_resistant_comprehensive_tests.rs`) plus the inline `src/mutation_tests.rs` (651 LoC). Status: included in workspace-wide mutation-testing campaign per CLAUDE.md (specific coverage stats out of scope for this trace).
- **Miri validation:** Not directly applicable — the crate uses `#![forbid(unsafe_code)]` so no unsafe blocks exist locally. Miri validation of upstream Rapier3D is out of scope.
- **Benchmarks:** 8 files in `astraweave-physics/benches/`. `benches/destruction.rs` and `benches/gravity.rs` are removed:
  - `alloc_measure` (allocation profiling)
  - `character_controller`, `cloth`, `ragdoll`, `raycast`, `rigid_body`, `vehicle`. `raycast_with_and_without_normal` steps once after inserting the ground so `QueryPipeline` is not empty.
  - `physics_async` (`required-features = ["async-physics"]`, the only consumer of the async feature)
- **NaN/Infinity safety tests:** `tests/nan_infinity_tests.rs` exercises pathological inputs to verify no panics or NaN-propagation through the API
- **Panic safety tests:** `tests/panic_safety_tests.rs` exercises invalid `BodyId` / `JointId` cases to verify graceful failure (no panics)
- **Determinism tests:** `tests/determinism.rs` exercises reproducibility (same seed + same inputs → same outputs). As of 1.4 the solver is Rapier's `enhanced-determinism` build. The Aravath golden replay (`.github/workflows/aravath-determinism.yml`) is the cross-machine check.
- **Cross-subsystem validation:** `tests/cross_subsystem_validation.rs` exercises interactions between subsystems (e.g. projectile + character)
- **Manual validation:** Examples (`physics_demo3d`, `combat_physics_demo`, `npc_town_demo`, `veilweaver_demo`, etc.) provide visual playthrough validation

---

## 11. Open Questions / Parked Decisions

- **`SpatialHash` module — wire in or remove?** [Decisional / factual, **enriched 2026-05-12 deep investigation**.] Factual state (re-verified 2026-05-12): the `spatial_hash.rs` module (1,038 LoC) defines a complete grid-broadphase data structure with `AABB` + `SpatialHash<T>` and is advertised in the crate-level doc-comment at `lib.rs:25-26` as the broadphase. Workspace grep for `use astraweave_physics::SpatialHash` or `use astraweave_physics::spatial_hash` outside the crate's own `src` + `tests` returned zero matches. `PhysicsWorld` uses Rapier's `DefaultBroadPhase` (`lib.rs:904`). **Test surface is more extensive than previously documented:** 4 test files reference `SpatialHash` — `tests/behavioral_correctness_tests.rs` (3+ tests including `test_spatial_hash_no_false_negatives` at `:542`, `test_spatial_hash_no_false_positives` at `:574`, `test_mutation_spatial_hash_cell_boundary` at `:815`), `tests/coverage_boost_tests.rs:552-…` (`spatial_hash_coverage` mod with multiple tests), `tests/cross_subsystem_validation.rs:13, :280-…` (including `test_spatial_hash_with_multiple_physics_objects` and `test_spatial_hash_determinism`), and `tests/spatial_hash_character_tests.rs` (33 `#[test]` attributes total, mixed with character_controller tests — first ~20 are SpatialHash + AABB tests at lines `:18-:240`). **No dedicated benchmark file:** workspace grep for `SpatialHash\|spatial_hash` in `benches/*.rs` returned zero matches; the previous trace claim about `benches/raycast.rs` mentioning spatial-hash patterns was incorrect (`grep -c "SpatialHash\|spatial_hash" benches/raycast.rs` returned `0`). The "3.77 ms vs 5.61 ms" comparison cited at `lib.rs:50` and `Cargo.toml:39` was a Phase B measurement preserved in code comments, not an ongoing bench harness. Whether to wire `SpatialHash` into `PhysicsWorld` (replacing or supplementing `DefaultBroadPhase`), expose it as a public utility for external broadphase needs, or remove it is undecided. The doc-comment claim "99.96% pair reduction vs brute-force" is sourced from the Phase B comment, not from a currently-running bench.
- **`async-physics` feature — production-wire or experimental?** [Decisional.] Factual: the `async-physics` feature gates `AsyncPhysicsScheduler` + `PhysicsStepProfile` + `enable_async_physics` (`lib.rs:1029-1046`). Verified 2026-05-12: only `astraweave-physics/Cargo.toml:62-64` (the `physics_async` bench) enables it. No production consumer sets `features = ["async-physics"]`. The scheduler integrates by recording telemetry inside the existing `step()` path; Rapier itself uses Rayon's global thread pool when available (per inline comment at `lib.rs:1071-1073`). Whether to enable the feature by default, make it on-by-default opt-out, or keep as opt-in experimental is undecided.
- **`ecs` feature — production-wire `PhysicsPlugin` or rely on direct `&mut PhysicsWorld` passthrough?** [Decisional, **enriched 2026-05-12 deep investigation**.] Factual: `PhysicsPlugin` exists in `ecs.rs:11-23` and registers `physics_step_system` + `sync_physics_to_transform_system` on `SystemStage::PHYSICS`. Verified 2026-05-12: no production consumer enables `features = ["ecs"]` (workspace grep for `astraweave-physics.*features.*ecs` in `.toml` files returned zero matches outside the physics crate's own declaration at `Cargo.toml:11`). **Three de facto consumer patterns exist today:** (a) Direct `&mut PhysicsWorld` passthrough — `astraweave-gameplay::combat_physics::perform_attack_sweep` (`combat_physics.rs:36`), `astraweave-npc::NpcManager` (`runtime.rs:21`). (b) ECS-resource pattern WITHOUT the `ecs` feature — `astraweave-scripting/src/lib.rs:148, 336, 453, 506` uses `World::insert_resource(physics)` + `get_resource::<PhysicsWorld>()` which works because `World::*_resource<T>` only requires `T: 'static + Send + Sync`, NOT the physics-side `ecs` feature. (c) The designed `PhysicsPlugin` path — gated on the `ecs` feature, exercised only by `tests/ecs_integration_test.rs:1` (which declares `#[cfg(feature = "ecs")]`). The decisional question is whether to migrate (a) and (b) onto (c), keep all three patterns in parallel, or formalize (b) as a documented third pattern.
- **`add_water_aabb`.** [Closed 2026-10-21.] `lib.rs:1527` calls `self.water.add_aabb(min, max, density, linear_damp)`. The empty body is gone. `AnalyticWater::sample` can return that box. `apply_buoyancy_forces` still iterates only `buoyancy_bodies`, and the impulse uses `BuoyancyData.drag`. `EnvironmentManager::WaterVolume` stays a separate manager.
- **`add_destructible_box` — passthrough.** [Closed as a passthrough, 2026-10-21.] `add_destructible_box` ignores `_health` and `_break_impulse` and calls `add_dynamic_box`. `DestructionManager`, `destruction.rs`, `process_destructible_hits`, and `benches/destruction.rs` are removed. `PhysicsWorld` does not write `DestructionCommand`. `break_destructible` only removes the Rapier body. Fracture is `astraweave-destruction`. `examples/physics_demo3d` key M still only deletes a body. That window is deferred in #411.
- **`PhysicsWorld.wind: Vec3` vs `EnvironmentManager::WindZone` — unify or document parallel intent?** [Decisional / factual.] Factual: `PhysicsWorld.wind: Vec3` (`lib.rs:936`) is a bare global wind vector. `EnvironmentManager::WindZone` (`environment.rs`, 2,263 LoC) is a zonal wind system with shape + type variants. The two are not integrated. Whether to drive `PhysicsWorld.wind` from `EnvironmentManager`, keep them parallel, or remove the bare field is undecided.
- **`PhysicsWorld.gravity` vs zonal `GravityManager`.** [Closed 2026-10-16, #330.] `astraweave-physics/src/gravity.rs` is deleted. #336 is closed. `PhysicsWorld::step` still reads the Rapier vector. Cell acceleration is `astraweave_weaving::gravity_mm_s2` of the zone's milli-g, sampled by `LocalSim`. Older paragraphs in this trace that cite `gravity.rs` describe the removed file.
<!-- Question "process_destructible_hits no-op — vestigial?" closed 2026-10-21. The function is deleted. Invariant 19: PhysicsWorld does not write DestructionCommand. break_destructible only removes the Rapier body. -->
<!-- Question "Send + Sync story for PhysicsWorld" closed via deep investigation 2026-05-12. Resolution: PhysicsWorld is `Send + Sync` (auto-derived) — compile-time-proven by multiple call sites including `astraweave-scripting/src/lib.rs:148, 336, 453, 506` and `astraweave-physics/tests/ecs_integration_test.rs:20`, all of which invoke `World::get_resource<PhysicsWorld>` / `get_resource_mut` (which require `T: 'static + Send + Sync` per `astraweave-ecs/src/lib.rs:466, 482, 486`). Resolution captured in §8 Invariant 18. -->

- **`astraweave-physics::ecs::PhysicsBodyComponent.0` is `BodyId` (`u64`) wrapped in tuple struct — match `astraweave-ecs` patterns?** [Factual / decisional.] `ecs.rs:8` defines `pub struct PhysicsBodyComponent(pub BodyId)`. The pub-tuple-struct pattern is consistent with simple ECS component conventions. Whether to add helper methods, `Display` impl, or migrate to a richer component shape is undecided.
- **Per-step allocation count.** Closed on `f2075426` (#350). A settled `PhysicsWorld::step` allocates nothing: the vendored `rapier3d` 0.22 returns the modified-collider buffer, and the step does not follow that with a full `QueryPipeline::update`. `one_physics_step_allocates_nothing` stays at 0. Vendoring is the current choice. An in-house physics engine is not planned work. #262 stays open.

---

## 12. Maintenance Notes

**Revision 1.20 (2026-12-25):** `alloc_measure` is `Cargo.toml:78-81`. The `physics_async` bench is `Cargo.toml:62-64`. `last_verified_commit` names the commit whose published trace matches this revision.

**Revision 1.19 (2026-12-25):** `step_internal` refreshes the query pipeline incrementally inside `pipeline.step` and does not call `query_pipeline.update`. `mutation_tests.rs` is 651 LoC. The crate has 22 test files, 8 benches, and 16 consumer Cargo deps. `apply_radial_impulse` keeps the strict `distance > 0.001` fallback. §1 counts `lib.rs` at 5,999 LoC and the 12 sources at 26,915.

**Revision 1.18 (2026-12-24):** Invariant 23: `apply_radial_impulse` falls back to `Vec3::Y` when the biased direction is zero, skips non-finite `center`/`radius`/`force`/`upward_bias` and non-finite impulses, and returns the count of bodies that received a finite impulse.

**Revision 1.17 (2026-10-21):** §1 line counts are the `d0539b08` `wc -l` (12 sources, 26,624 lines, excluding `mutation_tests.rs`). `lib.rs` is 5,708. `environment.rs` is 2,263. `apply_buoyancy_forces` is line 1467. `remove_body` is line 1652. §1 no longer lists `process_destructible_hits` as a symbol of `destruction.rs`.

**Revision 1.16 (2026-10-21):** The §5 row for removed `destruction.rs` no longer lists `process_destructible_hits`. That name was an empty `PhysicsWorld` method in `lib.rs`. The §6 row already records that.

**Revision 1.15 (2026-10-21):** `add_water_aabb` is not a stub. `lib.rs:1522` registers an AABB on `AnalyticWater`. Invariant 17, the §6 row, the §11 question, and Appendix A items 4 and 5 match that. Invariant 7 and Appendix A item 11: `remove_body` clears five maps, including `climb_flags`.

**Revision 1.14 (2026-10-21):** §5 matches the `pub mod` list. `destruction.rs`, `DestructionManager`, `process_destructible_hits`, and `benches/destruction.rs` are removed (historical), as is `gravity.rs`. Invariant 19: `PhysicsWorld` does not write `DestructionCommand`. `break_destructible` only removes the Rapier body.

**Revision 1.13 (2026-10-21):** Deleted the dormant float `destruction.rs` manager and `process_destructible_hits`. Piece count and break strength stay on `astraweave-destruction` (`planar_children`, `BreakRule::stone`). `break_destructible` still calls `remove_body`. The render path is unchanged.

**Update this doc when:**
- A new variant is added to any `#[non_exhaustive]` enum: `ActorKind`, `CharState`, `JointType`, `ProjectileKind`, `BoneShape`, `WindZoneShape`, `WindType` (touch §3 vocabulary + §8 invariants). `GravityZoneShape` and `DebrisShape` are removed.
- A new `add_*` body-creation method is added to `PhysicsWorld` (touch §4 upstream interfaces + §5 file map + §8 invariants if a new actor-kind tagging behavior is introduced)
- The order of operations inside `step_internal` changes (touch §2.1 pipeline + §7 decision log if rationale changes)
- A new feature gate is added to `Cargo.toml` (touch §5 file map status + §11 if production wiring is in question)
- `SpatialHash` is wired into `PhysicsWorld` or removed (touch §5 status + §6 conflict map + §11 closure)
- `async-physics` or `ecs` features gain production consumers (touch §5 status + §11 closure)
- A new consumer crate adds an `astraweave-physics` dep (touch §4 downstream table + §5 file map)
- `add_water_aabb` sampling or the buoyancy impulse changes (touch §6 and invariant 17). `process_destructible_hits` is already removed.
- Rapier3D is upgraded to a new major version (touch §1 status + crate-level doc-comment + every public re-export at `lib.rs:55-105`)

**Verification process:**
- Spot-check §2 pipelines against `step`, `step_internal`, `control_character`, `raycast`, `add_*` in `lib.rs`
- Verify the file map in §5 against `Cargo.toml` + the `pub mod` declarations in `lib.rs`
- Verify invariants in §8 against the cited line numbers
- Run `cargo test -p astraweave-physics --tests` (default features) and `cargo test -p astraweave-physics --tests --features async-physics,profiling,ecs` for the feature-gated suite
- Run `cargo bench -p astraweave-physics` for performance regression detection
- Update the metadata commit hash and date

---

## Appendix A: Quick reference for agents

**If you're working on this system, remember:**

1. **`PhysicsWorld` is the single mutable owner.** All add/remove/step/query operations require `&mut PhysicsWorld`. Game code stores `BodyId: u64` (NOT Rapier `RigidBodyHandle`).
2. **`pipeline.step` refreshes `query_pipeline` incrementally.** `step_internal` does not call `query_pipeline.update`. Raycasts within the same tick see post-step geometry (`lib.rs:1123`, `:1128-1130`).
3. **`SpatialHash` is dormant.** The crate doc-comment advertises it as the broadphase but `PhysicsWorld` uses Rapier's `DefaultBroadPhase`. Do not assume `SpatialHash` is in the live path.
4. **`add_water_aabb` registers a water volume** at `lib.rs:1527` (`self.water.add_aabb`). It is not a stub. The `_health` and `_break_impulse` params of `add_destructible_box` are still ignored. `process_destructible_hits` is removed. `break_destructible` only calls `remove_body`.
5. **`add_buoyancy` stores per-body volume and drag.** `add_water_aabb` supplies the box and density that `water.sample` can return. The impulse multiplies `BuoyancyData.drag`, not the AABB's stored damp. `EnvironmentManager::WaterVolume` is a separate manager.
6. **`PhysicsWorld.wind: Vec3` and `EnvironmentManager::WindZone` are parallel systems**, not unified. `GravityManager` left with `gravity.rs` (#330). `PhysicsWorld.gravity` is the Rapier vector.
7. **All AI/game-loop callers pass fixed `dt = 1.0/60.0` to `control_character`.** The function uses `dt` internally for timer + gravity updates, but `astraweave-npc/src/runtime.rs:33-34` hardcodes the value. Variable-dt callers must call themselves at game-tick rate.
8. **All event channels (`collision_recv`, `contact_force_recv`) are unbounded.** Unconsumed events accumulate in memory; drain them every tick.
9. **`#![forbid(unsafe_code)]` is enforced at crate level.** No SIMD intrinsics or raw FFI here; rely on glam auto-vectorization + Rapier's internal optimizations.
10. **All `#[non_exhaustive]` enums are forward-compatible.** Adding a variant within the crate works; external matches must include a wildcard arm. Adding a variant to `ActorKind`, `CharState`, `JointType`, `ProjectileKind`, `BoneShape`, `WindZoneShape`, or `WindType` requires touching dispatch + dependents per CLAUDE.md Integration Completeness #2. `GravityZoneShape` and `DebrisShape` left with the removed `gravity.rs` and `destruction.rs`.
11. **`break_destructible(id)` calls `remove_body`.** That deletes the Rapier body and clears five maps: `body_ids`, `body_kinds`, `char_map`, `buoyancy_bodies`, and `climb_flags`. Subsequent `handle_of(id)` returns `None`.
12. **Five feature gates exist but none are production-wired today**: `async-physics`, `profiling`, `ecs`, `alloc-counter`, `fast-alloc`. The first three are designed (`AsyncPhysicsScheduler`, Tracy spans, `PhysicsPlugin`); the last two are bench-only (`alloc_measure` bench `required-features`, `fast-alloc` for benchmark allocator swap). Production wiring of any of them is undecided.

**Files you'll most likely touch:**

- `astraweave-physics/src/lib.rs` — `PhysicsWorld` + `CharacterController` + core APIs
- `astraweave-physics/src/projectile.rs` / `ragdoll.rs` / `vehicle.rs` / `environment.rs` / `cloth.rs` — per-subsystem managers. `gravity.rs` and `destruction.rs` are removed.
- `astraweave-gameplay/src/combat_physics.rs` — canonical production combat sweep using `&mut PhysicsWorld`

**Files you should NOT touch without strong reason:**

- `astraweave-physics/src/spatial_hash.rs` — dormant in production; wiring it in is an architectural decision (see §11)
- `astraweave-physics/src/async_scheduler.rs` — feature-gated and dormant
- `astraweave-physics/src/ecs.rs` — feature-gated and dormant; production uses direct `&mut PhysicsWorld`
- Rapier3D's `pub use` block at `lib.rs:55-105` — explicit re-exports; an upgrade of Rapier requires coordinated changes across the entire workspace

**Common mistakes when changing this system:**

- **Assuming `SpatialHash` is wired in.** It isn't. The lib.rs doc-comment is aspirational. Don't extend `SpatialHash` thinking it affects production performance.
- **Calling `add_water_aabb` and expecting every body in the box to float.** The box is registered. Buoyancy still needs `add_buoyancy`, and the impulse uses that body's drag.
- **Forgetting to drain `collision_recv` + `contact_force_recv`.** Unbounded channels grow forever.
- **Adding a variant to a `#[non_exhaustive]` enum without checking dispatch.** Match arms in subsystems (e.g. `add_joint` matching `JointType`) need updates.
- **Trying to share `PhysicsWorld` across threads.** Even if `Send + Sync` auto-derive permits it, the API requires exclusive `&mut` access for the entire `step` + `add_*` + `set_*` surface.
- **Mixing `BodyId(0)` with valid IDs.** `BodyId(0)` is the "invalid" sentinel for `JointId` failures; treat zero-ID returns as errors.

---

## Appendix B: Historical context

The crate wraps Rapier3D — the de-facto Rust physics engine — to provide engine-stable handles and glam-native types. Two recurring patterns shape the trace:

1. **Subsystem proliferation pre-dating integration.** The crate still has projectile, ragdoll, vehicle, environment, and cloth managers. Gravity zones and the float destruction manager are removed. The remaining managers were developed as self-contained modules, and most are not wired into `PhysicsWorld`'s step. Per the documented performance numbers (114 ns character move, 6.52 µs step, etc.) the core has been profile-optimized.

2. **In-house broadphase vs Rapier broadphase.** The `SpatialHash` module (1,038 LoC, FxHashMap-optimized per the `Cargo.toml:39` "Phase B" comment) was authored as an alternative or supplement to Rapier's broadphase. The crate-level doc-comment at `lib.rs:25-26` advertises it as the broadphase, but the actual implementation in `PhysicsWorld` uses `DefaultBroadPhase` from Rapier directly. Whether `SpatialHash` is intended as a future replacement, a supplemental high-coherency tier, or vestigial is recorded as an Open Question in §11.

3. **Incremental query-pipeline refresh.** `pipeline.step` receives `Some(&mut self.query_pipeline)` (`lib.rs:1123`). The comment at `lib.rs:1128-1130` records that Rapier already calls `QueryPipeline::update_incremental`, and that a second full `update` would allocate every step.
