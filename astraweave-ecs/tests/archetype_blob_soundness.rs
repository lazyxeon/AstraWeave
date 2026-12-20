//! Public-API regression tests for issue #884.
//!
//! Safe callers must not be able to construct a mismatched BlobVec archetype
//! or pass raw component pointers without `unsafe`. Runtime rejection must
//! leave entity tables unchanged.

use std::any::TypeId;
use std::collections::HashMap;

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
