//! AstraWeave ECS — Production-grade, AI-native ECS for game development.

use std::any::TypeId;
use std::collections::{BTreeMap, HashMap};

#[cfg(feature = "profiling")]
use astraweave_profiling::span;

use crate::blob_vec::BlobVec;
use crate::component_meta::ComponentMeta;
use crate::sparse_set::SparseSet;
use crate::{Component, Entity};

/// Unique identifier for an archetype (set of component types)
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct ArchetypeId(u64);

/// Rejection reasons for BlobVec archetype construction and raw insertion.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArchetypeBlobError {
    /// A signature `TypeId` has no matching `ComponentMeta`.
    MissingComponentMeta { type_id: TypeId },
    /// A `ComponentMeta` was stored under a `TypeId` it was not created for.
    MismatchedComponentMeta { key: TypeId, meta_type_id: TypeId },
    /// The archetype is using Box storage, not BlobVec storage.
    NotBlobStorage,
    /// The raw component slice does not cover the archetype signature.
    IncompleteComponents,
    /// The raw component slice repeats a `TypeId`.
    DuplicateTypeId { type_id: TypeId },
    /// The raw component slice names a `TypeId` that is not in the signature.
    UnknownComponent { type_id: TypeId },
    /// A raw component pointer was null.
    NullComponentPointer { type_id: TypeId },
    /// A raw component pointer was not aligned for its `ComponentMeta` layout.
    MisalignedComponentPointer { type_id: TypeId },
    /// The signature is not a strictly sorted unique `TypeId` list.
    InvalidSignature,
    /// The live signature no longer matches the BlobVec columns created at construction.
    SignatureColumnMismatch,
    /// The entity is already present in this archetype.
    DuplicateEntity,
    /// Packed entity tables and BlobVec columns are not the same length.
    TableDesync,
}

impl std::fmt::Display for ArchetypeBlobError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::MissingComponentMeta { type_id } => {
                write!(f, "missing ComponentMeta for signature type {type_id:?}")
            }
            Self::MismatchedComponentMeta { key, meta_type_id } => write!(
                f,
                "ComponentMeta type {meta_type_id:?} does not match map key {key:?}"
            ),
            Self::NotBlobStorage => {
                write!(f, "operation requires a BlobVec archetype")
            }
            Self::IncompleteComponents => {
                write!(
                    f,
                    "raw component slice does not cover every signature TypeId"
                )
            }
            Self::DuplicateTypeId { type_id } => {
                write!(f, "raw component slice repeats TypeId {type_id:?}")
            }
            Self::UnknownComponent { type_id } => {
                write!(
                    f,
                    "raw component slice contains TypeId {type_id:?} that is not in the signature"
                )
            }
            Self::NullComponentPointer { type_id } => {
                write!(f, "raw component pointer for {type_id:?} is null")
            }
            Self::MisalignedComponentPointer { type_id } => {
                write!(
                    f,
                    "raw component pointer for {type_id:?} is misaligned for its layout"
                )
            }
            Self::InvalidSignature => {
                write!(
                    f,
                    "blob archetype signature must be a strictly sorted unique TypeId list"
                )
            }
            Self::SignatureColumnMismatch => {
                write!(
                    f,
                    "live archetype signature does not match the BlobVec columns created at construction"
                )
            }
            Self::DuplicateEntity => {
                write!(f, "entity is already present in this archetype")
            }
            Self::TableDesync => {
                write!(
                    f,
                    "packed entity tables and BlobVec columns are not the same length"
                )
            }
        }
    }
}

impl std::error::Error for ArchetypeBlobError {}

/// Rolls back a raw insert if `clone_fn` panics before the entity tables grow.
struct RawInsertRollback<'a> {
    archetype: &'a mut Archetype,
    entity: Entity,
    keep_len: usize,
    armed: bool,
}

#[cfg(test)]
thread_local! {
    /// `(entities.len(), entity_index contains the inserting entity)` at clone start.
    static RAW_INSERT_CLONE_START: std::cell::Cell<Option<(usize, bool)>> =
        const { std::cell::Cell::new(None) };
    static RAW_INSERT_GREW_ENTITY_TABLES: std::cell::Cell<bool> =
        const { std::cell::Cell::new(false) };
}

#[cfg(test)]
fn record_raw_insert_clone_start(entities_len: usize, index_has_entity: bool) {
    RAW_INSERT_CLONE_START.with(|slot| slot.set(Some((entities_len, index_has_entity))));
}

#[cfg(test)]
fn record_raw_insert_entity_grow() {
    RAW_INSERT_GREW_ENTITY_TABLES.with(|slot| slot.set(true));
}

impl Drop for RawInsertRollback<'_> {
    fn drop(&mut self) {
        if self.armed {
            self.archetype
                .rollback_uncommitted_raw_insert(self.entity, self.keep_len);
        }
    }
}

impl Drop for Archetype {
    fn drop(&mut self) {
        // HashMap drop order is not stable. Clear blob columns in TypeId order
        // so remaining component Drop follows the same sequence as removal.
        if let Some(blobs) = self.blob_components.as_mut() {
            for ty in sorted_type_ids(blobs.keys().copied()) {
                if let Some(blob) = blobs.get_mut(&ty) {
                    blob.clear();
                }
            }
        }
    }
}

fn sorted_type_ids(keys: impl IntoIterator<Item = TypeId>) -> Vec<TypeId> {
    let mut keys: Vec<TypeId> = keys.into_iter().collect();
    keys.sort_unstable();
    keys
}

fn validate_canonical_signature(signature: &ArchetypeSignature) -> Result<(), ArchetypeBlobError> {
    // `ArchetypeSignature.components` is public, so a caller can skip
    // `ArchetypeSignature::new` and supply duplicates or an unsorted list.
    // `contains` uses `binary_search`, and blob columns are keyed by `TypeId`,
    // so construction and raw insertion require the canonical shape.
    if signature
        .components
        .windows(2)
        .any(|pair| pair[0] >= pair[1])
    {
        return Err(ArchetypeBlobError::InvalidSignature);
    }
    Ok(())
}

fn validate_blob_metas(
    signature: &ArchetypeSignature,
    metas: &HashMap<TypeId, ComponentMeta>,
) -> Result<(), ArchetypeBlobError> {
    validate_canonical_signature(signature)?;
    // HashMap iteration order is not stable. Report the lowest mismatched key.
    for key in sorted_type_ids(metas.keys().copied()) {
        if let Some(meta) = metas.get(&key) {
            if meta.type_id() != key {
                return Err(ArchetypeBlobError::MismatchedComponentMeta {
                    key,
                    meta_type_id: meta.type_id(),
                });
            }
        }
    }
    for ty in &signature.components {
        match metas.get(ty) {
            Some(meta) if meta.type_id() == *ty => {}
            Some(meta) => {
                return Err(ArchetypeBlobError::MismatchedComponentMeta {
                    key: *ty,
                    meta_type_id: meta.type_id(),
                });
            }
            None => {
                return Err(ArchetypeBlobError::MissingComponentMeta { type_id: *ty });
            }
        }
    }
    Ok(())
}

/// Describes the component layout of an archetype
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct ArchetypeSignature {
    /// Sorted list of component TypeIds for deterministic comparison
    pub components: Vec<TypeId>,
}

impl ArchetypeSignature {
    pub fn new(mut components: Vec<TypeId>) -> Self {
        components.sort_unstable();
        components.dedup();
        Self { components }
    }

    pub fn contains(&self, ty: TypeId) -> bool {
        self.components.binary_search(&ty).is_ok()
    }

    pub fn len(&self) -> usize {
        self.components.len()
    }

    pub fn is_empty(&self) -> bool {
        self.components.is_empty()
    }
}

/// Archetype storage: all entities with the same component signature
///
/// # Storage Modes
///
/// The archetype supports two storage modes for backward compatibility:
///
/// 1. **Box Mode** (legacy): Uses `Vec<Box<dyn Any>>` for each component column.
///    - Higher overhead due to heap indirection and virtual dispatch
///    - Used when component metadata is not available
///
/// 2. **BlobVec Mode** (optimized): Uses contiguous `BlobVec` for each column.
///    - Zero heap indirection, cache-friendly iteration
///    - Requires `ComponentMeta` to be provided at archetype creation
///
/// The `uses_blob` flag indicates which mode is active.
///
/// # Performance Note (Lazy Initialization)
///
/// BlobVec fields (`blob_components`, `component_metas`) use `Option` for lazy
/// initialization. This avoids HashMap allocation overhead in Box mode, which
/// is critical for spawn/despawn performance (previous regression: +388%).
pub struct Archetype {
    pub id: ArchetypeId,
    pub signature: ArchetypeSignature,

    /// Packed entity list for iteration (cache-friendly)
    entities: Vec<Entity>,

    /// O(1) entity lookup (replaces BTreeMap)
    entity_index: SparseSet,

    /// Legacy component columns: TypeId -> Vec<Box<dyn Any>>
    /// Used when ComponentMeta is not available
    components: HashMap<TypeId, Vec<Box<dyn std::any::Any + Send + Sync>>>,

    // ========================================================================
    // BlobVec Storage (High-Performance Path)
    // ========================================================================
    /// BlobVec component columns: TypeId -> BlobVec
    /// Used when ComponentMeta is available (typed path)
    /// NOTE: Lazy initialized (Option) to avoid allocation in Box mode
    blob_components: Option<HashMap<TypeId, BlobVec>>,

    /// Component metadata for each type (needed for clone/drop in transitions)
    /// NOTE: Lazy initialized (Option) to avoid allocation in Box mode
    component_metas: Option<HashMap<TypeId, ComponentMeta>>,

    /// Whether this archetype uses BlobVec storage (true) or Box storage (false)
    uses_blob: bool,

    // ========================================================================
    // Change Detection (P2-4)
    // ========================================================================
    /// Per-component-column change ticks, parallel to entity rows.
    /// `change_ticks[TypeId][row]` stores the World change_tick at which
    /// entity at `row` last had component `TypeId` mutated (insert / get_mut / each_mut).
    /// Works identically in both Box and BlobVec modes.
    change_ticks: HashMap<TypeId, Vec<u32>>,
}

impl Archetype {
    /// Create a new archetype with Box storage (legacy mode).
    ///
    /// BlobVec fields are NOT allocated (lazy initialization) to avoid
    /// spawn/despawn performance regression.
    pub fn new(id: ArchetypeId, signature: ArchetypeSignature) -> Self {
        let mut components = HashMap::new();
        let mut change_ticks = HashMap::new();
        for ty in &signature.components {
            components.insert(*ty, Vec::new());
            change_ticks.insert(*ty, Vec::new());
        }
        Self {
            id,
            signature,
            entities: Vec::new(),
            entity_index: SparseSet::new(),
            components,
            // BlobVec fields NOT allocated (lazy init for performance)
            blob_components: None,
            component_metas: None,
            uses_blob: false,
            change_ticks,
        }
    }

    /// Create a new archetype with BlobVec storage (high-performance mode).
    ///
    /// # Arguments
    /// * `id` - Unique archetype identifier
    /// * `signature` - Component type signature
    /// * `metas` - HashMap of TypeId -> ComponentMeta for each component
    ///
    /// # Errors
    /// Returns [`ArchetypeBlobError::MissingComponentMeta`] when a signature
    /// type has no metadata, [`ArchetypeBlobError::MismatchedComponentMeta`]
    /// when a map entry's `ComponentMeta::type_id` does not equal its key, or
    /// [`ArchetypeBlobError::InvalidSignature`] when `signature.components` is
    /// not strictly sorted and unique. Columns are created only after those
    /// checks succeed, so later typed access (`push_component_typed`, `get`,
    /// `iter_components_blob`, …) can treat `TypeId` lookup as a type match.
    pub fn new_with_blob(
        id: ArchetypeId,
        signature: ArchetypeSignature,
        metas: HashMap<TypeId, ComponentMeta>,
    ) -> Result<Self, ArchetypeBlobError> {
        validate_blob_metas(&signature, &metas)?;

        let mut blob_components = HashMap::new();
        let mut change_ticks = HashMap::new();
        for ty in &signature.components {
            // INVARIANT: validate_blob_metas guarantees a matching meta for every signature type.
            if let Some(meta) = metas.get(ty) {
                blob_components.insert(*ty, meta.create_blob_vec());
            }
            change_ticks.insert(*ty, Vec::new());
        }

        Ok(Self {
            id,
            signature,
            entities: Vec::new(),
            entity_index: SparseSet::new(),
            components: HashMap::new(), // Not used in blob mode
            blob_components: Some(blob_components),
            component_metas: Some(metas),
            uses_blob: true,
            change_ticks,
        })
    }

    /// Check if this archetype uses BlobVec storage.
    #[inline]
    pub fn uses_blob(&self) -> bool {
        self.uses_blob
    }

    /// Add an entity with its components (must match signature)
    #[allow(clippy::expect_used)] // INVARIANT: signature components always have matching columns (created together)
    pub fn add_entity(
        &mut self,
        entity: Entity,
        component_data: HashMap<TypeId, Box<dyn std::any::Any + Send + Sync>>,
    ) {
        self.add_entity_with_tick(entity, component_data, 0)
    }

    /// Add entity with components and stamp the given change tick on every column.
    #[allow(clippy::expect_used)]
    pub fn add_entity_with_tick(
        &mut self,
        entity: Entity,
        mut component_data: HashMap<TypeId, Box<dyn std::any::Any + Send + Sync>>,
        tick: u32,
    ) {
        // Use SparseSet for O(1) lookup (12-57× faster than BTreeMap)
        self.entity_index.insert(entity);
        self.entities.push(entity);

        for ty in &self.signature.components {
            if let Some(data) = component_data.remove(ty) {
                // Move the Box from component_data into the column
                let column = self
                    .components
                    .get_mut(ty)
                    .expect("BUG: signature component should have column");
                column.push(data);
            }
            // Push change tick for this column (parallel to entity row)
            if let Some(ticks) = self.change_ticks.get_mut(ty) {
                ticks.push(tick);
            }
        }
    }

    // ========================================================================
    // Typed BlobVec Operations (High-Performance Path)
    // ========================================================================

    /// Add a single typed component to an entity already in this archetype.
    ///
    /// This is used for the high-performance typed path when transitioning
    /// entities between archetypes.
    ///
    /// The caller must ensure the entity is already present in this archetype
    /// and that `T` is in the signature. Blob archetypes created through
    /// [`Self::new_with_blob`] bind each column to `ComponentMeta::of::<T>()`,
    /// so `TypeId` lookup is a type match.
    pub fn push_component_typed<T: Component>(&mut self, component: T) {
        self.push_component_typed_with_tick(component, 0)
    }

    /// Push a typed component with change tick stamping.
    pub fn push_component_typed_with_tick<T: Component>(&mut self, component: T, tick: u32) {
        debug_assert!(self.uses_blob, "push_component_typed requires BlobVec mode");
        let type_id = TypeId::of::<T>();

        if let Some(blob_components) = &mut self.blob_components {
            if let Some(blob) = blob_components.get_mut(&type_id) {
                // SAFETY: `new_with_blob` only creates a column after
                // `ComponentMeta::type_id()` equals this `TypeId`, so `T` is
                // the type the BlobVec was created for. BlobVec handles
                // capacity internally.
                unsafe {
                    blob.push(component);
                }
            }
        }

        // Push change tick for this column
        if let Some(ticks) = self.change_ticks.get_mut(&type_id) {
            ticks.push(tick);
        }
    }

    /// Add entity with typed components using BlobVec storage.
    ///
    /// This bypasses Box<dyn Any> for maximum performance.
    ///
    /// # Arguments
    /// * `entity` - The entity to add
    /// * `components` - Raw component data as `(TypeId, pointer)` pairs
    ///
    /// # Safety
    /// For every `(type_id, src_ptr)` in `components`:
    /// - `src_ptr` must point to a live, initialized value of the type
    ///   identified by `type_id`
    /// - that value must stay valid and not be mutated for the duration of
    ///   this call
    ///
    /// Structural problems (non-blob storage, a non-canonical signature, a
    /// live signature that no longer matches the constructed columns,
    /// incomplete or duplicate `TypeId`s, null or misaligned pointers, an
    /// entity already in `entity_index` or `entities`, or packed tables that
    /// are already out of lockstep) are rejected with [`ArchetypeBlobError`]
    /// before `entities` or `entity_index` change.
    ///
    /// ```compile_fail,E0133
    /// use astraweave_ecs::archetype::{ArchetypeSignature, ArchetypeStorage};
    /// use astraweave_ecs::component_meta::ComponentMeta;
    /// use astraweave_ecs::World;
    /// use std::any::TypeId;
    /// use std::collections::HashMap;
    ///
    /// let mut world = World::new();
    /// let entity = world.spawn();
    /// let mut metas = HashMap::new();
    /// metas.insert(TypeId::of::<u64>(), ComponentMeta::of::<u64>());
    /// let mut storage = ArchetypeStorage::new();
    /// let id = storage
    ///     .get_or_create_archetype_with_blob(
    ///         ArchetypeSignature::new(vec![TypeId::of::<u64>()]),
    ///         metas,
    ///     )
    ///     .unwrap();
    /// let arch = storage.get_archetype_mut(id).unwrap();
    /// arch.add_entity_typed_raw(entity, &[(TypeId::of::<u64>(), std::ptr::null())]);
    /// ```
    ///
    /// # Errors
    /// Returns [`ArchetypeBlobError`] without mutating entity tables when the
    /// archetype is not in BlobVec mode, the live signature is not a strictly
    /// sorted unique list equal to the columns created at construction,
    /// `components` is not a 1:1 cover of those columns, the entity is already
    /// present in `entity_index` or `entities`, or the packed tables and blob
    /// columns are already out of lockstep.
    pub unsafe fn add_entity_typed_raw(
        &mut self,
        entity: Entity,
        components: &[(TypeId, *const u8)],
    ) -> Result<(), ArchetypeBlobError> {
        // SAFETY: forwarded from this function's caller contract.
        unsafe { self.add_entity_typed_raw_with_tick(entity, components, 0) }
    }

    /// Add entity with raw typed components and stamp the given change tick.
    ///
    /// # Safety
    /// Same pointer contract as [`Self::add_entity_typed_raw`].
    pub unsafe fn add_entity_typed_raw_with_tick(
        &mut self,
        entity: Entity,
        components: &[(TypeId, *const u8)],
        tick: u32,
    ) -> Result<(), ArchetypeBlobError> {
        self.validate_raw_insert(components)?;
        // `push_component_typed` and `add_entity` can leave packed tables and
        // blob columns at different lengths. Reject that state before insert.
        if self.entity_index.len() != self.entities.len()
            || self
                .blob_components
                .as_ref()
                .is_some_and(|blobs| blobs.values().any(|blob| blob.len() != self.entities.len()))
        {
            return Err(ArchetypeBlobError::TableDesync);
        }
        // SparseSet::insert keeps the first row. A second insert of the same
        // entity would otherwise append another `entities` slot and column row.
        if self.entity_index.get(entity).is_some() || self.entities.contains(&entity) {
            return Err(ArchetypeBlobError::DuplicateEntity);
        }

        // Walk the columns created at construction, not the live public
        // signature. A later rewrite of `signature.components` must not skip a
        // column or clone one pointer twice.
        let mut column_types: Vec<TypeId> = self
            .blob_components
            .as_ref()
            .map(|blobs| blobs.keys().copied().collect())
            .unwrap_or_default();
        column_types.sort_unstable();

        // Clone blob columns before mutating entity tables. A panicking
        // `Clone` then leaves `entities` and `entity_index` unchanged, and
        // the guard drops any blob rows already pushed.
        let keep_len = self.entities.len();
        let mut rollback = RawInsertRollback {
            archetype: self,
            entity,
            keep_len,
            armed: true,
        };

        for ty in column_types {
            #[cfg(test)]
            record_raw_insert_clone_start(
                rollback.archetype.entities.len(),
                rollback.archetype.entity_index.get(entity).is_some(),
            );
            let src_ptr = components
                .iter()
                .find(|(type_id, _)| *type_id == ty)
                .map(|(_, ptr)| *ptr);
            let clone_fn = rollback
                .archetype
                .component_metas
                .as_ref()
                .and_then(|metas| metas.get(&ty))
                .map(ComponentMeta::clone_fn);
            if let (Some(src_ptr), Some(clone_fn), Some(blob_components)) = (
                src_ptr,
                clone_fn,
                rollback.archetype.blob_components.as_mut(),
            ) {
                if let Some(blob) = blob_components.get_mut(&ty) {
                    // SAFETY: `validate_raw_insert` rejected null/misaligned
                    // pointers and required a 1:1 cover of the constructed
                    // columns. The caller guarantees `src_ptr` points to a live
                    // value of the type identified by `ty`. Construction bound
                    // `clone_fn` to that type.
                    unsafe {
                        blob.push_raw(src_ptr, clone_fn);
                    }
                }
            }
            if let Some(ticks) = rollback.archetype.change_ticks.get_mut(&ty) {
                ticks.push(tick);
            }
        }

        rollback.archetype.entity_index.insert(entity);
        rollback.archetype.entities.push(entity);
        #[cfg(test)]
        record_raw_insert_entity_grow();
        rollback.armed = false;
        Ok(())
    }

    /// Drop blob rows and ticks pushed past `keep_len`, and undo a partial
    /// entity-table insert for `entity`.
    fn rollback_uncommitted_raw_insert(&mut self, entity: Entity, keep_len: usize) {
        if let Some(blobs) = self.blob_components.as_mut() {
            for ty in sorted_type_ids(blobs.keys().copied()) {
                if let Some(blob) = blobs.get_mut(&ty) {
                    if blob.len() > keep_len {
                        blob.drop_last(blob.len() - keep_len);
                    }
                }
            }
        }
        for ticks in self.change_ticks.values_mut() {
            ticks.truncate(keep_len);
        }
        if self.entities.len() > keep_len {
            self.entities.truncate(keep_len);
        }
        if self.entities.len() == keep_len && self.entity_index.get(entity).is_some() {
            let _ = self.entity_index.remove(entity);
        }
    }

    fn validate_raw_insert(
        &self,
        components: &[(TypeId, *const u8)],
    ) -> Result<(), ArchetypeBlobError> {
        if !self.uses_blob {
            return Err(ArchetypeBlobError::NotBlobStorage);
        }
        let metas = match &self.component_metas {
            Some(metas) => metas,
            None => return Err(ArchetypeBlobError::NotBlobStorage),
        };
        let blobs = match &self.blob_components {
            Some(blobs) => blobs,
            None => return Err(ArchetypeBlobError::NotBlobStorage),
        };
        // Re-check because `signature` is public and can be rewritten after
        // construction. A duplicate entry would otherwise clone one pointer twice.
        // A canonical subset or empty rewrite would otherwise skip columns.
        validate_canonical_signature(&self.signature)?;
        if blobs.len() != self.signature.components.len()
            || self
                .signature
                .components
                .iter()
                .any(|ty| !blobs.contains_key(ty))
        {
            return Err(ArchetypeBlobError::SignatureColumnMismatch);
        }
        let blob_types = sorted_type_ids(blobs.keys().copied());
        for ty in &blob_types {
            match metas.get(ty) {
                Some(meta) if meta.type_id() == *ty => {}
                Some(meta) => {
                    return Err(ArchetypeBlobError::MismatchedComponentMeta {
                        key: *ty,
                        meta_type_id: meta.type_id(),
                    });
                }
                None => {
                    return Err(ArchetypeBlobError::MissingComponentMeta { type_id: *ty });
                }
            }
        }

        for (index, (type_id, src_ptr)) in components.iter().enumerate() {
            if !blobs.contains_key(type_id) {
                return Err(ArchetypeBlobError::UnknownComponent { type_id: *type_id });
            }
            if components[..index].iter().any(|(seen, _)| seen == type_id) {
                return Err(ArchetypeBlobError::DuplicateTypeId { type_id: *type_id });
            }
            if src_ptr.is_null() {
                return Err(ArchetypeBlobError::NullComponentPointer { type_id: *type_id });
            }
            if let Some(meta) = metas.get(type_id) {
                let align = meta.layout().align();
                if !(*src_ptr as usize).is_multiple_of(align) {
                    return Err(ArchetypeBlobError::MisalignedComponentPointer {
                        type_id: *type_id,
                    });
                }
            } else {
                return Err(ArchetypeBlobError::MissingComponentMeta { type_id: *type_id });
            }
        }

        for ty in &blob_types {
            if !components.iter().any(|(type_id, _)| type_id == ty) {
                return Err(ArchetypeBlobError::IncompleteComponents);
            }
        }

        Ok(())
    }

    /// Get component for entity (hybrid: checks BlobVec first, then Box)
    pub fn get<T: Component>(&self, entity: Entity) -> Option<&T> {
        let row = self.entity_index.get(entity)?;

        // Fast path: BlobVec storage
        if self.uses_blob {
            let blob = self.blob_components.as_ref()?.get(&TypeId::of::<T>())?;
            // SAFETY: `new_with_blob` binds each column to `ComponentMeta` whose
            // `type_id` equals this lookup key, so `T` matches the column type.
            // `row` is a valid index from entity_index.
            return unsafe { blob.get::<T>(row) };
        }

        // Legacy path: Box storage
        let column = self.components.get(&TypeId::of::<T>())?;
        let boxed = column.get(row)?;
        boxed.downcast_ref::<T>()
    }

    /// Get mutable component for entity (hybrid: checks BlobVec first, then Box)
    pub fn get_mut<T: Component>(&mut self, entity: Entity) -> Option<&mut T> {
        let row = self.entity_index.get(entity)?;

        // Fast path: BlobVec storage
        if self.uses_blob {
            let blob = self.blob_components.as_mut()?.get_mut(&TypeId::of::<T>())?;
            // SAFETY: `new_with_blob` binds each column to `ComponentMeta` whose
            // `type_id` equals this lookup key, so `T` matches the column type.
            // `row` is a valid index from entity_index. Mutable borrow of self prevents aliasing.
            return unsafe { blob.get_mut::<T>(row) };
        }

        // Legacy path: Box storage
        let column = self.components.get_mut(&TypeId::of::<T>())?;
        let boxed = column.get_mut(row)?;
        boxed.downcast_mut::<T>()
    }

    /// Capture disjoint raw pointers for `Query2Mut`: entity list, mutable `A`
    /// column, and shared `B` column.
    ///
    /// Pointers stay valid while this archetype is not structurally mutated.
    /// `A` and `B` must be distinct types so the two columns do not alias.
    #[allow(clippy::expect_used)] // INVARIANT: signature components always have matching columns
    #[allow(clippy::panic)] // API contract: A and B must be distinct types in every profile
    pub(crate) fn query2_mut_chunk<A: Component, B: Component>(&mut self) -> Query2MutChunk<A, B> {
        assert_ne!(
            TypeId::of::<A>(),
            TypeId::of::<B>(),
            "Query2Mut requires distinct component types A and B"
        );

        let entities = self.entities.as_ptr();
        let len = self.entities.len();
        let type_a = TypeId::of::<A>();
        let type_b = TypeId::of::<B>();

        if self.uses_blob {
            let blobs = self
                .blob_components
                .as_mut()
                .expect("BUG: blob archetype missing blob_components");
            let blobs_ptr = blobs as *mut HashMap<TypeId, BlobVec>;
            // SAFETY: `A != B`, so `type_a` and `type_b` name distinct HashMap
            // entries. Each lookup is converted to a raw pointer before the next
            // lookup so the two column borrows never overlap as references.
            let (ptr_a, ptr_b) = unsafe {
                let blob_a = (*blobs_ptr)
                    .get_mut(&type_a)
                    .expect("BUG: archetype signature contains A");
                let ptr_a = blob_a.as_slice_mut::<A>().as_mut_ptr();
                let blob_b = (*blobs_ptr)
                    .get(&type_b)
                    .expect("BUG: archetype signature contains B");
                let ptr_b = blob_b.as_slice::<B>().as_ptr();
                (ptr_a, ptr_b)
            };
            return Query2MutChunk {
                entities,
                len,
                a: Query2MutMutColumn::Blob(ptr_a),
                b: Query2MutRefColumn::Blob(ptr_b),
            };
        }

        let columns_ptr =
            &mut self.components as *mut HashMap<TypeId, Vec<Box<dyn std::any::Any + Send + Sync>>>;
        // SAFETY: `A != B`, so the two TypeId keys name distinct Box columns.
        // Raw pointers are taken before the second lookup for the same reason
        // as the BlobVec path.
        let (boxes_a, boxes_b) = unsafe {
            let column_a = (*columns_ptr)
                .get_mut(&type_a)
                .expect("BUG: archetype signature contains A");
            let boxes_a = column_a.as_mut_ptr();
            let column_b = (*columns_ptr)
                .get(&type_b)
                .expect("BUG: archetype signature contains B");
            let boxes_b = column_b.as_ptr();
            (boxes_a, boxes_b)
        };
        Query2MutChunk {
            entities,
            len,
            a: Query2MutMutColumn::Boxed {
                boxes: boxes_a,
                _marker: std::marker::PhantomData,
            },
            b: Query2MutRefColumn::Boxed {
                boxes: boxes_b,
                _marker: std::marker::PhantomData,
            },
        }
    }

    /// Stamp the change tick for a specific component column at the entity's row.
    ///
    /// Called by `World::get_mut` and `World::each_mut` to record mutations.
    #[inline]
    pub fn stamp_change_tick<T: Component>(&mut self, entity: Entity, tick: u32) {
        if let Some(row) = self.entity_index.get(entity) {
            if let Some(ticks) = self.change_ticks.get_mut(&TypeId::of::<T>()) {
                if let Some(t) = ticks.get_mut(row) {
                    *t = tick;
                }
            }
        }
    }

    /// Stamp the change tick for a specific component column at the entity's row (by TypeId).
    #[inline]
    pub fn stamp_change_tick_by_type(&mut self, entity: Entity, type_id: TypeId, tick: u32) {
        if let Some(row) = self.entity_index.get(entity) {
            if let Some(ticks) = self.change_ticks.get_mut(&type_id) {
                if let Some(t) = ticks.get_mut(row) {
                    *t = tick;
                }
            }
        }
    }

    /// Get the change tick for a specific component on an entity.
    ///
    /// Returns `None` if entity not in archetype or component not tracked.
    #[inline]
    pub fn get_change_tick<T: Component>(&self, entity: Entity) -> Option<u32> {
        let row = self.entity_index.get(entity)?;
        self.change_ticks
            .get(&TypeId::of::<T>())
            .and_then(|ticks| ticks.get(row).copied())
    }

    pub fn remove_entity(&mut self, entity: Entity) -> Option<usize> {
        // SparseSet::remove swap-updates the surviving entity onto `row`.
        // Packed `entities`, Box columns, BlobVec columns, and change ticks
        // must move with that row or `get` reads another entity's component.
        let row = self.entity_index.remove(entity)?;
        self.swap_remove_packed_row(row);
        Some(row)
    }

    /// Swap-remove packed row `row` from entity, component, and tick tables.
    fn swap_remove_packed_row(&mut self, row: usize) {
        let entities_len = self.entities.len();
        if row >= entities_len {
            return;
        }
        if row < entities_len - 1 {
            self.entities.swap(row, entities_len - 1);
        }
        self.entities.pop();

        for column in self.components.values_mut() {
            if row < column.len() {
                column.swap_remove(row);
            }
        }

        if let Some(blobs) = self.blob_components.as_mut() {
            // Drop order across columns follows TypeId, not HashMap iteration.
            for ty in sorted_type_ids(blobs.keys().copied()) {
                if let Some(blob) = blobs.get_mut(&ty) {
                    if row < blob.len() {
                        blob.swap_remove_raw(row);
                    }
                }
            }
        }

        for ticks in self.change_ticks.values_mut() {
            if row < ticks.len() {
                ticks.swap_remove(row);
            }
        }
    }

    /// Remove entity from archetype and return its components
    pub fn remove_entity_components(
        &mut self,
        entity: Entity,
    ) -> HashMap<TypeId, Box<dyn std::any::Any + Send + Sync>> {
        // NEW: O(1) removal with SparseSet
        let row = match self.entity_index.remove(entity) {
            Some(r) => r,
            None => return HashMap::new(),
        };

        // Remove from packed entity list using swap_remove
        let entities_len = self.entities.len();
        if row < entities_len - 1 {
            self.entities.swap(row, entities_len - 1);
            // Update the swapped entity's index in SparseSet
            let swapped_entity = self.entities[row];
            self.entity_index.insert(swapped_entity); // Will update to correct row
        }
        self.entities.pop();

        let mut components = HashMap::new();
        for (ty, column) in self.components.iter_mut() {
            // Empty `add_entity` can leave a Box column shorter than the packed row.
            if row < column.len() {
                let component = column.swap_remove(row);
                components.insert(*ty, component);
            }
        }

        // Blob columns are not stored as `Box<dyn Any>`. Drop the removed row
        // and swap the surviving last row into place so `get` stays aligned
        // with the SparseSet row.
        if let Some(blobs) = self.blob_components.as_mut() {
            // Drop order across columns follows TypeId, not HashMap iteration.
            for ty in sorted_type_ids(blobs.keys().copied()) {
                if let Some(blob) = blobs.get_mut(&ty) {
                    if row < blob.len() {
                        blob.swap_remove_raw(row);
                    }
                }
            }
        }

        // Keep change_ticks parallel: swap_remove from each tick column
        for ticks in self.change_ticks.values_mut() {
            if row < ticks.len() {
                ticks.swap_remove(row);
            }
        }

        components
    }

    pub fn len(&self) -> usize {
        self.entities.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entities.is_empty()
    }

    /// Get a slice of entities in this archetype (zero-cost, cache-friendly!)
    pub fn entities_vec(&self) -> &[Entity] {
        &self.entities
    }

    /// Iterate over (entity, component) pairs for batch processing.
    ///
    /// This is much faster than repeated get() calls as it avoids per-entity lookups.
    ///
    /// ## Performance Notes (Week 10)
    ///
    /// With SparseSet integration, get() is now O(1) instead of O(log n), providing
    /// 12-57× speedup over the old BTreeMap approach. This iterator provides additional
    /// benefits by reducing function call overhead and improving cache locality.
    ///
    /// ## Mutable Iterator Limitation
    ///
    /// Note: A mutable version (`iter_components_mut<T>()`) is **not feasible** due to
    /// Rust's borrow checker limitations. The issue is:
    ///
    /// ```rust,ignore
    /// pub fn iter_components_mut<T>(&mut self) -> impl Iterator<Item = (Entity, &mut T)> {
    ///     let column = self.components.get_mut(&TypeId::of::<T>())?;
    ///     self.entities.iter().filter_map(|(idx, &entity)| {
    ///         column.get_mut(idx)  // ❌ ERROR: captured variable escapes FnMut closure
    ///     })
    /// }
    /// ```
    ///
    /// Rust prevents this because the closure captures `column` and tries to return
    /// `&mut T` borrowed from it. The borrow checker rule is: **references captured in
    /// closures cannot escape the closure scope**. This prevents dangling references.
    ///
    /// **Workarounds considered**:
    /// - Unsafe raw pointers: Would work but loses safety guarantees (not worth it)
    /// - Index-based batch API: Complex redesign with uncertain performance gains
    /// - Type registry + BlobVec: Full solution but requires architectural changes (Week 13+)
    ///
    /// **Current approach**: Accept that SparseSet O(1) already provides 2.4× frame time
    /// improvement (2.70ms → 1.144ms) and 9.4× faster movement (1,000µs → 106µs). Further
    /// query optimization has diminishing returns vs complexity/safety trade-offs.
    pub fn iter_components<T: Component>(&self) -> impl Iterator<Item = (Entity, &T)> + '_ {
        // NOTE: We can't easily branch on uses_blob here because the return types differ.
        // The BlobVec path would return a different iterator type.
        // For now, always use the Box path in iter_components.
        // The typed fast path is available via iter_components_blob().
        let column = self.components.get(&TypeId::of::<T>());
        self.entities
            .iter()
            .enumerate()
            .filter_map(move |(idx, &entity)| {
                column
                    .and_then(|col| col.get(idx))
                    .and_then(|boxed| boxed.downcast_ref::<T>())
                    .map(|component| (entity, component))
            })
    }

    /// High-performance iteration using BlobVec storage.
    ///
    /// Returns a slice of components for direct SIMD-friendly iteration.
    /// Only works for archetypes using BlobVec mode.
    ///
    /// # Returns
    /// - `Some((entities, components))` if this archetype uses BlobVec and has the component
    /// - `None` if using Box mode or component not present
    ///
    /// # Safety
    /// The returned slice is only valid while the archetype is not modified.
    pub fn iter_components_blob<T: Component>(&self) -> Option<(&[Entity], &[T])> {
        if !self.uses_blob {
            return None;
        }

        let blob = self.blob_components.as_ref()?.get(&TypeId::of::<T>())?;
        // SAFETY: `new_with_blob` binds each column to `ComponentMeta` whose
        // `type_id` equals this lookup key, so `T` matches the column type.
        // Immutable borrow of self ensures no concurrent modification. Slice is
        // valid for the lifetime of &self.
        let components = unsafe { blob.as_slice::<T>() };
        Some((&self.entities, components))
    }

    /// High-performance mutable iteration using BlobVec storage.
    ///
    /// Returns a mutable slice of components for direct modification.
    /// Only works for archetypes using BlobVec mode.
    ///
    /// # Safety
    /// The returned slice is only valid while the archetype is not modified.
    pub fn iter_components_blob_mut<T: Component>(&mut self) -> Option<(&[Entity], &mut [T])> {
        if !self.uses_blob {
            return None;
        }

        let blob = self.blob_components.as_mut()?.get_mut(&TypeId::of::<T>())?;
        // SAFETY: `new_with_blob` binds each column to `ComponentMeta` whose
        // `type_id` equals this lookup key, so `T` matches the column type.
        // Mutable borrow of self prevents aliasing. Slice is valid for the
        // lifetime of &mut self.
        let components = unsafe { blob.as_slice_mut::<T>() };
        Some((&self.entities, components))
    }
}

/// Mutable column captured for `Query2Mut`.
#[derive(Clone, Copy)]
pub(crate) enum Query2MutMutColumn<A> {
    Blob(*mut A),
    Boxed {
        boxes: *mut Box<dyn std::any::Any + Send + Sync>,
        _marker: std::marker::PhantomData<fn() -> A>,
    },
}

/// Shared column captured for `Query2Mut`.
#[derive(Clone, Copy)]
pub(crate) enum Query2MutRefColumn<B> {
    Blob(*const B),
    Boxed {
        boxes: *const Box<dyn std::any::Any + Send + Sync>,
        _marker: std::marker::PhantomData<fn() -> B>,
    },
}

/// Disjoint raw view of one matching archetype for `Query2Mut`.
///
/// The pointers are valid for the `'w` borrow of `World` held by the query,
/// provided the world is not structurally mutated during iteration.
#[derive(Clone, Copy)]
pub(crate) struct Query2MutChunk<A, B> {
    entities: *const Entity,
    len: usize,
    a: Query2MutMutColumn<A>,
    b: Query2MutRefColumn<B>,
}

impl<A: Component, B: Component> Query2MutChunk<A, B> {
    pub(crate) fn len(&self) -> usize {
        self.len
    }

    /// Return the entity and component pointers at `row`.
    ///
    /// # Safety
    /// - `row` must be `< self.len()`
    /// - The pointers captured by [`Archetype::query2_mut_chunk`] must still be
    ///   valid (world not structurally mutated)
    /// - `A` and `B` must match the columns captured for this chunk
    #[allow(clippy::expect_used)] // INVARIANT: matching archetypes store A and B for every row
    pub(crate) unsafe fn get_unchecked(&self, row: usize) -> (Entity, *mut A, *const B) {
        debug_assert!(row < self.len);
        // SAFETY: caller guarantees `row < len`. `entities` was captured from
        // this archetype's packed entity list.
        let entity = unsafe { *self.entities.add(row) };

        let ptr_a = match self.a {
            Query2MutMutColumn::Blob(ptr) => {
                // SAFETY: Blob columns are packed in entity-list order.
                unsafe { ptr.add(row) }
            }
            Query2MutMutColumn::Boxed { boxes, .. } => {
                // SAFETY: `row` is in bounds. The temporary `&mut Box` ends
                // before this function returns the raw `*mut A`.
                let boxed = unsafe { &mut *boxes.add(row) };
                boxed
                    .downcast_mut::<A>()
                    .expect("BUG: entity should have component A in archetype")
                    as *mut A
            }
        };

        let ptr_b = match self.b {
            Query2MutRefColumn::Blob(ptr) => {
                // SAFETY: Blob columns are packed in entity-list order.
                unsafe { ptr.add(row) }
            }
            Query2MutRefColumn::Boxed { boxes, .. } => {
                // SAFETY: `row` is in bounds. The temporary `&Box` ends before
                // this function returns the raw `*const B`.
                let boxed = unsafe { &*boxes.add(row) };
                boxed
                    .downcast_ref::<B>()
                    .expect("BUG: entity should have component B in archetype")
                    as *const B
            }
        };

        (entity, ptr_a, ptr_b)
    }
}

/// Manages all archetypes and entity->archetype mapping
///
/// # Determinism Guarantee
///
/// **CRITICAL**: This uses `BTreeMap` for archetype storage to ensure deterministic iteration.
/// Iteration order is sorted by `ArchetypeId`, which preserves archetype creation order
/// (IDs assigned sequentially via `next_id`).
///
/// **Why BTreeMap?**
/// - HashMap iteration order is **non-deterministic** (depends on hash function, memory layout)
/// - BTreeMap iteration order is **deterministic** (sorted by key)
/// - For AI agents, deterministic entity iteration is **critical** for reproducible behavior
///
/// **Performance Note**:
/// - BTreeMap operations are O(log n) vs HashMap O(1)
/// - With ~100 archetypes typical, log₂(100) ≈ 7 operations (negligible)
/// - Entity queries iterate archetypes (O(archetypes)), so iteration order matters more than lookup
///
/// # Zero-Allocation Hot Path
///
/// **CRITICAL**: Entity-to-archetype mapping uses `Vec<Option<ArchetypeId>>` indexed by entity ID
/// instead of HashMap to ensure zero heap allocations during component access hot paths.
/// HashMap uses RandomState hasher which can allocate thread-local state on first access.
#[derive(Default)]
pub struct ArchetypeStorage {
    next_id: u64,
    /// Map from signature to archetype ID
    signature_to_id: HashMap<ArchetypeSignature, ArchetypeId>,
    /// All archetypes (BTreeMap for deterministic iteration by ID)
    archetypes: BTreeMap<ArchetypeId, Archetype>,
    /// Entity to archetype mapping (sparse array indexed by entity ID for zero-alloc lookup)
    /// Uses Vec<Option<ArchetypeId>> instead of HashMap for zero-alloc hot path.
    entity_to_archetype: Vec<Option<ArchetypeId>>,
    /// Inverted index: component TypeId → Vec of ArchetypeIds containing that component.
    /// Turns O(n_archetypes) linear scan into O(n_matching) lookup for query resolution.
    component_to_archetypes: HashMap<TypeId, Vec<ArchetypeId>>,
}

impl ArchetypeStorage {
    pub fn new() -> Self {
        Self {
            next_id: 0,
            signature_to_id: HashMap::new(),
            archetypes: BTreeMap::new(),
            entity_to_archetype: Vec::new(),
            component_to_archetypes: HashMap::new(),
        }
    }

    /// Get or create archetype for a signature
    pub fn get_or_create_archetype(&mut self, signature: ArchetypeSignature) -> ArchetypeId {
        if let Some(&id) = self.signature_to_id.get(&signature) {
            return id;
        }

        let id = ArchetypeId(self.next_id);
        self.next_id += 1;

        // Update inverted index: register this archetype for each component type
        for &ty in &signature.components {
            self.component_to_archetypes.entry(ty).or_default().push(id);
        }

        let archetype = Archetype::new(id, signature.clone());
        self.archetypes.insert(id, archetype);
        self.signature_to_id.insert(signature, id);

        id
    }

    /// Get or create archetype with BlobVec storage (high-performance mode).
    ///
    /// Unlike `get_or_create_archetype`, this creates archetypes with contiguous
    /// BlobVec storage for faster iteration.
    ///
    /// # Arguments
    /// * `signature` - Component type signature
    /// * `metas` - Component metadata for each type (must include all signature types)
    ///
    /// # Errors
    /// Returns the same construction errors as [`Archetype::new_with_blob`].
    /// Metadata is validated even when the signature already exists, so a
    /// mismatched map cannot be ignored on the reuse path.
    pub fn get_or_create_archetype_with_blob(
        &mut self,
        signature: ArchetypeSignature,
        metas: HashMap<TypeId, ComponentMeta>,
    ) -> Result<ArchetypeId, ArchetypeBlobError> {
        validate_blob_metas(&signature, &metas)?;

        if let Some(&id) = self.signature_to_id.get(&signature) {
            // If archetype already exists but uses Box mode, we can't upgrade it
            // (would require migrating all existing entities)
            return Ok(id);
        }

        let id = ArchetypeId(self.next_id);
        self.next_id += 1;

        // Update inverted index: register this archetype for each component type
        for &ty in &signature.components {
            self.component_to_archetypes.entry(ty).or_default().push(id);
        }

        let archetype = Archetype::new_with_blob(id, signature.clone(), metas)?;
        self.archetypes.insert(id, archetype);
        self.signature_to_id.insert(signature, id);

        Ok(id)
    }

    pub fn get_archetype(&self, id: ArchetypeId) -> Option<&Archetype> {
        self.archetypes.get(&id)
    }

    pub fn get_archetype_mut(&mut self, id: ArchetypeId) -> Option<&mut Archetype> {
        self.archetypes.get_mut(&id)
    }

    /// Get archetype for an entity (zero-alloc O(1) lookup)
    #[inline]
    pub fn get_entity_archetype(&self, entity: Entity) -> Option<ArchetypeId> {
        let id = entity.id() as usize;
        self.entity_to_archetype.get(id).copied().flatten()
    }

    /// Set archetype for an entity (may allocate if entity ID is larger than current capacity)
    pub fn set_entity_archetype(&mut self, entity: Entity, archetype: ArchetypeId) {
        let id = entity.id() as usize;
        // Grow the sparse array if needed (only allocates during warmup/setup)
        if id >= self.entity_to_archetype.len() {
            self.entity_to_archetype.resize(id + 1, None);
        }
        self.entity_to_archetype[id] = Some(archetype);
    }

    /// Remove archetype mapping for an entity (zero-alloc)
    #[inline]
    pub fn remove_entity(&mut self, entity: Entity) -> Option<ArchetypeId> {
        let id = entity.id() as usize;
        if id < self.entity_to_archetype.len() {
            self.entity_to_archetype[id].take()
        } else {
            None
        }
    }

    /// Iterate over all archetypes
    pub fn archetypes(&self) -> impl Iterator<Item = &Archetype> {
        self.archetypes.values()
    }

    /// Iterate over all archetypes (alias for consistency with standard iterator naming)
    pub fn iter(&self) -> impl Iterator<Item = &Archetype> {
        self.archetypes.values()
    }

    /// Iterate mutably over all archetypes
    pub fn archetypes_mut(&mut self) -> impl Iterator<Item = &mut Archetype> {
        self.archetypes.values_mut()
    }

    /// Find archetypes that contain a specific component.
    ///
    /// Uses an inverted index (`component_to_archetypes`) for O(1) lookup
    /// instead of scanning every archetype.
    pub fn archetypes_with_component(&self, ty: TypeId) -> impl Iterator<Item = &Archetype> {
        #[cfg(feature = "profiling")]
        span!("ECS::Archetype::archetypes_with_component");

        // Empty slice fallback avoids an Option branch in the iterator chain.
        let ids = self
            .component_to_archetypes
            .get(&ty)
            .map(|v| v.as_slice())
            .unwrap_or(&[]);

        ids.iter().filter_map(move |id| self.archetypes.get(id))
    }

    /// Append entities that have `ty` into `out`.
    ///
    /// Does not clear `out`. Grows it only when the caller has not reserved
    /// enough capacity, so a reused scratch buffer stays allocation-free
    /// after the first tick that saw this entity set.
    pub fn append_entities_with_component(&self, ty: TypeId, out: &mut Vec<Entity>) {
        let Some(ids) = self.component_to_archetypes.get(&ty) else {
            return;
        };
        let extra: usize = ids
            .iter()
            .filter_map(|id| self.archetypes.get(id))
            .map(|arch| arch.len())
            .sum();
        out.reserve(extra);
        for id in ids {
            if let Some(arch) = self.archetypes.get(id) {
                out.extend_from_slice(arch.entities_vec());
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Clone, Copy, Debug, PartialEq)]
    struct Health(i32);

    #[derive(Clone, Copy, Debug, PartialEq)]
    struct Position(f32, f32);

    #[test]
    fn test_signature_creation() {
        let sig1 = ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]);
        let sig2 = ArchetypeSignature::new(vec![TypeId::of::<Position>(), TypeId::of::<Health>()]);
        assert_eq!(sig1, sig2); // Order-independent
    }

    #[test]
    fn test_archetype_storage() {
        let mut storage = ArchetypeStorage::new();
        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);

        let id1 = storage.get_or_create_archetype(sig.clone());
        let id2 = storage.get_or_create_archetype(sig.clone());

        assert_eq!(id1, id2); // Same signature returns same archetype
    }

    // ====================
    // Day 3: Surgical Coverage Improvements - archetype.rs
    // ====================

    #[test]
    fn test_signature_methods() {
        // Tests contains(), len(), is_empty()
        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]);

        assert!(sig.contains(TypeId::of::<Health>()));
        assert!(sig.contains(TypeId::of::<Position>()));
        assert!(!sig.contains(TypeId::of::<i32>()));

        assert_eq!(sig.len(), 2);
        assert!(!sig.is_empty());

        let empty_sig = ArchetypeSignature::new(vec![]);
        assert_eq!(empty_sig.len(), 0);
        assert!(empty_sig.is_empty());
    }

    #[test]
    fn test_archetype_entity_operations() {
        // Tests add_entity, get, get_mut, len, is_empty, entities_vec
        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]);
        let mut archetype = Archetype::new(ArchetypeId(0), sig);

        assert_eq!(archetype.len(), 0);
        assert!(archetype.is_empty());
        assert_eq!(archetype.entities_vec().len(), 0);

        // Add entity with components
        let entity = unsafe { Entity::from_raw(1) };
        let mut components = HashMap::new();
        components.insert(
            TypeId::of::<Health>(),
            Box::new(Health(100)) as Box<dyn std::any::Any + Send + Sync>,
        );
        components.insert(
            TypeId::of::<Position>(),
            Box::new(Position(1.0, 2.0)) as Box<dyn std::any::Any + Send + Sync>,
        );

        archetype.add_entity(entity, components);

        assert_eq!(archetype.len(), 1);
        assert!(!archetype.is_empty());
        assert_eq!(archetype.entities_vec().len(), 1);
        assert_eq!(archetype.entities_vec()[0], entity);

        // Test get
        let health = archetype.get::<Health>(entity).unwrap();
        assert_eq!(health.0, 100);

        let pos = archetype.get::<Position>(entity).unwrap();
        assert_eq!(pos.0, 1.0);
        assert_eq!(pos.1, 2.0);

        // Test get_mut
        {
            let health_mut = archetype.get_mut::<Health>(entity).unwrap();
            health_mut.0 = 50;
        }

        let health = archetype.get::<Health>(entity).unwrap();
        assert_eq!(health.0, 50);
    }

    #[test]
    fn test_archetype_remove_entity() {
        // Tests remove_entity and remove_entity_components
        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let mut archetype = Archetype::new(ArchetypeId(0), sig);

        let entity1 = unsafe { Entity::from_raw(1) };
        let entity2 = unsafe { Entity::from_raw(2) };

        let mut components1 = HashMap::new();
        components1.insert(
            TypeId::of::<Health>(),
            Box::new(Health(100)) as Box<dyn std::any::Any + Send + Sync>,
        );
        archetype.add_entity(entity1, components1);

        let mut components2 = HashMap::new();
        components2.insert(
            TypeId::of::<Health>(),
            Box::new(Health(200)) as Box<dyn std::any::Any + Send + Sync>,
        );
        archetype.add_entity(entity2, components2);

        assert_eq!(archetype.len(), 2);

        // Remove entity1
        let removed_components = archetype.remove_entity_components(entity1);
        assert_eq!(archetype.len(), 1);
        assert!(removed_components.contains_key(&TypeId::of::<Health>()));

        // entity2 should still be accessible
        let health = archetype.get::<Health>(entity2).unwrap();
        assert_eq!(health.0, 200);

        // entity1 should be gone
        assert!(archetype.get::<Health>(entity1).is_none());
    }

    #[test]
    fn test_archetype_iter_components() {
        // Tests iter_components batch iterator
        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let mut archetype = Archetype::new(ArchetypeId(0), sig);

        let entity1 = unsafe { Entity::from_raw(1) };
        let entity2 = unsafe { Entity::from_raw(2) };
        let entity3 = unsafe { Entity::from_raw(3) };

        let mut components1 = HashMap::new();
        components1.insert(
            TypeId::of::<Health>(),
            Box::new(Health(100)) as Box<dyn std::any::Any + Send + Sync>,
        );
        archetype.add_entity(entity1, components1);

        let mut components2 = HashMap::new();
        components2.insert(
            TypeId::of::<Health>(),
            Box::new(Health(200)) as Box<dyn std::any::Any + Send + Sync>,
        );
        archetype.add_entity(entity2, components2);

        let mut components3 = HashMap::new();
        components3.insert(
            TypeId::of::<Health>(),
            Box::new(Health(300)) as Box<dyn std::any::Any + Send + Sync>,
        );
        archetype.add_entity(entity3, components3);

        // Collect all health values via iterator
        let healths: Vec<i32> = archetype
            .iter_components::<Health>()
            .map(|(_, health)| health.0)
            .collect();

        assert_eq!(healths.len(), 3);
        assert!(healths.contains(&100));
        assert!(healths.contains(&200));
        assert!(healths.contains(&300));
    }

    #[test]
    fn test_archetype_storage_comprehensive() {
        // Tests get_archetype, get_entity_archetype, set_entity_archetype, remove_entity,
        // archetypes(), iter(), archetypes_mut(), archetypes_with_component()
        let mut storage = ArchetypeStorage::new();

        let sig1 = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let sig2 = ArchetypeSignature::new(vec![TypeId::of::<Position>()]);
        let sig3 = ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]);

        let id1 = storage.get_or_create_archetype(sig1);
        let id2 = storage.get_or_create_archetype(sig2);
        let id3 = storage.get_or_create_archetype(sig3);

        // Test get_archetype
        assert!(storage.get_archetype(id1).is_some());
        assert!(storage.get_archetype(id2).is_some());
        assert!(storage.get_archetype(id3).is_some());

        // Test entity->archetype mapping
        let entity = unsafe { Entity::from_raw(42) };
        assert!(storage.get_entity_archetype(entity).is_none());

        storage.set_entity_archetype(entity, id1);
        assert_eq!(storage.get_entity_archetype(entity), Some(id1));

        // Test remove_entity
        let removed = storage.remove_entity(entity);
        assert_eq!(removed, Some(id1));
        assert!(storage.get_entity_archetype(entity).is_none());

        // Test archetypes() iterator
        let count = storage.archetypes().count();
        assert_eq!(count, 3);

        // Test iter() (alias)
        let count2 = storage.iter().count();
        assert_eq!(count2, 3);

        // Test archetypes_mut()
        let mut_count = storage.archetypes_mut().count();
        assert_eq!(mut_count, 3);

        // Test archetypes_with_component
        let with_health = storage
            .archetypes_with_component(TypeId::of::<Health>())
            .count();
        assert_eq!(with_health, 2); // sig1 and sig3 have Health

        let with_position = storage
            .archetypes_with_component(TypeId::of::<Position>())
            .count();
        assert_eq!(with_position, 2); // sig2 and sig3 have Position

        let with_nothing = storage
            .archetypes_with_component(TypeId::of::<i32>())
            .count();
        assert_eq!(with_nothing, 0);
    }

    // ===========================================================================
    // Mutation-Resistant Remediation Tests: Blob Iteration & Storage Boundaries
    // ===========================================================================
    // Targets 9 missed mutants in archetype.rs shard 1/6:
    //   iter_components_blob → None / Some((empty,empty)) / delete !
    //   iter_components_blob_mut → None / Some((empty,empty)) / delete !
    //   get_or_create_archetype_with_blob: += → -=/*=
    //   remove_entity: < → <=

    #[test]
    fn test_iter_components_blob_returns_correct_data() {
        // Kills: iter_components_blob → None (would fail unwrap)
        // Kills: iter_components_blob → Some(([], [])) (wrong length)
        // Kills: delete `!` in `!self.uses_blob` (would skip blob archetypes)
        use crate::component_meta::ComponentMeta;

        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());

        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let mut archetype = Archetype::new_with_blob(ArchetypeId(0), sig, metas)
            .expect("matching ComponentMeta must construct a blob archetype");

        // Add entities using typed blob path
        let e1 = unsafe { Entity::from_raw(1) };
        let e2 = unsafe { Entity::from_raw(2) };
        let e3 = unsafe { Entity::from_raw(3) };

        archetype.entity_index.insert(e1);
        archetype.entities.push(e1);
        archetype.push_component_typed(Health(100));

        archetype.entity_index.insert(e2);
        archetype.entities.push(e2);
        archetype.push_component_typed(Health(200));

        archetype.entity_index.insert(e3);
        archetype.entities.push(e3);
        archetype.push_component_typed(Health(300));

        // Verify iter_components_blob returns correct entities and values
        let (entities, healths) = archetype
            .iter_components_blob::<Health>()
            .expect("blob archetype must return Some for registered component");

        assert_eq!(entities.len(), 3, "must return all 3 entities");
        assert_eq!(healths.len(), 3, "must return all 3 component values");

        assert_eq!(entities[0], e1);
        assert_eq!(entities[1], e2);
        assert_eq!(entities[2], e3);

        assert_eq!(healths[0], Health(100));
        assert_eq!(healths[1], Health(200));
        assert_eq!(healths[2], Health(300));

        // Non-blob archetype returns None
        let box_sig = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let box_archetype = Archetype::new(ArchetypeId(1), box_sig);
        assert!(
            box_archetype.iter_components_blob::<Health>().is_none(),
            "non-blob archetype must return None"
        );

        // Wrong component type returns None
        assert!(
            archetype.iter_components_blob::<Position>().is_none(),
            "unregistered component type must return None"
        );
    }

    #[test]
    fn test_iter_components_blob_mut_returns_correct_data_and_allows_mutation() {
        // Kills: iter_components_blob_mut → None / Some(([], []))  / delete !
        use crate::component_meta::ComponentMeta;

        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());

        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let mut archetype = Archetype::new_with_blob(ArchetypeId(0), sig, metas)
            .expect("matching ComponentMeta must construct a blob archetype");

        let e1 = unsafe { Entity::from_raw(1) };
        let e2 = unsafe { Entity::from_raw(2) };

        archetype.entity_index.insert(e1);
        archetype.entities.push(e1);
        archetype.push_component_typed(Health(50));

        archetype.entity_index.insert(e2);
        archetype.entities.push(e2);
        archetype.push_component_typed(Health(75));

        // Mutate through blob_mut
        {
            let (entities, healths) = archetype
                .iter_components_blob_mut::<Health>()
                .expect("blob archetype must return Some");

            assert_eq!(entities.len(), 2);
            assert_eq!(healths.len(), 2);
            assert_eq!(healths[0], Health(50));
            assert_eq!(healths[1], Health(75));

            // Mutate
            healths[0] = Health(999);
            healths[1] = Health(888);
        }

        // Verify mutations persisted via immutable path
        let (_, healths_after) = archetype.iter_components_blob::<Health>().unwrap();
        assert_eq!(healths_after[0], Health(999));
        assert_eq!(healths_after[1], Health(888));
    }

    #[test]
    fn test_get_or_create_archetype_with_blob_increments_id() {
        // Kills: next_id += 1 → next_id -= 1 / next_id *= 1
        // Verifies that each new blob archetype gets a strictly increasing ID
        use crate::component_meta::ComponentMeta;

        let mut storage = ArchetypeStorage::new();

        let sig1 = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let mut metas1 = HashMap::new();
        metas1.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());

        let sig2 = ArchetypeSignature::new(vec![TypeId::of::<Position>()]);
        let mut metas2 = HashMap::new();
        metas2.insert(TypeId::of::<Position>(), ComponentMeta::of::<Position>());

        let sig3 = ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]);
        let mut metas3 = HashMap::new();
        metas3.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        metas3.insert(TypeId::of::<Position>(), ComponentMeta::of::<Position>());

        let id1 = storage
            .get_or_create_archetype_with_blob(sig1.clone(), metas1)
            .expect("matching ComponentMeta must construct a blob archetype");
        let id2 = storage
            .get_or_create_archetype_with_blob(sig2.clone(), metas2)
            .expect("matching ComponentMeta must construct a blob archetype");
        let id3 = storage
            .get_or_create_archetype_with_blob(sig3.clone(), metas3)
            .expect("matching ComponentMeta must construct a blob archetype");

        // IDs must be strictly increasing
        assert!(id2.0 > id1.0, "id2 ({}) must be > id1 ({})", id2.0, id1.0);
        assert!(id3.0 > id2.0, "id3 ({}) must be > id2 ({})", id3.0, id2.0);
        assert_eq!(id1.0 + 1, id2.0, "IDs should be consecutive");
        assert_eq!(id2.0 + 1, id3.0, "IDs should be consecutive");

        // Re-requesting same signature returns same ID (no increment)
        let metas1_dup = {
            let mut m = HashMap::new();
            m.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
            m
        };
        let id1_dup = storage
            .get_or_create_archetype_with_blob(sig1, metas1_dup)
            .expect("matching ComponentMeta must reuse a blob archetype");
        assert_eq!(id1, id1_dup, "duplicate signature must return same ID");

        // Archetype is actually usable for blob operations
        let arch = storage.get_archetype(id1).unwrap();
        assert!(arch.uses_blob(), "blob archetype must use blob mode");
    }

    #[test]
    fn test_remove_entity_boundary_at_len() {
        // Kills: remove_entity < → <= (entity at exactly vec.len()-1 must work)
        // With `<=`, entity.id == vec.len() would enter the branch and OOB.
        let mut storage = ArchetypeStorage::new();
        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let arch_id = storage.get_or_create_archetype(sig);

        // Entity with id=0 (so index = 0)
        let e0 = unsafe { Entity::from_raw(0) };
        storage.set_entity_archetype(e0, arch_id);

        // Entity with id=1 (so index = 1, which is entity_to_archetype.len()-1 after resize)
        let e1 = unsafe { Entity::from_raw(1) };
        storage.set_entity_archetype(e1, arch_id);

        // Entity with id exactly at len boundary — the vec length should be 2
        // Removing entity 1 (id=1, len is 2, 1 < 2 is true → enters branch)
        let result = storage.remove_entity(e1);
        assert_eq!(result, Some(arch_id), "entity at len-1 must be removable");

        // Entity just beyond the vec length — should return None cleanly
        let e_beyond = unsafe { Entity::from_raw(2) };
        let result_beyond = storage.remove_entity(e_beyond);
        assert_eq!(result_beyond, None, "entity beyond vec length must be None");

        // Verify e0 is still tracked
        assert_eq!(storage.get_entity_archetype(e0), Some(arch_id));
        // Verify e1 is gone
        assert_eq!(storage.get_entity_archetype(e1), None);
    }

    fn health_blob_archetype() -> Archetype {
        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        Archetype::new_with_blob(
            ArchetypeId(0),
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching ComponentMeta must construct a blob archetype")
    }

    fn assert_archetype_empty(archetype: &Archetype) {
        assert_eq!(archetype.len(), 0);
        assert!(archetype.entities_vec().is_empty());
        let entity = unsafe { Entity::from_raw(1) };
        assert!(archetype.get::<Health>(entity).is_none());
    }

    #[test]
    fn new_with_blob_rejects_mismatched_component_meta() {
        use crate::component_meta::ComponentMeta;

        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<u64>(), ComponentMeta::of::<u8>());
        match Archetype::new_with_blob(
            ArchetypeId(0),
            ArchetypeSignature::new(vec![TypeId::of::<u64>()]),
            metas,
        ) {
            Err(err) => assert_eq!(
                err,
                ArchetypeBlobError::MismatchedComponentMeta {
                    key: TypeId::of::<u64>(),
                    meta_type_id: TypeId::of::<u8>(),
                }
            ),
            Ok(_) => panic!("mismatched TypeId -> ComponentMeta must be rejected"),
        }
    }

    macro_rules! mismatch_key {
        ($name:ident) => {
            #[derive(Clone, Debug)]
            struct $name;
        };
    }

    mismatch_key!(MismatchKey00);
    mismatch_key!(MismatchKey01);
    mismatch_key!(MismatchKey02);
    mismatch_key!(MismatchKey03);
    mismatch_key!(MismatchKey04);
    mismatch_key!(MismatchKey05);
    mismatch_key!(MismatchKey06);
    mismatch_key!(MismatchKey07);
    mismatch_key!(MismatchKey08);
    mismatch_key!(MismatchKey09);
    mismatch_key!(MismatchKey10);
    mismatch_key!(MismatchKey11);
    mismatch_key!(MismatchKey12);
    mismatch_key!(MismatchKey13);
    mismatch_key!(MismatchKey14);
    mismatch_key!(MismatchKey15);
    mismatch_key!(MismatchKey16);
    mismatch_key!(MismatchKey17);
    mismatch_key!(MismatchKey18);
    mismatch_key!(MismatchKey19);
    mismatch_key!(MismatchKey20);
    mismatch_key!(MismatchKey21);
    mismatch_key!(MismatchKey22);
    mismatch_key!(MismatchKey23);
    mismatch_key!(MismatchKey24);
    mismatch_key!(MismatchKey25);
    mismatch_key!(MismatchKey26);
    mismatch_key!(MismatchKey27);
    mismatch_key!(MismatchKey28);
    mismatch_key!(MismatchKey29);
    mismatch_key!(MismatchKey30);
    mismatch_key!(MismatchKey31);

    fn mismatch_key_types() -> [TypeId; 32] {
        [
            TypeId::of::<MismatchKey00>(),
            TypeId::of::<MismatchKey01>(),
            TypeId::of::<MismatchKey02>(),
            TypeId::of::<MismatchKey03>(),
            TypeId::of::<MismatchKey04>(),
            TypeId::of::<MismatchKey05>(),
            TypeId::of::<MismatchKey06>(),
            TypeId::of::<MismatchKey07>(),
            TypeId::of::<MismatchKey08>(),
            TypeId::of::<MismatchKey09>(),
            TypeId::of::<MismatchKey10>(),
            TypeId::of::<MismatchKey11>(),
            TypeId::of::<MismatchKey12>(),
            TypeId::of::<MismatchKey13>(),
            TypeId::of::<MismatchKey14>(),
            TypeId::of::<MismatchKey15>(),
            TypeId::of::<MismatchKey16>(),
            TypeId::of::<MismatchKey17>(),
            TypeId::of::<MismatchKey18>(),
            TypeId::of::<MismatchKey19>(),
            TypeId::of::<MismatchKey20>(),
            TypeId::of::<MismatchKey21>(),
            TypeId::of::<MismatchKey22>(),
            TypeId::of::<MismatchKey23>(),
            TypeId::of::<MismatchKey24>(),
            TypeId::of::<MismatchKey25>(),
            TypeId::of::<MismatchKey26>(),
            TypeId::of::<MismatchKey27>(),
            TypeId::of::<MismatchKey28>(),
            TypeId::of::<MismatchKey29>(),
            TypeId::of::<MismatchKey30>(),
            TypeId::of::<MismatchKey31>(),
        ]
    }

    fn mismatched_key_metas() -> (Vec<TypeId>, HashMap<TypeId, ComponentMeta>) {
        // Thirty-two mismatched keys make a HashMap walk unlikely to report the
        // lowest TypeId. Each key stores Health's meta.
        let keys = mismatch_key_types().to_vec();
        let mut metas = HashMap::new();
        for key in &keys {
            metas.insert(*key, ComponentMeta::of::<Health>());
        }
        (keys, metas)
    }

    fn expected_lowest_mismatch(
        keys: &[TypeId],
        metas: &HashMap<TypeId, ComponentMeta>,
    ) -> ArchetypeBlobError {
        let key = *keys.iter().min().expect("mismatch keys");
        let meta_type_id = metas.get(&key).expect("mismatched meta").type_id();
        ArchetypeBlobError::MismatchedComponentMeta { key, meta_type_id }
    }

    #[test]
    fn new_with_blob_reports_lowest_mismatched_meta_key() {
        // Eight fresh maps. The 32 mismatched keys are the HashMap-order lock.
        for _ in 0..8 {
            let (keys, metas) = mismatched_key_metas();
            let expected = expected_lowest_mismatch(&keys, &metas);
            match Archetype::new_with_blob(ArchetypeId(0), ArchetypeSignature::new(keys), metas) {
                Err(err) => assert_eq!(err, expected),
                Ok(_) => panic!("thirty-two mismatched metas must fail"),
            }
        }
    }

    #[test]
    fn new_with_blob_rejects_missing_component_meta() {
        use crate::component_meta::ComponentMeta;

        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        match Archetype::new_with_blob(
            ArchetypeId(0),
            ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]),
            metas,
        ) {
            Err(err) => assert_eq!(
                err,
                ArchetypeBlobError::MissingComponentMeta {
                    type_id: TypeId::of::<Position>(),
                }
            ),
            Ok(_) => panic!("missing ComponentMeta for a signature type must be rejected"),
        }
    }

    #[test]
    fn get_or_create_archetype_with_blob_rejects_mismatched_and_missing_metas() {
        use crate::component_meta::ComponentMeta;

        let mut storage = ArchetypeStorage::new();
        let mut mismatched = HashMap::new();
        mismatched.insert(TypeId::of::<u64>(), ComponentMeta::of::<u8>());
        let mismatch_err = storage
            .get_or_create_archetype_with_blob(
                ArchetypeSignature::new(vec![TypeId::of::<u64>()]),
                mismatched,
            )
            .expect_err("storage must reject mismatched ComponentMeta");
        assert!(matches!(
            mismatch_err,
            ArchetypeBlobError::MismatchedComponentMeta { .. }
        ));
        assert_eq!(storage.iter().count(), 0);

        let missing_err = storage
            .get_or_create_archetype_with_blob(
                ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
                HashMap::new(),
            )
            .expect_err("storage must reject missing ComponentMeta");
        assert_eq!(
            missing_err,
            ArchetypeBlobError::MissingComponentMeta {
                type_id: TypeId::of::<Health>(),
            }
        );
        assert_eq!(storage.iter().count(), 0);

        let mut partial = HashMap::new();
        partial.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        let partial_err = storage
            .get_or_create_archetype_with_blob(
                ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]),
                partial,
            )
            .expect_err("storage must reject a signature type with no ComponentMeta");
        assert_eq!(
            partial_err,
            ArchetypeBlobError::MissingComponentMeta {
                type_id: TypeId::of::<Position>(),
            }
        );
        assert_eq!(storage.iter().count(), 0);
    }

    #[test]
    fn add_entity_typed_raw_rejects_non_blob_without_desync() {
        let mut archetype = Archetype::new(
            ArchetypeId(0),
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
        );
        let entity = unsafe { Entity::from_raw(1) };
        let health = Health(7);
        let err = unsafe {
            archetype.add_entity_typed_raw(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &health as *const Health as *const u8,
                )],
            )
        }
        .expect_err("Box-mode archetypes must reject raw blob insertion");
        assert_eq!(err, ArchetypeBlobError::NotBlobStorage);
        assert_archetype_empty(&archetype);
    }

    #[test]
    fn add_entity_typed_raw_rejects_incomplete_and_duplicate_slices_without_desync() {
        let mut archetype = health_blob_archetype();
        let entity = unsafe { Entity::from_raw(1) };
        let health = Health(11);
        let position = Position(1.0, 2.0);

        let incomplete = unsafe { archetype.add_entity_typed_raw(entity, &[]) }
            .expect_err("empty slice must be rejected");
        assert_eq!(incomplete, ArchetypeBlobError::IncompleteComponents);
        assert_archetype_empty(&archetype);

        let duplicate = unsafe {
            archetype.add_entity_typed_raw(
                entity,
                &[
                    (
                        TypeId::of::<Health>(),
                        &health as *const Health as *const u8,
                    ),
                    (
                        TypeId::of::<Health>(),
                        &health as *const Health as *const u8,
                    ),
                ],
            )
        }
        .expect_err("duplicate TypeIds must be rejected");
        assert_eq!(
            duplicate,
            ArchetypeBlobError::DuplicateTypeId {
                type_id: TypeId::of::<Health>(),
            }
        );
        assert_archetype_empty(&archetype);

        let unknown = unsafe {
            archetype.add_entity_typed_raw(
                entity,
                &[(
                    TypeId::of::<Position>(),
                    &position as *const Position as *const u8,
                )],
            )
        }
        .expect_err("TypeIds outside the signature must be rejected");
        assert_eq!(
            unknown,
            ArchetypeBlobError::UnknownComponent {
                type_id: TypeId::of::<Position>(),
            }
        );
        assert_archetype_empty(&archetype);
    }

    #[test]
    fn add_entity_typed_raw_with_tick_rejects_invalid_input_without_desync() {
        let mut archetype = health_blob_archetype();
        let entity = unsafe { Entity::from_raw(1) };
        let health = Health(3);

        let mut box_archetype = Archetype::new(
            ArchetypeId(1),
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
        );
        let non_blob = unsafe {
            box_archetype.add_entity_typed_raw_with_tick(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &health as *const Health as *const u8,
                )],
                9,
            )
        }
        .expect_err("with_tick must reject non-blob archetypes");
        assert_eq!(non_blob, ArchetypeBlobError::NotBlobStorage);
        assert_archetype_empty(&box_archetype);

        let incomplete = unsafe { archetype.add_entity_typed_raw_with_tick(entity, &[], 4) }
            .expect_err("with_tick must reject incomplete slices");
        assert_eq!(incomplete, ArchetypeBlobError::IncompleteComponents);
        assert_archetype_empty(&archetype);

        unsafe {
            archetype
                .add_entity_typed_raw_with_tick(
                    entity,
                    &[(
                        TypeId::of::<Health>(),
                        &health as *const Health as *const u8,
                    )],
                    12,
                )
                .expect("complete slice must insert");
        }
        assert_eq!(archetype.len(), 1);
        assert_eq!(archetype.get::<Health>(entity), Some(&Health(3)));
        assert_eq!(archetype.get_change_tick::<Health>(entity), Some(12));
    }

    #[test]
    fn add_entity_typed_raw_rejects_null_pointer_without_desync() {
        let mut archetype = health_blob_archetype();
        let entity = unsafe { Entity::from_raw(1) };
        let err = unsafe {
            archetype.add_entity_typed_raw(entity, &[(TypeId::of::<Health>(), std::ptr::null())])
        }
        .expect_err("null component pointers must be rejected");
        assert_eq!(
            err,
            ArchetypeBlobError::NullComponentPointer {
                type_id: TypeId::of::<Health>(),
            }
        );
        assert_archetype_empty(&archetype);
    }

    #[test]
    fn new_with_blob_rejects_duplicate_and_unsorted_signatures() {
        use crate::component_meta::ComponentMeta;

        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        match Archetype::new_with_blob(
            ArchetypeId(0),
            ArchetypeSignature {
                components: vec![TypeId::of::<Health>(), TypeId::of::<Health>()],
            },
            metas,
        ) {
            Err(err) => assert_eq!(err, ArchetypeBlobError::InvalidSignature),
            Ok(_) => panic!("duplicate signature TypeIds must be rejected"),
        }

        let mut ordered = vec![TypeId::of::<Health>(), TypeId::of::<Position>()];
        ordered.sort_unstable();
        ordered.reverse();
        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        metas.insert(TypeId::of::<Position>(), ComponentMeta::of::<Position>());
        match Archetype::new_with_blob(
            ArchetypeId(0),
            ArchetypeSignature {
                components: ordered,
            },
            metas,
        ) {
            Err(err) => assert_eq!(err, ArchetypeBlobError::InvalidSignature),
            Ok(_) => panic!("unsorted signature TypeIds must be rejected"),
        }
    }

    #[test]
    fn get_or_create_archetype_with_blob_rejects_duplicate_signature() {
        use crate::component_meta::ComponentMeta;

        let mut storage = ArchetypeStorage::new();
        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        let err = storage
            .get_or_create_archetype_with_blob(
                ArchetypeSignature {
                    components: vec![TypeId::of::<Health>(), TypeId::of::<Health>()],
                },
                metas,
            )
            .expect_err("storage must reject a duplicate signature");
        assert_eq!(err, ArchetypeBlobError::InvalidSignature);
        assert_eq!(storage.iter().count(), 0);
    }

    #[test]
    fn add_entity_typed_raw_rejects_misaligned_pointer_without_desync() {
        let mut archetype = health_blob_archetype();
        let entity = unsafe { Entity::from_raw(1) };
        let mut bytes = [0u8; 16];
        let align = std::mem::align_of::<Health>();
        assert!(align > 1, "Health must need alignment for this probe");
        // `[u8; 16]` has alignment 1, so the base address is not guaranteed to
        // make `base + 1` misaligned. One of the first `align` offsets is.
        let misaligned = (0..align)
            .map(|offset| unsafe { bytes.as_mut_ptr().add(offset) })
            .find(|ptr| !ptr.addr().is_multiple_of(align))
            .expect("a byte buffer has a misaligned Health address");

        let err = unsafe {
            archetype.add_entity_typed_raw(entity, &[(TypeId::of::<Health>(), misaligned)])
        }
        .expect_err("misaligned component pointers must be rejected");
        assert_eq!(
            err,
            ArchetypeBlobError::MisalignedComponentPointer {
                type_id: TypeId::of::<Health>(),
            }
        );
        assert_archetype_empty(&archetype);

        let err = unsafe {
            archetype.add_entity_typed_raw_with_tick(
                entity,
                &[(TypeId::of::<Health>(), misaligned)],
                3,
            )
        }
        .expect_err("with_tick must reject misaligned pointers");
        assert_eq!(
            err,
            ArchetypeBlobError::MisalignedComponentPointer {
                type_id: TypeId::of::<Health>(),
            }
        );
        assert_archetype_empty(&archetype);
    }

    #[test]
    fn add_entity_typed_raw_rejects_signature_mutated_to_duplicates() {
        let mut archetype = health_blob_archetype();
        let entity = unsafe { Entity::from_raw(1) };
        let health = Health(4);
        archetype.signature.components.push(TypeId::of::<Health>());

        let err = unsafe {
            archetype.add_entity_typed_raw(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &health as *const Health as *const u8,
                )],
            )
        }
        .expect_err("a signature rewritten to duplicates must be rejected");
        assert_eq!(err, ArchetypeBlobError::InvalidSignature);
        assert_archetype_empty(&archetype);
    }

    #[test]
    fn add_entity_typed_raw_clones_each_signature_type_once() {
        let mut archetype = health_blob_archetype();
        let first = unsafe { Entity::from_raw(1) };
        let second = unsafe { Entity::from_raw(2) };
        let a = Health(10);
        let b = Health(20);
        unsafe {
            archetype
                .add_entity_typed_raw(
                    first,
                    &[(TypeId::of::<Health>(), &a as *const Health as *const u8)],
                )
                .expect("first insert");
            archetype
                .add_entity_typed_raw(
                    second,
                    &[(TypeId::of::<Health>(), &b as *const Health as *const u8)],
                )
                .expect("second insert");
        }
        assert_eq!(archetype.get::<Health>(first), Some(&Health(10)));
        assert_eq!(archetype.get::<Health>(second), Some(&Health(20)));
        let (entities, healths) = archetype
            .iter_components_blob::<Health>()
            .expect("blob column");
        assert_eq!(entities.len(), 2);
        assert_eq!(healths, &[Health(10), Health(20)]);
    }

    #[test]
    fn add_entity_typed_raw_rejects_empty_signature_rewrite_without_desync() {
        let mut archetype = health_blob_archetype();
        let entity = unsafe { Entity::from_raw(1) };
        archetype.signature.components.clear();

        let err = unsafe { archetype.add_entity_typed_raw(entity, &[]) }
            .expect_err("an emptied live signature must not insert");
        assert_eq!(err, ArchetypeBlobError::SignatureColumnMismatch);
        assert_archetype_empty(&archetype);
        let (entities, healths) = archetype
            .iter_components_blob::<Health>()
            .expect("constructed Health column remains");
        assert_eq!(entities.len(), 0);
        assert_eq!(healths.len(), 0);
    }

    #[test]
    fn add_entity_typed_raw_rejects_subset_signature_rewrite_without_desync() {
        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        metas.insert(TypeId::of::<Position>(), ComponentMeta::of::<Position>());
        let mut archetype = Archetype::new_with_blob(
            ArchetypeId(0),
            ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]),
            metas,
        )
        .expect("matching metas construct");
        let entity = unsafe { Entity::from_raw(1) };
        archetype
            .signature
            .components
            .retain(|ty| *ty == TypeId::of::<Health>());
        let health = Health(9);

        let err = unsafe {
            archetype.add_entity_typed_raw(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &health as *const Health as *const u8,
                )],
            )
        }
        .expect_err("a subset live signature must not insert");
        assert_eq!(err, ArchetypeBlobError::SignatureColumnMismatch);
        assert_eq!(archetype.len(), 0);
        assert!(archetype.get::<Health>(entity).is_none());
        assert!(archetype.get::<Position>(entity).is_none());
        let (entities, positions) = archetype
            .iter_components_blob::<Position>()
            .expect("constructed Position column remains");
        assert_eq!(entities.len(), 0);
        assert_eq!(positions.len(), 0);
    }

    #[test]
    fn add_entity_typed_raw_rejects_duplicate_entity_without_desync() {
        let mut archetype = health_blob_archetype();
        let entity = unsafe { Entity::from_raw(1) };
        let first = Health(1);
        let second = Health(2);
        unsafe {
            archetype
                .add_entity_typed_raw(
                    entity,
                    &[(TypeId::of::<Health>(), &first as *const Health as *const u8)],
                )
                .expect("first insert");
        }

        let err = unsafe {
            archetype.add_entity_typed_raw(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &second as *const Health as *const u8,
                )],
            )
        }
        .expect_err("duplicate entity must be rejected");
        assert_eq!(err, ArchetypeBlobError::DuplicateEntity);
        assert_eq!(archetype.len(), 1);
        assert_eq!(archetype.get::<Health>(entity), Some(&Health(1)));
        let (entities, healths) = archetype
            .iter_components_blob::<Health>()
            .expect("Health column");
        assert_eq!(entities.len(), 1);
        assert_eq!(healths, &[Health(1)]);

        let err = unsafe {
            archetype.add_entity_typed_raw_with_tick(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &second as *const Health as *const u8,
                )],
                4,
            )
        }
        .expect_err("with_tick must reject a duplicate entity");
        assert_eq!(err, ArchetypeBlobError::DuplicateEntity);
        assert_eq!(archetype.len(), 1);
        assert_eq!(archetype.get::<Health>(entity), Some(&Health(1)));
    }

    #[test]
    fn remove_entity_keeps_blob_get_aligned_with_survivor() {
        let mut archetype = health_blob_archetype();
        let first = unsafe { Entity::from_raw(1) };
        let second = unsafe { Entity::from_raw(2) };
        let third = unsafe { Entity::from_raw(3) };
        let health_first = Health(1);
        let health_second = Health(2);
        unsafe {
            archetype
                .add_entity_typed_raw(
                    first,
                    &[(
                        TypeId::of::<Health>(),
                        &health_first as *const Health as *const u8,
                    )],
                )
                .expect("first insert");
            archetype
                .add_entity_typed_raw(
                    second,
                    &[(
                        TypeId::of::<Health>(),
                        &health_second as *const Health as *const u8,
                    )],
                )
                .expect("second insert");
        }

        assert_eq!(archetype.remove_entity(first), Some(0));
        assert_eq!(archetype.len(), 1);
        assert_eq!(archetype.get::<Health>(first), None);
        assert_eq!(archetype.get::<Health>(second), Some(&Health(2)));
        assert_eq!(archetype.entities_vec(), &[second]);
        let (_, healths) = archetype
            .iter_components_blob::<Health>()
            .expect("Health column");
        assert_eq!(healths, &[Health(2)]);

        let health_third = Health(3);
        unsafe {
            archetype
                .add_entity_typed_raw(
                    third,
                    &[(
                        TypeId::of::<Health>(),
                        &health_third as *const Health as *const u8,
                    )],
                )
                .expect("insert after a lockstep remove must succeed");
        }
        assert_eq!(archetype.get::<Health>(second), Some(&Health(2)));
        assert_eq!(archetype.get::<Health>(third), Some(&Health(3)));
    }

    #[test]
    fn remove_entity_components_keeps_blob_get_aligned_with_survivor() {
        let mut archetype = health_blob_archetype();
        let first = unsafe { Entity::from_raw(1) };
        let second = unsafe { Entity::from_raw(2) };
        let third = unsafe { Entity::from_raw(3) };
        let health_first = Health(5);
        let health_second = Health(6);
        unsafe {
            archetype
                .add_entity_typed_raw(
                    first,
                    &[(
                        TypeId::of::<Health>(),
                        &health_first as *const Health as *const u8,
                    )],
                )
                .expect("first insert");
            archetype
                .add_entity_typed_raw(
                    second,
                    &[(
                        TypeId::of::<Health>(),
                        &health_second as *const Health as *const u8,
                    )],
                )
                .expect("second insert");
        }

        let removed = archetype.remove_entity_components(first);
        assert!(removed.is_empty());
        assert_eq!(archetype.len(), 1);
        assert_eq!(archetype.get::<Health>(first), None);
        assert_eq!(archetype.get::<Health>(second), Some(&Health(6)));
        assert_eq!(archetype.entities_vec(), &[second]);
        let (_, healths) = archetype
            .iter_components_blob::<Health>()
            .expect("Health column");
        assert_eq!(healths, &[Health(6)]);

        let health_third = Health(7);
        unsafe {
            archetype
                .add_entity_typed_raw(
                    third,
                    &[(
                        TypeId::of::<Health>(),
                        &health_third as *const Health as *const u8,
                    )],
                )
                .expect("insert after a lockstep component remove must succeed");
        }
        assert_eq!(archetype.get::<Health>(second), Some(&Health(6)));
        assert_eq!(archetype.get::<Health>(third), Some(&Health(7)));
    }

    thread_local! {
        static BLOB_DROP_ORDER: std::cell::RefCell<Vec<TypeId>> =
            const { std::cell::RefCell::new(Vec::new()) };
    }

    macro_rules! drop_mark {
        ($name:ident) => {
            #[derive(Debug)]
            struct $name;
            impl Clone for $name {
                fn clone(&self) -> Self {
                    Self
                }
            }
            impl Drop for $name {
                fn drop(&mut self) {
                    BLOB_DROP_ORDER.with(|order| order.borrow_mut().push(TypeId::of::<$name>()));
                }
            }
        };
    }

    drop_mark!(DropMarkA);
    drop_mark!(DropMarkB);
    drop_mark!(DropMarkC);
    drop_mark!(DropMarkD);
    drop_mark!(DropMarkE);
    drop_mark!(DropMarkF);
    drop_mark!(DropMarkG);
    drop_mark!(DropMarkH);

    fn drop_mark_type_ids() -> [TypeId; 8] {
        [
            TypeId::of::<DropMarkA>(),
            TypeId::of::<DropMarkB>(),
            TypeId::of::<DropMarkC>(),
            TypeId::of::<DropMarkD>(),
            TypeId::of::<DropMarkE>(),
            TypeId::of::<DropMarkF>(),
            TypeId::of::<DropMarkG>(),
            TypeId::of::<DropMarkH>(),
        ]
    }

    fn drop_mark_blob_archetype() -> Archetype {
        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<DropMarkA>(), ComponentMeta::of::<DropMarkA>());
        metas.insert(TypeId::of::<DropMarkB>(), ComponentMeta::of::<DropMarkB>());
        metas.insert(TypeId::of::<DropMarkC>(), ComponentMeta::of::<DropMarkC>());
        metas.insert(TypeId::of::<DropMarkD>(), ComponentMeta::of::<DropMarkD>());
        metas.insert(TypeId::of::<DropMarkE>(), ComponentMeta::of::<DropMarkE>());
        metas.insert(TypeId::of::<DropMarkF>(), ComponentMeta::of::<DropMarkF>());
        metas.insert(TypeId::of::<DropMarkG>(), ComponentMeta::of::<DropMarkG>());
        metas.insert(TypeId::of::<DropMarkH>(), ComponentMeta::of::<DropMarkH>());
        Archetype::new_with_blob(
            ArchetypeId(0),
            ArchetypeSignature::new(drop_mark_type_ids().to_vec()),
            metas,
        )
        .expect("matching drop-mark metas must construct")
    }

    fn insert_drop_marks(archetype: &mut Archetype, entity: Entity) {
        let a = DropMarkA;
        let b = DropMarkB;
        let c = DropMarkC;
        let d = DropMarkD;
        let e = DropMarkE;
        let f = DropMarkF;
        let g = DropMarkG;
        let h = DropMarkH;
        unsafe {
            archetype
                .add_entity_typed_raw(
                    entity,
                    &[
                        (
                            TypeId::of::<DropMarkA>(),
                            &a as *const DropMarkA as *const u8,
                        ),
                        (
                            TypeId::of::<DropMarkB>(),
                            &b as *const DropMarkB as *const u8,
                        ),
                        (
                            TypeId::of::<DropMarkC>(),
                            &c as *const DropMarkC as *const u8,
                        ),
                        (
                            TypeId::of::<DropMarkD>(),
                            &d as *const DropMarkD as *const u8,
                        ),
                        (
                            TypeId::of::<DropMarkE>(),
                            &e as *const DropMarkE as *const u8,
                        ),
                        (
                            TypeId::of::<DropMarkF>(),
                            &f as *const DropMarkF as *const u8,
                        ),
                        (
                            TypeId::of::<DropMarkG>(),
                            &g as *const DropMarkG as *const u8,
                        ),
                        (
                            TypeId::of::<DropMarkH>(),
                            &h as *const DropMarkH as *const u8,
                        ),
                    ],
                )
                .expect("drop-mark insert");
        }
    }

    fn expected_drop_mark_order() -> Vec<TypeId> {
        let mut order = drop_mark_type_ids().to_vec();
        order.sort_unstable();
        order
    }

    fn assert_fresh_drop_order(remove: impl Fn(&mut Archetype, Entity)) {
        // Eight columns make a HashMap walk unlikely to match TypeId order.
        // Fresh archetypes repeat that check on new column maps.
        for trial in 0..8 {
            let mut archetype = drop_mark_blob_archetype();
            let entity = unsafe { Entity::from_raw(trial + 1) };
            insert_drop_marks(&mut archetype, entity);
            BLOB_DROP_ORDER.with(|order| order.borrow_mut().clear());
            remove(&mut archetype, entity);
            let observed = BLOB_DROP_ORDER.with(|order| order.borrow().clone());
            assert_eq!(observed, expected_drop_mark_order());
        }
    }

    #[test]
    fn remove_entity_drops_blob_columns_in_typeid_order() {
        assert_fresh_drop_order(|archetype, entity| {
            assert_eq!(archetype.remove_entity(entity), Some(0));
        });
    }

    #[test]
    fn remove_entity_components_drops_blob_columns_in_typeid_order() {
        assert_fresh_drop_order(|archetype, entity| {
            let removed = archetype.remove_entity_components(entity);
            assert!(removed.is_empty());
        });
    }

    #[test]
    fn drop_archetype_drops_blob_columns_in_typeid_order() {
        for trial in 0..8 {
            let mut archetype = drop_mark_blob_archetype();
            let entity = unsafe { Entity::from_raw(trial + 1) };
            insert_drop_marks(&mut archetype, entity);
            BLOB_DROP_ORDER.with(|order| order.borrow_mut().clear());
            drop(archetype);
            let observed = BLOB_DROP_ORDER.with(|order| order.borrow().clone());
            assert_eq!(observed, expected_drop_mark_order());
        }
    }

    thread_local! {
        static CLONE_PANIC_ARMED: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
        static CLONES_THIS_INSERT: std::cell::Cell<u32> = const { std::cell::Cell::new(0) };
    }

    fn clone_maybe_panic() {
        CLONE_PANIC_ARMED.with(|armed| {
            if !armed.get() {
                return;
            }
            CLONES_THIS_INSERT.with(|count| {
                let next = count.get() + 1;
                count.set(next);
                if next >= 2 {
                    panic!("clone panic");
                }
            });
        });
    }

    #[derive(Debug, PartialEq)]
    struct RollbackHealth(i32);

    impl Clone for RollbackHealth {
        fn clone(&self) -> Self {
            clone_maybe_panic();
            Self(self.0)
        }
    }

    #[derive(Debug, PartialEq)]
    struct PanicCloneOnce;

    impl Clone for PanicCloneOnce {
        fn clone(&self) -> Self {
            clone_maybe_panic();
            Self
        }
    }

    fn health_and_panic_blob_archetype() -> Archetype {
        let mut metas = HashMap::new();
        metas.insert(
            TypeId::of::<RollbackHealth>(),
            ComponentMeta::of::<RollbackHealth>(),
        );
        metas.insert(
            TypeId::of::<PanicCloneOnce>(),
            ComponentMeta::of::<PanicCloneOnce>(),
        );
        Archetype::new_with_blob(
            ArchetypeId(0),
            ArchetypeSignature::new(vec![
                TypeId::of::<RollbackHealth>(),
                TypeId::of::<PanicCloneOnce>(),
            ]),
            metas,
        )
        .expect("matching metas must construct")
    }

    fn insert_health_and_panic(
        archetype: &mut Archetype,
        entity: Entity,
    ) -> Result<(), ArchetypeBlobError> {
        let health = RollbackHealth(1);
        let panic_clone = PanicCloneOnce;
        unsafe {
            archetype.add_entity_typed_raw(
                entity,
                &[
                    (
                        TypeId::of::<RollbackHealth>(),
                        &health as *const RollbackHealth as *const u8,
                    ),
                    (
                        TypeId::of::<PanicCloneOnce>(),
                        &panic_clone as *const PanicCloneOnce as *const u8,
                    ),
                ],
            )
        }
    }

    fn reset_raw_insert_order_trace() {
        RAW_INSERT_CLONE_START.with(|slot| slot.set(None));
        RAW_INSERT_GREW_ENTITY_TABLES.with(|slot| slot.set(false));
    }

    #[test]
    fn add_entity_typed_raw_rolls_back_when_clone_panics() {
        CLONE_PANIC_ARMED.with(|flag| flag.set(false));
        CLONES_THIS_INSERT.with(|count| count.set(0));
        reset_raw_insert_order_trace();
        let mut archetype = health_and_panic_blob_archetype();
        let first = unsafe { Entity::from_raw(1) };
        let second = unsafe { Entity::from_raw(2) };
        insert_health_and_panic(&mut archetype, first).expect("first insert must succeed");
        assert_eq!(archetype.len(), 1);

        CLONE_PANIC_ARMED.with(|flag| flag.set(true));
        CLONES_THIS_INSERT.with(|count| count.set(0));
        reset_raw_insert_order_trace();
        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            insert_health_and_panic(&mut archetype, second).expect("insert setup");
        }));
        assert!(panicked.is_err());
        // Clone starts while entity tables are still unchanged. Growing those
        // tables first would record len 2 here even if the guard later truncates.
        assert_eq!(
            RAW_INSERT_CLONE_START.with(|slot| slot.get()),
            Some((1, false))
        );
        assert!(!RAW_INSERT_GREW_ENTITY_TABLES.with(|slot| slot.get()));
        assert_eq!(archetype.len(), 1);
        assert_eq!(archetype.entities_vec(), &[first]);
        assert_eq!(
            archetype.get::<RollbackHealth>(first),
            Some(&RollbackHealth(1))
        );
        assert_eq!(archetype.get::<RollbackHealth>(second), None);
        let (_, healths) = archetype
            .iter_components_blob::<RollbackHealth>()
            .expect("RollbackHealth column");
        assert_eq!(healths, &[RollbackHealth(1)]);
        let (_, panics) = archetype
            .iter_components_blob::<PanicCloneOnce>()
            .expect("PanicCloneOnce column");
        assert_eq!(panics.len(), 1);

        CLONE_PANIC_ARMED.with(|flag| flag.set(false));
        reset_raw_insert_order_trace();
        insert_health_and_panic(&mut archetype, second).expect("insert after clone panic");
        assert_eq!(
            RAW_INSERT_CLONE_START.with(|slot| slot.get()),
            Some((1, false))
        );
        assert!(RAW_INSERT_GREW_ENTITY_TABLES.with(|slot| slot.get()));
        assert_eq!(archetype.len(), 2);
        assert_eq!(
            archetype.get::<RollbackHealth>(second),
            Some(&RollbackHealth(1))
        );
    }

    #[test]
    fn add_entity_typed_raw_rejects_insert_after_push_component_desync() {
        let mut archetype = health_blob_archetype();
        let entity = unsafe { Entity::from_raw(1) };
        archetype.push_component_typed(Health(77));
        assert_eq!(archetype.len(), 0);

        let health = Health(9);
        let err = unsafe {
            archetype.add_entity_typed_raw(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &health as *const Health as *const u8,
                )],
            )
        }
        .expect_err("raw insert must reject a blob column that is already longer than entities");
        assert_eq!(err, ArchetypeBlobError::TableDesync);
        assert_eq!(archetype.len(), 0);
        let (_, healths) = archetype
            .iter_components_blob::<Health>()
            .expect("Health column");
        assert_eq!(healths, &[Health(77)]);
    }

    #[test]
    fn test_query2_mut_chunk_box_columns_are_disjoint_and_mutable() {
        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]);
        let mut archetype = Archetype::new(ArchetypeId(0), sig);

        let entity = unsafe { Entity::from_raw(1) };
        let mut components = HashMap::new();
        components.insert(
            TypeId::of::<Health>(),
            Box::new(Health(10)) as Box<dyn std::any::Any + Send + Sync>,
        );
        components.insert(
            TypeId::of::<Position>(),
            Box::new(Position(1.0, 2.0)) as Box<dyn std::any::Any + Send + Sync>,
        );
        archetype.add_entity(entity, components);

        let chunk = archetype.query2_mut_chunk::<Health, Position>();
        assert_eq!(chunk.len(), 1);
        let (got_entity, health_ptr, pos_ptr) = unsafe { chunk.get_unchecked(0) };
        assert_eq!(got_entity, entity);
        unsafe {
            (*health_ptr).0 = 42;
            assert_eq!((*pos_ptr).0, 1.0);
            assert_eq!((*pos_ptr).1, 2.0);
        }
        assert_eq!(archetype.get::<Health>(entity).unwrap().0, 42);
    }

    #[test]
    #[should_panic(expected = "Query2Mut requires distinct component types A and B")]
    fn test_query2_mut_chunk_rejects_same_component_type() {
        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>()]);
        let mut archetype = Archetype::new(ArchetypeId(0), sig);

        let entity = unsafe { Entity::from_raw(1) };
        let mut components = HashMap::new();
        components.insert(
            TypeId::of::<Health>(),
            Box::new(Health(10)) as Box<dyn std::any::Any + Send + Sync>,
        );
        archetype.add_entity(entity, components);

        let _chunk = archetype.query2_mut_chunk::<Health, Health>();
    }

    #[test]
    fn test_query2_mut_chunk_blob_columns_are_disjoint_and_mutable() {
        use crate::component_meta::ComponentMeta;

        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        metas.insert(TypeId::of::<Position>(), ComponentMeta::of::<Position>());

        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]);
        let mut archetype = Archetype::new_with_blob(ArchetypeId(0), sig, metas)
            .expect("matching ComponentMeta must construct a blob archetype");

        let entity = unsafe { Entity::from_raw(1) };
        archetype.entity_index.insert(entity);
        archetype.entities.push(entity);
        archetype.push_component_typed(Health(7));
        archetype.push_component_typed(Position(3.0, 4.0));

        let chunk = archetype.query2_mut_chunk::<Health, Position>();
        assert_eq!(chunk.len(), 1);
        let (got_entity, health_ptr, pos_ptr) = unsafe { chunk.get_unchecked(0) };
        assert_eq!(got_entity, entity);
        unsafe {
            (*health_ptr).0 = 99;
            assert_eq!((*pos_ptr).0, 3.0);
            assert_eq!((*pos_ptr).1, 4.0);
        }
        assert_eq!(archetype.get::<Health>(entity).unwrap().0, 99);
    }

    #[test]
    fn test_query2_mut_chunk_blob_columns_index_every_row() {
        use crate::component_meta::ComponentMeta;

        let mut metas = HashMap::new();
        metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
        metas.insert(TypeId::of::<Position>(), ComponentMeta::of::<Position>());

        let sig = ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]);
        let mut archetype = Archetype::new_with_blob(ArchetypeId(0), sig, metas)
            .expect("matching ComponentMeta must construct a blob archetype");

        let mut entities = Vec::new();
        for i in 1..=4 {
            let entity = unsafe { Entity::from_raw(i) };
            archetype.entity_index.insert(entity);
            archetype.entities.push(entity);
            archetype.push_component_typed(Health(i as i32 * 10));
            archetype.push_component_typed(Position(i as f32, (i * 2) as f32));
            entities.push(entity);
        }

        let chunk = archetype.query2_mut_chunk::<Health, Position>();
        assert_eq!(chunk.len(), 4);
        for (row, entity) in entities.iter().enumerate() {
            let (got_entity, health_ptr, pos_ptr) = unsafe { chunk.get_unchecked(row) };
            assert_eq!(got_entity, *entity);
            unsafe {
                assert_eq!((*health_ptr).0, (row as i32 + 1) * 10);
                assert_eq!((*pos_ptr).0, (row + 1) as f32);
                assert_eq!((*pos_ptr).1, ((row + 1) * 2) as f32);
                (*health_ptr).0 += 1;
            }
        }
        for (row, entity) in entities.iter().enumerate() {
            assert_eq!(
                archetype.get::<Health>(*entity).unwrap().0,
                (row as i32 + 1) * 10 + 1
            );
        }
    }
}
