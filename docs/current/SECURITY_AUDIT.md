# Security audit and hardening plan

> **2026-10-16 survey:** This survey is pinned to `f1109340`. #205, #214, #217, #244, #252, #275, #312, #316, #318, #325, #327, #329, and #331 are on main at `84d3888a`. Sentences below that say those pulls are not on main, or that `llm_dialogue.rs` is an undeclared orphan with `thread_rng`, are the survey, not the current tree.

> **Truth pass:** checked against `main` @ `876f7c5b` (2026-12-10). The 2026-10-16 survey above and the 2026-10-15 date below are those earlier pins. The #388 and #397 sentences in this paragraph were first checked at `main` @ `49d289eb`. The survey body was checked at `556a305c` unless a sentence names a later commit or [PR #758](https://github.com/lazyxeon/AstraWeave/pull/758). #325 cleared the patched supply-chain advisories. #365 resolved RUSTSEC-2026-0370, 0371, and 0372 with no ignore. `eframe` is built without AccessKit. Editor file dialogs are `rfd` 0.17. The editor `kittest` feature is gone. #368 covers the six clicks with synthetic `RawInput`. #366 step 2, `egui_kittest`, waits on upstream AccessKit and zbus 6. The ignored leftovers are #305, #309, #310, and #321–#323. #308 no longer has an ignore: `wayland-scanner` 0.31.11 uses `quick-xml` 0.41.0. #306 no longer has an ignore: `mikktspace` uses its `glam` backend, so `nalgebra` 0.26 is gone. #320 no longer has an ignore: postcard is `default-features = false` plus `alloc`, so `atomic-polyfill` is gone. #320 is closed. The fix is #387. `rustls-webpki` is 0.103.16 and `webpki-roots` is 1.0.10. RUSTSEC-2026-0381 and RUSTSEC-2026-0382 are fixed with no ignore. #311 no longer has an ignore: `aw_trace_sync` parses trace front-matter with `yaml_serde`. #307 no longer has an ignore: `indicatif` 0.18 replaces `number_prefix`. #353 vendors `third_party/candle-core` (crates.io 0.8.4) pinned to `zip` 9.7.0 ([PR #758](https://github.com/lazyxeon/AstraWeave/pull/758)). `zip` 1.1.4 is not in the root `Cargo.lock`, `tools/parse_probe/Cargo.lock`, `crates/astraweave-blend/fuzz/Cargo.lock`, or `astraweave-ecs/fuzz/Cargo.lock`. There is no audit ignore for RUSTSEC-2026-0367, 0368, or 0369. [PR #758](https://github.com/lazyxeon/AstraWeave/pull/758) pins `url` 2.5.9 and `form_urlencoded` 1.2.3, which that `url` release requires, moves `quinn-udp` to 0.5.16, and removes `chrono`. [#756](https://github.com/lazyxeon/AstraWeave/issues/756) tracked the `main` audit failure and closed on 2026-11-26: privilege escalation, RUSTSEC-2026-0548 (`zip`); denial of service, RUSTSEC-2026-0538 (`quinn-udp`); unmaintained, RUSTSEC-2026-0543 (`chrono`). `url` 2.5.9 also fixes stack overflow, RUSTSEC-2026-0592, a later advisory. No ignore was added. #324 is closed. The fix is #353. #217 closed #219 and #256: `openssl` is not in the root `Cargo.lock`, `tools/parse_probe/Cargo.lock`, `crates/astraweave-blend/fuzz/Cargo.lock`, or `astraweave-ecs/fuzz/Cargo.lock`, and `deny.toml` still bans it. #327 dropped `net` from the workspace `tokio` features. #326 is closed. `dig_sphere` applies a sphere `Subtract` brush (#329). The greybox golden is `b6a9d5a2c5da28a6` (#330). `gravity.rs` is deleted. #336 and #253 are closed. Greybox startup runs `run_aravath_slice` once (#275, #343). Each sword hit reuses that `sword_hp`. A checkpoint stores the demolition command log. #331 declares `llm_dialogue` and removes `thread_rng`. `recorded_line` is a pure helper with no non-test caller yet. `AIArbiter`, `GoapPlanner`, and `GravityManager` stay off the tick. #257 and #258 are closed. The fix is #382. #225 and #259 stay open. #253 is closed. The local field is required case `local_sim`. #340 closed #273 and #338. #333 closed #218. #254, #242, and #314 stay open. #304 closed on 2026-11-03. #274 closed on 2026-11-06. Profile `ci-pr` still excludes GPU render passes, lavapipe fluid smokes, and `test_qwen3_variants`. #388 (`43b1b48f`) closed #295. SEC-WEAVE-1 is on main: `queue_weave` returns `OutsideIsland` outside ±2048 cells and does not saturate. `meters_to_cell` returns `None` before the cast when the metre value is non-finite or `m * 1000` is below `i32::MIN as f32` or at or above `i32::MAX as f32`. `compile_legacy` drops those origins and a non-finite or non-positive-square wind delta. `push_ice` `debug_assert`s the island bound and still emits the sheet. In-range weaving replay bytes stay on `NullField`. #397 (`49d289eb`) closed #260. GitHub linked the issue to that pull. The mod host rejects an origin outside ±2048 before the cast is stored. A failed `run_one` drops that call's casts. An earlier script for the same agent that already returned `Ok` stays applied.
**Status:** Caps from this audit that already had a failing proof on `main` are landed. #214, #205, and #252 are merged. Open rows describe code on `main`.
**Date:** 2026-10-15
**Secret scanning:** GitHub secret scanning and push protection are enabled on this repository. No further settings change is required for SEC-SUPPLY-2.
**HEAD surveyed:** `f1109340` (`main`)
**Open PRs surveyed:** [#205](https://github.com/lazyxeon/AstraWeave/pull/205) `5048c630`, [#214](https://github.com/lazyxeon/AstraWeave/pull/214) `7a58612f`, [#252](https://github.com/lazyxeon/AstraWeave/pull/252) `5095f7eb`, [#213](https://github.com/lazyxeon/AstraWeave/pull/213) `61ebe2fa`
**Rule for the fixes:** hostile input is rejected. Bytes that already decode keep the same structures, so replay hashes of valid fixtures stay put.

This pass treats every external byte as hostile: save files, mod text, weave tables, model output, meshes, textures, cell RON, zip packs, and socket frames. "Wired" means a non-test caller on `main` reaches the function. A crate that only its own tests construct is compiled and dormant.

The 2025 plan at `docs/current/SECURITY_AUDIT_AND_HARDENING_PLAN.md` and the seed in `docs/campaigns/security/S0_FINDINGS_SEED.md` are still the right map for three live holes (plaintext in-engine server, prompt logging, empty script allowlist). This document re-checks those and adds the parsers they did not cover. It does not replace `docs/architecture/security.md`.

---

## Landed on main

These are in the caps pull request. Valid fixtures still decode to the same bytes. Linux replay hashes match the pinned values (`combat_resolve` `975aae72e3c83a2335be05142eea2bf2ae4413d621fc5009ed6019f89e2a6e52`, plus `planner_pure`, `perception_world`, `gameplay_rng`, and `fixed64` from `cargo test -p astraweave-core --test replay_hash` and `cargo test -p astraweave-combat --test replay_hash`). The three-OS compare job diffs those same hashes; this change does not touch the hashed functions.

| ID | What landed |
|---|---|
| SEC-SAVE-1 | Declared `.awsv` length above 4 MiB is rejected before the payload buffer is allocated. LZ4 output above 16 MiB is rejected before decompress. |
| SEC-SAVE-2 | `decode_vitals` rejects more than 4,096 records. |
| SEC-NET-3 | `decode_msg` rejects an LZ4-declared output above 4 MiB. |
| SEC-ASSET-1 | glTF file URIs and cell asset paths go through `safe_under`. |
| SEC-MOD-4 | Script load goes through `safe_under`. `apply_script_reloads` copies queued source and does not jail the path. |
| SEC-LLM-1 | Model clients keep a loopback URL only. `loopback_http_client` sets `no_proxy`, follows a redirect only when the next hop is loopback, and pins `localhost` to `127.0.0.1`. `allowing_remote` is the explicit opt-in: it keeps the caller URL and, for a non-loopback URL, uses reqwest's default client, which honors `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` and follows redirects. `LOCAL_LLM_ALLOW_REMOTE=1` selects it in the integration example. |
| SEC-NET-1 | `ServerConfig::default` binds `127.0.0.1`. `spawn_server` refuses the published dev key outside debug and test builds. Release CLI requires `--shared-key-hex`. |
| SEC-NET-2 | The in-engine server ignores client actor ids and hello names. Outside debug/test, hello requires `AW_GAME_TOKEN` (not the literal `dev`). Each `GameServer` message and frame is capped at 1 MiB. |

The compressed save cap is 4 MiB, not the 16 MiB sketch below, because the proof claims 8 MiB and must fail closed. The LZ4 message cap is 4 MiB for the same reason (the proof claims 16 MiB).

Nightly fuzzing is `.github/workflows/fuzz-nightly.yml`. It is not on pull requests. Each target runs for 120 seconds: `fuzz_awsv`, `fuzz_vitals`, `fuzz_gltf_json`, `fuzz_cell_ron`, `fuzz_decode_msg`.

## Findings, ranked

Severity is impact if the reachable caller is given a hostile file or socket, not whether a demo currently ships that caller.

| ID | Sev | Status | Where | Wired on `main`? | One-line |
|---|---|---|---|---|---|
| SEC-NET-1 | Critical | Closed on main | `aw-net-server` default config | Yes, `spawn_server` | Binds `127.0.0.1:8788` and `:8789` (`net/aw-net-server/src/lib.rs:196-197`). Release `spawn_server` refuses `PUBLISHED_DEV_KEY` (`:342-347`). `ServerConfig::default` still holds `dev_default()` on every build (`:202`). `db_path` is `:201`. `admin_token` is `:204`. `--ws-listen` and `--http-listen` can opt into non-loopback (`net/aw-net-server/src/main.rs:78-88`) |
| SEC-NET-2 | High | Closed on main | `astraweave-net` `GameServer` | Yes, examples | `actor_id` is ignored (`astraweave-net/src/lib.rs:817`, `:851`). `hello_token_accepted` applies (`:920-936`). `handle_conn` accepts with `engine_ws_config()` (`:596-597`): message and frame are 1 MiB (`MAX_ENGINE_WS_MESSAGE` at `:951`, `:955-956`) |
| SEC-SAVE-1 | High | Closed on main | `aw-save` `read_any_version` | Yes. Callers include `aw_save_cli`, Aravath checkpoints, and `examples/save_integration` | `data_len` above 4 MiB is rejected before allocation (`persistence/aw-save/src/lib.rs:367-371`). LZ4 output above 16 MiB is rejected before decompress (`:446-456`) |
| SEC-NET-3 | High | Closed on main | `aw-net-proto` `decode_msg` | Yes, matchmaking server | An LZ4-declared output above 4 MiB is rejected in `decompress_lz4_capped` (`net/aw-net-proto/src/lib.rs:268`; cap at `:10`). The `Codec::PostcardLz4` arm is `:296-300` |
| SEC-ASSET-1 | High | Closed on main | glTF URI + cell `load_asset` | Yes, editor and scene streaming | `../` is rejected by `safe_under` before the read (`astraweave-asset/src/lib.rs:837-838`, `cell_loader.rs:224-225`) |
| SEC-MOD-1 | High | Open | `astraweave-scripting` `script_system` | Examples only | The tick does not read `script_path` off disk (`astraweave-scripting/src/lib.rs:142-163`). The live `Entity::from_raw` sites are `lib.rs:455`, `:476`, and `:503` |
| SEC-LLM-1 | High | Closed on main | `LocalHttpClient` / Ollama constructors | Example + any `OLLAMA_URL` | A loopback URL is not enough: proxy env and redirects can still send the prompt. `loopback_http_client` closes that. `allowing_remote` is the explicit default-client opt-in |
| SEC-ASSET-2 | Medium | Closed on main | Pack Guard zip + `image` decode | `xtask` and glTF image path | `unpack_zip` caps entries at 10_000 and declared uncompressed bytes at 512 MiB (`tools/xtask/src/fetch_assets.rs:1624-1625`, `:1630-1635`, `:1647-1651`). `load_persona_zip` uses the same budgets (`astraweave-persona/src/lib.rs:52-53`). Image decode is 64 MiB and a 4096 edge (`astraweave-asset/src/image_limits.rs:10-12`) |
| SEC-SAVE-2 | Medium | Closed on main | `decode_vitals` | Public API, tests only | More than 4,096 records are rejected (`astraweave-combat/src/save.rs:95`; cap at `:14`) |
| SEC-LLM-2 | Medium | Open | Quest + world-event JSON | Compiled, no production caller | Model JSON is capped at 64 KiB before parsing (`parse_bounded_model_json`, `astraweave-llm/src/lib.rs:905-909`) |
| SEC-LLM-3 | Medium | Open | `sanitize_llm_prompt`, prompt logs | Dormant sanitizer; logs are live | S0-2 and S0-3 still match the code |
| SEC-SUPPLY-1 | Medium | Closed on main | `security-audit.yml` | CI | The deny job calls `scripts/ci/check-committed-lockfiles.sh deny` (`.github/workflows/security-audit.yml:38`). The audit job calls it with `audit` (`:56`). The script lists every tracked `Cargo.lock` (`scripts/ci/check-committed-lockfiles.sh:23`) and exits 1 when that list is empty (`:30-32`). Deny mode exits 1 before any deny run if `git ls-files` finds a tracked `*deny.exceptions.toml` (`:40`, `:50`). A missing manifest sets the status to 1 and continues (`:62-65`). A failing deny or audit command sets the status at `:71` or `:75`. The script exits with that status (`:81`). `cargo audit --file` is not passed `--ignore` (`:74`) |
| SEC-SAVE-3 | Medium | Closed on main | Scar blob `from_postcard` | Yes, `load_checkpoint` | `postcard::from_bytes` builds the cell `Vec` (`astraweave-veil/src/save_blob.rs:69`), then `wire.cells` longer than 4,096 is rejected (`MAX_SCAR_CELLS` at `:19`, check at `:76`). Those bytes are already inside the 16 MiB uncompressed cap (`persistence/aw-save/src/lib.rs:446-456`). `load_checkpoint` calls `read_from_meta` (`aravath_runtime/src/save.rs:260`) |
| SEC-MOD-2 | Medium | Closed on main | `parse_template_toml` | Yes | Ids outside `u16` are rejected before `as u16` |
| SEC-WEAVE-1 | Medium | Closed (#388, #295) | `queue_weave` on main | Yes | Origins outside ±2048 cells return `OutsideIsland`. The conversion is not saturated |
| SEC-MOD-3 | Low | Open on main | `astraweave-security/src/sandbox.rs` | Yes | The sim sandbox stores the operation budget (`into_script_sandbox`, `:341-350`). `advertised_memory_bytes` (`:167-172`) is not a process limit. `ModScriptPlugin` (`astraweave-scripting/src/sim_mod.rs:181-184`) and `astraweave-author/src/lib.rs:60` build that sandbox |

---

## 1. Save and persistence

### What exists

`aw-save` (`persistence/aw-save/src/lib.rs`) is the container. `#![forbid(unsafe_code)]`. On disk: magic `ASVS`, schema `u16`, codec byte, reserved byte, `data_len` `u32`, CRC32, then LZ4 of a postcard `SaveBundleV2`. Schema 2 is current. Schema 1 migrates in `migrate_file_to_latest` (`persistence/aw-save/src/lib.rs:147-152`) and in `bundle_from_any` (`:349-351`), which `read_awsv` calls (`:337`). Unknown versions return an error (`:152`, `:353`). `sanitize` (`:459-468`) keeps ASCII alphanumerics, `-`, and `_`, so a player id cannot walk out of the save root.

`astraweave-persistence-ecs` wraps that container. `#![forbid(unsafe_code)]`. `deserialize_ecs_world` (`astraweave-persistence-ecs/src/lib.rs:656`) postcard-decodes a `SerializedWorld` (`:663`) and spawns entities (`:670`). Empty blobs return `Ok` (`:657-659`). `PersistencePlugin` registers `auto_save_system` (`:66`, `:82-117`), which serializes the world and calls `save_game_with_replay` (`:107-109`), and `replay_system` (`:67`, `:138-187`), which applies a due `health` event through `apply_replay_event` (`:177`, `:190-198`) when `event_type` is `"health"`, the data has at least 4 bytes, and the entity already has `CHealth`. Other due events are copied into `AppliedReplay` (`:176-186`) and are not applied. The plugin is not registered by a game `App` on `main`. Callers of the container include `tools/aw_save_cli`, `save_checkpoint` and `load_checkpoint` (`aravath_runtime/src/save.rs:148`, `:221`, reached from `aravath_runtime/src/main.rs:389` and `:397`), and `examples/save_integration/src/main.rs:95`. `CPersistenceManager` holds a `SaveManager` (`astraweave-persistence-ecs/src/lib.rs:19`). `save_game_with_replay` (`:305`) calls `save_manager.save` (`:351`). `save_game` (`:294`) calls `save_game_with_replay`.

Combat vitals live in `astraweave-combat/src/save.rs`. `#![forbid(unsafe_code)]` on the crate. `combat_vitals` is a hex string: `u32` count, then 72-byte records (entity `u64` plus eight `i64`s). A bad hex digit, an odd length, or a body whose length is not `count * 72` returns `CombatError::BadSave` (`:83-95`, `:157-178`). Uppercase hex is rejected. There is no `unwrap` on this path. `read_combat_meta` also requires `combat_tables` to match the running table hash (`:125-132`). Callers on `main` are the crate's own tests. No game tick calls `decode_vitals` yet.

`astraweave-security::parse_{json,toml,ron}_limited` caps those three text formats at 10 MiB / 5 MiB / 5 MiB (`astraweave-security/src/deserialization.rs:10-12`). Zero production callers. The save path does not use it. Do not add a second limiter; either call this one for text sidecars or put the binary cap next to `read_any_version`.

### PR #205 greybox checkpoint

`aravath_runtime/src/save.rs` writes a checkpoint through `SaveManager`. `save_checkpoint` (`:148`) stores the edit log with `encode_edits` (`:151`, `:462-477`) and does not apply the edit-log caps. Those caps run when `load_checkpoint` (`:221`) calls `decode_edits` (`:227`, `:479`): 16_384 edits (`MAX_EDITS` at `:305`, check `:488`), coordinates for which `unsigned_abs` exceeds 2_048 (`MAX_EDIT_COORD` at `:307`, check `:501-503`), 2 MiB of text (`MAX_EDIT_TEXT` at `:308`, check `:483`), finite densities inside ±100 (`:507`), and material id ≤ 16 (`:510`). The player record is capped at 256 bytes on that load (`:244`). NaN and Inf are rejected on that load, including eight-digit hex `f32` bits (`decode_f32` at `:317-319`, density check at `:507`, `finite_limited` at `:330`). Each axis accepts ±2_048 inclusive and rejects a coordinate beyond that. #835 resolved that bound. `decode_edits_rejects_i32_extremes_and_keeps_the_coord_bound` is at `:622`.

The scar blob beside it (`astraweave-veil/src/save_blob.rs:68-81`) postcard-decodes a `Vec` of cells, checks the version and a positive cell size (`:70-75`), and rejects more than 4,096 cells (`MAX_SCAR_CELLS` at `:19`, check at `:76`). `insert_into_meta` hex-encodes the blob into `SaveBundleV2.meta`. A hostile `.awsv` is expanded by `aw-save` before either of these parsers runs.

### Findings

**SEC-SAVE-1.** `read_any_version` (`persistence/aw-save/src/lib.rs:362-376`) rejects a declared payload above 4 MiB before `vec![0u8; parsed.len]` (`:367-373`). `write_awsv` still casts `payload.len() as u32` (`:318`), so a legitimate save larger than 4 GiB would wrap; that is a separate integrity bug, not the hostile-input one. `decompress_lz4_capped` (`:446-456`) rejects an LZ4-declared uncompressed size above 16 MiB before `decompress_size_prepended`. Postcard after an accepted payload still honors lengths inside the blob.

PoC `poc_awsv_rejects_oversized_declared_payload` rejects an 8 MiB `data_len` at the 4 MiB compressed cap. `declared_uncompressed_size_above_the_cap_is_rejected_before_lz4_allocates` in `persistence/aw-save/tests/uncompressed_cap.rs` locks the 16 MiB uncompressed reject in `decompress_lz4_capped`.

**SEC-SAVE-2.** `decode_vitals` (`astraweave-combat/src/save.rs:85-97`) rejects `len > MAX_VITALS_RECORDS` (4,096 at `:14`) before `Vec::with_capacity`. 4,096 records that match the stride still decode. 4,097 do not. `encode_vitals` casts `records.len() as u32` (`:70`), which truncates a huge in-memory slice.

PoC `poc_vitals_rejects_more_than_4096_records` is green.

**SEC-SAVE-3.** `from_postcard` builds the cell `Vec` with `postcard::from_bytes` (`astraweave-veil/src/save_blob.rs:69`) and then rejects a list longer than `MAX_SCAR_CELLS` (4,096 at `:19`, check at `:76`). Those bytes are already inside the 16 MiB uncompressed cap (`persistence/aw-save/src/lib.rs:446-456`). `load_checkpoint` reaches that check through `read_from_meta` (`aravath_runtime/src/save.rs:260`).

`file_name().unwrap()` in `write_or_update_index` and `scan_dir_for_meta` (`persistence/aw-save/src/lib.rs:262-264`, `:290`) runs on directory entries, not on the hostile payload. `format_description::parse_borrowed::<1>(...)` in `save` (`:96-101`) uses `.unwrap_or_else` onto a second `parse_borrowed(...).unwrap()`. The format string is constant. Neither is the bomb.

### Unsafe on this path

None in `aw-save`, `astraweave-persistence-ecs`, or `astraweave-combat`. `lz4_flex` uses `unsafe { vec.set_len(decomp_len) }` inside the dependency after decompression. That is not an engine `unsafe` block. A wrong size from the attacker is still the engine's problem because the engine asks for that size.

---

## 2. Mod and scripting sandbox

### What exists on `main`

`astraweave-scripting` is Rhai. `ScriptEngineResource::default` sets real fuel and structural caps (`astraweave-scripting/src/lib.rs:74-78`):

- `max_operations` 50_000
- expression depth 64
- string 4_096, array 1_024, and map 256 (`astraweave-security/src/sandbox.rs:51-53`; `SandboxProfile::gameplay` at `:232-236` uses those defaults)

There is no wall-clock timeout on `script_system`. There is no process RSS cap. `ScriptLoader::load` (`astraweave-scripting/src/loader.rs:27-30`) calls `validate_loader_path` (`:57-78`), which rejects an empty path (`:58-59`), an absolute path (`:61-62`), `..` (`:68`, `path traversal rejected`), and a path that does not end in `.rhai` (`:74-77`). `CurDir` is allowed (`:67`). The read goes through `jail_script_path` (`:18-21`), whose base is `std::env::current_dir()`. `script_system` (`astraweave-scripting/src/lib.rs:194`) calls `apply_script_reloads` (`:142-163`). That function copies staged source from `ScriptReloadQueue` and does not call `safe_under`, stat the filesystem, or read `script_path` off disk. Production callers of `ScriptingPlugin` are `examples/scripting_advanced_demo` and `examples/scripting_playground`, not the Aravath demo.

The host API registers `log`, `spawn_prefab`, `despawn`, `set_position`, `apply_damage`, `play_sound`, `spawn_particle`, `raycast`, and `find_path`. `play_sound` queues `ScriptCommand::PlaySound` (`astraweave-scripting/src/api.rs:51-54`). That function does not open the path. Prefab names outside `"enemy_grunt"` and `"crate"` still spawn an entity (`astraweave-scripting/src/lib.rs:111-123`). `queue_weave` is on main (`astraweave-weaving/src/mod_queue.rs:215`).

`astraweave-security::execute_script_sandboxed` (`astraweave-security/src/lib.rs:372-405`) compiles and evals whatever source it is given. `allowed_functions` is never read. `max_memory_bytes` is stored and never passed to Rhai. The timeout is `tokio::time::timeout`, which is a wall clock and must not move onto a sim tick. `SecurityPlugin` is built only from tests. This is S0-3, still accurate. `astraweave-scripting` calls `astraweave-security` (`lib.rs:22-23`, `:232`, `:253`, `loader.rs:20`, `sim_mod.rs:12-16`, `api.rs:1`). It does not call `execute_script_sandboxed` or `SecurityPlugin`.

### PR #214

`astraweave-security/src/sandbox.rs` on main is the sandbox the mod tick uses. The line numbers in this list are main. Do not build a third.

What it already does:

- Fuel: `set_max_operations` default 50_000 (`sandbox.rs:50`, call at `:267`).
- Structural caps: string 4_096, array 1_024, map 256, variables 256, functions 64, expr depth 64, call levels 64 (`:51-57`).
- `set_max_modules(0)` and `disable_symbol` for `eval`, `import`, `export`, `print`, `debug` (`:275-281`).
- Manifest bytes, script bytes, script count, and mod count are capped (`:58-61`, `read_capped` at `:833`).
- Script and weave paths from a manifest are relative components only (`validate_manifest_script_path` at `:756-791`, `validate_manifest_weave_path` at `:795-830`).
- `timeout_ms` is 0 on the sim conversion (`:350`). The comment at `:338` says the sim executor does not arm a wall clock. Keep that.
- Host commands are an allowlist: `apply_damage`, `configure`, `despawn`, `move_to`, `play_sound`, `queue_weave`, `set_position`, `sim_roll`, `spawn_particle`, `spawn_prefab` (`:37-48`).
- `queue_weave` (`astraweave-scripting/src/sim_mod.rs:254-280`) rejects a template id that does not fit in `u16`, a template the scratch does not know, and a full queue. Origins must fit in `i32`, and on main an origin outside ±2_048 cells is rejected (`:270-274`). The per-tick ceiling defaults to 64 (`sandbox.rs:65`).

What it does not do:

- `advertised_memory_bytes` (`sandbox.rs:167-172`) multiplies the structural caps. It is not a process limit and it is not enforced as one. That is SEC-MOD-3.
- On `7a58612f`, `script_system` stores raw `PhysicsWorld` and `NavMesh` pointers (`astraweave-scripting/src/lib.rs:209-210`, `:216-217`) and pushes `PhysicsProxy` and `NavMeshProxy` (`:318-326`). It compiles `script.source` (`:272`) and uses `script_path` as a cache key (`:257`). On main, `script_system` (`:194`) does not place those proxies in scope (`:193`). `script_system_rejects_physics_and_nav_proxies` is at `:1031`. `apply_script_reloads` (`:142-163`) copies staged source and does not read the disk.

**SEC-MOD-2.** On #214 and #252, `parse_template_toml` cast the id with `as u16` and only then rejected engine ids, so a value such as `65544` became 8. On main, `mod_queue.rs:231-234` rejects `raw_id < 0` or `raw_id > u16::MAX` before the cast. Radius (`:276-279`) and node `a` (`:286-289`) use the same check-then-cast. `parse_rejects_engine_ids_and_accepts_modifier_data` locks `65536` and `-1`. `65535` stays id `65535`.

**SEC-MOD-4.** `validate_loader_path` (`astraweave-scripting/src/loader.rs:57-78`) rejects `../` at `:68` before the read. The error text is `path traversal rejected`. `ScriptLoader::load` calls that check at `:29`. PoC `poc_script_loader_rejects_parent_segments` is green.

### Unsafe on this path

`astraweave-security` is `#![forbid(unsafe_code)]`. The scripting crate is not.

| Site | What |
|---|---|
| `astraweave-scripting/src/api.rs:75-76` | `unsafe impl Send/Sync for PhysicsProxy` |
| `astraweave-scripting/src/api.rs:95` | `unsafe { &*self.ptr }` on the physics pointer |
| `astraweave-scripting/src/api.rs:145-146` | `unsafe impl Send/Sync for NavMeshProxy` |
| `astraweave-scripting/src/api.rs:156` | `unsafe { &*self.ptr }` on the nav pointer |
| `astraweave-scripting/src/lib.rs:455`, `:476`, `:503` | `unsafe { Entity::from_raw(...) }` when applying commands |

`script_system` does not place `PhysicsProxy` or `NavMeshProxy` in the script scope (`astraweave-scripting/src/lib.rs:193`). The `unsafe` impls remain in `api.rs`. PR #214's sim host does not use these proxies for `queue_weave`. Leave the proxies unwired to mods.

`astraweave-scripting/src/events.rs:33` is `unsafe { Entity::from_raw(id) }` inside `#[cfg(test)] mod tests` (the attribute is at `:26`). Test-only `unsafe` in `astraweave-scripting/tests/mutation_resistant_comprehensive_tests.rs:29` is the same helper. Neither is a runtime path. The live `Entity::from_raw` sites are `lib.rs:455`, `:476`, and `:503`.

---

## 3. Weave definitions

### What exists on `main`

`astraweave-weaving` is `#![forbid(unsafe_code)]`. On `main` at `43b1b48f`, `queue_weave` and `parse_template_toml` live in `mod_queue.rs`. `enqueue` returns `QueueError::OutsideIsland` when any origin axis is outside ±2048 (`mod_queue.rs:183-185`). `queue_weave` (`:215-225`) returns that result. The mod host rejects the same range before the cast is stored (`astraweave-scripting/src/sim_mod.rs:269-274`, #397). The 2026-10-16 survey sentence that this crate had no `queue_weave` describes `f1109340`, before #252. Abilities, anchors, combat-event queues, and the Aravath helper in `astraweave-weaving/src/aravath.rs` are still there. Particle counts stay capped (`MAX_PARTICLES_PER_ANCHOR` 500). Element schools used by combat go through `MAX_MODIFIERS` in `astraweave-weaving/src/damage.rs:32`.

`astraweave-destruction::enqueue_weave` is a destruction command queue, not the mod weave queue.

### PR #214 and PR #252

#252 (`5095f7eb`) carries `templates.rs`, `eval.rs`, `field.rs`, and `mod_queue.rs`. Built-in ids 1 through 7 are a closed match (`templates.rs:54-142`). Each template has at most 8 nodes. `WeaveScratch` stores 64 commands (`MAX_WEAVE_COMMANDS` at `mod_queue.rs:9`) and 16 loaded templates (`MAX_LOADED_TEMPLATES` at `:15`). `weave_eval` sorts at most 64 commands (`eval.rs:132-165`) and stops writes at `MAX_FIELD_WRITES` (64) in `store_writes` (`eval.rs:218-224`, `field.rs:10`). Node `radius` is a `u8`. Duration is rejected outside `1..=10_000`. Node parameter `a` must fit in `i16`. Unknown `kind` strings error. This is bounded for a well-formed template.

**SEC-WEAVE-1.** On #252 (`5095f7eb`), `push_ice` computed `(origin[0] - radius) * CELL_MM` in `i32` and `queue_weave` accepted any `i32` origin. A large origin overflowed in debug and wrapped in release. #388 (`43b1b48f`) closed #295. GitHub linked the issue to that pull. On main, `enqueue` returns `QueueError::OutsideIsland` when any axis is outside ±2048 (`ISLAND_HALF_CELLS`, `mod_queue.rs:13` and `:183-185`). It does not saturate. `meters_to_cell` (`field.rs:40-50`) returns `None` when the metre value is non-finite, or when `m * 1000` is below `i32::MIN as f32` or at or above `i32::MAX as f32`, before the cast, then floors with `div_euclid`. `compile_legacy` returns `empty_compiled()` when `a` is outside the cube (`legacy.rs:55-57`) and when collapse endpoint `b` is outside (`:84-86`). `cell_origin` is `:168-178`. A non-finite wind delta, or one whose square is not strictly positive, fails `wind_delta_fits` (`:155-166`) and returns at `:97-99`. `1e-22` stays. `1e-23` underflows to 0. A dropped fortify, collapse, lower, or freeze returns at `legacy_geometry_kept` (`astraweave-gameplay/src/weaving.rs:57-58`) before the budget match at `:60-73`. A wind delta that `compile_legacy` drops returns at `:48-52` from `wind_direction`. The budget stays unchanged either way. `push_ice` `debug_assert`s the island bound (`eval.rs:233-238`) and stores the sheet at `:250-259`. The nav change is `:260-265`. The multiply is unchecked. The only caller already passed `enqueue`. The weaving replay case still hashes `NullField`.

**SEC-MOD-2.** The #252 snapshot carried the same truncating cast. On main the range check in `parse_template_toml` (`mod_queue.rs:231-234`) is already in place. Do not add a second parser.

On `43b1b48f`, `queue_weave` is on main. `mod_queue.rs` tests reject an origin outside the island with `OutsideIsland`. The #252 snapshot had not added that reject yet.

### Unsafe on this path

None in `astraweave-weaving`.

---

## 4. LLM output paths

Local models only. No cloud provider crate is a dependency of the engine. The clients that exist speak to a URL the caller supplies.

### What exists

| Client | Default URL | Restricts the host? |
|---|---|---|
| `Qwen3Ollama::localhost` / `::fast` | `http://localhost:11434` | Yes. `new` returns an error when the URL would be rewritten |
| `OllamaChatClient::new` | Caller-supplied | Yes. Same error. A bearer token is not stored |
| `Phi3Ollama`, `Hermes2ProOllama` | `localhost` helpers | Yes. Same helper |
| `LocalHttpClient` | Caller-supplied | Yes. A URL that would be rewritten is an error, so the bearer token is not stored. Posts to `{url}/v1/chat/completions` |

`loopback_http_client` is the shared builder. It calls `no_proxy()`, so `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` are ignored. Its redirect policy follows a hop only when `is_loopback_http_url` accepts the next URL, and it stops a chain at 8 hops. The name `localhost` (optional trailing dot, any ASCII case) is a literal match. It is not resolved. The client pins that name to `127.0.0.1` and still uses the URL port. `::1` and `127.0.0.0/8` are accepted as addresses. Userinfo is rejected before `allow_remote` can return the string, including an empty `@`. `RemoteEmbeddingClient::assemble` returns an error when the URL has userinfo or would be rewritten, and does not store the API key. The stored model `url` is private. `ensure_model_request` checks that first hop again before each request.

`allowing_remote` is the explicit opt-in. It keeps the caller URL when that URL has no userinfo. When that URL is not loopback, the stored client is reqwest's default client: the proxy variables apply and redirects are followed. When the URL is still loopback, `allowing_remote` uses `loopback_http_client` anyway. `LOCAL_LLM_ALLOW_REMOTE=1` selects the opt-in in `examples/llm_integration`. `probe_ollama_tags` (`examples/llm_integration/src/main.rs:238`) builds its client with `build_model_client` (`astraweave-llm/src/lib.rs:1011`). A loopback URL uses `loopback_http_client` (`:1016`). A non-loopback URL uses that client only when the remote opt-in is off, and reqwest's default client when the opt-in is on (`:1012-1014`).

`examples/llm_integration` builds `LocalHttpClient` from `LOCAL_LLM_URL` when that variable is set, and will attach an API key when one is set. The Ollama chat example reads `OLLAMA_URL`. Nothing in the engine binds a listen socket for the model. Ollama is a separate process. The engine is the client.

`OLLAMA_MODEL` defaults differ by binary: `phi3:medium` (`astraweave-ai/src/orchestrator.rs:390`), `qwen3.5:4b` via `DEFAULT_OLLAMA_MODEL` (`examples/ollama_probe/src/main.rs:4`, read at `:12`), `qwen3.5:4b` via `DEFAULT_QWEN_INSTRUCT_MODEL` (`examples/llm_integration/src/main.rs:132`, constant at `astraweave-llm/src/qwen3_ollama.rs:50`), and `llama2` (`examples/llm_comprehensive_demo/src/main.rs:166`). That is configuration drift, not a network egress hole.

**SEC-LLM-1.** `poc_local_http_client_rejects_non_loopback_url` (feature `ollama`) returns an error for `https://api.openai.com/v1`, including `with_api_key("sk-test")`, and for `allowing_remote_with_api_key` on a userinfo URL. The error text does not contain the key. `loopback_http_client_rejects_remote_redirects` covers a redirect to a remote host. `loopback_http_client_ignores_proxy_env` spawns `loopback_http_probe` with `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` and requests `http://localhost:{port}/`. The `forbid(unsafe_code)` library does not call `set_var` or `remove_var`.

### Can model text become a path, a shell command, a script, or a sim write?

Searched the LLM, quest, dialogue, memory, and coordination crates for `Command::new` and `std::process`. `std::process::Command::new` appears in test harnesses that spawn the crate's own probe bins (`astraweave-llm/tests/loopback_http_proxy.rs:74` and `tests/ollama_chat_probe.rs:36`, `:144`, `:243`, `:313`, `:436`, `:493`, `:570`, `:627`, `:705`, `:848`, `:905`, `:954`). `ollama_chat_probe` at `:36` passes the mode only. The other calls pass a mode and a URL. Those arguments are not model text. `std::process::id` names a temp directory in `astraweave-dialogue/src/toml_loader.rs:325` and `:395`. `process::exit` appears in `astraweave-llm/examples/batch_production_validation.rs:51`. `std::process::ExitCode` is imported in `astraweave-llm/src/bin/ollama_chat_probe.rs:10` and `astraweave-llm/src/bin/loopback_http_probe.rs:11`. Quest, memory, and coordination have no `Command::new` and no `std::process`. No shell sink.

| Path | Compiled? | What model text becomes |
|---|---|---|
| `plan_parser::parse_llm_response` | Yes | A `PlanIntent` whose steps must match `ToolRegistry`. Unknown acts fail the parse (`test_hallucination_detection` at `astraweave-llm/src/plan_parser.rs:669-674` calls `parse_llm_response` on a `FlyToMoon` step). `ToolGuard` denies names `ExecuteCode`, `DeleteFile`, `ModifyWorld` (`astraweave-llm/src/tool_guard.rs:119-121`). `ToolGuard` has no production caller outside tests. The in-engine net server calls `validate_and_execute` on a client plan, not on raw model text. |
| `QuestLlmSystem` / `LlmQuestGenerator` | Yes (`astraweave-quests`) | `parse_bounded_model_json` into `LlmQuest` (`astraweave-quests/src/llm_quests.rs:429`; also `:505` and `:542`). `validation_script: Option<String>` is stored (`:152`) and never evaluated. Callers are the crate's tests. |
| `WorldEventGenerator` | Yes (`astraweave-coordination`) | JSON becomes a `WorldEvent`. `apply_world_state_changes` (`astraweave-coordination/src/world_events.rs:968-1000`) replaces `faction_relations` and `resource_levels` (`:976-988`) and inserts other keys as bool flags (`:991-995`). No production caller outside the crate's tests. The state object is the generator's own struct, not the ECS world. |
| `astraweave-dialogue/src/llm_dialogue.rs` | Yes (`astraweave-dialogue/src/lib.rs:6`) | `generate_response` (`llm_dialogue.rs:1519`) calls `generate_single_response` (`:1564`), which calls `self.llm_client.complete(&prompt)` (`:1632`, `:1654`). `recorded_line` (`:551`) has no caller outside that file. [#225](https://github.com/lazyxeon/AstraWeave/issues/225) stays open. |
| `load_persona_zip` | Yes | `load_persona_zip` is `astraweave-persona/src/lib.rs:56`. It opens a caller-supplied path (`:57`). Model text is not passed in. The zip member is selected by `by_name("persona_manifest.toml")`, so member names are not a traversal. The manifest is capped at 1 MiB (`MAX_PERSONA_MANIFEST_BYTES` at `:54`, with the zip budgets at `:52-53`). The size check is `:80-84` and the read is `take` at `:87-88`. Callers: `examples/persona_loader` and tests. |
| PR #213 memory / RAG / persona | Not on `main` | `git grep` of `origin/pr213` under `astraweave-memory`, `astraweave-rag`, `astraweave-persona`, and `astraweave-npc` found no new `Command` or script eval. Persona still opens a path the caller passes. |

**SEC-LLM-2.** If a later PR wires `QuestLlmSystem` or `WorldEventGenerator` into the tick, model JSON becomes state after a 64 KiB cap. The quest parsers (`astraweave-quests/src/llm_quests.rs:429`, `:505`, `:542`) and the world-event parsers (`astraweave-coordination/src/world_events.rs:593`, `:854`, `:946`) call `parse_bounded_model_json`, which rejects text above 64 KiB (`MAX_MODEL_JSON_BYTES` at `astraweave-llm/src/lib.rs:9`, check at `:905-909`). World-event floats have no range check. `validation_script` must stay data. Do not pass it to Rhai. Quest ids are assigned with `Uuid::new_v4()` and `generated_at` is set to `0` (`llm_quests.rs:433-434`). That field is a `u64`. The generator is dormant. Do not add a wall clock to the deterministic tick as part of the security fix.

**SEC-LLM-3.** `OllamaClient::complete` (`astraweave-llm/src/lib.rs:1368-1406`) sends the prompt in the generate body and returns `parsed.response`. `OllamaChatClient::complete_with_optional_format` (`:1577`) prints attempt counts, URLs, statuses, and timings (`:1638`, `:1672`, `:1705`, `:1716`, `:1761`), and the prompt stays in the request body. Full prompts are printed by `Hermes2ProOllama::complete_formatted` (`astraweave-llm/src/hermes2pro_ollama.rs:457`, called from `complete` at `:498`) and `Phi3Ollama::complete_formatted` (`astraweave-llm/src/phi3_ollama.rs:309`, called from `complete` at `:350`). Those two functions also print the full response (`hermes2pro_ollama.rs:482`, `phi3_ollama.rs:334`). `parse_llm_response` prints a 150-character preview on every call (`astraweave-llm/src/plan_parser.rs:74-79`) and up to 500 characters when every stage fails (`:165-166`). `fallback_system.rs:486` (`try_full_llm`) and `:542` (`try_simplified_llm`) call it, above the test module at `:859`. `try_object_extraction` prints up to 200 characters of model text (`plan_parser.rs:295-303`, `:306-312`). That is S0-2, still live. `test_batch_prompt_builder` prints a constructed batch prompt (`astraweave-llm/src/batch_executor.rs:564`). `sanitize_llm_prompt` (`astraweave-security/src/lib.rs:339`) returns `Err` when the prompt is longer than `max_prompt_length` (`:341-346`) or contains a banned pattern (`:350-353`). It prefixes `"SAFE: "` only when content filtering is on and the lowercased prompt contains `hack`, `exploit`, `cheat`, or `bypass` (`:357-364`). Every other prompt is returned unchanged (`:367`). `LLMValidator.allowed_domains` is `default_allowed_llm_domains()`, which returns `"localhost"` only (`astraweave-security/src/lib.rs:334-336`), assigned at `:164`. The validator has no production caller.

### Unsafe on this path

`astraweave-llm`, `astraweave-quests`, `astraweave-dialogue`, and `astraweave-coordination` lib crates are `#![forbid(unsafe_code)]`. `astraweave-coordination/benches/coordination_adversarial.rs` has an `unsafe` block in a benchmark, not on the event-generator path.

---

## 5. Asset loading

### What exists

`astraweave-asset` is `#![forbid(unsafe_code)]`. Default features include `gltf`.

`gltf_loader::load_uri_bytes` (`astraweave-asset/src/lib.rs:826-842`) accepts a `data:` base64 URI in memory. A file URI goes through `safe_under` against the process current directory, and the error text is `path traversal rejected` (`:837-838`), before `std::fs::read` (`:839`). `load_from_gltf_json` calls that for every buffer URI (`:775`). `decode_image_from_gltf` (`:844`) calls `safe_under` again for a non-data image URI (`:864-866`). There is no extension allowlist.

`mesh_gltf::load_gltf` (`astraweave-render/src/mesh_gltf.rs:47-50`) calls `reject_escaping_gltf_uris` (`:30-49`) before `gltf::import`. The editor calls it from `tools/aw_editor/src/viewport/engine_adapter.rs:1345` (and `:1496`, `:2891`). A mesh the editor opens is a hostile file.

Cell streaming: `load_cell_from_ron` reads the whole file and `ron::from_str`s it (`astraweave-asset/src/cell_loader.rs:161-171`). `load_asset` calls `safe_under(assets_root, path)` and maps a failure to `path traversal rejected` (`:224-225`) before the read (`:229`). `validate_mesh_format` checks a GLB magic or the substrings `"meshes"` and `"accessors"` (`:273-285`). That helper does not itself reject `../`; `load_asset` already did. `astraweave-scene/src/streaming.rs:263` and `:271` call these two functions. The streamer is used by the world-partition examples and the slice runtime.

`decode_image_bytes` calls `decode_limited_image` (`astraweave-asset/src/lib.rs:875-876`). That decoder sets `max_alloc` to 64 MiB and the longest edge to 4096 (`image_limits.rs:10-12`).

Pack Guard is `tools/xtask/src/fetch_assets.rs`. `is_safe_relative` (`:1473-1486`) rejects empty paths, absolute paths, `..`, roots, and prefixes. `unpack_zip` (`:1627`) rejects more than 10_000 entries (`MAX_PACK_ENTRIES` at `:1624`, check `:1630-1635`) and a declared uncompressed total above 512 MiB (`MAX_PACK_UNCOMPRESSED_BYTES` at `:1625`, check `:1647-1651`). Traversal still bails at `:1644-1646`. After `std::io::copy` a member that wrote more than its declared size is rejected (`:1662-1664`). This runs in the asset fetch tool, not in the frame loop. Tests in `tools/xtask/tests/fetch_assets.rs` already cover the traversal reject.

`safe_under` (`astraweave-security/src/path.rs`) is the jail for `load_uri_bytes` and `decode_image_from_gltf` (base `std::env::current_dir()`), `load_asset` (the assets root), and `mesh_gltf` (the glTF file's parent), and for editor scene serialization, texture gen, and the demo builder. Do not write a third path checker. `is_safe_relative` stays the zip-member check; it does not look at the filesystem.

Terrain readers include `astraweave-terrain/src/zone_scatter.rs:713-756` (`load_scene_footprint` parses at `:754`), `regional_archetype_mask.rs:243-244` plus `fs::read` of `id.bin` and `falloff.bin` at `:250-251` before the length check at `:252-253`, `BiomePack::from_manifest` (`biome_pack.rs:240`), `BiomePack::load` (`:376`), and `ZoneRegistry::load` (`blueprint_zone.rs:324`). `astraweave-terrain` has no `safe_under` call and no size cap on these reads. The editor calls them from `tools/aw_editor/src/main.rs:7259`, `:7362`, `:7757`, `:7851`, `terrain_integration.rs:254`, and `panels/regional_archetype_panel.rs:317` (`load_mask_from`). #215 is merged. The gap is still open.

### Findings

**SEC-ASSET-1.** Both proofs reject `../` before the read. `load_uri_bytes` calls `safe_under` and maps the error to `path traversal rejected` (`astraweave-asset/src/lib.rs:837-838`). `load_asset` does the same (`cell_loader.rs:224-225`).

**SEC-ASSET-2.** `unpack_zip` caps entries at 10_000 and declared uncompressed bytes at 512 MiB (`tools/xtask/src/fetch_assets.rs:1624-1625`, `:1630-1635`, `:1647-1651`). `load_persona_zip` uses the same 10_000 and 512 MiB budgets (`astraweave-persona/src/lib.rs:52-53`, `:59-74`) and stops `persona_manifest.toml` at 1 MiB (`:54`, `:80-88`). Image decode uses `decode_limited_image`: 64 MiB and a 4096 edge (`astraweave-asset/src/image_limits.rs:10-12`).

### Unsafe on this path

None in `astraweave-asset`. `meshopt` is C++ and is why the asset test binary links `libstdc++`. That is a build dependency, not an `unsafe` block on the loader path.

---

## 6. Networking and IPC

### Matchmaking trio (`net/aw-net-*`)

`aw-net-proto` is `#![forbid(unsafe_code)]`. Client input frames are HMAC-SHA256, verified before state changes, with `SignatureFailurePolicy::Kick` by default. That remediation (2026-06) still holds. Deliberate gaps that remain: no replay nonce, server-to-client messages unsigned.

**SEC-NET-1.** `ServerConfig::default` binds `127.0.0.1:8788` and `127.0.0.1:8789` (`net/aw-net-server/src/lib.rs:193-207`) and still holds `SigningKey::dev_default()` on every build (`:202`). `admin_token` is `None` (`:204`). `admin_authorized` returns false when that token is absent (`:101-103`), and `/healthz` and `/regions` answer 401 (`:87-90`, `:94-97`). The key bytes are `PUBLISHED_DEV_KEY` at `net/aw-net-proto/src/lib.rs:111`. Release `spawn_server` refuses that key (`net/aw-net-server/src/lib.rs:342-347`). `published_dev_key_allowed` is `cfg!(any(test, debug_assertions))` (`net/aw-net-proto/src/lib.rs:114-116`). The release CLI returns `Err` when `--shared-key-hex` is absent (`net/aw-net-server/src/main.rs:103-109`). There is no `--dev-key` flag. `--ws-listen` and `--http-listen` can opt into a non-loopback address (`:78-88`).

**SEC-NET-3.** `decompress_lz4_capped` (`net/aw-net-proto/src/lib.rs:265-275`) compares the declared size with `MAX_LZ4_DECLARED_OUTPUT` at `:268` (4 MiB, the same bound as the bincode limit below, constant at `:10`) and returns before `decompress_size_prepended` (`:274`). `decode_msg`'s `Codec::PostcardLz4` arm (`:296-300`) calls that helper at `:297`. Matchmaking `accept_loop_tls` (`net/aw-net-server/src/lib.rs:425`) calls `accept_hdr_async` at `:444`. `accept_loop_plain` (`:458`) calls it at `:463`. Both stay on tungstenite 0.28's default `max_message_size` of 64 MiB (`tungstenite-0.28.0/src/protocol/mod.rs:101`).

PoC `poc_postcard_lz4_rejects_oversized_declared_output` gets `declared uncompressed size exceeds cap (16777216 > 4194304)` from `decompress_lz4_capped`.

`Codec::Bincode` (`net/aw-net-proto/src/lib.rs:301-309`) decodes with `standard().with_limit::<MAX_LZ4_DECLARED_OUTPUT>()`. The limit is 4 MiB, the same bound as the LZ4-declared size (#470).

### In-engine `astraweave-net`

`#![forbid(unsafe_code)]`. `GameServer::run_ws` binds whatever address the caller passes (`astraweave-net/src/lib.rs:533-535`). Examples use `127.0.0.1`. `handle_conn` (`:595`) accepts with `accept_async_with_config(stream, Some(engine_ws_config()))` (`:596-597`). `MAX_ENGINE_WS_MESSAGE` is `1024 * 1024` (`:951`). Both `max_message_size` and `max_frame_size` are that value (`:955-956`). `tests/security_followup.rs` asserts that pair. `serde_json::from_str` of the text frame is `:779`. A message above 1 MiB does not reach `from_str`.

**SEC-NET-2.** `ClientProposePlan` and `ClientInput` discard the client `actor_id` and execute `self.player_id` (`astraweave-net/src/lib.rs:817-824`, `:851-860`). The comment at `:792-793` says the client name does not select player, companion, or enemy. `ClientHello`'s policy string is still applied to `InterestPolicy` (`astraweave-net/src/lib.rs:794-809`): `radius`, `fov`, and `fovlos`, each with radius 6. That string does not select the actor. `hello_token_accepted` (`:920-936`) rejects a missing or empty token. The literal `dev` is accepted only when `cfg!(any(test, debug_assertions))` is set (`:927-928`). Every other build requires `AW_GAME_TOKEN` to be non-empty, different from `dev`, and equal to the presented token (`:930-936`). `validate_and_execute` remains a gameplay check (bounds `(0,0)-(19,9)` in this server). The per-message and per-frame cap is 1 MiB. There is no running total of bytes across messages on the connection.

### IPC

`astraweave-ipc` is `#![forbid(unsafe_code)]`. `handle_conn` (`astraweave-ipc/src/lib.rs:27`) accepts with `ipc_ws_config()` (`:28`). `MAX_IPC_MESSAGE` is 1 MiB (`:18-24`), and both `max_message_size` and `max_frame_size` use it. The handler then JSON-decodes a `WorldSnapshot` and runs `RuleOrchestrator`. There is no auth. `run_ws_server` binds whatever address the caller passes (`:8-10`). The example passes `127.0.0.1:8088`. The IPC crate does not touch the deterministic sim except by returning a `PlanIntent`.

### Unsafe on this path

None in `aw-net-proto`, `astraweave-net`, or `astraweave-ipc`.

---

## 7. Supply chain

### What exists

`.github/workflows/security-audit.yml` runs on pushes and pull requests to `main` and `develop`, and on a Sunday cron. `contents: read`. Two jobs:

- The deny job runs `bash scripts/ci/check-committed-lockfiles.sh deny` (`.github/workflows/security-audit.yml:38`). The audit job runs `bash scripts/ci/check-committed-lockfiles.sh audit` (`:56`).
- `scripts/ci/check-committed-lockfiles.sh` uses `set -euo pipefail` (`:7`) and lists locks with `git ls-files -z -- '*Cargo.lock'` (`:23`). An empty list exits 1 (`:30-32`). In deny mode, `git ls-files -z -- '*deny.exceptions.toml'` (`:40`) exits 1 before any `cargo deny` run when a file is tracked (`:45-50`).
- Each lock's manifest is the `Cargo.toml` in that lock's directory, or `Cargo.toml` at the repo root (`:56-61`). A missing manifest sets the status to 1 and the loop continues (`:62-65`).
- Deny mode runs `cargo deny --locked --manifest-path "$manifest" --config "${root}/deny.toml" check advisories bans sources licenses -D yanked` (`:69-70`). `${root}` is the repository root (`:18`). A failing command sets the status to 1 and the loop continues (`:71`). Audit mode runs `cargo audit --file "$lock"` (`:74`) with no `--ignore`, and a failure does the same (`:75`). The script exits with that status (`:81`).
- CI installs cargo-audit 0.22.2 (`.github/scripts/install-prebuilt-cargo-tool.sh:24`). That release reads `.cargo/audit.toml`. The ignore list is `RUSTSEC-2025-0141`, `RUSTSEC-2026-0249`, `RUSTSEC-2026-0192`, `RUSTSEC-2025-0057`, `RUSTSEC-2024-0384`, and `RUSTSEC-2024-0436` (`.cargo/audit.toml:23-39`). The same six are the `deny.toml` ignore array (`deny.toml:104-118`). Passing `cargo audit` still skips those six.

`deny.toml`:

- Licenses: an allow list that includes MIT, Apache-2.0, BSD, CC0-1.0, ISC, Zlib, MPL-2.0, Unicode, OFL-1.1, and several font/data licenses. Private workspace crates are ignored. Confidence 0.8.
- Bans: `openssl` and `openssl-sys` are denied. `rand_core < 0.6` is denied. `multiple-versions` is `warn`. Wildcards are `allow`.
- Sources: `unknown-git` is `deny`. `unknown-registry` is `warn` (`deny.toml:74-77`). The only allowed registry is crates.io. `allow-git` is empty.
- Advisories: RustSec DB, 90-day staleness, `git-fetch-with-cli`, and `yanked = "deny"`. The `ignore` array is not empty. The first line names AstraWeave. Do not add an ID to make a check pass.

**SEC-SUPPLY-1.** The deny job calls `scripts/ci/check-committed-lockfiles.sh deny` (`.github/workflows/security-audit.yml:38`). The audit job calls it with `audit` (`.github/workflows/security-audit.yml:56`). Deny mode checks `advisories`, `bans`, `sources`, and `licenses` with `-D yanked` and `--config "${root}/deny.toml"` (`scripts/ci/check-committed-lockfiles.sh:69-70`). `root` is the repository root (`:18`). The script exits 1 for zero locks (`scripts/ci/check-committed-lockfiles.sh:30-32`) and for a tracked `*deny.exceptions.toml` in deny mode (`:40`, `:50`). A missing manifest sets the status to 1 and continues (`:62-65`). A failing deny or audit command sets the status at `:71` or `:75`. The exit after the loop is `:81`. `unknown-git` is `deny`. `unknown-registry` is `warn` (`deny.toml:74-77`).

**Closed by #217:** [#219](https://github.com/lazyxeon/AstraWeave/issues/219) and [#256](https://github.com/lazyxeon/AstraWeave/issues/256). `cargo deny check bans` was failing while `native-tls` pulled `openssl`. On `a66304dc`, reqwest, the websocket client, and `hf-hub` use rustls, `ort` does not enable `download-binaries`, and `Cargo.lock` has no `openssl` package. `deny.toml` still bans `openssl` and `openssl-sys`. This audit does not change those bans.

### Secrets hygiene

`.gitignore` ignores `.env`, `.env.local`, `.env.*.local`, `*.key`, `*.pem`, `*.p12`, `*.pfx`, `secrets/`, `private/`, and `auth/` (`.gitignore:60-70`). A search of the tree found no PEM private key and no `BEGIN PRIVATE` block. `net/certs/dev/` contains generation scripts and a README, not a committed key pair. TLS tests generate a certificate at runtime.

The signing constant in `SigningKey::dev_default` is committed on purpose and documented as such. It is not a leaked production secret. It is a default credential (SEC-NET-1).

GitHub secret scanning and push protection are enabled on this repository. No workflow in `.github/workflows` runs a second scanner. That is enough for SEC-SUPPLY-2.

### Fuzz targets that already exist

`cargo-fuzz` targets live under `persistence/aw-save/fuzz`, `astraweave-combat/fuzz`, `astraweave-asset/fuzz`, `net/aw-net-proto/fuzz`, `astraweave-llm/fuzz`, `astraweave-net/fuzz`, `astraweave-ecs/fuzz`, and `crates/astraweave-blend/fuzz`. `.github/workflows/fuzz-nightly.yml` runs five: `fuzz_awsv` (`persistence/aw-save/fuzz`, `:27-28`), `fuzz_vitals` (`astraweave-combat/fuzz`, `:29-30`), `fuzz_gltf_json` and `fuzz_cell_ron` (`astraweave-asset/fuzz`, `:31-34`), and `fuzz_decode_msg` (`net/aw-net-proto/fuzz`, `:35-36`). Pull-request CI runs none (`:6-9`). The targets under `astraweave-llm/fuzz`, `astraweave-net/fuzz`, `astraweave-ecs/fuzz`, and `crates/astraweave-blend/fuzz` are outside that workflow. Nightly fuzzing does not cover mod manifests or weave TOML.

---

## Proposed fixes

Each fix rejects input. None of them reorder fields, bump `SAVE_SCHEMA_VERSION`, or add a clock.

### Save

1. In `read_any_version`, reject `data_len` above a constant (proposal: 16 MiB compressed) before the `vec![0u8; len]`. Reject the LZ4 uncompressed prefix above the same order of magnitude (proposal: 64 MiB) by reading the `u32` and returning `Err` before `decompress_size_prepended`. Keep CRC and the schema match as they are. On main the compressed cap is 4 MiB and the uncompressed cap is 16 MiB (`persistence/aw-save/src/lib.rs:367-371`, `:446-456`).
2. In `decode_vitals`, reject `len > 4_096` after the stride check and before `Vec::with_capacity`. 4_096 is above every vitals fixture in `astraweave-combat` (the tests use one record). If a later demo save is larger, raise the constant above that save. Do not lower it onto a fixture. On main that reject is `astraweave-combat/src/save.rs:95`.
3. On main `from_postcard` rejects a cell list longer than `MAX_SCAR_CELLS` (4,096 at `astraweave-veil/src/save_blob.rs:19`, check at `:76`). Leave the edit-log caps already in `aravath_runtime/src/save.rs` alone.
4. Point text sidecars (`index.json`, dialogue TOML, cell RON) at `parse_*_limited` or the same numbers. Do not write a new JSON limiter.

### Mods and weaves

1. The sandbox from #214 is on main (`d6b07fc8`). Do not add a third Rhai engine on `main`.
2. Change `parse_template_toml` so the id is range-checked as `i64` before the `u16` cast: `1..=7` stays reserved, `8..=u16::MAX` is a mod id, anything else errors. In-range ids keep today's bytes. On main that check is `mod_queue.rs:231-234`.
3. Reject `queue_weave` origins outside the island (the greybox checkpoint uses ±2_048; use that or the terrain streamer's chunk bounds, one constant). `push_ice` then only multiplies values that cannot overflow `i32`. Do not saturate. On main `enqueue` returns `OutsideIsland` outside ±2048.
4. Keep `timeout_ms = 0` and the operation budget. Document `advertised_memory_bytes` as a structural ceiling, not an RSS cap. A process RSS cap is a tool-side `setrlimit` around the editor, not a sim tick.
5. `script_system` on main does not read `script_path` off disk. Reloads go through `ScriptReloadQueue`. `ScriptLoader::load` refuses `..`, absolute paths, and prefixes. On main `validate_loader_path` rejects those paths (`astraweave-scripting/src/loader.rs:57-78`) and `script_system` applies `ScriptReloadQueue` without reading the filesystem (`astraweave-scripting/src/lib.rs:142-163`). That apply is not a path jail.

### LLM

1. Add one helper, `require_loopback_http_url`, and call it from `Qwen3Ollama::new`, `OllamaChatClient::new`, `Phi3Ollama::new`, `Hermes2ProOllama::new`, and `LocalHttpClient::new`. Allow `127.0.0.1`, `localhost`, and `[::1]` only. Reject `https://api.openai.com` and any other host. Apply the same check to `OLLAMA_URL` at the example boundary. On main the helpers are `require_kept_model_url` and `loopback_http_client`. `allowing_remote` is the explicit opt-in.
2. Remove the bearer-key constructor from the path that the example uses, or make `with_api_key` return an error. No cloud provider.
3. Leave `validation_script` unread by Rhai. On main the quest and world-event parsers call `parse_bounded_model_json`, which rejects text above 64 KiB before `serde_json::from_str` (`astraweave-llm/src/lib.rs:9`, `:905-909`). The parsers are not wired into the tick.
4. Stop logging full prompts (S0-2) in the same change as the URL check. That does not affect replay hashes. It does affect stderr.
5. #331 registers `llm_dialogue` and removes `thread_rng`. `recorded_line` is a pure helper intended as the sim boundary. It does not draw, and it is not wired in yet. `generate_response` stays off the tick. #225 stays open as that record.

### Assets

1. Resolve glTF buffer and image URIs with `safe_under` against the glTF file's directory. `data:` URIs stay in memory and get a byte cap (proposal: 16 MiB decoded). On main `load_uri_bytes` calls `safe_under` against `std::env::current_dir()` (`astraweave-asset/src/lib.rs:836-838`). `decode_image_from_gltf` uses that same current-directory base (`:863-866`). `mesh_gltf::reject_escaping_gltf_uris` calls `safe_under` against the glTF file's parent (`astraweave-render/src/mesh_gltf.rs:31`, `:19-25`). The `data:` byte cap in that sentence is not the landed image cap.
2. `load_asset` refuses a path that is not `safe_under(assets_root, relative)`. On main that refuse is `cell_loader.rs:224-225`.
3. `unpack_zip` and `load_persona_zip` stop after a total uncompressed budget (proposal: 512 MiB) and an entry cap (proposal: 10_000). Traversal behavior stays `is_safe_relative`. On main those are the landed numbers: `MAX_PACK_ENTRIES` and `MAX_PACK_UNCOMPRESSED_BYTES` (`tools/xtask/src/fetch_assets.rs:1624-1625`) and `MAX_PERSONA_ZIP_ENTRIES` and `MAX_PERSONA_UNCOMPRESSED_BYTES` (`astraweave-persona/src/lib.rs:52-53`). The persona manifest stops at 1 MiB (`:54`).
4. Set `image::Limits` explicitly: `max_alloc` 64 MiB, and a width and height cap (proposal: 8192) on the glTF image decode. Editor loads of the current CC0 packs must be measured first; if a pack image is larger, raise the constant above that image rather than decoding it unbounded. On main `decode_limited_image` uses 64 MiB and a 4096 edge (`astraweave-asset/src/image_limits.rs:10-12`).

### Networking

1. `ServerConfig::default` binds `127.0.0.1`. Starting on `0.0.0.0` requires an explicit flag. `SigningKey::dev_default` refuses to boot unless a `--dev-key` flag is set. Production loads the key from the environment or the secrets crate. This changes who can connect. It does not change the bytes of a signed frame produced with a real key. On main the default bind is loopback and release `spawn_server` refuses `dev_default()`. `ServerConfig::default` still holds that key on every build. There is no `--dev-key` flag. `--ws-listen` and `--http-listen` can opt into non-loopback.
2. `decode_msg` uses the same uncompressed cap as `aw-save`. On main the message cap is 4 MiB. `aw-save`'s uncompressed cap stays 16 MiB.
3. `GameServer::handle_conn` sets `WebSocketConfig.max_message_size` to 1 MiB, requires a real authenticator before any `ClientInput`, and ignores `actor_id` that is not the id bound at hello. The `"dev"` string check goes away. On main `actor_id` is ignored and `hello_token_accepted` applies. `handle_conn` accepts with `engine_ws_config()` (`astraweave-net/src/lib.rs:596-597`). `MAX_ENGINE_WS_MESSAGE` is 1 MiB (`:951`) for both the message and the frame (`:955-956`). `tests/security_followup.rs` locks that pair. There is no running total of bytes across messages on the connection.
4. `astraweave-ipc::handle_conn` uses the same 1 MiB cap. On main it accepts with `ipc_ws_config()` (`astraweave-ipc/src/lib.rs:27-28`). `MAX_IPC_MESSAGE` is 1 MiB (`:18-24`). `run_ws_server` binds whatever address the caller passes (`:8-10`). The example passes `127.0.0.1:8088`.

### Supply chain

1. #217 merged as `a66304dc` and closed #219. The jobs call `scripts/ci/check-committed-lockfiles.sh` (`.github/workflows/security-audit.yml:38`, `:56`). A failing lock fails the job after every lock is visited (`scripts/ci/check-committed-lockfiles.sh:68-81`). On `a66304dc`, `unknown-git` is `deny` and `unknown-registry` is `warn`. Leave the unmaintained-crate ignore list.
2. Secret scanning and push protection are already enabled. Leave them on.

---

## Fuzzing plan

PR CI does not run fuzzing today, and it should stay that way. `.github/workflows/fuzz-nightly.yml` runs `fuzz_awsv`, `fuzz_vitals`, `fuzz_gltf_json`, `fuzz_cell_ron`, and `fuzz_decode_msg` (`:27-36`) on `schedule` and `workflow_dispatch` (`:6-9`). Adding the remaining `fuzz/` crates to `pull_request` would add a non-deterministic, open-ended job to every review.

`.github/workflows/fuzz-nightly.yml` is the checked-in nightly workflow:

- Triggers: `schedule` (`30 7 * * *`) and `workflow_dispatch` (`.github/workflows/fuzz-nightly.yml:6-9`).
- The `fuzz` job is a five-row matrix on `ubuntu-latest` with `timeout-minutes: 25` (`:19-36`).
- The job caches `cargo-fuzz` and installs 0.13.1 when the binary is missing (`:46-56`).
- Each row runs `cargo +$AW_NIGHTLY fuzz run ${{ matrix.target }} -- -max_total_time=120` (`:63`). A crash fails that nightly job. It does not fail a pull request.
- No `fuzz/` directory commits a seed corpus.

Targets, in this order, each a thin wrapper that returns on `Err` and panics only on a caught panic or a timeout inside the parser:

| Target | Crate | Function | When it can land |
|---|---|---|---|
| `fuzz_awsv` | `aw-save` | `decode_awsv_bytes` (`persistence/aw-save/fuzz/fuzz_targets/fuzz_awsv.rs:6`) | With the save cap, on `main` |
| `fuzz_vitals` | `astraweave-combat` | `decode_vitals` | With the vitals cap, on `main` |
| `fuzz_gltf_json` | `astraweave-asset` | `load_first_mesh_and_material` | With the URI jail, on `main` |
| `fuzz_cell_ron` | `astraweave-asset` | `load_cell_from_ron_sync` on bytes written to a temp file | With the cell cap, on `main` |
| `fuzz_mod_manifest` | `astraweave-security` | `parse_manifest_str` | Not written yet. `parse_manifest_str` is on main (`astraweave-security/src/sandbox.rs:636`) |
| `fuzz_weave_toml` | `astraweave-weaving` | `parse_template_toml` | Not written yet. `parse_template_toml` is on main (`astraweave-weaving/src/mod_queue.rs:228`) |

`fuzz_awsv` and `fuzz_vitals` are the first two. The save cap and the vitals cap are on main. Do not fuzz `script_system`: it needs a `World` and a filesystem. Fuzz the manifest parser, which is pure.

Nightly fuzzing does not change replay hashes. It does not run in the determinism workflow.

---

## Replay hashes

The fixes above are reject-only on inputs that are not in the replay fixtures.

- Save schema stays `SAVE_SCHEMA_VERSION = 2`. Field order of `SaveBundleV2`, `WorldState`, and `VitalsRecord` stays put. A file that decodes today and is under the new caps decodes to the same postcard value.
- Combat fixtures use a single vitals record. The 4_096 cap is above that. `encode_vitals` sort-by-entity stays.
- Greybox edit encoding on #205 (hex `f32` bits, the 16_384 cap) is not part of this change.
- Weave replay bytes (`AWWEAV2`, origins near the origin cell, templates 1 through 4) stay. Out-of-range origins error instead of wrapping, so an in-range cast is bit-identical. Do not saturate.
- Template ids that already fit in `u16` and are greater than 7 parse to the same id. The truncation bug is a reject of ids that do not fit, which never had a stable hash.
- Operation fuel is a counter. It is deterministic. Do not add `tokio::time::timeout` or `Instant` to the mod tick. #214 already sets `timeout_ms` to 0 for this reason. Keep it.
- The LLM URL check and the prompt-log removal sit outside the tick. They do not hash.
- `SaveManager::save` (`persistence/aw-save/src/lib.rs:92-113`) names the file from `bundle.created_at` and `bundle.save_id` (`:103-107`). It calls neither `Uuid::new_v4` nor `OffsetDateTime::now_utc`. `sim_save_id` (`:43`) and `sim_timestamp` (`:67`) are the deterministic fillers. Aravath uses both (`aravath_runtime/src/save.rs:199-200`). `astraweave-persistence-ecs` uses both (`src/lib.rs:337-338`). Callers that fill the bundle with `new_v4` and `now_utc` include `tools/aw_save_cli` (`src/main.rs:71-72`), `examples/save_integration` (`src/main.rs:179-180`), `benches/save_benchmarks.rs:121-122`, and `tests/integration_test.rs:18-19`. Those callers get differing files. That difference is outside the sim hash. Do not add a new clock in the security change.
- After the fix PR, re-run the existing determinism replay workflow on the fixtures it already hashes. This audit does not change those fixtures, so this PR itself has nothing to rehash.

---

## Merge order

The 2026-10-15 survey treated this text as an unmerged draft and the PoCs as failing evidence. The caps are on main. The PoCs are green regression tests. Do not delete them.

The pulls named below are closed. This list is the record of those outcomes:

1. **Secret scanning and push protection are already enabled** (`:8`, `:372`). No further settings change is required for SEC-SUPPLY-2.
2. **#217 merged** as `a66304dc` and closed #219. The openssl ban stayed. The root `Cargo.lock` and the nested lockfiles `tools/parse_probe/Cargo.lock`, `crates/astraweave-blend/fuzz/Cargo.lock`, and `astraweave-ecs/fuzz/Cargo.lock` contain no `openssl` or `openssl-sys` package.
3. **Parser caps are on main.** `aw-save` length cap, `decode_vitals` count cap, `decode_msg` LZ4 cap, `safe_under` on glTF URIs and `load_asset`, `ScriptLoader` path reject, loopback check on the LLM clients, and the `GameServer` 1 MiB message and frame cap (`astraweave-net/src/lib.rs:596-597`, `:951-956`).
4. **#214 merged** (`d6b07fc8`, 2026-10-15). SEC-MOD-2's id check is on main (`mod_queue.rs:231-233`). `script_system` applies `ScriptReloadQueue` and does not read the disk (`astraweave-scripting/src/lib.rs:142-163`). `timeout_ms` is 0 (`astraweave-security/src/sandbox.rs:350`).
5. **#252 merged** (`5cba174c`, 2026-10-16). SEC-WEAVE-1 is on main. There is no open rebase onto #214.
6. **#205 merged** (`cdea968c`, 2026-10-16). The scar-cell cap is on main: `from_postcard` rejects more than 4,096 cells (`astraweave-veil/src/save_blob.rs:19`, `:76`). #275 (`cc2b6c20`), #263 (`e894d019`), and #244 (`a10780f4`) merged. #264 closed without merging.
7. **#213 closed without merging** (2026-11-26). The dialogue file is registered on main (`astraweave-dialogue/src/lib.rs:6`). Do not let RAG text become a path.
8. **#215 merged** (`d0452d3e`, 2026-10-16). Readers still have no path jail and no size cap. Readers include `zone_scatter.rs:713-756`, `regional_archetype_mask.rs:243-244` and `:250-251`, `biome_pack.rs:240` and `:376`, and `blueprint_zone.rs:324`.
9. **The IPC cap is on main:** `ipc_ws_config` (`astraweave-ipc/src/lib.rs:18-28`, from #312). `run_ws_server` binds whatever address the caller passes.
10. **Gameplay and rendering pulls are closed.** Merged: #243 (`1d3e41be`), #216 (`92727109`), #263 (`e894d019`), #244 (`a10780f4`), #275 (`cc2b6c20`). Closed without merging: #253 and #264. Dependabot: #199 (`455854ee`) and #204 (`8d76a0b2`) merged. #200, #201, #202, and #203 closed without merging.

---

## Deferred-failure issues still open

Closed rows are omitted. Their cites stay in the findings above. The 16 MiB uncompressed reject is locked by `declared_uncompressed_size_above_the_cap_is_rejected_before_lz4_allocates` in `persistence/aw-save/tests/uncompressed_cap.rs`.

Not opened by this change. Label `deferred-failure`. Owner is `@lazyxeon` (repository owner). Reassign if someone else takes the fix. "Plan" is the patch, not a calendar.

| ID | Title to open | Owner | Plan | Already tracked? |
|---|---|---|---|---|
| SEC-ASSET-3 | Terrain readers have no path jail or size cap | `@lazyxeon` | Jail the readers that include `zone_scatter.rs:713-756`, `load_from_files` (`regional_archetype_mask.rs:238`, RON `:243-244`, `fs::read` `:250-251` before the length check `:252-253`), `biome_pack.rs:240` and `:376`, and `blueprint_zone.rs:324`. Editor callers include `tools/aw_editor/src/main.rs:7259`, `:7362`, `:7757`, `:7851`, `terrain_integration.rs:254`, and `panels/regional_archetype_panel.rs:317`. | #215 is merged. The readers are still open. |
| SEC-MOD-1 | Script path read and raw host pointers | `@lazyxeon` | On main, keep fuel and `timeout_ms = 0` (`astraweave-security/src/sandbox.rs:350`). `script_system` does not read `script_path` off disk. Leave `PhysicsProxy` off the mod tick. | #214 merged (`d6b07fc8`). The tick does not read `script_path` off disk (`apply_script_reloads`, `astraweave-scripting/src/lib.rs:142-163`). That apply is not a path jail. The live `Entity::from_raw` sites are `lib.rs:455`, `:476`, and `:503`. |
| SEC-LLM-2 | Quest and world-event JSON | `@lazyxeon` | Keep both off the tick. Model text is capped at 64 KiB before parsing (`parse_bounded_model_json`, `astraweave-llm/src/lib.rs:905-909`). Do not eval `validation_script`. World-event floats have no range check. | The 64 KiB cap is on main |
| SEC-LLM-3 | Full prompts are logged; sanitizer prefixes `SAFE:` | `@lazyxeon` | Delete the prompt dump. Leave the sanitizer dormant or make it actually reject. The default domain list is `"localhost"` only (`astraweave-security/src/lib.rs:334-336`). | S0-2 |

The seven PoC tests cover six IDs (glTF and cell are both SEC-ASSET-1). They no longer fail on purpose. They are the regression net for SEC-SAVE-1, SEC-SAVE-2, SEC-NET-3, SEC-ASSET-1, SEC-MOD-4, and SEC-LLM-1. Deleting them is not the fix.

---

## Proof-of-concept tests

Run from the repo root. Each one is a regression test. The matching cap is on main.

```text
cargo test -p aw-save --lib poc_awsv_rejects_oversized_declared_payload -- --nocapture
cargo test -p astraweave-combat --test security_poc -- --nocapture
cargo test -p aw-net-proto --test security_poc -- --nocapture
cargo test -p astraweave-asset --test security_poc -- --nocapture
cargo test -p astraweave-scripting --test security_poc -- --nocapture
cargo test -p astraweave-llm --features ollama --lib poc_local_http_client_rejects_non_loopback_url -- --nocapture
```

Observed on 2026-10-15:

| Test | Failure |
|---|---|
| `poc_awsv_rejects_oversized_declared_payload` | Historical. On 2026-10-15 this was `declared payload length was not rejected by a size cap: failed to fill whole buffer`. |
| `poc_vitals_rejects_more_than_4096_records` | Historical. On 2026-10-15 this was `decoded 4097 vitals records with no record cap`. |
| `poc_postcard_lz4_rejects_oversized_declared_output` | Historical. On 2026-10-15 this was `decode error: lz4: expected another byte, found none`. |
| `poc_gltf_buffer_uri_rejects_parent_segments` | Historical. On 2026-10-15 this was `Read uri ../secret.bin: No such file or directory (os error 2)`. |
| `poc_cell_asset_path_rejects_parent_segments` | Historical. On 2026-10-15 this was `Failed to load mesh: .../../outside.bin: No such file or directory (os error 2)`. |
| `poc_script_loader_rejects_parent_segments` | Historical. On 2026-10-15 this was `Failed to read script file: ../secret.rhai: No such file or directory (os error 2)`. |
| `poc_local_http_client_rejects_non_loopback_url` | Historical. On 2026-10-15 this was `model client stored a non-loopback endpoint: https://api.openai.com`. |

No other test in those crates was run as a suite. #218 (audio) is closed; #333 closed it. #219 (cargo-deny) is closed; #217 closed it. Pre-existing red CI still open elsewhere (#220 clippy, #242 terrain goldens, #254 nextest) was not re-run and is not claimed fixed.
