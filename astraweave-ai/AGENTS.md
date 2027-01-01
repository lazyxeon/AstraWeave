# astraweave-ai agent rules

Nested under the root [`AGENTS.md`](../AGENTS.md). This file adds detail for planners on the replayed tick. It does not relax a ⛔.

- `RuleOrchestrator` is the planner the `ecs_ai_plugin` module boxes for every companion, and the `PlannerMode::Rule` arm of `dispatch_planner`.
- `planner_pure` (in `astraweave-core/tests/replay_support`) hashes that plan and `GoapOrchestrator` (`legacy_goap_plan`). Neither calls a model.
- With `ai-goap`, `dispatch_goap` calls `htn::gather_method(controller.gather)` and ignores the snapshot. That function is not `GoapOrchestrator`.
- Do not add a model call to a replayed tick.
- `astraweave-ai` is in the nightly mutation run with a 70% floor; see the root file's Tests and checkers section.
