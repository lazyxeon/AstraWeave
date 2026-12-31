//! Public-API regression tests for issue #884.
//!
//! Safe callers must not be able to construct a mismatched BlobVec archetype
//! or pass raw component pointers without `unsafe`. Runtime rejection must
//! leave entity tables unchanged.

use std::any::TypeId;
use std::collections::HashMap;
use std::panic::{catch_unwind, AssertUnwindSafe};

use astraweave_ecs::archetype::{ArchetypeBlobError, ArchetypeSignature, ArchetypeStorage};
use astraweave_ecs::component_meta::ComponentMeta;
use astraweave_ecs::{Entity, World};

#[derive(Clone, Copy, Debug, PartialEq)]
struct Health(i32);

#[derive(Clone, Copy, Debug, PartialEq)]
struct Position(f32, f32);

#[test]
fn sealed_component_meta_reports_bound_type_id() {
    let meta = ComponentMeta::of::<Health>();
    assert_eq!(meta.type_id(), TypeId::of::<Health>());
    assert_eq!(meta.layout().size(), std::mem::size_of::<Health>());
    assert!(meta.matches_type::<Health>());
    assert!(!meta.matches_type::<Position>());
}

#[test]
fn public_constructors_reject_mismatched_and_missing_metas() {
    let mut storage = ArchetypeStorage::new();
    let mut bad = HashMap::new();
    bad.insert(TypeId::of::<u64>(), ComponentMeta::of::<u8>());
    let mismatch = storage
        .get_or_create_archetype_with_blob(ArchetypeSignature::new(vec![TypeId::of::<u64>()]), bad)
        .expect_err("mismatched metas must fail");
    assert!(matches!(
        mismatch,
        ArchetypeBlobError::MismatchedComponentMeta { .. }
    ));
    assert_eq!(storage.iter().count(), 0);

    let missing = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]),
            {
                let mut metas = HashMap::new();
                metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
                metas
            },
        )
        .expect_err("missing metas must fail");
    assert_eq!(
        missing,
        ArchetypeBlobError::MissingComponentMeta {
            type_id: TypeId::of::<Position>(),
        }
    );
    assert_eq!(storage.iter().count(), 0);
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

fn mismatched_key_metas() -> (Vec<TypeId>, HashMap<TypeId, ComponentMeta>) {
    // Thirty-two mismatched keys make a HashMap walk unlikely to report the
    // lowest TypeId. Each key stores Health's meta.
    let keys = vec![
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
    ];
    let mut metas = HashMap::new();
    for key in &keys {
        metas.insert(*key, ComponentMeta::of::<Health>());
    }
    (keys, metas)
}

#[test]
fn public_constructors_report_lowest_mismatched_meta_key() {
    // Eight fresh maps. The 32 mismatched keys are the HashMap-order lock.
    for _ in 0..8 {
        let (keys, metas) = mismatched_key_metas();
        let key = *keys.iter().min().expect("mismatch keys");
        let meta_type_id = metas.get(&key).expect("mismatched meta").type_id();
        let mut storage = ArchetypeStorage::new();
        let err = storage
            .get_or_create_archetype_with_blob(ArchetypeSignature::new(keys), metas)
            .expect_err("thirty-two mismatched metas must fail");
        assert_eq!(
            err,
            ArchetypeBlobError::MismatchedComponentMeta { key, meta_type_id }
        );
        assert_eq!(storage.iter().count(), 0);
    }
}

#[test]
fn public_raw_insert_rejects_invalid_slices_without_desync() {
    let mut world = World::new();
    let entity = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    let health = Health(42);
    let incomplete =
        unsafe { archetype.add_entity_typed_raw(entity, &[]) }.expect_err("incomplete slice");
    assert_eq!(incomplete, ArchetypeBlobError::IncompleteComponents);
    assert_eq!(archetype.len(), 0);
    assert!(archetype.entities_vec().is_empty());

    unsafe {
        archetype
            .add_entity_typed_raw(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &health as *const Health as *const u8,
                )],
            )
            .expect("valid raw insert");
    }
    assert_eq!(archetype.get::<Health>(entity), Some(&Health(42)));
}

#[test]
fn public_constructors_reject_duplicate_and_unsorted_signatures() {
    let mut storage = ArchetypeStorage::new();
    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let duplicate = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature {
                components: vec![TypeId::of::<Health>(), TypeId::of::<Health>()],
            },
            metas,
        )
        .expect_err("duplicate signature TypeIds must fail");
    assert_eq!(duplicate, ArchetypeBlobError::InvalidSignature);
    assert_eq!(storage.iter().count(), 0);

    let mut ordered = vec![TypeId::of::<Health>(), TypeId::of::<Position>()];
    ordered.sort_unstable();
    ordered.reverse();
    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    metas.insert(TypeId::of::<Position>(), ComponentMeta::of::<Position>());
    let unsorted = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature {
                components: ordered,
            },
            metas,
        )
        .expect_err("unsorted signature TypeIds must fail");
    assert_eq!(unsorted, ArchetypeBlobError::InvalidSignature);
    assert_eq!(storage.iter().count(), 0);
}

#[test]
fn public_raw_insert_rejects_misaligned_pointer_without_desync() {
    let mut world = World::new();
    let entity = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    let mut bytes = [0u8; 16];
    let align = std::mem::align_of::<Health>();
    assert!(align > 1, "Health must need alignment for this probe");
    // `[u8; 16]` has alignment 1, so the base address is not guaranteed to
    // make `base + 1` misaligned. One of the first `align` offsets is.
    let misaligned = (0..align)
        .map(|offset| unsafe { bytes.as_mut_ptr().add(offset) })
        .find(|ptr| !ptr.addr().is_multiple_of(align))
        .expect("a byte buffer has a misaligned Health address");

    let err =
        unsafe { archetype.add_entity_typed_raw(entity, &[(TypeId::of::<Health>(), misaligned)]) }
            .expect_err("misaligned pointer");
    assert_eq!(
        err,
        ArchetypeBlobError::MisalignedComponentPointer {
            type_id: TypeId::of::<Health>(),
        }
    );
    assert_eq!(archetype.len(), 0);
    assert!(archetype.entities_vec().is_empty());
}

#[test]
fn public_raw_insert_rejects_signature_rewrite_without_desync() {
    let mut world = World::new();
    let entity = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");
    archetype.signature.components.clear();

    let err =
        unsafe { archetype.add_entity_typed_raw(entity, &[]) }.expect_err("emptied live signature");
    assert_eq!(err, ArchetypeBlobError::SignatureColumnMismatch);
    assert_eq!(archetype.len(), 0);
    let (entities, healths) = archetype
        .iter_components_blob::<Health>()
        .expect("Health column");
    assert_eq!(entities.len(), 0);
    assert_eq!(healths.len(), 0);

    let entity = world.spawn();
    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    metas.insert(TypeId::of::<Position>(), ComponentMeta::of::<Position>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>(), TypeId::of::<Position>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");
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
    .expect_err("subset live signature");
    assert_eq!(err, ArchetypeBlobError::SignatureColumnMismatch);
    assert_eq!(archetype.len(), 0);
    assert!(archetype.get::<Health>(entity).is_none());
    assert!(archetype.get::<Position>(entity).is_none());
}

#[test]
fn public_raw_insert_rejects_duplicate_entity_without_desync() {
    let mut world = World::new();
    let entity = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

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
    .expect_err("duplicate entity");
    assert_eq!(err, ArchetypeBlobError::DuplicateEntity);
    assert_eq!(archetype.len(), 1);
    assert_eq!(archetype.get::<Health>(entity), Some(&Health(1)));
    let (entities, healths) = archetype
        .iter_components_blob::<Health>()
        .expect("Health column");
    assert_eq!(entities, &[entity]);
    assert_eq!(healths, &[Health(1)]);
}

#[test]
fn public_remove_entity_keeps_survivor_blob_get_aligned() {
    let mut world = World::new();
    let first = world.spawn();
    let second = world.spawn();
    let third = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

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
            .expect("insert after lockstep remove");
    }
    assert_eq!(archetype.get::<Health>(second), Some(&Health(2)));
    assert_eq!(archetype.get::<Health>(third), Some(&Health(3)));
}

#[test]
fn public_remove_entity_components_keeps_survivor_blob_get_aligned() {
    let mut world = World::new();
    let first = world.spawn();
    let second = world.spawn();
    let third = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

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
    let (entities, healths) = archetype
        .iter_components_blob::<Health>()
        .expect("Health column");
    assert_eq!(entities, &[second]);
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
            .expect("insert after lockstep component remove");
    }
    assert_eq!(archetype.get::<Health>(second), Some(&Health(6)));
    assert_eq!(archetype.get::<Health>(third), Some(&Health(7)));
}

#[test]
fn public_raw_insert_rejects_push_component_desync() {
    let mut world = World::new();
    let entity = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    archetype.push_component_typed(Health(77));
    let (entities, healths) = archetype
        .iter_components_blob::<Health>()
        .expect("Health column");
    assert!(entities.is_empty());
    assert_eq!(healths, &[Health(77)]);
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
    .expect_err("desynced blob column");
    assert_eq!(err, ArchetypeBlobError::TableDesync);
    assert_eq!(archetype.len(), 0);
}

thread_local! {
    static PUBLIC_CLONE_PANIC_ARMED: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    static PUBLIC_CLONES_THIS_INSERT: std::cell::Cell<u32> = const { std::cell::Cell::new(0) };
}

fn public_clone_maybe_panic() {
    PUBLIC_CLONE_PANIC_ARMED.with(|armed| {
        if !armed.get() {
            return;
        }
        PUBLIC_CLONES_THIS_INSERT.with(|count| {
            let next = count.get() + 1;
            count.set(next);
            if next >= 2 {
                panic!("clone panic");
            }
        });
    });
}

#[derive(Debug, PartialEq)]
struct PublicRollbackHealth(i32);

impl Clone for PublicRollbackHealth {
    fn clone(&self) -> Self {
        public_clone_maybe_panic();
        Self(self.0)
    }
}

#[derive(Debug, PartialEq)]
struct PublicPanicCloneOnce;

impl Clone for PublicPanicCloneOnce {
    fn clone(&self) -> Self {
        public_clone_maybe_panic();
        Self
    }
}

fn public_insert_rollback_row(
    archetype: &mut astraweave_ecs::archetype::Archetype,
    entity: astraweave_ecs::Entity,
    health: &PublicRollbackHealth,
    panic_clone: &PublicPanicCloneOnce,
) -> Result<(), ArchetypeBlobError> {
    unsafe {
        archetype.add_entity_typed_raw(
            entity,
            &[
                (
                    TypeId::of::<PublicRollbackHealth>(),
                    health as *const PublicRollbackHealth as *const u8,
                ),
                (
                    TypeId::of::<PublicPanicCloneOnce>(),
                    panic_clone as *const PublicPanicCloneOnce as *const u8,
                ),
            ],
        )
    }
}

#[test]
fn public_raw_insert_rolls_back_when_clone_panics() {
    PUBLIC_CLONE_PANIC_ARMED.with(|flag| flag.set(false));
    PUBLIC_CLONES_THIS_INSERT.with(|count| count.set(0));
    let mut world = World::new();
    let first = world.spawn();
    let second = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(
        TypeId::of::<PublicRollbackHealth>(),
        ComponentMeta::of::<PublicRollbackHealth>(),
    );
    metas.insert(
        TypeId::of::<PublicPanicCloneOnce>(),
        ComponentMeta::of::<PublicPanicCloneOnce>(),
    );
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![
                TypeId::of::<PublicRollbackHealth>(),
                TypeId::of::<PublicPanicCloneOnce>(),
            ]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    let health = PublicRollbackHealth(1);
    let panic_clone = PublicPanicCloneOnce;
    public_insert_rollback_row(archetype, first, &health, &panic_clone)
        .expect("first insert must succeed");
    assert_eq!(archetype.len(), 1);

    PUBLIC_CLONE_PANIC_ARMED.with(|flag| flag.set(true));
    PUBLIC_CLONES_THIS_INSERT.with(|count| count.set(0));
    let panicked = catch_unwind(AssertUnwindSafe(|| {
        public_insert_rollback_row(archetype, second, &health, &panic_clone).expect("insert setup");
    }));
    assert!(panicked.is_err());
    assert_eq!(archetype.len(), 1);
    assert_eq!(archetype.entities_vec(), &[first]);
    assert_eq!(
        archetype.get::<PublicRollbackHealth>(first),
        Some(&PublicRollbackHealth(1))
    );
    assert_eq!(archetype.get::<PublicRollbackHealth>(second), None);
    let (_, healths) = archetype
        .iter_components_blob::<PublicRollbackHealth>()
        .expect("PublicRollbackHealth column");
    assert_eq!(healths, &[PublicRollbackHealth(1)]);
    let (_, panics) = archetype
        .iter_components_blob::<PublicPanicCloneOnce>()
        .expect("PublicPanicCloneOnce column");
    assert_eq!(panics.len(), 1);

    PUBLIC_CLONE_PANIC_ARMED.with(|flag| flag.set(false));
    public_insert_rollback_row(archetype, second, &health, &panic_clone)
        .expect("insert after clone panic");
    assert_eq!(archetype.len(), 2);
    assert_eq!(
        archetype.get::<PublicRollbackHealth>(second),
        Some(&PublicRollbackHealth(1))
    );
}

fn boxed_health(value: i32) -> HashMap<TypeId, Box<dyn std::any::Any + Send + Sync>> {
    let mut components = HashMap::new();
    components.insert(
        TypeId::of::<Health>(),
        Box::new(Health(value)) as Box<dyn std::any::Any + Send + Sync>,
    );
    components
}

fn insert_blob_health(
    archetype: &mut astraweave_ecs::archetype::Archetype,
    entity: Entity,
    health: Health,
    tick: u32,
) {
    unsafe {
        archetype
            .add_entity_typed_raw_with_tick(
                entity,
                &[(
                    TypeId::of::<Health>(),
                    &health as *const Health as *const u8,
                )],
                tick,
            )
            .expect("blob insert with tick");
    }
}

#[test]
fn public_remove_entity_keeps_survivor_box_get_aligned() {
    let mut world = World::new();
    let first = world.spawn();
    let second = world.spawn();
    let third = world.spawn();

    let mut storage = ArchetypeStorage::new();
    let id = storage.get_or_create_archetype(ArchetypeSignature::new(vec![TypeId::of::<Health>()]));
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    archetype.add_entity_with_tick(first, boxed_health(1), 10);
    archetype.add_entity_with_tick(second, boxed_health(2), 20);
    archetype.add_entity_with_tick(third, boxed_health(3), 30);

    assert_eq!(archetype.remove_entity(first), Some(0));
    assert_eq!(archetype.len(), 2);
    assert_eq!(archetype.get::<Health>(first), None);
    assert_eq!(archetype.get::<Health>(second), Some(&Health(2)));
    assert_eq!(archetype.get::<Health>(third), Some(&Health(3)));
}

#[test]
fn public_remove_entity_keeps_survivor_change_tick_aligned() {
    let mut world = World::new();
    let first = world.spawn();
    let second = world.spawn();
    let third = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    insert_blob_health(archetype, first, Health(1), 10);
    insert_blob_health(archetype, second, Health(2), 20);
    insert_blob_health(archetype, third, Health(3), 30);

    assert_eq!(archetype.remove_entity(first), Some(0));
    assert_eq!(archetype.get_change_tick::<Health>(first), None);
    assert_eq!(archetype.get_change_tick::<Health>(second), Some(20));
    assert_eq!(archetype.get_change_tick::<Health>(third), Some(30));
}

#[test]
fn public_remove_entity_components_keeps_survivor_change_tick_aligned() {
    let mut world = World::new();
    let first = world.spawn();
    let second = world.spawn();
    let third = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    insert_blob_health(archetype, first, Health(1), 10);
    insert_blob_health(archetype, second, Health(2), 20);
    insert_blob_health(archetype, third, Health(3), 30);

    let removed = archetype.remove_entity_components(first);
    assert!(removed.is_empty());
    assert_eq!(archetype.get_change_tick::<Health>(first), None);
    assert_eq!(archetype.get_change_tick::<Health>(second), Some(20));
    assert_eq!(archetype.get_change_tick::<Health>(third), Some(30));
}

fn blob_health_storage() -> (ArchetypeStorage, astraweave_ecs::archetype::ArchetypeId) {
    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![TypeId::of::<Health>()]),
            metas,
        )
        .expect("matching metas construct");
    (storage, id)
}

fn boxed_health_panic_leftover(
    archetype: &mut astraweave_ecs::archetype::Archetype,
    entity: Entity,
) {
    let panicked = catch_unwind(AssertUnwindSafe(|| {
        archetype.add_entity_with_tick(entity, boxed_health(1), 10);
    }));
    assert!(panicked.is_err());
    assert_eq!(archetype.len(), 1);
}

#[test]
fn public_empty_add_entity_leftover_remove_skips_short_blob_column() {
    let mut world = World::new();
    let entity = world.spawn();
    let (mut storage, id) = blob_health_storage();
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    archetype.add_entity(entity, HashMap::new());
    assert_eq!(archetype.len(), 1);
    assert_eq!(archetype.remove_entity(entity), Some(0));
    assert_eq!(archetype.len(), 0);
}

#[test]
fn public_empty_add_entity_leftover_remove_components_skips_short_blob_column() {
    let mut world = World::new();
    let entity = world.spawn();
    let (mut storage, id) = blob_health_storage();
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    archetype.add_entity(entity, HashMap::new());
    assert_eq!(archetype.len(), 1);
    let removed = archetype.remove_entity_components(entity);
    assert!(removed.is_empty());
    assert_eq!(archetype.len(), 0);
}

#[test]
fn public_boxed_add_panic_leftover_remove_skips_short_tick_column() {
    let mut world = World::new();
    let entity = world.spawn();
    let (mut storage, id) = blob_health_storage();
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    boxed_health_panic_leftover(archetype, entity);
    assert_eq!(archetype.remove_entity(entity), Some(0));
    assert_eq!(archetype.len(), 0);
}

#[test]
fn public_boxed_add_panic_leftover_remove_components_skips_short_tick_column() {
    let mut world = World::new();
    let entity = world.spawn();
    let (mut storage, id) = blob_health_storage();
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    boxed_health_panic_leftover(archetype, entity);
    let removed = archetype.remove_entity_components(entity);
    assert!(removed.is_empty());
    assert_eq!(archetype.len(), 0);
}

#[test]
fn public_box_empty_add_entity_leftover_remove_skips_short_box_column() {
    let mut world = World::new();
    let entity = world.spawn();
    let mut storage = ArchetypeStorage::new();
    let id = storage.get_or_create_archetype(ArchetypeSignature::new(vec![TypeId::of::<Health>()]));
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    archetype.add_entity(entity, HashMap::new());
    assert_eq!(archetype.len(), 1);
    assert_eq!(archetype.remove_entity(entity), Some(0));
    assert_eq!(archetype.len(), 0);
}

#[test]
fn public_box_empty_add_entity_leftover_remove_components_skips_short_box_column() {
    let mut world = World::new();
    let entity = world.spawn();
    let mut storage = ArchetypeStorage::new();
    let id = storage.get_or_create_archetype(ArchetypeSignature::new(vec![TypeId::of::<Health>()]));
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    archetype.add_entity(entity, HashMap::new());
    assert_eq!(archetype.len(), 1);
    let removed = archetype.remove_entity_components(entity);
    assert!(removed.is_empty());
    assert_eq!(archetype.len(), 0);
}
