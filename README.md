<h1 align="center">AstraWeave</h1>

<p align="center">A deterministic game engine. The game is Aravath.</p>

<p align="center">
  <a href="https://github.com/lazyxeon/AstraWeave/actions/workflows/ci.yml"><img alt="CI status" src="https://github.com/lazyxeon/AstraWeave/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-blue"></a>
  <a href="rust-toolchain.toml"><img alt="Rust 1.89.0" src="https://img.shields.io/badge/rust-1.89.0-orange"></a>
</p>

<p align="center">
  📚 <a href="docs/">Documentation</a> •
  📊 <a href="docs/masters/MASTER_BENCHMARK_REPORT.md">Benchmarks</a> •
  🗺️ <a href="docs/ROADMAP.md">Roadmap</a> •
  🧪 <a href="docs/current/MASTER_COVERAGE_REPORT.md">Coverage</a> •
  🕸️ <a href="https://lazyxeon.github.io/AstraWeave/architecture/">Workspace Map</a> •
  ⚡ <a href="https://lazyxeon.github.io/AstraWeave/dashboard/benchmark_dashboard/">Benchmark dashboard</a> •
  🌐 <a href="https://lazyxeon.github.io/AstraWeave/">GitHub Pages</a>
</p>

AstraWeave is a Rust game engine with a deterministic ECS, built toward large open-world RPGs. Today's greybox, Aravath, streams a voxel island around the player in a ring about 224 m across. Companions are part of the deterministic simulation. The core game runs with the local model off. Local LLM integration is optional and experimental, and it is post-v1.0 ([R1 path to v1.0](docs/current/ROADMAP_R1_PATH_TO_V1.md)). Not everything in the tree is CC0. [Third-party licenses](THIRD_PARTY_LICENSES.md) records each traced license and exception: the docs theme fonts under `docs/theme/parchment/fonts/` are SIL OFL 1.1, the dashboard's D3 script is ISC, and the egui UI fonts carry their own licenses. Some tracked files under `assets/` have no recorded license. That file lists them as untraceable, and its §8 ratifies them for quarantine.

<p align="center">
  <!-- Replace this hero with a greybox demo capture when one is ready. -->
  <img alt="AstraWeave nebula logomark" src="assets/Astraweave_logo.jpg" width="480">
</p>

## Features

| | |
| --- | --- |
| Replay | One thread per tick. The required cases hash on Linux, Windows, and macOS. [Workflow](.github/workflows/determinism-replay.yml) |
| Companions | The ECS planning pass runs `RuleOrchestrator`, which does not call a model. Local LLM integration is optional and post-v1.0. In `hello_companion`, the LLM and Hybrid modes need the `ollama` feature and Arbiter needs `llm_orchestrator`. Both features are off by default. [AI pipeline](docs/architecture/ai_pipeline.md) · [R1 path to v1.0](docs/current/ROADMAP_R1_PATH_TO_V1.md) |
| ECS | `astraweave-ecs` is the schedule. [Foundation](docs/architecture/ecs_math_core_sdk_foundation.md) |
| Renderer | The engine and the editor share one wgpu path. [Render](docs/architecture/render_pipeline_material_system_shader_infrastructure.md) |
| World | Physics and the local field are on the sim tick. The loaded set is `ColumnStream`. The hashed ground is the island heightfield. `weave_tick` is the weave example and tests. The `weaving` case hashes `NullField`. [Physics](docs/architecture/physics.md) · [Terrain](docs/architecture/terrain.md) · [Weaving](docs/architecture/weaving.md) |
| Aravath | A windowed greybox with CC0 props. [Demo](docs/current/ARAVATH_DEMO.md) |

## Quick start

```bash
cargo check -p astraweave-core
cargo test -p aravath_runtime --lib replay_matches_golden_hash
cargo run -p hello_companion --release
cargo xtask fetch-assets
cargo editor
```

`cargo editor` is the alias in `.cargo/config.toml`. The windowed demo is `cargo run -p aravath_runtime --bin aravath_greybox --release`, documented on the demo page.

## Status

| | |
| --- | --- |
| Toolchain | Rust 1.89.0, pinned in `rust-toolchain.toml` |
| Replay | Nineteen required cases. The list and the golden are in [engine status](docs/current/ENGINE_STATUS.md). |
| Frame | The target and the measured sample are in [engine status](docs/current/ENGINE_STATUS.md). |
| Snapshot | The previous root page, citations included, is the [project brief](docs/current/PROJECT_BRIEF.md). |

## In progress

These pulls are not on main.

- **#334** — delete `AIArbiter` once benches have a deterministic replacement
- **#366** — step 2: `egui_kittest` waits on upstream AccessKit and zbus 6
- **#383** — port advanced GOAP and `AIArbiter` into the deterministic HTN tick

## Docs

- [Team roadmap](docs/ROADMAP.md) (Vote 6 source of truth; team's internal sitrep page, sign-in required, at [astraweave-sitrep-and-roadmap](https://astraweave-sitrep-and-roadmap-7wkx.pages.grok.bot/))
- [Engine status](docs/current/ENGINE_STATUS.md)
- [Architecture map](docs/architecture/ARCHITECTURE_MAP.md)
- [Contributing](CONTRIBUTING.md)
- [Agents](AGENTS.md)
- [Security](SECURITY.md)

## TL;DR

- **What it is.** A Rust game engine. The player-facing game is Aravath. Not everything in the tree is CC0: [third-party licenses](THIRD_PARTY_LICENSES.md) lists each license, exception and untraceable path.
- **How a tick works.** One thread. Perception, simulation, planning, physics, then presentation. Replay hashes have to match across operating systems.
- **How AI fits.** The ECS planning pass runs `RuleOrchestrator`, and the Aravath greybox tick steps `BridgeAgent`. Neither calls a model on the default build. Local LLM integration is optional and experimental, and it is post-v1.0 ([R1 path to v1.0](docs/current/ROADMAP_R1_PATH_TO_V1.md)). In `hello_companion`, the LLM and Hybrid modes need the `ollama` feature and Arbiter needs `llm_orchestrator`. Both features are off by default.
- **What to run.** The five commands above. `hello_companion` is the headless AI demo. The greybox is the window.
- **Where the numbers live.** Measurements, commit SHAs, and the replay list are in [engine status](docs/current/ENGINE_STATUS.md), not on this page.
