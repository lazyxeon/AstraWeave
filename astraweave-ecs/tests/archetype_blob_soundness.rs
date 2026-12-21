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
use astraweave_ecs::World;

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

#[test]
fn public_constructors_report_lowest_mismatched_meta_key() {
    let health = TypeId::of::<Health>();
    let position = TypeId::of::<Position>();
    let (lower, _) = if health < position {
        (health, position)
    } else {
        (position, health)
    };
    let mut metas = HashMap::new();
    metas.insert(health, ComponentMeta::of::<Position>());
    metas.insert(position, ComponentMeta::of::<Health>());
    let mut storage = ArchetypeStorage::new();
    let err = storage
        .get_or_create_archetype_with_blob(ArchetypeSignature::new(vec![health, position]), metas)
        .expect_err("two mismatched metas must fail");
    let expected_meta = if lower == health {
        TypeId::of::<Position>()
    } else {
        TypeId::of::<Health>()
    };
    assert_eq!(
        err,
        ArchetypeBlobError::MismatchedComponentMeta {
            key: lower,
            meta_type_id: expected_meta,
        }
    );
    assert_eq!(storage.iter().count(), 0);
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
    static PUBLIC_PANIC_CLONE_ONCE: std::cell::Cell<bool> = const { std::cell::Cell::new(true) };
}

#[derive(Debug)]
struct PublicPanicCloneOnce;

impl Clone for PublicPanicCloneOnce {
    fn clone(&self) -> Self {
        PUBLIC_PANIC_CLONE_ONCE.with(|flag| {
            if flag.get() {
                flag.set(false);
                panic!("clone panic");
            }
        });
        Self
    }
}

#[test]
fn public_raw_insert_rolls_back_when_clone_panics() {
    PUBLIC_PANIC_CLONE_ONCE.with(|flag| flag.set(true));
    let mut world = World::new();
    let entity = world.spawn();

    let mut metas = HashMap::new();
    metas.insert(TypeId::of::<Health>(), ComponentMeta::of::<Health>());
    metas.insert(
        TypeId::of::<PublicPanicCloneOnce>(),
        ComponentMeta::of::<PublicPanicCloneOnce>(),
    );
    let mut storage = ArchetypeStorage::new();
    let id = storage
        .get_or_create_archetype_with_blob(
            ArchetypeSignature::new(vec![
                TypeId::of::<Health>(),
                TypeId::of::<PublicPanicCloneOnce>(),
            ]),
            metas,
        )
        .expect("matching metas construct");
    let archetype = storage
        .get_archetype_mut(id)
        .expect("created archetype must exist");

    let health = Health(1);
    let panic_clone = PublicPanicCloneOnce;
    let panicked = catch_unwind(AssertUnwindSafe(|| unsafe {
        archetype
            .add_entity_typed_raw(
                entity,
                &[
                    (
                        TypeId::of::<Health>(),
                        &health as *const Health as *const u8,
                    ),
                    (
                        TypeId::of::<PublicPanicCloneOnce>(),
                        &panic_clone as *const PublicPanicCloneOnce as *const u8,
                    ),
                ],
            )
            .expect("insert setup");
    }));
    assert!(panicked.is_err());
    assert_eq!(archetype.len(), 0);
    assert!(archetype.entities_vec().is_empty());
    assert_eq!(archetype.get::<Health>(entity), None);

    unsafe {
        archetype
            .add_entity_typed_raw(
                entity,
                &[
                    (
                        TypeId::of::<Health>(),
                        &health as *const Health as *const u8,
                    ),
                    (
                        TypeId::of::<PublicPanicCloneOnce>(),
                        &panic_clone as *const PublicPanicCloneOnce as *const u8,
                    ),
                ],
            )
            .expect("insert after clone panic");
    }
    assert_eq!(archetype.len(), 1);
    assert_eq!(archetype.get::<Health>(entity), Some(&Health(1)));
}
