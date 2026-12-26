# astraweave-render agent rules

Nested under the root [`AGENTS.md`](../AGENTS.md). It does not relax a ⛔.

- GPU readback in `astraweave-render` does not write sim state. Do not add that write.
- The GPU frame budget is under 11 ms on a GTX 1660 Ti Max-Q; the measured sample is in `docs/current/ENGINE_STATUS.md`. Lavapipe time is not that budget, and a cloud agent cannot measure that card. Report `not measured` instead of a number.
- The capture command is `cargo run -p astraweave-render --release --features gpu-frame-budget --bin gpu_frame_budget -- --scene heavy --glb <path>`. Its workflow is `.github/workflows/gpu-frame-budget.yml` (`workflow_dispatch` only).
