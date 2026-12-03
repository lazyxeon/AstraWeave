---
schema_version: 1
trace_id: security
title: "Security System (script sandbox, anticheat, signatures, path validation, secrets)"
description: "Security + Secrets — script sandbox, anticheat, signatures, path validation, keyring"
primary_crate: astraweave-security
domain: core
lifecycle_status: active
integration_status: partial
summary: "path validation plus the deterministic Rhai sandbox and mod loader are wired; anticheat, async script helper, signatures, and secrets stay dormant. security.md"
owns: [astraweave-secrets, astraweave-security]
doc_version: "1.6"
last_verified_commit: 9caef930
---

# Architecture Trace: Security System (script sandbox, anticheat, signatures, path validation, secrets)

## Metadata

| Field | Value |
|---|---|
| **System name** | Security System (script sandbox, anticheat, signatures, path/deserialization validation, secrets) |
| **Primary crates** | [`astraweave-security`](../../astraweave-security), [`astraweave-secrets`](../../astraweave-secrets) |
| **Document version** | 1.6 |
| **Last verified against commit** | `9caef930` |
| **Last verified date** | 2026-12-03 |
| **Status** | Path validation, the deterministic Rhai sandbox, and the mod loader are wired. Anticheat, the async script helper, signatures, and secrets remain dormant. |
| **Owner notes** | 1.6 (2026-10-15): `aw_asset_cli` rejects glTF buffer and image file URIs that fail `safe_under` before `gltf::import`. 1.5 (2026-10-15): `default_allowed_llm_domains` is `localhost` only. `SecurityPlugin::build` uses that list. `sanitize_llm_prompt` still prefixes `SAFE:`. Crates originate from a 2025 "Phase 1 Week 2" remediation effort (see [`docs/archive/remediation/PHASE1_WEEK2_COMPLETE.md`](../../docs/archive/remediation/PHASE1_WEEK2_COMPLETE.md)). Active follow-up work is owned by the S-series security campaign ([`docs/campaigns/security/S0_FINDINGS_SEED.md`](../../docs/campaigns/security/S0_FINDINGS_SEED.md)) and the hardening plan ([`docs/current/SECURITY_AUDIT_AND_HARDENING_PLAN.md`](../../docs/current/SECURITY_AUDIT_AND_HARDENING_PLAN.md)). |

---

## 1. Executive Summary

**What this system does:**
Provides a grab-bag of security primitives: path-traversal validation, size-limited deserialization, a Rhai script execution sandbox, an ECS anti-cheat/telemetry plugin, LLM prompt sanitization, ed25519 signing/SHA-256 hashing helpers (`astraweave-security`), and an OS-keyring-backed secret store with a CLI (`astraweave-secrets`).

**Why it exists:**
It was created to close a set of remediation findings (insecure secret storage, unbounded deserialization, path traversal, unsandboxed scripting) catalogued during a 2025 security/remediation pass.

**Where it primarily lives:**
- [`astraweave-security/src/lib.rs`](../../astraweave-security/src/lib.rs) (957 lines incl. tests) — plugin, sandbox, anti-cheat, LLM validator, crypto helpers
- [`astraweave-security/src/path.rs`](../../astraweave-security/src/path.rs) — `safe_under`, `validate_extension`
- [`astraweave-security/src/deserialization.rs`](../../astraweave-security/src/deserialization.rs) — size-limited JSON/TOML/RON parsing
- [`astraweave-secrets/src/`](../../astraweave-secrets/src) — `SecretManager`, `SecretBackend`, `KeyringBackend`, `SecretValue`, and the `aw_secrets` CLI bin

**Status note — read this first.**
This is **not one cohesive runtime system**. Path validation (`safe_under`) is wired at the tool sites, glTF URIs, cell loads, and script loads. The deterministic Rhai sandbox in [`sandbox.rs`](../../astraweave-security/src/sandbox.rs) has production callers: `astraweave-author` (`run_author_source`), `astraweave-scripting` (`ScriptEngineResource::default`, `sim_mod::mod_script_system`), and `tools/aw_editor` (`rhai_reload`, `runtime.rs`). **Still dormant:** `SecurityPlugin`, the async `execute_script_sandboxed` helper, `CAntiCheat`, `sanitize_llm_prompt`, ed25519 helpers, `parse_*_limited`, and `astraweave-secrets`. See §5 and §6.

---

## 2. Authoritative Pipeline

There is no single pipeline. The system is a set of independent utility surfaces. Two are presented below: the **wired** path-validation surface, and the **dormant** ECS security plugin (documented because its existence is load-bearing context for anyone who finds the `SecurityPlugin` symbol).

### 2A. Path validation (WIRED)

```text
[Editor / tool: user-supplied output path]
    │
    │ safe_under(base, user_path)         path.rs:35
    ▼
[validate_user_path_components]           path.rs:117
    role: reject "..", RootDir, Prefix(_) components BEFORE join
    key data: io::Result<()>  (Err on traversal/absolute)
    │
    │ base.canonicalize() then base.join(user_path)   path.rs:40-48
    ▼
[canonicalize-or-walk-parents]            path.rs:52-99
    role: canonicalize combined; if it doesn't exist, walk up to
          deepest existing parent, canonicalize that, re-append the
          non-existent tail
    key data: canonical PathBuf candidate
    │
    │ parent_canonical.starts_with(base_canonical)?   path.rs:65
    │ target_canonical.starts_with(base_canonical)?   path.rs:102
    ▼
[escape check]
    role: Err(PermissionDenied) if resolved path is not under base
    │
    ▼
[Ok(PathBuf)]  →  validate_extension(path, &["ron","json","toml"])  path.rs:159
    role: extension allowlist (case-SENSITIVE, last-extension only)
    │
    ▼
[fs::read / fs::write at the validated path]   (caller's responsibility)
```

### 2B. ECS security plugin (DORMANT — built only by tests)

```text
[App::new()]
    │
    │ SecurityPlugin::build(&mut app)       lib.rs:130-175
    ▼
[insert_resource: SecurityConfig, TelemetryData, ScriptSandbox, LLMValidator]
    │ add_system_known_stage("pre_simulation",  input_validation_system)     lib.rs:172
    │ add_system_known_stage("post_simulation", telemetry_collection_system) lib.rs:173
    │ add_system_known_stage("post_simulation", anomaly_detection_system)    lib.rs:174
    ▼
[input_validation_system]                  lib.rs:179-226
    role: per-CAntiCheat entity, call validate_player_input, EMA-blend
          trust_score (0.9 old + 0.1 new), push telemetry on anomaly
    │
    ▼
[telemetry_collection_system]              lib.rs:229-247
    role: trim events to last 1000; println! a summary every ~60s
    │
    ▼
[anomaly_detection_system]                 lib.rs:250-287
    role: tally anomalies + low-trust players; emit Critical event if
          >50% of players are low-trust
```

> **Note:** No production `App` registers `SecurityPlugin`. The only `SecurityPlugin::build` calls are in two tests — [`lib.rs:869`](../../astraweave-security/src/lib.rs) (`test_security_plugin_build`, lib.rs:865-875) and [`lib.rs:907`](../../astraweave-security/src/lib.rs) (`mutation_plugin_build_sets_correct_memory_limit`, lib.rs:901-917). The pipeline above is real code but unreachable at runtime. (Corrected — the prior text said this was the *only* build call; there are two, both in tests.)

### Stage-by-stage detail (path validation, the wired surface)

#### Stage 1: Component validation
**File:** [`path.rs:117-137`](../../astraweave-security/src/path.rs)
**Role:** Pre-join rejection of dangerous components.
**Inputs:** `user_path: &Path`.
**Outputs:** `io::Result<()>` — `PermissionDenied` for any `Component::ParentDir` (`..`), `RootDir`, or `Prefix(_)` (Windows drive prefix / absolute).
**Notes:** This runs *before* canonicalization, so a literal `..` is rejected even if the combined path would resolve safely. `Component::CurDir` (`.`) is allowed (tested at `path.rs:432`).

#### Stage 2: Canonicalize-or-walk
**File:** [`path.rs:40-99`](../../astraweave-security/src/path.rs)
**Role:** Resolve the real on-disk path. `base.canonicalize()` requires base to exist (Err `NotFound` otherwise, `path.rs:40-45`). If the combined target doesn't exist, the loop at `path.rs:59-97` walks up to the deepest existing ancestor, canonicalizes it, verifies it is under base, and re-appends the non-existent tail.
**Notes:** On Windows, canonicalization adds the `\\?\` verbatim prefix; tests compare against `base.canonicalize()` rather than the raw base for this reason (`path.rs:191-193`). If the whole path chain is non-existent up to root, it returns the un-canonicalized `combined` (`path.rs:95`) — having already passed component validation.

#### Stage 3: Escape check
**File:** [`path.rs:65-74`, `path.rs:102-111`](../../astraweave-security/src/path.rs)
**Role:** `starts_with(base_canonical)` gate, intended to catch symlink escapes after canonicalization. No test enforces this yet. The unix-only test at `path.rs:282-304` passes whether `safe_under` rejects the path or returns one outside `base`, so it does not prove the gate (tracked in #800).

#### Stage 4: Extension allowlist
**File:** [`path.rs:159-173`](../../astraweave-security/src/path.rs)
**Role:** `validate_extension(path, allowed)` — checks only the **last** extension (`file.tar.gz` matches `gz`, `path.rs:342`), is **case-sensitive** (`file.PNG` fails against `png`, `path.rs:334`), and Errs `InvalidInput` when there is no extension.

---

## 3. Semantic Vocabulary

| Term | Definition | Used in |
|---|---|---|
| **`safe_under`** | Path-traversal guard returning a canonical PathBuf under a base dir, or an error. | `path.rs:35` |
| **`SecretValue`** | Newtype over `Vec<u8>` that `zeroize()`s on drop; holds a secret's bytes. | `astraweave-secrets/src/backend.rs:4-29` |
| **`SecretBackend`** | Trait (`get`/`set`/`delete`/`list_keys`) abstracting where secrets live. Impls: `KeyringBackend` (prod), `MockBackend` (test-only). | `backend.rs:31-36` |
| **`SecretManager`** | Front door wrapping an `Arc<dyn SecretBackend>`; `global()` lazily builds a keyring-backed singleton. | `manager.rs:6-35` |
| **`ScriptSandbox`** | Holds an `Arc<Mutex<rhai::Engine>>` + `allowed_functions` map + `ExecutionLimits`. | `lib.rs:61-67` |
| **`ExecutionLimits`** | `max_operations`, `max_memory_bytes`, `timeout_ms` for sandboxed scripts. | `lib.rs:69-75` |
| **`CAntiCheat`** | ECS component: `player_id`, `trust_score` (f32), `last_validation`, `anomaly_flags`. The `C` prefix marks it an ECS component. | `lib.rs:86-93` |
| **`trust_score`** | f32 in [0,1]; multiplicatively decayed per detected anomaly, EMA-blended frame-to-frame. | `lib.rs:290-331`, `lib.rs:192-193` |
| **`anomaly_flags`** | Free-form `Vec<String>` of flag names. Only three are interpreted: `rapid_input`, `impossible_movement`, `memory_tamper`. | `lib.rs:296-323` |
| **`LLMValidator`** | Config struct (banned patterns, allowed domains, max length, content-filter toggle) consumed by `sanitize_llm_prompt`. `SecurityPlugin` fills domains from `default_allowed_llm_domains` (`localhost` only). | `lib.rs:77-84` |
| **`TelemetryData` / `TelemetryEvent`** | In-memory event log resource and per-event record. | `lib.rs:34-49` |
| **`ReadLimiter`** | Private `Read` adapter that errors once a byte budget is exhausted. | `deserialization.rs:14-43` |

### Terms to NOT confuse

- **Two unrelated "signature" surfaces.** `astraweave-security`'s `generate_signature`/`verify_signature` (`lib.rs:408-410,413-415`) are **ed25519** helpers (via `ed25519-dalek`) with **zero production callers**. The networking session-input signing described as "the signature work" is **HMAC-SHA256** and lives entirely in `aw-net-proto` (`SigningKey` / `input_frame_sig_payload`), not here. See [`docs/architecture/net_ecs.md`](net_ecs.md) and [`docs/audits/net_trio_signature_remediation_findings_2026-06.md`](../../docs/audits/net_trio_signature_remediation_findings_2026-06.md). Do not conflate the two; they share no code.
- **"Secrets" (the crate) vs `SecretValue`.** `astraweave-secrets` is the keyring crate; `SecretValue` is its zeroizing byte-wrapper. Neither is referenced by `astraweave-security`.
- **`allowed_functions` (sandbox) vs `allowed_domains` (LLM).** Different structs, different fields. `allowed_domains` is defined but never consulted. `execute_script_sandboxed` does not read `allowed_functions`, but `execute_deterministic` and `call_deterministic` do (`sandbox.rs:362`, `:399`; see §6 traps). The gameplay `script_system` never reads it (`astraweave-scripting/src/lib.rs:74-76`, `:245`, `:295`, `:417`).

---

## 4. Cross-System Touchpoints

### Upstream (what feeds this system)

| Source system | Interface | Data | Notes |
|---|---|---|---|
| `astraweave-ecs` | `Plugin` trait, `App::add_system_known_stage`, `World::insert_resource`, `World::entities_with::<CAntiCheat>` | resources + systems | Only exercised by `SecurityPlugin` (dormant); `lib.rs:17,130-175`. |
| `rhai` | `rhai::Engine`, `Scope`, `Dynamic`, `compile`/`eval_ast_with_scope`/`call_fn`/`run_ast_with_scope` | script source + context vars | Wired engine: `sandbox.rs:263-305` (`SandboxEngine::build`). There are three wired entry points:<br>- `execute_deterministic`: `compile` + `eval_ast_with_scope` at `sandbox.rs:384-389`.<br>- `call_deterministic`: `sandbox.rs:415-421`, used by `astraweave-author/src/lib.rs:61`.<br>- The gameplay `script_system` (`astraweave-scripting/src/lib.rs:194`) runs scripts two ways: `:245`/`:295` per tick, and event callbacks through `call_fn` at `:417`. Neither path puts `PhysicsProxy` or `NavMeshProxy` in the script scope (`lib.rs:193`). `script_system_rejects_physics_and_nav_proxies` (`lib.rs:1031`) enforces this for the per-tick path only; the callback path is unenforced (#804). It runs the engine from `into_engine()` (`lib.rs:74-76`) and never reads `allowed_functions`. Its callable surface is the packages `build` registers (`sandbox.rs:285-290`) plus the host functions and types `register_api` adds (`astraweave-scripting/src/api.rs:162`). That set isn't limited by the capability map. The module guard at `sandbox.rs:381` runs only inside `execute_deterministic`; `build` sets `max_modules` to 0 at `:275`.<br><br>The dormant async helper is `lib.rs:371-405`. |
| `ed25519-dalek`, `sha2`, `hex`, `rand` | `SigningKey`/`VerifyingKey`, `Sha256` | crypto primitives | `ed25519-dalek` is used only by the dormant helpers at `lib.rs:408-422` (no production caller; callers are in-crate tests). `sha2`, `hex` and `rand` are also used on the wired sandbox path: `sha256_bytes` (`sandbox.rs:492-493`), `sha256_hex` (`sandbox.rs:499-500`), and the `rand::Rng` import at `sandbox.rs:16` for `roll_i64` (`sandbox.rs:442-443`). |
| `keyring` (v3.6) | `keyring::Entry::new`/`get_password`/`set_password`/`delete_credential` | OS credential store under service `"astraweave.secrets"` | `keyring_backend.rs`. |
| `serde_json` / `toml` / `ron` | `from_reader` / `from_str` | config bytes | Deserialization limiters; `deserialization.rs:45-84`. |

### Downstream (what consumes this system's output)

| Consumer system | Interface | Data | Notes |
|---|---|---|---|
| `tools/aw_editor` (scene serialization) | `astraweave_security::path::{safe_under, validate_extension}` | validated scene file paths | **WIRED.** [`scene_serialization.rs:4,185,189,217,221`](../../tools/aw_editor/src/scene_serialization.rs). |
| `tools/aw_texture_gen` | `path::safe_under` | validated output path | **WIRED.** [`tools/aw_texture_gen/src/main.rs:2,32`](../../tools/aw_texture_gen/src/main.rs). |
| `tools/aw_demo_builder` | `path::safe_under` | validated output path | **WIRED.** [`tools/aw_demo_builder/src/main.rs:2,78`](../../tools/aw_demo_builder/src/main.rs). |
| `astraweave-asset` glTF URI and cell `load_asset` | `path::safe_under` | asset bytes under a base directory | **WIRED** (2026-10-15). File URIs and cell paths. No second jail. |
| `astraweave-render` glTF loader | `path::safe_under` (`jail_gltf_uri`) | glTF buffer and image file URIs | **WIRED only with the `gltf-assets` feature** (`mesh_gltf.rs:24`). It is off in `astraweave-render`'s default features. `tools/aw_editor` (`Cargo.toml:78`), `gpu-frame-budget` and `impostor-bake-cli` turn it on. So does the non-default `visual` feature of the `hello_companion` and `veilweaver_demo` examples (`examples/hello_companion/Cargo.toml:28`, `:61-63`; `examples/veilweaver_demo/Cargo.toml:45-46`). |
| `tools/aw_asset_cli` | `path::safe_under` (`jail_gltf_uri`) | glTF buffer and image file URIs, checked before `gltf::import` | **WIRED** ([`main.rs:377`](../../tools/aw_asset_cli/src/main.rs)). |
| `astraweave-scripting` `ScriptLoader` | `path::safe_under` | script source under the process current directory | **WIRED** (2026-10-15). The tick itself does not stat files. |
| `astraweave-scripting` | `sandbox::{SandboxEngine, execute_deterministic, ScriptReloadQueue}` | gameplay engine, mod tick, script reload | **WIRED (WS-MOD).** `ScriptEngineResource::default` builds `SandboxProfile::gameplay`. `sim_mod::mod_script_system` calls `execute_deterministic`. |
| `astraweave-secrets` consumers | — | — | **NONE.** No non-test, non-bin `use astraweave_secrets` exists in the workspace (the only `use` is in `aw_secrets.rs`). |

### Bidirectional / Coupled

- None. Each surface is standalone; there is no internal coupling between `astraweave-security` and `astraweave-secrets` (they do not depend on each other).

---

## 5. Active File Map

| File | Role | Status | Notes |
|---|---|---|---|
| [`astraweave-security/src/path.rs`](../../astraweave-security/src/path.rs) | Path-traversal + extension validation | **Active (WIRED)** | Has production callers (the `safe_under` sites are listed in the §6 coexisting-abstractions row). Not the only wired surface: `ScriptSandbox` is built in production through `into_script_sandbox` (`astraweave-scripting/src/sim_mod.rs:183`, `astraweave-author/src/lib.rs:60`). `#![forbid(unsafe_code)]` at crate root. |
| [`astraweave-security/src/sandbox.rs`](../../astraweave-security/src/sandbox.rs) | Deterministic Rhai engine, capability allowlist, mod manifest, path-capped script reads, reload queue | **Active (WIRED)** | Callers: `astraweave-author`, `astraweave-scripting`, `tools/aw_editor/src/rhai_reload.rs`, `tools/aw_editor/src/runtime.rs`. `load_mod_dir` keys scripts by the manifest path. No wall clock on the sim executor. |
| [`astraweave-security/src/lib.rs`](../../astraweave-security/src/lib.rs) | `SecurityPlugin`, `ScriptSandbox`, anti-cheat, `LLMValidator`, crypto | **Mixed** | `ScriptSandbox` is now filled by `sandbox::SandboxEngine::into_script_sandbox` for production. `SecurityPlugin::build` allows only `default_allowed_llm_domains` (`localhost`). `SecurityPlugin`, `execute_script_sandboxed`, anticheat, and crypto helpers still have no production caller. |
| [`astraweave-security/src/deserialization.rs`](../../astraweave-security/src/deserialization.rs) | `parse_{json,toml,ron}_limited`, `ReadLimiter` | **In-design-but-tested (DORMANT)** | Zero production callers; only own crate + 2 test files. |
| [`astraweave-secrets/src/manager.rs`](../../astraweave-secrets/src/manager.rs) | `SecretManager`, lazy `global()` singleton | **In-design-but-tested (DORMANT)** | Used only by the `aw_secrets` bin and tests. |
| [`astraweave-secrets/src/backend.rs`](../../astraweave-secrets/src/backend.rs) | `SecretBackend` trait, `SecretValue`, `MockBackend` (test-cfg) | **In-design-but-tested (DORMANT)** | `MockBackend` is `#[cfg(test)]`. `SecretValue` zeroizes on drop. |
| [`astraweave-secrets/src/keyring_backend.rs`](../../astraweave-secrets/src/keyring_backend.rs) | OS-keyring `SecretBackend` impl | **In-design-but-tested (DORMANT)** | `list_keys` returns empty (no metadata index) — `keyring_backend.rs:34-38`. |
| [`astraweave-secrets/src/bin/aw_secrets.rs`](../../astraweave-secrets/src/bin/aw_secrets.rs) | CLI (`set`/`get`/`delete`/`list`/`init`) | **Active (bin)** | The one runnable entry point. `get` prints the secret verbatim (`aw_secrets.rs:39`); `list` is unimplemented (`:46`). |
| [`astraweave-security/tests/*.rs`](../../astraweave-security/tests) | 11 external test suites (~3,600 LoC) | Active (test) | sandbox, anticheat, llm_validation, unicode_bypass, property, boundary, concurrent_stress, error_message, mutation_resistant, mod_manifest_props, security_followup. |
| [`astraweave-security/benches/security_adversarial.rs`](../../astraweave-security/benches/security_adversarial.rs) | Adversarial benchmark harness (1,209 LoC) | Active (bench) | criterion, `harness = false`. |
| [`astraweave-secrets/benches/secrets_adversarial.rs`](../../astraweave-secrets/benches/secrets_adversarial.rs) | Adversarial benchmark harness (903 LoC) | Active (bench) | criterion, `harness = false`. |

**LoC observation:** The vast majority of this system's lines are in `*_tests.rs` files and benchmarks, not production paths. Test/bench LoC (~5,700+) dwarfs the production code. Coverage and mutation numbers are high (`docs/current/MUTATION_TESTING_AUDIT.md` records 92.0% raw / 100% adjusted for security, 56.3% raw / 100% adjusted for secrets) — but per Key Lesson 8 in [`docs/current/AGENT_FIELD_MANUAL.md:387`](../../docs/current/AGENT_FIELD_MANUAL.md), **"wired beats tested": passing tests with zero callers is dormant code, not a shipped feature.**

---

## 6. Conflict Map / Residue

### Coexisting abstractions

| Abstraction | Files | Status | Disposition |
|---|---|---|---|
| ed25519 signing (`generate_signature`/`verify_signature`) | `lib.rs:408-410,413-415` | Dormant | Coexists with the *real, wired* HMAC-SHA256 input signing in `aw-net-proto`. Different algorithm, different crate, no shared code. [Disposition is S-series's call, not this doc's.] |
| `astraweave-security::path::safe_under` vs ad-hoc `fs` calls | `path.rs` vs the rest of the workspace | Active (wired) but partial adoption | Production call sites: `astraweave-asset/src/lib.rs:837,865`, `astraweave-asset/src/cell_loader.rs:224`, `astraweave-scripting/src/loader.rs:20`, `astraweave-render/src/mesh_gltf.rs:24`, `tools/aw_editor/src/scene_serialization.rs:185,217`, `tools/aw_asset_cli/src/main.rs:377`, `tools/aw_texture_gen/src/main.rs:32`, `tools/aw_demo_builder/src/main.rs:78`; most file I/O in the workspace does not route through it. [`tools/aw_editor/PRODUCTION_READINESS_AUDIT.md:438`](../../tools/aw_editor/PRODUCTION_READINESS_AUDIT.md) recommends broader adoption. |
| `KeyringBackend` (prod) vs env-var secret reads | `keyring_backend.rs` vs `examples/llm_integration/src/main.rs:213` | Both live | The hardening plan (P1 finding 1) notes secrets are *still* read from env vars in the examples while `SecretManager` sits unused. See [`SECURITY_AUDIT_AND_HARDENING_PLAN.md:40-43`](../../docs/current/SECURITY_AUDIT_AND_HARDENING_PLAN.md). |

### Naming collisions

- **"signature":** In `astraweave-security`, means an ed25519 `Signature` (`lib.rs:408`). In the net stack (`aw-net-proto`), means an HMAC-SHA256 tag over an input frame. These are unrelated; an agent searching "signature" will hit both.
- **"sandbox":** `ScriptSandbox` here (Rhai) is distinct from any GPU/process sandbox. The mod sim path (`sim_mod::mod_script_system`) is `sandbox::execute_deterministic`. The gameplay `script_system` is also registered on the simulation stage and does not call it (§4). `execute_script_sandboxed` is the older async helper and is not either path.

### Known cognitive traps

- **Trap: `execute_script_sandboxed` still does not read `allowed_functions`.**
  - **Why it's confusing:** `ScriptSandbox.allowed_functions` looks like it gates every executor.
  - **What's actually true:** `sandbox::execute_deterministic` refuses an empty map, and `call_deterministic` requires the entry-point name to be in it. The gameplay `script_system` runs the engine from `into_engine()` and never reads the map (`astraweave-scripting/src/lib.rs:74-76`, `:245`, `:295`, `:417`). `execute_script_sandboxed` (`lib.rs`) still compiles and evals whatever the engine contains, under a tokio timeout. Production sim and author paths do not call that async helper. `SecurityPlugin` still constructs an empty allowlist. S0-3 remains open for the async helper.

- **Trap: `sanitize_llm_prompt` does not sanitize.**
  - **Why it's confusing:** The name and `enable_content_filtering` flag imply prompt-injection defense.
  - **What's actually true:** On a suspicious substring (`hack`/`exploit`/`cheat`/`bypass`) it returns `Ok(format!("SAFE: {}", prompt))` — it **prefixes** the unchanged prompt rather than blocking it (`lib.rs:362`). It blocks only exact banned-pattern substrings and over-length prompts. Documented as a no-op in [`SECURITY_AUDIT_AND_HARDENING_PLAN.md:64-67`](../../docs/current/SECURITY_AUDIT_AND_HARDENING_PLAN.md) (P2 finding 1) and CLAUDE.md does not list it but the hardening plan does.

- **Trap: `KeyringBackend::list_keys` always returns `Ok(vec![])`.**
  - **Why it's confusing:** Callers may assume an empty list means "no secrets stored."
  - **What's actually true:** keyring has no enumeration API; the impl returns empty unconditionally and stores no metadata index (`keyring_backend.rs:34-38`). The `aw_secrets list` subcommand prints "Listing not yet implemented" (`aw_secrets.rs:46`). Flagged in [`SECURITY_AUDIT_AND_HARDENING_PLAN.md:77-79`](../../docs/current/SECURITY_AUDIT_AND_HARDENING_PLAN.md) (P2 finding 4).

- **Trap: `astraweave-scripting` depends on `astraweave-security` but doesn't use it.**
  - **CLOSED (WS-MOD, 2026-10-15).** `ScriptEngineResource::default` and `sim_mod` call `astraweave_security::sandbox`. The dependency is no longer vestigial.

- **Trap: `aw_secrets get` echoes the secret to stdout.**
  - **What's actually true:** `aw_secrets.rs:39` does `println!("{}", value.as_str()?)` with no redaction/`--show` gate. P1 finding 1 in the hardening plan.

---

## 7. Decision Log

### Decision: Create dedicated `astraweave-secrets` crate with an OS-keyring backend
- **Date:** ~2025 (Phase 1 Week 2 remediation)
- **Status:** Accepted; integration into engine crates is still pending (P1 hardening item).
- **Context:** A remediation pass flagged "Insecure Secret Storage" as a High finding ([`docs/archive/reports/PHASE1_COMPLETE.md:24,39`](../../docs/archive/reports/PHASE1_COMPLETE.md)).
- **Decision:** Build a `SecretBackend` trait with a `keyring`-crate-backed impl (Windows Credential Manager / macOS Keychain / Linux Secret Service), fronted by a `SecretManager` singleton and an `aw_secrets` CLI. ([`docs/archive/remediation/PHASE1_WEEK2_COMPLETE.md`](../../docs/archive/remediation/PHASE1_WEEK2_COMPLETE.md))
- **Alternatives considered:** A hybrid OS-keychain + Vault + encrypted-config design was researched ([`docs/archive/remediation/PHASE1_RESEARCH_SUMMARY.md:48-53`](../../docs/archive/remediation/PHASE1_RESEARCH_SUMMARY.md)): Dev = `keyring-rs`, CI = encrypted files, Prod = Infisical/Vault. The shipped crate implements only the Dev-tier `keyring`-rs backend; the encrypted-file and Vault tiers were deferred. (Recovered — the research summary is the comparison; it does not record a formal ADR weighing the rejected tiers against keyring.)
- **Consequences:** Secrets are stored securely *if used*, but the crate is not yet wired into `astraweave-ai`/`astraweave-llm`; env-var reads coexist (see §6 and SECURITY_AUDIT P1).

### Decision: `SecretValue` zeroizes on drop
- **Date:** ~2025
- **Status:** Accepted.
- **Context:** Secret bytes should not linger in freed heap memory.
- **Decision:** `impl Drop for SecretValue { fn drop(&mut self) { self.0.zeroize(); } }` (`backend.rs:25-29`), depending on the `zeroize` crate.
- **Consequences:** Any path holding a `SecretValue` clears it deterministically on drop. [Reasoning beyond the obvious not recovered from available sources.]

### Decision: Pre-join component validation in `safe_under` (reject `..` before canonicalize)
- **Date:** ~2025
- **Status:** Accepted.
- **Context:** Path-traversal protection must work even for non-existent target paths (where `canonicalize` can't run).
- **Decision:** Validate components first (`validate_user_path_components`, `path.rs:117`), then canonicalize-or-walk-parents, then a final `starts_with(base)` escape check that also catches symlink escapes post-canonicalization.
- **Alternatives considered:** [Reasoning not recovered from available sources] — the doc-comments describe behavior but not rejected alternatives.
- **Consequences:** Correct for non-existent paths. The symlink-escape gate is by design but unenforced by tests (#800). The extension check is case-sensitive and last-extension-only (an intentional simplification per the tests, but not documented as a deliberate trade-off).

### Decision: `#![forbid(unsafe_code)]` on both crates
- **Date:** ~2025
- **Status:** Accepted.
- **Context:** Security-sensitive crates should carry no unsafe.
- **Decision:** Both `astraweave-security/src/lib.rs:1` and `astraweave-secrets/src/lib.rs:1` declare `#![forbid(unsafe_code)]`.
- **Consequences:** No Miri/Kani obligation while neither crate contains `unsafe`. The attribute covers only the library targets, so nothing enforces this for the bin, benches or tests (invariant 8, #803).

---

## 8. Known Invariants

| # | Invariant | Checkable? | Enforced by |
|---|---|---|---|
| 1 | `safe_under` never returns a path outside `base` for inputs whose resolved form escapes (incl. `..`, absolute, symlink-escape). | Partial (symlink escape unenforced, #800) | Tests: `path.rs:216-243` (`..` and absolute paths). No property test covers `safe_under`. The traversal properties in `tests/property_tests.rs` (`:232-243`) check only their own generated strings and call no validator. Symlink escape has no enforcing test yet (`path.rs:282-304` passes in both outcomes; tracked in #800). |
| 2 | `safe_under` rejects any `user_path` containing a `..` component, pre-canonicalize. | Yes | `path.rs:121-126`; tests `path.rs:350-356,438-442`. |
| 3 | `validate_extension` matches only the final extension and is case-sensitive. | Yes | Tests `path.rs:334-347`. |
| 4 | `parse_{json,toml,ron}_limited` reject inputs exceeding `MAX_*_BYTES` (JSON 10 MiB, TOML/RON 5 MiB). | Partial (JSON boundary unenforced, #803) | `deserialization.rs:10-12,46-84`; tests `deserialization.rs:107-170,312-367`. TOML and RON compare the file size with `>`, so exactly-max passes (`:312`, `:345`). JSON streams through `ReadLimiter`, which errors on the read after the budget is spent, so a file of exactly `MAX_JSON_BYTES` is rejected. No test pins the JSON boundary (#803). |
| 5 | `SecretValue` is zeroized on drop. | Partial (byte clearing unenforced, #803) | `backend.rs:25-29`; relies on `zeroize` crate semantics. Test: `astraweave-secrets/tests/mutation_resistant_comprehensive_tests.rs:160-171` asserts only that drop does not panic. Byte clearing is unenforced (#803). |
| 6 | ed25519 `verify_signature` returns false for tampered data or wrong key. | Yes | Tests `lib.rs:486-497,817-824`. |
| 7 | `validate_player_input` is `is_valid` iff `trust_score > 0.2` (strict). | Partial (strictness unobservable) | Tests pin valid at 0.3/0.5 and invalid at 0.15/0.12 (`lib.rs:666-710`, `:919-956`). Strict `>` is not distinguishable by test: no reachable score equals 0.2 (`lib.rs:921-931`). |
| 8 | Neither crate contains `unsafe`. | Partial (bin, benches and tests unenforced, #803) | No `unsafe` in either crate's library target (`forbid` at the two `lib.rs:1`). The bin, benches and tests carry no attribute. `rg unsafe` finds no `unsafe` block or function, but nothing enforces it (#803). |
| 9 | `KeyringBackend::list_keys` returns an empty Vec (no enumeration). | Yes | `keyring_backend.rs:34-38`. Test: `keyring_backend_list_keys_always_empty` (`astraweave-secrets/tests/mutation_resistant_comprehensive_tests.rs:191`). (This is a limitation, recorded as an invariant so callers don't rely on it.) |
| 10 | The deterministic sandbox is `Engine::new_raw` plus arithmetic, logic, array, map, string, and iterator packages. It does not register the time package or language-core `sleep`. `import` / `eval` are disabled and `max_modules` is 0. | Partial (`max_modules` 0 unenforced, #803) | `sandbox.rs` tests `sandbox_rejects_filesystem_network_process_and_clock`. `max_modules` 0 is unenforced by tests (`build` sets it at `sandbox.rs:275`; the guard at `:381` runs only inside `execute_deterministic`; #803). |
| 11 | `execute_deterministic` rejects an empty allowlist and a zero operation budget. Default budget is 50_000 operations. String / array / map / variable caps are the memory ceiling. | Partial (the 50_000 value, zero-budget rejection and the array/map/variable caps unenforced, #803) | `empty_allowlist_is_refused`, `operation_budget_stops_a_loop`, `string_cap_rejects_oversized_literal`, `sim_sandbox_keeps_the_op_budget_and_no_wall_clock` (locks the sim profile to `DEFAULT_MAX_OPERATIONS`, `sandbox.rs:1301-1304`; the constant is `50_000` at `sandbox.rs:50`). The 50_000 value, zero-budget rejection and the array/map/variable caps are unenforced by tests (#803). |
| 12 | Manifest script paths are relative, end in `.rhai`, and contain no `..`, backslash, or absolute prefix. `read_rhai_under_root` canonicalizes and requires the result to stay under the root. `load_mod_dir` stores bytes under the manifest path, not the canonical absolute path. | Partial (`.rhai` suffix rule unenforced, #803) | `path_dotdot_helper_rejects` (`sandbox.rs:1362`), `tests/mod_manifest_props.rs`, `read_rhai_rejects_escape`, `load_mod_dir_keys_are_manifest_paths`. The `.rhai` suffix rule is unenforced by tests (#803). |
| 13 | Mod load order is a Kahn sort. Ready nodes are a `BTreeSet`, so ties break by mod id. Cycles and missing dependencies error. | Partial (missing-dependency error unenforced, #803) | `load_order_is_stable_and_rejects_cycles` (cycles only). The missing-dependency error (`sandbox.rs:1009`) is unenforced by tests (#803). |
| 14 | Manifest `data.traps` / `terrain_edits` / `spawns` must sit in `0..=64` / `0..=256` / `0..=128` (the default ceilings). | Partial (`terrain_edits`/`spawns` ceilings and `0` floor unenforced, #803) | `budget_ceiling_rejects_oversize_data` (covers only `traps`, 100000). The `terrain_edits` 256 and `spawns` 128 ceilings and the `0` floor are unenforced by tests (#803). |
| 15 | `ScriptReloadQueue::stage` does not publish bytes. `take_boundary` is the only drain, and it yields paths in sorted order. | Yes | `reload_queue_apply_is_sorted_and_not_mid_write` (`sandbox.rs:1278-1288`: sorted order, last stage wins, queue empty after the drain). Not publishing before the boundary: `script_reload_applies_on_the_next_tick_only` (`astraweave-scripting/src/lib.rs:637-665`) and `two_runs_match_and_reload_waits_for_the_next_tick` (`astraweave-scripting/src/sim_mod.rs:718-757`). `pending` is private, so `take_boundary` is the only drain by construction. |

> **Anti-invariant (explicitly NOT true):** `execute_script_sandboxed` does **not** consult `allowed_functions`. `sanitize_llm_prompt` does **not** block injection. The mod sim path is `execute_deterministic`, not the async helper. The gameplay `script_system` does not call `execute_deterministic` (§4).

---

## 9. Performance & Resource Profile

Performance is largely irrelevant for the wired surface (path validation runs at file-I/O cadence, not per-frame). The dormant ECS systems would run per-tick if wired:

- **`input_validation_system`** (dormant): O(entities with `CAntiCheat`) per `pre_simulation` tick; collects `entities_with` then re-fetches per entity (`lib.rs:179-226`).
- **`TelemetryData.events`** grows unbounded until trimmed to the last 1000 each `post_simulation` tick (`lib.rs:232-233`). The hardening plan (P1 finding 4) flags this as a DoS surface if ever wired.
- **`safe_under`** performs up to two `canonicalize` syscalls plus a parent-walk loop for non-existent paths; cold path, runs at editor save/load and tool-export time.
- **Resource ownership:** `ScriptSandbox` owns `Arc<Mutex<rhai::Engine>>` — a single shared, lock-serialized engine; `execute_script_sandboxed` spawns a `spawn_blocking` task under a `tokio::time::timeout` (`lib.rs:381-402`).

---

## 10. Testing & Validation

- **Unit tests (in-crate):** Extensive `#[cfg(test)]` modules in `lib.rs` (anti-cheat, sanitization, crypto, sandbox, plugin build), `path.rs`, `deserialization.rs`, and all `astraweave-secrets` modules.
- **Integration tests (external):** 11 files in [`astraweave-security/tests/`](../../astraweave-security/tests) (~3,600 LoC): `sandbox_tests`, `anticheat_tests`, `llm_validation_tests`, `unicode_bypass_tests` (795 LoC), `property_tests`, `boundary_condition_tests`, `concurrent_stress_tests`, `error_message_validation_tests`, `mutation_resistant_comprehensive_tests`, `mod_manifest_props`, `security_followup`. `astraweave-secrets/tests/mutation_resistant_comprehensive_tests.rs` for secrets.
- **Mutation testing:** Covered for `lib.rs` and `deserialization.rs` only. The audit (2026-03-13) lists no `path.rs` or `sandbox.rs` mutants, and `sandbox.rs` landed later (WS-MOD, 2026-10-15). `docs/current/MUTATION_TESTING_AUDIT.md` records `astraweave-security` at 92.0% raw / 100% adjusted (93 mutants) and `astraweave-secrets` at 56.3% raw / 100% adjusted. In-code "MUTATION REMEDIATION TESTS" exist (`lib.rs:897-956`, `deserialization.rs:307-367`).
- **Property tests:** `tests/property_tests.rs` (proptest dependency, `Cargo.toml:34`).
- **Benchmarks:** `benches/security_adversarial.rs` (1,209 LoC) and `astraweave-secrets/benches/secrets_adversarial.rs` (903 LoC), both criterion `harness = false`.
- **Miri/Kani:** Not applicable while neither crate contains `unsafe` (`rg unsafe` finds no `unsafe` block or function). `#![forbid(unsafe_code)]` covers only the two library targets, not the bin, benches or tests (invariant 8, #803).
- **Caveat:** High test/mutation scores measure code that, outside `path.rs` and the deterministic sandbox (`sandbox.rs`), has **no production caller**. The test suite validates behavior of dormant surfaces.

---

## 11. Open Questions / Parked Decisions

- **Is the dormant surface intended to ship, or is it design scaffolding?** `SecurityPlugin`, `CAntiCheat`, the deserialization limiters, and the ed25519 helpers have zero production callers. (`ScriptSandbox` is built in production through `into_script_sandbox`; see §5.) The hardening plan (Phases 2-4) describes *intended* integration. Phase 4 has partly landed. The deterministic engine (§4) limits packages, disables `eval`/`import`, and enforces op and memory ceilings. Time accounting hasn't landed: `timeout_ms` is 0 and no wall clock is armed, by design for determinism. The per-script capability gate hasn't landed either. Of the capability map, `execute_deterministic` checks only that it isn't empty and `call_deterministic` checks only the entry-point name, so no path checks callees (Appendix A item 2). Fuzz tests and quarantine telemetry haven't landed. Phase 2 and Phase 3's prompt-policy bullet are not wired as of `9caef930`. Phase 3's transport bullet is partly landed in `astraweave-llm` (loopback-only by default; remote endpoints need `allow_remote`; HTTPS is not required). Resolution belongs to the S-series; until then this is in-design-but-tested code.
- ~~**Should `astraweave-scripting` actually use `astraweave-security`?**~~ **CLOSED (WS-MOD).** The gameplay engine and `mod_script_system` call `sandbox`. The async helper is still unused.
- **Should the three live S-series findings (S0-1 net plaintext, S0-2 LLM log leak, S0-3 sandbox allowlist) gate any use of this crate's sandbox?** S0-3 still describes `execute_script_sandboxed`: that helper does not read `allowed_functions`. The WS-MOD sim path does. Do not route new sim work through the async helper. See [`S0_FINDINGS_SEED.md`](../../docs/campaigns/security/S0_FINDINGS_SEED.md).
- **Does ed25519 `generate_keypair` use a CSPRNG?** It calls `SigningKey::from_bytes(&rand::random())` (`lib.rs:419`). `rand::random()` uses the thread RNG (ChaCha-based). The sibling net-proto finding (P2 finding 3) raised RNG-source concerns for `SessionKey`; whether the same scrutiny applies here is unexamined. [NEEDS VERIFICATION.] (Verification note: the crate depends on `rand = "0.9"` (`Cargo.toml:23` → workspace `Cargo.toml:185`); in rand 0.9 the global `rand::random()`/`rng()` is `ThreadRng`, a CSPRNG seeded from the OS and backed by ChaCha12 — so the *generation* is cryptographically sound. The open part is whether the net-proto RNG-source scrutiny needs to be formally applied here; that judgment is parked.)
- **Path-validation adoption gap:** `safe_under` is adopted at the production call sites listed in §6, but most file-I/O sites still do not route through it. Whether broader adoption is intended (per the editor production-readiness audit recommendation) is a parked decision.

---

## 12. Maintenance Notes

**Update this doc when:**
- Any Active file in §5 changes (especially the wired surfaces: `path.rs` and the deterministic sandbox in `sandbox.rs`; see §4).
- A dormant surface becomes wired (e.g. `SecurityPlugin` is registered in a production `App`, or `SecretManager` is integrated into `astraweave-ai`/`astraweave-llm`) — at that point move it from DORMANT to Active and re-run the §4 touchpoint analysis.
- An S-series finding (S0-1/2/3) is fixed — update §6 traps and §8 anti-invariants.
- `astraweave-scripting`'s use of `astraweave-security` changes. It uses the sandbox and `safe_under` (`astraweave-scripting/src/lib.rs:23,74`, `loader.rs:20`, `sim_mod.rs:12-16,183`).

**Verification process:**
- Re-run the wired/dormant check: `rg 'safe_under|validate_extension|SecurityPlugin|execute_script_sandboxed|SecretManager|parse_.*_limited|execute_deterministic|SandboxEngine|into_script_sandbox' --type rust -g '!*test*' -g '!*bench*' -g '!*example*'`. As of `9caef930` this matches the definitions in `astraweave-security` (`path.rs`, `lib.rs`, `deserialization.rs`, `sandbox.rs`), the `astraweave-secrets` crate (`lib.rs`, `manager.rs`, the `aw_secrets` bin), one fuzz target (`astraweave-asset/fuzz/fuzz_targets/fuzz_asset_path_resolution.rs`, which defines its own local `validate_extension`), the files holding the production `safe_under` sites listed in §6, and the production sandbox callers (`astraweave-author/src/lib.rs`, `astraweave-scripting/src/lib.rs`, `astraweave-scripting/src/sim_mod.rs`). `tools/aw_editor/src/rhai_reload.rs` uses `read_rhai_under_root` and `ScriptReloadQueue`, and `tools/aw_editor/src/runtime.rs` uses `ScriptReloadQueue` and `ScriptReplayLog`. This pattern names none of them. A new file in the results is a new wired surface.
- Spot-check §2 pipelines against current `path.rs` / `lib.rs`.
- Stamp the new commit hash and date in the Metadata table after verification.

---

## Appendix A: Quick reference for agents

**If you're working on this system, remember:**
1. **Wired at runtime: `path::safe_under` / `validate_extension` and the deterministic sandbox** (`SandboxEngine`, `execute_deterministic`, `call_deterministic`, `into_script_sandbox`, `into_engine`; see §4). Everything else is tested-but-unwired (in-design) or dormant scaffolding. Don't assume anti-cheat, secrets, or signature code runs at runtime — grep for callers first.
2. **The async sandbox helper doesn't sandbox functions, and the LLM "sanitizer" doesn't sanitize.** `execute_script_sandboxed` never consults `allowed_functions` (S0-3). Two deterministic entry points read it: `execute_deterministic` (`sandbox.rs:362`) rejects an empty allowlist without checking names, and `call_deterministic` (`sandbox.rs:399`) rejects an entry-point name not on it. Neither checks functions that the script calls, and the gameplay `script_system` never reads `allowed_functions` (`astraweave-scripting/src/lib.rs:74-76`, `:245`, `:295`, `:417`). `sanitize_llm_prompt` prefixes `SAFE:` instead of blocking. Treat these as known-incomplete (hardening plan + S-series).
3. **Two different "signature" systems exist.** ed25519 here (dormant) vs HMAC-SHA256 in `aw-net-proto` (wired). They share no code; don't merge them.

**Files you'll most likely touch:**
- [`astraweave-security/src/path.rs`](../../astraweave-security/src/path.rs) — a live surface.
- [`astraweave-security/src/sandbox.rs`](../../astraweave-security/src/sandbox.rs) — the deterministic sandbox, also wired.
- Callers: the production `safe_under` sites listed in §6 (the `path::safe_under` coexisting-abstractions row), and `into_script_sandbox` at `astraweave-scripting/src/sim_mod.rs:183` and `astraweave-author/src/lib.rs:60`.

**Files you should NOT touch without strong reason:**
- The `*_tests.rs` and `*_adversarial.rs` files — large, mutation-tuned; changes ripple into mutation/coverage audits (`docs/current/MUTATION_TESTING_AUDIT.md`).
- `keyring_backend.rs` — touches the OS credential store; `list_keys` emptiness is a documented limitation, not a bug to "fix" without the metadata-index design (hardening plan P2-4).

**Common mistakes when changing this system:**
- **Assuming the security plugin is active.** It is built only by two tests (`lib.rs:869` and `:907`). Wiring it requires an `App` registration that doesn't currently exist.
- **Treating high coverage/mutation scores as "shipped."** Per Key Lesson 8 in [`docs/current/AGENT_FIELD_MANUAL.md:387`](../../docs/current/AGENT_FIELD_MANUAL.md), tests without callers = dormant code.
- **Adding a second path-validator or signing surface.** Extend `path.rs` / reuse `aw-net-proto`; do not duplicate ([`docs/current/AGENT_FIELD_MANUAL.md:28`](../../docs/current/AGENT_FIELD_MANUAL.md): never build a second implementation).

---

## Revision history

Each date is the America/New_York author date of the commit that made that row's change and set its `doc_version`. For 1.2, 1.3 and 1.4 that commit is a pre-squash one no longer reachable from `main` (`baa4f42a`, `9e82a974`, `8aead7dd`); reachable history reuses the 1.2 and 1.3 strings on 2026-10-15 for other edits. Commit dates in Appendix B are UTC committer dates.

| Version | Date | Notes |
|---|---|---|
| 1.1 | 2026-06-25 | Prior verification (stamp `7c29b8182`, no longer resolvable in current history). Path validation wired; other surfaces dormant. |
| 1.2 | 2026-10-14 | WS-MOD. Deterministic sandbox, mod manifests, and the reload queue are wired. Async `execute_script_sandboxed` remains unconsulted for the allowlist. |
| 1.3 | 2026-10-14 | `load_mod_dir` script map keys are the relative manifest paths. |
| 1.4 | 2026-10-15 | `queue_weave` on capability `Weave`. `MOD_COMMAND_API_VERSION` is 2. `max_weaves` defaults to 64 and is not a terrain-edit spend. |
| 1.5 | 2026-10-15 | Rebase onto `adc8ade2`. `default_allowed_llm_domains` is `localhost` only, and `SecurityPlugin::build` uses it. |
| 1.6 | 2026-10-15 | `aw_asset_cli` rejects glTF buffer and image file URIs that fail `safe_under` before `gltf::import`. |

## Appendix B: Historical context

Both crates trace to a 2025 remediation push ("Phase 1 Week 2", [`docs/archive/remediation/PHASE1_WEEK2_COMPLETE.md`](../../docs/archive/remediation/PHASE1_WEEK2_COMPLETE.md); [`docs/archive/reports/PHASE1_COMPLETE.md`](../../docs/archive/reports/PHASE1_COMPLETE.md)) that addressed a batch of security findings (insecure secret storage, unbounded deserialization, path traversal, unsandboxed scripting). The crates were built and heavily tested, but engine-wide integration was deferred to later phases. A 2025-12 audit ([`docs/current/SECURITY_AUDIT_AND_HARDENING_PLAN.md`](../../docs/current/SECURITY_AUDIT_AND_HARDENING_PLAN.md)) re-surveyed the system and produced a hardening plan with Phases 0-5; three of its code-level findings were re-confirmed live at HEAD and routed to the S-series ([`docs/campaigns/security/S0_FINDINGS_SEED.md`](../../docs/campaigns/security/S0_FINDINGS_SEED.md), 2026-06). WS-MOD (#214, `d6b07fc8`, 2026-10-15 (UTC)) wired the deterministic sandbox and mod loader (§4). #316 (`525d9359`, 2026-10-16 (UTC)) later jailed glTF URIs in `aw_asset_cli`. Both followed a workspace-wide mutation-test sweep (`7fd6e33b`, 2026-03-05 (UTC)). The net-stack signature work that resolved the old `sign16` finding happened in `aw-net-proto`, **not** in this crate.
